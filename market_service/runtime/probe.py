"""The read tool the interpretation runtime calls.

One tool — ``ns.read`` — shaped like the engine's own ``ns.read``: the
namespace is data, not API surface. A new projection must not require a new
tool, and the model should not have to learn a name per plane.

Two front doors, one implementation: ``probe_server`` (HTTP, what the Hermes
plugin talks to) and ``probe_cli`` (direct, for tests and operators). Both go
through :func:`dispatch`.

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

TOOL_NAMES: tuple[str, ...] = ("ns.read",)

SURFACE_NAMESPACE = "__surface__"

DEFAULT_COUNT = 5
MAX_COUNT = 50

_MAX_STRING = 120
_HISTORY_MAX_FIELDS = 24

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
    payload: Any, *, max_fields: int = _HISTORY_MAX_FIELDS, depth: int = 2,
) -> dict[str, Any]:
    """Flatten a payload to bounded scalars. Lists become a count, not a dump."""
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


def _count(value: Any) -> int:
    try:
        return max(1, min(int(value), MAX_COUNT))
    except (TypeError, ValueError):
        return DEFAULT_COUNT


def _envelope(
    tool: str, data: Any, *, segment: str, mode: str,
    status: str = "ok", reason: str | None = None,
) -> dict[str, Any]:
    # Sanitise once, here: live payloads carry NaN/Inf and Decimal, and both
    # front doors (HTTP and CLI) must emit strictly valid JSON.
    return parsing.wrap_result(
        tool, read_paths.json_safe(data), segment=segment, mode=mode,
        status=status, reason=reason)


def _error(reason: str, *, data: Any | None = None) -> dict[str, Any]:
    return _envelope(
        "ns.read", data if data is not None else {}, segment="control",
        mode="compact", status="error", reason=reason)


# ---------------------------------------------------------------------------
# The tool
# ---------------------------------------------------------------------------

def surface_payload() -> dict[str, Any]:
    """The declaration as maps, not lists.

    A 49-entry list trips the segment's list cap and comes back as a
    ``__truncated__`` envelope — the one response that must never be
    partial. Maps carry the same information and are not capped.
    """
    return {
        "version": surface.SURFACE_VERSION,
        "redis": {
            "readable": {ns.id: ns.kind for ns in surface.readable_redis_namespaces()},
            "closed": {item["id"]: item["reason"]
                       for item in surface.closed_redis_namespaces()},
        },
        "postgres": {
            "readable": {series: table for series, table, _ in surface.READABLE_POSTGRES},
            "closed": {table: reason for table, reason in surface.CLOSED_POSTGRES},
        },
        "unclassified": surface.validate(),
    }


async def read_tool(
    namespace: str,
    store: RedisRuntimeStore | None = None,
    symbol: Any = None,
    venue: Any = None,
    count: Any = None,
    substrate: Any = None,
    mode: Any = None,
    *,
    history_fetch: Any = None,
) -> dict[str, Any]:
    """Read one namespace — the whole read surface behind one name."""
    name = (namespace or "").strip()

    if name == SURFACE_NAMESPACE:
        return _envelope(
            "ns.read", surface_payload(), segment="control", mode="compact")

    sym, ven = _symbol(symbol), _venue(venue)
    limit = _count(count)

    if name in surface.POSTGRES_SERIES:
        fetch = history_fetch or history.fetch
        try:
            rows = await fetch(name, sym, venue=ven, substrate=substrate, limit=limit)
        except Exception as exc:  # noqa: BLE001 — surfaced as a finding
            return _envelope(
                "ns.read",
                {"namespace": name, "source": "postgres-durable",
                 "symbol": sym, "rows": []},
                segment="history", mode="snapshot",
                status="error", reason=f"{type(exc).__name__}: {exc}")
        projected = [scalars(row) for row in rows]
        return _envelope(
            "ns.read",
            {
                "namespace": name,
                "source": "postgres-durable",
                "symbol": sym,
                "venue": ven,
                "substrate": substrate,
                "limit": limit,
                "rows": projected,
            },
            segment="history", mode="snapshot",
            status="ok" if projected else "empty",
            reason=None if projected else "the series holds nothing for this identity")

    try:
        spec = surface.require_readable(name)
    except surface.SurfaceRefusal as exc:
        return _envelope(
            "ns.read",
            {"namespace": name, "source": "redis-live", "refused": True, "symbol": sym},
            segment="ledger", mode="snapshot",
            status="refused", reason=exc.reason)

    store = store or get_store()
    raw_payload = await store.read(
        name, ids=_ids(spec.template, sym, ven), count=limit)
    present = raw_payload is not None and raw_payload != []
    age = _age_ms(raw_payload)

    view = "full" if str(mode or "").lower() == "full" else "view"
    payload: Any = raw_payload
    if present and view == "view":
        # A whole inference cycle is ~123k of JSON and a raw window is ~19k:
        # both would collapse to a preview the model cannot cite. The default
        # view is a bounded, citable projection; `mode="full"` is the escape
        # hatch for the rare deep read.
        if isinstance(raw_payload, list):
            payload = [scalars(entry, max_fields=24, depth=2)
                       for entry in raw_payload[:limit]]
        elif isinstance(raw_payload, dict):
            payload = scalars(raw_payload, max_fields=40, depth=3)

    return _envelope(
        "ns.read",
        {
            "namespace": name,
            "source": "redis-live",
            "symbol": sym,
            "venue": ven,
            "count": limit,
            "mode": view,
            "age_ms": age,
            "payload": payload,
        },
        segment="ledger", mode="snapshot",
        status="ok" if present else "empty",
        reason=None if present else "the namespace is declared but holds nothing for this identity")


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
        if tool != "ns.read":
            return _error(f"unknown tool {tool!r}; known: {', '.join(TOOL_NAMES)}")
        namespace = args.get("namespace")
        if not namespace:
            return _error("`namespace` is required (use __surface__ to list them)")
        return await read_tool(
            namespace, store, args.get("symbol"), args.get("venue"),
            args.get("count"), args.get("substrate"), args.get("mode"),
            history_fetch=history_fetch)
    except Exception as exc:  # noqa: BLE001 — a tool failure is an envelope
        return _error(f"{type(exc).__name__}: {exc}")


__all__ = [
    "DEFAULT_COUNT",
    "MAX_COUNT",
    "SURFACE_NAMESPACE",
    "TOOL_NAMES",
    "close_store",
    "dispatch",
    "get_store",
    "open_store",
    "read_tool",
    "scalars",
    "surface_payload",
]
