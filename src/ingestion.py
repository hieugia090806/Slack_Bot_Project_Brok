"""Incremental Confluence synchronization into normalized document tables."""
from __future__ import annotations

import hashlib
import logging
import os
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

from src.confluence_client import ConfluenceClient, ConfluenceOverloadError, ConfluenceRequestError
from src.db import StoreUnavailableError
from src.embedding import CHUNK_OVERLAP, EMBEDDING_MODEL, EmbeddingUnavailableError, begin_embedding_recovery_window, chunk_text, end_embedding_recovery_window, generate_embeddings, is_daily_quota_exhausted, next_daily_quota_reset
from src.sanitization import sanitize_and_mask
from src.space_config import get_target_spaces
from src.vector_store import InMemoryVectorStore, PostgresVectorStore, get_vector_store

logger = logging.getLogger(__name__)
_HISTORICAL = re.compile(r"\b(?:archived|superseded|legacy)\b", re.IGNORECASE)
_SYNC_LOCK = threading.Lock()


class SyncPauseRequested(RuntimeError):
    """A retryable dependency condition that should pause a durable sync job."""

    def __init__(self, reason: str, retry_at: datetime) -> None:
        super().__init__(reason)
        self.retry_at = retry_at
        self.embedding_jobs_queued = 0


def _retry_at_for_sync_error(exc: Exception) -> datetime | None:
    """Return a retry time for retryable dependency failures."""
    retry_at = getattr(exc, "retry_at", None)
    if isinstance(retry_at, datetime):
        return retry_at
    if isinstance(exc, ConfluenceRequestError):
        status = exc.status_code
        if status is None or status in {408, 425, 429} or status >= 500:
            return datetime.now(timezone.utc) + timedelta(seconds=120)
        return None
    if isinstance(exc, (TimeoutError, ConnectionError, StoreUnavailableError)):
        return datetime.now(timezone.utc) + timedelta(seconds=120)
    return None


@dataclass
class SyncResult:
    """Counters and a concise human-readable outcome for one synchronization."""

    spaces: list[str] = field(default_factory=list)
    pages_checked: int = 0
    new: int = 0
    changed: int = 0
    unchanged: int = 0
    archived: int = 0
    deleted: int = 0
    errors: int = 0
    chunks_upserted: int = 0
    duration: float = 0.0
    restricted: int = 0
    unrestricted: int = 0
    unknown: int = 0
    restrictions_updated: int = 0
    pages_failed: int = 0
    pages_processed: int = 0
    documents_saved: int = 0
    embedding_jobs_queued: int = 0
    skipped: bool = False
    skip_reason: str | None = None
    status: str = "running"
    workspace_statuses: dict[str, str] = field(default_factory=dict)

    @property
    def summary(self) -> str:
        """Format the result without returning source content."""
        if self.skipped and self.skip_reason == "sync already running":
            return "A sync is already running; nothing was started."
        if self.skipped and self.skip_reason == "no spaces configured":
            return "Sync skipped: no spaces configured."
        if self.workspace_statuses:
            states = ", ".join(f"{space}={status}" for space, status in self.workspace_statuses.items())
            return f"Sync finished: {states}; {self.errors} errors, {self.pages_failed} pages failed."
        if not self.errors and not self.new and not self.changed and not self.archived and not self.deleted:
            return f"Everything is already up to date ({self.pages_checked} pages checked, 0 changed; restrictions updated={self.restrictions_updated})."
        return (
            f"Sync complete: {self.pages_checked} pages checked; {self.new} new, {self.changed} changed, "
            f"{self.unchanged} unchanged, {self.archived} archived, {self.deleted} deleted, "
            f"{self.errors} errors; {self.chunks_upserted} chunks indexed; restrictions updated={self.restrictions_updated}."
        )


def _timestamp(value: Any) -> datetime | None:
    """Normalize API strings and database datetimes for freshness comparison."""
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.astimezone(timezone.utc) if value.tzinfo else value.replace(tzinfo=timezone.utc)
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    return parsed.astimezone(timezone.utc) if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def decide_page_action(existing: dict[str, Any] | None, page: dict[str, Any], full: bool = False) -> str:
    """Pure incremental decision helper used by sync and offline tests."""
    status = str(page.get("status", "current")).lower()
    if status == "archived":
        return "archive" if existing and existing.get("lifecycle_status") != "archived" else "unchanged"
    if existing is None:
        return "new"
    if existing.get("lifecycle_status") == "archived":
        return "changed"
    if full:
        return "changed"
    if existing.get("lifecycle_status") == "active":
        try:
            chunk_count = int(existing.get("chunk_count", -1))
            source_version = int(existing.get("source_version") or 1)
            chunk_version = int(existing.get("chunk_source_version")) if existing.get("chunk_source_version") is not None else None
        except (TypeError, ValueError):
            chunk_count, source_version, chunk_version = -1, 1, None
        empty_content_hash = hashlib.sha256(b"").hexdigest()
        missing_chunks = chunk_count == 0 and existing.get("content_hash") != empty_content_hash
        stale_chunks = chunk_version is not None and chunk_version < source_version
        if missing_chunks or stale_chunks:
            return "changed"
    version = int(page.get("version") or 1)
    old_version = int(existing.get("source_version") or 1)
    updated = _timestamp(page.get("updated_at"))
    old_updated = _timestamp(existing.get("source_updated_at"))
    if version > old_version or (updated and old_updated and updated > old_updated):
        return "changed"
    return "unchanged"


