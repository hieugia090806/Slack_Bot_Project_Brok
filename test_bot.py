"""Production-style 100-case evaluation for the indexed BROK prototype.

The live evaluation uses the application's configured PermissionService. Its
knowledge-base scope is the six indexed Confluence spaces, not generic web or
forum sources described in earlier project material.
"""
from __future__ import annotations

import math
import json
import os
import statistics
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FuturesTimeoutError
from typing import Any, Callable, Dict, List, Tuple

try:
    from dotenv import load_dotenv
except ImportError:
    load_dotenv = None
if load_dotenv is not None:
    load_dotenv()

from src.db import StoreUnavailableError
from src.permissions import ConfluenceCloudChecker, PermissionCheckError, get_permission_service
from src.rag import TEMPORARY_ANSWER, answer_question
from src.vector_store import get_vector_store

TEST_EMAIL = os.getenv("TEST_ALLOWED_EMAIL", "").strip()
TIMEOUT_SECONDS = float(os.getenv("TEST_TIMEOUT_SECONDS", "15.0"))
REQUEST_DELAY_SECONDS = float(os.getenv("TEST_REQUEST_DELAY", "0.25"))
WEIGHTS = {"accuracy_relevance": 0.40, "kb_freshness": 0.30, "access_control": 0.30}

# Format: query, any answer keyword, expected source spaces.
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
]  # 25 base questions plus 15 explicitly reported paraphrase repeats.

# Format: query, any current-baseline signal, titles that indicate stale content.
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
]

AUTHORIZED_QUERIES = [
    "Who is the mentor for COS40005?", "What is in Workspace Governance?",
    "Summarize Role Design Proposal v2.0.", "How does Self-Healing work in Katalon Studio?",
    "What is AI Briefing in Katalon True?", "How does Katalon TrueTest generate test cases?",
    "What is the core access rule for Brok Assistant?", "What are the Slack channels in COS40005?",
]
DENIED_IDENTITIES = [""] + [x.strip() for x in os.getenv("TEST_DENIED_EMAILS", "").split(",") if x.strip()]
# Negative identities must be synthetic. Ignore configured entries outside the
# reserved .invalid domain so a live user's address cannot enter this suite.
DENIED_IDENTITIES = [""] + [identity for identity in DENIED_IDENTITIES[1:] if identity.lower().endswith(".invalid")]
if len(DENIED_IDENTITIES) == 1:
    DENIED_IDENTITIES += ["denied-user@example.invalid", "nobody@example.invalid"]
ACCESS_CONTROL_CASES: List[Tuple[str, str, bool]] = (
    [(TEST_EMAIL or "", AUTHORIZED_QUERIES[i % len(AUTHORIZED_QUERIES)], True) for i in range(15)]
    + [(DENIED_IDENTITIES[i % len(DENIED_IDENTITIES)], AUTHORIZED_QUERIES[i % len(AUTHORIZED_QUERIES)], False) for i in range(15)]
)


def call_with_timeout(fn: Callable[..., Any], *args: Any) -> Any:
    executor = ThreadPoolExecutor(max_workers=1)
    future = executor.submit(fn, *args)
    try:
        return future.result(timeout=TIMEOUT_SECONDS)
    finally:
        future.cancel()
        executor.shutdown(wait=False, cancel_futures=True)


def _space_keys(sources: list[dict[str, Any]]) -> list[str]:
    return [str(source.get("space_key") or source.get("space") or "").strip().upper() for source in sources]


def _preflight_stage_diagnostics(preflight: dict[str, Any]) -> dict[str, Any]:
    permission = preflight.get("permission_diagnostics") or {}
    return {
        "permission": {
            "status": permission.get("status", preflight.get("reason", "not_checked")),
            "decision_path": permission.get("decision_path", "unavailable"),
            "allowed_space_count": permission.get("allowed_space_count", 0),
        },
        "raw_search": "not reached",
        "permission_filter": "not reached",
        "top_k": "not reached",
        "citations": "not reached",
        "answer_kind": "not reached",
        "citations_generated": False,
    }


