"""FastAPI host with resilient database health and non-blocking sync startup."""
from __future__ import annotations

try:
    from dotenv import load_dotenv

    load_dotenv()
except ImportError:
    pass

import asyncio
import hmac
import json
import logging
import os
import time
from concurrent.futures import Future
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from threading import Event, Lock, Thread
from uuid import uuid4

from fastapi import BackgroundTasks, FastAPI, Request
from fastapi.responses import JSONResponse

from scripts.diagnose_gemini_location import run_location_diagnostics
from src.confluence_client import ConfluenceClient
from src.db import StoreUnavailableError, verify_schema
from src.embedding import EmbeddingUnavailableError, generate_embeddings, is_daily_quota_exhausted, next_daily_quota_reset
from src.slack_app import slack_app, slack_handler
from src.sync_jobs import run_sync_job_worker
from src.vector_store import get_vector_store

logger = logging.getLogger(__name__)
_health_lock = Lock()
_last_health_check = 0.0
_health_ok = False
_background_tasks: set[asyncio.Task] = set()
_lazy_sync_lock = Lock()
_last_lazy_sync_check = 0.0
_sync_worker_lock = Lock()


def _retain_task(task: asyncio.Task) -> None:
    """Keep an asyncio background task alive until it completes."""
    _background_tasks.add(task)
    task.add_done_callback(_background_tasks.discard)


def _start_manual_sync_recovery_worker(app: FastAPI) -> None:
    """Start a queue consumer that only recovers explicitly requested manual jobs."""
    with _sync_worker_lock:
        worker = getattr(app.state, "sync_job_worker", None)
        if worker is not None and worker.is_alive():
            return
        stop_event = Event()
        slack_client = getattr(slack_app, "client", None) if slack_app is not None else None
        worker = Thread(
            target=run_sync_job_worker, args=(stop_event, slack_client),
            name="brok-sync-job-worker", daemon=True,
        )
        app.state.sync_job_worker_stop = stop_event
        app.state.sync_job_worker = worker
        worker.start()
        logger.info("Manual sync job recovery worker started")


