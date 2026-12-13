"""Evidence plane — hypothesis/events/decay/discipline (read-only) (extracted verbatim from dispatch.py monolith)."""
from __future__ import annotations

from typing import Any

from ..capability import CAPABILITIES, CapabilityDenied, capability_log_entry
from market_service.microstructure.horizon_bridge import LONG_HORIZONS_MS
from .replay_adapter import (
    DEFAULT_MAX_EVENT_GAP_MS, _degraded_spans, _forward_replay_inputs, _read_windowed_events,
    _with_replay_cutoff,
)
from .tick_guard import _frozen_tick
from .tools_forward import dispatch_calc_forward_fit

@_with_replay_cutoff
async def dispatch_calc_hypothesis_test(
    store: RedisRuntimeStore, symbol: str, venue: str, *, hypothesis_id: str,
    horizon_ms: int = 5_000, m_tests: int = 1, window_minutes: int = 30,
    h0: str | None = None, h1: str | None = None,
    tick_size: str | None = None, postgres: Any | None = None,
) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    """Tool: calc.hypothesis.test — independent post-fit test (never auto-called)."""
    from decimal import Decimal

    import market_service.microstructure as fm
    from market_service.microstructure.hypothesis import test_hypothesis
    from market_service.microstructure.ofi import _mid
    cap = CAPABILITIES["calc.hypothesis.test"]
    scope = {"symbol": symbol.upper(), "venue": venue, "hypothesis_id": hypothesis_id}
    try:
        cap.validate_scope(symbol, venue)
        tick_size = _frozen_tick(symbol, venue, tick_size)
        if not hypothesis_id:
            return None, capability_log_entry(cap.name, scope, "ok",
                detail={"status": "refused", "reason": "hypothesis_id required (pre-registration)"})
        # Shared interval-attached replay (same semantic as forecast/fit).
        _windowed, _vecs, _mids, pairs, _join_log = await _forward_replay_inputs(
            store, symbol, venue, window_minutes=window_minutes, tick_size=tick_size,
            postgres=postgres)
        fit_dict, fit_log = await dispatch_calc_forward_fit(
            store, symbol, venue, window_minutes=window_minutes, horizon_ms=horizon_ms, tick_size=tick_size,
            postgres=postgres)
        if not fit_dict:
            return None, capability_log_entry(cap.name, scope, "ok",
                detail={"status": "refused", "reason": f"no forward fit: {(fit_log.get('detail') or {})}",})
        from market_service.microstructure.contracts import ForwardFit
        fit = ForwardFit.from_dict(fit_dict)
        try:
            _extra: dict[str, Any] = {}
            if h0:
                _extra["h0"] = h0
            if h1:
                _extra["h1"] = h1
            ev = test_hypothesis(fit, pairs, hypothesis_id=hypothesis_id,
                                 m_tests=int(m_tests or 1), **_extra)
        except ValueError as vex:
            return None, capability_log_entry(cap.name, scope, "ok",
                detail={"status": "refused", "reason": str(vex)})
        return ev.to_dict(), capability_log_entry(cap.name, scope, "ok",
            detail={"hypothesis_id": hypothesis_id, "p_value": ev.p_value,
                    "status": ev.status, "horizon_ms": horizon_ms,
                    "horizon_bridge": bool(getattr(fit, "bridge", None))})
    except CapabilityDenied as exc:
        return None, capability_log_entry(cap.name, scope, "denied", detail=str(exc))
    except Exception as exc:
        return None, capability_log_entry(cap.name, scope, "error", detail=f"{type(exc).__name__}: {exc}")


_HORIZON_NOT_REQUESTED = object()


@_with_replay_cutoff
async def dispatch_calc_events(
    store: RedisRuntimeStore, symbol: str, venue: str, *, kind: str,
    window_minutes: int = 30, postgres: Any | None = None,
    horizon_ms: Any = _HORIZON_NOT_REQUESTED,
) -> tuple[Any, dict[str, Any]]:
    """Typed detectors, with optional horizon-bound quote comparison for absorption."""
    from market_service.microstructure.events import detect_absorption, detect_walls, replay_agreement
    cap = CAPABILITIES[f"calc.events.{kind}"]
    scope = {"symbol": symbol.upper(), "venue": venue, "kind": kind}
    try:
        cap.validate_scope(symbol, venue)
        _, windowed, _, _, _ = await _read_windowed_events(
            store, symbol, venue, window_minutes=window_minutes, postgres=postgres,
        )
        if kind == "absorption" and horizon_ms is not _HORIZON_NOT_REQUESTED:
            from market_service.microstructure.flow_comparison import (
                COMPARISON_VERSION, compare_flow_responses,
            )
            from market_service.runtime.horizons import NATIVE_HORIZON_ORDER

            try:
                requested = (int(horizon_ms) if not isinstance(horizon_ms, bool)
                             and isinstance(horizon_ms, (str, int)) else None)
            except ValueError:
                requested = None
            if requested is None:
                comparison = {"version": COMPARISON_VERSION, "status": "not_tested",
                              "horizon_ms": None, "reason": "horizon_ms must be an integer"}
            else:
                spans = (await _degraded_spans(
                    store, symbol, venue, windowed=windowed,
                    max_event_gap_ms=DEFAULT_MAX_EVENT_GAP_MS, postgres=postgres,
                ) if windowed and requested in NATIVE_HORIZON_ORDER else None)
                comparison = compare_flow_responses(windowed, horizon_ms=requested,
                                                    degraded_spans=spans)
            scope["horizon_ms"] = requested
            return {"comparison": comparison}, capability_log_entry(
                cap.name, scope, "ok", detail={"comparison_status": comparison["status"]},
            )
        if kind == "absorption":
            found, log = detect_absorption(windowed, symbol=symbol, venue=venue)
        else:
            found, log = detect_walls(windowed, symbol=symbol, venue=venue)
        agr = replay_agreement(windowed, symbol=symbol, venue=venue) if windowed else {"agreement": True}
        return {"events": [f.to_dict() for f in found], "log": log, "replay_agreement": agr}, \
            capability_log_entry(cap.name, scope, "ok", detail={"n": len(found), **log})
    except CapabilityDenied as exc:
        return None, capability_log_entry(cap.name, scope, "denied", detail=str(exc))
    except Exception as exc:
        return None, capability_log_entry(cap.name, scope, "error", detail=f"{type(exc).__name__}: {exc}")


