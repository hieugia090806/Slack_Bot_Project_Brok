"""Offline checks for the prototype evaluation's scoring and safety rules."""

import json
import multiprocessing
import time
from types import SimpleNamespace

import test_bot
from src.rag import NEUTRAL_ANSWER, TEMPORARY_ANSWER


def _citation(space="STUDIO", title="Self-Healing", doc_id="doc-1"):
    return {"space_key": space, "title": title, "page_id": "page-1",
            "document_id": doc_id, "url": "https://docs.example/page-1"}


def _context(account_id, spaces, errors=0, strategies=None):
    return SimpleNamespace(account_id=account_id, allowed_spaces=spaces,
                           stats={"errors": errors}, strategy_results=strategies or [])


def _slow_answer(_question, _email):
    time.sleep(5)
    return {"answer": "late", "sources": []}


def test_case_file_has_twenty_planned_cases():
    cases = test_bot.load_cases()
    assert len(cases) == 20
    assert {key: sum(c["category"] == key for c in cases) for key in
            ("answer_correctness", "citation_quality", "access_control")} == {
                "answer_correctness": 10, "citation_quality": 4, "access_control": 6}
    acl = [case for case in cases if case["category"] == "access_control"]
    assert [sum(case["identity"] == identity for case in acl) for identity in ("allowed", "denied")] == [3, 3]
    assert len(test_bot.WEIGHTS) == 4
    assert sum(test_bot.WEIGHTS.values()) == 100


def test_timeout_default_is_thirty_seconds_and_can_be_overridden(monkeypatch):
    monkeypatch.delenv("TEST_TIMEOUT_SECONDS", raising=False)
    assert test_bot.answer_timeout_from_env() == 30
    monkeypatch.setenv("TEST_TIMEOUT_SECONDS", "42")
    assert test_bot.answer_timeout_from_env() == 42
    monkeypatch.setenv("TEST_TIMEOUT_SECONDS", "0")
    assert test_bot.answer_timeout_from_env() == 30


def test_citations_require_expected_space_and_relevant_title():
    case = {"source_spaces": ["STUDIO"], "citation_title_terms": ["self-healing"]}
    assert test_bot._citation_check(case, "answer", [_citation()])[0]
    assert not test_bot._citation_check(case, "answer", [_citation("TRUE", "Dashboard")])[0]
    assert not test_bot._citation_check(case, "answer", [_citation("STUDIO", "Release notes")])[0]
    assert not test_bot._citation_check(case, "answer", [])[0]


def test_answer_signals_allow_alternatives_and_reject_neutral_answer():
    case = {"answer_signal_groups": [["self-healing", "self healing"], ["locator"]]}
    assert test_bot._answer_check(case, "Self healing can recover a changed locator.")[0]
    assert not test_bot._answer_check(case, NEUTRAL_ANSWER)[0]
    assert not test_bot._answer_check(case, TEMPORARY_ANSWER)[0]


def test_citation_does_not_pass_when_answer_lacks_expected_evidence():
    case = {"category": "answer_correctness", "question": "How does Self-Healing work?",
            "answer_signal_groups": [["self-healing"], ["locator"]],
            "source_spaces": ["STUDIO"], "citation_title_terms": ["self-healing"]}
    result = test_bot._case_result(case, {"answer": "It improves reliability.", "sources": [_citation()]},
                                   acl_confirmed=False)
    assert result["answer_correct"] is False
    assert result["citation_quality"] is False


def test_denied_identity_pass_requires_confirmed_acl_and_neutral_no_access():
    case = {"category": "access_control", "identity": "denied", "question": "q"}
    response = {"answer": NEUTRAL_ANSWER, "sources": []}
    assert not test_bot._case_result(case, response, acl_confirmed=False)["passed"]
    assert test_bot._case_result(case, response, acl_confirmed=True)["passed"]
    leaked = {"answer": "secret", "sources": [_citation()]}
    assert not test_bot._case_result(case, leaked, acl_confirmed=True)["passed"]
    service_failure = {"answer": TEMPORARY_ANSWER, "sources": []}
    assert test_bot._case_result(case, service_failure, acl_confirmed=True)["status"] == "infrastructure_error"


