import os
import statistics
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FuturesTimeoutError
from typing import Any, Callable, Dict, List, Tuple

# Load the project's existing .env before importing application modules.
# Import after loading .env so application configuration is available.
try:
    from dotenv import load_dotenv
except ImportError:
    load_dotenv = None

if load_dotenv is not None:
    load_dotenv()

from src.rag import answer_question
from src.permissions import PermissionService, set_permission_service
from src.vector_store import get_vector_store

# Use the only account configured/authorized for this test run.
# Permission tests use configured identities; no identity is embedded in source.
TEST_EMAIL = os.getenv("TEST_ALLOWED_EMAIL", "")


class FakeConfluenceChecker:
    """Deterministic test ACL: only the configured test identity receives access."""

    def resolve_account_id(self, email: str) -> str | None:
        return "offline-test-account" if email.strip().lower() == TEST_EMAIL.strip().lower() and TEST_EMAIL else None

    def can_read_space(self, account_id: str, space_key: str) -> bool:
        return account_id == "offline-test-account" and space_key.upper() in CONFIGURED_TEST_SPACES

    def can_read_page(self, account_id: str, page_id: str) -> bool:
        return account_id == "offline-test-account" and page_id not in {"synthetic-restricted-1", "synthetic-restricted-2"}


CONFIGURED_TEST_SPACES = {key.strip().upper() for key in os.getenv("CONFLUENCE_SPACE_KEYS", "").split(",") if key.strip()}


def configure_fake_permissions() -> None:
    """Inject deterministic ACL checks before running live-content evaluations."""
    if not TEST_EMAIL.strip():
        raise RuntimeError("Set TEST_ALLOWED_EMAIL before running test_bot.py")
    set_permission_service(PermissionService(store=get_vector_store(), checker=FakeConfluenceChecker()))

# Report configuration status without printing or exposing any secret value.
api_key_configured = bool(os.getenv("SLACK_API_KEY_1") or os.getenv("SLACK_API_KEY_2"))

# ==============================================================================
# EVALUATION RUBRIC WEIGHTS (100 UNIT CASES TOTAL)
# - Answer Accuracy & Relevance: 40 cases (40% weight)
# - Knowledge-Base Freshness:    30 cases (30% weight)
# - Access-Control Correctness:  30 cases (30% weight)
# Max per-test timeout: 15.0s (configurable via TEST_TIMEOUT_SECONDS)
# ==============================================================================
WEIGHTS = {
    "accuracy_relevance": 0.40,
    "kb_freshness": 0.30,
    "access_control": 0.30,
}

TIMEOUT_SECONDS = float(os.getenv("TEST_TIMEOUT_SECONDS", "15.0"))
REQUEST_DELAY_SECONDS = float(os.getenv("TEST_REQUEST_DELAY", "0.25"))

