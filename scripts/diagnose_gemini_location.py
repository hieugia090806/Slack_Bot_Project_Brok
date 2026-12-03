"""Probe outbound IP families and make one minimal Gemini embedding request."""
from __future__ import annotations

import argparse
import ipaddress
import re
import sys
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import urlopen

try:
    from dotenv import load_dotenv

    load_dotenv()
except ImportError:
    pass

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from src.embedding import EMBEDDING_MODEL, VECTOR_DIMENSIONS, configured_gemini_keys


def probe_public_ip(url: str, version: int) -> dict[str, object]:
    try:
        with urlopen(url, timeout=6) as response:
            address = ipaddress.ip_address(response.read(64).decode("ascii").strip())
        if address.version != version:
            raise ValueError("unexpected address family")
    except (OSError, UnicodeError, ValueError, URLError) as exc:
        return {"reachable": False, "error_type": type(exc).__name__}
    return {"reachable": True, "address": str(address)}


def probe_google_api_host() -> dict[str, object]:
    try:
        with urlopen("https://generativelanguage.googleapis.com/", timeout=8) as response:
            status = response.status
    except HTTPError as exc:
        status = exc.code
    except (OSError, URLError, TimeoutError) as exc:
        return {"reachable": False, "error_type": type(exc).__name__}
    return {"reachable": True, "http_status": status}


def _http_status(exc: Exception) -> int | None:
    for candidate in (
        getattr(exc, "code", None),
        getattr(exc, "status_code", None),
        getattr(getattr(exc, "response", None), "status_code", None),
    ):
        try:
            if candidate is not None:
                return int(candidate)
        except (TypeError, ValueError):
            continue
    return None


def probe_gemini_embedding(slot: str = "primary") -> dict[str, object]:
    api_key = next(
        (value for configured_slot, value in configured_gemini_keys() if configured_slot == slot),
        None,
    )
    if api_key is None:
        return {"success": False, "status": "key_not_configured", "key_slot": slot}
    prompt = "BROK Gemini location connectivity diagnostic"
    try:
        from google import genai
        from google.genai import types

        client = genai.Client(
            api_key=api_key,
            http_options=types.HttpOptions(
                timeout=15000,
                retry_options=types.HttpRetryOptions(attempts=1),
            ),
        )
        response = client.models.embed_content(
            model=EMBEDDING_MODEL,
            contents=prompt,
            config=types.EmbedContentConfig(
                output_dimensionality=VECTOR_DIMENSIONS,
                task_type="RETRIEVAL_QUERY",
            ),
        )
        embeddings = getattr(response, "embeddings", None) or []
        vector_size = len(embeddings[0].values) if len(embeddings) == 1 else 0
    except Exception as exc:
        compact_error = re.sub(r"[^a-z0-9]", "", str(exc).lower())
        location_error = "userlocationisnotsupportedfortheapiuse" in compact_error
        return {
            "success": False,
            "key_slot": slot,
            "http_status": _http_status(exc),
            "location_restriction": location_error,
            "exception_type": type(exc).__name__,
        }

    if len(embeddings) != 1 or vector_size != VECTOR_DIMENSIONS:
        return {
            "success": False,
            "key_slot": slot,
            "status": "unexpected_response",
            "response_count": len(embeddings),
            "dimensions": vector_size,
            "expected_dimensions": VECTOR_DIMENSIONS,
        }
    return {
        "success": True,
        "key_slot": slot,
        "model": EMBEDDING_MODEL,
        "dimensions": vector_size,
    }


def run_location_diagnostics(slot: str = "primary") -> dict[str, object]:
    """Run network probes and one embedding request without touching BROK data."""
    return {
        "outbound_ipv4": probe_public_ip("https://api4.ipify.org", 4),
        "outbound_ipv6": probe_public_ip("https://api6.ipify.org", 6),
        "google_api_host": probe_google_api_host(),
        "gemini_embedding": probe_gemini_embedding(slot),
    }


def _print_result(name: str, result: dict[str, object]) -> None:
    if name.startswith("outbound_"):
        if result["reachable"]:
            print(f"PASS {name}: {result['address']}")
        else:
            print(f"UNAVAILABLE {name}: {result['error_type']}")
    elif name == "google_api_host":
        if result["reachable"]:
            print(f"PASS {name}: TLS/HTTP response status={result['http_status']} (unauthenticated)")
        else:
            print(f"FAIL {name}: {result['error_type']}")
    elif result["success"]:
        print(
            f"PASS {name}: slot={result['key_slot']} model={result['model']} "
            f"dimensions={result['dimensions']}"
        )
    else:
        print(
            f"FAIL {name}: slot={result.get('key_slot')} "
            f"HTTP={result.get('http_status', 'n/a')} "
            f"location_restriction={result.get('location_restriction', 'n/a')} "
            f"status={result.get('status', result.get('exception_type', 'failed'))}"
        )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--slot",
        default="primary",
        help="configured key slot to test (default: primary); key value is never printed",
    )
    args = parser.parse_args()

    results = run_location_diagnostics(args.slot)
    for name, result in results.items():
        _print_result(name, result)
    gemini_result = results["gemini_embedding"]
    if gemini_result.get("status") == "key_not_configured":
        return 2
    return 0 if gemini_result["success"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
