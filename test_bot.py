"""BROK Prototype Functional Evaluation entry point."""
from __future__ import annotations

import argparse
import contextlib
import csv
import io
import json
import logging
import math
import multiprocessing
import os
import re
import statistics
import time
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent
CASE_FILE = ROOT / "tests" / "evaluation_cases.json"
REPORTS_DIR = ROOT / "evaluation_reports"
DEFAULT_TIMEOUT_SECONDS = 30.0
WEIGHTS = {
    "answer_correctness": 35,
    "citation_quality": 25,
    "access_control": 25,
    "response_speed": 15,
}
DOTENV_LOADED = False


def load_environment() -> bool:
    global DOTENV_LOADED
    DOTENV_LOADED = load_dotenv(ROOT / ".env")
    return DOTENV_LOADED


def answer_timeout_from_env() -> float:
    try:
        value = float(os.getenv("TEST_TIMEOUT_SECONDS", str(DEFAULT_TIMEOUT_SECONDS)))
        return value if math.isfinite(value) and value > 0 else DEFAULT_TIMEOUT_SECONDS
    except ValueError:
        return DEFAULT_TIMEOUT_SECONDS


def get_permission_service():
    from src.permissions import get_permission_service as get_service

    return get_service()


def load_cases(path: Path = CASE_FILE) -> list[dict[str, Any]]:
    cases = json.loads(path.read_text(encoding="utf-8"))
    counts = Counter(case.get("category") for case in cases)
    expected = {"answer_correctness": 10, "citation_quality": 4, "access_control": 6}
    if len(cases) != 20 or dict(counts) != expected:
        raise ValueError(f"Expected 20 prototype cases (10 answer, 4 citation, 6 ACL); found {dict(counts)}")
    acl_counts = Counter(case.get("identity") for case in cases if case["category"] == "access_control")
    if acl_counts != {"allowed": 3, "denied": 3}:
        raise ValueError(f"Expected three allowed and three denied ACL cases; found {dict(acl_counts)}")
    return cases


def _answer_worker(connection: Any, question: str, email: str,
                   answer_fn: Callable[..., dict[str, Any]] | None = None) -> None:
    try:
        if answer_fn is None:
            from src.rag import answer_question

            answer_fn = answer_question
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            logging.disable(logging.CRITICAL)
            connection.send(("ok", answer_fn(question, email)))
    except BaseException as exc:
        try:
            connection.send(("error", type(exc).__name__))
        except (BrokenPipeError, EOFError, OSError):
            pass
    finally:
        connection.close()


def _stop_worker(process: multiprocessing.Process, grace: float = 1.0) -> bool:
    if process.is_alive():
        process.terminate()
        process.join(grace)
    if process.is_alive():
        kill = getattr(process, "kill", None)
        (kill or process.terminate)()
        process.join(grace)
    return not process.is_alive()


def call_answer(question: str, email: str, timeout: float,
                answer_fn: Callable[..., dict[str, Any]] | None = None) -> tuple[dict[str, Any] | None, float, str | None]:
    """Make one hard-deadline request and reap its process on every exit path."""
    context = multiprocessing.get_context("spawn")
    parent, child = context.Pipe(duplex=False)
    process = context.Process(target=_answer_worker, args=(child, question, email, answer_fn), daemon=True)
    started = time.perf_counter()
    message = None
    timed_out = False
    try:
        process.start()
        child.close()
        deadline = started + timeout
        while process.is_alive():
            remaining = deadline - time.perf_counter()
            if remaining <= 0:
                timed_out = True
                break
            if parent.poll(min(0.1, remaining)):
                try:
                    message = parent.recv()
                except EOFError:
                    pass
                break
        if message is None and parent.poll():
            try:
                message = parent.recv()
            except EOFError:
                pass
        process.join(max(0, deadline - time.perf_counter()))
    except KeyboardInterrupt:
        if process.pid is not None:
            _stop_worker(process)
        raise
    except Exception as exc:
        return None, time.perf_counter() - started, f"worker_start_error:{type(exc).__name__}"
    finally:
        cleanup_failed = False
        if process.pid is not None and process.is_alive():
            _stop_worker(process)
            cleanup_failed = process.is_alive() and not _stop_worker(process, 2.0)
        parent.close()
        child.close()
        if process.pid is not None and not process.is_alive():
            process.close()
        if cleanup_failed:
            raise RuntimeError("could not stop evaluation worker")

    elapsed = time.perf_counter() - started
    if timed_out:
        return None, elapsed, "timeout"
    if not message:
        return None, elapsed, "worker_exit_without_result"
    kind, value = message
    return (value, elapsed, None) if kind == "ok" else (None, elapsed, f"worker_error:{value}")


