"""Focused tests for lexical subjects in natural-language discovery requests."""
from __future__ import annotations

from contextlib import contextmanager
from types import SimpleNamespace

import pytest

from src import rag, vector_store
from src.db import StoreUnavailableError


class RecordingStore:
    def __init__(self):
        self.calls = []

    def list_sources(self):
        return []

    def search(self, query_text, top_k=7, allowed_spaces=None, lexical_query_text=None):
        self.calls.append((query_text, top_k, allowed_spaces, lexical_query_text))
        return []


class RecordingPermissionService:
    checker = None

    def resolve_request_context(self, email):
        return SimpleNamespace(
            allowed_spaces=["COS40005"], decision_path="test", account_id=None,
            strategy_results=[],
        )

    def filter_chunks(self, context, chunks):
        return chunks


def _run_answer(monkeypatch, query):
    store = RecordingStore()
    monkeypatch.setattr(rag, "get_vector_store", lambda: store)
    monkeypatch.setattr(rag, "get_permission_service", lambda: RecordingPermissionService())
    monkeypatch.setattr(rag, "_write_query_log", lambda *args, **kwargs: True)
    result = rag.answer_question(query, "reader@example.com")
    return store, result


def test_confirmed_member_query_keeps_semantic_question_and_sends_subject(monkeypatch):
    query = "find all the page that mention the member lu nhat hoang"
    store, _ = _run_answer(monkeypatch, query)

    assert store.calls == [(query, 50, ["COS40005"], "lu nhat hoang")]


def test_extracts_multiword_project_subject(monkeypatch):
    query = "find documents about project architecture"
    store, _ = _run_answer(monkeypatch, query)

    assert store.calls == [(query, 50, ["COS40005"], "project architecture")]


def test_regular_question_keeps_existing_search_text(monkeypatch):
    query = "Who designed the project architecture?"
    store, _ = _run_answer(monkeypatch, query)

    assert store.calls == [(query, 50, ["COS40005"], None)]


@pytest.mark.parametrize("query", [
    "find all pages that mention",
    "find pages about it",
    "What does the project architecture do?",
])
def test_empty_or_non_discovery_subject_does_not_override_lexical_text(query):
    assert rag._extract_lexical_query(query) is None


def test_discovery_phrasing_extracts_member_and_entity_subjects():
    assert rag._extract_lexical_query("search for pages mentioning Lu Nhat Hoang") == "Lu Nhat Hoang"
    assert rag._extract_lexical_query("find all the page that mention the member lu nhat hoang") == "lu nhat hoang"
    assert rag._extract_lexical_query("find documents about project architecture") == "project architecture"


def test_rpc_receives_original_embedding_and_separate_lexical_text(monkeypatch):
    original_query = "find all the page that mention the member lu nhat hoang"
    expected_vector = [0.25] * vector_store.VECTOR_DIMENSIONS
    embedding_calls = []
    rpc_calls = []

    def fake_embeddings(texts, task_type):
        embedding_calls.append((texts, task_type))
        return [expected_vector]

    class FakeCursor:
        def execute(self, query, params):
            rpc_calls.append((query, params))

        def fetchall(self):
            return []

    @contextmanager
    def fake_cursor():
        yield FakeCursor()

    monkeypatch.setattr(vector_store, "generate_embeddings", fake_embeddings)
    monkeypatch.setattr(vector_store, "cursor", fake_cursor)
    store = vector_store.PostgresVectorStore(database_url="unused")

    store.search(
        original_query,
        top_k=50,
        allowed_spaces=["COS40005"],
        lexical_query_text="lu nhat hoang",
    )

    assert embedding_calls == [([original_query], "RETRIEVAL_QUERY")]
    sql, params = rpc_calls[0]
    assert "public.match_documents_hybrid" in sql
    assert params[0] == "[" + ",".join(map(str, expected_vector)) + "]"
    assert params[1:] == ("lu nhat hoang", 50, ["COS40005"])


def test_rpc_default_lexical_text_and_allowed_spaces_are_unchanged(monkeypatch):
    query = "Who designed the project architecture?"
    rpc_calls = []

    class FakeCursor:
        def execute(self, sql, params):
            rpc_calls.append(params)

        def fetchall(self):
            return []

    @contextmanager
    def fake_cursor():
        yield FakeCursor()

    monkeypatch.setattr(vector_store, "generate_embeddings", lambda texts, task_type: [[0.0] * vector_store.VECTOR_DIMENSIONS])
    monkeypatch.setattr(vector_store, "cursor", fake_cursor)

    vector_store.PostgresVectorStore(database_url="unused").search(
        query, top_k=12, allowed_spaces=["COS40005", "STUDIO"]
    )

    assert rpc_calls[0][1:] == (query, 12, ["COS40005", "STUDIO"])


def test_inline_fallback_uses_lexical_text_and_keeps_space_filter(monkeypatch):
    lexical_query = "project architecture"
    allowed_spaces = ["COS40005", "STUDIO"]
    inline_calls = []
    cursor_count = 0

    class FakeCursor:
        def __init__(self, rpc):
            self.rpc = rpc

        def execute(self, sql, params):
            if self.rpc:
                raise StoreUnavailableError("match_documents_hybrid does not exist", pgcode="42883")
            inline_calls.append((sql, params))

        def fetchall(self):
            return []

    @contextmanager
    def fake_cursor():
        nonlocal cursor_count
        cursor_count += 1
        yield FakeCursor(rpc=(cursor_count == 1))

    expected_vector = [0.5] * vector_store.VECTOR_DIMENSIONS
    monkeypatch.setattr(vector_store, "generate_embeddings", lambda texts, task_type: [expected_vector])
    monkeypatch.setattr(vector_store, "cursor", fake_cursor)

    vector_store.PostgresVectorStore(database_url="unused").search(
        "find documents about project architecture",
        top_k=50,
        allowed_spaces=allowed_spaces,
        lexical_query_text=lexical_query,
    )

    sql, params = inline_calls[0]
    assert "ts_rank_cd" in sql
    assert params[1:] == (lexical_query, allowed_spaces, 50)