def documents_to_prune(existing_ids: set[str], listed_ids: set[str], listing_complete: bool) -> set[str]:
    """Return absent document IDs only when both status listings completed."""
    if not listing_complete:
        return set()
    return existing_ids - listed_ids


def _historical(title: str, body: str = "") -> bool:
    """Return whether a title/body carries an archive marker."""
    return bool(_HISTORICAL.search(f"{title}\n{body}"))


def _chunks_for_page(page: dict[str, Any], metadata: dict[str, Any], embedded=None) -> list[dict[str, Any]]:
    """Build complete chunk metadata from text and optional precomputed vectors."""
    if embedded is None:
        text_chunks = chunk_text(page["text"], overlap=CHUNK_OVERLAP)
        vectors = generate_embeddings(text_chunks, "RETRIEVAL_DOCUMENT")
    else:
        text_chunks, vectors = embedded
    output = []
    for index, (content, vector) in enumerate(zip(text_chunks, vectors)):
        output.append({
            "content": content, "chunk_index": index, "embedding": vector,
            "metadata": {**metadata, "chunk_index": index, "embedding_model": EMBEDDING_MODEL},
        })
    return output


def _page_metadata(base_url: str, space_key: str, page: dict[str, Any], restrictions: bool | None, document_id, source_id) -> dict[str, Any]:
    """Build all provenance fields consumed by retrieval and permission checks."""
    return {
        "document_id": str(document_id), "source_id": str(source_id), "page_id": str(page["id"]),
        "title": page.get("title", "Untitled"),
        "url": f"{base_url}/spaces/{space_key}/pages/{page['id']}",
        "space_key": space_key, "source_version": int(page.get("version") or 1),
        "source_updated_at": page.get("updated_at"),
        "has_restrictions": restrictions if restrictions is not None else True,
        "restriction_state": "restricted" if restrictions is True else "unrestricted" if restrictions is False else "unknown",
        "embedding_model": EMBEDDING_MODEL,
    }


def _complete_already_indexed_job(store, source_id, external_doc_id: str, content_hash: str | None) -> None:
    """Reconcile a queued job only when the repository confirms exact content is indexed."""
    if not content_hash:
        return
    complete = getattr(store, "complete_embedding_job_if_indexed", None)
    if complete is None:
        return
    try:
        complete(source_id, external_doc_id, content_hash)
    except Exception:
        # Queue reconciliation is best-effort; the worker can safely retry later.
        logger.warning("Could not reconcile indexed embedding job page_id=%s", external_doc_id)


def _sync_space_dry_run(space_key: str, *, store, client, full: bool = False, only_page_id: str | None = None) -> SyncResult:
    """List and classify pages without body reads, embeddings, or writes."""
    result = SyncResult(spaces=[space_key])
    started = time.monotonic()
    try:
        space_id = client.get_space_id(space_key)
        current_pages, current_complete = client.list_pages(space_id, "current")
        archived_pages, archived_complete = client.list_pages(space_id, "archived")
        if not current_complete or not archived_complete:
            result.errors += 1
            return result
        page_list = current_pages + archived_pages
        if only_page_id is not None:
            page_list = [page for page in page_list if str(page.get("id")) == only_page_id]
        existing = store.get_documents_for_space(space_key)
        restriction_cache: dict[str, bool | None] = {}
        restriction_pages: list[tuple[str, dict[str, Any]]] = []
        for page in page_list:
            page_id = str(page.get("id", ""))
            if not page_id:
                result.errors += 1
                continue
            result.pages_checked += 1
            old = existing.get(page_id)
            action = decide_page_action(old, page, full)
            if str(page.get("status", "current")).lower() == "archived":
                if action == "archive":
                    result.archived += 1
                else:
                    result.unchanged += 1
                continue
            if action == "unchanged":
                result.unchanged += 1
            elif action == "new":
                result.new += 1
            else:
                result.changed += 1
            restriction_pages.append((page_id, page))
        def read_restriction(page_id: str) -> tuple[str, bool | None]:
            return page_id, client.get_page_restrictions(page_id, restriction_cache)
        with ThreadPoolExecutor(max_workers=4) as executor:
            futures = [executor.submit(read_restriction, page_id) for page_id, _ in restriction_pages]
            for future in as_completed(futures):
                try:
                    _, state = future.result()
                except Exception:
                    state = None
                if state is True:
                    result.restricted += 1
                elif state is False:
                    result.unrestricted += 1
                else:
                    result.unknown += 1
                checked = result.restricted + result.unrestricted + result.unknown
                if checked % 25 == 0 or checked == len(restriction_pages):
                    logger.info("Dry-run restrictions space=%s checked=%d/%d restricted=%d unrestricted=%d unknown=%d", space_key, checked, len(restriction_pages), result.restricted, result.unrestricted, result.unknown)
        result.deleted = len(documents_to_prune(set(existing), {str(row.get("id")) for row in page_list}, True))
    except Exception as exc:
        result.errors += 1
        logger.warning("Space dry-run failed space_key=%s reason=%s", space_key, type(exc).__name__)
    finally:
        result.duration = time.monotonic() - started
        result.status = "dry_run" if result.errors == 0 else "failed"
    return result


