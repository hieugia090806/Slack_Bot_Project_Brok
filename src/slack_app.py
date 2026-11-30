"""Slack event handlers, identity verification, and guarded sync commands."""
from __future__ import annotations

import logging
import os
import re
import time
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from threading import Lock
from typing import Any

try:
    from slack_bolt import App
    from slack_bolt.adapter.fastapi import SlackRequestHandler
except ImportError:
    App = None
    SlackRequestHandler = None

from src.confluence_client import ConfluenceClient
from src.formatter import build_slack_blocks
from src.ingestion import SyncResult, sync_all, sync_page, sync_space
from src.permissions import get_permission_service
from src.rag import answer_question
from src.space_config import get_target_spaces
from src.vector_store import get_vector_store

logger = logging.getLogger(__name__)
answer_pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="brok-worker")
_sync_lock = Lock()
_dedupe_lock = Lock()
_identity_lock = Lock()
_cooldown_lock = Lock()
_thread_lock = Lock()
_sync_in_progress = False
_seen_events: dict[str, float] = {}
_identity_cache: dict[str, tuple[float, str]] = {}
_manual_by_user: dict[str, float] = {}
_manual_global_at = 0.0
_participated_threads: OrderedDict[tuple[str, str], None] = OrderedDict()
_bot_user_id: str | None = None
IDENTITY_TTL_SECONDS = 300
DEDUPE_TTL_SECONDS = 600
DEDUPE_MAX_EVENTS = 10_000
MAX_TRACKED_THREADS = 2_000
THREAD_HISTORY_LIMIT = 20


def _mark_thread_participated(channel: str | None, thread_ts: str | None) -> None:
    """Record that BROK has successfully posted in a thread."""
    if not channel or not thread_ts:
        return
    key = (channel, thread_ts)
    with _thread_lock:
        if key in _participated_threads:
            _participated_threads.move_to_end(key)
        else:
            _participated_threads[key] = None
            while len(_participated_threads) > MAX_TRACKED_THREADS:
                _participated_threads.popitem(last=False)


def _get_bot_user_id(client) -> str | None:
    """Resolve and cache BROK's Slack user ID via auth.test."""
    global _bot_user_id
    with _thread_lock:
        if _bot_user_id:
            return _bot_user_id
    if client is None or not hasattr(client, "auth_test"):
        return None
    try:
        resp = client.auth_test() or {}
        user_id = (resp.get("user_id") or "").strip()
        if user_id:
            with _thread_lock:
                _bot_user_id = user_id
            return user_id
    except Exception:
        logger.warning("Could not resolve bot user ID via auth.test", exc_info=True)
    return None


def _is_bot_authored(msg: dict[str, Any], bot_user_id: str | None) -> bool:
    """Return True if a message was authored by BROK or another bot/subtype."""
    if msg.get("subtype") or msg.get("bot_id"):
        return True
    sender = msg.get("user")
    if not sender:
        return True
    return bool(bot_user_id and sender == bot_user_id)


def _fetch_thread_messages(client, channel: str, thread_ts: str, limit: int = THREAD_HISTORY_LIMIT) -> list[dict[str, Any]]:
    """Fetch messages in a Slack thread via conversations.replies."""
    if client is None or not hasattr(client, "conversations_replies"):
        return []
    try:
        resp = client.conversations_replies(channel=channel, ts=thread_ts, limit=limit) or {}
        messages = resp.get("messages") or []
        return [m for m in messages if isinstance(m, dict)]
    except Exception:
        logger.warning("Failed to fetch thread replies channel=%s thread_ts=%s", channel, thread_ts, exc_info=True)
        return []


def _has_participated_in_thread(client, channel: str | None, thread_ts: str | None) -> bool:
    """Return True if BROK has participated in this thread, checking Slack history on cache miss."""
    if not channel or not thread_ts:
        return False
    with _thread_lock:
        if (channel, thread_ts) in _participated_threads:
            _participated_threads.move_to_end((channel, thread_ts))
            return True

    bot_user_id = _get_bot_user_id(client)
    if not bot_user_id:
        return False
    for msg in _fetch_thread_messages(client, channel, thread_ts, limit=THREAD_HISTORY_LIMIT):
        if msg.get("user") == bot_user_id:
            _mark_thread_participated(channel, thread_ts)
            return True
    return False