@_with_replay_cutoff
async def dispatch_calc_decay_report(
    store: RedisRuntimeStore, symbol: str, venue: str, *, window_minutes: int = 30,
    tick_size: str | None = None, postgres: Any | None = None,
) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    """Tool: calc.decay.report — skill-decay + finalized horizons."""
    from decimal import Decimal

    import market_service.microstructure as fm
    from market_service.microstructure.ofi import _mid
    cap = CAPABILITIES["calc.decay.report"]
    scope = {"symbol": symbol.upper(), "venue": venue}
    try:
        cap.validate_scope(symbol, venue)
        tick_size = _frozen_tick(symbol, venue, tick_size)
        from market_service.microstructure.contracts import ForwardFit
        fits = {}
        pairs_ref = None
        for h in list(fm.FORWARD_HORIZONS_MS) + list(LONG_HORIZONS_MS):
            fit_dict, _ = await dispatch_calc_forward_fit(
                store, symbol, venue, window_minutes=window_minutes, horizon_ms=h, tick_size=tick_size,
                postgres=postgres)
            if not fit_dict:
                continue
            fits[h] = ForwardFit.from_dict(fit_dict)
        if not fits:
            return None, capability_log_entry(cap.name, scope, "ok",
                detail={"status": "refused", "reason": "no forward fits"})
        # Pairs for counts: one shared interval-attached replay (not per-horizon).
        _windowed, _vecs, _mids, pairs_ref, _join_log = await _forward_replay_inputs(
            store, symbol, venue, window_minutes=window_minutes, tick_size=tick_size,
            postgres=postgres)
        pairs_ref = pairs_ref or []
        rep = fm.skill_decay_report(pairs_ref, fits)
        return rep, capability_log_entry(cap.name, scope, "ok",
            detail={"finalized": rep.get("finalized_horizons")})
    except CapabilityDenied as exc:
        return None, capability_log_entry(cap.name, scope, "denied", detail=str(exc))
    except Exception as exc:
        return None, capability_log_entry(cap.name, scope, "error", detail=f"{type(exc).__name__}: {exc}")


@_with_replay_cutoff
async def dispatch_calc_discipline_audit(
    store: RedisRuntimeStore, symbol: str, venue: str, *, window_minutes: int = 30,
    tick_size: str | None = None, cost_statement: str | None = None,
    postgres: Any | None = None,
) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    """Tool: calc.discipline.audit — 9-lock audit -> go/no-go memo."""
    from decimal import Decimal

    import market_service.microstructure as fm
    from market_service.microstructure.discipline import discipline_audit
    from market_service.microstructure.ofi import _mid
    cap = CAPABILITIES["calc.discipline.audit"]
    scope = {"symbol": symbol.upper(), "venue": venue}
    try:
        cap.validate_scope(symbol, venue)
        tick_size = _frozen_tick(symbol, venue, tick_size)
        _windowed, _vecs, _mids, pairs, _join_log = await _forward_replay_inputs(
            store, symbol, venue, window_minutes=window_minutes, tick_size=tick_size,
            postgres=postgres)
        pairs = pairs or []
        fits = {h: fm.fit_forward_ols(pairs, symbol=symbol, venue=venue, horizon_ms=h)[0]
                for h in fm.FORWARD_HORIZONS_MS}
        out = discipline_audit(forward_pairs=pairs, fits=fits, cost_statement=cost_statement)
        return out, capability_log_entry(cap.name, scope, "ok", detail={"verdict": out["verdict"]})
    except CapabilityDenied as exc:
        return None, capability_log_entry(cap.name, scope, "denied", detail=str(exc))
    except Exception as exc:
        return None, capability_log_entry(cap.name, scope, "error", detail=f"{type(exc).__name__}: {exc}")

