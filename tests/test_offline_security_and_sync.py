"""Offline tests for permission decisions, parsing, and incremental logic."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from types import SimpleNamespace
import hashlib
import sys
import threading
import time
import types

import pytest

from src import embedding, ingestion
from src.confluence_client import ConfluenceClient
from src.ingestion import SyncResult, _process_page, _sync_space_dry_run, _sync_space_impl, decide_page_action, documents_to_prune, sync_all
from src.permissions import ConfluenceCloudChecker, LookupOutcome, PermissionCheckError, PermissionContext, PermissionService, lookup_outcomes
from src.slack_app import parse_sync_command


class FakeStore:
    """In-memory permission repository fake."""

    def __init__(self, cached=None):
        self.cached = cached or {}
        self.sources = [{"provider": "confluence", "space_key": "ENG"}, {"provider": "confluence", "space_key": "OPS"}]
        self.writes = []
        self.cache_reads = 0

    def list_sources(self):
        return self.sources

    def get_cached_permissions(self, email, spaces):
        self.cache_reads += 1
        return {key: self.cached[key] for key in spaces if key in self.cached}

    def upsert_permission(self, *args):
        self.writes.append(args)


class FakeChecker:
    """Configurable checker fake."""

    def __init__(self, space_result=True, error=False, page_result=False):
        self.space_result = space_result
        self.error = error
        self.page_result = page_result
        self.lookups = 0
        self.space_checks = 0

    def resolve_account_id(self, email):
        self.lookups += 1
        return "acct-test"

    def can_read_space(self, account_id, space_key):
        self.space_checks += 1
        if self.error:
            raise PermissionCheckError("timeout")
        return self.space_result

    def can_read_page(self, account_id, page_id):
        if self.error:
            raise PermissionCheckError("timeout")
        return self.page_result


def test_empty_email_fails_closed_without_store_reads():
    store = FakeStore()
    service = PermissionService(store, FakeChecker())
    assert service.resolve_request_context(" ").allowed_spaces == []
    assert store.cache_reads == 0


def test_permission_error_is_not_cached(monkeypatch):
    monkeypatch.setenv("CONFLUENCE_SPACE_KEYS", "")
    monkeypatch.setenv("CONFLUENCE_SPACE_KEY", "")
    store = FakeStore()
    service = PermissionService(store, FakeChecker(error=True))
    context = service.resolve_request_context("person@example.com")
    assert context.allowed_spaces == []
    assert store.writes == []
    assert context.stats["errors"] == 2


def test_clean_denial_is_cached(monkeypatch):
    monkeypatch.setenv("CONFLUENCE_SPACE_KEYS", "")
    monkeypatch.setenv("CONFLUENCE_SPACE_KEY", "")
    store = FakeStore()
    service = PermissionService(store, FakeChecker(space_result=False))
    context = service.resolve_request_context("person@example.com")
    assert context.allowed_spaces == []
    assert len(store.writes) == 2
    assert all(row[2] is False for row in store.writes)


def test_unexpired_cache_precedes_live_check(monkeypatch):
    monkeypatch.setenv("CONFLUENCE_SPACE_KEYS", "")
    monkeypatch.setenv("CONFLUENCE_SPACE_KEY", "")
    now = datetime.now(timezone.utc)
    cached = {space: {"expires_at": now + timedelta(minutes=5), "can_read": space == "ENG", "confluence_account_id": "acct-test"} for space in ("ENG", "OPS")}
    checker = FakeChecker()
    context = PermissionService(FakeStore(cached), checker).resolve_request_context("person@example.com")
    assert context.allowed_spaces == ["ENG"]
    assert checker.lookups == 0
    assert checker.space_checks == 0
    assert context.stats["cache_hits"] == 2


def test_sync_parser_matches_only_first_token_and_supported_forms(monkeypatch):
    assert parse_sync_command("how does sync work?") is None
    assert parse_sync_command("please sync") is None
    assert parse_sync_command("sync") == ("all", None)
    assert parse_sync_command("sync ENG") == ("space", "ENG")
    assert parse_sync_command("sync page https://example.atlassian.net/wiki/spaces/ENG/pages/123") == ("page", "https://example.atlassian.net/wiki/spaces/ENG/pages/123")
    assert parse_sync_command("sync full") == ("invalid", None)
    monkeypatch.setenv("SYNC_ALLOW_FULL", "true")
    assert parse_sync_command("sync full") == ("full", None)


def test_missing_restriction_metadata_requires_live_page_check(monkeypatch):
    monkeypatch.setenv("PAGE_CHECK_MODE", "restricted_only")
    service = PermissionService(FakeStore(), FakeChecker(page_result=False))
    context = PermissionContext("person@example.com", ["ENG"], "acct-test")
    chunks = [{"metadata": {"space_key": "ENG", "page_id": "unknown-page"}}]
    assert service.filter_chunks(context, chunks) == []


def test_incremental_decisions_cover_new_changed_unchanged_and_archive():
    existing = {"source_version": 2, "source_updated_at": "2026-01-01", "lifecycle_status": "active"}
    assert decide_page_action(None, {"status": "current"}) == "new"
    assert decide_page_action(existing, {"status": "current", "version": 3}) == "changed"
    assert decide_page_action(existing, {"status": "current", "version": 2}) == "unchanged"
    assert decide_page_action(existing, {"status": "archived"}) == "archive"
    assert decide_page_action({**existing, "lifecycle_status": "archived"}, {"status": "current", "version": 2}) == "changed"


def test_missing_documents_pruned_only_after_complete_listing():
    existing = {"one", "two"}
    listed = {"one"}
    assert documents_to_prune(existing, listed, True) == {"two"}
    assert documents_to_prune(existing, listed, False) == set()


def test_lookup_overrides_precede_network_and_are_normalized(monkeypatch):
    monkeypatch.setenv("CONFLUENCE_ACCOUNT_ID_OVERRIDES", '{"Person@Example.com":"acct-override"}')
    checker = ConfluenceCloudChecker()
    checker.lookup_group_members = lambda email: pytest.fail("network strategy should not run")
    assert lookup_outcomes(checker, "person@example.com")[0] == LookupOutcome("override", "found", "acct-override")


def test_lookup_jira_404_is_unavailable(monkeypatch):
    monkeypatch.setenv("CONFLUENCE_LOOKUP_JIRA", "true")
    checker = ConfluenceCloudChecker()
    checker.lookup_group_members = lambda email: (None, "unavailable", None)
    checker.lookup_org_user = lambda email: (None, "unavailable", None)
    checker._identity_request = lambda *args, **kwargs: (None, "unavailable", 404)
    assert checker.lookup_jira_user("person@example.com") == (None, "unavailable", 404)


def test_lookup_error_and_not_found_are_process_local_negative_cached(monkeypatch):
    from src import permissions

    permissions._LOOKUP_CACHE.clear()
    monkeypatch.delenv("CONFLUENCE_ACCOUNT_ID_OVERRIDES", raising=False)
    checker = ConfluenceCloudChecker()
    calls = []
    checker.lookup_group_members = lambda email: (calls.append("group") or (None, "error", None))
    checker.lookup_org_user = lambda email: (None, "unavailable", None)
    checker.lookup_jira_user = lambda email: (None, "unavailable", None)
    first = lookup_outcomes(checker, "error@example.com")
    second = lookup_outcomes(checker, "error@example.com")
    assert any(row.status == "error" for row in first)
    assert second[0].strategy == "lookup_cache"
    assert calls == ["group"]

    permissions._LOOKUP_CACHE.clear()
    checker.lookup_group_members = lambda email: (None, "not_found", None)
    first = lookup_outcomes(checker, "absent@example.com")
    second = lookup_outcomes(checker, "absent@example.com")
    assert all(row.status in {"not_found", "unavailable"} for row in first)
    assert second[0].strategy == "lookup_cache"


def test_static_fallback_is_intersected_and_does_not_override_clean_denial(monkeypatch):
    monkeypatch.setenv("CONFLUENCE_SPACE_KEYS", "ENG,CONFIGURED")
    monkeypatch.setenv("USER_SPACE_ACCESS", '{"person@example.com":["eng","OTHER"]}')
    store = FakeStore()
    store.sources = []

    class NotFound(FakeChecker):
        def resolve_account_id(self, email):
            return None

    context = PermissionService(store, NotFound()).resolve_request_context("person@example.com")
    assert context.allowed_spaces == ["ENG"]
    assert context.decision_path == "static_env"
    assert any(row[2] is True and row[3] is None and row[5] == "static_env" for row in store.writes)

    monkeypatch.setenv("CONFLUENCE_SPACE_KEYS", "ENG")
    store = FakeStore()
    store.sources = [{"provider": "confluence", "space_key": "ENG"}]
    context = PermissionService(store, FakeChecker(space_result=False)).resolve_request_context("person@example.com")
    assert context.allowed_spaces == []


def test_static_users_keep_only_explicit_unrestricted_chunks(monkeypatch):
    monkeypatch.setenv("PAGE_CHECK_MODE", "all_candidates")
    service = PermissionService(FakeStore(), FakeChecker())
    context = PermissionContext("person@example.com", ["ENG"], None, decision_path="static_env")
    chunks = [
        {"metadata": {"space_key": "ENG", "page_id": "1", "has_restrictions": False}},
        {"metadata": {"space_key": "ENG", "page_id": "2", "has_restrictions": True}},
        {"metadata": {"space_key": "ENG", "page_id": "3"}},
    ]
    assert service.filter_chunks(context, chunks) == [chunks[0]]


def test_candidate_spaces_include_configured_keys_when_store_empty(monkeypatch):
    monkeypatch.setenv("CONFLUENCE_SPACE_KEYS", "one,two")
    store = FakeStore()
    store.sources = []
    store.cached = {key: {"expires_at": datetime.now(timezone.utc) + timedelta(minutes=2), "can_read": True, "confluence_account_id": None} for key in ("ONE", "TWO")}
    context = PermissionService(store, FakeChecker()).resolve_request_context("person@example.com")
    assert context.allowed_spaces == ["ONE", "TWO"]


def test_superseded_unchanged_is_not_reprocessed():
    existing = {"source_version": 3, "source_updated_at": "2026-01-01", "lifecycle_status": "superseded"}
    page = {"status": "current", "version": 3, "updated_at": "2026-01-01"}
    assert decide_page_action(existing, page) == "unchanged"
    assert decide_page_action(existing, {**page, "version": 4}) == "changed"


def test_sync_result_skips_have_clear_summaries():
    assert SyncResult(skipped=True, skip_reason="sync already running").summary == "A sync is already running; nothing was started."
    assert SyncResult(skipped=True, skip_reason="no spaces configured").summary == "Sync skipped: no spaces configured."
    assert "already up to date" in SyncResult(pages_checked=2, unchanged=2).summary


def test_dry_run_has_no_store_writes_and_counts_restrictions():
    class DryStore:
        def __init__(self):
            self.writes = []

        def get_documents_for_space(self, space_key):
            return {}

    class DryClient:
        def get_space_id(self, space_key):
            return "space-id"

        def list_pages(self, space_id, status):
            if status == "current":
                return ([{"id": "1", "status": "current", "version": 1}], True)
            return ([], True)

        def get_page_restrictions(self, page_id, cache):
            return False

    store = DryStore()
    result = _sync_space_dry_run("ENG", store=store, client=DryClient())
    assert result.new == 1
    assert result.unrestricted == 1
    assert store.writes == []


def test_run_category_pass_does_not_reference_failure_locals():
    from test_bot import run_category

    result = run_category("unit", [("case",)], lambda _: {"ok": True, "detail": "ok", "subtag": "PASS"})
    assert result["passed"] == 1
    assert result["failures"] == []


def _install_fake_gemini(monkeypatch, outcomes):
    """Install an offline Google GenAI fake for embedding retry tests."""
    monkeypatch.delenv("SLACK_API_KEY_2", raising=False)
    embedding._LAST_EMBEDDING_AT = 0.0
    embedding._EMBEDDING_NOT_BEFORE = 0.0
    embedding._RECOVERY_STARTED_AT = None
    embedding._RECOVERY_EXHAUSTED = False
    embedding._RECOVERY_EXHAUSTION_LOGGED = False
    embedding._RECOVERY_429_COUNT = 0
    embedding._GEMINI_KEY_STATES.clear()
    class Models:
        def __init__(self):
            self.calls = 0

        def embed_content(self, **kwargs):
            self.calls += 1
            outcome = outcomes.pop(0)
            if isinstance(outcome, Exception):
                raise outcome
            return SimpleNamespace(embeddings=[SimpleNamespace(values=[1.0] + [0.0] * (embedding.VECTOR_DIMENSIONS - 1)) for _ in kwargs["contents"]])

    models = Models()
    genai = types.ModuleType("google.genai")
    genai.Client = lambda **kwargs: SimpleNamespace(models=models)
    google = types.ModuleType("google")
    google.__path__ = []
    google.genai = genai
    google_types = types.ModuleType("google.genai.types")
    google_types.HttpOptions = lambda **kwargs: kwargs
    google_types.HttpRetryOptions = lambda **kwargs: kwargs
    google_types.EmbedContentConfig = lambda **kwargs: kwargs
    monkeypatch.setitem(sys.modules, "google", google)
    monkeypatch.setitem(sys.modules, "google.genai", genai)
    monkeypatch.setitem(sys.modules, "google.genai.types", google_types)
    return models


class FakeEmbeddingApiError(Exception):
    def __init__(self, status, retry_after=None, message=""):
        super().__init__(f"HTTP {status} {message}")
        self.code = status
        self.message = message
        self.response = SimpleNamespace(headers={"Retry-After": str(retry_after)} if retry_after is not None else {})


def test_gemini_429_honors_retry_after(monkeypatch):
    monkeypatch.setenv("SLACK_API_KEY_1", "fake")
    monkeypatch.setenv("EMBEDDING_MIN_INTERVAL_SECONDS", "0")
    monkeypatch.setenv("EMBEDDING_429_COOLDOWN_SECONDS", "10")
    monkeypatch.setenv("EMBEDDING_MAX_RECOVERY_SECONDS", "300")
    clock = [100.0]
    sleeps = []

    def sleep(seconds):
        sleeps.append(seconds)
        clock[0] += seconds

    monkeypatch.setattr(embedding.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(embedding.time, "sleep", sleep)
    _install_fake_gemini(monkeypatch, [FakeEmbeddingApiError(429, 15), object()])
    vectors = embedding._gemini_vectors(["text"], "RETRIEVAL_DOCUMENT")
    assert len(vectors) == 1
    assert sleeps == pytest.approx([15], abs=1e-3)


def test_retry_after_http_date_is_parsed(monkeypatch):
    target = datetime.now(timezone.utc) + timedelta(seconds=20)
    error = FakeEmbeddingApiError(429)
    error.response.headers = {"Retry-After": format_datetime(target, usegmt=True)}
    seconds = embedding._retry_after_seconds(error)
    assert seconds is not None and 0 < seconds <= 20


def _install_dual_gemini(monkeypatch, outcomes):
    """Install isolated fake clients and call counters for both Gemini key slots."""
    calls = {"primary": [], "secondary": []}
    key_to_slot = {"primary-test-key": "primary", "secondary-test-key": "secondary"}

    class Models:
        def __init__(self, slot):
            self.slot = slot

        def embed_content(self, **kwargs):
            calls[self.slot].append(kwargs["config"]["task_type"])
            result = outcomes[self.slot].pop(0)
            if isinstance(result, Exception):
                raise result
            return SimpleNamespace(embeddings=[SimpleNamespace(values=[1.0] + [0.0] * (embedding.VECTOR_DIMENSIONS - 1)) for _ in kwargs["contents"]])

    genai = types.ModuleType("google.genai")
    genai.Client = lambda api_key, **kwargs: SimpleNamespace(models=Models(key_to_slot[api_key]))
    google = types.ModuleType("google")
    google.__path__ = []
    google.genai = genai
    google_types = types.ModuleType("google.genai.types")
    google_types.HttpOptions = lambda **kwargs: kwargs
    google_types.HttpRetryOptions = lambda **kwargs: kwargs
    google_types.EmbedContentConfig = lambda **kwargs: kwargs
    monkeypatch.setitem(sys.modules, "google", google)
    monkeypatch.setitem(sys.modules, "google.genai", genai)
    monkeypatch.setitem(sys.modules, "google.genai.types", google_types)
    monkeypatch.setenv("SLACK_API_KEY_1", "primary-test-key")
    monkeypatch.setenv("SLACK_API_KEY_2", "secondary-test-key")
    monkeypatch.setenv("EMBEDDING_MIN_INTERVAL_SECONDS", "0")
    embedding._GEMINI_KEY_STATES.clear()
    embedding._RECOVERY_STARTED_AT = None
    embedding._DAILY_QUOTA_EXHAUSTED = False
    embedding._LAST_EMBEDDING_AT = 0.0
    return calls


def _daily_error():
    return FakeEmbeddingApiError(429, message="Daily quota exceeded for requests per day")


def test_primary_key_success_does_not_call_secondary(monkeypatch):
    calls = _install_dual_gemini(monkeypatch, {"primary": [object()], "secondary": [object()]})
    vectors = embedding.generate_embeddings(["document text"])
    assert len(vectors[0]) == 384
    assert calls == {"primary": ["RETRIEVAL_DOCUMENT"], "secondary": []}


def test_primary_daily_quota_falls_back_for_query_embeddings(monkeypatch):
    calls = _install_dual_gemini(monkeypatch, {"primary": [_daily_error()], "secondary": [object()]})
    vectors = embedding.generate_embeddings(["query text"], "RETRIEVAL_QUERY")
    assert len(vectors) == 1 and len(vectors[0]) == 384
    assert calls == {"primary": ["RETRIEVAL_QUERY"], "secondary": ["RETRIEVAL_QUERY"]}


def test_primary_temporary_rate_limit_sets_cooldown_and_falls_back(monkeypatch):
    monkeypatch.setenv("EMBEDDING_429_COOLDOWN_SECONDS", "20")
    error = FakeEmbeddingApiError(429, retry_after=30, message="Requests per minute quota exceeded")
    calls = _install_dual_gemini(monkeypatch, {"primary": [error], "secondary": [object()]})
    embedding.generate_embeddings(["text"])
    state = embedding._GEMINI_KEY_STATES["primary"]
    assert state.unavailable_reason == "temporary"
    assert state.unavailable_until >= time.monotonic() + 29
    assert calls == {"primary": ["RETRIEVAL_DOCUMENT"], "secondary": ["RETRIEVAL_DOCUMENT"]}


def test_both_daily_exhausted_raise_deferred_work_signal(monkeypatch):
    calls = _install_dual_gemini(monkeypatch, {"primary": [_daily_error()], "secondary": [_daily_error()]})
    with pytest.raises(embedding.EmbeddingUnavailableError) as raised:
        embedding.generate_embeddings(["text"])
    assert raised.value.daily_quota_exhausted is True
    assert calls == {"primary": ["RETRIEVAL_DOCUMENT"], "secondary": ["RETRIEVAL_DOCUMENT"]}


def test_invalid_primary_is_not_retried_and_secondary_handles_requests(monkeypatch):
    invalid = FakeEmbeddingApiError(403, message="API key not valid")
    calls = _install_dual_gemini(monkeypatch, {"primary": [invalid], "secondary": [object(), object()]})
    embedding.generate_embeddings(["one"])
    embedding.generate_embeddings(["two"])
    assert calls["primary"] == ["RETRIEVAL_DOCUMENT"]
    assert calls["secondary"] == ["RETRIEVAL_DOCUMENT", "RETRIEVAL_DOCUMENT"]


def test_invalid_secondary_does_not_prevent_primary_recovery(monkeypatch):
    calls = _install_dual_gemini(monkeypatch, {"primary": [object()], "secondary": [object()]})
    embedding._GEMINI_KEY_STATES["secondary"] = embedding._GeminiKeyState(
        fingerprint=hashlib.sha256(b"secondary-test-key").hexdigest(), invalid=True,
    )
    vectors = embedding.generate_embeddings(["text"])
    assert len(vectors) == 1
    assert calls == {"primary": ["RETRIEVAL_DOCUMENT"], "secondary": []}


def test_primary_is_preferred_again_after_its_cooldown_expires(monkeypatch):
    calls = _install_dual_gemini(monkeypatch, {"primary": [FakeEmbeddingApiError(429, retry_after=30), object()], "secondary": [object()]})
    embedding.generate_embeddings(["first"])
    embedding._GEMINI_KEY_STATES["primary"].unavailable_until = time.monotonic() - 1
    embedding.generate_embeddings(["second"])
    assert calls == {"primary": ["RETRIEVAL_DOCUMENT", "RETRIEVAL_DOCUMENT"], "secondary": ["RETRIEVAL_DOCUMENT"]}


def test_primary_is_preferred_again_after_daily_quota_window(monkeypatch):
    calls = _install_dual_gemini(monkeypatch, {"primary": [_daily_error(), object()], "secondary": [object()]})
    embedding.generate_embeddings(["first"])
    embedding._GEMINI_KEY_STATES["primary"].unavailable_until = time.monotonic() - 1
    embedding.generate_embeddings(["second"])
    assert calls == {"primary": ["RETRIEVAL_DOCUMENT", "RETRIEVAL_DOCUMENT"], "secondary": ["RETRIEVAL_DOCUMENT"]}


def test_concurrent_calls_do_not_recall_daily_exhausted_primary(monkeypatch):
    from concurrent.futures import ThreadPoolExecutor

    calls = _install_dual_gemini(monkeypatch, {"primary": [_daily_error()], "secondary": [object(), object()]})
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda text: embedding.generate_embeddings([text]), ["one", "two"]))
    assert all(len(result[0]) == 384 for result in results)
    assert len(calls["primary"]) == 1
    assert len(calls["secondary"]) == 2


def test_api_key_values_never_appear_in_embedding_logs_or_errors(monkeypatch, caplog):
    primary_error = FakeEmbeddingApiError(403, message="API key not valid primary-test-key")
    secondary_error = FakeEmbeddingApiError(403, message="API key not valid secondary-test-key")
    _install_dual_gemini(monkeypatch, {"primary": [primary_error], "secondary": [secondary_error]})
    with pytest.raises(embedding.EmbeddingUnavailableError) as raised:
        embedding.generate_embeddings(["text"])
    output = str(raised.value) + caplog.text
    assert "primary-test-key" not in output
    assert "secondary-test-key" not in output


def test_embedding_succeeds_with_one_mocked_request(monkeypatch):
    monkeypatch.setenv("SLACK_API_KEY_1", "fake")
    monkeypatch.setenv("EMBEDDING_MIN_INTERVAL_SECONDS", "0")
    models = _install_fake_gemini(monkeypatch, [object()])
    vectors = embedding.generate_embeddings(["text"])
    assert len(vectors) == 1
    assert models.calls == 1


def test_minimum_embedding_interval_is_enforced(monkeypatch):
    monkeypatch.setenv("EMBEDDING_MIN_INTERVAL_SECONDS", "1")
    embedding._EMBEDDING_NOT_BEFORE = 0.0
    clock = [10.0]
    sleeps = []
    monkeypatch.setattr(embedding.time, "monotonic", lambda: clock[0])

    def advance(seconds):
        sleeps.append(seconds)
        clock[0] += seconds

    monkeypatch.setattr(embedding.time, "sleep", advance)
    embedding._LAST_EMBEDDING_AT = 9.0

    class Models:
        def embed_content(self, **kwargs):
            return "ok"

    class Types:
        @staticmethod
        def EmbedContentConfig(**kwargs):
            return kwargs

    client = SimpleNamespace(models=Models())
    embedding._embed_content_with_throttle(client, ["x"], "RETRIEVAL_DOCUMENT", Types)
    embedding._embed_content_with_throttle(client, ["x"], "RETRIEVAL_DOCUMENT", Types)
    assert sleeps == pytest.approx([1], abs=1e-3)
    embedding._LAST_EMBEDDING_AT = 0.0


@pytest.mark.parametrize("status", [500, 502, 503, 504])
def test_gemini_overload_falls_back_to_secondary(monkeypatch, status):
    monkeypatch.setenv("SLACK_API_KEY_1", "fake")
    monkeypatch.setenv("EMBEDDING_MIN_INTERVAL_SECONDS", "0")
    sleeps = []
    monkeypatch.setattr(embedding.time, "sleep", sleeps.append)
    models = _install_fake_gemini(monkeypatch, [FakeEmbeddingApiError(status), object()])
    monkeypatch.setenv("SLACK_API_KEY_2", "fake-secondary")
    vectors = embedding._gemini_vectors(["text"], "RETRIEVAL_DOCUMENT")
    assert len(vectors) == 1
    assert models.calls == 2
    assert sleeps == []


def test_gemini_does_not_retry_permanent_error(monkeypatch):
    monkeypatch.setenv("SLACK_API_KEY_1", "fake")
    monkeypatch.setenv("EMBEDDING_MIN_INTERVAL_SECONDS", "0")
    models = _install_fake_gemini(monkeypatch, [FakeEmbeddingApiError(400)])
    with pytest.raises(FakeEmbeddingApiError):
        embedding._gemini_vectors(["text"], "RETRIEVAL_DOCUMENT")
    assert models.calls == 1


def test_embedding_rate_limiter_prevents_overlapping_requests(monkeypatch):
    monkeypatch.setenv("EMBEDDING_MIN_INTERVAL_SECONDS", "0")
    embedding._LAST_EMBEDDING_AT = 0.0
    embedding._EMBEDDING_NOT_BEFORE = 0.0
    active = 0
    maximum_active = 0
    counter_lock = threading.Lock()

    class Models:
        def embed_content(self, **kwargs):
            nonlocal active, maximum_active
            with counter_lock:
                active += 1
                maximum_active = max(maximum_active, active)
            time.sleep(0.02)
            with counter_lock:
                active -= 1
            return "ok"

    class Types:
        @staticmethod
        def EmbedContentConfig(**kwargs):
            return kwargs

    client = SimpleNamespace(models=Models())
    threads = [threading.Thread(target=embedding._embed_content_with_throttle, args=(client, ["x"], "RETRIEVAL_DOCUMENT", Types)) for _ in range(5)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert maximum_active == 1


def test_rate_limit_backoff_delays_other_embedding_callers(monkeypatch):
    monkeypatch.setenv("EMBEDDING_MIN_INTERVAL_SECONDS", "0")
    monkeypatch.setenv("EMBEDDING_429_COOLDOWN_SECONDS", "2")
    monkeypatch.setenv("EMBEDDING_MAX_RECOVERY_SECONDS", "20")
    embedding._LAST_EMBEDDING_AT = 0.0
    embedding._EMBEDDING_NOT_BEFORE = 0.0
    sleeps = []
    monkeypatch.setattr(embedding.time, "sleep", sleeps.append)

    class Models:
        def __init__(self):
            self.fail = True

        def embed_content(self, **kwargs):
            if self.fail:
                self.fail = False
                raise FakeEmbeddingApiError(429)
            return "ok"

    class Types:
        @staticmethod
        def EmbedContentConfig(**kwargs):
            return kwargs

    client = SimpleNamespace(models=Models())
    with pytest.raises(FakeEmbeddingApiError):
        embedding._embed_content_with_throttle(client, ["x"], "RETRIEVAL_DOCUMENT", Types)

    result = []
    worker = threading.Thread(target=lambda: result.append(embedding._embed_content_with_throttle(client, ["x"], "RETRIEVAL_DOCUMENT", Types)))
    worker.start()
    worker.join()
    assert result == ["ok"]
    assert sleeps == pytest.approx([2], abs=1e-3)
    embedding._EMBEDDING_NOT_BEFORE = 0.0
    embedding._LAST_EMBEDDING_AT = 0.0
    embedding._RECOVERY_STARTED_AT = None
    embedding._RECOVERY_429_COUNT = 0


def test_daily_quota_exhaustion_stops_without_cooldown_retry(monkeypatch):
    monkeypatch.setenv("SLACK_API_KEY_1", "fake")
    monkeypatch.setenv("EMBEDDING_MIN_INTERVAL_SECONDS", "0")
    error = FakeEmbeddingApiError(429)
    error.message = "Daily quota exceeded for requests per day"
    models = _install_fake_gemini(monkeypatch, [error, object()])
    with pytest.raises(embedding.EmbeddingUnavailableError):
        embedding.generate_embeddings(["text"])
    assert models.calls == 1


def test_recovery_budget_stops_retries(monkeypatch):
    monkeypatch.setenv("SLACK_API_KEY_1", "fake")
    monkeypatch.setenv("EMBEDDING_MIN_INTERVAL_SECONDS", "0")
    monkeypatch.setenv("EMBEDDING_MAX_RECOVERY_SECONDS", "0")
    models = _install_fake_gemini(monkeypatch, [FakeEmbeddingApiError(429), object()])
    with pytest.raises(embedding.EmbeddingUnavailableError):
        embedding.generate_embeddings(["text"])
    assert models.calls == 1


class PageClient:
    def get_page_body(self, page_id):
        return "Updated page body."

    def get_page_restrictions(self, page_id, cache):
        return False


class PageStore:
    def __init__(self, old=None, replace_error=None):
        self.old = old
        self.replace_error = replace_error
        self.old_chunks = ["valid-existing-chunk"]
        self.upserts = []
        self.restores = []
        self.deleted = []
        self.replaced = []

    def upsert_document(self, *args):
        self.upserts.append(args)
        return "doc-1"

    def update_document_version(self, *args):
        self.restores.append(args)

    def delete_document(self, document_id):
        self.deleted.append(document_id)

    def replace_document_chunks(self, *args):
        self.replaced.append(args)
        if self.replace_error:
            raise self.replace_error
        return len(args[-1])

    def count_chunks(self, document_id):
        return 2

    def update_chunk_metadata(self, *args):
        pass


def _old_document(**overrides):
    return {
        "document_id": "doc-1", "title": "Old", "source_version": 1,
        "source_updated_at": "2026-01-01T00:00:00Z", "lifecycle_status": "active",
        "content_hash": "old-hash", "chunk_count": 2, "chunk_source_version": 1,
        "has_restrictions": False,
        **overrides,
    }


def test_failed_page_embedding_keeps_checkpoint_and_is_retried(monkeypatch):
    monkeypatch.setattr(ingestion, "generate_embeddings", lambda *args: (_ for _ in ()).throw(embedding.EmbeddingUnavailableError("offline")))
    old = _old_document()
    store = PageStore(old)
    page = {"id": "1", "title": "Page", "version": 2, "updated_at": "2026-02-01T00:00:00Z", "status": "current"}
    outcome, _ = _process_page("ENG", page, old, "changed", "https://example", "source-1", store, PageClient(), {})
    assert outcome.pages_failed == 1
    assert store.upserts == []
    assert store.replaced == []
    assert store.old_chunks == ["valid-existing-chunk"]
    assert old["document_id"] == "doc-1" and old["content_hash"] == "old-hash"
    assert decide_page_action(old, page) == "changed"


def test_both_keys_unavailable_persist_chunks_without_replacing_indexed_data(monkeypatch):
    retry_at = datetime.now(timezone.utc) + timedelta(hours=1)

    class QueueStore(PageStore):
        def __init__(self, old):
            super().__init__(old)
            self.jobs = []
            self.cooldowns = []

        def get_embedding_cooldown(self):
            return None

        def enqueue_embedding_job(self, *args):
            self.jobs.append(args)

        def set_embedding_cooldown(self, *args):
            self.cooldowns.append(args)

    monkeypatch.setattr(
        ingestion, "generate_embeddings",
        lambda *args: (_ for _ in ()).throw(embedding.EmbeddingUnavailableError(
            "Gemini embedding keys unavailable", daily_quota_exhausted=True,
            defer_work=True, retry_at=retry_at,
        )),
    )
    old = _old_document()
    store = QueueStore(old)
    page = {"id": "1", "title": "Page", "version": 2, "updated_at": "2026-02-01T00:00:00Z", "status": "current"}
    outcome, should_stop = _process_page("ENG", page, old, "changed", "https://example", "source-1", store, PageClient(), {})
    assert outcome.pages_failed == 1 and not should_stop
    assert len(store.jobs) == 1
    assert store.jobs[0][2]["chunks"]
    assert store.jobs[0][3] == retry_at
    assert store.upserts == [] and store.replaced == []
    assert store.old_chunks == ["valid-existing-chunk"]


def test_legacy_pages_with_missing_or_stale_chunks_are_retried():
    page = {"status": "current", "version": 2, "updated_at": "2026-02-01T00:00:00Z"}
    assert decide_page_action(_old_document(chunk_count=0, chunk_source_version=None), page) == "changed"
    assert decide_page_action(_old_document(source_version=2, chunk_count=2, chunk_source_version=1), page) == "changed"
    empty_hash = hashlib.sha256(b"").hexdigest()
    unchanged_page = {**page, "updated_at": "2026-01-01T00:00:00Z"}
    assert decide_page_action(_old_document(source_version=2, chunk_count=0, chunk_source_version=None, content_hash=empty_hash), unchanged_page) == "unchanged"
    assert decide_page_action(_old_document(source_version=2, chunk_count=2, chunk_source_version=2), unchanged_page) == "unchanged"


def test_failed_chunk_replacement_restores_document_checkpoint(monkeypatch):
    monkeypatch.setattr(ingestion, "generate_embeddings", lambda chunks, task: [[1.0] + [0.0] * (embedding.VECTOR_DIMENSIONS - 1) for _ in chunks])
    old = _old_document()
    store = PageStore(old, replace_error=RuntimeError("write failed"))
    page = {"id": "1", "title": "Page", "version": 2, "updated_at": "2026-02-01T00:00:00Z", "status": "current"}
    outcome, _ = _process_page("ENG", page, old, "changed", "https://example", "source-1", store, PageClient(), {})
    assert outcome.pages_failed == 1
    assert store.restores == [("doc-1", "Old", 1, "2026-01-01T00:00:00Z", "active", "old-hash")]


class RunStore:
    def __init__(self):
        self.finished = []

    def upsert_source(self, *args):
        return "source-1"

    def start_sync_run(self, *args):
        return "run-1"

    def get_documents_for_source(self, source_id):
        return {}

    def finish_sync_run(self, run_id, status, *args):
        self.finished.append((run_id, status))

    def update_source_sync(self, *args):
        pass

    def find_recent_running_run(self, *args):
        return None


class RunClient:
    def get_space_id(self, space):
        return "space-id"

    def list_pages(self, space_id, status):
        return ([{"id": "1", "status": "current"}, {"id": "2", "status": "current"}], True) if status == "current" else ([], True)


def test_no_change_and_successful_runs_receive_terminal_statuses(monkeypatch):
    class EmptyClient(RunClient):
        def list_pages(self, space_id, status):
            return ([], True)

    no_change_store = RunStore()
    no_change = _sync_space_impl("ENG", store=no_change_store, client=EmptyClient())
    assert no_change.status == "no_changes"
    assert no_change_store.finished == [("run-1", "no_changes")]

    monkeypatch.setattr(ingestion, "_process_page", lambda *args: (SyncResult(new=1), False))
    success_store = RunStore()
    success = _sync_space_impl("ENG", store=success_store, client=RunClient())
    assert success.status == "success"
    assert success_store.finished == [("run-1", "success")]


def test_page_failures_continue_and_mark_workspace_partial(monkeypatch):
    seen = []

    def process(space, page, *args):
        seen.append(page["id"])
        if page["id"] == "1":
            return SyncResult(errors=1, pages_failed=1), True
        return SyncResult(new=1), False

    monkeypatch.setattr(ingestion, "_process_page", process)
    result = _sync_space_impl("ENG", store=RunStore(), client=RunClient())
    assert seen == ["1", "2"]
    assert result.errors == 1
    assert result.status == "partial"


def test_fatal_workspace_error_finalizes_run_as_failed():
    class BadClient:
        def get_space_id(self, space):
            raise RuntimeError("offline")

    store = RunStore()
    result = _sync_space_impl("ENG", store=store, client=BadClient())
    assert result.status == "failed"
    assert store.finished == [("run-1", "failed")]


def test_sync_all_continues_after_workspace_failure(monkeypatch):
    monkeypatch.setattr(ingestion, "_configured_and_indexed_spaces", lambda store: ["A", "B"])
    visited = []

    def sync_one(space, *args, **kwargs):
        visited.append(space)
        return SyncResult(spaces=[space], errors=1, status="failed") if space == "A" else SyncResult(spaces=[space], status="no_changes")

    monkeypatch.setattr(ingestion, "_sync_space_impl", sync_one)
    result = sync_all(store=RunStore(), client=RunClient())
    assert visited == ["A", "B"]
    assert result.workspace_statuses == {"A": "failed", "B": "no_changes"}
    assert result.status == "partial"


def test_unknown_restrictions_fail_closed_even_when_page_checks_off(monkeypatch):
    monkeypatch.setenv("PAGE_CHECK_MODE", "off")
    service = PermissionService(FakeStore(), FakeChecker())
    context = PermissionContext("person@example.com", ["ENG"], "acct-test")
    unrestricted = {"metadata": {"space_key": "ENG", "page_id": "1", "has_restrictions": False, "restriction_state": "unrestricted"}}
    unknown = {"metadata": {"space_key": "ENG", "page_id": "2", "has_restrictions": False, "restriction_state": "unknown"}}
    assert service.filter_chunks(context, [unrestricted, unknown]) == [unrestricted]


def test_unknown_restriction_metadata_is_explicit_and_fail_closed():
    metadata = ingestion._page_metadata("https://example", "ENG", {"id": "1"}, None, "doc", "source")
    assert metadata["restriction_state"] == "unknown"
    assert metadata["has_restrictions"] is True


def test_restriction_parser_requires_complete_result_sets():
    client = ConfluenceClient()
    payload = {"restrictions": {"user": {"results": []}, "group": {"results": []}}}
    client._request = lambda *args, **kwargs: SimpleNamespace(json=lambda: payload)
    assert client._direct_read_restriction("1") is False

    payload = {"restrictions": {"user": {"results": []}}}
    assert client._direct_read_restriction("1") is None

    payload = {"restrictions": {"user": {"results": [], "size": 1}, "group": {"results": []}}}
    assert client._direct_read_restriction("1") is None

    payload = {"restrictions": {"user": {"results": []}, "group": {"results": [{"id": "group"}]}}}
    assert client._direct_read_restriction("1") is True
