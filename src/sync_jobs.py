"""Durable execution and Slack progress for manual Confluence sync jobs."""
from __future__ import annotations

import logging
import os
import threading
import time
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from src.formatter import build_slack_blocks
from src.ingestion import SyncPauseRequested, sync_all
from src.vector_store import get_vector_store

logger = logging.getLogger(__name__)


def _progress_text(job: dict, progress: dict, status: str, stage: str, retry_at=None) -> str:
    spaces = progress.get("spaces", {}) if isinstance(progress, dict) else {}
    totals = {name: 0 for name in (
        "pages_discovered", "pages_processed", "new", "changed", "unchanged", "archived",
        "pages_failed", "documents_saved", "chunks_upserted", "embedding_jobs_queued",
    )}
    for state in spaces.values():
        for name in totals:
            totals[name] += int(state.get(name, 0))
    elapsed = max(0, int((datetime.now(timezone.utc) - job["created_at"].astimezone(timezone.utc)).total_seconds()))
    elapsed_text = f"{elapsed // 60:02d}:{elapsed % 60:02d}"
    requested = ", ".join(job.get("requested_spaces") or [])
    checked = totals["pages_processed"]
    current_space = progress.get("current_space")
    current_state = spaces.get(current_space, {}) if current_space else {}
    if current_space:
        current_space_text = current_space
    elif status.lower() == "queued":
        current_space_text = "Waiting for worker"
    else:
        current_space_text = "No space active"
    lines = [
        f"*BROK Sync — {requested}*",
        f"Stage: {stage}",
        f"Current space: {current_space_text}",
        f"Confluence pages discovered: {totals['pages_discovered']}",
        f"Pages checked: {checked} / {totals['pages_discovered']}",
        f"New: {totals['new']} | Changed: {totals['changed']} | Unchanged: {totals['unchanged']} | Archived: {totals['archived']}",
        f"Processed successfully: {max(0, checked - totals['pages_failed'])} | Errors: {totals['pages_failed']}",
        f"Documents saved: {totals['documents_saved']} | Chunks written: {totals['chunks_upserted']}",
        f"Embedding jobs queued: {totals['embedding_jobs_queued']}",
        f"Elapsed: {elapsed_text}",
        f"Status: {status}",
    ]
    if current_state.get("total_batches"):
        lines.append(f"Current batch: {current_state.get('batch', 0)} / {current_state['total_batches']}")
    if retry_at:
        lines.append(f"Next retry: {retry_at.isoformat() if hasattr(retry_at, 'isoformat') else retry_at}")
    return "\n".join(lines)


def _publish_progress(store, client, job: dict, progress: dict, status: str, stage: str, retry_at=None) -> None:
    channel = job.get("slack_channel_id")
    thread_ts = job.get("slack_thread_ts")
    if client is None or not channel or not thread_ts:
        return
    text = _progress_text(job, progress, status, stage, retry_at)
    try:
        message_ts = job.get("slack_progress_ts")
        if message_ts:
            response = client.chat_update(channel=channel, ts=message_ts, text=text, blocks=build_slack_blocks(text, []))
        else:
            response = client.chat_postMessage(channel=channel, thread_ts=thread_ts, text=text, blocks=build_slack_blocks(text, []))
            message_ts = response.get("ts")
            if message_ts:
                store.set_sync_job_message(job["sync_job_id"], message_ts)
                job["slack_progress_ts"] = message_ts
        if response and response.get("ok") is False:
            logger.warning("Sync job Slack progress update rejected job_id=%s", job["sync_job_id"])
    except Exception:
        logger.warning("Sync job Slack progress update failed job_id=%s", job["sync_job_id"], exc_info=True)


def _renew_lease(store, job_id, lease_token: str, stop: threading.Event, lost: threading.Event) -> None:
    lease_seconds = max(60, int(os.getenv("SYNC_JOB_LEASE_SECONDS", "240")))
    interval = max(15, int(os.getenv("SYNC_JOB_HEARTBEAT_SECONDS", "60")))
    while not stop.wait(interval):
        try:
            if not store.renew_sync_job_lease(job_id, lease_token, lease_seconds):
                lost.set()
                logger.error("Sync job lease expired or ownership lost job_id=%s", job_id)
                return
            logger.info("Sync job lease renewed job_id=%s", job_id)
        except Exception:
            lost.set()
            logger.error("Sync job lease renewal failed job_id=%s", job_id, exc_info=True)
            return


