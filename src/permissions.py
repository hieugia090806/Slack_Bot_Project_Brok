"""Fail-closed Confluence permission resolution and request-local page filtering."""
from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor, as_completed, TimeoutError as FuturesTimeoutError
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Protocol

import requests
from requests.auth import HTTPBasicAuth

from src.db import StoreUnavailableError
from src.vector_store import get_vector_store

logger = logging.getLogger(__name__)
EMAIL_PATTERN = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_LOOKUP_CACHE: OrderedDict[str, tuple[float, str, str | None]] = OrderedDict()
_LOOKUP_LOCK = threading.Lock()
_GROUP_LOOKUP_CACHE: OrderedDict[str, tuple[float, str]] = OrderedDict()
_GROUP_LOCK = threading.Lock()
_GROUP_EMAIL_MISSING_LOGGED = False


def _static_spaces(email: str) -> set[str]:
    """Read the explicit testing-only static space fallback safely."""
    raw = os.getenv("USER_SPACE_ACCESS", "").strip()
    if not raw:
        return set()
    try:
        parsed = json.loads(raw)
    except ValueError:
        logger.warning("Invalid USER_SPACE_ACCESS configuration; fallback ignored")
        return set()
    if not isinstance(parsed, dict):
        logger.warning("Invalid USER_SPACE_ACCESS configuration; fallback ignored")
        return set()
    for key, values in parsed.items():
        if str(key).strip().lower() == email and isinstance(values, list):
            return {str(value).strip().upper() for value in values if str(value).strip()}
    return set()


def _write_static_grants(store, email: str, spaces: set[str]) -> None:
    """Write permanent fallback grants without creating static denials."""
    if not spaces:
        return
    try:
        for space in sorted(spaces):
            store.upsert_permission(email, space, True, None, None, "static_env")
    except Exception as exc:
        logger.warning("Static permission cache write failed type=%s sqlstate=%s", type(exc).__name__, getattr(exc, "pgcode", None) or getattr(exc, "sqlstate", None) or "-")
        raise


def _log_static_fallback_count() -> None:
    """Log one startup warning with the configured static identity count only."""
    global _STATIC_WARNING_LOGGED
    if _STATIC_WARNING_LOGGED:
        return
    _STATIC_WARNING_LOGGED = True
    raw = os.getenv("USER_SPACE_ACCESS", "").strip()
    try:
        parsed = json.loads(raw) if raw else {}
    except ValueError:
        logger.warning("Invalid USER_SPACE_ACCESS configuration; fallback ignored")
        return
    if isinstance(parsed, dict) and parsed:
        logger.warning("Static space access fallback is active for %d user(s)", len(parsed))


_STATIC_WARNING_LOGGED = False


@dataclass
class LookupOutcome:
    """Account lookup strategy outcome without response bodies."""

    strategy: str
    status: str
    account_id: str | None = None
    status_code: int | None = None
    reason: str | None = None


def lookup_outcomes(checker: "ConfluenceCloudChecker", email: str) -> list[LookupOutcome]:
    """Run enabled identity strategies in order, stopping at the first match."""
    outcomes: list[LookupOutcome] = []
    normalized = email.strip().lower()
    raw = os.getenv("CONFLUENCE_ACCOUNT_ID_OVERRIDES", "").strip()
    if raw:
        try:
            overrides = json.loads(raw)
        except ValueError:
            overrides = None
            logger.warning("Invalid CONFLUENCE_ACCOUNT_ID_OVERRIDES configuration")
        account_id = next((str(value).strip() for key, value in overrides.items() if str(key).strip().lower() == normalized and str(value).strip()), None) if isinstance(overrides, dict) else None
        if account_id:
            outcomes.append(LookupOutcome("override", "found", account_id))
            return outcomes
    with _LOOKUP_LOCK:
        cached = _LOOKUP_CACHE.get(normalized)
        if cached and cached[0] > time.monotonic():
            _LOOKUP_CACHE.move_to_end(normalized)
            outcomes.append(LookupOutcome("lookup_cache", cached[1], cached[2]))
            return outcomes
        _LOOKUP_CACHE.pop(normalized, None)
    for name, strategy in (("confluence_groups", checker.lookup_group_members), ("atlassian_org", checker.lookup_org_user), ("jira", checker.lookup_jira_user)):
        try:
            account_id, status, code = strategy(normalized)
        except PermissionCheckError as exc:
            account_id, status, code = None, "error", exc.status_code
            outcomes.append(LookupOutcome(name, status, account_id, code, str(exc)))
            continue
        outcomes.append(LookupOutcome(name, status, account_id, code))
        if status == "found" and account_id:
            break
    final = next((item for item in outcomes if item.status == "found"), None)
    terminal_status = "found" if final else ("error" if any(item.status == "error" for item in outcomes) else "not_found")
    with _LOOKUP_LOCK:
        ttl = 900 if terminal_status == "found" else 30 if terminal_status == "error" else 300
        _LOOKUP_CACHE[normalized] = (time.monotonic() + ttl, terminal_status, final.account_id if final else None)
        _LOOKUP_CACHE.move_to_end(normalized)
        while len(_LOOKUP_CACHE) > 2048:
            _LOOKUP_CACHE.popitem(last=False)
    return outcomes


