"""Offline checks for embedding worker lease and wake behavior."""
from __future__ import annotations

import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

import scripts.ask as ask_cli
import src.main as worker
import src.vector_store as vector_store
from src.embedding import EmbeddingUnavailableError


class _FakeStore:
    def __init__(self, renew_result=True):
        self.renew_result = renew_result
        self.finished = []
        self.deferred = []
        self.renew_calls = 0

    def renew_embedding_lease(self, job_id, lease_token, lease_seconds):
        self.renew_calls += 1
        return self.renew_result

    def finish_embedding_job(self, job, vectors, lease_token):
        self.finished.append((job, vectors, lease_token))
        return len(vectors)

    def defer_embedding_job(self, *args, **kwargs):
        self.deferred.append((args, kwargs))
        return True


def _job():
    return {
        "job_id": "job-1",
        "payload": {"chunks": [{"content": "local chunk", "metadata": {"page_id": "page-1"}}]},
    }


def test_lease_renews_while_processing_and_stops(monkeypatch):
    monkeypatch.setattr(worker, "_WORKER_RENEW_SECONDS", 0.01)
    store = _FakeStore()
    stop, lost = threading.Event(), threading.Event()
    thread = threading.Thread(target=worker._renew_embedding_lease, args=(store, "job-1", "owner-1", stop, lost))
    thread.start()
    deadline = time.monotonic() + 1
    while store.renew_calls < 2 and time.monotonic() < deadline:
        time.sleep(0.005)
    stop.set()
    thread.join(timeout=1)
    assert store.renew_calls >= 2
    assert not lost.is_set()
    assert not thread.is_alive()


def test_lost_lease_prevents_document_commit(monkeypatch):
    monkeypatch.setattr(worker, "_WORKER_RENEW_SECONDS", 0.01)
    store = _FakeStore(renew_result=False)
    monkeypatch.setattr(worker, "ConfluenceClient", lambda: SimpleNamespace(get_page_restrictions=lambda page_id: False))

    def slow_vectors(*args, **kwargs):
        time.sleep(0.03)
        return [[0.0] * 384]

    monkeypatch.setattr(worker, "generate_embeddings", slow_vectors)
    worker._process_embedding_job(store, _job(), "owner-1")
    assert store.renew_calls >= 1
    assert not store.finished


@pytest.mark.parametrize("fail", [False, True])
def test_worker_stops_renewal_thread_after_success_or_failure(monkeypatch, fail):
    real_thread = threading.Thread
    threads = []

    def capture_thread(*args, **kwargs):
        result = real_thread(*args, **kwargs)
        threads.append(result)
        return result

    monkeypatch.setattr(worker, "Thread", capture_thread)
    monkeypatch.setattr(worker, "ConfluenceClient", lambda: SimpleNamespace(get_page_restrictions=lambda page_id: None))
    monkeypatch.setattr(worker, "_renew_embedding_lease", lambda store, job_id, token, stop, lost, lock: stop.wait(2))
    if fail:
        def fail_embeddings(*args, **kwargs):
            raise EmbeddingUnavailableError("temporary failure")
        monkeypatch.setattr(worker, "generate_embeddings", fail_embeddings)
    else:
        monkeypatch.setattr(worker, "generate_embeddings", lambda *args, **kwargs: [[0.0] * 384])
    store = _FakeStore()
    worker._process_embedding_job(store, _job(), "owner-1")
    assert len(threads) == 1
    assert not threads[0].is_alive()
    assert bool(store.deferred) is fail
    assert bool(store.finished) is not fail


def test_claim_query_includes_expired_leases(monkeypatch):
    class FakeCursor:
        def __init__(self):
            self.statements = []
            self.fetches = 0
            self.rowcount = 1

        def execute(self, statement, parameters=None):
            self.statements.append(statement)

        def fetchone(self):
            self.fetches += 1
            return {"singleton": True} if self.fetches == 1 else {"job_id": "job-1"}

    cursor_obj = FakeCursor()

    class Context:
        def __enter__(self):
            return cursor_obj

        def __exit__(self, *args):
            return False

    monkeypatch.setattr(vector_store, "cursor", lambda **kwargs: Context())
    result = vector_store.PostgresVectorStore().claim_embedding_job("owner-1")
    assert result["job_id"] == "job-1"
    claim_sql = cursor_obj.statements[1]
    assert "status IN ('pending_embedding','partial','failed','embedding')" in claim_sql
    assert "lease_until IS NULL OR lease_until<now()" in claim_sql