def run_sync_job_worker(stop_event: threading.Event, slack_client=None) -> None:
    """Claim manual jobs one at a time, recovering queued and expired work."""
    store = get_vector_store()
    lease_seconds = max(60, int(os.getenv("SYNC_JOB_LEASE_SECONDS", "240")))
    poll_seconds = max(3, int(os.getenv("SYNC_JOB_POLL_SECONDS", "10")))
    progress_interval = max(5, int(os.getenv("SYNC_PROGRESS_UPDATE_SECONDS", "15")))
    while not stop_event.is_set():
        lease_token = str(uuid4())
        try:
            job = store.claim_sync_job(lease_token, lease_seconds)
        except Exception:
            logger.error("Sync worker could not claim a manual job", exc_info=True)
            stop_event.wait(max(poll_seconds, 15))
            continue
        if not job:
            stop_event.wait(poll_seconds)
            continue

        job_id = job["sync_job_id"]
        previous_status = job.get("claimed_from_status")
        recovered = previous_status in {"running", "paused"}
        if previous_status == "running":
            logger.warning("Sync job lease expired; recovering interrupted job job_id=%s", job_id)
        elif recovered:
            logger.info("Sync job resumed after persisted pause job_id=%s", job_id)
        logger.info("Sync job claimed job_id=%s spaces=%s recovered=%s", job_id, job.get("requested_spaces"), recovered)

        progress = job.get("progress") or {}
        if not isinstance(progress, dict):
            progress = {}
        progress.setdefault("spaces", {})
        job["progress"] = progress
        heartbeat_stop = threading.Event()
        lease_lost = threading.Event()
        heartbeat = threading.Thread(
            target=_renew_lease,
            args=(store, job_id, lease_token, heartbeat_stop, lease_lost),
            name=f"brok-sync-lease-{str(job_id)[:8]}", daemon=True,
        )
        heartbeat.start()
        last_slack_update = 0.0
        last_published_space = progress.get("current_space")
        _publish_progress(store, slack_client, job, progress, "Running", "Starting")

        def checkpoint(space_key: str, state: dict, stage: str) -> None:
            nonlocal last_slack_update, last_published_space
            if lease_lost.is_set():
                raise SyncPauseRequested("sync job lease ownership lost", datetime.now(timezone.utc) + timedelta(seconds=120))
            progress["spaces"][space_key] = state
            progress["current_space"] = space_key
            progress["stage"] = stage
            if not store.update_sync_job_progress(job_id, lease_token, stage, progress):
                lease_lost.set()
                raise SyncPauseRequested("sync job lease ownership lost", datetime.now(timezone.utc) + timedelta(seconds=120))
            now = time.monotonic()
            space_changed = space_key != last_published_space
            if space_changed or now - last_slack_update >= progress_interval:
                _publish_progress(store, slack_client, job, progress, "Running", stage)
                last_slack_update = now
                last_published_space = space_key

        sync_context = {"job_id": job_id, "progress": progress, "checkpoint": checkpoint}
        try:
            logger.info("Sync job worker started job_id=%s spaces=%s", job_id, job.get("requested_spaces"))
            result = sync_all(
                trigger="manual", store=store, requested_spaces=job.get("requested_spaces") or [],
                sync_job=sync_context,
            )
            if result.skipped:
                retry_at = datetime.now(timezone.utc) + timedelta(seconds=30)
                raise SyncPauseRequested(result.skip_reason or "sync worker busy", retry_at)
            status = "partial" if result.status == "partial" else "failed" if result.status == "failed" else "completed"
            progress.update({
                "stage": status, "pages_discovered": result.pages_checked,
                "pages_processed": result.pages_processed, "new": result.new,
                "changed": result.changed, "unchanged": result.unchanged,
                "archived": result.archived, "pages_failed": result.pages_failed,
                "documents_saved": result.documents_saved, "chunks_upserted": result.chunks_upserted,
                "embedding_jobs_queued": result.embedding_jobs_queued,
                "errors": result.errors,
            })
            if not store.finish_sync_job(job_id, lease_token, status, status, progress):
                logger.error("Sync job completion lost lease ownership job_id=%s", job_id)
            else:
                job["status"] = status
                logger.info("Sync job completed job_id=%s status=%s pages=%d errors=%d", job_id, status, result.pages_checked, result.errors)
                _publish_progress(store, slack_client, job, progress, status.title(), status)
        except SyncPauseRequested as exc:
            progress.update({"stage": "paused", "retry_at": exc.retry_at.isoformat(), "pause_reason": str(exc)})
            if store.pause_sync_job(job_id, lease_token, exc.retry_at, str(exc), "paused", progress):
                job["status"] = "paused"
                logger.warning("Sync job paused job_id=%s retry_at=%s reason=%s", job_id, exc.retry_at.isoformat(), str(exc))
                _publish_progress(store, slack_client, job, progress, "Paused", "Waiting to retry", exc.retry_at)
            else:
                logger.error("Could not pause sync job because lease ownership was lost job_id=%s", job_id)
        except Exception as exc:
            logger.error("Sync job failed job_id=%s reason=%s", job_id, type(exc).__name__, exc_info=True)
            try:
                store.finish_sync_job(job_id, lease_token, "failed", "failed", progress, str(exc))
            except Exception:
                logger.error("Could not persist failed sync job job_id=%s", job_id, exc_info=True)
            job["status"] = "failed"
            _publish_progress(store, slack_client, job, progress, "Failed", "Failed")
        finally:
            heartbeat_stop.set()
            heartbeat.join(timeout=5)