def _process_page(
    space_key: str,
    page: dict[str, Any],
    old: dict[str, Any] | None,
    action: str,
    base_url: str,
    source_id,
    store,
    client,
    restriction_cache: dict[str, bool | None],
    durable_job: bool = False,
) -> tuple[SyncResult, bool]:
    """Process and commit one page independently; return counters and embedding failure state."""
    outcome = SyncResult()
    page_id = str(page.get("id", ""))
    if not page_id:
        outcome.errors += 1
        outcome.pages_failed += 1
        return outcome, False
    try:
        if str(page.get("status", "current")).lower() == "archived":
            if old and old.get("lifecycle_status") != "archived":
                store.set_document_status(old["document_id"], "archived")
                store.replace_document_chunks(old["document_id"], source_id, space_key, [])
                outcome.archived += 1
            else:
                outcome.unchanged += 1
            return outcome, False
        if action == "unchanged":
            outcome.unchanged += 1
            if old and old.get("lifecycle_status") == "active" and store.count_chunks(old["document_id"]) > 0:
                _complete_already_indexed_job(store, source_id, page_id, old.get("content_hash"))
            if os.getenv("SYNC_REFRESH_RESTRICTIONS", "true").lower() == "true" and old and old.get("lifecycle_status") == "active":
                state = client.get_page_restrictions(page_id, restriction_cache)
                if state is True:
                    outcome.restricted += 1
                elif state is False:
                    outcome.unrestricted += 1
                else:
                    outcome.unknown += 1
                effective = state if state is not None else True
                patch = {"restriction_state": "restricted" if state is True else "unrestricted" if state is False else "unknown"}
                if state is not None:
                    patch["has_restrictions"] = effective
                if state is None or old.get("has_restrictions") != effective:
                    store.update_chunk_metadata(old["document_id"], patch)
                    outcome.restrictions_updated += 1
            return outcome, False

        body = client.get_page_body(page_id)
        cleaned = sanitize_and_mask(body)
        if _historical(str(page.get("title", "")), cleaned):
            document_id = old["document_id"] if old else store.upsert_document(
                source_id, page_id, page.get("title", "Untitled"), int(page.get("version") or 1),
                page.get("updated_at"), "superseded", hashlib.sha256(cleaned.encode()).hexdigest(),
                f"{base_url}/spaces/{space_key}/pages/{page_id}",
            )
            store.set_document_status(document_id, "superseded")
            store.replace_document_chunks(document_id, source_id, space_key, [])
            outcome.archived += 1
            return outcome, False

        content_hash = hashlib.sha256(cleaned.encode("utf-8")).hexdigest()
        if old and old.get("content_hash") == content_hash and old.get("lifecycle_status") == "active" and store.count_chunks(old["document_id"]) > 0:
            _complete_already_indexed_job(store, source_id, page_id, content_hash)
            state = client.get_page_restrictions(page_id, restriction_cache)
            if state is True:
                outcome.restricted += 1
            elif state is False:
                outcome.unrestricted += 1
            else:
                outcome.unknown += 1
            metadata = {"title": page.get("title", "Untitled"), "source_version": int(page.get("version") or 1), "source_updated_at": page.get("updated_at"), "restriction_state": "restricted" if state is True else "unrestricted" if state is False else "unknown"}
            if state is not None:
                metadata["has_restrictions"] = state
            store.update_chunk_metadata(old["document_id"], metadata)
            store.update_document_version(old["document_id"], page.get("title", "Untitled"), int(page.get("version") or 1), page.get("updated_at"), "active", content_hash)
            outcome.unchanged += 1
            return outcome, False

        restrictions = client.get_page_restrictions(page_id, restriction_cache)
        if restrictions is True:
            outcome.restricted += 1
        elif restrictions is False:
            outcome.unrestricted += 1
        else:
            outcome.unknown += 1
        text_chunks = chunk_text(cleaned, overlap=CHUNK_OVERLAP)
        page_info = {**page, "id": page_id}
        pending_metadata = _page_metadata(base_url, space_key, page_info, restrictions, "", source_id)
        pending_chunks = [
            {"chunk_index": index, "content": text, "metadata": pending_metadata}
            for index, text in enumerate(text_chunks)
        ]
        payload = {
            "title": page.get("title", "Untitled"), "source_version": int(page.get("version") or 1),
            "source_updated_at": page.get("updated_at"), "content_hash": content_hash,
            "source_url": f"{base_url}/spaces/{space_key}/pages/{page_id}",
            "space_key": space_key, "chunks": pending_chunks,
        }
        get_cooldown = getattr(store, "get_embedding_cooldown", None)
        cooldown_until = get_cooldown() if get_cooldown is not None else None
        if is_daily_quota_exhausted() or cooldown_until:
            retry_at = cooldown_until or next_daily_quota_reset()
            if durable_job:
                raise SyncPauseRequested("Gemini embedding quota/cooldown", retry_at)
            store.enqueue_embedding_job(source_id, page_id, payload, retry_at)
            outcome.embedding_jobs_queued += 1
            outcome.errors += 1
            outcome.pages_failed += 1
            logger.warning("Page queued for embedding after daily quota exhaustion page_id=%s", page_id)
            return outcome, False
        try:
            vectors = generate_embeddings(text_chunks, "RETRIEVAL_DOCUMENT")
        except EmbeddingUnavailableError as exc:
            daily = getattr(exc, "daily_quota_exhausted", False) or is_daily_quota_exhausted()
            if not (getattr(exc, "defer_work", False) or daily):
                raise
            retry_at = getattr(exc, "retry_at", None) or (next_daily_quota_reset() if daily else None)
            if durable_job:
                resume_at = retry_at or datetime.now(timezone.utc) + timedelta(seconds=120)
                raise SyncPauseRequested("Gemini embedding temporarily unavailable", resume_at) from exc
            store.enqueue_embedding_job(source_id, page_id, payload, retry_at)
            if retry_at is not None:
                store.set_embedding_cooldown(retry_at, "quota_wait" if daily else "key_cooldown")
            outcome.errors += 1
            outcome.pages_failed += 1
            logger.warning("Page queued for embedding after daily quota exhaustion page_id=%s", page_id)
            return outcome, False
        document_id = store.upsert_document(source_id, page_id, page.get("title", "Untitled"), int(page.get("version") or 1), page.get("updated_at"), "active", content_hash, f"{base_url}/spaces/{space_key}/pages/{page_id}")
        outcome.documents_saved += 1
        metadata = _page_metadata(base_url, space_key, {**page, "id": page_id}, restrictions, document_id, source_id)
        if restrictions is None and old and isinstance(old.get("has_restrictions"), bool):
            metadata["has_restrictions"] = old["has_restrictions"]
        chunks = _chunks_for_page({"text": cleaned}, metadata, (text_chunks, vectors))
        try:
            outcome.chunks_upserted += store.replace_document_chunks(document_id, source_id, space_key, chunks)
        except Exception:
            # Chunk replacement is transactional; restore the prior document
            # checkpoint so this page remains eligible for the next sync.
            try:
                if old:
                    store.update_document_version(
                        old["document_id"], old.get("title") or page.get("title", "Untitled"),
                        int(old.get("source_version") or 1), old.get("source_updated_at"),
                        old.get("lifecycle_status") or "active", old.get("content_hash"),
                    )
                else:
                    store.delete_document(document_id)
            except Exception:
                logger.exception("Could not restore document checkpoint after chunk replacement failure page_id=%s", page_id)
            raise
        _complete_already_indexed_job(store, source_id, page_id, content_hash)
        if action == "new":
            outcome.new += 1
        else:
            outcome.changed += 1
        return outcome, False
    except (ConfluenceOverloadError, StoreUnavailableError, SyncPauseRequested):
        raise
    except EmbeddingUnavailableError:
        outcome.errors += 1
        outcome.pages_failed += 1
        logger.warning("Page sync failed page_id=%s reason=embedding_unavailable", page_id)
        return outcome, True
    except Exception as exc:
        retry_at = _retry_at_for_sync_error(exc)
        status = exc.status_code if isinstance(exc, ConfluenceRequestError) else None
        permanent_http_error = status is not None and 400 <= status < 500 and status not in {408, 425, 429}
        if durable_job and not permanent_http_error:
            raise SyncPauseRequested(
                f"Retryable or unclassified page error ({type(exc).__name__})",
                retry_at or datetime.now(timezone.utc) + timedelta(seconds=120),
            ) from exc
        outcome.errors += 1
        outcome.pages_failed += 1
        logger.warning("Page sync failed page_id=%s reason=%s", page_id, type(exc).__name__)
        return outcome, False