def _build_thread_context(
    client,
    channel: str,
    thread_ts: str,
    current_ts: str | None = None,
) -> list[dict[str, str]]:
    """Build ordered prior turns from a Slack thread for follow-up RAG context."""
    messages = _fetch_thread_messages(client, channel, thread_ts, limit=THREAD_HISTORY_LIMIT)
    if not messages:
        return []
    bot_user_id = _get_bot_user_id(client)
    turns: list[dict[str, str]] = []
    for msg in messages:
        if current_ts and msg.get("ts") == current_ts:
            continue
        if msg.get("subtype"):
            continue
        sender = msg.get("user")
        if not sender:
            continue
        is_brok = bool(bot_user_id and sender == bot_user_id)
        text = _strip_mentions(msg.get("text", ""))
        if not text:
            continue
        turns.append({
            "role": "assistant" if is_brok else "user",
            "text": text,
        })
    return turns[-6:]


def _strip_mentions(text: str) -> str:
    """Remove Slack user mentions from message text."""
    return re.sub(r"<@[A-Z0-9]+>", "", (text or "").strip(), flags=re.IGNORECASE).strip()


def parse_sync_command(text: str) -> tuple[str, str | None] | None:
    """Parse only messages whose first token is a supported sync command."""
    normalized = re.sub(r"^<@[A-Z0-9]+>\s*", "", (text or "").strip(), flags=re.IGNORECASE).strip()
    parts = normalized.split()
    if not parts or parts[0].lower() != "sync":
        return None
    if len(parts) == 1:
        return "all", None
    if len(parts) == 2:
        if parts[1].lower() == "full":
            return "invalid", None
        return "space", parts[1].upper()
    return "invalid", None


def _resolve_email(client, user_id: str) -> str:
    """Resolve Slack profile email, caching only non-empty values."""
    now = time.monotonic()
    with _identity_lock:
        cached = _identity_cache.get(user_id)
        if cached and cached[0] > now:
            return cached[1]
        _identity_cache.pop(user_id, None)
    response = client.users_info(user=user_id)
    email = (response.get("user", {}).get("profile", {}).get("email") or "").strip().lower()
    if email:
        with _identity_lock:
            _identity_cache[user_id] = (time.monotonic() + IDENTITY_TTL_SECONDS, email)
    return email


def _claim_event(event: dict[str, Any], body: dict[str, Any] | None) -> bool:
    """Atomically claim an event before dispatching work to a background thread."""
    envelope = body or {}
    event_id = envelope.get("event_id") or event.get("event_id")
    team_id = envelope.get("team_id") or event.get("team") or ""
    # Event IDs are stable across Slack delivery retries. Use message identity as
    # a fallback for envelopes without event_id (including direct unit callers).
    message_key = ":".join((
        str(event.get("channel", "")),
        str(event.get("ts", "")),
        str(event.get("thread_ts", "")),
        str(event.get("user", "")),
    ))
    key = f"{team_id}:{event_id}" if event_id else message_key
    from src.db import cursor

    try:
        with cursor(statement_timeout=1500) as cur:
            cur.execute(
                "INSERT INTO public.slack_event_receipts(event_key) VALUES(%s) "
                "ON CONFLICT(event_key) DO NOTHING RETURNING event_key",
                (key,),
            )
            claimed = cur.fetchone() is not None
    except Exception:
        # Fail closed: processing without a durable claim can produce a duplicate
        # response if another Render process receives the same event.
        logger.error("Could not persist Slack event claim; event skipped", exc_info=True)
        return False
    if not claimed:
        logger.info("Skipped duplicate Slack event")
        return False
    now = time.monotonic()
    with _dedupe_lock:
        # Prune expired claims and cap memory for long-running processes.
        expired = [old_key for old_key, timestamp in _seen_events.items()
                   if now - timestamp >= DEDUPE_TTL_SECONDS]
        for old_key in expired:
            _seen_events.pop(old_key, None)
        if key in _seen_events:
            logger.info("Skipped duplicate Slack event")
            return False
        _seen_events[key] = now
        while len(_seen_events) > DEDUPE_MAX_EVENTS:
            oldest_key = min(_seen_events, key=_seen_events.get)
            _seen_events.pop(oldest_key, None)
    return True