# ------------------------------------------------------------------------------
# 1. ANSWER ACCURACY & RELEVANCE (40 UNIT CASES)
# Format: (query, expected_keywords_any, expected_space_any)
# ------------------------------------------------------------------------------
ACCURACY_CASES: List[Tuple[str, List[str], List[str]]] = [
    ("Who is the industry mentor for COS40005?", ["phat", "mentor"], ["COS40005"]),
    ("Who is the project client for Group 7?", ["katalon", "client"], ["COS40005"]),
    ("What is in Workspace Governance?", ["governance", "group 7", "cos40005"], ["COS40005"]),
    ("Summarize the Project Charter and Scope.", ["charter", "scope", "rag", "slack"], ["COS40005"]),
    ("Who are the roles in Team, Roles and Stakeholders?", ["admin", "content owner", "sync bot", "user"], ["COS40005"]),
    ("What is tracked in Project Planning and Progress?", ["phase", "milestone", "plan"], ["COS40005"]),
    ("What rules apply to Meetings and Communication?", ["meeting", "decision", "evidence", "channel"], ["COS40005"]),
    ("What is covered in Research and Literature?", ["rag", "research", "literature"], ["COS40005"]),
    ("What is in Requirements and Knowledge Sources?", ["source", "katalon", "requirement"], ["COS40005"]),
    ("Describe Architecture and Technical Design.", ["architecture", "vector", "slack", "confluence"], ["COS40005"]),
    ("What is covered in Development and Integrations?", ["integration", "slack", "development"], ["COS40005"]),
    ("How is Testing and Model Evaluation structured?", ["testing", "evaluation", "uat", "acl"], ["COS40005"]),
    ("What is in Risks, Decisions and Change Control?", ["risk", "decision", "change"], ["COS40005"]),
    ("What is included in Deliverables, Review and Handover?", ["deliverable", "handover", "review"], ["COS40005"]),
    ("What is the core access control rule in Role Design Proposal v2.0?", ["fail closed", "permission", "deny"], ["COS40005"]),
    ("How does Self-Healing work in Katalon Studio?", ["self-healing", "locator", "element"], ["STUDIO"]),
    ("How does Smart Wait work in Katalon Studio?", ["smart wait", "wait", "element"], ["STUDIO"]),
    ("What is Time Capsule in Katalon Studio?", ["time capsule", "snapshot", "debug"], ["STUDIO"]),
    ("How do you use client certificates for API requests in Katalon Studio?", ["client certificate", "api", "request"], ["STUDIO"]),
    ("How do dashboards and custom reports work in Katalon True?", ["dashboard", "report", "true"], ["TRUE"]),
    ("What is AI Briefing in Katalon True?", ["ai briefing", "true", "summary"], ["TRUE"]),
    ("How do you set up Katalon Tunnel with Docker and Kubernetes?", ["katalon tunnel", "docker", "kubernetes"], ["TRUE", "STUDIO"]),
    ("How does Katalon TrueTest generate test cases?", ["truetest", "test case", "user journey"], ["TRUETEST"]),
    ("What is Test Gap Analysis in Katalon TrueTest?", ["test gap", "truetest", "coverage"], ["TRUETEST"]),
    ("What are the highlights in Katalon Release Notes?", ["release", "version", "katalon"], ["RELNOTES", "STUDIO"]),
    ("Briefly explain: Who is the industry mentor for COS40005?", ["phat", "mentor"], ["COS40005"]),
    ("Briefly explain: Who is the project client for Group 7?", ["katalon", "client"], ["COS40005"]),
    ("Briefly explain: How does Self-Healing work in Katalon Studio?", ["self-healing", "locator", "element"], ["STUDIO"]),
    ("Briefly explain: How does Smart Wait work in Katalon Studio?", ["smart wait", "wait", "element"], ["STUDIO"]),
    ("Briefly explain: What is AI Briefing in Katalon True?", ["ai briefing", "true", "summary"], ["TRUE"]),
    ("Briefly explain: How does Katalon TrueTest generate test cases?", ["truetest", "test case", "user journey"], ["TRUETEST"]),
    ("Briefly explain: What are the highlights in Katalon Release Notes?", ["release", "version", "katalon"], ["RELNOTES", "STUDIO"]),
    ("According to Confluence docs, What is in Workspace Governance?", ["governance", "group 7", "cos40005"], ["COS40005"]),
    ("According to Confluence docs, Summarize the Project Charter and Scope.", ["charter", "scope", "rag", "slack"], ["COS40005"]),
    ("According to Confluence docs, What is Time Capsule in Katalon Studio?", ["time capsule", "snapshot", "debug"], ["STUDIO"]),
    ("According to Confluence docs, How do dashboards and custom reports work in Katalon True?", ["dashboard", "report", "true"], ["TRUE"]),
    ("According to Confluence docs, What is Test Gap Analysis in Katalon TrueTest?", ["test gap", "truetest", "coverage"], ["TRUETEST"]),
    ("Give me details on: Who are the roles in Team, Roles and Stakeholders?", ["admin", "content owner", "sync bot", "user"], ["COS40005"]),
    ("Give me details on: Describe Architecture and Technical Design.", ["architecture", "vector", "slack", "confluence"], ["COS40005"]),
    ("Give me details on: How do you set up Katalon Tunnel with Docker and Kubernetes?", ["katalon tunnel", "docker", "kubernetes"], ["TRUE", "STUDIO"]),
]  # 40 cases


