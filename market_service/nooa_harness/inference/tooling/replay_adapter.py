"""Replay adapter — I/O pulls the FORCED tape window, fitting owns the math.

Two seams live here:

1. DURABLE-FORCED READ — events are read from the durable Postgres tape
   (microstructure_event_tape) for the requested window and merged with the
   live Redis stream tail (rows newer than the durable watermark). Tape
   reads are no longer bounded by the Redis stream maxlen. When Postgres is
   unavailable or the engine has no durable store, reads degrade to the
   stream exactly as before (never fabricated, never raised).

2. WINDOW-SCOPED DEGRADED SPANS — quality spans are derived from the
   capture status-TRANSITION ledger (a transition to a non-running state
   opens a span, the next transition back to ``running`` closes it) plus an
   inter-event discontinuity backstop. The cumulative ``sequence_gaps``
   counter in the latest-key status payload is transport telemetry ONLY and
   is never consumed for data quality: one reconnect must not poison every
   future window.
"""
from __future__ import annotations

import asyncio
import time
from bisect import bisect_left
from collections import OrderedDict
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from contextvars import ContextVar
from copy import deepcopy
from dataclasses import dataclass, field
from functools import wraps
from typing import Any

from market_service.microstructure.contracts import ForwardFit, OrderBookEvent

# The registered fit windows are at most an hour; the legacy empirical
# scenario also needs multiple rolling samples at its longest horizon (4h).
_CYCLE_LOOKBACK_MS = 6 * 60 * 60_000
_CYCLE_EVENT_LIMIT = 250_000
_REDIS_EVENT_LIMIT = 100_000
_STATUS_TRANSITION_LIMIT = 10_000
_PRIOR_OUTPUT_LIMIT = 8
# Limit derived work across *all* markets in this cycle. A full-size replay
# consumes the whole event budget; a few smaller windows can coexist.
_FORWARD_WINDOW_LIMIT = 4
_CALIBRATION_LIMIT = 16

REPLAY_NAMESPACES = frozenset({"micro.events", "micro.status.events", "micro.status"})


@dataclass(frozen=True, slots=True)
class _ReplayTape:
    # Typed events are deeply immutable. Raw documents are detached on capture
    # and copied again only when returned to a namespace/compatibility reader.
    events: tuple[OrderBookEvent, ...]
    dropped: int
    cutoff_ts_ms: int | None
    read_ts_ms: int
    payloads: tuple[dict[str, Any], ...]
    live: tuple[dict[str, Any], ...]
    transitions: tuple[dict[str, Any], ...]
    status_spans: tuple[dict[str, Any], ...]
    status: dict[str, Any] | None
    prior_outputs: tuple[dict[str, Any], ...]


_ForwardInputs = tuple[list[Any], list[Any], list[tuple[int, Any]], list[Any], dict[str, int]]


@dataclass(slots=True)
class _ForwardReplay:
    """Private, read-only inputs for the pure tools and their derived work.

    A frozen dataclass is not sufficient isolation: the vectors, observations
    and fits contain mutable dicts. Only the tooling borrows the large graph;
    transport and compatibility readers get detached values.
    """
    inputs: _ForwardInputs
    active_gap: bool = False
    spans: tuple[Any, ...] = ()
    native_fits: dict[int, ForwardFit] = field(default_factory=dict)
    bridged_fits: dict[int, ForwardFit] = field(default_factory=dict)
    calibrations: OrderedDict[tuple[int, str], dict[str, Any]] = field(default_factory=OrderedDict)


@dataclass
class _CycleReplayScope:
    tapes: dict[tuple[int, str, str], _ReplayTape] = field(default_factory=dict)
    forward: OrderedDict[tuple[int, str, str, int, str, int], _ForwardReplay] = field(
        default_factory=OrderedDict,
    )
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)


_CYCLE_REPLAY: ContextVar[_CycleReplayScope | None] = ContextVar(
    "cycle_replay_tape", default=None,
)


@asynccontextmanager
async def cycle_replay_tape() -> AsyncIterator[None]:
    """Host-owned scope: freeze each market tape on its first replay read.

    All turns and child tasks share the same read-only snapshot for an identity.
    Concurrent cycles use independent scopes; an unused scope performs no I/O.
    """
    token = _CYCLE_REPLAY.set(_CycleReplayScope())
    try:
        yield
    finally:
        _CYCLE_REPLAY.reset(token)


