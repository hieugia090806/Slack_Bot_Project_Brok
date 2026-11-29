"""Confluence Cloud REST client with bounded retries and safe errors."""
from __future__ import annotations

import logging
import os
import re
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from typing import Any
from urllib.parse import urljoin, urlparse

import requests
from requests.auth import HTTPBasicAuth

logger = logging.getLogger(__name__)


class ConfluenceRequestError(RuntimeError):
    """A Confluence request failed without exposing response content."""

    def __init__(self, reason: str, status_code: int | None = None) -> None:
        super().__init__(reason)
        self.status_code = status_code


class ConfluenceOverloadError(ConfluenceRequestError):
    """A temporary rate-limit or service-overload response to defer durably."""

    def __init__(self, status_code: int, retry_at: datetime) -> None:
        super().__init__("temporary_overload", status_code)
        self.retry_at = retry_at


class ConfluenceClient:
    """REST v2 page client and REST v1 permission endpoint adapter."""

    def __init__(self, session: requests.Session | None = None) -> None:
        self.base_url = os.getenv("CONFLUENCE_URL", "").strip().rstrip("/")
        self.username = os.getenv("CONFLUENCE_USERNAME", "").strip()
        self.token = os.getenv("CONFLUENCE_API_TOKEN", "").strip()
        self.session = session or requests.Session()
        self.auth = HTTPBasicAuth(self.username, self.token)
        self.timeout = (5, 20)
        self.max_attempts = 4
        self.last_listing_error: str | None = None
        self.last_listing_requests = 0
        self.last_listing_retry_at: datetime | None = None

    def _request(self, method: str, path_or_url: str, **kwargs: Any) -> requests.Response:
        """Issue a request with retries for throttling and transient server errors."""
        url = path_or_url if path_or_url.startswith("https://") else self.base_url + path_or_url
        for attempt in range(self.max_attempts):
            try:
                response = self.session.request(method, url, auth=self.auth, timeout=self.timeout, **kwargs)
            except requests.RequestException as exc:
                if attempt + 1 == self.max_attempts:
                    raise ConfluenceRequestError("transport_error") from exc
                time.sleep(min(2 ** attempt, 8))
                continue
            if response.status_code in {429, 503}:
                retry_after = response.headers.get("Retry-After", "")
                delay = 120.0
                try:
                    delay = max(0.0, float(retry_after))
                except (TypeError, ValueError):
                    try:
                        retry_at = parsedate_to_datetime(retry_after)
                        if retry_at.tzinfo is None:
                            retry_at = retry_at.replace(tzinfo=timezone.utc)
                        delay = max(0.0, (retry_at - datetime.now(timezone.utc)).total_seconds())
                    except (TypeError, ValueError, OverflowError):
                        pass
                retry_at = datetime.now(timezone.utc) + timedelta(seconds=delay)
                logger.warning("Confluence overload status=%d retry_at=%s", response.status_code, retry_at.isoformat())
                raise ConfluenceOverloadError(response.status_code, retry_at)
            if response.status_code == 429 or response.status_code >= 500:
                if attempt + 1 == self.max_attempts:
                    raise ConfluenceRequestError("transient_http_error", response.status_code)
                retry_after = response.headers.get("Retry-After", "")
                try:
                    delay = min(float(retry_after), 30) if retry_after else min(2 ** attempt, 8)
                except ValueError:
                    delay = min(2 ** attempt, 8)
                time.sleep(delay)
                continue
            if response.status_code >= 400:
                raise ConfluenceRequestError("http_error", response.status_code)
            return response
        raise ConfluenceRequestError("request_exhausted")

    def get_space_id(self, space_key: str) -> str:
        """Resolve a key to a numeric/opaque Confluence space ID."""
        response = self._request("GET", "/api/v2/spaces", params={"keys": space_key, "limit": 1})
        rows = response.json().get("results", [])
        if not rows or not rows[0].get("id"):
            raise ConfluenceRequestError("space_not_found")
        return str(rows[0]["id"])

    def list_pages(self, space_id: str, status: str) -> tuple[list[dict[str, Any]], bool]:
        """Return all pages for one status and whether cursor pagination completed."""
        if status not in {"current", "archived"}:
            raise ValueError("status must be current or archived")
        self.last_listing_error = None
        self.last_listing_requests = 0
        self.last_listing_retry_at = None
        url = self.base_url + "/api/v2/pages"
        params: dict[str, Any] | None = {"space-id": space_id, "status": status, "limit": 100}
        pages: list[dict[str, Any]] = []
        seen_urls: set[str] = set()
        try:
            max_pages = max(1, int(os.getenv("CONFLUENCE_MAX_LISTING_PAGES", "5000")))
            deadline_seconds = max(1.0, float(os.getenv("CONFLUENCE_LISTING_DEADLINE_SECONDS", "600")))
        except ValueError:
            self.last_listing_error = "invalid_listing_limit_configuration"
            return pages, False
        deadline = time.monotonic() + deadline_seconds

        def incomplete(reason: str) -> tuple[list[dict[str, Any]], bool]:
            self.last_listing_error = reason
            if reason == "listing_deadline_exceeded":
                self.last_listing_retry_at = datetime.now(timezone.utc) + timedelta(seconds=120)
            logger.warning("Confluence page listing incomplete status=%s reason=%s pages=%d", status, reason, len(pages))
            return pages, False

        try:
            while url:
                if time.monotonic() >= deadline:
                    return incomplete("listing_deadline_exceeded")
                if len(pages) >= max_pages:
                    return incomplete("maximum_page_count_exceeded")
                if url in seen_urls:
                    return incomplete("repeated_pagination_url")
                seen_urls.add(url)
                self.last_listing_requests += 1
                response = self._request("GET", url, params=params)
                if time.monotonic() >= deadline:
                    return incomplete("listing_deadline_exceeded")
                data = response.json()
                for item in data.get("results", []):
                    if len(pages) >= max_pages:
                        return incomplete("maximum_page_count_exceeded")
                    version = item.get("version") or {}
                    pages.append({
                        "id": str(item.get("id", "")), "title": item.get("title") or "Untitled",
                        "status": item.get("status") or status, "version": int(version.get("number") or 1),
                        "updated_at": version.get("createdAt"),
                    })
                next_url = data.get("_links", {}).get("next")
                url = urljoin(self.base_url + "/", next_url) if next_url else ""
                params = None
        except (ConfluenceRequestError, ValueError, KeyError) as exc:
            if isinstance(exc, ConfluenceOverloadError):
                self.last_listing_error = str(exc)
                self.last_listing_retry_at = exc.retry_at
                raise
            reason = str(exc) or type(exc).__name__
            if isinstance(exc, ConfluenceRequestError) and exc.status_code is not None:
                reason = f"{reason} (HTTP {exc.status_code})"
            if isinstance(exc, ConfluenceRequestError):
                status_code = exc.status_code
                if status_code is None or status_code in {408, 425, 429} or status_code >= 500:
                    self.last_listing_retry_at = datetime.now(timezone.utc) + timedelta(seconds=120)
            return incomplete(reason)
        return pages, True

    def get_page_space_key(self, page_id: str) -> str:
        """Resolve the space key that contains a page ID."""
        response = self._request("GET", f"/api/v2/pages/{page_id}")
        data = response.json()
        space_id = data.get("spaceId")
        if not space_id:
            raise ConfluenceRequestError("page_space_unknown")
        spaces = self._request("GET", f"/api/v2/spaces/{space_id}").json()
        key = spaces.get("key")
        if not key:
            raise ConfluenceRequestError("page_space_unknown")
        return str(key).upper()

    def get_page_body(self, page_id: str) -> str:
        """Fetch one page storage body."""
        response = self._request("GET", f"/api/v2/pages/{page_id}", params={"body-format": "storage"})
        data = response.json()
        return str(data.get("body", {}).get("storage", {}).get("value", ""))

    def get_page_restrictions(self, page_id: str, cache: dict[str, bool | None] | None = None) -> bool | None:
        """Return effective restrictions across the page and every ancestor.

        Unknown is returned unless every ancestor and the page itself were fetched.
        Callers can pass a sync-local cache to avoid repeated shared-ancestor reads.
        """
        if cache is not None and page_id in cache:
            return cache[page_id]
        chain_cache: dict[str, bool | None] = cache if cache is not None else {}
        failed_endpoint = f"/rest/api/content/{page_id}/restriction/byOperation/read"
        try:
            current = str(page_id)
            restricted = False
            visited: set[str] = set()
            while current:
                if current in visited:
                    chain_cache[str(page_id)] = None
                    logger.warning(
                        "Effective restriction lookup incomplete page_id=%s endpoint=%s category=ancestor_cycle",
                        page_id, f"/api/v2/pages/{current}",
                    )
                    return None
                visited.add(current)
                if current in chain_cache:
                    own = chain_cache[current]
                else:
                    failed_endpoint = f"/rest/api/content/{current}/restriction/byOperation/read"
                    own = self._direct_read_restriction(current)
                    chain_cache[current] = own
                if own is None:
                    chain_cache[str(page_id)] = None
                    return None
                restricted = restricted or own
                failed_endpoint = f"/api/v2/pages/{current}"
                response = self._request("GET", f"/api/v2/pages/{current}")
                page_data = response.json()
                if not isinstance(page_data, dict):
                    logger.warning(
                        "Confluence page response shape unexpected page_id=%s endpoint=%s top_level_type=%s; treating restrictions as unknown",
                        current, failed_endpoint, type(page_data).__name__,
                    )
                    chain_cache[str(page_id)] = None
                    return None
                parent = page_data.get("parentId")
                if parent is not None and (
                    isinstance(parent, bool)
                    or not isinstance(parent, (str, int))
                    or not str(parent).strip()
                    or (isinstance(parent, int) and parent <= 0)
                ):
                    logger.warning(
                        "Confluence page response shape unexpected page_id=%s endpoint=%s parent_id_type=%s; treating restrictions as unknown",
                        current, failed_endpoint, type(parent).__name__,
                    )
                    chain_cache[str(page_id)] = None
                    return None
                current = str(parent).strip() if parent is not None else ""
            chain_cache[str(page_id)] = restricted
            return restricted
        except (ConfluenceRequestError, ValueError, KeyError, TypeError) as exc:
            chain_cache[str(page_id)] = None
            cause = exc.__cause__
            exception_name = type(cause).__name__ if cause is not None else type(exc).__name__
            if isinstance(exc, ConfluenceRequestError):
                status_code = exc.status_code
                safe_error = str(exc)
            elif isinstance(exc, ValueError):
                status_code = None
                safe_error = "invalid_json_or_value"
            else:
                status_code = None
                safe_error = "invalid_response_structure"
            logger.warning(
                "Could not read effective restrictions page_id=%s endpoint=%s status=%s exception=%s error=%s; treating as unknown",
                page_id, urlparse(failed_endpoint).path, status_code or "-", exception_name, safe_error,
            )
            return None

    @staticmethod
    def _log_restriction_response_shape(page_id: str, endpoint: str, payload: Any, kind: str, reason: str) -> None:
        """Log response shape only; never log restriction entries or page content."""
        top_keys = sorted(str(key) for key in payload) if isinstance(payload, dict) else []
        restrictions = payload.get("restrictions") if isinstance(payload, dict) else None
        entry = restrictions.get(kind) if isinstance(restrictions, dict) else None
        results = entry.get("results") if isinstance(entry, dict) else None
        logger.warning(
            "Confluence restriction response shape unexpected page_id=%s endpoint=%s reason=%s "
            "top_keys=%s restrictions_type=%s %s_present=%s %s_type=%s results_present=%s results_type=%s",
            page_id, urlparse(endpoint).path, reason, top_keys, type(restrictions).__name__,
            kind, isinstance(restrictions, dict) and kind in restrictions,
            kind, type(entry).__name__, isinstance(entry, dict) and "results" in entry,
            type(results).__name__,
        )

    def _validated_restriction_next_url(self, endpoint: str, next_link: Any) -> str | None:
        """Accept only same-origin pagination links for this restriction endpoint."""
        if not isinstance(next_link, str) or not next_link.strip():
            return None
        initial_url = self.base_url + endpoint
        resolved = urljoin(initial_url, next_link)
        initial = urlparse(initial_url)
        candidate = urlparse(resolved)
        if (
            candidate.scheme != "https"
            or candidate.netloc.lower() != initial.netloc.lower()
            or candidate.path != initial.path
        ):
            return None
        return resolved

    def _direct_read_restriction(self, page_id: str) -> bool | None:
        """Read restrictions set directly on one page."""
        endpoint = f"/rest/api/content/{page_id}/restriction/byOperation/read"
        response = self._request("GET", endpoint, params={"expand": "restrictions.user,restrictions.group"})
        payload = response.json()
        restrictions = payload.get("restrictions") if isinstance(payload, dict) else None
        if not isinstance(restrictions, dict):
            self._log_restriction_response_shape(page_id, endpoint, payload, "user", "missing_restrictions_object")
            return None
        # Each collection can have its own pagination chain. Keep the initial
        # response intact so paging users cannot change where group paging starts.
        initial_payload = payload
        initial_restrictions = restrictions
        outcomes: list[bool | None] = []
        for kind in ("user", "group"):
            entry = initial_restrictions.get(kind)
            if not isinstance(entry, dict) or not isinstance(entry.get("results"), list):
                self._log_restriction_response_shape(page_id, endpoint, initial_payload, kind, "missing_collection_or_results")
                return None
            next_entry = entry
            seen_urls = {self.base_url + endpoint}
            collection_result: bool | None = None
            for page_number in range(100):
                results = next_entry.get("results")
                if not isinstance(results, list):
                    self._log_restriction_response_shape(page_id, endpoint, payload, kind, "malformed_results")
                    collection_result = None
                    break
                if results:
                    collection_result = True
                    break
                links = next_entry.get("_links", {})
                if not isinstance(links, dict):
                    self._log_restriction_response_shape(page_id, endpoint, payload, kind, "malformed_links")
                    collection_result = None
                    break
                next_link = links.get("next")
                size = next_entry.get("size", 0)
                if next_link is None:
                    if not isinstance(size, int) or size < 0:
                        self._log_restriction_response_shape(page_id, endpoint, payload, kind, "malformed_size")
                        collection_result = None
                    else:
                        collection_result = None if size else False
                        if size:
                            self._log_restriction_response_shape(page_id, endpoint, payload, kind, "incomplete_empty_page")
                    break
                next_url = self._validated_restriction_next_url(endpoint, next_link)
                if next_url is None or next_url in seen_urls:
                    self._log_restriction_response_shape(page_id, endpoint, payload, kind, "invalid_or_repeated_next_link")
                    collection_result = None
                    break
                if page_number == 99:
                    self._log_restriction_response_shape(page_id, endpoint, payload, kind, "pagination_limit_exceeded")
                    collection_result = None
                    break
                seen_urls.add(next_url)
                response = self._request("GET", next_url)
                payload = response.json()
                restrictions = payload.get("restrictions") if isinstance(payload, dict) else None
                next_entry = restrictions.get(kind) if isinstance(restrictions, dict) else None
                if not isinstance(next_entry, dict):
                    self._log_restriction_response_shape(page_id, endpoint, payload, kind, "missing_paginated_collection")
                    collection_result = None
                    break
            outcomes.append(collection_result)
        if any(outcome is True for outcome in outcomes):
            return True
        if any(outcome is None for outcome in outcomes):
            return None
        return False

    @staticmethod
    def parse_page_ref(value: str) -> tuple[str, str | None]:
        """Parse a page ID or URL into ID and optional space key."""
        raw = (value or "").strip()
        if raw.isdigit():
            return raw, None
        parsed = urlparse(raw)
        match = re.search(r"/spaces/([^/]+)/pages/(\d+)", parsed.path, re.IGNORECASE)
        if match:
            return match.group(2), match.group(1).upper()
        match = re.search(r"/pages/(\d+)", parsed.path, re.IGNORECASE)
        if match:
            return match.group(1), None
        raise ValueError("Expected a Confluence page ID or URL")