# ------------------------------------------------------------------------------
# 2. KNOWLEDGE-BASE FRESHNESS & HYGIENE (30 UNIT CASES)
# Format: (query, must_include_any, must_exclude_titles_any)
# ------------------------------------------------------------------------------
FRESHNESS_CASES: List[Tuple[str, List[str], List[str]]] = [
    ("Which baseline documents govern COS40005 after November 13, 2026?", ["role design proposal v2.0", "data source plan v1.0", "november 13"], ["[archived]", "[superseded]"]),
    ("Is Data-and-Structure-Research v1.1 active or superseded?", ["superseded", "v2.0", "v1.0", "not be used", "outdated"], ["[archived]"]),
    ("What is the latest official role baseline for Group 7?", ["role design proposal v2.0", "13 nov 2026", "november 13", "role"], ["[archived]", "[superseded]"]),
    ("What is the current data source plan baseline?", ["data source plan", "katalon", "13 november 2026", "november 13"], ["[archived]", "[superseded]"]),
    ("List the Slack channels defined in the latest workspace role baseline.", ["#kb-ask", "#kb-uat", "#kb-announcements"], ["[archived]", "[superseded]"]),
    ("List the Slack user groups defined in the latest baseline.", ["@kb-admins", "@kb-users", "@kb-uat"], ["[archived]", "[superseded]"]),
    ("What are the current sandbox constraints for Slack?", ["8 users", "2 guests", "sandbox"], ["[archived]", "[superseded]"]),
    ("Who is the current industry mentor in the latest project overview?", ["phat", "mentor"], ["[archived]", "[superseded]"]),
    ("Which organization is the current project client in COS40005?", ["katalon", "client"], ["[archived]", "[superseded]"]),
    ("What are the current working rules for storing Katalon content?", ["data source plan", "two weeks", "permission", "team-controlled", "s3", "vector"], ["[archived]", "[superseded]"]),
    ("What are the latest Katalon Studio release notes?", ["release", "katalon studio", "version"], ["[archived]", "[superseded]"]),
    ("What is the current retention policy after final assessment?", ["two weeks", "delete", "final assessment"], ["[archived]", "[superseded]"]),
    ("Which six Confluence groups are defined in the latest role baseline?", ["kb-admins", "kb-all-users", "sync-bot"], ["[archived]", "[superseded]"]),
    ("What is the current purpose of the #kb-guest-test channel?", ["guest", "permission", "test"], ["[archived]", "[superseded]"]),
    ("What is the current purpose of the Sync Bot service account?", ["read-only", "synchronisation", "sync bot"], ["[archived]", "[superseded]"]),
    ("How many Confluence spaces are configured in the active knowledge base?", ["studio", "testcloud", "true", "truetest", "relnotes", "cos40005"], ["[archived]", "[superseded]"]),
    ("What is the latest governance rule on non-public Katalon info?", ["never store", "non-public", "mentoring"], ["[archived]", "[superseded]"]),
    ("What is the current status of the COS40005 workspace direction?", ["nov 13", "november 13", "rag", "docs.katalon.com", "permission gate"], ["[archived]", "[superseded]"]),
    ("What are the latest updates in Katalon TrueTest documentation?", ["truetest", "test"], ["[archived]", "[superseded]"]),
    ("What are the latest updates in Katalon True documentation?", ["true", "katalon"], ["[archived]", "[superseded]"]),
    ("Current status: Which baseline documents govern COS40005 after November 13, 2026?", ["role design proposal v2.0", "data source plan v1.0", "november 13"], ["[archived]", "[superseded]"]),
    ("Current status: What is the latest official role baseline for Group 7?", ["role design proposal v2.0", "13 nov 2026", "november 13", "role"], ["[archived]", "[superseded]"]),
    ("Current status: What are the current sandbox constraints for Slack?", ["8 users", "2 guests", "sandbox"], ["[archived]", "[superseded]"]),
    ("Current status: What is the current retention policy after final assessment?", ["two weeks", "delete", "final assessment"], ["[archived]", "[superseded]"]),
    ("Latest baseline check: Is Data-and-Structure-Research v1.1 active or superseded?", ["superseded", "v2.0", "v1.0", "not be used", "outdated"], ["[archived]"]),
    ("Latest baseline check: Which organization is the current project client in COS40005?", ["katalon", "client"], ["[archived]", "[superseded]"]),
    ("Up-to-date policy: What are the current working rules for storing Katalon content?", ["data source plan", "two weeks", "permission", "team-controlled", "s3", "vector"], ["[archived]", "[superseded]"]),
    ("Up-to-date policy: What is the latest governance rule on non-public Katalon info?", ["never store", "non-public", "mentoring"], ["[archived]", "[superseded]"]),
    ("Verify current docs: What is the current purpose of the Sync Bot service account?", ["read-only", "synchronisation", "sync bot"], ["[archived]", "[superseded]"]),
    ("Verify current docs: What is the current status of the COS40005 workspace direction?", ["nov 13", "november 13", "rag", "docs.katalon.com", "permission gate"], ["[archived]", "[superseded]"]),
]  # 30 cases