def _tape_key(store: Any, symbol: str, venue: str) -> tuple[int, str, str]:
    return id(store), symbol.upper(), venue.lower()


def _cached_tape(store: Any, symbol: str, venue: str) -> _ReplayTape | None:
    cycle = _CYCLE_REPLAY.get()
    return None if cycle is None else cycle.tapes.get(_tape_key(store, symbol, venue))


def _cycle_replay_active() -> bool:
    return _CYCLE_REPLAY.get() is not None


def _gap_at(spans: tuple[dict[str, Any], ...] | list[dict[str, Any]], ts: int | None) -> bool:
    # A transition back to running at the quote time has already closed the
    # gap. A discontinuity is between two observed quotes, excluding both.
    return ts is not None and any(
        span["start_ts_ms"] <= ts < span["end_ts_ms"]
        and not (span["quality"] == "tape_discontinuity" and ts == span["start_ts_ms"])
        for span in spans
    )


def replay_snapshot_info(store: Any, symbol: str, venue: str) -> dict[str, Any]:
    """Inspect a captured market without I/O, advancing time, or exposing raw rows."""
    tape = _cached_tape(store, symbol, venue)
    if tape is None:
        return {}
    return {
        "cutoff_ts_ms": tape.cutoff_ts_ms, "read_ts_ms": tape.read_ts_ms,
        "status": deepcopy(tape.status), "latest_event": tape.events[-1] if tape.events else None,
        "n_events": len(tape.events), "dropped": tape.dropped,
        "active_gap": _gap_at(tape.status_spans, tape.cutoff_ts_ms),
    }


async def capture_replay_snapshot(
    store: Any, symbol: str, venue: str, *, postgres: Any | None = None,
) -> dict[str, Any]:
    """Prime the cycle's snapshot for host gates before expensive replay work."""
    await _frozen_replay_tape(store, symbol, venue, postgres=postgres)
    return replay_snapshot_info(store, symbol, venue)


def replay_tape_provenance(store: Any, symbol: str, venue: str) -> dict[str, Any]:
    """Receipt/payload metadata; never initializes or advances the cutoff."""
    tape = _cached_tape(store, symbol, venue)
    return {} if tape is None else {"replay_cutoff_ts_ms": tape.cutoff_ts_ms}


def _with_replay_cutoff(dispatch):
    """Add provenance after a replay dispatch, outside the fitter/hash domain."""
    @wraps(dispatch)
    async def wrapped(store: Any, symbol: str, venue: str, *args: Any, **kwargs: Any):
        payload, receipt = await dispatch(store, symbol, venue, *args, **kwargs)
        provenance = replay_tape_provenance(store, symbol, venue)
        if provenance and receipt.get("result") == "ok":
            detail = receipt.get("detail")
            if isinstance(detail, dict):
                receipt = {**receipt, "detail": {**detail, **provenance}}
            if isinstance(payload, dict):
                payload = {**payload, **provenance}
        return payload, receipt

    return wrapped


def _event_key(row: Any) -> tuple[int, int] | None:
    try:
        current = row["current"]
        return int(current["exchange_ts_ms"]), int(current["update_id"])
    except (KeyError, TypeError, ValueError, OverflowError):
        return None


async def _read_status_transitions(
    store: Any, ids: dict[str, str], *, bounded: bool = False,
) -> list[Any]:
    try:
        if bounded:
            rows = await store.read("micro.status.events", ids=ids,
                                    count=_STATUS_TRANSITION_LIMIT, newest_first=True)
            return list(reversed(rows or []))
        return await store.read("micro.status.events", ids=ids, newest_first=False) or []
    except Exception:
        return []


async def _read_capture_status(store: Any, ids: dict[str, str]) -> dict[str, Any] | None:
    try:
        row = await store.read("micro.status", ids=ids)
    except Exception:
        return None
    return deepcopy(row) if isinstance(row, dict) else None


async def _read_frozen_prior_outputs(
    postgres: Any | None, symbol: str, venue: str,
) -> tuple[dict[str, Any], ...]:
    if postgres is None:
        return ()
    try:
        rows = await postgres.read_recent_canonical_outputs(
            symbol, venue=venue, limit=_PRIOR_OUTPUT_LIMIT,
        )
        return tuple(deepcopy(rows or ()))
    except Exception:
        return ()


