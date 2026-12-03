"""Text chunking and normalized 384-dimensional Gemini embeddings."""
from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import random
import re
import time
import threading
from datetime import datetime, timedelta, timezone
from dataclasses import dataclass
from email.utils import parsedate_to_datetime
from typing import Iterable
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

logger = logging.getLogger(__name__)
EMBEDDING_MODEL = "gemini-embedding-001"
VECTOR_DIMENSIONS = int(os.getenv("EMBEDDING_DIM", "384"))
EMBEDDING_BATCH_SIZE = max(1, min(100, int(os.getenv("EMBEDDING_BATCH_SIZE", "50"))))
CHUNK_SIZE = 512
CHUNK_OVERLAP = int(os.getenv("CHUNK_OVERLAP", "64"))
_EMBEDDING_LOCK = threading.Lock()
_LAST_EMBEDDING_AT = 0.0
_EMBEDDING_NOT_BEFORE = 0.0
_RECOVERY_STARTED_AT: float | None = None
_RECOVERY_EXHAUSTED = False
_RECOVERY_EXHAUSTION_LOGGED = False
_RECOVERY_429_COUNT = 0
_DAILY_QUOTA_EXHAUSTED = False
@dataclass
class _GeminiKeyState:
    """Process-local health and cooldown state for one configured key slot."""

    fingerprint: str
    invalid: bool = False
    unavailable_until: float = 0.0
    unavailable_reason: str = ""
    failures: int = 0


_GEMINI_KEY_STATES: dict[str, _GeminiKeyState] = {}
_MANUAL_RECOVERY_SCOPES = 0
_STANDALONE_RECOVERY_CALLS = 0
EMBEDDING_CALL_COUNT = 0


def begin_embedding_recovery_window() -> None:
    """Start one shared recovery budget for a sync operation."""
    global _MANUAL_RECOVERY_SCOPES, _RECOVERY_STARTED_AT, _RECOVERY_EXHAUSTED, _RECOVERY_EXHAUSTION_LOGGED, _RECOVERY_429_COUNT, _DAILY_QUOTA_EXHAUSTED
    with _EMBEDDING_LOCK:
        if _MANUAL_RECOVERY_SCOPES == 0 and _STANDALONE_RECOVERY_CALLS == 0:
            _RECOVERY_STARTED_AT = None
            _RECOVERY_EXHAUSTED = False
            _RECOVERY_EXHAUSTION_LOGGED = False
            _RECOVERY_429_COUNT = 0
            _DAILY_QUOTA_EXHAUSTED = False
        _MANUAL_RECOVERY_SCOPES += 1


def end_embedding_recovery_window() -> None:
    """End a sync recovery budget while retaining any still-active cooldown."""
    global _MANUAL_RECOVERY_SCOPES, _RECOVERY_STARTED_AT, _RECOVERY_EXHAUSTED, _RECOVERY_EXHAUSTION_LOGGED, _RECOVERY_429_COUNT, _DAILY_QUOTA_EXHAUSTED
    with _EMBEDDING_LOCK:
        _MANUAL_RECOVERY_SCOPES = max(0, _MANUAL_RECOVERY_SCOPES - 1)
        if _MANUAL_RECOVERY_SCOPES == 0 and _STANDALONE_RECOVERY_CALLS == 0:
            _RECOVERY_STARTED_AT = None
            _RECOVERY_EXHAUSTED = False
            _RECOVERY_EXHAUSTION_LOGGED = False
            _RECOVERY_429_COUNT = 0
            _DAILY_QUOTA_EXHAUSTED = False


def _provider_error_text(exc: Exception) -> str:
    """Collect provider error metadata for classification without logging it."""
    parts = [str(exc), str(getattr(exc, "message", "")), str(getattr(exc, "status", ""))]
    response = getattr(exc, "response", None)
    if response is not None:
        parts.append(str(getattr(response, "text", "")))
        payload = None
        try:
            payload = response.json()
        except Exception:
            payload = getattr(response, "body", None)

        def collect(value, depth=0):
            if depth > 5 or value is None:
                return
            if isinstance(value, dict):
                for item in value.values():
                    collect(item, depth + 1)
            elif isinstance(value, (list, tuple)):
                for item in value:
                    collect(item, depth + 1)
            elif isinstance(value, str):
                parts.append(value)
            else:
                parts.append(str(value))

        collect(payload)
    details = getattr(exc, "details", None)
    if details:
        parts.append(str(details))
    return " ".join(part for part in parts if part)