def _claim_cooldown(user_id: str, mode: str) -> bool:
    """Enforce per-user and all-space/full global manual sync cooldowns."""
    global _manual_global_at
    now = time.monotonic()
    cooldown = max(0, int(os.getenv("SYNC_MANUAL_COOLDOWN_SECONDS", "60")))
    with _cooldown_lock:
        previous_user = _manual_by_user.get(user_id, 0.0)
        if now - previous_user < cooldown:
            return False
        if mode in {"all", "full"} and now - _manual_global_at < cooldown:
            return False
        _manual_by_user[user_id] = now
        if mode in {"all", "full"}:
            _manual_global_at = now
        return True


def _reply(client, channel: str, thread_ts: str, text: str, sources: list[dict] | None = None):
    """Post an answer or neutral sync status in the original thread."""
    response = client.chat_postMessage(channel=channel, thread_ts=thread_ts, text=text, blocks=build_slack_blocks(text, sources or []))
    _mark_thread_participated(channel, thread_ts)
    return response


def _finish_loading_reply(client, channel: str, thread_ts: str, loading_ts: str | None, text: str, sources: list[dict]) -> None:
    """Replace a question's temporary reply, falling back to removal and one final post."""
    if not loading_ts:
        try:
            _reply(client, channel, thread_ts, text, sources)
        except Exception as exc:
            logger.warning("Could not post final Slack answer reason=%s", type(exc).__name__)
        return
    try:
        response = client.chat_update(
            channel=channel, ts=loading_ts, text=text, blocks=build_slack_blocks(text, sources or [])
        )
        if hasattr(response, "get") and response.get("ok") is False:
            raise RuntimeError("Slack message update was not accepted")
    except Exception as exc:
        logger.warning("Could not update temporary Slack answer reason=%s", type(exc).__name__)
        try:
            client.chat_delete(channel=channel, ts=loading_ts)
        except Exception as delete_exc:
            logger.warning("Could not remove temporary Slack answer reason=%s", type(delete_exc).__name__)
        try:
            _reply(client, channel, thread_ts, text, sources)
        except Exception as post_exc:
            logger.warning("Could not post final Slack answer reason=%s", type(post_exc).__name__)
    else:
        try:
            _mark_thread_participated(channel, thread_ts)
        except Exception as exc:
            logger.warning("Could not mark Slack thread participation reason=%s", type(exc).__name__)


def _reply_to_help(client, channel: str, thread_ts: str) -> None:
    text = (
        "*Brok Help*\n\n"
        "*Commands*\n"
        "• `help` — Show these commands and examples.\n"
        "• `spaces` — List Confluence spaces available to you.\n"
        "• `sync <SPACEKEY>` — Request a sync for a space you can access.\n\n"
        "*Examples*\n"
        "• `List pages from COS40005`\n"
        "• `Search only COS40005 for member`\n"
        "• `Who are the project stakeholders?`"
    )
    try:
        _reply(client, channel, thread_ts, text)
    except Exception as exc:
        logger.warning("Could not post Brok help reason=%s", type(exc).__name__)


def _reply_to_spaces(client, channel: str, thread_ts: str, user_id: str) -> None:
    """List only the current Slack user's resolved permitted spaces."""
    try:
        email = _resolve_email(client, user_id)
        if not email:
            text = "I couldn't verify your identity, so I can't list your accessible spaces."
        else:
            context = get_permission_service().resolve_request_context(email)
            spaces = sorted(set(context.allowed_spaces))
            text = "*Your accessible spaces*\n" + "\n".join(f"• {space}" for space in spaces) if spaces else "No Confluence spaces are available to you."
    except Exception as exc:
        logger.warning("Could not resolve accessible spaces reason=%s", type(exc).__name__)
        text = "I couldn't check your accessible spaces right now. Please try again later."
    try:
        _reply(client, channel, thread_ts, text)
    except Exception as exc:
        logger.warning("Could not post accessible spaces reason=%s", type(exc).__name__)