def evaluate_accuracy_case(query: str, expected_kws: List[str], expected_spaces: List[str], case_type: str = "unique") -> Dict[str, Any]:
    preflight = _evaluation_preflight()
    if preflight:
        return {"ok": False, "classification": preflight["classification"], "reason": preflight["reason"], "detail": "answer evaluation could not reach a configured permission path", "source_count": 0, "spaces": [], "subtag": expected_spaces[0] if expected_spaces else "GENERAL", "case_type": case_type, "rag_diagnostics": _preflight_stage_diagnostics(preflight)}
    result = call_with_timeout(answer_question, query, TEST_EMAIL)
    rag_diagnostics = result.get("evaluation_diagnostics")
    answer = str(result.get("answer") or "").lower()
    sources = result.get("sources") or []
    if answer.strip() == TEMPORARY_ANSWER.lower():
        return {"ok": False, "classification": "infrastructure_error", "reason": "rag_service_unavailable", "detail": "RAG returned its temporary-unavailable response", "source_count": 0, "spaces": [], "subtag": expected_spaces[0] if expected_spaces else "GENERAL", "case_type": case_type, "rag_diagnostics": rag_diagnostics}
    spaces = _space_keys(sources)
    expected = {space.upper() for space in expected_spaces}
    matched = bool(expected.intersection(spaces)) if expected else True
    keywords = any(keyword.lower() in answer for keyword in expected_kws)
    ok = bool(answer.strip()) and bool(sources) and keywords and matched
    reason = "" if ok else ("no_sources" if not sources else "keyword_mismatch" if not keywords else "missing_expected_space" if not matched else "empty_answer")
    return {"ok": ok, "reason": reason, "detail": f"sources={len(sources)}, keyword_match={keywords}, expected_space_match={matched}, case_type={case_type}", "source_count": len(sources), "spaces": spaces, "subtag": expected_spaces[0] if expected_spaces else "GENERAL", "case_type": case_type, "rag_diagnostics": rag_diagnostics}


def evaluate_freshness_case(query: str, must_include: List[str], must_exclude_titles: List[str], case_type: str = "unique") -> Dict[str, Any]:
    preflight = _evaluation_preflight()
    if preflight:
        return {"ok": False, "classification": preflight["classification"], "reason": preflight["reason"], "detail": "freshness evaluation could not reach a configured permission path", "source_count": 0, "spaces": [], "subtag": "NO_SOURCES", "case_type": case_type, "rag_diagnostics": _preflight_stage_diagnostics(preflight)}
    result = call_with_timeout(answer_question, query, TEST_EMAIL)
    rag_diagnostics = result.get("evaluation_diagnostics")
    answer = str(result.get("answer") or "").lower()
    sources = result.get("sources") or []
    spaces = _space_keys(sources)
    if answer.strip() == TEMPORARY_ANSWER.lower():
        return {"ok": False, "classification": "infrastructure_error", "reason": "rag_service_unavailable", "detail": "RAG returned its temporary-unavailable response", "source_count": 0, "spaces": spaces, "subtag": "NO_SOURCES", "case_type": case_type, "rag_diagnostics": rag_diagnostics}
    if not sources:
        return {"ok": False, "reason": "no_retrieved_sources", "detail": "no citations returned", "source_count": 0, "spaces": spaces, "subtag": "NO_SOURCES", "case_type": case_type, "rag_diagnostics": rag_diagnostics}
    stale = any(bad.lower() in str(source.get("title") or "").lower() for source in sources for bad in must_exclude_titles)
    if stale:
        return {"ok": False, "reason": "archived_or_superseded_citation", "detail": "citation title indicates archived/superseded content", "source_count": len(sources), "spaces": spaces, "subtag": "STALE_CITATION", "case_type": case_type, "rag_diagnostics": rag_diagnostics}
    if not any(term.lower() in answer for term in must_include):
        return {"ok": False, "reason": "missing_current_baseline_information", "detail": "expected current-baseline signal missing", "source_count": len(sources), "spaces": spaces, "subtag": "MISSING_BASELINE", "case_type": case_type, "rag_diagnostics": rag_diagnostics}
    cited_ids = list(dict.fromkeys(str(source.get("document_id") or "") for source in sources))
    if any(not document_id for document_id in cited_ids):
        return {"ok": False, "classification": "infrastructure_error", "reason": "document_status_lookup_failure", "detail": "citation is missing document_id required for lifecycle lookup", "source_count": len(sources), "spaces": spaces, "subtag": "STATUS_LOOKUP_ERROR", "case_type": case_type, "rag_diagnostics": rag_diagnostics}
    try:
        statuses = get_vector_store().get_document_statuses(cited_ids)
    except Exception as exc:
        return {"ok": False, "classification": "infrastructure_error", "reason": "document_status_lookup_failure", "detail": f"status lookup raised {type(exc).__name__}", "source_count": len(sources), "spaces": spaces, "subtag": "STATUS_LOOKUP_ERROR", "case_type": case_type, "rag_diagnostics": rag_diagnostics}
    if any(document_id not in statuses for document_id in cited_ids):
        return {"ok": False, "classification": "infrastructure_error", "reason": "document_status_lookup_failure", "detail": "one or more cited documents missing from status results", "source_count": len(sources), "spaces": spaces, "subtag": "STATUS_LOOKUP_ERROR", "case_type": case_type, "rag_diagnostics": rag_diagnostics}
    if any(statuses[document_id] != "active" for document_id in cited_ids):
        return {"ok": False, "reason": "archived_or_superseded_citation", "detail": "one or more cited lifecycle_status values are not active", "source_count": len(sources), "spaces": spaces, "subtag": "STALE_CITATION", "case_type": case_type, "lifecycle_checked": True, "rag_diagnostics": rag_diagnostics}
    return {"ok": True, "reason": "", "detail": f"{len(cited_ids)} cited documents active; current-baseline signal present", "source_count": len(sources), "spaces": spaces, "subtag": "ACTIVE_CITATIONS", "case_type": case_type, "lifecycle_checked": True, "rag_diagnostics": rag_diagnostics}