def _check_db_health(app: FastAPI, force: bool = False) -> bool:
    """Recheck schema at most every thirty seconds and start manual-job recovery."""
    global _last_health_check, _health_ok
    now = time.monotonic()
    with _health_lock:
        if not force and now - _last_health_check < 30:
            return _health_ok
        was_ok = _health_ok
        _last_health_check = now
        try:
            verify_schema()
            _health_ok = True
        except StoreUnavailableError:
            _health_ok = False
            logger.warning("Database health check failed")
        app.state.db_ok = _health_ok
        if _health_ok:
            worker = getattr(app.state, "sync_job_worker", None)
            if was_ok and worker is not None and not worker.is_alive():
                logger.error("Manual sync job worker exited unexpectedly; restarting it")
            _start_manual_sync_recovery_worker(app)
        return _health_ok


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Verify database state and recover only persisted manual jobs."""
    app.state.db_ok = _check_db_health(app, force=True)
    if app.state.db_ok:
        _start_manual_sync_recovery_worker(app)
    try:
        yield
    finally:
        stop_event = getattr(app.state, "sync_job_worker_stop", None)
        worker = getattr(app.state, "sync_job_worker", None)
        if stop_event is not None:
            stop_event.set()
        if worker is not None:
            worker.join(timeout=5)


app = FastAPI(title="Slack RAG Bot (Brok)", version="1.1.0", lifespan=lifespan)
_WORKER_LEASE_SECONDS = 240
_WORKER_RENEW_SECONDS = 60
_WORKER_RENEW_JOIN_SECONDS = 40
_WORKER_MAX_JOBS_PER_INVOCATION = min(25, max(1, int(os.getenv("EMBEDDING_WORKER_MAX_JOBS", "25"))))


def _renew_embedding_lease(store, job_id, lease_token: str, stop: Event, lost: Event, ownership_lock=None) -> None:
    """Renew a claimed job until stopped; any uncertain renewal loses ownership conservatively."""
    ownership_lock = ownership_lock or Lock()
    while not stop.wait(_WORKER_RENEW_SECONDS):
        with ownership_lock:
            if stop.is_set():
                return
            try:
                renewed = store.renew_embedding_lease(job_id, lease_token, _WORKER_LEASE_SECONDS)
            except Exception:
                lost.set()
                logger.warning("Embedding worker lease renewal failed", exc_info=True)
                return
            if not renewed:
                lost.set()
                logger.warning("Embedding worker lease ownership lost")
                return


def _process_embedding_job(store, job: dict, lease_token: str) -> bool:
    """Process one claimed queue job with renewable, owner-checked leases."""
    stop = Event()
    lost = Event()
    ownership_lock = Lock()
    renewal = Thread(target=_renew_embedding_lease, args=(store, job["job_id"], lease_token, stop, lost, ownership_lock), name="brok-lease-renewal", daemon=True)
    renewal.start()
    try:
        payload = job["payload"] if isinstance(job["payload"], dict) else json.loads(job["payload"])
        chunks = payload["chunks"]
        restriction_state = ConfluenceClient().get_page_restrictions(str(chunks[0]["metadata"].get("page_id", ""))) if chunks else None
        for chunk in chunks:
            metadata = chunk["metadata"]
            metadata["restriction_state"] = "restricted" if restriction_state is True else "unrestricted" if restriction_state is False else "unknown"
            metadata["has_restrictions"] = restriction_state if restriction_state is not None else True
        vectors = generate_embeddings([chunk["content"] for chunk in chunks], "RETRIEVAL_DOCUMENT")
        with ownership_lock:
            if lost.is_set():
                return False
            count = store.finish_embedding_job(job, vectors, lease_token)
            stop.set()
        if count < 0:
            logger.warning("Embedding worker stopped after losing lease ownership")
            return False
        logger.info("Embedding worker finished job status=%s chunks=%d", "indexed" if count else "superseded", count)
        return True
    except EmbeddingUnavailableError as exc:
        stop.set()
        renewal.join(timeout=_WORKER_RENEW_JOIN_SECONDS)
        daily = getattr(exc, "daily_quota_exhausted", False) or is_daily_quota_exhausted()
        retry_at = getattr(exc, "retry_at", None) or (next_daily_quota_reset() if daily else datetime.now(timezone.utc) + timedelta(seconds=60))
        store.defer_embedding_job(
            job["job_id"], lease_token,
            "daily quota exhausted" if daily else "temporary embedding unavailability",
            retry_at, global_next_eligible_at=retry_at,
        )
        return False
    except Exception:
        logger.warning("Embedding worker job failed", exc_info=True)
        stop.set()
        renewal.join(timeout=_WORKER_RENEW_JOIN_SECONDS)
        store.defer_embedding_job(job["job_id"], lease_token, "worker processing failed", datetime.now(timezone.utc) + timedelta(minutes=5), status="failed")
        return False
    finally:
        stop.set()
        renewal.join(timeout=_WORKER_RENEW_JOIN_SECONDS)


def _drain_embedding_jobs(store, first_job: dict, first_lease_token: str, max_jobs: int) -> None:
    """Process a bounded sequence of currently eligible jobs under normal leases."""
    job, lease_token = first_job, first_lease_token
    for index in range(max_jobs):
        if not _process_embedding_job(store, job, lease_token):
            return
        if index + 1 >= max_jobs:
            return
        lease_token = str(uuid4())
        try:
            job = store.claim_embedding_job(lease_token, lease_seconds=_WORKER_LEASE_SECONDS)
        except Exception:
            logger.warning("Embedding worker could not claim the next job", exc_info=True)
            return
        if not job:
            return


@app.get("/")
def health_check() -> dict[str, str]:
    """Return basic process health."""
    return {"status": "online", "system": "Brok RAG Backend"}


@app.get("/health")
def health() -> dict[str, object]:
    """Return fast public health and a boolean database status."""
    return {"status": "healthy", "db_ok": _check_db_health(app)}


# Temporary protected diagnostic; remove this route and its Render token after use.
@app.get("/internal/diagnostics/gemini-location", include_in_schema=False)
def gemini_location_diagnostic(request: Request):
    """Run isolated outbound-network and primary-key Gemini probes."""
    response_headers = {"Cache-Control": "no-store"}
    expected = os.getenv("DIAGNOSTIC_TOKEN", "")
    if not expected:
        return JSONResponse(status_code=404, content={"status": "not_found"}, headers=response_headers)
    supplied = request.headers.get("X-Diagnostic-Token", "")
    if not supplied or not hmac.compare_digest(supplied.encode("utf-8"), expected.encode("utf-8")):
        return JSONResponse(status_code=401, content={"status": "unauthorized"}, headers=response_headers)
    try:
        return JSONResponse(content=run_location_diagnostics("primary"), headers=response_headers)
    except Exception as exc:
        logger.error("Gemini location diagnostic failed exception_type=%s", type(exc).__name__)
        return JSONResponse(status_code=503, content={"status": "diagnostic_failed"}, headers=response_headers)


@app.post("/slack/events")
async def slack_events(request: Request):
    """Handle Slack events without triggering automatic synchronization."""
    retry_number = request.headers.get("X-Slack-Retry-Num")
    if retry_number is not None:
        logger.info("Skipped Slack retry retry_num=%s", retry_number)
        return {"ok": True}
    if slack_handler is None:
        return {"ok": False, "error": "Slack adapter unavailable"}
    return await slack_handler.handle(request)


@app.post("/internal/embedding-worker/tick")
def embedding_worker_tick(request: Request, background_tasks: BackgroundTasks):
    """Authenticate, claim work, and enqueue a bounded batch in the background."""
    expected = os.getenv("EMBEDDING_WORKER_SECRET", "")
    supplied = request.headers.get("X-Embedding-Worker-Secret", "")
    if not expected or not hmac.compare_digest(supplied, expected):
        return JSONResponse(status_code=401, content={"status": "unauthorized"})
    try:
        store = get_vector_store()
        lease_token = str(uuid4())
        job = store.claim_embedding_job(lease_token, lease_seconds=_WORKER_LEASE_SECONDS)
    except Exception:
        logger.warning("Embedding worker could not claim a job", exc_info=True)
        return JSONResponse(status_code=503, content={"status": "unavailable"})
    if not job:
        return {"status": "idle"}
    background_tasks.add_task(_drain_embedding_jobs, store, job, lease_token, _WORKER_MAX_JOBS_PER_INVOCATION)
    return JSONResponse(status_code=202, content={"status": "accepted", "job_id": str(job["job_id"]), "max_jobs": _WORKER_MAX_JOBS_PER_INVOCATION})