def _configured_and_indexed_spaces(store) -> list[str]:
    """Combine environment-configured spaces with persisted Confluence sources."""
    spaces = list(get_target_spaces())
    try:
        for source in store.list_sources():
            if source.get("provider") == "confluence" and source.get("space_key") not in spaces:
                spaces.append(source["space_key"])
    except Exception:
        logger.warning("Could not list persisted sources; using configured spaces")
    return spaces


_SYNC_PROGRESS_FIELDS = (
    "new", "changed", "unchanged", "archived", "deleted", "errors", "chunks_upserted",
    "restricted", "unrestricted", "unknown", "restrictions_updated", "pages_failed",
    "documents_saved", "embedding_jobs_queued",
)


def _page_checkpoint_signature(page: dict[str, Any]) -> dict[str, Any]:
    return {
        "version": int(page.get("version") or 1),
        "updated_at": page.get("updated_at"),
        "status": str(page.get("status", "current")).lower(),
    }


def _result_from_job_space(space_key: str, state: dict[str, Any]) -> SyncResult:
    """Rebuild persisted counters for a space already completed by a manual job."""
    result = SyncResult(spaces=[space_key], status=state.get("result_status", "success"))
    result.pages_checked = int(state.get("pages_discovered", 0))
    result.pages_processed = int(state.get("pages_processed", 0))
    for field_name in _SYNC_PROGRESS_FIELDS:
        setattr(result, field_name, int(state.get(field_name, 0)))
    return result