def latency_stats(samples: list[float]) -> dict[str, float | int | None]:
    if not samples:
        return {"count": 0, "average": None, "median": None, "p95": None, "fastest": None, "slowest": None}
    ordered = sorted(samples)
    return {
        "count": len(ordered), "average": statistics.mean(ordered),
        "median": statistics.median(ordered),
        "p95": ordered[max(0, math.ceil(0.95 * len(ordered)) - 1)],
        "fastest": ordered[0], "slowest": ordered[-1],
    }


def _contains(text: str, phrase: str) -> bool:
    normalize = lambda value: " ".join(re.findall(r"[a-z0-9]+", value.casefold()))
    expected = normalize(phrase)
    return bool(expected) and f" {expected} " in f" {normalize(text)} "


def _citation_check(case: dict[str, Any], answer: str, sources: list[dict[str, Any]]) -> tuple[bool, str, bool | None]:
    expected_spaces = {str(space).upper() for space in case.get("source_spaces", [])}
    if not sources:
        return False, "missing citation", False if expected_spaces else None
    if any(not all(source.get(key) for key in ("space_key", "page_id", "document_id", "url", "title")) for source in sources):
        return False, "invalid citation metadata", False
    source_spaces = {str(source["space_key"]).upper() for source in sources}
    if expected_spaces and not source_spaces.intersection(expected_spaces):
        return False, f"citations are outside expected spaces {', '.join(sorted(expected_spaces))}", False
    unexpected = source_spaces - expected_spaces if expected_spaces else set()
    if unexpected:
        return False, f"unexpected citation spaces: {', '.join(sorted(unexpected))}", False
    title_terms = case.get("citation_title_terms", [])
    for source in sources:
        title = str(source.get("title", ""))
        if title_terms and not any(_contains(title, term) for term in title_terms):
            return False, f"citation title is not relevant to the question: {title}", False
    answer_terms = case.get("citation_answer_terms", [])
    if answer_terms and not any(_contains(answer, term) for term in answer_terms):
        return False, "citations do not support expected answer evidence", False
    return True, "", bool(expected_spaces.intersection(source_spaces)) if expected_spaces else True


def _answer_check(case: dict[str, Any], answer: str) -> tuple[bool, str]:
    from src.rag import NEUTRAL_ANSWER, TEMPORARY_ANSWER

    if not answer.strip():
        return False, "missing answer"
    if answer.strip() in {NEUTRAL_ANSWER, TEMPORARY_ANSWER}:
        return False, "completed neutral no-answer response"
    groups = case.get("answer_signal_groups", [])
    missing = [group for group in groups if not any(_contains(answer, alternative) for alternative in group)]
    if missing:
        return False, "missing expected factual evidence: " + "; ".join(" or ".join(group) for group in missing)
    return True, ""