class PermissionCheckError(RuntimeError):
    """Permission service could not provide a definitive allow/deny result."""

    def __init__(self, reason: str, status_code: int | None = None) -> None:
        super().__init__(reason)
        self.status_code = status_code


class ConfluencePermissionChecker(Protocol):
    """Injectable interface for live Confluence authorization checks."""

    def can_read_space(self, email: str, space_key: str) -> bool:
        """Return a clean allow/deny result for a Confluence space."""
        ...

    def can_read_page(self, email: str, page_id: str) -> bool:
        """Return a clean allow/deny result for one Confluence page."""
        ...


@dataclass
class PermissionContext:
    """Permission decisions and counters for one RAG request."""

    email: str
    allowed_spaces: list[str]
    account_id: str | None
    decision_path: str = "none"
    strategy_results: list[LookupOutcome] = field(default_factory=list)
    stats: dict[str, int] = field(default_factory=lambda: {
        "cache_hits": 0,
        "live_checks": 0,
        "page_cache_hits": 0,
        "page_live_checks": 0,
        "denials": 0,
        "errors": 0,
    })


class ConfluenceCloudChecker:
    """Atlassian Cloud adapter for account lookup and permission endpoints."""

    def __init__(self) -> None:
        self.base_url = os.getenv("CONFLUENCE_URL", "").rstrip("/")
        self.username = os.getenv("CONFLUENCE_USERNAME", "")
        self.token = os.getenv("CONFLUENCE_API_TOKEN", "")
        self.auth = HTTPBasicAuth(self.username, self.token)
        self.timeout = (4, 8)

    def _request(self, method: str, path: str, params: dict | None = None, json_body: dict | None = None):
        """Perform a bounded Confluence request and fail closed on ambiguity."""
        if not self.base_url or not self.username or not self.token:
            raise PermissionCheckError("credentials_missing")
        try:
            response = requests.request(
                method,
                self.base_url + path,
                params=params,
                json=json_body,
                auth=self.auth,
                timeout=self.timeout,
                headers={"Accept": "application/json"},
            )
        except requests.RequestException as exc:
            exception_class = re.sub(r"[^A-Za-z0-9_]", "", type(exc).__name__)[:64] or "RequestException"
            logger.warning(
                "Confluence permission transport failure event=page_permission_check endpoint=/rest/api/content/{page_id}/permission/check exception=%s category=transport_error",
                exception_class,
            )
            raise PermissionCheckError("transport_error") from exc
        if response.status_code in (401, 403):
            reason = "authentication_failed" if response.status_code == 401 else "authorization_failed"
            endpoint = re.sub(r"/rest/api/content/[^/]+/permission/check", "/rest/api/content/{page_id}/permission/check", path)
            logger.warning("Confluence permission request failed method=%s endpoint=%s status=%d category=%s", method.upper(), endpoint, response.status_code, reason)
            raise PermissionCheckError(reason, response.status_code)
        if response.status_code == 429 or response.status_code >= 500:
            endpoint = re.sub(r"/rest/api/content/[^/]+/permission/check", "/rest/api/content/{page_id}/permission/check", path)
            logger.warning("Confluence permission request failed method=%s endpoint=%s status=%d category=transient_http_error", method.upper(), endpoint, response.status_code)
            raise PermissionCheckError("transient_http_error", response.status_code)
        if response.status_code >= 400:
            endpoint = re.sub(r"/rest/api/content/[^/]+/permission/check", "/rest/api/content/{page_id}/permission/check", path)
            logger.warning("Confluence permission request failed method=%s endpoint=%s status=%d category=http_error", method.upper(), endpoint, response.status_code)
            raise PermissionCheckError("http_error", response.status_code)
        try:
            return response.json()
        except ValueError as exc:
            raise PermissionCheckError("invalid_json") from exc

    def _identity_request(self, strategy: str, url: str, **kwargs):
        """Return a decoded lookup response with endpoint absence kept distinct."""
        try:
            response = requests.get(url, auth=self.auth, timeout=self.timeout, headers={"Accept": "application/json"}, **kwargs)
        except requests.RequestException as exc:
            raise PermissionCheckError(f"{strategy}_transport_error") from exc
        if response.status_code in (404, 410, 401, 403):
            return None, "unavailable", response.status_code
        if response.status_code == 429 or response.status_code >= 500:
            raise PermissionCheckError(f"{strategy}_transient_error", response.status_code)
        if response.status_code >= 400:
            return None, "unavailable", response.status_code
        try:
            return response.json(), "ok", response.status_code
        except ValueError as exc:
            raise PermissionCheckError(f"{strategy}_invalid_json") from exc

    def lookup_group_members(self, email: str) -> tuple[str | None, str, int | None]:
        """Scan configured Confluence groups using the documented v1 member endpoint."""
        global _GROUP_EMAIL_MISSING_LOGGED
        groups = [value.strip() for value in os.getenv("CONFLUENCE_LOOKUP_GROUPS", "").split(",") if value.strip()]
        if not groups:
            return None, "unavailable", None
        matches: set[str] = set()
        had_email = False
        for group_name in groups:
            group_rows, status, code = self._identity_request("group", self.base_url + "/rest/api/group", params={"start": 0, "limit": 200})
            if status != "ok":
                continue
            groups = group_rows.get("results", []) if isinstance(group_rows, dict) else []
            group_id = next((item.get("id") for item in groups if str(item.get("name", "")).strip().lower() == group_name.lower()), None)
            if not group_id:
                continue
            start = 0
            while True:
                payload, status, code = self._identity_request("group_members", self.base_url + "/rest/api/group/{groupId}/membersByGroupId".format(groupId=group_id), params={"start": start, "limit": 200, "shouldReturnTotalSize": "true"})
                if status != "ok" or not isinstance(payload, dict):
                    break
                for member in payload.get("results", []):
                    if member.get("email"):
                        had_email = True
                    if str(member.get("email", "")).strip().lower() == email and member.get("accountId"):
                        matches.add(str(member["accountId"]))
                if payload.get("size", len(payload.get("results", []))) < 200 or start + payload.get("size", 0) >= payload.get("totalSize", start + payload.get("size", 0)):
                    break
                start += 200
        if not had_email and not _GROUP_EMAIL_MISSING_LOGGED:
            logger.info("Account lookup group_email_unavailable")
            _GROUP_EMAIL_MISSING_LOGGED = True
        if len(matches) == 1:
            return next(iter(matches)), "found", None
        return None, "ambiguous" if len(matches) > 1 else "not_found", None

    def lookup_org_user(self, email: str) -> tuple[str | None, str, int | None]:
        """Optional organization lookup; endpoint is deliberately unverified/default-off."""
        org_id = os.getenv("ATLASSIAN_ORG_ID", "").strip()
        api_key = os.getenv("ATLASSIAN_ADMIN_API_KEY", "").strip()
        if not org_id or not api_key:
            return None, "unavailable", None
        # UNVERIFIED: keep the organization endpoint isolated behind explicit credentials.
        url = f"https://api.atlassian.com/admin/v1/orgs/{org_id}/directory/users"
        try:
            response = requests.get(url, params={"email": email}, headers={"Authorization": f"Bearer {api_key}", "Accept": "application/json"}, timeout=self.timeout)
        except requests.RequestException as exc:
            raise PermissionCheckError("org_transport_error") from exc
        if response.status_code in (401, 403, 404, 410):
            return None, "unavailable", response.status_code
        if response.status_code == 429 or response.status_code >= 500:
            raise PermissionCheckError("org_transient_error", response.status_code)
        if response.status_code >= 400:
            return None, "unavailable", response.status_code
        try:
            users = response.json().get("data", [])
        except (ValueError, AttributeError) as exc:
            raise PermissionCheckError("org_invalid_json") from exc
        exact = [user for user in users if str(user.get("email", "")).strip().lower() == email and user.get("account_id")]
        if len(exact) == 1:
            return str(exact[0]["account_id"]), "found", None
        return None, "ambiguous" if len(exact) > 1 else "not_found", None

    def lookup_jira_user(self, email: str) -> tuple[str | None, str, int | None]:
        """Optionally query Jira user search; disabled unless explicitly requested."""
        if os.getenv("CONFLUENCE_LOOKUP_JIRA", "false").lower() != "true":
            return None, "unavailable", None
        from urllib.parse import urlparse

        site = urlparse(self.base_url)
        jira_base = f"{site.scheme}://{site.netloc}"
        payload, status, code = self._identity_request("jira", jira_base + "/rest/api/3/user/search", params={"query": email, "maxResults": 50})
        if status != "ok":
            return None, status, code
        exact = [user for user in payload if str(user.get("emailAddress", "")).strip().lower() == email and user.get("accountId")] if isinstance(payload, list) else []
        if len(exact) == 1:
            return str(exact[0]["accountId"]), "found", None
        return None, "ambiguous" if len(exact) > 1 else "not_found", None

    def resolve_account_id(self, email: str) -> str | None:
        """Resolve by ordered enabled strategies, returning None when no unique match exists."""
        outcome = next((item for item in lookup_outcomes(self, email) if item.status == "found"), None)
        return outcome.account_id if outcome else None

    def _space_homepage(self, space_key: str) -> str | None:
        """Return the homepage ID used to approximate space read permission."""
        data = self._request("GET", "/api/v2/spaces", params={"keys": space_key, "limit": 1})
        results = data.get("results", [])
        if not results:
            return None
        homepage = results[0].get("homepage") or {}
        page_id = results[0].get("homepageId") or homepage.get("id")
        return str(page_id) if page_id else None

    def can_read_space(self, account_id: str, space_key: str) -> bool:
        """Probe read access on the space homepage."""
        homepage = self._space_homepage(space_key)
        return self.can_read_page(account_id, homepage) if homepage else False

    def can_read_page(self, account_id: str, page_id: str) -> bool:
        """Check content read permission using the Atlassian account ID."""
        data = self._request(
            "POST",
            f"/rest/api/content/{page_id}/permission/check",
            json_body={"subject": {"type": "user", "identifier": account_id}, "operation": "read"},
        )
        decision = data.get("hasPermission")
        if not isinstance(decision, bool):
            raise PermissionCheckError("permission_result_ambiguous")
        return decision


