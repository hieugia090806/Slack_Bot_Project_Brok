"""Repository for the normalized Confluence knowledge schema."""
from __future__ import annotations

import json
import logging
import os
from threading import RLock
from typing import Any

from src.db import StoreUnavailableError, cursor
from src.embedding import EMBEDDING_MODEL, VECTOR_DIMENSIONS, generate_embeddings

logger = logging.getLogger(__name__)


def _vector_literal(values: list[float]) -> str:
    """Validate and serialize one embedding for pgvector."""
    if len(values) != VECTOR_DIMENSIONS:
        raise ValueError(f"Embedding must contain exactly {VECTOR_DIMENSIONS} floats")
    return "[" + ",".join(str(float(value)) for value in values) + "]"


def _json(value: dict[str, Any]):
    """Wrap a mapping for psycopg2 JSONB adaptation."""
    from psycopg2.extras import Json

    return Json(value)


class InMemoryVectorStore:
    """Small process-local store available only by explicit development opt-in."""

    def __init__(self) -> None:
        self.rows: list[dict[str, Any]] = []
        self._lock = RLock()

    @property
    def document_count(self) -> int:
        """Return the number of indexed local chunks."""
        with self._lock:
            return len(self.rows)

    def add_documents(self, chunks: list[dict[str, Any]]) -> int:
        """Append chunks to the local development store."""
        with self._lock:
            self.rows.extend(chunks)
        return len(chunks)

    def sync_space_documents(self, chunks: list[dict[str, Any]], space_key: str) -> int:
        """Replace local chunks for one space."""
        with self._lock:
            self.rows = [row for row in self.rows if row.get("metadata", {}).get("space_key") != space_key]
            self.rows.extend(chunks)
        return len(chunks)

    def search(
        self, query_text: str, top_k: int = 7, allowed_spaces: list[str] | None = None,
        lexical_query_text: str | None = None,
    ) -> list[dict[str, Any]]:
        """Return local cosine-ranked chunks restricted to allowed spaces."""
        if not allowed_spaces:
            return []
        query_vector = generate_embeddings([query_text], "RETRIEVAL_QUERY")[0]
        matches = []
        with self._lock:
            rows = list(self.rows)
        for row in rows:
            metadata = row.get("metadata", {})
            if metadata.get("space_key") not in allowed_spaces:
                continue
            vector = row.get("embedding")
            if vector is None:
                vector = generate_embeddings([row["content"]], "RETRIEVAL_DOCUMENT")[0]
            score = sum(left * right for left, right in zip(query_vector, vector))
            matches.append({"content": row["content"], "metadata": metadata, "score": score})
        return sorted(matches, key=lambda match: match["score"], reverse=True)[:top_k]