def test_scheduler_deduplicates_only_recent_unconfirmed_wakes_and_retries_failed(monkeypatch):
    sql = Path("supabase/setup_embedding_scheduler.sql").read_text(encoding="utf-8")
    assert "q.completed_at IS NULL AND q.requested_at > now()-interval '15 minutes'" in sql
    assert "last_wake_requested_at IS NOT NULL AND last_wake_requested_at >" not in sql
    assert "error_message=r.error_msg" in sql
    assert "timeout_milliseconds := v_http_timeout" in sql
    assert "timed_out=r.timed_out" in sql
    assert "LEAST(120000, COALESCE(v_pg_net_max_timeout, 600000))" in sql
    assert "'0 * * * *'" in sql


def test_local_email_cli_uses_normalized_override(monkeypatch, capsys):
    seen = {}
    monkeypatch.setattr(sys, "argv", ["scripts.ask", "--email", "  User@Example.COM ", "Who?" ])
    monkeypatch.setattr(ask_cli, "get_permission_service", lambda: SimpleNamespace(resolve_request_context=lambda email: (seen.update(email=email) or SimpleNamespace(allowed_spaces=["STUDIO"]))))
    monkeypatch.setattr(ask_cli, "answer_question", lambda question, email: {"answer": "answer", "sources": []})
    assert ask_cli.main() == 0
    assert seen["email"] == "user@example.com"
    assert "local diagnostic override" in capsys.readouterr().out


def test_user_id_cli_retains_slack_lookup(monkeypatch):
    seen = {}

    class FakeSlack:
        def __init__(self, token):
            seen["token"] = token

        def users_info(self, user):
            seen["user"] = user
            return {"user": {"profile": {"email": " Person@Example.com "}}}

    monkeypatch.setitem(sys.modules, "slack_sdk", SimpleNamespace(WebClient=FakeSlack))
    monkeypatch.setenv("SLACK_BOT_TOKEN", "test-token")
    monkeypatch.setattr(sys, "argv", ["scripts.ask", "--user-id", "U123", "Who?"])
    monkeypatch.setattr(ask_cli, "get_permission_service", lambda: SimpleNamespace(resolve_request_context=lambda email: SimpleNamespace(allowed_spaces=["STUDIO"])))
    monkeypatch.setattr(ask_cli, "answer_question", lambda question, email: {"answer": "answer", "sources": []})
    assert ask_cli.main() == 0
    assert seen == {"token": "test-token", "user": "U123"}


def test_email_takes_precedence_when_both_cli_identities_are_given(monkeypatch):
    seen = {}

    class SlackMustNotBeUsed:
        def __init__(self, token):
            raise AssertionError("--email must take precedence over --user-id")

    monkeypatch.setitem(sys.modules, "slack_sdk", SimpleNamespace(WebClient=SlackMustNotBeUsed))
    monkeypatch.setenv("SLACK_BOT_TOKEN", "test-token")
    monkeypatch.setattr(sys, "argv", ["scripts.ask", "--user-id", "U123", "--email", " User@Example.COM ", "Who?"])
    monkeypatch.setattr(ask_cli, "get_permission_service", lambda: SimpleNamespace(resolve_request_context=lambda email: (seen.update(permission_email=email) or SimpleNamespace(allowed_spaces=["STUDIO"]))))
    monkeypatch.setattr(ask_cli, "answer_question", lambda question, email: (seen.update(answer_email=email) or {"answer": "answer", "sources": []}))
    assert ask_cli.main() == 0
    assert seen == {"permission_email": "user@example.com", "answer_email": "user@example.com"}
