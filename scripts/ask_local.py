"""Run the production permission, retrieval, filtering, and answer path locally."""
from __future__ import annotations

import argparse
import time

try:
    from dotenv import load_dotenv

    load_dotenv()
except ImportError:
    pass

from src.permissions import get_permission_service
from src.rag import answer_question
from src.vector_store import get_vector_store


def _mask(email: str) -> str:
    """Mask an email for console output."""
    if "@" not in email:
        return "<empty>" if not email else "<invalid>"
    local, domain = email.split("@", 1)
    return f"{local[:1]}***@{domain}"


def main() -> int:
    """Print a safe summary of one production-path query."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("email")
    parser.add_argument("question")
    parser.add_argument("--show-chunks", action="store_true")
    args = parser.parse_args()
    service = get_permission_service()
    started = time.perf_counter()
    context = service.resolve_request_context(args.email)
    permission_ms = (time.perf_counter() - started) * 1000
    store = get_vector_store()
    search_started = time.perf_counter()
    rows = store.search(args.question, top_k=21, allowed_spaces=context.allowed_spaces) if context.allowed_spaces else []
    search_ms = (time.perf_counter() - search_started) * 1000
    filter_started = time.perf_counter()
    kept = service.filter_chunks(context, rows)
    filter_ms = (time.perf_counter() - filter_started) * 1000
    answer_started = time.perf_counter()
    result = answer_question(args.question, args.email)
    answer_ms = (time.perf_counter() - answer_started) * 1000
    print(f"email={_mask(args.email)} allowed_spaces={context.allowed_spaces} permission_path={context.decision_path}")
    print(f"search_path={getattr(store, 'last_search_path', 'memory/unknown')} rows_before={len(rows)} rows_after={len(kept)} permission_ms={permission_ms:.1f} search_ms={search_ms:.1f} filter_ms={filter_ms:.1f} answer_and_audit_ms={answer_ms:.1f}")
    print(f"answer={result['answer']}")
    for source in result.get("sources", []):
        print(f"citation title={source.get('title')} url={source.get('url')} space={source.get('space')}")
    if args.show_chunks:
        for row in kept:
            metadata = row.get("metadata", {})
            print(f"chunk title={metadata.get('title')} score={row.get('score')}")
    print(f"query_log_written={getattr(store, 'last_query_log_written', 'unknown')}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