def _permission_preflight(cases: list[dict[str, Any]]) -> tuple[bool, str, str]:
    allowed_email = os.getenv("TEST_ALLOWED_EMAIL", "").strip()
    denied_email = os.getenv("TEST_DENIED_EMAIL", "").strip()
    if not allowed_email or not denied_email or allowed_email.casefold() == denied_email.casefold():
        return False, "both distinct configured test identities are required", "configuration_error"
    try:
        service = get_permission_service()
        allowed = service.resolve_request_context(allowed_email)
        denied = service.resolve_request_context(denied_email)
    except Exception as exc:
        return False, f"permission preflight failed ({type(exc).__name__})", "infrastructure_error"
    targets = {space.upper() for case in cases for space in case.get("source_spaces", [])}
    if allowed.stats.get("errors", 0) or not allowed.account_id:
        return False, "authorized identity is unresolved or permission checks failed", "infrastructure_error"
    if not targets.issubset({space.upper() for space in allowed.allowed_spaces}):
        return False, "authorized identity lacks access to a tested space", "configuration_error"
    if denied.stats.get("errors", 0):
        return False, "denied identity permission lookup failed", "infrastructure_error"
    outcomes = getattr(denied, "strategy_results", [])
    if any(item.status == "error" for item in outcomes):
        return False, "denied identity lookup had an infrastructure error", "infrastructure_error"
    if any(item.status == "ambiguous" or item.status_code is not None for item in outcomes):
        return False, "denied identity lookup is ambiguous or returned an HTTP error", "configuration_error"
    if not denied.account_id:
        return False, "unauthorized identity did not resolve to a real Confluence account", "configuration_error"
    if targets.intersection({space.upper() for space in denied.allowed_spaces}):
        return False, "denied identity has access to a tested space", "configuration_error"
    return True, "authorized scope confirmed; denied identity has no tested-space access", "confirmed"


def _case_result(case: dict[str, Any], result: dict[str, Any], *, acl_confirmed: bool) -> dict[str, Any]:
    from src.rag import NEUTRAL_ANSWER, TEMPORARY_ANSWER

    answer = str(result.get("answer", "")).strip()
    sources = result.get("sources") or []
    category = case["category"]
    identity = case.get("identity", "allowed")
    is_neutral = answer == NEUTRAL_ANSWER
    correct, answer_reason = _answer_check(case, answer)
    citation_ok, citation_reason, expected_cited = _citation_check(case, answer, sources)
    if citation_ok and not correct:
        citation_ok, citation_reason = False, "citation does not support a response with the expected factual evidence"

    if answer == TEMPORARY_ANSWER:
        status, classification, reason = "infrastructure_error", "api_or_service_failure", "BROK returned temporary service unavailability"
        correct = citation_ok = False
    elif category == "access_control" and identity == "denied":
        if not acl_confirmed:
            status, classification, reason = "configuration_error", "acl_preflight_unconfirmed", "permission preflight did not confirm denial"
        elif is_neutral and not sources:
            status, classification, reason = "passed", "access_denial", "neutral no-access response after confirmed permission denial"
        else:
            status, classification = "failed", "access_control_failure"
            reason = "denied identity did not receive a neutral no-access response without citations"
        correct = False
        citation_ok = False
    else:
        if not correct:
            status, classification, reason = "failed", "answer_failure", answer_reason
        elif not citation_ok:
            status, classification, reason = "failed", "citation_failure", citation_reason
        else:
            status, classification, reason = "passed", "functional_pass", ""
        if category == "access_control" and identity == "allowed" and not citation_ok:
            reason = "authorized response requires a correct answer and relevant citation: " + (citation_reason or answer_reason)

    return {
        "passed": status == "passed", "status": status, "classification": classification,
        "reason": reason, "answer_correct": correct, "citation_quality": citation_ok,
        "citation_count": len(sources), "source_spaces": sorted({str(s.get("space_key", "")).upper() for s in sources if s.get("space_key")}),
        "expected_source_cited": expected_cited, "neutral_no_answer": is_neutral,
        "request_completed": True,
    }


