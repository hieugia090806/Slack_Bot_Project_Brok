"""Read-only compact report for the normalized Supabase knowledge schema."""
from __future__ import annotations

try:
    from dotenv import load_dotenv

    load_dotenv()
except ImportError:
    pass

from src.db import cursor


def _rows(sql: str, params=()):
    """Execute a read-only report query and return rows."""
    with cursor() as cur:
        cur.execute(sql, params)
        return cur.fetchall()


def main() -> int:
    """Print aggregate counts and recent sync history without user emails."""
    for table in ("knowledge_sources", "documents", "document_chunks"):
        rows = _rows(f"SELECT count(*) AS n FROM public.{table}")
        print(f"{table}={rows[0]['n']}")
    reports = {
        "sources_by_provider": "SELECT provider,count(*) AS n FROM public.knowledge_sources GROUP BY provider ORDER BY provider",
        "documents_by_lifecycle": "SELECT lifecycle_status,count(*) AS n FROM public.documents GROUP BY lifecycle_status ORDER BY lifecycle_status",
        "active_documents": "SELECT count(*) AS n FROM public.documents WHERE lifecycle_status='active'",
        "superseded_documents": "SELECT count(*) AS n FROM public.documents WHERE lifecycle_status='superseded'",
        "documents_without_chunks": "SELECT count(*) AS n FROM public.documents d WHERE NOT EXISTS (SELECT 1 FROM public.document_chunks c WHERE c.document_id=d.document_id)",
        "active_documents_without_chunks": "SELECT count(*) AS n FROM public.documents d WHERE d.lifecycle_status='active' AND NOT EXISTS (SELECT 1 FROM public.document_chunks c WHERE c.document_id=d.document_id)",
        "chunks_per_space": "SELECT space_key,count(*) AS n FROM public.document_chunks GROUP BY space_key ORDER BY space_key",
        "documents_per_space": "SELECT s.space_key,count(*) AS n FROM public.documents d JOIN public.knowledge_sources s ON s.source_id=d.source_id GROUP BY s.space_key ORDER BY s.space_key",
        "latest_sync_runs": "SELECT source_id,trigger_type,status,pages_checked,pages_changed,pages_deleted,chunks_upserted,started_at,finished_at FROM public.sync_runs ORDER BY started_at DESC LIMIT 20",
        "latest_sync_per_workspace": "SELECT DISTINCT ON (s.space_key) s.space_key,r.status,r.pages_checked,r.pages_changed,r.chunks_upserted,r.started_at,r.finished_at FROM public.sync_runs r JOIN public.knowledge_sources s ON s.source_id=r.source_id WHERE s.provider='confluence' ORDER BY s.space_key,r.started_at DESC",
        "latest_discovered_pages": "SELECT COALESCE(sum(pages_checked),0) AS n FROM (SELECT DISTINCT ON (s.space_key) r.pages_checked FROM public.sync_runs r JOIN public.knowledge_sources s ON s.source_id=r.source_id WHERE s.provider='confluence' ORDER BY s.space_key,r.started_at DESC) latest",
        "permissions_summary": "SELECT count(*) FILTER(WHERE expires_at>now()) AS unexpired,count(*) FILTER(WHERE expires_at<=now()) AS expired,count(*) FILTER(WHERE can_read) AS grants,count(*) FILTER(WHERE NOT can_read) AS denials,permission_source,count(*) AS source_count FROM public.user_space_permissions GROUP BY permission_source ORDER BY permission_source",
        "query_logs_summary": "SELECT access_granted,answer_generated,count(*) AS n,avg(latency_ms) AS avg_latency_ms FROM public.query_logs GROUP BY access_granted,answer_generated ORDER BY access_granted,answer_generated",
        "missing_metadata": "SELECT count(*) AS n FROM public.document_chunks WHERE metadata->>'document_id' IS NULL OR metadata->>'page_id' IS NULL OR metadata->>'title' IS NULL OR metadata->>'url' IS NULL OR metadata->>'space_key' IS NULL OR metadata->>'has_restrictions' IS NULL",
        "null_embeddings": "SELECT count(*) AS n FROM public.document_chunks WHERE embedding IS NULL",
        "restriction_counts": "SELECT count(*) FILTER(WHERE metadata->>'has_restrictions'='true') AS restricted,count(*) FILTER(WHERE metadata->>'has_restrictions'='false') AS unrestricted FROM public.document_chunks",
    }
    for label, sql in reports.items():
        print(f"{label}={_rows(sql)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
