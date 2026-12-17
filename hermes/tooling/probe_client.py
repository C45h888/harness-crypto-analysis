"""HTTP client for the market probe (tooling layer, stdlib only)."""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
from typing import Any

DEFAULT_TIMEOUT_S = 20.0


class ProbeError(RuntimeError):
    """The tooling layer could not complete a probe call."""


def probe_base() -> str:
    url = (os.environ.get("MARKET_PROBE_URL") or "").strip().rstrip("/")
    if not url:
        raise ProbeError(
            "MARKET_PROBE_URL is not set — the tooling layer cannot reach the runtime")
    return url


def _timeout() -> float:
    try:
        return float(os.environ.get("MARKET_PROBE_TIMEOUT_S", DEFAULT_TIMEOUT_S))
    except (TypeError, ValueError):
        return DEFAULT_TIMEOUT_S


def _post(path: str, body: dict[str, Any]) -> dict[str, Any]:
    base = probe_base()
    request = urllib.request.Request(
        f"{base}{path}",
        data=json.dumps(body or {}).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=_timeout()) as response:
            return json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        try:
            return json.loads(exc.read().decode("utf-8"))
        except Exception:
            raise ProbeError(f"probe returned HTTP {exc.code}") from exc
    except urllib.error.URLError as exc:
        raise ProbeError(f"probe unreachable at {base}: {exc.reason}") from exc
    except ProbeError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise ProbeError(f"{type(exc).__name__}: {exc}") from exc


def call_ns_read(params: dict[str, Any]) -> dict[str, Any]:
    """Bounded isolated namespace read through the probe's internal tool."""
    return _post("/tool/ns.read", params)


def raw_read(
    namespace: str,
    *,
    symbol: str = "SOLUSDT",
    venue: str = "futures",
    count: int | None = None,
    offset: int | None = None,
    substrate: str | None = None,
) -> dict[str, Any]:
    """Raw tooling read (no envelope clamp; surface-enforced by the probe)."""
    body: dict[str, Any] = {
        "namespace": namespace,
        "symbol": symbol,
        "venue": venue,
    }
    if count is not None:
        body["count"] = count
    if offset is not None:
        body["offset"] = offset
    if substrate is not None:
        body["substrate"] = substrate
    return _post("/raw/ns.read", body)


__all__ = [
    "DEFAULT_TIMEOUT_S",
    "ProbeError",
    "call_ns_read",
    "probe_base",
    "raw_read",
]