def _sanitized_provider_error_text(exc: Exception, batch: list[str]) -> str:
    """Return bounded provider diagnostics without credentials or submitted text."""
    message = _provider_error_text(exc)
    for _, api_key in configured_gemini_keys():
        if api_key:
            message = message.replace(api_key, "[redacted]")
    for text in batch:
        if text:
            message = message.replace(text, "[redacted input]")
    message = re.sub(
        r"(?i)(authorization|x-goog-api-key|api[_-]?key)\s*[:=]\s*(?:bearer\s+)?[^\s,;]+",
        r"\1=[redacted]",
        message,
    )
    message = re.sub(r"\s+", " ", message).strip()
    return message[:240] or "No provider message"


def _is_daily_quota_exhausted(exc: Exception) -> bool:
    """Recognize explicit daily quota dimensions, not generic HTTP 429 errors."""
    message = _provider_error_text(exc).lower()
    compact = re.sub(r"[^a-z0-9]", "", message)
    return any(marker in compact for marker in ("dailyquota", "dailylimit", "perday", "requestsperday", "tokensperday", "rpd"))


def is_daily_quota_exhausted() -> bool:
    """Return whether the active process sync has hit Gemini's daily quota."""
    with _EMBEDDING_LOCK:
        return _DAILY_QUOTA_EXHAUSTED


def next_daily_quota_reset() -> datetime:
    """Return the next Pacific midnight as an aware timestamp (DST-safe)."""
    try:
        pacific = ZoneInfo("America/Los_Angeles")
    except ZoneInfoNotFoundError:
        # Windows Python installations may omit the IANA database. Preserve
        # Pacific DST semantics using the US transition dates in that case.
        now_utc = datetime.now(timezone.utc)

        def nth_sunday(year: int, month: int, occurrence: int) -> int:
            first = datetime(year, month, 1).weekday()
            first_sunday = 1 + (6 - first) % 7
            return first_sunday + (occurrence - 1) * 7

        start = datetime(now_utc.year, 3, nth_sunday(now_utc.year, 3, 2), 10, tzinfo=timezone.utc)
        end = datetime(now_utc.year, 11, nth_sunday(now_utc.year, 11, 1), 9, tzinfo=timezone.utc)
        offset = -7 if start <= now_utc < end else -8
        pacific_now = now_utc + timedelta(hours=offset)
        next_day = pacific_now.date().fromordinal(pacific_now.date().toordinal() + 1)
        return datetime.combine(next_day, datetime.min.time(), tzinfo=timezone.utc) - timedelta(hours=offset)
    now = datetime.now(pacific)
    next_day = now.date().fromordinal(now.date().toordinal() + 1)
    return datetime.combine(next_day, datetime.min.time(), tzinfo=pacific).astimezone(timezone.utc)