def _sync_space_impl(space_key: str, trigger: str = "manual", full: bool = False, *, store=None, client=None, only_page_id: str | None = None, dry_run: bool = False, sync_job: dict[str, Any] | None = None) -> SyncResult:
    """Synchronize a space page by page so interrupted runs resume naturally."""
    started = time.monotonic()
    result = SyncResult(spaces=[space_key])
    store = store or get_vector_store()
    client = client or ConfluenceClient()
    job_progress = sync_job.get("progress", {}) if sync_job else {}
    space_checkpoints = job_progress.setdefault("spaces", {}) if sync_job else {}
    prior_space_state = space_checkpoints.get(space_key, {}) if sync_job else {}
    if sync_job and prior_space_state.get("space_complete"):
        logger.info("Sync job reused completed space checkpoint job_id=%s space=%s", sync_job.get("job_id"), space_key)
        return _result_from_job_space(space_key, prior_space_state)
    if sync_job:
        sync_job["progress"] = job_progress

    def save_progress(state: dict[str, Any], stage: str) -> None:
        if sync_job:
            state["stage"] = stage
            space_checkpoints[space_key] = state
            sync_job["checkpoint"](space_key, state, stage)

    base_url = os.getenv("CONFLUENCE_URL", "").rstrip("/")
    source_id = None
    run_id = None
    listing_in_progress = False
    # Keep failure as the exception/abort status; successful paths assign their
    # final status below.  A pending state lets normal processing reach that
    # assignment without masking the embedding-failure abort path.
    run_status = "failed"
    try:
        if not dry_run:
            source_id = store.upsert_source("confluence", space_key, base_url)
            run_id = store.start_sync_run(source_id, trigger, sync_job.get("job_id") if sync_job else None)
        run_status = "running"
        logger.info("Sync started space=%s trigger=%s dry_run=%s", space_key, trigger, dry_run)
        logger.info("Confluence space ID resolution started space=%s", space_key)
        space_id = client.get_space_id(space_key)
        logger.info("Confluence space ID resolution completed space=%s", space_key)
        listing_started = time.monotonic()
        current_started = time.monotonic()
        if sync_job:
            listing_state = dict(prior_space_state)
            listing_state["pages_discovered"] = 0
            save_progress(listing_state, "listing_current")
        logger.info("Confluence current page listing started space=%s", space_key)
        listing_in_progress = True
        current, current_complete = client.list_pages(space_id, "current")
        listing_in_progress = False
        current_listing_error = getattr(client, "last_listing_error", None)
        current_listing_retry_at = getattr(client, "last_listing_retry_at", None)
        current_listing_requests = getattr(client, "last_listing_requests", 0)
        logger.info("Confluence current page listing completed space=%s pages=%d requests=%d complete=%s elapsed_seconds=%.2f", space_key, len(current), current_listing_requests, current_complete, time.monotonic() - current_started)
        archived_started = time.monotonic()
        if sync_job:
            listing_state = dict(prior_space_state)
            listing_state["pages_discovered"] = len(current)
            save_progress(listing_state, "listing_archived")
        logger.info("Confluence archived page listing started space=%s", space_key)
        listing_in_progress = True
        archived, archived_complete = client.list_pages(space_id, "archived")
        listing_in_progress = False
        archived_listing_error = getattr(client, "last_listing_error", None)
        archived_listing_retry_at = getattr(client, "last_listing_retry_at", None)
        archived_listing_requests = getattr(client, "last_listing_requests", 0)
        logger.info("Confluence archived page listing completed space=%s pages=%d requests=%d complete=%s elapsed_seconds=%.2f", space_key, len(archived), archived_listing_requests, archived_complete, time.monotonic() - archived_started)
        if not current_complete or not archived_complete:
            reasons = [reason for reason in (current_listing_error, archived_listing_error) if reason]
            error = "; ".join(reasons) or "current or archived page listing was incomplete"
            result.errors += 1
            run_status = "failed"
            logger.error("Sync stopped before document processing space=%s reason=%s", space_key, error)
            if not dry_run and source_id is not None:
                store.mark_source_listing_incomplete(source_id, error)
            if sync_job:
                failed_listing_state = dict(prior_space_state)
                failed_listing_state.update({"space_complete": False, "pages_discovered": 0, "errors": result.errors})
                failed_listing_state["listing_error"] = error
                save_progress(failed_listing_state, "listing_incomplete")
            retry_times = [value for value in (current_listing_retry_at, archived_listing_retry_at) if isinstance(value, datetime)]
            if sync_job and retry_times:
                retry_at = max(retry_times)
                run_status = "paused"
                raise SyncPauseRequested(f"Recoverable incomplete Confluence listing: {error}", retry_at)
            run_status = "failed"
            return result
        listed_page_count = len(current) + len(archived)
        if only_page_id is not None:
            current = [page for page in current if str(page.get("id")) == only_page_id]
            archived = [page for page in archived if str(page.get("id")) == only_page_id]
            if not current and not archived:
                raise ConfluenceRequestError("page_not_found")
        logger.info(
            "Confluence page listing completed space=%s pages=%d current=%d archived=%d requests=%d complete=true elapsed_seconds=%.2f",
            space_key, len(current) + len(archived), len(current), len(archived),
            current_listing_requests + archived_listing_requests, time.monotonic() - listing_started,
        )
        listing_complete = current_complete and archived_complete and only_page_id is None
        if listing_complete and not dry_run and source_id is not None:
            store.update_source_listing(source_id, listed_page_count, datetime.now(timezone.utc))
        existing = store.get_documents_for_source(source_id) if source_id is not None else store.get_documents_for_space(space_key)
        restriction_cache: dict[str, bool | None] = {}
        listed_ids: set[str] = set()
        watermark: str | None = None
        pages = current + archived
        for page in pages:
            page_id = str(page.get("id", ""))
            if not page_id:
                continue
            listed_ids.add(page_id)
            if page.get("updated_at") and (watermark is None or str(page["updated_at"]) > watermark):
                watermark = str(page["updated_at"])
        result.pages_checked = len(pages)
        completed_pages: dict[str, dict[str, Any]] = {}
        pages_to_process = pages
        if sync_job:
            previous_pages = prior_space_state.get("completed_pages", {})
            pages_to_process = []
            for page in pages:
                page_id = str(page.get("id", ""))
                signature = _page_checkpoint_signature(page)
                checkpoint = previous_pages.get(page_id)
                if checkpoint and checkpoint.get("signature") == signature:
                    completed_pages[page_id] = checkpoint
                    counters = checkpoint.get("counters", {})
                    for field_name in _SYNC_PROGRESS_FIELDS:
                        setattr(result, field_name, getattr(result, field_name) + int(counters.get(field_name, 0)))
                    result.pages_processed += 1
                else:
                    pages_to_process.append(page)
            state = {
                "space_complete": False, "pages_discovered": len(pages),
                "completed_pages": completed_pages, "pages_processed": result.pages_processed,
            }
            for field_name in _SYNC_PROGRESS_FIELDS:
                state[field_name] = getattr(result, field_name)
            save_progress(state, "processing")
        if dry_run:
            for page in pages:
                page_id = str(page.get("id", ""))
                old = existing.get(page_id)
                action = decide_page_action(old, page, full)
                if str(page.get("status", "current")).lower() == "archived":
                    result.archived += int(bool(old and old.get("lifecycle_status") != "archived"))
                    result.unchanged += int(not old or old.get("lifecycle_status") == "archived")
                    continue
                local = SyncResult()
                local.unchanged = int(action == "unchanged")
                local.new = int(action == "new")
                local.changed = int(action == "changed")
                result.new += local.new
                result.changed += local.changed
                result.unchanged += local.unchanged
                if local.unchanged:
                    continue
                state = client.get_page_restrictions(page_id, restriction_cache)
                result.restricted += int(state is True)
                result.unrestricted += int(state is False)
                result.unknown += int(state is None)
        else:
            page_offset = 0
            max_workers = min(4, max(1, int(os.getenv("SYNC_MAX_WORKERS", "2"))))
            batch_size = max(max_workers, min(100, int(os.getenv("SYNC_BATCH_SIZE", "20"))))
            with ThreadPoolExecutor(max_workers=max_workers) as executor:
                while page_offset < len(pages_to_process):
                    batch = pages_to_process[page_offset:page_offset + batch_size]
                    batch_started = time.monotonic()
                    chunks_before_batch = result.chunks_upserted
                    pause_error: SyncPauseRequested | None = None
                    logger.info(
                        "Page-processing batch started job_id=%s space=%s batch=%d batch_pages=%d pages_processed=%d total_pages=%d",
                        sync_job.get("job_id") if sync_job else None, space_key,
                        page_offset // batch_size + 1, len(batch), result.pages_processed, len(pages),
                    )
                    futures = {
                        executor.submit(
                            _process_page,
                            space_key,
                            page,
                            existing.get(str(page.get("id", ""))),
                            decide_page_action(existing.get(str(page.get("id", ""))), page, full),
                            base_url,
                            source_id,
                            store,
                            client,
                            restriction_cache,
                            bool(sync_job),
                        ): page
                        for page in batch
                    }
                    outcomes: list[tuple[dict[str, Any], SyncResult]] = []

                    def request_batch_pause(exc: Exception, failed_future) -> None:
                        nonlocal pause_error
                        retry_at = _retry_at_for_sync_error(exc) or datetime.now(timezone.utc) + timedelta(seconds=120)
                        candidate = exc if isinstance(exc, SyncPauseRequested) else SyncPauseRequested(
                            f"Temporary page-processing failure ({type(exc).__name__})", retry_at,
                        )
                        if pause_error is None or candidate.retry_at > pause_error.retry_at:
                            pause_error = candidate
                        for pending in futures:
                            if pending is not failed_future:
                                pending.cancel()

                    for future in as_completed(futures):
                        if future.cancelled():
                            continue
                        try:
                            local, _ = future.result()
                        except SyncPauseRequested as exc:
                            result.embedding_jobs_queued += exc.embedding_jobs_queued
                            request_batch_pause(exc, future)
                        except ConfluenceOverloadError as exc:
                            request_batch_pause(exc, future)
                        except StoreUnavailableError as exc:
                            request_batch_pause(exc, future)
                        except Exception as exc:
                            permanent_http_error = (
                                isinstance(exc, ConfluenceRequestError)
                                and exc.status_code is not None
                                and 400 <= exc.status_code < 500
                                and exc.status_code not in {408, 425, 429}
                            )
                            if permanent_http_error:
                                local = SyncResult(errors=1, pages_failed=1)
                                logger.warning("Page sync permanently failed page_id=%s reason=%s", futures[future].get("id"), type(exc).__name__)
                            else:
                                logger.warning("Page sync deferred page_id=%s reason=%s", futures[future].get("id"), type(exc).__name__)
                                request_batch_pause(exc, future)
                                continue
                        local.pages_processed = 1
                        outcomes.append((futures[future], local))
                    outcomes.sort(key=lambda item: pages.index(item[0]))
                    for page, local in outcomes:
                        for name in (*_SYNC_PROGRESS_FIELDS, "pages_processed"):
                            setattr(result, name, getattr(result, name) + getattr(local, name))
                        if sync_job:
                            page_id = str(page.get("id", ""))
                            counters = {name: getattr(local, name) for name in _SYNC_PROGRESS_FIELDS}
                            completed_pages[page_id] = {
                                "signature": _page_checkpoint_signature(page), "counters": counters,
                            }
                    page_offset += len(batch)
                    checked = result.pages_processed
                    logger.info(
                        "Page-processing batch completed job_id=%s space=%s batch=%d pages_processed=%d/%d documents_saved=%d chunks_upserted=%d embedding_jobs_queued=%d errors=%d elapsed_seconds=%.2f",
                        sync_job.get("job_id") if sync_job else None, space_key,
                        (page_offset + batch_size - 1) // batch_size, checked, len(pages),
                        sum(local.documents_saved for _, local in outcomes),
                        result.chunks_upserted - chunks_before_batch,
                        sum(local.embedding_jobs_queued for _, local in outcomes), result.errors,
                        time.monotonic() - batch_started,
                    )
                    if sync_job:
                        state = {
                            "space_complete": False, "pages_discovered": len(pages),
                            "pages_processed": result.pages_processed, "completed_pages": completed_pages,
                        }
                        for field_name in _SYNC_PROGRESS_FIELDS:
                            state[field_name] = getattr(result, field_name)
                        state["batch"] = (page_offset + batch_size - 1) // batch_size
                        state["total_batches"] = (len(pages_to_process) + batch_size - 1) // batch_size
                        save_progress(state, "processing")
                    if checked % 25 < len(batch) or checked == len(pages):
                        logger.info("Sync progress job_id=%s space=%s checked=%d/%d new=%d changed=%d unchanged=%d chunks=%d errors=%d", sync_job.get("job_id") if sync_job else None, space_key, checked, len(pages), result.new, result.changed, result.unchanged, result.chunks_upserted, result.errors)
                    if pause_error is not None:
                        raise pause_error
                    if run_status == "failed":
                        break

        if listing_complete and run_status != "failed":
            to_prune = documents_to_prune(set(existing), listed_ids, listing_complete)
            for page_id in to_prune if not dry_run else []:
                store.delete_document(existing[page_id]["document_id"])
                result.deleted += 1
        elif only_page_id is None and not dry_run and run_status != "failed":
            result.errors += 1
            logger.warning("Space listing incomplete space_key=%s; stale documents retained", space_key)
        if dry_run:
            run_status = "dry_run"
        elif run_status == "failed":
            pass
        elif result.errors:
            run_status = "failed" if result.pages_checked and result.pages_failed >= result.pages_checked else "partial"
        elif not (result.new or result.changed or result.archived or result.deleted):
            run_status = "no_changes"
        else:
            run_status = "success"
        if not dry_run and listing_complete and run_status in {"success", "no_changes"}:
            store.update_source_sync(source_id, datetime.now(timezone.utc), watermark)
        if sync_job:
            final_state = {
                "space_complete": True, "result_status": run_status,
                "pages_discovered": len(pages), "pages_processed": result.pages_processed,
                "completed_pages": completed_pages,
            }
            for field_name in _SYNC_PROGRESS_FIELDS:
                final_state[field_name] = getattr(result, field_name)
            save_progress(final_state, "space_complete")
        return result
    except SyncPauseRequested as exc:
        run_status = "paused"
        logger.warning("Sync paused for recoverable dependency condition job_id=%s space=%s retry_at=%s reason=%s", sync_job.get("job_id") if sync_job else None, space_key, exc.retry_at.isoformat(), str(exc))
        raise
    except ConfluenceOverloadError as exc:
        run_status = "paused"
        if listing_in_progress and source_id is not None:
            try:
                store.mark_source_listing_incomplete(source_id, str(exc))
            except StoreUnavailableError as db_exc:
                raise SyncPauseRequested(
                    str(db_exc), datetime.now(timezone.utc) + timedelta(seconds=120),
                ) from db_exc
        raise SyncPauseRequested(str(exc), exc.retry_at) from exc
    except ConfluenceRequestError as exc:
        retry_at = _retry_at_for_sync_error(exc)
        if sync_job and retry_at is not None:
            run_status = "paused"
            raise SyncPauseRequested(str(exc), retry_at) from exc
        result.errors += 1
        run_status = "failed"
        logger.warning("Space sync failed space_key=%s reason=%s", space_key, type(exc).__name__)
        raise
    except StoreUnavailableError as exc:
        run_status = "paused"
        raise SyncPauseRequested(str(exc), datetime.now(timezone.utc) + timedelta(seconds=120)) from exc
    except Exception as exc:
        result.errors += 1
        run_status = "failed"
        logger.warning("Space sync failed space_key=%s reason=%s", space_key, type(exc).__name__)
        raise
    finally:
        result.duration = time.monotonic() - started
        result.status = run_status
        try:
            if run_id is not None:
                store.finish_sync_run(run_id, run_status, result.pages_checked, result.new + result.changed, result.deleted + result.archived, result.chunks_upserted)
        except Exception:
            logger.exception("Could not finish sync run sync_run_id=%s space=%s", run_id, space_key)
        logger.info("Sync restrictions space=%s restricted=%d unrestricted=%d unknown=%d", space_key, result.restricted, result.unrestricted, result.unknown)
        logger.info(
            "Sync finished job_id=%s space=%s status=%s pages_checked=%d pages_processed=%d new=%d changed=%d unchanged=%d documents_saved=%d chunks_upserted=%d embedding_jobs_queued=%d errors=%d elapsed_seconds=%.2f",
            sync_job.get("job_id") if sync_job else None, space_key, run_status, result.pages_checked,
            result.pages_processed, result.new, result.changed, result.unchanged, result.documents_saved,
            result.chunks_upserted, result.embedding_jobs_queued, result.errors, result.duration,
        )