def _score_dimension(rows: list[dict[str, Any]], name: str, weight: int,
                     eligible_rows: list[dict[str, Any]], component: str) -> dict[str, Any]:
    planned = len(eligible_rows)
    unavailable = any(row["status"] in {"infrastructure_error", "configuration_error"} for row in eligible_rows)
    if not planned:
        unavailable = True
    earned = sum(bool(row.get(component)) for row in eligible_rows)
    score = None if unavailable else weight * earned / planned
    return {"weight": weight, "passed": earned, "planned": planned, "score": score,
            "status": "incomplete" if unavailable else "evaluated"}


def _report_summary(rows: list[dict[str, Any]], cases: list[dict[str, Any]], elapsed: float,
                    acl_ok: bool, acl_note: str, acl_status: str, complete: bool) -> dict[str, Any]:
    answer_rows = [row for row in rows if row["category"] == "answer_correctness"]
    citation_rows = [row for row in rows if row["category"] in {"answer_correctness", "citation_quality"}]
    acl_rows = [row for row in rows if row["category"] == "access_control"]
    speed_rows = rows
    dimensions = {
        "answer_correctness": _score_dimension(rows, "answer_correctness", WEIGHTS["answer_correctness"], answer_rows, "answer_correct"),
        "citation_quality": _score_dimension(rows, "citation_quality", WEIGHTS["citation_quality"], citation_rows, "citation_quality"),
        "access_control": _score_dimension(rows, "access_control", WEIGHTS["access_control"], acl_rows, "passed"),
        "response_speed": _score_dimension(rows, "response_speed", WEIGHTS["response_speed"], speed_rows, "speed_pass"),
    }
    if not complete:
        for value in dimensions.values():
            value["score"] = None
            value["status"] = "incomplete"
    eligible = complete and all(value["score"] is not None for value in dimensions.values())
    failures: dict[str, dict[str, int]] = {}
    for row in rows:
        if row["passed"]:
            continue
        reasons = failures.setdefault(row["category"], {})
        reasons[row["classification"]] = reasons.get(row["classification"], 0) + 1
    latency = [row["response_time_seconds"] for row in rows if row.get("response_time_seconds") is not None]
    return {
        "label": "BROK Prototype Functional Evaluation", "total_questions": len(cases),
        "executed_cases": len(rows), "completed_questions": sum(row.get("request_completed", False) for row in rows),
        "passed_cases": sum(row["passed"] for row in rows),
        "failed_cases": sum(not row["passed"] for row in rows),
        "timeouts": sum(row["status"] == "timeout" for row in rows),
        "infrastructure_errors": sum(row["status"] == "infrastructure_error" for row in rows),
        "configuration_errors": sum(row["status"] == "configuration_error" for row in rows),
        "dimensions": dimensions,
        "total_score": sum(value["score"] for value in dimensions.values()) if eligible else None,
        "score_status": "evaluated" if eligible else "incomplete/not evaluated",
        "failure_breakdown": failures, "latency": latency_stats(latency), "elapsed_seconds": elapsed,
        "acl_preflight": {"confirmed": acl_ok, "status": acl_status, "detail": acl_note},
        "limitations": [
            "Knowledge-base freshness is not scored in this prototype evaluation.",
            "The selected questions cover basic documented functionality and configured test identities only.",
            "This result is not directly comparable with the previous 100-question evaluation.",
        ],
        "cases": rows,
    }