def _format_operational_status(report: dict[str, Any]) -> str:
    docs, chunks = report["documents"], report["chunks"]
    lines = [
        "*BROK status*",
        f"Confluence sources: {report['source_count']}",
        f"Documents: {docs['total_documents']} total · {docs['active_documents']} active · {docs['inactive_documents']} inactive",
        f"Documents with chunks: {docs['documents_with_chunks']} · active without chunks: {docs['active_without_chunks']}",
        f"Chunks: {chunks['total_chunks']} total · {chunks['embedded_chunks']} with embeddings · {chunks['missing_embeddings']} missing embeddings",
        "Embedding jobs:",
    ]
    lines.extend([f"• {row['status']}: {row['n']}" for row in report["jobs"]] or ["• none"])
    sync_counts = {row["status"]: row["n"] for row in report.get("sync_job_counts", [])}
    running_sync_jobs = int(sync_counts.get("running", 0))
    active_sync_jobs = running_sync_jobs + int(sync_counts.get("queued", 0))
    paused_sync_jobs = int(sync_counts.get("paused", 0))
    failed_sync_jobs = int(sync_counts.get("failed", 0))
    lines.append("*Sync worker*")
    worker_status = (report.get("sync_worker") or {}).get("status", "idle")
    lines.append(f"• Status: {worker_status} · active jobs: {active_sync_jobs} · paused jobs: {paused_sync_jobs} · failed jobs: {failed_sync_jobs}")
    last_sync = max((row.get("last_synced_at") for row in report.get("space_stats", []) if row.get("last_synced_at")), default=None)
    lines.append(f"• Last successful sync: {last_sync or 'never'}")
    lines.append("*Space indexing*")
    for row in report.get("space_stats", []):
        page_count = row.get("last_page_count")
        page_text = str(page_count) if page_count is not None else "not yet recorded"
        if row.get("latest_listing_complete") is False:
            page_text += " (stale; latest listing incomplete)"
        elif page_count is not None and row.get("last_complete_listing_at"):
            page_text += f" (complete listing {row['last_complete_listing_at']})"
        current_job = row.get("current_job_status") or row.get("latest_run_status") or "none"
        job_stage = row.get("current_job_stage")
        current_progress = row.get("current_job_progress") or {}
        space_progress = (current_progress.get("spaces") or {}).get(row["space_key"], {})
        progress_text = ""
        if space_progress:
            progress_text = f" · {space_progress.get('pages_processed', 0)}/{space_progress.get('pages_discovered', 0)} pages"
        if job_stage:
            current_job = f"{current_job} / {job_stage}{progress_text}"
        lines.append(
            f"• {row['space_key']}: Confluence pages {page_text}; documents {row['documents_stored']} "
            f"({row['active_documents']} active, {row['archived_documents']} archived, {row['documents_with_chunks']} with chunks); "
            f"chunks {row['total_chunks']} ({row['embedded_chunks']} embedded); embeddings pending {row['pending_embeddings']}, "
            f"failed {row['failed_embeddings']}; last successful sync {row['last_synced_at'] or 'never'}; current sync {current_job}"
        )
    if report.get("sync_jobs"):
        lines.append("*Active/paused sync jobs*")
        for job in report["sync_jobs"]:
            if job["status"] not in {"queued", "running", "paused"}:
                continue
            lines.append(f"• {job['sync_job_id']}: {', '.join(job['requested_spaces'])} · {job['status']} / {job['stage']} · retry {job['next_attempt_at']}")
    lines.append("*Spaces*")
    if report["spaces"]:
        lines.extend(
            f"• {row['space_key']}: last successful sync {row['last_synced_at'] or 'never'}; latest run {row['latest_run_status'] or 'none'} ({row['latest_run_started_at'] or 'no run'})"
            for row in report["spaces"]
        )
    else:
        lines.append("• No configured Confluence sources")
    return "\n".join(lines)


def _format_operational_diagnostics(report: dict[str, Any]) -> str:
    lines = ["*BROK diagnostics*", "*Active documents without chunks*"]
    lines.extend([f"• {row['space_key']}: {row['n']} (may indicate incomplete ingestion or removed chunk rows)" for row in report["missing_by_space"]] or ["• none found"])
    if report["missing_sample"]:
        lines.append("Sample (title — external ID):")
        lines.extend(f"• {row['space_key']}: {row['title'] or '(untitled)'} — {row['external_doc_id']}" for row in report["missing_sample"])
    lines.append("*Embedding jobs by space/status*")
    lines.extend([f"• {row['space_key']} / {row['status']}: {row['n']}" for row in report["jobs_by_space"]] or ["• none found"])
    lines.append("*Failed jobs* (may need investigation; failures alone do not establish cause)")
    lines.extend([f"• {row['space_key']} / {row['external_doc_id']}: attempts {row['attempts']}; error: {(row['last_error'] or 'not recorded')[:250]}" for row in report["failed_jobs"]] or ["• none found"])
    lines.append("*Pending jobs* (may be awaiting scheduled processing or their retry time)")
    lines.extend([f"• {row['space_key']} / {row['external_doc_id']}: next attempt {row['next_attempt_at'] or 'not set'}" for row in report["pending_jobs"]] or ["• none found"])
    lines.append("*Leases* (lease time indicates current DB lease window only)")
    lines.extend([f"• {row['space_key']} / {row['external_doc_id']}: {row['lease_state']} lease, until {row['lease_until']} ({row['status']})" for row in report["leased_jobs"]] or ["• none found"])
    lines.append("*Synchronization*")
    no_success = [row["space_key"] for row in report["sync_issues"] if row["last_synced_at"] is None]
    lines.append("• No successful sync timestamp: " + (", ".join(no_success) if no_success else "none"))
    active_or_failed = [row for row in report["sync_issues"] if row["status"]]
    lines.extend([f"• {row['space_key']}: {row['status']} run started {row['started_at']} (may indicate ongoing or recent sync trouble)" for row in active_or_failed] or ["• No running or failed run in the last 24 hours"])
    return "\n".join(lines)