def _embed_content_with_throttle(client, batch: list[str], task_type: str, types, *, key_slot: str | None = None, api_key: str | None = None):
    """Serialize requests, share 429 cooldowns, and enforce the request interval."""
    if key_slot is not None:
        if not api_key:
            raise _GeminiKeyUnavailable(key_slot, "missing")
        return _embed_content_for_key(client, batch, task_type, types, key_slot, api_key)
    global _LAST_EMBEDDING_AT, _EMBEDDING_NOT_BEFORE, _RECOVERY_STARTED_AT
    global _RECOVERY_EXHAUSTED, _RECOVERY_EXHAUSTION_LOGGED, _RECOVERY_429_COUNT, _DAILY_QUOTA_EXHAUSTED
    interval = max(0.0, float(os.getenv("EMBEDDING_MIN_INTERVAL_SECONDS", "1.0")))
    with _EMBEDDING_LOCK:
        if _DAILY_QUOTA_EXHAUSTED:
            raise EmbeddingUnavailableError("Daily Gemini quota exhausted", daily_quota_exhausted=True)
        if _RECOVERY_EXHAUSTED:
            error = EmbeddingUnavailableError("Embedding recovery budget exhausted")
            error.recovery_budget_exhausted = True
            raise error
        now = time.monotonic()
        cooldown_wait = max(0.0, _EMBEDDING_NOT_BEFORE - now)
        wait_seconds = max(interval - (now - _LAST_EMBEDDING_AT), cooldown_wait, 0.0)
        if wait_seconds:
            if cooldown_wait:
                logger.info("Embedding requests paused")
                recovery_seconds = max(0.0, float(os.getenv("EMBEDDING_MAX_RECOVERY_SECONDS", "300")))
                over_budget = wait_seconds > recovery_seconds or (
                    _RECOVERY_STARTED_AT is not None and now + wait_seconds > _RECOVERY_STARTED_AT + recovery_seconds
                )
                if over_budget:
                    _RECOVERY_EXHAUSTED = True
                    if not _RECOVERY_EXHAUSTION_LOGGED:
                        logger.error("Embedding recovery budget exhausted")
                        logger.warning("Deferring remaining embedding work")
                        _RECOVERY_EXHAUSTION_LOGGED = True
                    error = EmbeddingUnavailableError("Embedding recovery budget exhausted")
                    error.recovery_budget_exhausted = True
                    raise error
            else:
                logger.info("embedding_wait_seconds=%.3f", wait_seconds)
            time.sleep(wait_seconds)
            if cooldown_wait:
                logger.info("Retrying pending embedding")
        _LAST_EMBEDDING_AT = time.monotonic()
        try:
            return client.models.embed_content(
                model=EMBEDDING_MODEL, contents=batch,
                config=types.EmbedContentConfig(output_dimensionality=VECTOR_DIMENSIONS, task_type=task_type),
            )
        except Exception as exc:
            status = _exception_status(exc)
            if status == 429:
                now = time.monotonic()
                _RECOVERY_429_COUNT += 1
                retry_after = _retry_after_seconds(exc) or 0.0
                cooldown = max(0.0, float(os.getenv("EMBEDDING_429_COOLDOWN_SECONDS", "10")), retry_after)
                if _is_daily_quota_exhausted(exc):
                    _RECOVERY_EXHAUSTED = True
                    _DAILY_QUOTA_EXHAUSTED = True
                    if not _RECOVERY_EXHAUSTION_LOGGED:
                        logger.error("Daily Gemini quota exhausted")
                        logger.warning("Deferring remaining embedding work")
                        _RECOVERY_EXHAUSTION_LOGGED = True
                    try:
                        exc.daily_quota_exhausted = True
                        exc.cooldown_seconds = 0.0
                    except Exception:
                        pass
                    raise
                if _RECOVERY_STARTED_AT is None:
                    _RECOVERY_STARTED_AT = now
                recovery_seconds = max(0.0, float(os.getenv("EMBEDDING_MAX_RECOVERY_SECONDS", "300")))
                _EMBEDDING_NOT_BEFORE = max(_EMBEDDING_NOT_BEFORE, now + cooldown)
                exhausted = now >= _RECOVERY_STARTED_AT + recovery_seconds or _EMBEDDING_NOT_BEFORE > _RECOVERY_STARTED_AT + recovery_seconds
                if exhausted:
                    _RECOVERY_EXHAUSTED = True
                    if not _RECOVERY_EXHAUSTION_LOGGED:
                        logger.error("Embedding recovery budget exhausted")
                        logger.warning("Deferring remaining embedding work")
                        _RECOVERY_EXHAUSTION_LOGGED = True
                try:
                    exc.cooldown_seconds = cooldown
                    exc.recovery_429_count = _RECOVERY_429_COUNT
                    exc.recovery_budget_exhausted = exhausted
                except Exception:
                    pass
            raise