class PostgresVectorStore:
    """PostgreSQL repository using parameterized SQL and normalized identifiers."""

    def __init__(self, database_url: str | None = None) -> None:
        self.database_url = database_url or os.getenv("DATABASE_URL")

    @property
    def document_count(self) -> int:
        """Return the persisted chunk count."""
        with cursor() as cur:
            cur.execute("SELECT count(*) AS n FROM public.document_chunks")
            return int(cur.fetchone()["n"])

    def upsert_source(self, provider: str, space_key: str, base_url: str):
        """Create or update a knowledge source and return its ID."""
        with cursor() as cur:
            cur.execute(
                "INSERT INTO public.knowledge_sources(provider,space_key,base_url) VALUES(%s,%s,%s) "
                "ON CONFLICT(provider,space_key) DO UPDATE SET base_url=EXCLUDED.base_url "
                "RETURNING source_id", (provider, space_key, base_url),
            )
            return cur.fetchone()["source_id"]

    def list_sources(self) -> list[dict[str, Any]]:
        """List all indexed sources."""
        with cursor() as cur:
            cur.execute("SELECT * FROM public.knowledge_sources ORDER BY provider,space_key")
            return cur.fetchall()

    def update_source_sync(self, source_id, last_synced_at, watermark: str | None) -> None:
        """Store successful sync freshness and source watermark."""
        with cursor() as cur:
            cur.execute(
                "UPDATE public.knowledge_sources SET last_synced_at=%s,sync_watermark=%s,latest_listing_complete=true,latest_listing_error=NULL WHERE source_id=%s",
                (last_synced_at, watermark, source_id),
            )

    def update_source_listing(self, source_id, page_count: int, completed_at) -> None:
        """Persist counts only from a complete current and archived listing."""
        with cursor() as cur:
            cur.execute(
                "UPDATE public.knowledge_sources SET last_page_count=%s,last_complete_listing_at=%s,latest_listing_complete=true,latest_listing_error=NULL WHERE source_id=%s",
                (page_count, completed_at, source_id),
            )

    def mark_source_listing_incomplete(self, source_id, reason: str) -> None:
        """Retain the last complete page count while marking the latest scan stale."""
        with cursor() as cur:
            cur.execute(
                "UPDATE public.knowledge_sources SET latest_listing_complete=false,latest_listing_error=%s WHERE source_id=%s",
                (reason[:1000], source_id),
            )

    def enqueue_embedding_job(self, source_id, external_doc_id: str, payload: dict[str, Any], not_before=None) -> None:
        """Persist locally chunked work without changing the currently indexed document."""
        with cursor() as cur:
            cur.execute(
                "INSERT INTO public.embedding_jobs(source_id,external_doc_id,payload,status,next_attempt_at) "
                "VALUES(%s,%s,%s::jsonb,'pending_embedding',COALESCE(%s,now())) "
                "ON CONFLICT(source_id,external_doc_id) DO UPDATE SET payload=EXCLUDED.payload, "
                "status='pending_embedding',next_attempt_at=EXCLUDED.next_attempt_at,last_error=NULL,lease_until=NULL,updated_at=now() "
                "WHERE public.embedding_jobs.payload->>'content_hash' IS DISTINCT FROM EXCLUDED.payload->>'content_hash' "
                "OR public.embedding_jobs.status IN ('failed','pending_embedding')",
                (source_id, external_doc_id, json.dumps(payload, default=str), not_before),
            )

    def claim_embedding_job(self, lease_token: str, lease_seconds: int = 240) -> dict[str, Any] | None:
        """Atomically claim one eligible job under a unique owner token."""
        with cursor() as cur:
            cur.execute(
                "UPDATE public.embedding_worker_state SET lease_until=now()+(%s * interval '1 second'), "
                "lease_token=%s,last_worker_started_at=now(),last_worker_status='running' WHERE singleton=true "
                "AND (lease_until IS NULL OR lease_until<now()) AND global_next_eligible_at<=now() RETURNING singleton",
                (lease_seconds, lease_token),
            )
            if not cur.fetchone():
                return None
            cur.execute(
                "WITH candidate AS (SELECT job_id FROM public.embedding_jobs WHERE status IN ('pending_embedding','partial','failed','embedding') "
                "AND next_attempt_at<=now() AND (lease_until IS NULL OR lease_until<now()) ORDER BY created_at LIMIT 1 "
                "FOR UPDATE SKIP LOCKED) UPDATE public.embedding_jobs j SET status='embedding',attempts=attempts+1,lease_token=%s, "
                "lease_until=now()+(%s * interval '1 second'),updated_at=now() FROM candidate c WHERE j.job_id=c.job_id RETURNING j.*",
                (lease_token, lease_seconds),
            )
            job = cur.fetchone()
            if not job:
                cur.execute("UPDATE public.embedding_worker_state SET lease_until=NULL,lease_token=NULL,last_worker_status='idle' WHERE singleton=true AND lease_token=%s", (lease_token,))
            return job

    def renew_embedding_lease(self, job_id, lease_token: str, lease_seconds: int = 240) -> bool:
        """Renew both leases only while this worker still owns an unexpired claim."""
        with cursor() as cur:
            cur.execute(
                "SELECT 1 FROM public.embedding_worker_state s JOIN public.embedding_jobs j ON j.job_id=%s "
                "WHERE s.singleton=true AND s.lease_token=%s AND j.lease_token=%s "
                "AND s.lease_until>now() AND j.lease_until>now() FOR UPDATE OF s,j",
                (job_id, lease_token, lease_token),
            )
            if not cur.fetchone():
                return False
            cur.execute(
                "UPDATE public.embedding_worker_state SET lease_until=now()+(%s * interval '1 second'),updated_at=now() WHERE singleton=true AND lease_token=%s",
                (lease_seconds, lease_token),
            )
            cur.execute(
                "UPDATE public.embedding_jobs SET lease_until=now()+(%s * interval '1 second'),updated_at=now() WHERE job_id=%s AND lease_token=%s",
                (lease_seconds, job_id, lease_token),
            )
            return cur.rowcount == 1

    def defer_embedding_job(self, job_id, lease_token: str, message: str, not_before, status: str = "pending_embedding", global_next_eligible_at=None) -> bool:
        """Defer work and release only the leases owned by this worker token."""
        with cursor() as cur:
            cur.execute(
                "SELECT 1 FROM public.embedding_worker_state s JOIN public.embedding_jobs j ON j.job_id=%s "
                "WHERE s.singleton=true AND s.lease_token=%s AND j.lease_token=%s "
                "AND s.lease_until>now() AND j.lease_until>now() FOR UPDATE OF s,j",
                (job_id, lease_token, lease_token),
            )
            if not cur.fetchone():
                return False
            cur.execute(
                "UPDATE public.embedding_jobs SET status=%s,next_attempt_at=%s,last_error=%s,lease_until=NULL,lease_token=NULL,updated_at=now() WHERE job_id=%s AND lease_token=%s",
                (status, not_before, message[:1000], job_id, lease_token),
            )
            cur.execute(
                "UPDATE public.embedding_worker_state SET global_next_eligible_at=COALESCE(%s,global_next_eligible_at),lease_until=NULL,lease_token=NULL,last_worker_status=%s,updated_at=now() WHERE singleton=true AND lease_token=%s",
                (global_next_eligible_at, status, lease_token),
            )
            return cur.rowcount == 1

    def set_embedding_cooldown(self, not_before, status: str = "quota_wait") -> None:
        """Persist a global cooldown without modifying an active worker lease."""
        with cursor() as cur:
            cur.execute(
                "UPDATE public.embedding_worker_state SET global_next_eligible_at=%s,last_worker_status=%s,updated_at=now() WHERE singleton=true",
                (not_before, status),
            )

    def get_embedding_cooldown(self):
        """Return the persisted global retry time only while it is still active."""
        with cursor() as cur:
            cur.execute("SELECT global_next_eligible_at FROM public.embedding_worker_state WHERE singleton=true AND global_next_eligible_at>now()")
            row = cur.fetchone()
            return row["global_next_eligible_at"] if row else None

    def finish_embedding_job(self, job: dict[str, Any], vectors: list[list[float]], lease_token: str) -> int:
        """Atomically replace indexed chunks, advance document metadata, and close the job."""
        from psycopg2.extras import execute_values

        payload = job["payload"] if isinstance(job["payload"], dict) else json.loads(job["payload"])
        chunks = payload["chunks"]
        if len(chunks) != len(vectors):
            raise ValueError("Embedding result count mismatch")
        with cursor(statement_timeout=int(os.getenv("SYNC_STATEMENT_TIMEOUT_SECONDS", "120")) * 1000) as cur:
            cur.execute(
                "SELECT j.payload->>'content_hash' AS content_hash, "
                "(SELECT d.content_hash FROM public.documents d WHERE d.source_id=j.source_id "
                "AND d.external_doc_id=j.external_doc_id AND d.lifecycle_status='active' LIMIT 1) AS indexed_content_hash, "
                "EXISTS (SELECT 1 FROM public.documents d JOIN public.document_chunks c ON c.document_id=d.document_id "
                "WHERE d.source_id=j.source_id AND d.external_doc_id=j.external_doc_id "
                "AND d.lifecycle_status='active') AS has_indexed_chunks "
                "FROM public.embedding_jobs j "
                "JOIN public.embedding_worker_state s ON s.singleton=true "
                "WHERE j.job_id=%s AND j.lease_token=%s AND j.lease_until>now() "
                "AND s.lease_token=%s AND s.lease_until>now() FOR UPDATE OF j,s",
                (job["job_id"], lease_token, lease_token),
            )
            current_job = cur.fetchone()
            if not current_job:
                return -1
            if current_job["content_hash"] != payload.get("content_hash"):
                cur.execute(
                    "UPDATE public.embedding_jobs SET status='pending_embedding',next_attempt_at=now(), "
                    "lease_until=NULL,lease_token=NULL,updated_at=now() WHERE job_id=%s AND lease_token=%s",
                    (job["job_id"], lease_token),
                )
                cur.execute("UPDATE public.embedding_worker_state SET lease_until=NULL,lease_token=NULL,last_worker_status='idle' WHERE singleton=true AND lease_token=%s", (lease_token,))
                return 0
            if (current_job["indexed_content_hash"] is not None
                    and current_job["indexed_content_hash"] != payload.get("content_hash")
                    and current_job["has_indexed_chunks"]):
                # A newer direct sync already committed chunks; this queued
                # payload is obsolete and must not overwrite that document.
                cur.execute(
                    "UPDATE public.embedding_jobs SET status='indexed',lease_until=NULL,lease_token=NULL, "
                    "last_error=NULL,updated_at=now() WHERE job_id=%s AND lease_token=%s",
                    (job["job_id"], lease_token),
                )
                cur.execute("UPDATE public.embedding_worker_state SET lease_until=NULL,lease_token=NULL,last_worker_status='idle',updated_at=now() WHERE singleton=true AND lease_token=%s", (lease_token,))
                return 0
            cur.execute(
                "INSERT INTO public.documents(source_id,external_doc_id,title,source_version,source_updated_at,lifecycle_status,content_hash,source_url) "
                "VALUES(%s,%s,%s,%s,%s,'active',%s,%s) ON CONFLICT(source_id,external_doc_id) DO UPDATE SET "
                "title=EXCLUDED.title,source_version=EXCLUDED.source_version,source_updated_at=EXCLUDED.source_updated_at, "
                "lifecycle_status='active',content_hash=EXCLUDED.content_hash,source_url=EXCLUDED.source_url,indexed_at=now() RETURNING document_id",
                (job["source_id"], job["external_doc_id"], payload["title"], payload["source_version"], payload.get("source_updated_at"), payload["content_hash"], payload["source_url"]),
            )
            document_id = cur.fetchone()["document_id"]
            rows = []
            for chunk, vector in zip(chunks, vectors):
                metadata = dict(chunk["metadata"])
                metadata.update(document_id=str(document_id), source_id=str(job["source_id"]), space_key=payload["space_key"], embedding_model=EMBEDDING_MODEL)
                rows.append((document_id, job["source_id"], payload["space_key"], int(chunk["chunk_index"]), chunk["content"], _vector_literal(vector), _json(metadata)))
            cur.execute("DELETE FROM public.document_chunks WHERE document_id=%s", (document_id,))
            if rows:
                execute_values(cur,
                    "INSERT INTO public.document_chunks(document_id,source_id,space_key,chunk_index,content,embedding,metadata) VALUES %s "
                    "ON CONFLICT(document_id,chunk_index) DO UPDATE SET content=EXCLUDED.content,embedding=EXCLUDED.embedding,metadata=EXCLUDED.metadata",
                    rows, template="(%s,%s,%s,%s,%s,%s::vector,%s)", page_size=100)
            cur.execute("UPDATE public.embedding_jobs SET status='indexed',lease_until=NULL,lease_token=NULL,last_error=NULL,updated_at=now() WHERE job_id=%s AND lease_token=%s", (job["job_id"], lease_token))
            cur.execute("UPDATE public.embedding_worker_state SET lease_until=NULL,lease_token=NULL,last_worker_status='idle',updated_at=now() WHERE singleton=true AND lease_token=%s", (lease_token,))
        return len(rows)

    def complete_embedding_job_if_indexed(self, source_id, external_doc_id: str, content_hash: str) -> bool:
        """Close only an unleased queued job whose exact content is already chunked."""
        with cursor() as cur:
            cur.execute(
                "UPDATE public.embedding_jobs j SET status='indexed',lease_until=NULL,lease_token=NULL,last_error=NULL,updated_at=now() "
                "WHERE j.source_id=%s AND j.external_doc_id=%s AND j.status IN ('pending_embedding','failed') "
                "AND (j.lease_until IS NULL OR j.lease_until<=now()) "
                "AND j.payload->>'content_hash'=%s AND EXISTS ("
                "SELECT 1 FROM public.documents d WHERE d.source_id=j.source_id "
                "AND d.external_doc_id=j.external_doc_id AND d.lifecycle_status='active' "
                "AND d.content_hash=%s AND EXISTS (SELECT 1 FROM public.document_chunks c "
                "WHERE c.document_id=d.document_id))",
                (source_id, external_doc_id, content_hash, content_hash),
            )
            return cur.rowcount > 0

    def release_embedding_worker(self, lease_token: str, status: str = "idle") -> None:
        """Release only the singleton worker lease held by the supplied token."""
        with cursor() as cur:
            cur.execute("UPDATE public.embedding_worker_state SET lease_until=NULL,lease_token=NULL,last_worker_status=%s,updated_at=now() WHERE singleton=true AND lease_token=%s", (status, lease_token))

    def get_documents_for_source(self, source_id) -> dict[str, dict[str, Any]]:
        """Return source documents keyed by external page ID."""
        with cursor() as cur:
            cur.execute(
                "SELECT d.external_doc_id,d.document_id,d.source_version,d.source_updated_at,d.lifecycle_status,d.content_hash,d.title,d.source_url,"
                "COALESCE((SELECT bool_or((c.metadata->>'has_restrictions')::boolean) FROM public.document_chunks c WHERE c.document_id=d.document_id),true) AS has_restrictions,"
                "(SELECT count(*) FROM public.document_chunks c WHERE c.document_id=d.document_id) AS chunk_count,"
                "(SELECT max(CASE WHEN c.metadata->>'source_version' ~ '^[0-9]+$' THEN (c.metadata->>'source_version')::integer END) FROM public.document_chunks c WHERE c.document_id=d.document_id) AS chunk_source_version "
                "FROM public.documents d WHERE d.source_id=%s", (source_id,),
            )
            return {row["external_doc_id"]: row for row in cur.fetchall()}

    def get_documents_for_space(self, space_key: str) -> dict[str, dict[str, Any]]:
        """Read indexed documents for a space without creating a source (dry-run)."""
        with cursor() as cur:
            cur.execute(
                "SELECT d.external_doc_id,d.document_id,d.source_version,d.source_updated_at,d.lifecycle_status,d.content_hash,d.title,d.source_url,"
                "COALESCE((SELECT bool_or((c.metadata->>'has_restrictions')::boolean) FROM public.document_chunks c WHERE c.document_id=d.document_id),true) AS has_restrictions,"
                "(SELECT count(*) FROM public.document_chunks c WHERE c.document_id=d.document_id) AS chunk_count,"
                "(SELECT max(CASE WHEN c.metadata->>'source_version' ~ '^[0-9]+$' THEN (c.metadata->>'source_version')::integer END) FROM public.document_chunks c WHERE c.document_id=d.document_id) AS chunk_source_version "
                "FROM public.documents d JOIN public.knowledge_sources s ON s.source_id=d.source_id WHERE s.provider='confluence' AND upper(s.space_key)=upper(%s)",
                (space_key,),
            )
            return {row["external_doc_id"]: row for row in cur.fetchall()}

    def count_chunks(self, document_id) -> int:
        """Return persisted chunk count for one document."""
        with cursor() as cur:
            cur.execute("SELECT count(*) AS n FROM public.document_chunks WHERE document_id=%s", (document_id,))
            return int(cur.fetchone()["n"])

    def get_document_statuses(self, document_ids: list[str]) -> dict[str, str]:
        """Read lifecycle states for cited document IDs."""
        if not document_ids:
            return {}
        with cursor() as cur:
            cur.execute("SELECT document_id,lifecycle_status FROM public.documents WHERE document_id=ANY(%s::uuid[])", (document_ids,))
            return {str(row["document_id"]): row["lifecycle_status"] for row in cur.fetchall()}

    def count_chunks(self, document_id) -> int:
        """Return persisted chunk count for one document."""
        with cursor() as cur:
            cur.execute("SELECT count(*) AS n FROM public.document_chunks WHERE document_id=%s", (document_id,))
            return int(cur.fetchone()["n"])

    def upsert_document(self, source_id, external_doc_id: str, title: str, source_version: int, source_updated_at, lifecycle_status: str, content_hash: str, source_url: str):
        """Insert or update a Confluence document and return document_id."""
        with cursor() as cur:
            cur.execute(
                "INSERT INTO public.documents(source_id,external_doc_id,title,source_version,source_updated_at,lifecycle_status,content_hash,source_url) "
                "VALUES(%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT(source_id,external_doc_id) DO UPDATE SET "
                "title=EXCLUDED.title,source_version=EXCLUDED.source_version,source_updated_at=EXCLUDED.source_updated_at,"
                "lifecycle_status=EXCLUDED.lifecycle_status,content_hash=EXCLUDED.content_hash,source_url=EXCLUDED.source_url,indexed_at=now() "
                "RETURNING document_id",
                (source_id, external_doc_id, title, source_version, source_updated_at, lifecycle_status, content_hash, source_url),
            )
            return cur.fetchone()["document_id"]

    def update_document_version(self, document_id, title: str, source_version: int, source_updated_at, lifecycle_status: str, content_hash: str | None = None) -> None:
        """Update document metadata without replacing existing chunks."""
        with cursor() as cur:
            cur.execute(
                "UPDATE public.documents SET title=%s,source_version=%s,source_updated_at=%s,lifecycle_status=%s,"
                "content_hash=COALESCE(%s,content_hash),indexed_at=now() WHERE document_id=%s",
                (title, source_version, source_updated_at, lifecycle_status, content_hash, document_id),
            )

    def update_chunk_metadata(self, document_id, metadata_patch: dict[str, Any]) -> None:
        """Merge page metadata into all existing chunks for a document."""
        with cursor() as cur:
            cur.execute(
                "UPDATE public.document_chunks SET metadata=metadata || %s::jsonb WHERE document_id=%s",
                (json.dumps(metadata_patch), document_id),
            )

    def set_document_status(self, document_id, lifecycle_status: str) -> None:
        """Change lifecycle state while preserving the document record."""
        with cursor() as cur:
            cur.execute("UPDATE public.documents SET lifecycle_status=%s WHERE document_id=%s", (lifecycle_status, document_id))

    def delete_document(self, document_id) -> None:
        """Delete a document; its chunks cascade in the database."""
        with cursor() as cur:
            cur.execute("DELETE FROM public.documents WHERE document_id=%s", (document_id,))

    def replace_document_chunks(self, document_id, source_id, space_key: str, chunks_with_embeddings: list[dict[str, Any]]) -> int:
        """Replace chunks for a document atomically using batched execute_values."""
        from psycopg2.extras import execute_values

        rows = []
        for chunk in chunks_with_embeddings:
            metadata = dict(chunk["metadata"])
            metadata.setdefault("document_id", str(document_id))
            metadata.setdefault("source_id", str(source_id))
            metadata.setdefault("space_key", space_key)
            metadata.setdefault("embedding_model", EMBEDDING_MODEL)
            rows.append((document_id, source_id, space_key, int(chunk["chunk_index"]), chunk["content"], _vector_literal(chunk["embedding"]), _json(metadata)))
        with cursor(statement_timeout=int(os.getenv("SYNC_STATEMENT_TIMEOUT_SECONDS", "120")) * 1000) as cur:
            cur.execute("DELETE FROM public.document_chunks WHERE document_id=%s", (document_id,))
            if rows:
                execute_values(
                    cur,
                    "INSERT INTO public.document_chunks(document_id,source_id,space_key,chunk_index,content,embedding,metadata) VALUES %s "
                    "ON CONFLICT(document_id,chunk_index) DO UPDATE SET content=EXCLUDED.content,embedding=EXCLUDED.embedding,metadata=EXCLUDED.metadata",
                    rows, template="(%s,%s,%s,%s,%s,%s::vector,%s)", page_size=100,
                )
        return len(rows)

    def get_cached_permission(self, email: str, space_key: str):
        """Fetch one cached permission row."""
        with cursor() as cur:
            cur.execute("SELECT * FROM public.user_space_permissions WHERE user_email=%s AND space_key=%s", (email, space_key))
            return cur.fetchone()

    def get_cached_permissions(self, email: str, space_keys: list[str]) -> dict[str, dict[str, Any]]:
        """Fetch cached permission rows for all candidate spaces in one query."""
        if not space_keys:
            return {}
        with cursor() as cur:
            cur.execute("SELECT * FROM public.user_space_permissions WHERE user_email=%s AND space_key=ANY(%s::text[])", (email, space_keys))
            return {row["space_key"]: row for row in cur.fetchall()}

    def upsert_permission(self, email: str, space_key: str, can_read: bool, account_id: str | None, expires_at, source: str = "confluence_api") -> None:
        """Insert or update a clean Confluence permission decision."""
        with cursor() as cur:
            cur.execute(
                "INSERT INTO public.user_space_permissions(user_email,space_key,can_read,confluence_account_id,checked_at,expires_at,permission_source) "
                "VALUES(%s,%s,%s,%s,now(),%s,%s) ON CONFLICT(user_email,space_key) DO UPDATE SET "
                "can_read=EXCLUDED.can_read,confluence_account_id=EXCLUDED.confluence_account_id,checked_at=now(),"
                "expires_at=EXCLUDED.expires_at,permission_source=EXCLUDED.permission_source",
                (email, space_key, can_read, account_id, expires_at, source),
            )

    def start_sync_run(self, source_id, trigger_type: str, sync_job_id=None):
        """Create a running sync audit row."""
        with cursor() as cur:
            cur.execute("INSERT INTO public.sync_runs(source_id,trigger_type,status,sync_job_id) VALUES(%s,%s,'running',%s) RETURNING sync_run_id", (source_id, trigger_type, sync_job_id))
            return cur.fetchone()["sync_run_id"]

    def finish_sync_run(self, run_id, status: str, pages_checked: int, pages_changed: int, pages_deleted: int, chunks_upserted: int) -> None:
        """Finish a sync run with per-source counters."""
        with cursor() as cur:
            cur.execute(
                "UPDATE public.sync_runs SET status=%s,pages_checked=%s,pages_changed=%s,pages_deleted=%s,chunks_upserted=%s,finished_at=now() WHERE sync_run_id=%s",
                (status, pages_checked, pages_changed, pages_deleted, chunks_upserted, run_id),
            )

    def find_recent_running_run(self, within_minutes: int = 30):
        """Return a running sync ID started within the allowed age window."""
        with cursor() as cur:
            cur.execute(
                "SELECT sync_run_id FROM public.sync_runs "
                "WHERE status='running' AND started_at >= now() - (%s * INTERVAL '1 minute') "
                "ORDER BY started_at LIMIT 1",
                (within_minutes,),
            )
            row = cur.fetchone()
            return row["sync_run_id"] if row else None

    def latest_sync_runs(self, limit: int = 20) -> list[dict[str, Any]]:
        """Read recent sync audit rows for helper-script reporting."""
        with cursor() as cur:
            cur.execute("SELECT source_id,trigger_type,status,pages_checked,pages_changed,pages_deleted,chunks_upserted,started_at,finished_at FROM public.sync_runs ORDER BY started_at DESC LIMIT %s", (max(1, min(limit, 100)),))
            return cur.fetchall()

    def create_sync_job(self, requested_spaces: list[str], request_key: str, channel_id: str, thread_ts: str) -> tuple[dict[str, Any], bool]:
        """Create a persistent manual job or return the matching active job."""
        with cursor() as cur:
            cur.execute(
                "INSERT INTO public.sync_jobs(request_key,requested_spaces,slack_channel_id,slack_thread_ts) "
                "VALUES(%s,%s,%s,%s) ON CONFLICT(request_key) "
                "WHERE status IN ('queued','running','paused') DO NOTHING RETURNING *",
                (request_key, requested_spaces, channel_id, thread_ts),
            )
            row = cur.fetchone()
            if row:
                return row, True
            cur.execute(
                "SELECT * FROM public.sync_jobs WHERE request_key=%s AND status IN ('queued','running','paused') "
                "ORDER BY created_at DESC LIMIT 1",
                (request_key,),
            )
            return cur.fetchone(), False

    def set_sync_job_message(self, sync_job_id, message_ts: str) -> None:
        """Remember the Slack message that the worker should update."""
        with cursor() as cur:
            cur.execute("UPDATE public.sync_jobs SET slack_progress_ts=%s,updated_at=now() WHERE sync_job_id=%s", (message_ts, sync_job_id))

    def claim_sync_job(self, lease_token: str, lease_seconds: int = 240):
        """Atomically acquire the global worker lease and claim one manual job."""
        with cursor() as cur:
            cur.execute(
                "WITH worker AS (UPDATE public.sync_worker_state SET lease_token=%s,lease_expires_at=now()+(%s * interval '1 second'),updated_at=now() "
                "WHERE singleton=true AND (lease_expires_at IS NULL OR lease_expires_at<=now()) RETURNING lease_token), "
                "candidate AS (SELECT j.sync_job_id,j.status AS previous_status FROM public.sync_jobs j,worker "
                "WHERE (j.status='queued' AND j.next_attempt_at<=now() AND (j.slack_progress_ts IS NOT NULL OR j.created_at<=now()-interval '10 seconds')) "
                "OR (j.status='paused' AND j.next_attempt_at<=now()) "
                "OR (j.status='running' AND (j.lease_expires_at IS NULL OR j.lease_expires_at<=now())) "
                "ORDER BY j.next_attempt_at,j.created_at FOR UPDATE OF j SKIP LOCKED LIMIT 1) "
                "UPDATE public.sync_jobs j SET status='running',stage='starting',lease_token=%s,"
                "lease_expires_at=now()+(%s * interval '1 second'),next_attempt_at=now(),"
                "started_at=COALESCE(j.started_at,now()),updated_at=now() FROM candidate c "
                "WHERE j.sync_job_id=c.sync_job_id RETURNING j.*,c.previous_status AS claimed_from_status",
                (lease_token, lease_seconds, lease_token, lease_seconds),
            )
            row = cur.fetchone()
            if row is None:
                cur.execute("UPDATE public.sync_worker_state SET lease_token=NULL,lease_expires_at=NULL,updated_at=now() WHERE singleton=true AND lease_token=%s", (lease_token,))
            return row

    def renew_sync_job_lease(self, sync_job_id, lease_token: str, lease_seconds: int = 240) -> bool:
        """Renew a sync job lease only while its owner token still matches."""
        with cursor() as cur:
            cur.execute(
                "WITH worker AS (UPDATE public.sync_worker_state SET lease_expires_at=now()+(%s * interval '1 second'),updated_at=now() "
                "WHERE singleton=true AND lease_token=%s AND lease_expires_at>now() RETURNING lease_token) "
                "UPDATE public.sync_jobs SET lease_expires_at=now()+(%s * interval '1 second'),updated_at=now() "
                "WHERE sync_job_id=%s AND status='running' AND lease_token=%s AND lease_expires_at>now() "
                "AND EXISTS(SELECT 1 FROM worker)",
                (lease_seconds, lease_token, lease_seconds, sync_job_id, lease_token),
            )
            return cur.rowcount == 1

    def update_sync_job_progress(self, sync_job_id, lease_token: str, stage: str, progress: dict[str, Any]) -> bool:
        """Persist batch-level progress under the current worker lease."""
        with cursor() as cur:
            cur.execute(
                "UPDATE public.sync_jobs SET stage=%s,progress=%s,updated_at=now() "
                "WHERE sync_job_id=%s AND status='running' AND lease_token=%s AND lease_expires_at>now()",
                (stage, _json(progress), sync_job_id, lease_token),
            )
            return cur.rowcount == 1

    def pause_sync_job(self, sync_job_id, lease_token: str, retry_at, reason: str, stage: str, progress: dict[str, Any]) -> bool:
        """Persist a deferred retry and release the worker lease."""
        with cursor() as cur:
            cur.execute(
                "UPDATE public.sync_jobs SET status='paused',stage=%s,progress=%s,next_attempt_at=%s,last_error=%s,"
                "lease_token=NULL,lease_expires_at=NULL,updated_at=now() WHERE sync_job_id=%s AND lease_token=%s",
                (stage, _json(progress), retry_at, reason[:1000], sync_job_id, lease_token),
            )
            updated = cur.rowcount == 1
            if updated:
                cur.execute("UPDATE public.sync_worker_state SET lease_token=NULL,lease_expires_at=NULL,updated_at=now() WHERE singleton=true AND lease_token=%s", (lease_token,))
            return updated

    def finish_sync_job(self, sync_job_id, lease_token: str, status: str, stage: str, progress: dict[str, Any], error: str | None = None) -> bool:
        """Finish a job and release the lease held by its worker."""
        with cursor() as cur:
            cur.execute(
                "UPDATE public.sync_jobs SET status=%s,stage=%s,progress=%s,last_error=%s,finished_at=now(),updated_at=now(),"
                "lease_token=NULL,lease_expires_at=NULL WHERE sync_job_id=%s AND lease_token=%s",
                (status, stage, _json(progress), error[:1000] if error else None, sync_job_id, lease_token),
            )
            updated = cur.rowcount == 1
            if updated:
                cur.execute("UPDATE public.sync_worker_state SET lease_token=NULL,lease_expires_at=NULL,updated_at=now() WHERE singleton=true AND lease_token=%s", (lease_token,))
            return updated

    def operational_status(self, requested_spaces: list[str] | None = None) -> dict[str, Any]:
        """Read-only aggregate snapshot for authorized operational commands."""
        with cursor() as cur:
            cur.execute(
                "SELECT count(*) FILTER (WHERE lifecycle_status='active') AS active_documents, "
                "count(*) FILTER (WHERE lifecycle_status IS DISTINCT FROM 'active') AS inactive_documents, "
                "count(*) AS total_documents, "
                "count(*) FILTER (WHERE EXISTS (SELECT 1 FROM public.document_chunks c WHERE c.document_id=d.document_id)) AS documents_with_chunks, "
                "count(*) FILTER (WHERE lifecycle_status='active' AND NOT EXISTS (SELECT 1 FROM public.document_chunks c WHERE c.document_id=d.document_id)) AS active_without_chunks "
                "FROM public.documents d"
            )
            documents = cur.fetchone()
            cur.execute(
                "SELECT count(*) AS total_chunks, count(*) FILTER (WHERE embedding IS NOT NULL) AS embedded_chunks, "
                "count(*) FILTER (WHERE embedding IS NULL) AS missing_embeddings FROM public.document_chunks"
            )
            chunks = cur.fetchone()
            cur.execute("SELECT count(*) AS n FROM public.knowledge_sources WHERE provider='confluence'")
            sources = cur.fetchone()
            cur.execute("SELECT status,count(*) AS n FROM public.embedding_jobs GROUP BY status ORDER BY status")
            jobs = cur.fetchall()
            cur.execute(
                "SELECT s.space_key,s.last_synced_at,r.status AS latest_run_status,r.started_at AS latest_run_started_at "
                "FROM public.knowledge_sources s LEFT JOIN LATERAL (SELECT status,started_at FROM public.sync_runs "
                "WHERE source_id=s.source_id ORDER BY started_at DESC LIMIT 1) r ON true "
                "WHERE s.provider='confluence' ORDER BY s.space_key"
            )
            spaces = cur.fetchall()
            cur.execute(
                "WITH requested AS (SELECT upper(unnest(%s::text[])) AS space_key), "
                "sources AS (SELECT source_id,upper(space_key) AS space_key,last_synced_at,last_page_count,last_complete_listing_at,latest_listing_complete,latest_listing_error FROM public.knowledge_sources WHERE provider='confluence'), "
                "space_keys AS (SELECT space_key FROM requested UNION SELECT space_key FROM sources), "
                "space_sources AS (SELECT k.space_key,s.source_id,s.last_synced_at,s.last_page_count,s.last_complete_listing_at,s.latest_listing_complete,s.latest_listing_error FROM space_keys k LEFT JOIN sources s USING(space_key)), "
                "doc_stats AS (SELECT source_id,count(*) AS documents_stored,count(*) FILTER(WHERE lifecycle_status='active') AS active_documents,count(*) FILTER(WHERE lifecycle_status='archived') AS archived_documents,count(*) FILTER(WHERE EXISTS(SELECT 1 FROM public.document_chunks c WHERE c.document_id=d.document_id)) AS documents_with_chunks,count(*) FILTER(WHERE lifecycle_status='active' AND EXISTS(SELECT 1 FROM public.document_chunks c WHERE c.document_id=d.document_id)) AS active_documents_with_chunks FROM public.documents d GROUP BY source_id), "
                "chunk_stats AS (SELECT d.source_id,count(c.document_id) AS total_chunks,count(c.document_id) FILTER(WHERE c.embedding IS NOT NULL) AS embedded_chunks FROM public.documents d LEFT JOIN public.document_chunks c ON c.document_id=d.document_id GROUP BY d.source_id), "
                "embedding_stats AS (SELECT source_id,count(*) FILTER(WHERE status IN ('pending_embedding','partial','embedding')) AS pending_embeddings,count(*) FILTER(WHERE status='failed') AS failed_embeddings FROM public.embedding_jobs GROUP BY source_id) "
                "SELECT ss.space_key,ss.last_synced_at,ss.last_page_count,ss.last_complete_listing_at,ss.latest_listing_complete,ss.latest_listing_error,"
                "COALESCE(ds.documents_stored,0) AS documents_stored,COALESCE(ds.active_documents,0) AS active_documents,COALESCE(ds.archived_documents,0) AS archived_documents,COALESCE(ds.documents_with_chunks,0) AS documents_with_chunks,COALESCE(ds.active_documents_with_chunks,0) AS active_documents_with_chunks,"
                "COALESCE(cs.total_chunks,0) AS total_chunks,COALESCE(cs.embedded_chunks,0) AS embedded_chunks,COALESCE(es.pending_embeddings,0) AS pending_embeddings,COALESCE(es.failed_embeddings,0) AS failed_embeddings,"
                "r.status AS latest_run_status,r.started_at AS latest_run_started_at,job.sync_job_id,job.status AS current_job_status,job.stage AS current_job_stage,job.progress AS current_job_progress,job.next_attempt_at "
                "FROM space_sources ss LEFT JOIN doc_stats ds USING(source_id) LEFT JOIN chunk_stats cs USING(source_id) LEFT JOIN embedding_stats es USING(source_id) "
                "LEFT JOIN LATERAL(SELECT status,started_at FROM public.sync_runs WHERE source_id=ss.source_id ORDER BY started_at DESC LIMIT 1) r ON true "
                "LEFT JOIN LATERAL(SELECT sync_job_id,status,stage,progress,next_attempt_at FROM public.sync_jobs WHERE status IN ('queued','running','paused') AND requested_spaces @> ARRAY[ss.space_key]::text[] ORDER BY created_at DESC LIMIT 1) job ON true "
                "ORDER BY ss.space_key",
                (requested_spaces or [],),
            )
            space_stats = cur.fetchall()
            cur.execute("SELECT status,count(*) AS n FROM public.sync_jobs GROUP BY status ORDER BY status")
            sync_job_counts = cur.fetchall()
            cur.execute(
                "SELECT CASE WHEN lease_expires_at>now() THEN 'running' ELSE 'idle' END AS status,lease_expires_at "
                "FROM public.sync_worker_state WHERE singleton=true"
            )
            sync_worker = cur.fetchone()
            cur.execute(
                "SELECT sync_job_id,requested_spaces,status,stage,progress,next_attempt_at,last_error,created_at,updated_at "
                "FROM public.sync_jobs WHERE status IN ('queued','running','paused','failed') ORDER BY created_at DESC LIMIT 20"
            )
            sync_jobs = cur.fetchall()
        return {
            "documents": documents, "chunks": chunks, "source_count": sources["n"], "jobs": jobs, "spaces": spaces,
            "space_stats": space_stats, "sync_job_counts": sync_job_counts, "sync_worker": sync_worker, "sync_jobs": sync_jobs,
            "configured_spaces": requested_spaces or [],
        }

    def operational_diagnostics(self) -> dict[str, Any]:
        """Read-only details for ingestion and embedding queue diagnosis."""
        with cursor() as cur:
            cur.execute(
                "SELECT s.space_key,count(*) AS n FROM public.documents d JOIN public.knowledge_sources s ON s.source_id=d.source_id "
                "WHERE s.provider='confluence' AND d.lifecycle_status='active' AND NOT EXISTS "
                "(SELECT 1 FROM public.document_chunks c WHERE c.document_id=d.document_id) GROUP BY s.space_key ORDER BY s.space_key"
            )
            missing_by_space = cur.fetchall()
            cur.execute(
                "SELECT s.space_key,d.title,d.external_doc_id FROM public.documents d JOIN public.knowledge_sources s ON s.source_id=d.source_id "
                "WHERE s.provider='confluence' AND d.lifecycle_status='active' AND NOT EXISTS "
                "(SELECT 1 FROM public.document_chunks c WHERE c.document_id=d.document_id) ORDER BY s.space_key,d.title LIMIT 20"
            )
            missing_sample = cur.fetchall()
            cur.execute(
                "SELECT s.space_key,j.status,count(*) AS n FROM public.embedding_jobs j JOIN public.knowledge_sources s ON s.source_id=j.source_id "
                "WHERE s.provider='confluence' GROUP BY s.space_key,j.status ORDER BY s.space_key,j.status"
            )
            jobs_by_space = cur.fetchall()
            cur.execute(
                "SELECT s.space_key,j.external_doc_id,j.attempts,j.last_error FROM public.embedding_jobs j "
                "JOIN public.knowledge_sources s ON s.source_id=j.source_id WHERE s.provider='confluence' AND j.status='failed' "
                "ORDER BY j.updated_at DESC LIMIT 20"
            )
            failed_jobs = cur.fetchall()
            cur.execute(
                "SELECT s.space_key,j.external_doc_id,j.next_attempt_at FROM public.embedding_jobs j "
                "JOIN public.knowledge_sources s ON s.source_id=j.source_id WHERE s.provider='confluence' AND j.status='pending_embedding' "
                "ORDER BY j.next_attempt_at NULLS FIRST LIMIT 20"
            )
            pending_jobs = cur.fetchall()
            cur.execute(
                "SELECT s.space_key,j.external_doc_id,j.status,j.lease_until, "
                "CASE WHEN j.lease_until>now() THEN 'active' ELSE 'expired' END AS lease_state "
                "FROM public.embedding_jobs j JOIN public.knowledge_sources s ON s.source_id=j.source_id "
                "WHERE s.provider='confluence' AND j.lease_until IS NOT NULL ORDER BY j.lease_until DESC LIMIT 20"
            )
            leased_jobs = cur.fetchall()
            cur.execute(
                "SELECT s.space_key,s.last_synced_at,r.status,r.started_at,r.finished_at FROM public.knowledge_sources s "
                "LEFT JOIN LATERAL (SELECT status,started_at,finished_at FROM public.sync_runs WHERE source_id=s.source_id "
                "AND (status='running' OR (status='failed' AND started_at>=now()-interval '24 hours')) "
                "ORDER BY started_at DESC LIMIT 1) r ON true WHERE s.provider='confluence' "
                "ORDER BY s.space_key"
            )
            sync_issues = cur.fetchall()
        return {"missing_by_space": missing_by_space, "missing_sample": missing_sample, "jobs_by_space": jobs_by_space,
                "failed_jobs": failed_jobs, "pending_jobs": pending_jobs, "leased_jobs": leased_jobs, "sync_issues": sync_issues}

    def insert_query_log(self, **values: Any) -> None:
        """Attempt one audit insert; logging failures never change the answer."""
        columns = ("slack_user_email", "question", "generated_answer", "chunks_retrieved", "source_count", "retrieval_score", "cited_document_ids", "latency_ms", "answer_generated", "access_granted")
        try:
            with cursor() as cur:
                cur.execute(
                    "INSERT INTO public.query_logs(" + ",".join(columns) + ") VALUES(" + ",".join(["%s"] * len(columns)) + ")",
                    tuple(values.get(column) for column in columns),
                )
            self.last_query_log_written = True
        except Exception:
            self.last_query_log_written = False
            logger.warning("Query audit logging failed", exc_info=True)

    def search(
        self, query_text: str, top_k: int = 7, allowed_spaces: list[str] | None = None,
        lexical_query_text: str | None = None,
    ) -> list[dict[str, Any]]:
        """Run hybrid RPC retrieval, using equivalent inline SQL only if RPC is absent."""
        if top_k <= 0 or not allowed_spaces:
            return []
        vector = _vector_literal(generate_embeddings([query_text], "RETRIEVAL_QUERY")[0])
        lexical_query = lexical_query_text if lexical_query_text else query_text
        try:
            with cursor() as cur:
                cur.execute(
                    "SELECT content,metadata,score FROM public.match_documents_hybrid(%s::vector,%s::text,%s::integer,%s::text[])",
                    (vector, lexical_query, int(top_k), allowed_spaces),
                )
                rows = cur.fetchall()
            self.last_search_path = "rpc"
            logger.info("Hybrid RPC path used rows=%d", len(rows))
        except StoreUnavailableError as exc:
            missing_rpc = exc.pgcode == "42883" or ("match_documents_hybrid" in str(exc) and "does not exist" in str(exc))
            if not missing_rpc:
                raise
            logger.warning("Hybrid RPC missing; using inline hybrid SQL")
            self.last_search_path = "inline"
            with cursor() as cur:
                cur.execute(
                    "SELECT c.content,c.metadata,(0.70*GREATEST(1-(c.embedding <=> %s::vector),0)+ "
                    "0.30*LEAST(ts_rank_cd(c.search_tsv,plainto_tsquery('english',%s)),1)) AS score "
                    "FROM public.document_chunks c JOIN public.documents d ON d.document_id=c.document_id "
                    "WHERE c.space_key=ANY(%s::text[]) AND d.lifecycle_status='active' AND c.embedding IS NOT NULL "
                    "ORDER BY score DESC LIMIT %s",
                    (vector, lexical_query, allowed_spaces, int(top_k)),
                )
                rows = cur.fetchall()
        results = []
        for row in rows:
            metadata = row["metadata"]
            if not isinstance(metadata, dict):
                metadata = json.loads(metadata)
            results.append({"content": row["content"], "metadata": metadata, "score": float(row["score"])})
        return results


_default_store = None
_store_lock = RLock()


def get_vector_store():
    """Return the configured persistent or explicitly enabled development store."""
    global _default_store
    with _store_lock:
        if _default_store is None:
            if os.getenv("DATABASE_URL"):
                _default_store = PostgresVectorStore()
            elif os.getenv("ALLOW_MEMORY_FALLBACK", "false").lower() == "true":
                _default_store = InMemoryVectorStore()
            else:
                raise StoreUnavailableError("DATABASE_URL is not configured")
        return _default_store