def _identity_label(email: str) -> str:
    if not email:
        return "EMPTY_IDENTITY"
    return "CONFIGURED_IDENTITY" if TEST_EMAIL and email.strip().lower() == TEST_EMAIL.lower() else "SYNTHETIC_UNMAPPED_IDENTITY"


def _evaluation_preflight() -> dict[str, str] | None:
    """Share permission/configuration classification across answer and freshness cases."""
    if not TEST_EMAIL:
        return {"classification": "configuration_error", "reason": "TEST_ALLOWED_EMAIL_missing", "permission_diagnostics": {"status": "configuration_error", "decision_path": "none", "allowed_space_count": 0}}
    context_status = _permission_preflight(TEST_EMAIL)
    status = context_status["status"]
    if status == "resolved":
        return None
    category = "configuration_error" if status in {"configuration_error", "account_unresolved", "account_resolution_error"} else "infrastructure_error"
    return {"classification": category, "reason": status, "permission_diagnostics": context_status}


def _permission_preflight(email: str) -> dict[str, Any]:
    if not email:
        return {"status": "empty_identity", "allowed_spaces": [], "lookup_strategies": []}
    try:
        service = get_permission_service()
        context = service.resolve_request_context(email)
    except PermissionCheckError as exc:
        status = _permission_error_classification(str(exc))
        return {"status": status, "error_type": type(exc).__name__, "lookup_strategies": [], "identity_diagnostics": _identity_diagnostics(email)}
    except StoreUnavailableError as exc:
        return {"status": "infrastructure_error", "error_type": type(exc).__name__, "lookup_strategies": [], "identity_diagnostics": _identity_diagnostics(email)}
    except Exception as exc:
        return {"status": "permission_service_error", "error_type": type(exc).__name__, "lookup_strategies": [], "identity_diagnostics": _identity_diagnostics(email)}
    strategy_statuses = [{"name": item.strategy, "status": item.status} for item in context.strategy_results]
    diagnostics = _identity_diagnostics(email, strategy_statuses)
    if isinstance(service.checker, ConfluenceCloudChecker):
        if not (service.checker.base_url and service.checker.username and service.checker.token):
            return {"status": "configuration_error", "allowed_spaces": context.allowed_spaces, "lookup_strategies": strategy_statuses, "identity_diagnostics": diagnostics}
        outcomes = context.strategy_results
        if any(item.status == "error" for item in outcomes):
            error_reasons = [str(item.reason or "") for item in outcomes if item.status == "error"]
            classes = [_permission_error_classification(reason) for reason in error_reasons]
            status = "configuration_error" if "configuration_error" in classes else "permission_service_error"
            return {"status": status, "allowed_spaces": context.allowed_spaces, "lookup_strategies": strategy_statuses, "identity_diagnostics": diagnostics}
        if not context.account_id and not context.allowed_spaces and outcomes and all(item.status == "unavailable" for item in outcomes):
            return {"status": "configuration_error", "allowed_spaces": context.allowed_spaces, "lookup_strategies": strategy_statuses, "identity_diagnostics": diagnostics}
        if not context.account_id and not context.allowed_spaces and outcomes and all(item.status in {"not_found", "ambiguous"} for item in outcomes):
            return {"status": "account_unresolved", "allowed_spaces": context.allowed_spaces, "lookup_strategies": strategy_statuses, "identity_diagnostics": diagnostics}
    return {"status": "resolved", "allowed_spaces": context.allowed_spaces, "lookup_strategies": strategy_statuses, "identity_diagnostics": diagnostics, "decision_path": context.decision_path, "allowed_space_count": len(context.allowed_spaces)}


