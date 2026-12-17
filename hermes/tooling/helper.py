"""Code-execution helper for the Hermes runtime shell.

Invoked from ``execute_code`` (separate tool) when the operator asks for
in-depth or ad-hoc analysis:

    import sys
    sys.path.insert(0, "/opt/data/tooling")
    import helper
    raw = helper.raw_read("substrate.oi", count=5)
    view = helper.isolated_read("analysis.floor_ledger", mode="view")

Stdlib-only; uses MARKET_PROBE_URL (allowed into execute_code via
terminal.env_passthrough) and holds no Redis/Postgres credential. The helper
reads — it never derives and never persists; the runtime's projections are the
authority.
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

_HERE = Path(__file__).resolve().parent
if str(_HERE.parent) not in sys.path:
    sys.path.insert(0, str(_HERE.parent))

from tooling import market_read, probe_client  # noqa: E402


def raw_read(namespace: str, *, symbol: str = "SOLUSDT",
             venue: str = "futures", count: int | None = None,
             offset: int | None = None, substrate: str | None = None) -> dict[str, Any]:
    """Raw read of one declared namespace/stream (or durable series)."""
    return probe_client.raw_read(
        namespace, symbol=symbol, venue=venue, count=count,
        offset=offset, substrate=substrate)


def isolated_read(namespace: str, *, symbol: str = "SOLUSDT",
                  venue: str = "futures", mode: str = "view",
                  path: str | None = None, count: int | None = None,
                  offset: int | None = None, substrate: str | None = None) -> dict[str, Any]:
    """Bounded isolated namespace read through the runtime deep reader."""
    params: dict[str, Any] = {
        "namespace": namespace, "symbol": symbol, "venue": venue, "mode": mode,
    }
    if path is not None:
        params["path"] = path
    if count is not None:
        params["count"] = count
    if offset is not None:
        params["offset"] = offset
    if substrate is not None:
        params["substrate"] = substrate
    return market_read.isolated_read(params)


__all__ = [
    "isolated_read",
    "market_read",
    "probe_client",
    "raw_read",
]
