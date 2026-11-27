"""Ask the production RAG path by Slack user ID or local diagnostic email.

The --email option is a local diagnostic identity override, not production
authentication. Production Slack requests still resolve identity through Slack.
"""
from __future__ import annotations

import argparse
import os
import sys

try:
    from dotenv import load_dotenv

    load_dotenv()
except ImportError:
    pass

from src.embedding import EmbeddingUnavailableError
from src.permissions import get_permission_service
from src.rag import answer_question


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--user-id", help="Slack user ID; profile email is resolved through Slack")
    parser.add_argument("--email", help="Local diagnostic override only; not production authentication")
    parser.add_argument("question", nargs="+", help="Question text")
    args = parser.parse_args()
    if args.email is None and args.user_id is None:
        parser.error("provide either --user-id or --email")
    try:
        if args.email is not None:
            email = args.email.strip().lower()
            print("Using --email local diagnostic override; this is not production authentication.")
        elif args.user_id is not None:
            token = os.getenv("SLACK_BOT_TOKEN", "").strip()
            if not token:
                print("Slack API error: SLACK_BOT_TOKEN is not configured", file=sys.stderr)
                return 2
            from slack_sdk import WebClient

            response = WebClient(token=token).users_info(user=args.user_id)
            email = (response.get("user", {}).get("profile", {}).get("email") or "").strip().lower()
            if not email:
                print("Slack profile has no verified email; access remains denied", file=sys.stderr)
                return 2
        context = get_permission_service().resolve_request_context(email)
        if not context.allowed_spaces:
            print("No relevant documents found (no authorized Confluence spaces).")
            return 0
        result = answer_question(" ".join(args.question), email)
    except EmbeddingUnavailableError as exc:
        print(f"Embedding error: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    except Exception as exc:
        print(f"RAG/API/database error: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    print(result.get("answer", ""))
    sources = result.get("sources") or []
    if not sources:
        print("No relevant documents found.")
    for source in sources:
        print(f"Source: {source.get('title', 'Untitled')} | {source.get('space_key', source.get('space', ''))} | {source.get('url', '')}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