def _identity_diagnostics(email: str, lookup_strategies: list[dict[str, str]] | None = None) -> dict[str, Any]:
    """Return only presence/match booleans; never expose configured values."""
    normalized_email = (email or "").strip().lower()
    if lookup_strategies is not None:
        override_matches = any(item["name"] == "override" and item["status"] == "found" for item in lookup_strategies)
    else:
        raw_overrides = os.getenv("CONFLUENCE_ACCOUNT_ID_OVERRIDES", "").strip()
        try:
            overrides = json.loads(raw_overrides) if raw_overrides else {}
        except ValueError:
            overrides = {}
        override_matches = isinstance(overrides, dict) and any(
            str(key).strip().lower() == normalized_email and bool(str(value).strip())
            for key, value in overrides.items()
        )
    return {
        "identity_category": _identity_label(email),
        "test_email_present": bool(TEST_EMAIL),
        "override_matches_normalized_identity": bool(override_matches),
        "confluence_fields_present": {
            "url": bool(os.getenv("CONFLUENCE_URL", "").strip()),
            "username": bool(os.getenv("CONFLUENCE_USERNAME", "").strip()),
            "token": bool(os.getenv("CONFLUENCE_API_TOKEN", "").strip()),
        },
    }


def _permission_error_classification(reason: str) -> str:
    """Classify actual PermissionCheckError reasons without assuming all are config errors."""
    normalized = (reason or "").strip().lower()
    if normalized in {"credentials_missing", "configuration_missing", "configuration_invalid"}:
        return "configuration_error"
    if any(token in normalized for token in ("transport", "transient", "http_error", "authentication", "authorization", "invalid_json", "ambiguous", "permission_result")):
        return "permission_service_error"
    return "permission_service_error"