def _format_status_report(report: dict[str, Any]) -> str:
    """Render a compact comparison using only the status query's stored data."""
    def timestamp(value) -> str:
        if value is None:
            return "Not recorded"
        try:
            return value.isoformat(sep=" ", timespec="seconds")
        except (AttributeError, TypeError):
            return str(value)

    spaces = report.get("space_stats", [])
    configured = [str(key).upper() for key in report.get("configured_spaces", [])]
    rows_by_key = {str(row.get("space_key", "")).upper(): row for row in spaces}
    configured_rows = [(key, rows_by_key.get(key)) for key in configured]
    verified_counts = [
        int(row["last_page_count"])
        for _, row in configured_rows
        if row and row.get("latest_listing_complete") is True and row.get("last_page_count") is not None
    ]
    verified_spaces = len(verified_counts)
    if configured and verified_spaces == len(configured):
        page_total_text = f"{sum(verified_counts):,} across {verified_spaces}/{len(configured)} spaces verified"
    elif verified_counts:
        page_total_text = f"{sum(verified_counts):,} across {verified_spaces}/{len(configured)} spaces verified; others are stale or unverified"
    else:
        page_total_text = "Not verified"
    listing_times = [
        row.get("last_complete_listing_at")
        for _, row in configured_rows
        if row and row.get("last_complete_listing_at") is not None
    ]
    latest_listing = max(listing_times) if listing_times else None

    documents = report.get("documents", {})
    chunks = report.get("chunks", {})
    total_documents = int(documents.get("total_documents", 0))
    active_documents = int(documents.get("active_documents", 0))
    inactive_documents = int(documents.get("inactive_documents", max(0, total_documents - active_documents)))
    active_with_chunks = max(0, active_documents - int(documents.get("active_without_chunks", 0)))
    jobs = {row["status"]: int(row["n"]) for row in report.get("jobs", [])}
    pending_embeddings = sum(jobs.get(status, 0) for status in ("pending_embedding", "partial", "embedding"))
    failed_embeddings = jobs.get("failed", 0)

    lines = [
        "*BROK — Knowledge Base*",
        "",
        "*Confluence*",
        f"• Configured spaces: {len(configured)} ({', '.join(configured) if configured else 'none'})",
        f"• Discoverable pages: {page_total_text}",
        f"• Most recent complete listing: {timestamp(latest_listing)}",
        "",
        "*Supabase*",
        f"• Documents: {total_documents:,} total ({active_documents:,} active, {inactive_documents:,} inactive)",
        f"• Documents with chunks: {int(documents.get('documents_with_chunks', 0)):,} total · active indexed {active_with_chunks:,}/{active_documents:,} · active without chunks {int(documents.get('active_without_chunks', 0)):,}",
        f"• Chunks: {int(chunks.get('total_chunks', 0)):,} total ({int(chunks.get('embedded_chunks', 0)):,} embedded, {int(chunks.get('missing_embeddings', 0)):,} missing embeddings)",
        f"• Embedding jobs: {pending_embeddings:,} pending · {failed_embeddings:,} failed",
        "",
        "*Space comparison*",
    ]

    for space_key in configured:
        row = rows_by_key.get(space_key)
        if row is None:
            lines.extend([f"*{space_key}*", "• Confluence: Not verified", "• Supabase: 0 documents", "• Indexed: Not available", "• Last listing: Not recorded · Last sync: Not recorded", ""])
            continue

        page_count = row.get("last_page_count")
        if row.get("latest_listing_complete") is False:
            confluence_text = f"Incomplete listing — last verified count: {int(page_count):,}" if page_count is not None else "Incomplete listing — no verified count"
        elif row.get("latest_listing_complete") is True and page_count is not None:
            confluence_text = f"{int(page_count):,} pages"
        else:
            confluence_text = "Not verified"

        docs_total = int(row.get("documents_stored", 0))
        docs_active = int(row.get("active_documents", 0))
        docs_inactive = max(0, docs_total - docs_active)
        indexed_active = int(row.get("active_documents_with_chunks", 0))
        total_chunks = int(row.get("total_chunks", 0))
        embedded_chunks = int(row.get("embedded_chunks", 0))
        lines.extend([
            f"*{space_key}*",
            f"• Confluence: {confluence_text}",
            f"• Supabase: {docs_total:,} docs ({docs_active:,} active, {docs_inactive:,} inactive)",
            f"• Indexed: {indexed_active:,}/{docs_active:,} active docs · {total_chunks:,} chunks · {embedded_chunks:,} embedded",
            f"• Last listing: {timestamp(row.get('last_complete_listing_at'))} · Last sync: {timestamp(row.get('last_synced_at'))}",
        ])
        if row.get("latest_listing_complete") is True and page_count is not None:
            delta = int(page_count) - docs_active
            lines.append(f"• Page/document count delta: {delta:+,} (pages vs active docs)")
        lines.append("")

    sync_counts = {row["status"]: int(row["n"]) for row in report.get("sync_job_counts", [])}
    worker_status = (report.get("sync_worker") or {}).get("status") or "Stopped"
    if worker_status not in {"Running", "Idle", "Stopped"}:
        worker_status = str(worker_status).title()
    last_sync = max(
        (row.get("last_synced_at") for row in report.get("spaces", []) if row.get("last_synced_at")),
        default=None,
    )
    lines.extend([
        "*Sync worker*",
        f"• Worker: {worker_status}",
        f"• Active: {sync_counts.get('running', 0)} · Queued: {sync_counts.get('queued', 0)} · Paused: {sync_counts.get('paused', 0)} · Failed: {sync_counts.get('failed', 0)}",
        f"• Last successful sync: {timestamp(last_sync)}",
    ])
    relevant_jobs = [job for job in report.get("sync_jobs", []) if job.get("status") in {"running", "queued", "paused"}]
    if relevant_jobs:
        lines.extend(["", "*Current jobs*"])
        for job in relevant_jobs[:3]:
            spaces_text = ", ".join(job.get("requested_spaces") or []) or "Spaces pending"
            progress = job.get("progress") or {}
            current_space = progress.get("current_space")
            label = f"{current_space} · " if current_space and spaces_text != current_space else ""
            line = f"• {label}{spaces_text} — {job.get('status')} · {job.get('stage') or job.get('status')}"
            if job.get("status") == "paused" and job.get("next_attempt_at"):
                line += f" · retry {timestamp(job['next_attempt_at'])}"
            lines.append(line)
        if len(relevant_jobs) > 3:
            lines.append(f"• And {len(relevant_jobs) - 3} more jobs")
    return "\n".join(lines).rstrip()


