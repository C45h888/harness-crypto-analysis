"""Isolated namespace reads for the ``market.read`` tool.

The shell owns no derivation and no state: every read is routed through the
probe's deep reader and returned as the probe's own envelope.
"""

from __future__ import annotations

from typing import Any


def _error(reason: str) -> dict[str, Any]:
    return {
        "tool": "market.read",
        "status": "error",
        "reason": reason,
        "data": {},
        "null_fields": [],
        "budget_receipt": {
            "truncated": False, "roof": 50_000, "mode": "compact", "chars": 0,
        },
    }


def isolated_read(params: dict[str, Any], *, caller: Any = None) -> dict[str, Any]:
    """Bounded isolated namespace read routed through the probe's deep reader."""
    try:
        from . import probe_client

        call = caller or probe_client.call_ns_read
        envelope = call(params)
        if isinstance(envelope, dict):
            return {**envelope, "tool": "market.read"}
        return _error("probe returned an invalid envelope")
    except Exception as exc:  # noqa: BLE001 — a tool must never raise into the loop
        return _error(f"{type(exc).__name__}: {exc}")


__all__ = ["isolated_read"]