def _exception_status(exc: Exception) -> int | None:
    """Extract an HTTP status from Gemini SDK errors without relying on one SDK version."""
    for value in (getattr(exc, "code", None), getattr(exc, "status_code", None)):
        try:
            if value is not None:
                return int(value)
        except (TypeError, ValueError):
            continue
    response = getattr(exc, "response", None)
    value = getattr(response, "status_code", None) or getattr(response, "status", None)
    try:
        return int(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def _retry_after_seconds(exc: Exception) -> float | None:
    """Read Retry-After seconds or HTTP date from common SDK error response shapes."""
    response = getattr(exc, "response", None)
    headers = getattr(response, "headers", None) or getattr(exc, "headers", None)
    if not headers:
        return None
    value = headers.get("Retry-After") or headers.get("retry-after")
    if not value:
        return None
    try:
        return max(0.0, float(value))
    except (TypeError, ValueError):
        try:
            when = parsedate_to_datetime(str(value))
            if when.tzinfo is None:
                when = when.replace(tzinfo=timezone.utc)
            return max(0.0, (when - datetime.now(timezone.utc)).total_seconds())
        except (TypeError, ValueError, OverflowError):
            return None


class _GeminiKeyUnavailable(RuntimeError):
    """Internal signal that a key slot is already cooling down or invalid."""

    def __init__(self, key_slot: str, reason: str, retry_at: float = 0.0):
        super().__init__(f"Gemini {key_slot} key unavailable ({reason})")
        self.key_slot = key_slot
        self.reason = reason
        self.retry_at = retry_at


def configured_gemini_keys() -> list[tuple[str, str]]:
    """Return all configured numbered Gemini keys in numeric order."""
    numbered: list[tuple[int, str, str]] = []
    for name, raw_value in os.environ.items():
        match = re.fullmatch(r"SLACK_API_KEY_(\d+)", name)
        if not match:
            continue
        value = raw_value.strip()
        if not value:
            continue
        number = int(match.group(1))
        slot = {1: "primary", 2: "secondary"}.get(number, f"slot_{number}")
        numbered.append((number, slot, value))
    numbered.sort(key=lambda item: item[0])
    return [(slot, value) for _, slot, value in numbered]


def _key_state_locked(key_slot: str, api_key: str) -> _GeminiKeyState:
    fingerprint = hashlib.sha256(api_key.encode("utf-8")).hexdigest()
    state = _GEMINI_KEY_STATES.get(key_slot)
    if state is None or state.fingerprint != fingerprint:
        state = _GeminiKeyState(fingerprint=fingerprint)
        _GEMINI_KEY_STATES[key_slot] = state
    elif state.unavailable_until and state.unavailable_until <= time.monotonic():
        state.unavailable_until = 0.0
        state.unavailable_reason = ""
    return state


def _classify_gemini_error(exc: Exception) -> str:
    """Classify provider errors without treating every 429 as a daily limit."""
    status = _exception_status(exc)
    compact = re.sub(r"[^a-z0-9]", "", _provider_error_text(exc).lower())
    if _is_daily_quota_exhausted(exc):
        return "daily_quota"
    invalid_markers = ("apikeyinvalid", "invalidapikey", "apikeynotvalid", "keyisinvalid", "invalidcredential")
    if status in (401, 403) or any(marker in compact for marker in invalid_markers):
        return "invalid_key"
    if status == 429 or status in (500, 502, 503, 504):
        return "temporary"
    if status == 400:
        return "bad_request"
    return "other"


def _daily_quota_delay(exc: Exception) -> float:
    """Use provider Retry-After when present, otherwise next Pacific midnight."""
    retry_after = _retry_after_seconds(exc)
    if retry_after is not None:
        return max(1.0, retry_after)
    return max(1.0, (next_daily_quota_reset() - datetime.now(timezone.utc)).total_seconds())


def _mark_key_error_locked(key_slot: str, api_key: str, exc: Exception) -> str:
    """Update one key's availability state while the embedding lock is held."""
    global _RECOVERY_STARTED_AT, _RECOVERY_429_COUNT
    state = _key_state_locked(key_slot, api_key)
    category = _classify_gemini_error(exc)
    now = time.monotonic()
    if category == "daily_quota":
        state.unavailable_reason = category
        state.unavailable_until = now + _daily_quota_delay(exc)
    elif category == "invalid_key":
        state.invalid = True
        state.unavailable_reason = category
        state.unavailable_until = 0.0
    elif category == "temporary":
        state.failures += 1
        if _RECOVERY_STARTED_AT is None:
            _RECOVERY_STARTED_AT = now
        status = _exception_status(exc)
        if status == 429:
            _RECOVERY_429_COUNT += 1
            base = max(0.0, float(os.getenv("EMBEDDING_429_COOLDOWN_SECONDS", "10")))
        else:
            base = max(0.0, float(os.getenv("EMBEDDING_RETRY_BASE_SECONDS", "1")))
        max_recovery = max(0.0, float(os.getenv("EMBEDDING_MAX_RECOVERY_SECONDS", "300")))
        backoff = min(base * (2 ** min(state.failures - 1, 12)), max_recovery)
        backoff += random.uniform(0.0, min(1.0, backoff * 0.2))
        retry_after = _retry_after_seconds(exc) or 0.0
        state.unavailable_until = now + max(backoff, retry_after)
        state.unavailable_reason = "temporary"
    return category


def _embed_content_for_key(client, batch: list[str], task_type: str, types, key_slot: str, api_key: str):
    """Call Gemini under the shared serialized gate and update this key's state."""
    global _LAST_EMBEDDING_AT
    interval = max(0.0, float(os.getenv("EMBEDDING_MIN_INTERVAL_SECONDS", "1.0")))
    with _EMBEDDING_LOCK:
        state = _key_state_locked(key_slot, api_key)
        now = time.monotonic()
        if state.invalid:
            raise _GeminiKeyUnavailable(key_slot, "invalid")
        if state.unavailable_until > now:
            raise _GeminiKeyUnavailable(key_slot, state.unavailable_reason, state.unavailable_until)
        wait_seconds = max(0.0, interval - (now - _LAST_EMBEDDING_AT))
        if wait_seconds:
            time.sleep(wait_seconds)
        _LAST_EMBEDDING_AT = time.monotonic()
        try:
            response = client.models.embed_content(
                model=EMBEDDING_MODEL, contents=batch,
                config=types.EmbedContentConfig(output_dimensionality=VECTOR_DIMENSIONS, task_type=task_type),
            )
        except Exception as exc:
            category = _mark_key_error_locked(key_slot, api_key, exc)
            logger.warning(
                "Gemini embedding key unavailable slot=%s status=%s category=%s exception=%s message=%s",
                key_slot, _exception_status(exc), category, type(exc).__name__,
                _sanitized_provider_error_text(exc, batch),
            )
            raise
        state.failures = 0
        if state.unavailable_reason == "temporary":
            state.unavailable_until = 0.0
            state.unavailable_reason = ""
        return response


class EmbeddingUnavailableError(RuntimeError):
    """Gemini embedding service could not produce a valid vector batch."""

    def __init__(self, message: str, *, daily_quota_exhausted: bool = False, defer_work: bool = False, retry_at: datetime | None = None):
        super().__init__(message)
        self.daily_quota_exhausted = daily_quota_exhausted
        self.defer_work = defer_work
        self.retry_at = retry_at


def reset_embedding_call_count() -> None:
    """Reset the process-local call counter for one diagnostic run."""
    global EMBEDDING_CALL_COUNT
    EMBEDDING_CALL_COUNT = 0


def _normalize(vector: Iterable[float]) -> list[float]:
    """Normalize a vector to unit L2 magnitude and validate its dimension."""
    values = [float(value) for value in vector]
    if len(values) != VECTOR_DIMENSIONS:
        raise ValueError(f"Expected {VECTOR_DIMENSIONS} embedding values, received {len(values)}")
    norm = math.sqrt(sum(value * value for value in values))
    if not norm:
        raise ValueError("Embedding returned a zero vector")
    return [value / norm for value in values]


def chunk_text(text: str, chunk_size: int = CHUNK_SIZE, overlap: int = CHUNK_OVERLAP) -> list[str]:
    """Split text on sentence boundaries with one shared overlap default."""
    if chunk_size <= 0 or overlap < 0 or overlap >= chunk_size:
        raise ValueError("chunk_size must be positive and overlap smaller than chunk_size")
    sentences = [part for part in re.split(r"(?<=[.!?])\s+", " ".join((text or "").split())) if part]
    chunks: list[str] = []
    current: list[str] = []
    count = 0
    for sentence in sentences:
        sentence_count = len(re.findall(r"\w+|[^\w\s]", sentence))
        if current and count + sentence_count > chunk_size:
            chunks.append(" ".join(current))
            tail: list[str] = []
            tail_count = 0
            for previous in reversed(current):
                previous_count = len(re.findall(r"\w+|[^\w\s]", previous))
                if tail_count + previous_count > overlap:
                    break
                tail.insert(0, previous)
                tail_count += previous_count
            current, count = tail, tail_count
        current.append(sentence)
        count += sentence_count
    if current:
        chunks.append(" ".join(current))
    return chunks


def generate_sparse_embeddings(texts: list[str]) -> list[dict[str, float]]:
    """Create normalized term-frequency maps for optional sparse retrieval."""
    output = []
    for text in texts:
        counts: dict[str, float] = {}
        for term in re.findall(r"[\w'-]+", text.lower()):
            counts[term] = counts.get(term, 0.0) + 1.0
        norm = math.sqrt(sum(value * value for value in counts.values())) or 1.0
        output.append({term: value / norm for term, value in counts.items()})
    return output


def _local_embedding(text: str) -> list[float]:
    """Build a deterministic local feature-hash embedding."""
    vector = [0.0] * VECTOR_DIMENSIONS
    terms = re.findall(r"[\w'-]+", text.lower())
    features = terms + [f"{left}_{right}" for left, right in zip(terms, terms[1:])]
    for feature in features:
        digest = hashlib.blake2b(feature.encode("utf-8"), digest_size=8).digest()
        index = int.from_bytes(digest[:4], "little") % VECTOR_DIMENSIONS
        vector[index] += 1.0 if digest[4] & 1 else -1.0
    if not any(vector):
        vector[0] = 1.0
    return _normalize(vector)


def _gemini_vectors(texts: list[str], task_type: str) -> list[list[float]]:
    """Embed with ordered primary/secondary keys and independent cooldown state."""
    global _DAILY_QUOTA_EXHAUSTED
    from google import genai
    from google.genai import types

    keys = configured_gemini_keys()
    if not keys:
        raise RuntimeError("Gemini credentials missing")
    clients = {}
    results: list[list[float]] = []
    for start in range(0, len(texts), EMBEDDING_BATCH_SIZE):
        batch = texts[start:start + EMBEDDING_BATCH_SIZE]
        attempted_non_retryable: set[str] = set()
        while True:
            available: list[tuple[str, str]] = []
            has_daily_block = False
            with _EMBEDDING_LOCK:
                now = time.monotonic()
                recovery_started = _RECOVERY_STARTED_AT
                max_recovery = max(0.0, float(os.getenv("EMBEDDING_MAX_RECOVERY_SECONDS", "300")))
                recovery_expired = recovery_started is not None and now - recovery_started >= max_recovery
                for slot, key in keys:
                    state = _key_state_locked(slot, key)
                    if state.invalid:
                        continue
                    if recovery_expired and state.failures:
                        continue
                    if state.unavailable_until > now:
                        has_daily_block = has_daily_block or state.unavailable_reason == "daily_quota"
                        continue
                    if slot in attempted_non_retryable:
                        continue
                    available.append((slot, key))

            embedded = False
            for key_index, (slot, key) in enumerate(available):
                logger.info("Gemini embedding key selected slot=%s", slot)
                client = clients.get(slot)
                if client is None:
                    try:
                        client = genai.Client(
                            api_key=key,
                            http_options=types.HttpOptions(timeout=15000, retry_options=types.HttpRetryOptions(attempts=1)),
                        )
                        clients[slot] = client
                    except Exception as exc:
                        with _EMBEDDING_LOCK:
                            category = _mark_key_error_locked(slot, key, exc)
                        logger.warning(
                            "Gemini embedding key unavailable slot=%s status=%s category=%s exception=%s message=%s",
                            slot, _exception_status(exc), category, type(exc).__name__,
                            _sanitized_provider_error_text(exc, batch),
                        )
                        if category in {"bad_request", "other"}:
                            attempted_non_retryable.add(slot)
                        has_daily_block = has_daily_block or category == "daily_quota"
                        continue
                try:
                    response = _embed_content_with_throttle(
                        client, batch, task_type, types, key_slot=slot, api_key=key,
                    )
                except _GeminiKeyUnavailable:
                    continue
                except Exception as exc:
                    category = _classify_gemini_error(exc)
                    if category in {"bad_request", "other"}:
                        attempted_non_retryable.add(slot)
                    has_daily_block = has_daily_block or category == "daily_quota"
                    if (
                        slot == "primary"
                        and category == "daily_quota"
                        and any(next_slot == "secondary" for next_slot, _ in available[key_index + 1:])
                    ):
                        logger.info("Primary Gemini key daily quota exhausted; attempting secondary key")
                    continue
                if not response.embeddings or len(response.embeddings) != len(batch):
                    raise RuntimeError("Gemini returned an incomplete embedding batch")
                results.extend(_normalize(item.values) for item in response.embeddings)
                logger.info("Gemini embedding succeeded slot=%s", slot)
                with _EMBEDDING_LOCK:
                    _DAILY_QUOTA_EXHAUSTED = False
                embedded = True
                break
            if embedded:
                break

            with _EMBEDDING_LOCK:
                now = time.monotonic()
                cooldowns = [
                    state.unavailable_until
                    for slot, key in keys
                    for state in [_key_state_locked(slot, key)]
                    if not state.invalid and state.unavailable_until > now and state.unavailable_reason == "temporary"
                ]
                has_daily_block = has_daily_block or any(
                    state.unavailable_reason == "daily_quota" and state.unavailable_until > now
                    for slot, key in keys
                    for state in [_key_state_locked(slot, key)]
                )
                recovery_started = _RECOVERY_STARTED_AT
            max_recovery = max(0.0, float(os.getenv("EMBEDDING_MAX_RECOVERY_SECONDS", "300")))
            wait_seconds = max(0.0, min(cooldowns) - time.monotonic()) if cooldowns else 0.0
            elapsed = time.monotonic() - recovery_started if recovery_started is not None else 0.0
            if cooldowns and wait_seconds <= max(0.0, max_recovery - elapsed):
                logger.info("Gemini keys cooling down; waiting before bounded retry")
                time.sleep(wait_seconds)
                continue
            if has_daily_block:
                with _EMBEDDING_LOCK:
                    _DAILY_QUOTA_EXHAUSTED = True
                logger.error("All usable Gemini embedding keys are unavailable; daily quota blocks at least one key")
                logger.warning("Deferring remaining embedding work")
            if has_daily_block:
                retry_at = next_daily_quota_reset()
            elif cooldowns:
                retry_at = datetime.now(timezone.utc) + timedelta(seconds=max(1.0, wait_seconds))
            else:
                retry_at = datetime.now(timezone.utc) + timedelta(seconds=max(60, int(os.getenv("EMBEDDING_KEY_UNAVAILABLE_RETRY_SECONDS", "3600"))))
            raise EmbeddingUnavailableError(
                "Gemini embedding service is unavailable for the configured keys",
                daily_quota_exhausted=has_daily_block,
                defer_work=True, retry_at=retry_at,
            )
    if len(results) != len(texts):
        raise RuntimeError("Embedding result count mismatch")
    return results


def generate_embeddings(texts: list[str], task_type: str = "RETRIEVAL_DOCUMENT") -> list[list[float]]:
    """Generate task-aware normalized vectors; local hashing is explicit opt-in."""
    if not texts:
        return []
    global EMBEDDING_CALL_COUNT, _RECOVERY_STARTED_AT, _RECOVERY_EXHAUSTED
    global _RECOVERY_EXHAUSTION_LOGGED, _RECOVERY_429_COUNT, _STANDALONE_RECOVERY_CALLS, _DAILY_QUOTA_EXHAUSTED
    standalone_scope = False
    with _EMBEDDING_LOCK:
        if _MANUAL_RECOVERY_SCOPES == 0:
            if _STANDALONE_RECOVERY_CALLS == 0:
                _RECOVERY_STARTED_AT = None
                _RECOVERY_EXHAUSTED = False
                _RECOVERY_EXHAUSTION_LOGGED = False
                _RECOVERY_429_COUNT = 0
            _STANDALONE_RECOVERY_CALLS += 1
            standalone_scope = True
        EMBEDDING_CALL_COUNT += 1
    has_key = bool(configured_gemini_keys())
    try:
        if not has_key:
            raise RuntimeError("Gemini credentials missing")
        return _gemini_vectors(texts, task_type)
    except Exception as exc:
        if isinstance(exc, EmbeddingUnavailableError):
            raise
        if getattr(exc, "daily_quota_exhausted", False) or _DAILY_QUOTA_EXHAUSTED:
            raise EmbeddingUnavailableError("Daily Gemini quota exhausted", daily_quota_exhausted=True, defer_work=True, retry_at=next_daily_quota_reset()) from exc
        if os.getenv("ALLOW_LOCAL_EMBEDDINGS", "false").lower() != "true":
            logger.warning("Embedding unavailable; local fallback disabled")
            raise EmbeddingUnavailableError("Embedding service unavailable") from exc
        logger.warning("Using configured local embeddings after Gemini failure")
        return [_local_embedding(text) for text in texts]
    finally:
        if standalone_scope:
            with _EMBEDDING_LOCK:
                _STANDALONE_RECOVERY_CALLS = max(0, _STANDALONE_RECOVERY_CALLS - 1)
                if _STANDALONE_RECOVERY_CALLS == 0 and _MANUAL_RECOVERY_SCOPES == 0:
                    _RECOVERY_STARTED_AT = None
                    _RECOVERY_EXHAUSTED = False
                    _RECOVERY_EXHAUSTION_LOGGED = False
                    _RECOVERY_429_COUNT = 0
                    _DAILY_QUOTA_EXHAUSTED = False
