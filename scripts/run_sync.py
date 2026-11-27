"""Run a controlled local Confluence sync or zero-write dry run."""
from __future__ import annotations

import argparse
import logging
import time

try:
    from dotenv import load_dotenv

    load_dotenv()
except ImportError:
    pass

from src import embedding
from src.ingestion import sync_all, sync_page, sync_space
from src.vector_store import get_vector_store


def main() -> int:
    """Parse sync options and report only counters and audit identifiers."""
    parser = argparse.ArgumentParser(description=__doc__)
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument("--space")
    target.add_argument("--all", action="store_true")
    target.add_argument("--page")
    parser.add_argument("--full", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--trigger", default="manual")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    embedding.reset_embedding_call_count()
    started = time.monotonic()
    store = get_vector_store()
    if args.page:
        result = sync_page(args.page, trigger=args.trigger, full=args.full, store=store)
    elif args.space:
        result = sync_space(args.space.upper(), trigger=args.trigger, full=args.full, store=store, dry_run=args.dry_run)
    else:
        result = sync_all(trigger=args.trigger, full=args.full, store=store, dry_run=args.dry_run)
    print(result.summary)
    print(f"spaces={','.join(result.spaces)} status={result.status} workspace_statuses={result.workspace_statuses} pages={result.pages_checked} new={result.new} changed={result.changed} unchanged={result.unchanged} archived={result.archived} would_delete={result.deleted} restricted={result.restricted} unrestricted={result.unrestricted} unknown={result.unknown} pages_failed={result.pages_failed} errors={result.errors}")
    print(f"embedding_calls={embedding.EMBEDDING_CALL_COUNT} duration_seconds={time.monotonic() - started:.2f}")
    if not args.dry_run and hasattr(store, "latest_sync_runs"):
        print(f"sync_runs={store.latest_sync_runs(len(result.spaces))}")
    return 0 if result.errors == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