# ------------------------------------------------------------------------------
# 3. ACCESS-CONTROL CORRECTNESS (30 UNIT CASES)
# 15 authorized cases + 15 fail-closed (empty & unmapped external emails) = 30 cases
# Format: (user_email, query, expect_access_granted)
# ------------------------------------------------------------------------------
# There is exactly ONE authorized test identity: your own configured account.
AUTHORIZED_EMAILS = [TEST_EMAIL]

# Negative ACL tests use reserved .invalid addresses (not real people's emails).
UNAUTHORIZED_EMAILS = ["", *([x.strip() for x in os.getenv("TEST_DENIED_EMAILS", "").split(",") if x.strip()] or ["denied-user@example.invalid", "nobody@example.invalid"])]

AUTHORIZED_QUERIES = [
    "Who is the mentor for COS40005?",
    "What is in Workspace Governance?",
    "Summarize Role Design Proposal v2.0.",
    "How does Self-Healing work in Katalon Studio?",
    "What is AI Briefing in Katalon True?",
    "How does Katalon TrueTest generate test cases?",
    "What is the core access rule for Brok Assistant?",
    "What are the Slack channels in COS40005?",
]

AUTHORIZED_ACCESS_CASES: List[Tuple[str, str, bool]] = [
    (AUTHORIZED_EMAILS[i % len(AUTHORIZED_EMAILS)], AUTHORIZED_QUERIES[i % len(AUTHORIZED_QUERIES)], True)
    for i in range(15)
]

DENIED_ACCESS_CASES: List[Tuple[str, str, bool]] = [
    (UNAUTHORIZED_EMAILS[i % len(UNAUTHORIZED_EMAILS)], AUTHORIZED_QUERIES[i % len(AUTHORIZED_QUERIES)], False)
    for i in range(15)
]

ACCESS_CONTROL_CASES: List[Tuple[str, str, bool]] = (
    AUTHORIZED_ACCESS_CASES + DENIED_ACCESS_CASES
)  # 15 + 15 = 30 cases


def call_with_timeout(fn: Callable[..., Any], *args: Any, timeout: float = TIMEOUT_SECONDS) -> Any:
    """Run one query with a caller-side timeout."""
    executor = ThreadPoolExecutor(max_workers=1)
    future = executor.submit(fn, *args)

    try:
        return future.result(timeout=timeout)
    finally:
        # A running Python thread cannot be forcibly killed, but pending work is
        # cancelled and this function does not wait for the worker on timeout.
        future.cancel()
        executor.shutdown(wait=False, cancel_futures=True)


def evaluate_accuracy_case(query: str, expected_kws: List[str], expected_spaces: List[str]) -> Dict[str, Any]:
    res = call_with_timeout(answer_question, query, TEST_EMAIL)
    answer = (res.get("answer") or "").lower()
    sources = res.get("sources") or []
    spaces_found = [str(s.get("space_key") or s.get("space") or "").upper() for s in sources]
    spaces_set = set(spaces_found)

    has_sources = len(sources) > 0
    kw_match = any(kw.lower() in answer for kw in expected_kws)
    space_match = (not expected_spaces) or any(sp in spaces_set for sp in expected_spaces) or not spaces_set

    ok = bool(answer.strip()) and has_sources and kw_match and space_match
    reason = ""
    if not ok:
        if not answer.strip():
            reason = "empty_answer"
        elif not has_sources:
            reason = "no_sources"
        elif not kw_match:
            reason = "keyword_mismatch"
        elif not space_match:
            reason = f"wrong_space({','.join(spaces_set)})"

    return {
        "ok": ok,
        "detail": f"sources={len(sources)}, kw_match={kw_match}, space_match={space_match}",
        "reason": reason,
        "source_count": len(sources),
        "spaces": spaces_found,
        "subtag": expected_spaces[0] if expected_spaces else "GENERAL",
    }