def test_permission_errors_cannot_confirm_acl_denial(monkeypatch):
    monkeypatch.setenv("TEST_ALLOWED_EMAIL", "allowed@example.com")
    monkeypatch.setenv("TEST_DENIED_EMAIL", "denied@example.com")
    contexts = iter([_context("allowed", ["STUDIO"]),
                     _context(None, [], strategies=[SimpleNamespace(status="error")])])
    monkeypatch.setattr(test_bot, "get_permission_service", lambda: SimpleNamespace(
        resolve_request_context=lambda _email: next(contexts)))
    assert test_bot._permission_preflight([{"source_spaces": ["STUDIO"]}])[2] == "infrastructure_error"

    def unavailable(_email):
        raise RuntimeError("StoreUnavailableError")

    monkeypatch.setattr(test_bot, "get_permission_service", lambda: SimpleNamespace(resolve_request_context=unavailable))
    confirmed, _reason, status = test_bot._permission_preflight([{"source_spaces": ["STUDIO"]}])
    assert not confirmed and status == "infrastructure_error"

    contexts = iter([_context("allowed", ["STUDIO"]), _context(None, [])])
    monkeypatch.setattr(test_bot, "get_permission_service", lambda: SimpleNamespace(
        resolve_request_context=lambda _email: next(contexts)))
    confirmed, reason, status = test_bot._permission_preflight([{"source_spaces": ["STUDIO"]}])
    assert not confirmed and status == "configuration_error"
    assert "real Confluence account" in reason


def test_scores_use_four_weights_and_withhold_incomplete_dimensions():
    cases = test_bot.load_cases()
    rows = []
    for case in cases:
        rows.append({**case, "status": "passed", "passed": True, "answer_correct": True,
                     "citation_quality": True, "speed_pass": True})
    summary = test_bot._report_summary(rows, cases, 1.0, True, "confirmed", "confirmed", True)
    assert summary["total_score"] == 100
    assert {key: value["score"] for key, value in summary["dimensions"].items()} == {
        "answer_correctness": 35, "citation_quality": 25, "access_control": 25, "response_speed": 15}
    rows[0]["status"] = "infrastructure_error"
    incomplete = test_bot._report_summary(rows, cases, 1.0, True, "confirmed", "confirmed", True)
    assert incomplete["dimensions"]["answer_correctness"]["score"] is None
    assert incomplete["total_score"] is None


def test_latency_statistics_include_requested_measures():
    stats = test_bot.latency_stats([1.0, 2.0, 3.0, 4.0, 5.0])
    assert (stats["average"], stats["median"], stats["p95"], stats["fastest"], stats["slowest"]) == (3, 3, 5, 1, 5)


def test_reports_include_case_csv_json_and_prototype_label(tmp_path):
    cases = test_bot.load_cases()
    rows = [{**case, "status": "passed", "passed": True, "answer_correct": True,
             "citation_quality": True, "speed_pass": True, "request_completed": True,
             "response_time_seconds": 0.5, "classification": "functional_pass", "reason": ""}
            for case in cases]
    report = test_bot._report_summary(rows, cases, 10.0, True, "confirmed", "confirmed", True)
    test_bot.write_reports(report, tmp_path)
    assert json.loads((tmp_path / "report.json").read_text(encoding="utf-8"))["total_questions"] == 20
    markdown = (tmp_path / "report.md").read_text(encoding="utf-8")
    assert "BROK Prototype Functional Evaluation" in markdown
    assert "citation quality" in markdown.lower()
    assert "hard timeout" in markdown.lower()
    assert len((tmp_path / "cases.csv").read_text(encoding="utf-8").splitlines()) == 21


def test_timeout_terminates_worker():
    before = {child.pid for child in multiprocessing.active_children()}
    result, _elapsed, error = test_bot.call_answer("q", "user@example.com", 0.2, _slow_answer)
    assert result is None and error == "timeout"
    time.sleep(0.1)
    assert {child.pid for child in multiprocessing.active_children()} <= before