def sync_space(space_key: str, trigger: str = "manual", full: bool = False, *, store=None, client=None, dry_run: bool = False) -> SyncResult:
    """Synchronize one space under the shared process and database run guard."""
    store = store or get_vector_store()
    if not _SYNC_LOCK.acquire(blocking=False):
        logger.warning("Sync skipped by ingestion process lock space=%s", space_key)
        return SyncResult(spaces=[space_key], skipped=True, skip_reason="sync already running", status="skipped")
    begin_embedding_recovery_window()
    try:
        recent = store.find_recent_running_run(30)
        if recent:
            logger.warning("Sync skipped by recent database run space=%s run_id=%s", space_key, recent)
            return SyncResult(spaces=[space_key], skipped=True, skip_reason="sync already running", status="skipped")
        if dry_run:
            return _sync_space_dry_run(space_key, store=store, client=client or ConfluenceClient(), full=full)
        return _sync_space_impl(space_key, trigger, full, store=store, client=client, dry_run=dry_run)
    finally:
        end_embedding_recovery_window()
        _SYNC_LOCK.release()


def sync_all(trigger: str = "scheduled", full: bool = False, *, store=None, client=None, dry_run: bool = False, requested_spaces: list[str] | None = None, sync_job: dict[str, Any] | None = None) -> SyncResult:
    """Synchronize configured and previously indexed spaces under process lock."""
    started = time.monotonic()
    aggregate = SyncResult()
    store = store or get_vector_store()
    if not _SYNC_LOCK.acquire(blocking=False):
        logger.warning("Sync skipped by ingestion process lock trigger=%s", trigger)
        aggregate.skipped = True
        aggregate.skip_reason = "sync already running"
        aggregate.status = "skipped"
        return aggregate
    begin_embedding_recovery_window()
    try:
        recent = store.find_recent_running_run(30) if sync_job is None else None
        if recent:
            logger.warning("Sync skipped by recent database run trigger=%s run_id=%s", trigger, recent)
            aggregate.skipped = True
            aggregate.skip_reason = "sync already running"
            aggregate.status = "skipped"
            return aggregate
        spaces = list(dict.fromkeys(requested_spaces)) if requested_spaces is not None else _configured_and_indexed_spaces(store)
        aggregate.spaces = spaces
        if not spaces:
            aggregate.skipped = True
            aggregate.skip_reason = "no spaces configured"
            aggregate.status = "skipped"
            return aggregate
        for space in spaces:
            try:
                one = _sync_space_dry_run(space, store=store, client=client or ConfluenceClient(), full=full) if dry_run else _sync_space_impl(space, trigger, full, store=store, client=client, sync_job=sync_job)
            except SyncPauseRequested:
                raise
            except Exception as exc:
                logger.warning("Workspace sync failed space_key=%s reason=%s", space, type(exc).__name__)
                one = SyncResult(spaces=[space], errors=1, status="failed")
            for name in ("pages_checked", "pages_processed", "new", "changed", "unchanged", "archived", "deleted", "errors", "chunks_upserted", "documents_saved", "embedding_jobs_queued", "restricted", "unrestricted", "unknown", "restrictions_updated"):
                setattr(aggregate, name, getattr(aggregate, name) + getattr(one, name))
            aggregate.pages_failed += one.pages_failed
            aggregate.workspace_statuses[space] = one.status
        statuses = set(aggregate.workspace_statuses.values())
        aggregate.status = "failed" if statuses and statuses == {"failed"} else "partial" if statuses & {"failed", "partial"} else "no_changes" if statuses == {"no_changes"} else "success"
        return aggregate
    finally:
        aggregate.duration = time.monotonic() - started
        end_embedding_recovery_window()
        _SYNC_LOCK.release()