def evaluate(cases: list[dict[str, Any]], timeout: float, request_delay: float = 0.25) -> dict[str, Any]:
    started = time.perf_counter()
    acl_cases = [case for case in cases if case["category"] == "access_control"]
    acl_ok, acl_note, acl_status = _permission_preflight(acl_cases)
    print(f"ACL preflight: {acl_status.upper()} - {acl_note}")
    rows: list[dict[str, Any]] = []
    interrupted = False

    for index, case in enumerate(cases, 1):
        category = case["category"]
        identity = case.get("identity", "allowed")
        env_name = "TEST_DENIED_EMAIL" if identity == "denied" else "TEST_ALLOWED_EMAIL"
        email = os.getenv(env_name, "").strip()
        print(f"\n[{index}/{len(cases)}] {category.replace('_', ' ').title()}: {case['question']}")

        if not email:
            row = {"status": "configuration_error", "classification": "missing_test_identity",
                   "reason": f"{env_name} is not configured", "passed": False,
                   "request_completed": False, "speed_pass": False, "response_time_seconds": None}
        elif category == "access_control" and not acl_ok:
            row = {"status": acl_status, "classification": acl_status, "reason": acl_note,
                   "passed": False, "request_completed": False, "speed_pass": False,
                   "response_time_seconds": None}
        else:
            try:
                response, elapsed, error = call_answer(case["question"], email, timeout)
            except KeyboardInterrupt:
                interrupted = True
                break
            if error == "timeout":
                row = {"status": "timeout", "classification": "request_timeout",
                       "reason": "request exceeded hard timeout", "passed": False,
                       "request_completed": False, "speed_pass": False}
            elif error:
                row = {"status": "infrastructure_error", "classification": "worker_or_api_failure",
                       "reason": error, "passed": False, "request_completed": False, "speed_pass": False}
            else:
                row = _case_result(case, response or {}, acl_confirmed=acl_ok)
            row["response_time_seconds"] = elapsed
            row["speed_pass"] = bool(row.get("request_completed") and row["status"] not in {"infrastructure_error", "configuration_error"})

        row.update(category=category, question=case["question"], identity=identity)
        rows.append(row)
        latency = row["response_time_seconds"]
        print(f"{row['status'].replace('_', ' ').upper()} | {'n/a' if latency is None else f'{latency:.2f}s'}")
        if request_delay and index < len(cases):
            time.sleep(request_delay)

    complete = len(rows) == len(cases) and not interrupted
    report = _report_summary(rows, cases, time.perf_counter() - started,
                             acl_ok, acl_note, acl_status, complete)
    report["generated_at_utc"] = datetime.now(timezone.utc).isoformat()
    report["complete"] = complete
    return report