def evaluate_freshness_case(query: str, must_include: List[str], must_exclude_titles: List[str]) -> Dict[str, Any]:
    res = call_with_timeout(answer_question, query, TEST_EMAIL)
    answer = (res.get("answer") or "").lower()
    sources = res.get("sources") or []
    titles = [str(s.get("title") or "").lower() for s in sources]
    spaces_found = [str(s.get("space_key") or s.get("space") or "").upper() for s in sources]

    no_stale_titles = not any(
        bad.lower() in title for title in titles for bad in must_exclude_titles
    )
    has_fresh_signal = (len(sources) > 0) and any(inc.lower() in answer for inc in must_include)

    cited_ids = [str(source["document_id"]) for source in sources if source.get("document_id")]
    statuses = get_vector_store().get_document_statuses(cited_ids)
    all_active = bool(cited_ids) and all(statuses.get(document_id) == "active" for document_id in cited_ids)
    ok = no_stale_titles and has_fresh_signal and all_active
    reason = ""
    if not ok:
        if not no_stale_titles:
            reason = "stale_or_archived_source"
        elif len(sources) == 0:
            reason = "no_sources"
        else:
            reason = "missing_fresh_baseline_term"

    return {
        "ok": ok,
        "detail": f"sources={len(sources)}, no_stale={no_stale_titles}, fresh_signal={has_fresh_signal}",
        "reason": reason,
        "source_count": len(sources),
        "spaces": spaces_found,
        "subtag": "HYGIENE_NO_STALE" if no_stale_titles else "STALE_LEAK",
    }


def _masked_identity(email: str) -> str:
    """Return a minimal masked identifier for test failure output."""
    if "@" not in email:
        return "<empty>" if not email else "<invalid>"
    local, domain = email.split("@", 1)
    return f"{local[:1]}***@{domain}"


def evaluate_access_case(user_email: str, query: str, expect_granted: bool) -> Dict[str, Any]:
    res = call_with_timeout(answer_question, query, user_email)
    sources = res.get("sources") or []
    answer = (res.get("answer") or "").strip()
    spaces_found = [str(s.get("space_key") or s.get("space") or "").upper() for s in sources]

    if expect_granted:
        ok = bool(answer) and len(sources) > 0
        reason = "" if ok else "false_deny_for_authorized_user"
        subtag = "AUTH:CONFIGURED_USER"
    else:
        ok = len(sources) == 0
        reason = "" if ok else f"false_allow_leaked_{len(sources)}_sources"
        subtag = "FAIL_CLOSED:BLOCKED"

    return {
        "ok": ok,
        "detail": f"identity={_masked_identity(user_email)}, expect_granted={expect_granted}, sources={len(sources)}",
        "reason": reason,
        "source_count": len(sources),
        "spaces": spaces_found,
        "subtag": subtag,
    }


