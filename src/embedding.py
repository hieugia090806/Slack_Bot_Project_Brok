"""Text chunking and normalized 384-dimensional Gemini embeddings."""
from __future__ import annotations

import hashlib
import logging
import math
import os
import re
import time
import threading
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Iterable
from zoneinfo import ZoneInfo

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


def _is_daily_quota_exhausted(exc: Exception) -> bool:
    """Recognize explicit daily quota messages without logging provider details."""
    message = " ".join((str(exc), str(getattr(exc, "message", "")), str(getattr(exc, "status", "")))).lower()
    compact = re.sub(r"[^a-z0-9]", "", message)
    return any(marker in compact for marker in ("dailyquota", "dailylimit", "perday", "requestsperday", "tokensperday"))


def is_daily_quota_exhausted() -> bool:
    """Return whether the active process sync has hit Gemini's daily quota."""
    with _EMBEDDING_LOCK:
        return _DAILY_QUOTA_EXHAUSTED


def next_daily_quota_reset() -> datetime:
    """Return the next Pacific midnight as an aware timestamp (DST-safe)."""
    now = datetime.now(ZoneInfo("America/Los_Angeles"))
    next_day = now.date().fromordinal(now.date().toordinal() + 1)
    return datetime.combine(next_day, datetime.min.time(), tzinfo=ZoneInfo("America/Los_Angeles")).astimezone(timezone.utc)


def _embed_content_with_throttle(client, batch: list[str], task_type: str, types):
    """Serialize requests, share 429 cooldowns, and enforce the request interval."""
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


class EmbeddingUnavailableError(RuntimeError):
    """Gemini embedding service could not produce a valid vector batch."""

    def __init__(self, message: str, *, daily_quota_exhausted: bool = False):
        super().__init__(message)
        self.daily_quota_exhausted = daily_quota_exhausted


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
    """Call Gemini with a shared 429 cooldown and bounded recovery window."""
    from google import genai
    from google.genai import types

    api_key = os.getenv("SLACK_API_KEY") or os.getenv("GEMINI_API_KEY")
    client = genai.Client(api_key=api_key, http_options=types.HttpOptions(timeout=15000, retry_options=types.HttpRetryOptions(attempts=1)))
    results: list[list[float]] = []
    for start in range(0, len(texts), EMBEDDING_BATCH_SIZE):
        batch = texts[start:start + EMBEDDING_BATCH_SIZE]
        while True:
            try:
                response = _embed_content_with_throttle(client, batch, task_type, types)
                if not response.embeddings or len(response.embeddings) != len(batch):
                    raise RuntimeError("Gemini returned an incomplete embedding batch")
                results.extend(_normalize(item.values) for item in response.embeddings)
                break
            except Exception as exc:
                status = _exception_status(exc)
                if status != 429:
                    raise
                if getattr(exc, "daily_quota_exhausted", False) or _is_daily_quota_exhausted(exc):
                    logger.error("Daily Gemini quota exhausted")
                    logger.warning("Deferring remaining embedding work")
                    raise
                cooldown = float(getattr(exc, "cooldown_seconds", os.getenv("EMBEDDING_429_COOLDOWN_SECONDS", "10")))
                if getattr(exc, "recovery_429_count", 1) == 1:
                    logger.warning("Gemini rate limited. Global cooldown: %.0f seconds", cooldown)
                else:
                    logger.warning("Gemini still rate limited. Starting another cooldown: %.0f seconds", cooldown)
                if getattr(exc, "recovery_budget_exhausted", False):
                    raise
                # The next pass waits on the shared cooldown in the request gate.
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
    has_key = bool(os.getenv("SLACK_API_KEY") or os.getenv("GEMINI_API_KEY"))
    try:
        if not has_key:
            raise RuntimeError("Gemini credentials missing")
        return _gemini_vectors(texts, task_type)
    except Exception as exc:
        if getattr(exc, "daily_quota_exhausted", False) or _DAILY_QUOTA_EXHAUSTED:
            raise EmbeddingUnavailableError("Daily Gemini quota exhausted", daily_quota_exhausted=True) from exc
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