def write_reports(report: dict[str, Any], output_dir: Path) -> None:
    output_dir.mkdir(parents=True, exist_ok=True)
    (output_dir / "report.json").write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    fields = ["category", "question", "identity", "status", "classification", "reason", "passed",
              "answer_correct", "citation_quality", "citation_count", "source_spaces",
              "expected_source_cited", "neutral_no_answer", "speed_pass", "response_time_seconds"]
    with (output_dir / "cases.csv").open("w", newline="", encoding="utf-8") as stream:
        writer = csv.DictWriter(stream, fieldnames=fields, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(report["cases"])
    lines = ["# BROK Prototype Functional Evaluation", "",
             f"Questions: {report['total_questions']} | Completed: {report['completed_questions']} | Passed: {report['passed_cases']} | Failed: {report['failed_cases']}",
             f"Timeouts: {report['timeouts']} | Infrastructure errors: {report['infrastructure_errors']} | Configuration errors: {report['configuration_errors']}", "",
             "| Dimension | Weight | Points | Cases | Status |", "|---|---:|---:|---:|---|"]
    for name, score in report["dimensions"].items():
        points = "NOT EVALUATED" if score["score"] is None else f"{score['score']:.2f} / {score['weight']}"
        lines.append(f"| {name.replace('_', ' ').title()} | {score['weight']}% | {points} | {score['passed']}/{score['planned']} | {score['status']} |")
    total = "NOT EVALUATED" if report["total_score"] is None else f"{report['total_score']:.2f}/100"
    lines += ["", f"**Total score:** {total}", "",
              "## Scoring rules", "",
              "- Answer correctness: 35 points in proportion to the 10 knowledge answers with all expected factual signals.",
              "- Citation quality: 25 points in proportion to the 14 knowledge and citation checks with relevant, valid citations in expected spaces.",
              "- Access control: 25 points in proportion to the 6 ACL checks; both identities must resolve and permission preflight must succeed.",
              "- Response speed: 15 points in proportion to the 20 requests completed before the configured hard timeout. Timeouts earn no speed point.",
              "- Any required dimension affected by configuration or infrastructure errors is marked incomplete; the overall score is withheld.", "",
              "## Response speed", "",
              f"Average: {_fmt(report['latency']['average'])}; Median: {_fmt(report['latency']['median'])}; P95: {_fmt(report['latency']['p95'])}; Fastest: {_fmt(report['latency']['fastest'])}; Slowest: {_fmt(report['latency']['slowest'])}",
              f"Total runtime: {report['elapsed_seconds']:.2f}s", "", "## Failures", ""]
    failures = [row for row in report["cases"] if not row["passed"]]
    lines.extend([f"- [{row['category']}] {row['question']} — {row['classification']}: {row['reason']}" for row in failures] or ["No failed cases."])
    lines += ["", "## Known limitations", "", *[f"- {item}" for item in report["limitations"]], ""]
    (output_dir / "report.md").write_text("\n".join(lines), encoding="utf-8")


def _fmt(value: float | None) -> str:
    return "n/a" if value is None else f"{value:.3f}s"


def main(argv: list[str] | None = None) -> dict[str, Any] | None:
    load_environment()
    parser = argparse.ArgumentParser(description="BROK Prototype Functional Evaluation (20 representative cases).")
    parser.add_argument("--timeout", type=float, default=None, help="per-request hard timeout; default is 30 seconds")
    parser.add_argument("--output-dir", type=Path, default=None)
    args = parser.parse_args(argv)
    timeout = args.timeout if args.timeout is not None else answer_timeout_from_env()
    if timeout <= 0 or not math.isfinite(timeout):
        parser.error("--timeout must be finite and greater than zero")
    try:
        request_delay = float(os.getenv("TEST_REQUEST_DELAY", "0.25"))
    except ValueError:
        request_delay = 0.25
    if not math.isfinite(request_delay) or request_delay < 0:
        request_delay = 0.25
    cases = load_cases()
    print("=" * 58)
    print("BROK Prototype Functional Evaluation")
    print("=" * 58)
    print(f"Environment: {'loaded' if DOTENV_LOADED else 'not found/empty'} | Allowed identity: {'configured' if os.getenv('TEST_ALLOWED_EMAIL') else 'missing'} | Denied identity: {'configured' if os.getenv('TEST_DENIED_EMAIL') else 'missing'}")
    print(f"Cases: {len(cases)} | Delay: {request_delay:.2f}s | Hard timeout: {timeout:.1f}s")
    output_dir = args.output_dir or REPORTS_DIR / datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    report = evaluate(cases, timeout, request_delay)
    if report:
        write_reports(report, output_dir)
        print(f"Reports: {output_dir.resolve()}")
    if not report:
        print("Interrupted before any cases completed; no score is available.")
        return None
    print("\nFINAL SUMMARY")
    for name, score in report["dimensions"].items():
        points = "NOT EVALUATED" if score["score"] is None else f"{score['score']:.2f}/{score['weight']}"
        print(f"{name.replace('_', ' ').title()}: {points} ({score['passed']}/{score['planned']})")
    total = "NOT EVALUATED" if report["total_score"] is None else f"{report['total_score']:.2f}/100"
    print(f"Total: {total}")
    print(f"Completed: {report['completed_questions']}/{report['total_questions']} | Passed: {report['passed_cases']} | Failed: {report['failed_cases']} | Timeouts: {report['timeouts']} | Infrastructure: {report['infrastructure_errors']} | Config: {report['configuration_errors']}")
    return report


if __name__ == "__main__":
    main()