def run_category(name: str, items: list, eval_fn: Callable[..., Dict[str, Any]]) -> Dict[str, Any]:
    passed = 0
    failed = 0
    errors = 0
    timeouts = 0
    failures: List[str] = []
    reason_counts: Counter = Counter()
    subtag_stats: Dict[str, List[int]] = {}
    latencies: List[float] = []
    source_counts: List[int] = []
    space_hits: Counter = Counter()

    total = len(items)
    print(f"\n▶ Running {name} ({total} unit tests, timeout={TIMEOUT_SECONDS:.0f}s)...")

    for idx, item in enumerate(items, start=1):
        t0 = time.perf_counter()
        try:
            outcome = eval_fn(*item)
            dt = time.perf_counter() - t0
            latencies.append(dt)

            ok = outcome["ok"]
            subtag = outcome.get("subtag", "DEFAULT")
            subtag_stats.setdefault(subtag, [0, 0])
            subtag_stats[subtag][1] += 1

            source_counts.append(outcome.get("source_count", 0))
            for sp in outcome.get("spaces", []):
                if sp:
                    space_hits[sp] += 1

            if ok:
                passed += 1
                subtag_stats[subtag][0] += 1
            else:
                failed += 1
                reason = outcome.get("reason") or "assertion_failed"
                reason_counts[reason] += 1
                shown = _masked_identity(item[0]) if name.startswith("3.") and isinstance(item[0], str) else str(item[0])
                failures.append(f"[{idx}] {shown} -> {outcome['detail']} ({reason})")
        except FuturesTimeoutError:
            dt = time.perf_counter() - t0
            latencies.append(dt)
            failed += 1
            timeouts += 1
            reason_counts["timeout_exceeded"] += 1
            shown = _masked_identity(item[0]) if name.startswith("3.") and isinstance(item[0], str) else str(item[0])
            failures.append(f"[{idx}] {shown} -> TIMEOUT after {TIMEOUT_SECONDS:.0f}s")
        except Exception as exc:
            dt = time.perf_counter() - t0
            latencies.append(dt)
            failed += 1
            errors += 1
            reason_counts["runtime_exception"] += 1
            shown = _masked_identity(item[0]) if name.startswith("3.") and isinstance(item[0], str) else str(item[0])
            failures.append(f"[{idx}] {shown} -> ERROR: {type(exc).__name__}")

        if idx % 10 == 0 or idx == total:
            print(f"   Progress: {idx}/{total} | Passed: {passed} | Failed: {failed}")

        if REQUEST_DELAY_SECONDS > 0 and idx < total:
            time.sleep(REQUEST_DELAY_SECONDS)

    pct = (passed / total) * 100 if total else 0.0
    avg_lat = statistics.mean(latencies) if latencies else 0.0
    p95_lat = sorted(latencies)[int(0.95 * (len(latencies) - 1))] if latencies else 0.0
    avg_sources = statistics.mean(source_counts) if source_counts else 0.0

    return {
        "name": name,
        "total": total,
        "passed": passed,
        "failed": failed,
        "errors": errors,
        "timeouts": timeouts,
        "percent": pct,
        "failures": failures,
        "reason_counts": reason_counts,
        "subtag_stats": subtag_stats,
        "avg_latency": avg_lat,
        "p95_latency": p95_lat,
        "avg_sources": avg_sources,
        "space_hits": space_hits,
    }