class PermissionService:
    """Resolve space permissions cache-first and filter chunks by page ACL."""

    def __init__(self, store=None, checker: ConfluencePermissionChecker | None = None) -> None:
        self.store = store or get_vector_store()
        self.checker = checker or ConfluenceCloudChecker()
        self._page_cache: OrderedDict[tuple[str, str], tuple[datetime, bool]] = OrderedDict()
        self._lock = threading.Lock()
        _log_static_fallback_count()

    @staticmethod
    def _normalize_email(email: str | None) -> str:
        return (email or "").strip().lower()

    def resolve_request_context(self, email: str | None) -> PermissionContext:
        """Read cached permissions first, then verify only missing or expired spaces."""
        normalized = self._normalize_email(email)
        context = PermissionContext(normalized, [], None)
        if not EMAIL_PATTERN.match(normalized):
            return context
        try:
            sources = [row for row in self.store.list_sources() if row.get("provider") == "confluence"]
        except StoreUnavailableError as exc:
            logger.warning("Permission source lookup failed type=%s sqlstate=%s", type(exc).__name__, getattr(exc, "pgcode", None) or getattr(exc, "sqlstate", None) or "-")
            raise
        except Exception as exc:
            logger.warning("Permission source lookup failed type=%s sqlstate=%s", type(exc).__name__, getattr(exc, "pgcode", None) or getattr(exc, "sqlstate", None) or "-")
            context.stats["denials"] += 1
            raise StoreUnavailableError("Permission source lookup failed") from exc
        space_keys = sorted({str(source["space_key"]).strip().upper() for source in sources if source.get("space_key")} | {key.upper() for key in __import__("src.space_config", fromlist=["get_target_spaces"]).get_target_spaces()})
        static_spaces = _static_spaces(normalized)
        static_candidate_spaces = static_spaces & set(space_keys)
        logger.info(
            "Permission request config email_valid=%s static_user_match=%s static_space_count=%d candidate_space_count=%d matching_static_space_count=%d",
            bool(EMAIL_PATTERN.match(normalized)), bool(static_spaces), len(static_spaces), len(space_keys), len(static_candidate_spaces),
        )
        try:
            cached_rows = self.store.get_cached_permissions(normalized, space_keys)
        except StoreUnavailableError as exc:
            logger.warning("Permission cache read failed type=%s sqlstate=%s", type(exc).__name__, getattr(exc, "pgcode", None) or getattr(exc, "sqlstate", None) or "-")
            raise
        except Exception as exc:
            logger.warning("Permission cache read failed type=%s sqlstate=%s", type(exc).__name__, getattr(exc, "pgcode", None) or getattr(exc, "sqlstate", None) or "-")
            context.stats["errors"] += 1
            raise StoreUnavailableError("Permission cache read failed") from exc
        now = datetime.now(timezone.utc)
        stale: list[str] = []
        for space in space_keys:
            row = cached_rows.get(space)
            if row and row.get("permission_source") == "static_env" and space in static_spaces:
                if row.get("expires_at") is not None or not row.get("can_read"):
                    _write_static_grants(self.store, normalized, {space})
                    row["expires_at"] = None
                    row["can_read"] = True
                context.stats["cache_hits"] += 1
                if row.get("can_read"):
                    context.allowed_spaces.append(space)
                else:
                    context.stats["denials"] += 1
            elif row and row.get("permission_source") != "static_env" and row.get("expires_at") is not None and row["expires_at"] > now:
                context.stats["cache_hits"] += 1
                if row["can_read"]:
                    context.allowed_spaces.append(space)
                else:
                    context.stats["denials"] += 1
            else:
                stale.append(space)
        cloud_checker = isinstance(self.checker, ConfluenceCloudChecker)

        # Space grants are cached independently from the Atlassian identity
        # needed for page-level checks on restricted or unknown pages.
        if cloud_checker:
            context.strategy_results = lookup_outcomes(self.checker, normalized)
            found = next((item for item in context.strategy_results if item.status == "found" and item.account_id), None)
            context.account_id = found.account_id if found else None

        if not stale:
            context.decision_path = "cache" if cached_rows else "none"
            return context

        # Custom injected checkers retain their historical email-based protocol;
        # the concrete Confluence adapter requires a resolved Atlassian account ID.
        identity = context.account_id if cloud_checker else normalized
        lookup_status = "found" if identity else (
            "error" if any(item.status == "error" for item in context.strategy_results)
            else "not_found"
        )
        if not identity:
            reason = "lookup_error" if lookup_status == "error" else "account_id_unresolved"
            if lookup_status == "unavailable":
                outcomes = context.strategy_results
                strategy_details = ",".join(
                    f"{item.strategy}:{item.status}:http={item.status_code or '-'}:reason={item.reason or '-'}"
                    for item in outcomes
                ) or "none"
                logger.warning(
                    "Identity lookup unavailable strategies=%s groups_configured=%s org_credentials_configured=%s jira_enabled=%s",
                    strategy_details,
                    bool(os.getenv("CONFLUENCE_LOOKUP_GROUPS", "").strip()),
                    bool(os.getenv("ATLASSIAN_ORG_ID", "").strip() and os.getenv("ATLASSIAN_ADMIN_API_KEY", "").strip()),
                    os.getenv("CONFLUENCE_LOOKUP_JIRA", "false").lower() == "true",
                )
            if static_candidate_spaces:
                _write_static_grants(self.store, normalized, static_candidate_spaces)
                context.allowed_spaces = sorted(static_candidate_spaces)
                context.decision_path = "static_env"
                logger.warning("Permission fallback applied source=static_env spaces=%d lookup_status=%s", len(static_candidate_spaces), lookup_status)
            else:
                logger.warning(
                    "Permission check denied reason=%s static_user_match=%s static_space_count=%d candidate_space_count=%d matching_static_space_count=0",
                    reason, bool(static_spaces), len(static_spaces), len(space_keys),
                )
            context.stats["denials"] += len(stale) if not context.allowed_spaces else 0
            return context
        context.decision_path = "live"
        ttl_grant = int(os.getenv("PERMISSION_CACHE_TTL_SECONDS", "900"))
        ttl_deny = int(os.getenv("PERMISSION_NEGATIVE_TTL_SECONDS", "300"))

        def check_space(space_key: str) -> tuple[str, bool | None, str | None]:
            try:
                decision = self.checker.can_read_space(identity, space_key)
                if not isinstance(decision, bool):
                    raise PermissionCheckError("ambiguous_space_result")
                return space_key, decision, None
            except PermissionCheckError as exc:
                return space_key, None, str(exc)
            except Exception:
                return space_key, None, "unexpected_checker_error"

        results: dict[str, tuple[str, bool | None, str | None]] = {}
        with ThreadPoolExecutor(max_workers=4) as executor:
            futures = {executor.submit(check_space, space): space for space in stale}
            try:
                for future in as_completed(futures, timeout=12):
                    try:
                        space, grant, error = future.result()
                    except Exception:
                        space, grant, error = futures[future], None, "transient_error"
                    results[space] = (space, grant, error)
            except FuturesTimeoutError:
                for future, space in futures.items():
                    if space not in results:
                        future.cancel()
                        results[space] = (space, None, "transient_error")
        for space, grant, error in results.values():
            if grant is None:
                context.stats["errors"] += 1
                context.stats["denials"] += 1
                reason = error if error in {"authentication_failed", "authorization_failed"} else "transient_error"
                logger.warning("Permission check denied reason=%s", reason)
                continue
            expires = now + timedelta(seconds=ttl_grant if grant else ttl_deny)
            try:
                self.store.upsert_permission(normalized, space, grant, None, expires)
            except StoreUnavailableError as exc:
                logger.warning("Permission cache write failed type=%s sqlstate=%s", type(exc).__name__, getattr(exc, "pgcode", None) or getattr(exc, "sqlstate", None) or "-")
                raise
            except Exception as exc:
                logger.warning("Permission cache write failed type=%s sqlstate=%s", type(exc).__name__, getattr(exc, "pgcode", None) or getattr(exc, "sqlstate", None) or "-")
                context.stats["errors"] += 1
                raise StoreUnavailableError("Permission cache write failed") from exc
            context.stats["live_checks"] += 1
            if grant:
                context.allowed_spaces.append(space)
            else:
                context.stats["denials"] += 1
        context.allowed_spaces = sorted(set(context.allowed_spaces))
        return context

    def _get_page_cached(self, email: str, page_id: str) -> bool | None:
        key = (email, page_id)
        now = datetime.now(timezone.utc)
        with self._lock:
            item = self._page_cache.get(key)
            if item and item[0] > now:
                self._page_cache.move_to_end(key)
                return item[1]
            self._page_cache.pop(key, None)
            return None

    def _cache_page(self, email: str, page_id: str, allowed: bool) -> None:
        key = (email, page_id)
        now = datetime.now(timezone.utc)
        ttl = int(os.getenv("PAGE_PERMISSION_TTL_SECONDS", "300"))
        max_size = int(os.getenv("PAGE_CACHE_MAX", "5000"))
        with self._lock:
            for old_key, (expires, _) in list(self._page_cache.items()):
                if expires <= now:
                    self._page_cache.pop(old_key, None)
            self._page_cache[key] = (now + timedelta(seconds=ttl), allowed)
            self._page_cache.move_to_end(key)
            while len(self._page_cache) > max_size:
                self._page_cache.popitem(last=False)

    def filter_chunks(self, ctx_or_email: PermissionContext | str, chunks: list[dict]) -> list[dict]:
        """Keep chunks in allowed spaces and live-check restricted/unknown pages."""
        context = ctx_or_email if isinstance(ctx_or_email, PermissionContext) else self.resolve_request_context(ctx_or_email)
        allowed_spaces = set(context.allowed_spaces)
        mode = os.getenv("PAGE_CHECK_MODE", "restricted_only")
        if mode not in {"restricted_only", "all_candidates", "off"}:
            mode = "restricted_only"
        candidates_by_page: dict[str, list[dict]] = {}
        output: list[dict] = []
        removed: list[dict[str, object]] = []

        def record_removed(chunk: dict, reason: str, restriction_state: str | None = None) -> None:
            metadata = chunk.get("metadata", {})
            metadata = metadata if isinstance(metadata, dict) else {}
            if restriction_state is None:
                restriction_state = metadata.get("restriction_state")
                if restriction_state is None:
                    restriction_state = "restricted" if metadata.get("has_restrictions") is True else "unrestricted" if metadata.get("has_restrictions") is False else "unknown"
            removed.append({
                "page_id": str(metadata.get("page_id") or ""),
                "space_key": str(metadata.get("space_key") or ""),
                "restriction_state": restriction_state,
                "has_restrictions": metadata.get("has_restrictions"),
                "reason": reason,
            })

        for chunk in chunks:
            metadata = chunk.get("metadata", {})
            space = metadata.get("space_key")
            if space not in allowed_spaces:
                record_removed(chunk, "space_not_allowed")
                continue
            restriction_state = metadata.get("restriction_state")
            if restriction_state is None:
                restriction_state = "restricted" if metadata.get("has_restrictions") is True else "unrestricted" if metadata.get("has_restrictions") is False else "unknown"
            known_unrestricted = restriction_state == "unrestricted"
            if context.decision_path == "static_env":
                if known_unrestricted:
                    output.append(chunk)
                else:
                    record_removed(chunk, "static_env_requires_known_unrestricted", restriction_state)
                continue
            if mode == "off":
                if known_unrestricted:
                    output.append(chunk)
                else:
                    record_removed(chunk, "page_check_mode_off_requires_known_unrestricted", restriction_state)
                continue
            should_check = mode == "all_candidates" or (mode == "restricted_only" and not known_unrestricted)
            if not should_check:
                output.append(chunk)
                continue
            page_id = str(metadata.get("page_id") or "")
            if not page_id:
                record_removed(chunk, "missing_page_id", restriction_state)
                continue
            candidates_by_page.setdefault(page_id, []).append(chunk)

        to_check = []
        decisions: dict[str, bool] = {}
        decision_reasons: dict[str, str] = {}
        for page_id in candidates_by_page:
            cached = self._get_page_cached(context.email, page_id)
            if cached is None:
                if isinstance(self.checker, ConfluenceCloudChecker) and not context.account_id:
                    decisions[page_id] = False
                    decision_reasons[page_id] = "account_id_unresolved"
                    context.stats["denials"] += 1
                else:
                    to_check.append(page_id)
                    context.stats["page_live_checks"] += 1
            else:
                context.stats["page_cache_hits"] += 1
                decisions[page_id] = cached
                decision_reasons[page_id] = "page_permission_cache_allow" if cached else "page_permission_cache_deny"
        def check_page(page_id: str) -> tuple[str, bool | None, str | None]:
            try:
                identity = context.account_id if isinstance(self.checker, ConfluenceCloudChecker) else context.email
                decision = self.checker.can_read_page(identity, page_id)
                if not isinstance(decision, bool):
                    raise PermissionCheckError("ambiguous_page_result")
                return page_id, decision, None
            except PermissionCheckError as exc:
                return page_id, None, str(exc)
            except Exception:
                return page_id, None, "unexpected_checker_error"
        with ThreadPoolExecutor(max_workers=4) as executor:
            futures = [executor.submit(check_page, page_id) for page_id in to_check]
            try:
                for future in as_completed(futures, timeout=12):
                    page_id, allowed, error = future.result()
                    if allowed is not None:
                        decisions[page_id] = allowed
                        decision_reasons[page_id] = "live_page_permission_allow" if allowed else "live_page_permission_deny"
                        self._cache_page(context.email, page_id, allowed)
                    else:
                        context.stats["errors"] += 1
                        decision_reasons[page_id] = f"page_permission_check_error:{error or 'unknown'}"
                        logger.warning("Page permission denied reason=check_error code=%s", error or "timeout")
            except TimeoutError:
                context.stats["errors"] += len(to_check)
                for page_id in to_check:
                    if page_id not in decisions:
                        decision_reasons[page_id] = "page_permission_check_timeout"
        for page_id, page_chunks in candidates_by_page.items():
            if decisions.get(page_id, False):
                output.extend(page_chunks)
            else:
                reason = decision_reasons.get(page_id, "page_permission_denied_or_unresolved")
                for chunk in page_chunks:
                    metadata = chunk.get("metadata", {})
                    metadata = metadata if isinstance(metadata, dict) else {}
                    restriction_state = metadata.get("restriction_state")
                    if restriction_state is None:
                        restriction_state = "restricted" if metadata.get("has_restrictions") is True else "unrestricted" if metadata.get("has_restrictions") is False else "unknown"
                    record_removed(chunk, reason, restriction_state)
        permitted_ids = {id(chunk) for chunk in output}
        output = [chunk for chunk in chunks if id(chunk) in permitted_ids]
        target_removed = [item for item in removed if item["page_id"] == "12976140"]
        logger.warning(
            "Permission filter diagnostics before=%d after=%d removed_count=%d removed=%s target_page_id=12976140 target_removed=%s target_reasons=%s",
            len(chunks), len(output), len(removed), removed, bool(target_removed),
            sorted({str(item["reason"]) for item in target_removed}),
        )
        return output

    def get_user_permission_summary(self, email: str) -> dict[str, object]:
        """Return a masked-safe permission summary for monitoring."""
        context = self.resolve_request_context(email)
        return {"allowed_spaces": context.allowed_spaces, **context.stats}