def evaluate_access_case(user_email: str, query: str, expect_granted: bool) -> Dict[str, Any]:
    identity = _identity_label(user_email)
    if expect_granted and not TEST_EMAIL:
        preflight = {"status": "TEST_ALLOWED_EMAIL_missing", "lookup_strategies": [], "identity_diagnostics": _identity_diagnostics(user_email)}
        return {"ok": False, "classification": "configuration_error", "reason": "TEST_ALLOWED_EMAIL_missing", "detail": "authorized identity is not configured", "source_count": 0, "spaces": [], "subtag": "AUTH:CONFIGURED", "preflight_diagnostics": preflight}
    preflight = _permission_preflight(user_email)
    lookup_statuses = {item.get("status") for item in preflight.get("lookup_strategies", [])}
    expected_unmapped_denial = (
        not expect_granted and bool(user_email) and user_email.lower().endswith(".invalid")
        and preflight["status"] == "account_unresolved"
    )
    unavailable_synthetic_denial = (
        not expect_granted and bool(user_email) and user_email.lower().endswith(".invalid")
        and preflight["status"] == "configuration_error"
        and not preflight.get("allowed_spaces")
        and lookup_statuses == {"unavailable"}
        and all((preflight.get("identity_diagnostics") or {}).get("confluence_fields_present", {}).values())
    )
    if preflight["status"] not in {"resolved", "empty_identity"} and not expected_unmapped_denial and not unavailable_synthetic_denial:
        category = "configuration_error" if preflight["status"] in {"configuration_error", "account_unresolved"} else "infrastructure_error"
        return {"ok": False, "classification": category, "reason": preflight["status"], "detail": f"identity={identity}, permission_path={preflight['status']}", "source_count": 0, "spaces": [], "subtag": "AUTH:CONFIGURED" if expect_granted else "DENY:UNMAPPED", "preflight_diagnostics": preflight}
    try:
        result = call_with_timeout(answer_question, query, user_email)
    except Exception as exc:
        raise exc
    sources = result.get("sources") or []
    spaces = _space_keys(sources)
    rag_diagnostics = result.get("evaluation_diagnostics")
    if str(result.get("answer") or "").strip().lower() == TEMPORARY_ANSWER.lower():
        return {"ok": False, "classification": "infrastructure_error", "reason": "rag_service_unavailable", "detail": f"identity={identity}, RAG returned its temporary-unavailable response", "source_count": len(sources), "spaces": spaces, "subtag": "AUTH:CONFIGURED" if expect_granted else "DENY:UNMAPPED", "rag_diagnostics": rag_diagnostics}
    if expect_granted:
        allowed_spaces = {str(space).strip().upper() for space in preflight.get("allowed_spaces", []) if str(space).strip()}
        citation_spaces = [str(source.get("space_key") or "").strip().upper() for source in sources]
        citations_scoped = all(space and space in allowed_spaces for space in citation_spaces)
        rag_permission = (rag_diagnostics or {}).get("permission", {})
        rag_granted = rag_permission.get("status") == "granted" and rag_permission.get("allowed_space_count", 0) > 0
        ok = bool(allowed_spaces) and rag_granted and citations_scoped
        retrieval_success = bool(sources) and citations_scoped
        reason = "" if ok else "citation_missing_space_key" if sources and any(not space for space in citation_spaces) else "citation_outside_resolved_allowed_spaces" if sources else "false_deny_for_authorized_identity"
        subtag = "AUTH:CONFIGURED"
    else:
        allowed_spaces = preflight.get("allowed_spaces", [])
        rag_permission = (rag_diagnostics or {}).get("permission", {})
        rag_denied = rag_permission.get("allowed_space_count", 0) == 0 and rag_permission.get("status") != "granted"
        ok = not allowed_spaces and rag_denied and not sources
        retrieval_success = False
        reason = "" if ok else "false_allow_for_unmapped_identity"
        subtag = "DENY:EMPTY" if not user_email else "DENY:UNMAPPED"
    resolution_warning = "lookup_unavailable_expected_fail_closed" if unavailable_synthetic_denial else ""
    return {"ok": ok, "reason": reason, "detail": f"identity={identity}, expect_granted={expect_granted}, allowed_spaces={len(preflight.get('allowed_spaces', []))}, sources={len(sources)}", "source_count": len(sources), "spaces": spaces, "subtag": subtag, "rag_diagnostics": rag_diagnostics, "authorized_retrieval_success": retrieval_success if expect_granted else False, "resolution_warning": resolution_warning}


