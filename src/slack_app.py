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
    if len(parts) == 2 and parts[1].lower() == "full":
        if os.getenv("SYNC_ALLOW_FULL", "false").lower() == "true":
            return "full", None
        return "invalid", None
    if len(parts) == 2:
        return "space", parts[1].upper()
    if len(parts) >= 3 and parts[1].lower() == "page":
        return "page", " ".join(parts[2:])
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
    # Event IDs are stable across Slack delivery retries. Use message identity as
    # a fallback for envelopes without event_id (including direct unit callers).
    key = str(event_id or ":".join((
        str(event.get("channel", "")),
        str(event.get("ts", "")),
        str(event.get("thread_ts", "")),
        str(event.get("user", "")),
    )))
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


def _reply(client, channel: str, thread_ts: str, text: str, sources: list[dict] | None = None) -> None:
    """Post an answer or neutral sync status in the original thread."""
    client.chat_postMessage(channel=channel, thread_ts=thread_ts, text=text, blocks=build_slack_blocks(text, sources or []))
    _mark_thread_participated(channel, thread_ts)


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


def _run_operational_command(client, channel: str, thread_ts: str, email: str, command: str) -> None:
    """Return a read-only operational report to configured administrators."""
    admins = {item.strip().lower() for item in os.getenv("SYNC_ADMIN_EMAILS", "").split(",") if item.strip()}
    if not email or email.strip().lower() not in admins:
        _reply(client, channel, thread_ts, "This operational command is available to configured administrators only.")
        return
    try:
        store = get_vector_store()
        report = store.operational_status() if command == "status" else store.operational_diagnostics()
        response = _format_operational_status(report) if command == "status" else _format_operational_diagnostics(report)
    except Exception as exc:
        logger.warning("Operational report failed command=%s reason=%s", command, type(exc).__name__)
        response = "The operational report is temporarily unavailable because the database could not be queried. Please try again later."
    _reply(client, channel, thread_ts, response)


def _run_manual_sync(client, channel: str, thread_ts: str, user_id: str, email: str, command: tuple[str, str | None]) -> None:
    """Authorize and run one manual sync without returning any document content."""
    global _sync_in_progress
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
    client_api = ConfluenceClient()
    if mode == "space" and value not in allowed:
        _reply(client, channel, thread_ts, neutral)
        return
    if mode == "page":
        try:
            page_id, space_key = client_api.parse_page_ref(value or "")
            if space_key is None:
                space_key = client_api.get_page_space_key(page_id)
            if space_key not in allowed:
                _reply(client, channel, thread_ts, neutral)
                return
        except Exception:
            _reply(client, channel, thread_ts, neutral)
            return
    if mode == "invalid":
        _reply(client, channel, thread_ts, "Usage: sync, sync <SPACEKEY>, sync page <page ID or URL>, or sync full when enabled.")
        return
    with _sync_lock:
        if _sync_in_progress:
            logger.warning("Manual sync blocked by Slack process lock mode=%s user_id=%s", mode, user_id)
            _reply(client, channel, thread_ts, "A Confluence sync is already in progress.")
            return
        _sync_in_progress = True
    try:
        store = get_vector_store()
        recent_run_id = store.find_recent_running_run(30)
        if recent_run_id:
            logger.warning("Manual sync blocked by recent database run run_id=%s mode=%s", recent_run_id, mode)
            _reply(client, channel, thread_ts, "A Confluence sync is already in progress.")
            return
        if not _claim_cooldown(user_id, mode):
            _reply(client, channel, thread_ts, "Manual sync is on cooldown. Please try again shortly.")
            return
        _reply(client, channel, thread_ts, "Confluence sync started. I will post the summary here when it finishes.")
        if mode == "space":
            result = sync_space(value or "", trigger="manual")
        elif mode == "page":
            result = sync_page(value or "", trigger="page")
        else:
            result = sync_all(trigger="manual", full=mode == "full")
        if result.skipped:
            logger.warning("Manual sync blocked by ingestion guard reason=%s mode=%s", result.skip_reason, mode)
        _reply(client, channel, thread_ts, result.summary)
    except Exception as exc:
        logger.warning("Manual sync failed reason=%s", type(exc).__name__)
        _reply(client, channel, thread_ts, "Confluence sync failed. Please try again later.")
    finally:
        with _sync_lock:
            _sync_in_progress = False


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
    thread_context = (
        _build_thread_context(client, channel, thread_ts, current_ts=current_ts)
        if is_thread_followup
        else None
    )
    try:
        result = answer_question(query, email, thread_context=thread_context)
    except Exception:
        logger.warning("Failed to answer Slack query", exc_info=True)
        result = {"answer": "The knowledge base is temporarily unavailable. Please try again later.", "sources": []}
    _reply(client, channel, thread_ts, result.get("answer", "I couldn't generate a response."), result.get("sources", []))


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
    """Schedule stale DB-backed incremental sync without blocking Slack delivery."""
    global _sync_in_progress
    if os.getenv("ENABLE_AUTOMATIC_SYNC", "false").strip().lower() != "true":
        logger.info("Automatic sync disabled; skipped lazy scheduled sync")
        return
    try:
        store = get_vector_store()
        sources = [row for row in store.list_sources() if row.get("provider") == "confluence"]
    except Exception:
        logger.warning("Could not check sync freshness")
        return
    now = datetime.now(timezone.utc)
    interval = int(os.getenv("SYNC_INTERVAL_SECONDS", "10800"))
    configured = set(get_target_spaces())
    indexed = {str(row.get("space_key", "")).upper(): row for row in sources}
    target_spaces = configured or set(indexed)
    stale = not target_spaces or any(space not in indexed for space in target_spaces)
    stamps = [indexed[space].get("last_synced_at") for space in target_spaces if space in indexed]
    if any(stamp is None for stamp in stamps):
        stale = True
    if stamps and not stale:
        oldest = min(stamp.astimezone(timezone.utc) for stamp in stamps)
        stale = (now - oldest).total_seconds() >= interval
    if not stale:
        return
    with _sync_lock:
        if _sync_in_progress:
            return
        _sync_in_progress = True

    def worker() -> None:
        global _sync_in_progress
        try:
            result = sync_all(trigger="scheduled")
            logger.info("Scheduled sync finished summary=%s", result.summary)
        except Exception:
            logger.warning("Scheduled sync failed", exc_info=True)
        finally:
            with _sync_lock:
                _sync_in_progress = False

    try:
        answer_pool.submit(worker)
    except RuntimeError:
        with _sync_lock:
            _sync_in_progress = False
        logger.warning("Could not schedule stale sync")


def schedule_startup_sync():
    """Schedule initial incremental sync on the background worker pool."""
    global _sync_in_progress
    if os.getenv("ENABLE_AUTOMATIC_SYNC", "false").strip().lower() != "true":
        logger.info("Automatic sync disabled; skipped startup sync")
        return None
    with _sync_lock:
        if _sync_in_progress:
            return None
        _sync_in_progress = True

    def worker() -> SyncResult:
        global _sync_in_progress
        try:
            return sync_all(trigger="startup")
        except Exception:
            logger.warning("Startup sync failed", exc_info=True)
            return SyncResult(errors=1)
        finally:
            with _sync_lock:
                _sync_in_progress = False

    try:
        return answer_pool.submit(worker)
    except RuntimeError:
        with _sync_lock:
            _sync_in_progress = False
        logger.warning("Could not schedule startup sync")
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