def sync_page(page_id_or_url: str, trigger: str = "page", full: bool = False, *, store=None, client=None) -> SyncResult:
    """Synchronize the space containing a requested page URL or ID."""
    client = client or ConfluenceClient()
    page_id, space_key = client.parse_page_ref(page_id_or_url)
    if space_key is None:
        space_key = client.get_page_space_key(page_id)
    store = store or get_vector_store()
    if not _SYNC_LOCK.acquire(blocking=False):
        logger.warning("Page sync skipped by ingestion process lock space=%s", space_key)
        return SyncResult(spaces=[space_key], skipped=True, skip_reason="sync already running", status="skipped")
    begin_embedding_recovery_window()
    try:
        recent = store.find_recent_running_run(30)
        if recent:
            logger.warning("Page sync skipped by recent database run space=%s run_id=%s", space_key, recent)
            return SyncResult(spaces=[space_key], skipped=True, skip_reason="sync already running", status="skipped")
        return _sync_space_impl(space_key, trigger, full, store=store, client=client, only_page_id=page_id)
    finally:
        end_embedding_recovery_window()
        _SYNC_LOCK.release()


def ingest_local_docs(store=None, trigger: str = "manual") -> int:
    """Backward-compatible wrapper around the database-backed incremental sync."""
    result = sync_all(trigger=trigger, store=store)
    if result.errors and not (result.new or result.changed or result.unchanged):
        raise RuntimeError("Confluence sync failed")
    return result.chunks_upserted


