"""Read-only Supabase/Confluence diagnostics.

Failures: DB connect/schema failures indicate service or schema problems. A 403
from account lookup usually means token-owner permissions or scopes are insufficient.
An exact email not found can mean profile email visibility or site membership blocked
lookup. Space checks use the homepage as an approximation. No response bodies or
credentials are printed. ``--write-cache`` is the only optional database write.
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import sys
from pathlib import Path
from datetime import datetime, timedelta, timezone
from urllib.parse import urlparse

import requests
from requests.auth import HTTPBasicAuth

try:
    from dotenv import load_dotenv

    load_dotenv()
except ImportError:
    pass

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from src.db import cursor, verify_schema
from src.embedding import generate_embeddings
from src.permissions import ConfluenceCloudChecker, PermissionCheckError, PermissionService, lookup_outcomes
from src.space_config import get_target_spaces
from src.vector_store import get_vector_store

logging.basicConfig(level=logging.WARNING)


def report(name: str, passed: bool, detail: str) -> None:
    """Print one diagnostic result without sensitive values."""
    print(f"{'PASS' if passed else 'FAIL'} {name}: {detail}")


def main() -> int:
    """Run database, Confluence, permission, and hybrid retrieval probes."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("email")
    parser.add_argument("--write-cache", action="store_true")
    parser.add_argument("--slack-user")
    args = parser.parse_args()
    store = None
    try:
        store = get_vector_store()
        with cursor() as cur:
            cur.execute("SELECT 1 AS ok")
            connected = bool(cur.fetchone()["ok"])
        report("database_connect", connected, "connection established")
    except Exception as exc:
        report("database_connect", False, type(exc).__name__)

    schema_ok = False
    try:
        schema_ok = verify_schema()
        report("schema", schema_ok, "required tables/indexes checked; RPC fallback supported")
    except Exception as exc:
        report("schema", False, type(exc).__name__)

    if store is not None:
        for table in ("knowledge_sources", "documents", "document_chunks"):
            try:
                with cursor() as cur:
                    cur.execute(f"SELECT count(*) AS n FROM public.{table}")
                    count = cur.fetchone()["n"]
                report(f"count_{table}", True, str(count))
            except Exception as exc:
                report(f"count_{table}", False, type(exc).__name__)
    else:
        for table in ("knowledge_sources", "documents", "document_chunks"):
            report(f"count_{table}", False, "database unavailable")

    base = os.getenv("CONFLUENCE_URL", "").rstrip("/")
    auth = HTTPBasicAuth(os.getenv("CONFLUENCE_USERNAME", ""), os.getenv("CONFLUENCE_API_TOKEN", ""))
    spaces = get_target_spaces()
    client = ConfluenceCloudChecker()
    if not base or not spaces:
        report("confluence_auth_space", False, "CONFLUENCE_URL or CONFLUENCE_SPACE_KEYS missing")
    else:
        try:
            response = requests.get(base + "/api/v2/spaces", params={"keys": spaces[0], "limit": 1}, auth=auth, timeout=(5, 15))
            report("confluence_auth_space", response.status_code == 200, f"HTTP {response.status_code}")
        except requests.RequestException as exc:
            report("confluence_auth_space", False, type(exc).__name__)

    normalized_email = args.email.strip().lower()
    strategy_results = lookup_outcomes(client, normalized_email)
    account_id = next((outcome.account_id for outcome in strategy_results if outcome.status == "found"), None)
    for outcome in strategy_results:
        label = "PASS" if outcome.status == "found" else "FAIL" if outcome.status == "error" else "INFO"
        detail = f"status={outcome.status}" + (f" HTTP {outcome.status_code}" if outcome.status_code else "")
        report(f"strategy_{outcome.strategy}", label == "PASS", detail) if label != "INFO" else print(f"INFO strategy_{outcome.strategy}: {detail}")
    if os.getenv("CONFLUENCE_LOOKUP_JIRA", "false").lower() != "true":
        print("INFO jira: unavailable (disabled by configuration)")

    static_users = {}
    try:
        static_users = json.loads(os.getenv("USER_SPACE_ACCESS", "") or "{}")
    except ValueError:
        static_users = {}
    static_keys = next((value for key, value in static_users.items() if str(key).strip().lower() == normalized_email), []) if isinstance(static_users, dict) else []
    candidates = sorted(set(spaces) | {str(row.get("space_key", "")).upper() for row in (store.list_sources() if store else []) if row.get("provider") == "confluence"})
    static_grants = sorted(set(map(str.upper, static_keys)) & set(candidates)) if isinstance(static_keys, list) else []
    print(f"{'PASS' if static_grants else 'INFO'} static_fallback: configured={'yes' if bool(static_grants) else 'no'} candidate_spaces={static_grants}")

    allowed_spaces: list[str] = []
    decision_path = "none"
    try:
        context = PermissionService(store=store, checker=client).resolve_request_context(normalized_email) if store else None
        if context:
            allowed_spaces = context.allowed_spaces
            decision_path = context.decision_path
    except Exception as exc:
        report("effective_decision", False, type(exc).__name__)
    print(f"{'PASS' if allowed_spaces else 'FAIL'} effective_decision: allowed_spaces={allowed_spaces} path={decision_path}")

    if account_id and spaces:
        try:
            client.can_read_space(account_id, spaces[0])
            report("permission_endpoint_rights", True, "clean answer")
        except PermissionCheckError as exc:
            reason = "token_unauthorized" if exc.status_code in (401, 403) else "transient" if exc.status_code == 429 or (exc.status_code and exc.status_code >= 500) else "error"
            report("permission_endpoint_rights", False, f"{reason} HTTP {exc.status_code or 'transport'}")
    else:
        print("INFO permission_endpoint_rights: skipped (no accountId)")

    if spaces:
        try:
            from src.confluence_client import ConfluenceClient
            confluence = ConfluenceClient()
            space_id = confluence.get_space_id(spaces[0])
            sample, complete = confluence.list_pages(space_id, "current")
            cache = {}
            for page in sample[:5]:
                state = confluence.get_page_restrictions(str(page["id"]), cache)
                label = "unknown" if state is None else "restricted" if state else "unrestricted"
                print(f"INFO restrictions_sample page_id={page['id']} state={label}")
        except Exception as exc:
            report("restrictions_sample", False, type(exc).__name__)

    if args.write_cache and store is not None and account_id:
        try:
            expires = datetime.now(timezone.utc) + timedelta(seconds=60)
            for space_key in allowed_spaces:
                store.upsert_permission(normalized_email, space_key, True, account_id, expires, "diagnostic")
            report("optional_cache_write", True, f"wrote {len(allowed_spaces)} short-lived grants")
        except Exception as exc:
            report("optional_cache_write", False, type(exc).__name__)

    try:
        if store is None or not allowed_spaces:
            report("hybrid_search", False, "database unavailable or no permitted spaces")
        else:
            generate_embeddings(["diagnostic query"], "RETRIEVAL_QUERY")
            results = store.search("diagnostic query", top_k=1, allowed_spaces=allowed_spaces)
            path = getattr(store, "last_search_path", "memory/unknown")
            report("hybrid_search", True, f"returned {len(results)} row(s); path={path}")
    except Exception as exc:
        report("hybrid_search", False, type(exc).__name__)
    if args.slack_user and os.getenv("SLACK_BOT_TOKEN"):
        headers = {"Authorization": f"Bearer {os.getenv('SLACK_BOT_TOKEN')}"}
        try:
            auth_result = requests.post("https://slack.com/api/auth.test", headers=headers, timeout=(5, 15)).json()
            user_result = requests.get("https://slack.com/api/users.info", headers=headers, params={"user": args.slack_user}, timeout=(5, 15)).json()
            slack_email = user_result.get("user", {}).get("profile", {}).get("email", "") if user_result.get("ok") else ""
            print(f"INFO slack_identity: email_returned={'yes' if slack_email else 'no'} matches_argument={'yes' if slack_email.strip().lower() == normalized_email else 'no'} auth_test={'ok' if auth_result.get('ok') else 'failed'}")
        except Exception as exc:
            report("slack_identity", False, type(exc).__name__)
    return 0 if allowed_spaces else 1


if __name__ == "__main__":
    raise SystemExit(main())