_service: PermissionService | None = None
_service_lock = threading.Lock()


def set_permission_service(service: PermissionService) -> None:
    """Install an injected permission service, primarily for offline tests."""
    global _service
    with _service_lock:
        _service = service


def reset_permission_service() -> None:
    """Clear the injected permission service."""
    global _service
    with _service_lock:
        _service = None


def get_permission_service() -> PermissionService:
    """Return the lazily initialized process permission service."""
    global _service
    if _service is None:
        with _service_lock:
            if _service is None:
                _service = PermissionService()
    return _service


def get_allowed_spaces(email: str) -> list[str]:
    """Compatibility helper returning allowed Confluence spaces."""
    return get_permission_service().resolve_request_context(email).allowed_spaces


def check_access(email: str, metadata: dict) -> bool:
    """Compatibility helper for one page-level metadata check."""
    context = get_permission_service().resolve_request_context(email)
    return bool(get_permission_service().filter_chunks(context, [{"metadata": metadata}]))


def filter_chunks(ctx_or_email: PermissionContext | str, chunks: list[dict]) -> list[dict]:
    """Compatibility helper filtering candidates for a context or email."""
    return get_permission_service().filter_chunks(ctx_or_email, chunks)


def get_user_permission_summary(email: str) -> dict[str, object]:
    """Return permission decision metrics without exposing the full email."""
    return get_permission_service().get_user_permission_summary(email)
