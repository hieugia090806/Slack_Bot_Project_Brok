from __future__ import annotations

import json

from fastapi import Request

from scripts import diagnose_gemini_location
from src import main


def _request(token: str | None = None) -> Request:
    headers = []
    if token is not None:
        headers.append((b"x-diagnostic-token", token.encode("utf-8")))
    return Request(
        {
            "type": "http",
            "method": "GET",
            "path": "/internal/diagnostics/gemini-location",
            "headers": headers,
        }
    )


def _unexpected_diagnostic_call(slot: str):
    raise AssertionError(f"diagnostic must not run for slot {slot}")


def test_diagnostic_endpoint_is_disabled_without_token(monkeypatch):
    monkeypatch.delenv("DIAGNOSTIC_TOKEN", raising=False)
    monkeypatch.setattr(main, "run_location_diagnostics", _unexpected_diagnostic_call)

    response = main.gemini_location_diagnostic(_request())

    assert response.status_code == 404
    assert json.loads(response.body) == {"status": "not_found"}


def test_diagnostic_endpoint_rejects_incorrect_token(monkeypatch):
    monkeypatch.setenv("DIAGNOSTIC_TOKEN", "expected-secret")
    monkeypatch.setattr(main, "run_location_diagnostics", _unexpected_diagnostic_call)

    response = main.gemini_location_diagnostic(_request("incorrect-secret"))

    assert response.status_code == 401
    assert b"expected-secret" not in response.body
    assert b"incorrect-secret" not in response.body


def test_diagnostic_endpoint_uses_primary_key_after_authentication(monkeypatch):
    monkeypatch.setenv("DIAGNOSTIC_TOKEN", "expected-secret")
    calls = []
    report = {"gemini_embedding": {"success": True, "key_slot": "primary"}}
    monkeypatch.setattr(
        main,
        "run_location_diagnostics",
        lambda slot: calls.append(slot) or report,
    )

    response = main.gemini_location_diagnostic(_request("expected-secret"))

    assert response.status_code == 200
    assert json.loads(response.body) == report
    assert calls == ["primary"]
    assert "expected-secret" not in response.body.decode("utf-8")


def test_diagnostic_endpoint_does_not_return_or_log_unexpected_errors(monkeypatch, caplog):
    monkeypatch.setenv("DIAGNOSTIC_TOKEN", "expected-secret")

    def fail_with_sensitive_message(slot: str):
        raise RuntimeError("expected-secret and provider detail")

    monkeypatch.setattr(main, "run_location_diagnostics", fail_with_sensitive_message)

    response = main.gemini_location_diagnostic(_request("expected-secret"))

    assert response.status_code == 503
    assert b"expected-secret" not in response.body
    assert b"provider detail" not in response.body
    assert "expected-secret" not in caplog.text
    assert "provider detail" not in caplog.text


def test_diagnostic_runner_returns_network_and_embedding_probes(monkeypatch):
    calls = []
    monkeypatch.setattr(
        diagnose_gemini_location,
        "probe_public_ip",
        lambda url, version: {"reachable": True, "address": f"ip{version}"},
    )
    monkeypatch.setattr(
        diagnose_gemini_location,
        "probe_google_api_host",
        lambda: {"reachable": True, "http_status": 404},
    )
    monkeypatch.setattr(
        diagnose_gemini_location,
        "probe_gemini_embedding",
        lambda slot: calls.append(slot) or {"success": True, "key_slot": slot},
    )

    report = diagnose_gemini_location.run_location_diagnostics()

    assert set(report) == {
        "outbound_ipv4",
        "outbound_ipv6",
        "google_api_host",
        "gemini_embedding",
    }
    assert report["outbound_ipv4"]["reachable"]
    assert report["outbound_ipv6"]["reachable"]
    assert report["google_api_host"]["reachable"]
    assert calls == ["primary"]