def fetch_confluence_pages() -> list[dict[str, Any]]:
    """Compatibility helper that fetches configured current page bodies."""
    client = ConfluenceClient()
    pages = []
    for space in get_target_spaces():
        try:
            space_id = client.get_space_id(space)
            entries, complete = client.list_pages(space_id, "current")
            if not complete:
                continue
            for entry in entries:
                body = sanitize_and_mask(client.get_page_body(entry["id"]))
                restrictions = client.get_page_restrictions(entry["id"])
                pages.append({"text": body, "metadata": _page_metadata(client.base_url, space, entry, restrictions, "", "")})
        except Exception:
            logger.warning("Confluence page fetch failed space=%s", space)
    return pages


def split_text(text: str, chunk_size: int = 512, chunk_overlap: int | None = None) -> list[str]:
    """Compatibility wrapper using the shared chunk overlap setting."""
    overlap = CHUNK_OVERLAP if chunk_overlap is None else chunk_overlap
    return chunk_text(text, chunk_size, overlap)


def chunk_documents(pages: list[dict[str, Any]], chunk_size: int = 512, chunk_overlap: int | None = None) -> list[dict[str, Any]]:
    """Compatibility chunker; embedding is performed by the per-document sync path."""
    chunks = []
    for page in pages:
        metadata = dict(page.get("metadata", {}))
        for index, content in enumerate(split_text(page.get("text", ""), chunk_size, chunk_overlap)):
            chunks.append({"content": content, "metadata": {**metadata, "chunk_index": index, "embedding_model": EMBEDDING_MODEL}})
    return chunks