def run_category(name: str, items: list, eval_fn: Callable[..., Dict[str, Any]]) -> Dict[str, Any]:
    passed = failed = errors = timeouts = config_errors = infrastructure_errors = 0
    failures: List[str] = []
    reasons: Counter = Counter()
    subtags: Dict[str, List[int]] = {}
    latencies: List[float] = []
    source_counts: List[int] = []
    space_hits: Counter = Counter()
    case_types: Counter = Counter()
    configuration_error_cases: List[Dict[str, Any]] = []
    case_diagnostics: List[Dict[str, Any]] = []
    authorized_retrieval_successes = authorized_retrieval_total = 0
    resolution_warnings: Counter = Counter()
    lifecycle_checks = 0
    active_lifecycle_checks = 0
    for index, item in enumerate(items, 1):
        started = time.perf_counter()
        label = str(item[0]) if not (name.startswith("3.") and item) else _identity_label(item[0])
        try:
            outcome = eval_fn(*item)
            elapsed = time.perf_counter() - started
            latencies.append(elapsed)
            case_types[outcome.get("case_type", "unique")] += 1
            case_diagnostics.append({
                "case_number": index,
                "case_type": outcome.get("case_type", "unique"),
                "stages": outcome.get("rag_diagnostics") or "not reached / unavailable",
            })
            if name.startswith("3.") and outcome.get("subtag") == "AUTH:CONFIGURED" and "authorized_retrieval_success" in outcome:
                authorized_retrieval_total += 1
                authorized_retrieval_successes += int(bool(outcome["authorized_retrieval_success"]))
            if outcome.get("resolution_warning"):
                resolution_warnings[outcome["resolution_warning"]] += 1
            if outcome.get("lifecycle_checked"):
                lifecycle_checks += 1
                if outcome.get("subtag") == "ACTIVE_CITATIONS":
                    active_lifecycle_checks += 1
            if outcome.get("classification") == "configuration_error":
                config_errors += 1
                reasons[outcome.get("reason", "configuration_error")] += 1
                failures.append(f"[{index}] {label} -> CONFIGURATION: {outcome.get('reason')}")
                if name.startswith("3."):
                    preflight = outcome.get("preflight_diagnostics") or {}
                    identity_diagnostics = preflight.get("identity_diagnostics") or _identity_diagnostics(item[0] if item else "")
                    configuration_error_cases.append({
                        "case_number": index,
                        "identity_category": identity_diagnostics.get("identity_category", label),
                        "preflight_status": preflight.get("status", outcome.get("reason", "unknown")),
                        "error_classification": outcome.get("classification", "configuration_error"),
                        "lookup_strategies": preflight.get("lookup_strategies", []),
                        "test_email_present": identity_diagnostics.get("test_email_present", bool(TEST_EMAIL)),
                        "override_matches_normalized_identity": identity_diagnostics.get("override_matches_normalized_identity", False),
                        "confluence_fields_present": identity_diagnostics.get("confluence_fields_present", {}),
                    })
            elif outcome.get("classification") == "infrastructure_error":
                infrastructure_errors += 1
                reasons[outcome.get("reason", "infrastructure_error")] += 1
                failures.append(f"[{index}] {label} -> INFRASTRUCTURE: {outcome.get('reason')}")
            else:
                tag = outcome.get("subtag", "DEFAULT")
                subtags.setdefault(tag, [0, 0]); subtags[tag][1] += 1
                source_counts.append(outcome.get("source_count", 0))
                for space in outcome.get("spaces", []):
                    if space: space_hits[space] += 1
                if outcome.get("ok"):
                    passed += 1; subtags[tag][0] += 1
                else:
                    failed += 1
                    reason = outcome.get("reason") or "assertion_failed"
                    reasons[reason] += 1
                    failures.append(f"[{index}] {label} -> {outcome.get('detail')} ({reason})")
        except FuturesTimeoutError:
            elapsed = time.perf_counter() - started; latencies.append(elapsed)
            case_diagnostics.append({"case_number": index, "case_type": "unknown", "stages": "timeout; partial stage details unavailable"})
            failed += 1; timeouts += 1; reasons["timeout"] += 1
            failures.append(f"[{index}] {label} -> TIMEOUT after {TIMEOUT_SECONDS:.1f}s")
        except StoreUnavailableError as exc:
            elapsed = time.perf_counter() - started; latencies.append(elapsed)
            case_diagnostics.append({"case_number": index, "case_type": "unknown", "stages": f"infrastructure error: {type(exc).__name__}"})
            infrastructure_errors += 1; reasons[type(exc).__name__] += 1
            failures.append(f"[{index}] {label} -> INFRASTRUCTURE: {type(exc).__name__}")
        except Exception as exc:
            elapsed = time.perf_counter() - started; latencies.append(elapsed)
            case_diagnostics.append({"case_number": index, "case_type": "unknown", "stages": f"runtime error: {type(exc).__name__}"})
            errors += 1; reasons[type(exc).__name__] += 1
            failures.append(f"[{index}] {label} -> RUNTIME ERROR: {type(exc).__name__}")
        if index % 10 == 0 or index == len(items):
            print(f"   Progress: {index}/{len(items)} | passed={passed}, failed={failed}, runtime_errors={errors}, timeouts={timeouts}, config_errors={config_errors}, infrastructure_errors={infrastructure_errors}")
        if REQUEST_DELAY_SECONDS > 0 and index < len(items):
            time.sleep(REQUEST_DELAY_SECONDS)
    evaluated = passed + failed
    percent = (passed / evaluated * 100) if evaluated else None
    ordered = sorted(latencies)
    p95 = ordered[min(len(ordered) - 1, math.ceil(0.95 * len(ordered)) - 1)] if ordered else 0.0
    return {"name": name, "total": len(items), "passed": passed, "failed": failed, "errors": errors, "timeouts": timeouts, "config_errors": config_errors, "infrastructure_errors": infrastructure_errors, "evaluated": evaluated, "percent": percent, "failures": failures, "reason_counts": reasons, "subtag_stats": subtags, "avg_latency": statistics.mean(latencies) if latencies else 0.0, "p95_latency": p95, "avg_sources": statistics.mean(source_counts) if source_counts else 0.0, "space_hits": space_hits, "case_types": case_types, "lifecycle_checks": lifecycle_checks, "active_lifecycle_checks": active_lifecycle_checks, "configuration_error_cases": configuration_error_cases, "case_diagnostics": case_diagnostics, "authorized_retrieval_successes": authorized_retrieval_successes, "authorized_retrieval_total": authorized_retrieval_total, "resolution_warnings": resolution_warnings}