def _run_operational_command(client, channel: str, thread_ts: str, email: str, command: str) -> None:
    """Return a read-only operational report to configured administrators."""
    admins = {item.strip().lower() for item in os.getenv("SYNC_ADMIN_EMAILS", "").split(",") if item.strip()}
    if not email or email.strip().lower() not in admins:
        _reply(client, channel, thread_ts, "This operational command is available to configured administrators only.")
        return
    try:
        store = get_vector_store()
        report = store.operational_status(get_target_spaces()) if command == "status" else store.operational_diagnostics()
        response = _format_status_report(report) if command == "status" else _format_operational_diagnostics(report)
    except Exception as exc:
        logger.warning("Operational report failed command=%s reason=%s", command, type(exc).__name__)
        response = "The operational report is temporarily unavailable because the database could not be queried. Please try again later."
    _reply(client, channel, thread_ts, response)


def _run_manual_sync(client, channel: str, thread_ts: str, user_id: str, email: str, command: tuple[str, str | None]) -> None:
    """Authorize and persist one manual sync request for the durable worker."""
    mode, value = command
    neutral = "I couldn't find anything relevant that you have access to."
    if not email:
        _reply(client, channel, thread_ts, "I couldn't verify your identity. Please contact an administrator if this continues.")
        return
    try:
        service = get_permission_service()
        context = service.resolve_request_context(email)
    except Exception:
        logger.warning("Sync permission resolution failed")
        _reply(client, channel, thread_ts, neutral)
        return
    if not context.allowed_spaces:
        _reply(client, channel, thread_ts, neutral)
        return
    admin_emails = {item.strip().lower() for item in os.getenv("SYNC_ADMIN_EMAILS", "").split(",") if item.strip()}
    if mode in {"all", "full"} and admin_emails and email.strip().lower() not in admin_emails:
        _reply(client, channel, thread_ts, neutral)
        return
    allowed = set(context.allowed_spaces)
    if mode == "space" and value not in allowed:
        _reply(client, channel, thread_ts, neutral)
        return
    if mode == "invalid":
        _reply(client, channel, thread_ts, "Usage: sync or sync <SPACEKEY>.")
        return
    try:
        store = get_vector_store()
        if not _claim_cooldown(user_id, mode):
            _reply(client, channel, thread_ts, "Manual sync is on cooldown. Please try again shortly.")
            return
        if mode == "space":
            spaces = [value or ""]
        else:
            spaces = list(get_target_spaces())
            for source in store.list_sources():
                if source.get("provider") == "confluence" and source.get("space_key") not in spaces:
                    spaces.append(str(source["space_key"]).upper())
        spaces = list(dict.fromkeys(space.upper() for space in spaces if space))
        if not spaces:
            _reply(client, channel, thread_ts, "Sync could not be queued because no Confluence spaces are configured.")
            return
        request_key = "|".join(sorted(spaces))
        job, created = store.create_sync_job(spaces, request_key, channel, thread_ts)
        job_id = str(job["sync_job_id"])
        if not created:
            logger.info("Duplicate active manual sync request reused job_id=%s spaces=%s", job_id, spaces)
            _reply(client, channel, thread_ts, f"A sync for {', '.join(spaces)} is already {job['status']} (job `{job_id}`).")
            return
        logger.info("Manual sync job created job_id=%s spaces=%s", job_id, spaces)
        response = _reply(client, channel, thread_ts, f"*BROK Sync — {', '.join(spaces)}*\nStage: Queued\nCurrent space: Waiting for worker\nStatus: Waiting for the sync worker\nJob: `{job_id}`")
        message_ts = response.get("ts") if isinstance(response, dict) else None
        if message_ts:
            try:
                store.set_sync_job_message(job["sync_job_id"], message_ts)
            except Exception:
                logger.warning("Could not save Slack progress message job_id=%s", job_id, exc_info=True)
    except Exception as exc:
        logger.error("Manual sync job creation failed reason=%s", type(exc).__name__, exc_info=True)
        _reply(client, channel, thread_ts, "Confluence sync could not be queued. Please try again later.")


