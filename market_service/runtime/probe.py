"""The five tools the interpretation runtime calls.

One implementation, two front doors: ``probe_server`` (HTTP, what the Hermes
plugin talks to) and ``probe_cli`` (direct, for tests and operators). Both go
through :func:`dispatch`, so a tool cannot behave differently depending on
how it was invoked.

Discipline carried from the interaction plane:

* every response is the existing envelope —
  ``{tool, status, reason, data, null_fields, budget_receipt}``;
* a closed namespace is refused **with the declared reason** (status
  ``refused``), never silently emptied;
* ``null`` means not-provided, never zero;
* the probe reads. It never computes, never writes, never triggers a cycle.

The probe is the only holder of ``REDIS_URL`` and ``READER_DATABASE_URL``.
The agent's container holds neither.
"""

from __future__ import annotations

import os
import time
from typing import Any

from market_service.interaction_plane import parsing
from market_service.runtime import history, read_paths, surface
from market_service.runtime.redis_store import NAMESPACES, RedisRuntimeStore
from market_service.runtime.scope import DEFAULT_SYMBOL, DEFAULT_VENUE

DEFAULT_STREAM_COUNT = 3
MAX_STREAM_COUNT = 20

TOOL_NAMES: tuple[str, ...] = (
    "market.surface",
    "market.availability",
    "market.snapshot",
    "market.read",
    "market.history",
)

_MAX_FIELDS = 24
# Snapshot is the one tool that reads every plane at once: it has to stay
# under the tool-result inline limit (~8k) or the envelope collapses to a
# preview the model cannot cite. Ten scalars per namespace is the lever.
SNAPSHOT_MAX_FIELDS = 10
_HISTORY_MAX_FIELDS = 24
_MAX_STRING = 120

_store: RedisRuntimeStore | None = None


# ---------------------------------------------------------------------------
# Store
# ---------------------------------------------------------------------------

def open_store() -> RedisRuntimeStore:
    """Build the store from the probe's own environment."""
    url = (os.environ.get("REDIS_URL") or "").strip()
    if not url:
        raise RuntimeError("REDIS_URL is not set — the probe cannot reach Redis")
    return RedisRuntimeStore(
        url,
        os.environ.get("REDIS_KEY_PREFIX", "marketflow"),
        int(os.environ.get("REDIS_STREAM_MAXLEN", "1200")),
    )


def get_store() -> RedisRuntimeStore:
    """Process-wide store; redis-py reconnects on its own after a restart."""
    global _store
    if _store is None:
        _store = open_store()
    return _store


async def close_store() -> None:
    global _store
    if _store is not None:
        await _store.close()
        _store = None


# ---------------------------------------------------------------------------
# Projection helpers
# ---------------------------------------------------------------------------

def _leaf(value: Any) -> Any:
    if value is None or isinstance(value, (int, float, bool)):
        return value
    text = value if isinstance(value, str) else str(value)
    return text[:_MAX_STRING]


def scalars(
    payload: Any, *, max_fields: int = _MAX_FIELDS, depth: int = 2,
) -> dict[str, Any]:
    """Flatten a payload to bounded scalars. Lists become a count, not a dump.

    Deterministic: insertion order of the source dict, no sorting, no
    reformatting. The point is that the agent can cite ``fields.<path>``
    without the probe shipping a whole book or a whole window.
    """
    out: dict[str, Any] = {}
    if not isinstance(payload, dict):
        if isinstance(payload, list):
            return {"__list__": f"{len(payload)} items"}
        return {"__value__": _leaf(payload)}

    def walk(node: dict[str, Any], prefix: str, remaining: int) -> None:
        for key, value in node.items():
            if len(out) >= max_fields:
                return
            path = f"{prefix}{key}"
            if isinstance(value, dict):
                if remaining > 0:
                    walk(value, f"{path}.", remaining - 1)
                else:
                    out[path] = "{…}"
            elif isinstance(value, (list, tuple)):
                out[path] = f"[{len(value)} items]"
            else:
                out[path] = _leaf(value)

    walk(payload, "", depth)
    return out


def _age_ms(payload: Any) -> int | None:
    """Read-time age from whichever timestamp the plane publishes."""
    if isinstance(payload, list):
        payload = payload[0] if payload and isinstance(payload[0], dict) else None
    if not isinstance(payload, dict):
        return None
    for key in ("computed_at_ms", "observed_at_ms", "updated_at_ms", "generated_at"):
        value = payload.get(key)
        if value is not None:
            age = read_paths._age_ms(value)
            if age is not None:
                return age
    return None


def _ids(template: str, symbol: str, venue: str) -> dict[str, Any]:
    ids: dict[str, Any] = {}
    if "{symbol}" in template:
        ids["symbol"] = symbol
    if "{venue}" in template:
        ids["venue"] = venue
    return ids