async def _read_durable_watermark(postgres: Any | None, symbol: str, venue: str) -> int | None:
    if postgres is not None:
        try:
            return await postgres.latest_microstructure_tape_ts(symbol, venue)
        except Exception:
            pass
    return None


async def _read_bounded_durable(
    postgres: Any, symbol: str, venue: str, *, watermark: int, live_head: int,
) -> list[dict[str, Any]]:
    """Use the observed PG watermark as an inclusive SQL upper bound.

    The SQL reader is ascending. If the limit fills, shrink from the *old*
    end and retry so the latest data isn't silently replaced by old rows.
    """
    try:
        since = max(0, max(watermark, live_head) - _CYCLE_LOOKBACK_MS)
        if since > watermark:
            return []
        while True:
            rows = await postgres.read_microstructure_tape_events(
                symbol, venue, start_ts_ms=since, end_ts_ms=watermark, limit=_CYCLE_EVENT_LIMIT,
            )
            if len(rows) < _CYCLE_EVENT_LIMIT or since == watermark:
                # Defend the cutoff even for stores that ignore the SQL kwargs.
                return [row for row in rows if (key := _event_key(row)) is None
                        or since <= key[0] <= watermark]
            since += max(1, (watermark - since) // 2)
    except Exception:
        return []


async def _capture_replay_tape(
    store: Any, symbol: str, venue: str, *, postgres: Any | None,
) -> _ReplayTape:
    import market_service.microstructure as fm

    ids = {"venue": venue, "symbol": symbol}

    async def read_live() -> tuple[dict[str, Any], ...]:
        rows = await store.read("micro.events", ids=ids, count=_REDIS_EVENT_LIMIT,
                                newest_first=True)
        return tuple(deepcopy((rows or [])[:_REDIS_EVENT_LIMIT][::-1]))

    async def read_transitions() -> tuple[dict[str, Any], ...]:
        rows = await _read_status_transitions(store, ids, bounded=True)
        return tuple(deepcopy(rows))

    read_ts_ms = time.time_ns() // 1_000_000
    live, transitions, status, prior_outputs, watermark = await asyncio.gather(
        read_live(), read_transitions(), _read_capture_status(store, ids),
        _read_frozen_prior_outputs(postgres, symbol, venue),
        _read_durable_watermark(postgres, symbol, venue),
    )
    durable = []
    if watermark is not None:
        live_head = max((key[0] for row in live if (key := _event_key(row))), default=0)
        durable = await _read_bounded_durable(postgres, symbol, venue,
                                             watermark=watermark, live_head=live_head)
    if durable:
        from market_service.runtime.postgres_store import PostgresRuntimeStore

        # The runtime SQL reader decodes fresh JSONB graphs for this query;
        # take ownership instead of duplicating up to 250k nested L2 rows.
        # Other adapters can hand out shared documents, so detach those.
        if type(postgres) is not PostgresRuntimeStore:
            durable = deepcopy(durable)
    payloads = _merge_tape_payloads(live, durable)
    events, dropped = fm.replay_events_from_payloads(payloads)
    cutoff = events[-1].current.exchange_ts_ms if events else None
    if cutoff is not None:
        since = cutoff - _CYCLE_LOOKBACK_MS
        events = [e for e in events if e.current.exchange_ts_ms >= since][-_CYCLE_EVENT_LIMIT:]
        payloads = [row for row in payloads if (key := _event_key(row)) is None
                    or key[0] >= since][-_CYCLE_EVENT_LIMIT:]
    return _ReplayTape(
        events=tuple(events), dropped=dropped, cutoff_ts_ms=cutoff, read_ts_ms=read_ts_ms,
        payloads=tuple(payloads), live=live, transitions=transitions,
        status_spans=tuple(_spans_from_status_transitions(transitions)),
        status=status, prior_outputs=prior_outputs,
    )


async def _frozen_replay_tape(
    store: Any, symbol: str, venue: str, *, postgres: Any | None,
) -> _ReplayTape | None:
    cycle = _CYCLE_REPLAY.get()
    if cycle is None:
        return None
    key = _tape_key(store, symbol, venue)
    if key in cycle.tapes:
        return cycle.tapes[key]
    async with cycle.lock:
        if key not in cycle.tapes:
            cycle.tapes[key] = await _capture_replay_tape(store, key[1], key[2], postgres=postgres)
        return cycle.tapes[key]


async def read_replay_namespace(
    store: Any, namespace: str, *, symbol: str, venue: str,
    count: int | None = None, newest_first: bool = True, postgres: Any | None = None,
) -> Any:
    """Preserve the Redis namespace view, but lease it from the cycle snapshot."""
    tape = await _frozen_replay_tape(store, symbol, venue, postgres=postgres)
    if tape is None:
        kwargs = {} if namespace == "micro.status" else {
            "count": count, "newest_first": newest_first,
        }
        return await store.read(namespace, ids={"symbol": symbol.upper(), "venue": venue}, **kwargs)
    if namespace == "micro.status":
        return deepcopy(tape.status)
    rows = tape.live if namespace == "micro.events" else tape.transitions
    if count is not None and count < 0:
        raise ValueError("count must be non-negative")
    if newest_first:
        tail = rows if count is None else rows[len(rows) - count if count < len(rows) else 0:]
        return deepcopy(list(reversed(tail)))
    return deepcopy(list(rows[:count]))


def frozen_prior_outputs(store: Any, symbol: str, venue: str) -> tuple[dict[str, Any], ...] | None:
    tape = _cached_tape(store, symbol, venue)
    return None if tape is None else deepcopy(tape.prior_outputs)

# The capture heartbeat is the interval cadence (default 10s) and a healthy
# perps book yields events far more often than that. An inter-event hole of
# this size or larger is treated as a degraded tape span (discontinuity
# backstop for lost status history).  The default is 1.5× the 10s interval
# cadence (15s) so that 10s-spaced synthetic test tapes are not falsely
# flagged while real gaps (missed heartbeat + half the window) are detected.
DEFAULT_MAX_EVENT_GAP_MS = 15_000

# Sentinel end for a span that is still open (capture degraded at read time):
# refuses every target after the open boundary — we do not know the tape
# recovered, so we do not bridge it.
_OPEN_SPAN_END = 2**62


async def _read_windowed_events(
    store: Any, symbol: str, venue: str, *, window_minutes: int,
    postgres: Any | None = None,
) -> tuple[list[Any], list[Any], int, int, int]:
    """Read the FORCED tape window (durable-first, live-merged).

    I/O only, no math. Returns ``(events, windowed, start_ts, end_ts,
    dropped)``. The window is anchored on the newest event (live or durable)
    and [start, end] is a reproducible closed interval.
    """
    events, dropped = await _read_replay_events(store, symbol, venue, postgres=postgres)
    if not events:
        return [], [], 0, 0, dropped
    end_ts = events[-1].current.exchange_ts_ms
    start_ts = end_ts - window_minutes * 60_000
    windowed = [e for e in events if e.current.exchange_ts_ms >= start_ts]
    return events, windowed, start_ts, end_ts, dropped


async def _read_replay_events(
    store: Any, symbol: str, venue: str, *, postgres: Any | None = None,
) -> tuple[list[OrderBookEvent], int]:
    tape = await _frozen_replay_tape(store, symbol, venue, postgres=postgres)
    if tape is not None:
        return list(tape.events), tape.dropped
    import market_service.microstructure as fm

    payloads = await _read_live_tape_payloads(store, symbol, venue, postgres=postgres)
    return fm.replay_events_from_payloads(payloads)


async def _read_tape_payloads(
    store: Any, symbol: str, venue: str, *, postgres: Any | None = None,
) -> list[dict[str, Any]]:
    """Compatibility reader for raw replay payloads."""
    tape = await _frozen_replay_tape(store, symbol, venue, postgres=postgres)
    if tape is not None:
        return deepcopy(list(tape.payloads))
    return await _read_live_tape_payloads(store, symbol, venue, postgres=postgres)


async def _read_live_tape_payloads(
    store: Any, symbol: str, venue: str, *, postgres: Any | None = None,
) -> list[dict[str, Any]]:
    """Unscoped durable-forced tape read; retain the standalone behavior.

    Dedupe key is (update_id, exchange_ts_ms) — the same idempotency the
    durable table enforces. Sort is (exchange_ts_ms, update_id). Durable
    failures fall back to stream-only silently (logged by the store layer).
    """
    sym = symbol.upper()
    live = await store.read("micro.events", ids={"venue": venue, "symbol": sym}, newest_first=False)
    if postgres is None:
        return live
    try:
        watermark = await postgres.latest_microstructure_tape_ts(sym, venue)
    except Exception:
        return live
    if watermark is None:
        return live
    try:
        durable = await postgres.read_microstructure_tape_events(sym, venue)
    except Exception:
        return live
    return _merge_tape_payloads(live, durable)


def _merge_tape_payloads(
    live: list[dict[str, Any]] | tuple[dict[str, Any], ...],
    durable: list[dict[str, Any]] | tuple[dict[str, Any], ...],
) -> list[dict[str, Any]]:
    merged: list[dict[str, Any]] = []
    seen: set[tuple[int, int]] = set()
    for source in (durable, live):
        for row in source:
            key = _event_key(row)
            if key is not None:
                if key in seen:
                    continue
                seen.add(key)
            merged.append(row)
    merged.sort(key=lambda row: _event_key(row) or (-1, -1))
    return merged


def _spans_from_status_transitions(
    transitions: list[Any] | tuple[dict[str, Any], ...],
) -> list[dict[str, Any]]:
    """Derive window-scoped degraded spans from capture status transitions.

    A transition INTO any state other than ``running`` opens a degraded span
    at its ``updated_at_ms``; the next transition back to ``running`` closes
    it. A still-open span at read time ends at the sentinel (refuses every
    target after the open boundary — the tape has not provably recovered).
    """
    spans: list[dict[str, Any]] = []
    open_start: int | None = None
    open_reason: str | None = None
    for row in transitions:
        if not isinstance(row, dict):
            continue
        state = str(row.get("to_state") or row.get("state") or "").lower()
        ts = _safe_ts(row)
        if ts is None:
            continue
        if state == "running":
            if open_start is not None:
                spans.append({
                    "start_ts_ms": open_start, "end_ts_ms": ts,
                    "quality": open_reason or "capture_gap",
                    "reason": open_reason or "capture_gap",
                })
                open_start, open_reason = None, None
        elif open_start is None:
            open_start = ts
            open_reason = f"capture_state_{state}" if state else "capture_gap"
    if open_start is not None:
        spans.append({
            "start_ts_ms": open_start, "end_ts_ms": _OPEN_SPAN_END,
            "quality": open_reason or "capture_gap",
            "reason": open_reason or "capture_gap",
        })
    return spans


def _spans_from_discontinuities(
    windowed: list[Any], max_event_gap_ms: int,
) -> list[dict[str, Any]]:
    """Discontinuity backstop: inter-event holes >= max_event_gap_ms.

    Covers degradation when the status-transition history itself is lost
    (e.g. Redis flush) — the event timestamps are the last line of truth.
    """
    spans: list[dict[str, Any]] = []
    prev_ts: int | None = None
    for event in windowed:
        try:
            ts = int(event.current.exchange_ts_ms)
        except (AttributeError, TypeError, ValueError):
            prev_ts = None
            continue
        if prev_ts is not None and ts - prev_ts >= max_event_gap_ms:
            spans.append({
                "start_ts_ms": prev_ts, "end_ts_ms": ts,
                "quality": "tape_discontinuity",
                "reason": f"inter_event_gap_{ts - prev_ts}ms",
            })
        prev_ts = ts
    return spans


async def _degraded_spans(
    store: Any, symbol: str, venue: str, *,
    windowed: list[Any], max_event_gap_ms: int, postgres: Any | None = None,
) -> list[dict[str, Any]]:
    """Window-scoped quality spans: status-transition ledger + discontinuities."""
    spans = _spans_from_discontinuities(windowed, max_event_gap_ms)
    tape = await _frozen_replay_tape(store, symbol, venue, postgres=postgres)
    if tape is not None:
        return spans + deepcopy(list(tape.status_spans))
    transitions = await _read_status_transitions(store, {"venue": venue, "symbol": symbol.upper()})
    return spans + _spans_from_status_transitions(transitions)


def _safe_ts(row: dict[str, Any]) -> int | None:
    raw = row.get("updated_at_ms")
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return None
    return value if value >= 0 else None


async def degraded_spans_in_window(
    store: Any, symbol: str, venue: str, *, window_ms: int, postgres: Any | None = None,
) -> int:
    """Count degraded spans overlapping the recent window (gate input).

    Window-scoped: spans fully older than the window do not gate the cycle.
    Never reads the cumulative ``sequence_gaps`` transport counter.
    """
    tape = await _frozen_replay_tape(store, symbol, venue, postgres=postgres)
    if tape is not None:
        transitions = tape.transitions
    else:
        transitions = await _read_status_transitions(store, {"venue": venue, "symbol": symbol.upper()})
    rows = [t for t in transitions if isinstance(t, dict)]
    if not rows:
        return 0
    now = max((_safe_ts(t) or 0) for t in rows)
    if now <= 0:
        return 0
    spans = _spans_from_status_transitions(rows)
    return sum(1 for s in spans if s["end_ts_ms"] > now - window_ms)


async def _forward_replay(
    store: Any, symbol: str, venue: str, *,
    window_minutes: int, tick_size: str,
    postgres: Any | None = None,
    max_event_gap_ms: int = DEFAULT_MAX_EVENT_GAP_MS,
) -> _ForwardReplay:
    """Borrow a window for pure tool computations, never for direct publication.

    The first capture is serialized by the tape lock. After it, all frozen
    lookups, feature/join math and insertion are synchronous, so child tasks
    cannot race to build the same graph. No cache exists outside a cycle.
    """
    from decimal import Decimal

    import market_service.microstructure as fm

    cycle = _CYCLE_REPLAY.get()
    key = (id(store), symbol.upper(), venue, window_minutes, str(tick_size), max_event_gap_ms)
    tape = await _frozen_replay_tape(store, symbol, venue, postgres=postgres)
    if cycle is not None and tape is not None:
        if key in cycle.forward:
            cycle.forward.move_to_end(key)
            return cycle.forward[key]
        end_ts = tape.cutoff_ts_ms or 0
        start_ts = end_ts - window_minutes * 60_000
        # Frozen events are sorted. Do not copy or scan the entire six-hour
        # history to select a small trailing window.
        first = bisect_left(tape.events, start_ts, key=lambda e: e.current.exchange_ts_ms)
        windowed = list(tape.events[first:])
    else:
        _, windowed, start_ts, end_ts, _ = await _read_windowed_events(
            store, symbol, venue, window_minutes=window_minutes, postgres=postgres)
    if windowed:
        spans = await _degraded_spans(
            store, symbol, venue, windowed=windowed, max_event_gap_ms=max_event_gap_ms,
            postgres=postgres)
        vectors, mids, pairs, log = fm.replay_forward_window(
            windowed, symbol=symbol, venue=venue, tick_size=Decimal(str(tick_size)),
            window_start_ms=start_ts, window_end_ms=end_ts, degraded_spans=spans,
        )
        replay = _ForwardReplay(
            (windowed, vectors, mids, pairs, log), _gap_at(spans, end_ts),
            tuple(spans),
        )
    else:
        replay = _ForwardReplay(([], [], [], [], {"excluded_total": 0}))
    if cycle is not None:
        cycle.forward[key] = replay
        while (len(cycle.forward) > _FORWARD_WINDOW_LIMIT
               or sum(len(w.inputs[0]) for w in cycle.forward.values()) > _CYCLE_EVENT_LIMIT):
            cycle.forward.popitem(last=False)
    return replay


async def _forward_replay_inputs(
    store: Any, symbol: str, venue: str, *,
    window_minutes: int, tick_size: str,
    postgres: Any | None = None,
    max_event_gap_ms: int = DEFAULT_MAX_EVENT_GAP_MS,
) -> _ForwardInputs:
    """Compatibility API: callers own the lists, log and every mutable field."""
    replay = await _forward_replay(
        store, symbol, venue, window_minutes=window_minutes, tick_size=tick_size,
        postgres=postgres, max_event_gap_ms=max_event_gap_ms)
    if not _cycle_replay_active():
        return replay.inputs
    windowed, vectors, mids, pairs, log = replay.inputs
    # Copy these together so pair.x still refers to the corresponding vector.
    vectors, pairs = deepcopy((vectors, pairs))
    return windowed.copy(), vectors, mids.copy(), pairs, log.copy()


# Public alias — new code should import ``forward_replay_inputs``.
forward_replay_inputs = _forward_replay_inputs