def _reply_to_query(
    client,
    channel: str,
    thread_ts: str,
    user_id: str,
    query: str,
    current_ts: str | None = None,
    is_thread_followup: bool = False,
) -> None:
    """Resolve Slack identity and answer in a worker thread."""
    try:
        email = _resolve_email(client, user_id)
    except Exception as exc:
        logger.warning("Slack identity lookup failed reason=%s", type(exc).__name__)
        email = ""
    thread_context = None
    try:
        if is_thread_followup:
            thread_context = _build_thread_context(client, channel, thread_ts, current_ts=current_ts)
    except Exception as exc:
        logger.warning("Slack thread context lookup failed reason=%s", type(exc).__name__)

    loading_ts = None
    loading_text = "⏳ Brok is thinking... Searching the knowledge base."
    try:
        loading = client.chat_postMessage(
            channel=channel,
            thread_ts=thread_ts,
            text=loading_text,
            blocks=build_slack_blocks(loading_text, []),
        )
        loading_ts = loading.get("ts") if hasattr(loading, "get") else None
        if not loading_ts:
            logger.warning("Temporary Slack answer was posted without a readable message timestamp")
    except Exception as exc:
        logger.warning("Could not post temporary Slack answer reason=%s", type(exc).__name__)

    try:
        result = answer_question(query, email, thread_context=thread_context)
    except Exception:
        logger.warning("Failed to answer Slack query", exc_info=True)
        result = {"answer": "The knowledge base is temporarily unavailable. Please try again later.", "sources": []}
    _finish_loading_reply(
        client, channel, thread_ts, loading_ts,
        result.get("answer", "I couldn't generate a response."), result.get("sources", []),
    )