def _symbol(value: Any) -> str:
    return (str(value).strip().upper() if value else "") or DEFAULT_SYMBOL


def _venue(value: Any) -> str:
    return (str(value).strip().lower() if value else "") or DEFAULT_VENUE


def _envelope(
    tool: str, data: Any, *, segment: str, mode: str,
    status: str = "ok", reason: str | None = None,
) -> dict[str, Any]:
    # Sanitise once, here: live payloads carry NaN/Inf and Decimal, and both
    # front doors (HTTP and CLI) must emit strictly valid JSON.
    return parsing.wrap_result(
        tool, read_paths.json_safe(data), segment=segment, mode=mode,
        status=status, reason=reason)


def _error(tool: str, reason: str, *, data: Any | None = None) -> dict[str, Any]:
    return _envelope(
        tool, data if data is not None else {}, segment="control",
        mode="compact", status="error", reason=reason)


# ---------------------------------------------------------------------------
# The tools
# ---------------------------------------------------------------------------

async def surface_tool() -> dict[str, Any]:
    """The declaration itself — no I/O, so it always answers."""
    return _envelope(
        "market.surface", surface.surface(), segment="control", mode="compact")


async def availability_tool(
    store: RedisRuntimeStore | None = None,
    symbol: Any = None,
    venue: Any = None,
    *,
    history_fetch: Any = None,
) -> dict[str, Any]:
    """Presence and staleness per readable namespace, plus the durable side."""
    sym, ven = _symbol(symbol), _venue(venue)
    store = store or get_store()
    fetch = history_fetch or history.fetch

    rows: list[dict[str, Any]] = []
    for ns in surface.readable_redis_namespaces():
        spec = NAMESPACES[ns.id]
        try:
            payload = await store.read(
                ns.id, ids=_ids(spec.template, sym, ven), count=1)
        except Exception as exc:  # noqa: BLE001 — one failing plane is not a dead probe
            rows.append({"namespace": ns.id, "present": False,
                         "error": f"{type(exc).__name__}: {exc}"})
            continue
        present = payload is not None and payload != []
        rows.append({
            "namespace": ns.id,
            "present": present,
            "age_ms": _age_ms(payload) if present else None,
        })

    try:
        await fetch("runs", sym, venue=ven, limit=1)
        postgres: dict[str, Any] = {"available": True}
    except Exception as exc:  # noqa: BLE001 — durable history is optional
        postgres = {"available": False, "error": f"{type(exc).__name__}: {exc}"}

    data = {
        "symbol": sym,
        "venue": ven,
        "as_of_ms": int(time.time() * 1000),
        "redis": rows,
        "postgres": postgres,
        "present": [row["namespace"] for row in rows if row["present"]],
    }
    return _envelope(
        "market.availability", data, segment="warm", mode="compact",
        status="ok" if data["present"] else "empty",
        reason=None if data["present"] else "no readable namespace holds data for this identity")


async def snapshot_tool(
    store: RedisRuntimeStore | None = None,
    symbol: Any = None,
    venue: Any = None,
) -> dict[str, Any]:
    """A bounded index of the current picture — not a dump."""
    sym, ven = _symbol(symbol), _venue(venue)
    store = store or get_store()

    namespaces: dict[str, Any] = {}
    for ns in surface.readable_redis_namespaces():
        spec = NAMESPACES[ns.id]
        try:
            payload = await store.read(
                ns.id, ids=_ids(spec.template, sym, ven), count=DEFAULT_STREAM_COUNT)
        except Exception as exc:  # noqa: BLE001
            namespaces[ns.id] = {"available": False,
                                 "error": f"{type(exc).__name__}: {exc}"}
            continue
        present = payload is not None and payload != []
        namespaces[ns.id] = (
            {"available": True, "age_ms": _age_ms(payload),
                 "fields": scalars(payload, max_fields=SNAPSHOT_MAX_FIELDS)}
            if present else {"available": False}
        )

    try:
        price, source = await read_paths.read_live_price(store, sym, ven)
    except Exception:  # noqa: BLE001 — a missing price must not fail the snapshot
        price, source = None, None

    available = [key for key, row in namespaces.items() if row.get("available")]
    failed = [key for key, row in namespaces.items() if row.get("error")]
    data = {
        "symbol": sym,
        "venue": ven,
        "as_of_ms": int(time.time() * 1000),
        "live_price": {"value": price, "source": source},
        "namespaces": namespaces,
        "available": available,
        "failed": failed,
    }
    # "Empty" and "unreadable" are different answers. A probe that cannot see
    # the runtime must say so, or the model reports an auth/deployment fault
    # as a quiet market — the worst failure mode an interpreter can have.
    if not available and failed and len(failed) == len(namespaces):
        return _envelope(
            "market.snapshot", data, segment="ledger", mode="snapshot",
            status="error",
            reason="every plane read failed — the probe cannot see the runtime "
                   "(check the Redis credential and the probe's own logs)")
    return _envelope(
        "market.snapshot", data, segment="ledger", mode="snapshot",
        status="ok" if available else "empty",
        reason=None if available else "nothing is published for this identity yet")