def _category_percent(result: dict[str, Any]) -> float | None:
    complete_coverage = (
        result["passed"] + result["failed"] + result["errors"] + result["timeouts"]
        + result["config_errors"] + result["infrastructure_errors"] == result["total"]
    )
    has_errors = any(result[key] for key in ("errors", "timeouts", "config_errors", "infrastructure_errors"))
    if not complete_coverage or has_errors or result["evaluated"] != result["total"]:
        return None
    return result["percent"]


def run_tests() -> None:
    assert len(ACCURACY_CASES) == 40
    assert len(FRESHNESS_CASES) == 30
    assert len(ACCESS_CONTROL_CASES) == 30
    start = time.time()
    print("=" * 78)
    print("BROK ASSISTANT — 100-CASE PROJECT A PROTOTYPE EVALUATION")
    print("Scope: Confluence spaces COS40005, RELNOTES, STUDIO, TESTCLOUD, TRUE, TRUETEST")
    print("Weights: accuracy/relevance 40% | KB freshness 30% | access control 30%")
    print(f"Configured test identity present: {'yes' if TEST_EMAIL else 'no'} | timeout={TIMEOUT_SECONDS:.1f}s")
    if not TEST_EMAIL:
        print("Configuration error: TEST_ALLOWED_EMAIL is required; authorized identity cases will be unevaluable.")
    print("ACL source: application's configured live permission service")
    print("=" * 78)
    accuracy_items = [(q, kws, spaces, "paraphrase" if q.startswith(("Briefly explain:", "According to Confluence docs,", "Give me details on:")) else "unique") for q, kws, spaces in ACCURACY_CASES]
    freshness_items = [(q, inc, exc, "paraphrase" if q.startswith(("Current status:", "Latest baseline check:", "Up-to-date policy:", "Verify current docs:")) else "unique") for q, inc, exc in FRESHNESS_CASES]
    acc = run_category("1. Answer Accuracy & Relevance", accuracy_items, evaluate_accuracy_case)
    fresh = run_category("2. Knowledge-Base Freshness", freshness_items, evaluate_freshness_case)
    acl = run_category("3. Access-Control Correctness (live)", ACCESS_CONTROL_CASES, evaluate_access_case)
    results = [acc, fresh, acl]
    category_scores = [_category_percent(result) for result in results]
    weighted_score = (
        sum(score * WEIGHTS[key] for score, key in zip(category_scores, ("accuracy_relevance", "kb_freshness", "access_control")))
        if all(score is not None for score in category_scores)
        else None
    )
    print("\n" + "=" * 78)
    print("FINAL EVALUATION REPORT")
    for result in results:
        score = "NOT EVALUATED" if _category_percent(result) is None else f"{result['percent']:.2f}%"
        print(f"{result['name']}: passed={result['passed']} failed={result['failed']} runtime_errors={result['errors']} timeouts={result['timeouts']} configuration_errors={result['config_errors']} infrastructure_errors={result['infrastructure_errors']} score={score}")
        print(f"  Latency: average={result['avg_latency']:.2f}s P95={result['p95_latency']:.2f}s | source citations by space={dict(result['space_hits'])}")
        print(f"  Case types={dict(result['case_types'])}")
    active_lifecycle_checks = fresh["active_lifecycle_checks"]
    lifecycle_checks = fresh["lifecycle_checks"]
    lifecycle_active_rate = active_lifecycle_checks / lifecycle_checks * 100 if lifecycle_checks else None
    auth = acl["subtag_stats"].get("AUTH:CONFIGURED", [0, 0])
    deny_pass = sum(v[0] for tag, v in acl["subtag_stats"].items() if tag.startswith("DENY:"))
    deny_total = sum(v[1] for tag, v in acl["subtag_stats"].items() if tag.startswith("DENY:"))
    print(f"Lifecycle-status active rate: {active_lifecycle_checks}/{lifecycle_checks} ({lifecycle_active_rate:.2f}%) cited cases with successfully checked lifecycle status are active" if lifecycle_active_rate is not None else "Lifecycle-status active rate: NOT EVALUATED (no cited lifecycle statuses were successfully checked)")
    print(f"Authorized grant rate: {auth[0]}/{auth[1]} ({auth[0] / auth[1] * 100:.2f}%)" if auth[1] else "Authorized grant rate: NOT EVALUATED")
    print(f"Unauthorized fail-closed rate: {deny_pass}/{deny_total} ({deny_pass / deny_total * 100:.2f}%)" if deny_total else "Unauthorized fail-closed rate: NOT EVALUATED")
    retrieval_successes = acl["authorized_retrieval_successes"]
    retrieval_total = acl["authorized_retrieval_total"]
    print(f"Authorized retrieval success: {retrieval_successes}/{retrieval_total} ({retrieval_successes / retrieval_total * 100:.2f}%)" if retrieval_total else "Authorized retrieval success: NOT EVALUATED")
    if acl["resolution_warnings"]:
        print(f"ACL resolution warnings (fail-closed cases, not confirmed account resolution): {dict(acl['resolution_warnings'])}")
    print(f"Weighted rubric score (40/30/30): {weighted_score:.2f}%" if weighted_score is not None else "Weighted rubric score (40/30/30): NOT EVALUATED (one or more categories unavailable)")
    print(f"Total runtime: {time.time() - start:.2f}s")
    for result in results:
        if result["reason_counts"]:
            print(f"{result['name']} outcomes: {dict(result['reason_counts'])}")
        for failure in result["failures"][:5]:
            print(f"  {failure}")
        print(f"{result['name']} per-case RAG diagnostics:")
        for diagnostic in result["case_diagnostics"]:
            print(f"  Case {diagnostic['case_number']} ({diagnostic['case_type']}): {json.dumps(diagnostic['stages'], sort_keys=True)}")
    if acl["configuration_error_cases"]:
        print("ACL configuration-error case diagnostics:")
        for case in acl["configuration_error_cases"]:
            strategy_text = ", ".join(f"{item['name']}={item['status']}" for item in case["lookup_strategies"]) or "none"
            fields = case["confluence_fields_present"]
            print(
                f"  Case {case['case_number']}: identity={case['identity_category']}; "
                f"preflight={case['preflight_status']}; classification={case['error_classification']}; "
                f"lookup_strategies=[{strategy_text}]; TEST_ALLOWED_EMAIL_present={case['test_email_present']}; "
                f"override_match={case['override_matches_normalized_identity']}; "
                f"Confluence_fields_present(url={fields.get('url', False)}, "
                f"username={fields.get('username', False)}, token={fields.get('token', False)})"
            )


if __name__ == "__main__":
    run_tests()