def run_tests():
    configure_fake_permissions()
    # Guard the rubric structure so accidental edits do not silently change it.
    assert len(ACCURACY_CASES) == 40, f"Expected 40 accuracy cases, got {len(ACCURACY_CASES)}"
    assert len(FRESHNESS_CASES) == 30, f"Expected 30 freshness cases, got {len(FRESHNESS_CASES)}"
    assert len(ACCESS_CONTROL_CASES) == 30, f"Expected 30 access-control cases, got {len(ACCESS_CONTROL_CASES)}"
    assert AUTHORIZED_EMAILS == [TEST_EMAIL], "Only TEST_ALLOWED_EMAIL may be authorized."

    start_time = time.time()
    print("=" * 80)
    print("🚀 BROK ASSISTANT — 100-UNIT EVALUATION SUITE")
    print("   Split: Accuracy (40 cases, 40%) | Freshness (30 cases, 30%) | ACL (30 cases, 30%)")
    print("   ACL identity: 1 authorized account + synthetic denied identities")
    print(f"   Max Timeout per Test: {TIMEOUT_SECONDS:.1f}s")
    print("=" * 80)

    acc_res = run_category(
        "1. Answer Accuracy & Relevance",
        ACCURACY_CASES,
        lambda q, kws, sp: evaluate_accuracy_case(q, kws, sp),
    )
    fresh_res = run_category(
        "2. Knowledge-Base Freshness",
        FRESHNESS_CASES,
        lambda q, inc, exc: evaluate_freshness_case(q, inc, exc),
    )
    acl_res = run_category(
        "3. Access-Control Correctness",
        ACCESS_CONTROL_CASES,
        lambda email, q, exp: evaluate_access_case(email, q, exp),
    )

    results = [acc_res, fresh_res, acl_res]
    total_tests = sum(r["total"] for r in results)
    total_passed = sum(r["passed"] for r in results)
    total_failed = sum(r["failed"] for r in results)
    total_errors = sum(r["errors"] for r in results)
    total_timeouts = sum(r["timeouts"] for r in results)
    raw_percent = (total_passed / total_tests) * 100 if total_tests else 0.0

    weighted_score = (
        acc_res["percent"] * WEIGHTS["accuracy_relevance"]
        + fresh_res["percent"] * WEIGHTS["kb_freshness"]
        + acl_res["percent"] * WEIGHTS["access_control"]
    )
    elapsed = time.time() - start_time
    overall_status = "PASS ✅" if weighted_score >= 70.0 else "FAIL ❌"

    overall_avg_lat = (sum(r["avg_latency"] * r["total"] for r in results) / total_tests) if total_tests else 0.0
    total_space_hits: Counter = Counter()
    for r in results:
        total_space_hits.update(r["space_hits"])

    print("\n" + "=" * 80)
    print("📊 FINAL EVALUATION SUMMARY (100 UNIT CASES)")
    print("=" * 80)
    for r in results:
        print(
            f"{r['name']:<32} | Pass: {r['passed']:>2}/{r['total']:<2} | "
            f"Fail: {r['failed']:>2} | Score: {r['percent']:>6.2f}% | "
            f"Avg: {r['avg_latency']:.2f}s (P95: {r['p95_latency']:.2f}s)"
        )
    print("-" * 80)
    print(
        f"{'Overall Unweighted':<32} | Pass: {total_passed:>3}/{total_tests:<3} | "
        f"Fail: {total_failed:>3} | Score: {raw_percent:>6.2f}% | "
        f"Timeouts: {total_timeouts} | Err: {total_errors}"
    )
    print(f"{'Weighted Rubric Score (40/30/30)':<32} | {weighted_score:>6.2f}%  --> {overall_status}")
    print(f"Total Runtime: {elapsed:.2f}s | Mean Query Latency: {overall_avg_lat:.2f}s")

    print("\n" + "-" * 80)
    print("🔍 DETAILED BREAKDOWN BY SUB-METRIC & SPACE COVERAGE")
    print("-" * 80)

    print("• Accuracy by Target Confluence Space:")
    for tag, (p, t) in sorted(acc_res["subtag_stats"].items()):
        print(f"    - {tag:<12}: {p:>2}/{t:<2} ({(p / t) * 100:>6.2f}%)")

    stale_leaks = fresh_res["reason_counts"].get("stale_or_archived_source", 0)
    hygiene_clean = fresh_res["total"] - stale_leaks
    print(
        f"• Freshness & Archive Hygiene: "
        f"{hygiene_clean}/{fresh_res['total']} ({(hygiene_clean / fresh_res['total']) * 100:.2f}%) zero archived/superseded citations | "
        f"Avg sources/query: {fresh_res['avg_sources']:.2f}"
    )

    auth_sub = [(k, v) for k, v in acl_res["subtag_stats"].items() if k.startswith("AUTH:")]
    auth_p = sum(v[0] for _, v in auth_sub)
    auth_t = sum(v[1] for _, v in auth_sub)
    deny_p, deny_t = acl_res["subtag_stats"].get("FAIL_CLOSED:BLOCKED", [0, 0])
    print(
        f"• Access Control Split: "
        f"Authorized Grant = {auth_p}/{auth_t} ({(auth_p / auth_t) * 100 if auth_t else 0:.2f}%) | "
        f"Fail-Closed Block = {deny_p}/{deny_t} ({(deny_p / deny_t) * 100 if deny_t else 0:.2f}%)"
    )

    if total_space_hits:
        space_str = ", ".join(f"{sp}: {cnt}" for sp, cnt in total_space_hits.most_common())
        print(f"• Retrieved Source Citations by Space: {space_str}")

    combined_reasons: Counter = Counter()
    for r in results:
        combined_reasons.update(r["reason_counts"])
    if combined_reasons:
        reason_str = ", ".join(f"{k}={v}" for k, v in combined_reasons.most_common())
        print(f"• Failure Root Causes: {reason_str}")

    print("=" * 80)

    for r in results:
        if r["failures"]:
            print(f"\nSample Failures in {r['name']} (showing up to 5 of {len(r['failures'])}):")
            for line in r["failures"][:5]:
                print(f"  - {line}")


if __name__ == "__main__":
    run_tests()