def _submit_query(
    client,
    event: dict,
    query: str,
    body: dict[str, Any] | None = None,
    *,
    is_thread_followup: bool = False,
) -> None:
    """Dispatch either a recognized sync command or a normal RAG question."""
    user_id = event.get("user")
    if not user_id or not query or not _claim_event(event, body):
        return
    channel = event["channel"]
    current_ts = event.get("ts")
    thread_ts = event.get("thread_ts") or current_ts
    normalized = re.sub(r"^<@[A-Z0-9]+>\s*", "", query.strip(), flags=re.IGNORECASE).strip().lower()
    if normalized == "help":
        answer_pool.submit(_reply_to_help, client, channel, thread_ts)
        return
    if normalized == "spaces":
        answer_pool.submit(_reply_to_spaces, client, channel, thread_ts, user_id)
        return
    if normalized in {"status", "diagnose"}:
        def operational_worker() -> None:
            try:
                email = _resolve_email(client, user_id)
            except Exception as exc:
                logger.warning("Slack identity lookup failed reason=%s", type(exc).__name__)
                email = ""
            _run_operational_command(client, channel, thread_ts, email, normalized)
        answer_pool.submit(operational_worker)
        return
    command = parse_sync_command(query)
    if command is not None:
        def sync_worker() -> None:
            try:
                email = _resolve_email(client, user_id)
            except Exception as exc:
                logger.warning("Slack identity lookup failed reason=%s", type(exc).__name__)
                email = ""
            _run_manual_sync(client, channel, thread_ts, user_id, email, command)
        answer_pool.submit(sync_worker)
        return
    answer_pool.submit(
        _reply_to_query,
        client,
        channel,
        thread_ts,
        user_id,
        query,
        current_ts,
        is_thread_followup,
    )


def _handle_message_event(message: dict[str, Any], client, body: dict[str, Any] | None = None) -> None:
    """Handle DMs and thread follow-ups in public/private channels without requiring @mention."""
    bot_user_id = _get_bot_user_id(client)
    if _is_bot_authored(message, bot_user_id):
        return

    channel_type = message.get("channel_type")
    text = _strip_mentions(message.get("text", ""))
    if not text:
        return

    if channel_type == "im":
        is_followup = bool(message.get("thread_ts"))
        _submit_query(client, message, text, body, is_thread_followup=is_followup)
        return

    if channel_type not in {"channel", "group"}:
        return

    channel = message.get("channel")
    thread_ts = message.get("thread_ts")
    if not channel or not thread_ts:
        return

    if _has_participated_in_thread(client, channel, thread_ts):
        _submit_query(client, message, text, body, is_thread_followup=True)


def maybe_schedule_lazy_sync() -> None:
    """Project A intentionally has no automatic or lazy sync trigger."""
    logger.info("Automatic sync is disabled in Project A")


def schedule_startup_sync():
    """Project A startup only recovers persisted manual jobs; it starts no sync."""
    logger.info("Automatic startup sync is disabled in Project A")
    return None


def run_ingestion_sync(trigger: str = "manual") -> int:
    """Backward-compatible wrapper returning indexed chunk count."""
    return sync_all(trigger=trigger).chunks_upserted


if App is not None and os.environ.get("SLACK_BOT_TOKEN") and os.environ.get("SLACK_SIGNING_SECRET"):
    # Listeners only enqueue work and return immediately. Let Bolt acknowledge
    # the signed request without waiting for slow RAG work, avoiding Slack retry
    # storms after cold starts or long idle periods.
    slack_app = App(token=os.environ.get("SLACK_BOT_TOKEN"), signing_secret=os.environ.get("SLACK_SIGNING_SECRET"), process_before_response=False)
    slack_handler = SlackRequestHandler(slack_app)

    @slack_app.event("app_mention")
    def handle_mention(event, client, body=None):
        is_followup = bool(event.get("thread_ts"))
        query = _strip_mentions(event.get("text", ""))
        _submit_query(client, event, query, body, is_thread_followup=is_followup)

    @slack_app.event("message")
    def handle_message_event(message, client, body=None):
        _handle_message_event(message, client, body)
else:
    slack_app = None
    slack_handler = None