async def read_tool(
    namespace: str,
    store: RedisRuntimeStore | None = None,
    symbol: Any = None,
    venue: Any = None,
    count: Any = None,
) -> dict[str, Any]:
    """One declared namespace, whole, or a refusal carrying the reason."""
    try:
        spec = surface.require_readable(namespace)
    except surface.SurfaceRefusal as exc:
        return _envelope(
            "market.read",
            {"namespace": namespace, "refused": True, "symbol": _symbol(symbol)},
            segment="ledger", mode="snapshot",
            status="refused", reason=exc.reason)

    sym, ven = _symbol(symbol), _venue(venue)
    store = store or get_store()
    try:
        entries = max(1, min(int(count or DEFAULT_STREAM_COUNT), MAX_STREAM_COUNT))
    except (TypeError, ValueError):
        entries = DEFAULT_STREAM_COUNT

    payload = await store.read(
        namespace, ids=_ids(spec.template, sym, ven), count=entries)
    present = payload is not None and payload != []
    data = {
        "namespace": namespace,
        "symbol": sym,
        "venue": ven,
        "age_ms": _age_ms(payload),
        "payload": payload,
    }
    return _envelope(
        "market.read", data, segment="ledger", mode="snapshot",
        status="ok" if present else "empty",
        reason=None if present else "the namespace is declared but holds nothing for this identity")


async def history_tool(
    series: str,
    symbol: Any = None,
    venue: Any = None,
    substrate: Any = None,
    limit: Any = None,
    *,
    history_fetch: Any = None,
) -> dict[str, Any]:
    """One durable series, newest first, row-capped."""
    sym, ven = _symbol(symbol), _venue(venue)
    fetch = history_fetch or history.fetch
    try:
        rows = await fetch(
            series, sym, venue=ven, substrate=substrate,
            limit=history.clamp_limit(limit),
        )
    except Exception as exc:  # noqa: BLE001 — surfaced as a finding, not a crash
        return _envelope(
            "market.history",
            {"series": series, "symbol": sym, "rows": []},
            segment="history", mode="snapshot",
            status="error", reason=f"{type(exc).__name__}: {exc}")

    projected = [scalars(row, max_fields=_HISTORY_MAX_FIELDS) for row in rows]
    return _envelope(
        "market.history",
        {
            "series": series,
            "symbol": sym,
            "venue": ven,
            "substrate": substrate,
            "limit": history.clamp_limit(limit),
            "rows": projected,
        },
        segment="history", mode="snapshot",
        status="ok" if projected else "empty",
        reason=None if projected else "the series holds nothing for this identity")


# ---------------------------------------------------------------------------
# Dispatch — one table, shared by the server and the CLI
# ---------------------------------------------------------------------------

async def dispatch(
    tool: str,
    params: dict[str, Any] | None = None,
    *,
    store: RedisRuntimeStore | None = None,
    history_fetch: Any = None,
) -> dict[str, Any]:
    """Run one tool by name. Always returns an envelope, never raises."""
    args = dict(params or {})
    try:
        if tool == "market.surface":
            return await surface_tool()
        if tool == "market.availability":
            return await availability_tool(
                store, args.get("symbol"), args.get("venue"),
                history_fetch=history_fetch)
        if tool == "market.snapshot":
            return await snapshot_tool(
                store, args.get("symbol"), args.get("venue"))
        if tool == "market.read":
            namespace = args.get("namespace")
            if not namespace:
                return _error(tool, "`namespace` is required")
            return await read_tool(
                namespace, store, args.get("symbol"), args.get("venue"),
                args.get("count"))
        if tool == "market.history":
            series = args.get("series")
            if not series:
                return _error(tool, "`series` is required")
            return await history_tool(
                series, args.get("symbol"), args.get("venue"),
                args.get("substrate"), args.get("limit"),
                history_fetch=history_fetch)
    except Exception as exc:  # noqa: BLE001 — a tool failure is an envelope
        return _error(tool, f"{type(exc).__name__}: {exc}")
    return _error(tool, f"unknown tool {tool!r}; known: {', '.join(TOOL_NAMES)}")


__all__ = [
    "DEFAULT_STREAM_COUNT",
    "MAX_STREAM_COUNT",
    "SNAPSHOT_MAX_FIELDS",
    "TOOL_NAMES",
    "availability_tool",
    "close_store",
    "dispatch",
    "get_store",
    "history_tool",
    "open_store",
    "read_tool",
    "scalars",
    "snapshot_tool",
    "surface_tool",
]
