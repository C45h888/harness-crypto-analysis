"""Forward Route C plane — feature/join/fit/distribution/scenario/forecast (extracted verbatim from dispatch.py monolith)."""
from __future__ import annotations

from typing import Any

from ..capability import CAPABILITIES, CapabilityDenied, capability_log_entry
from .history_adapter import (
    _depth_fit_from_dict,
    _price_fit_from_dict,
    _tool_fit_beta,
)
from .replay_adapter import (
    _forward_replay,
    _forward_replay_inputs,
    _read_windowed_events,
    _with_replay_cutoff,
)
from .tick_guard import _frozen_tick

from market_service.microstructure.horizon_bridge import (
    NATIVE_HORIZONS_MS,
    UnsupportedHorizonError,
    bridge_forward_fit,
    require_supported,
    supported_horizons,
)


def _fit_for_horizon(
    pairs: Any, symbol: str, venue: str, horizon_ms: int,
) -> tuple[Any, Any, str]:
    """Fit at the evaluable horizon and project to the requested one.
    ``native`` horizons fit directly. ``long`` horizons (15m/1h/4h) fit at
    the bridge source (longest native horizon) and are projected through
    ``horizon_bridge`` — so fit → distribution → P(T)/P(S) → hypothesis
    test all answer the horizon the task actually asked about. Anything
    else raises ``UnsupportedHorizonError`` carrying the supported set.
    """
    import market_service.microstructure as fm

    regime = require_supported(horizon_ms)
    source_ms = int(horizon_ms) if regime == "native" else max(NATIVE_HORIZONS_MS)
    fit_native, used = fm.fit_forward_ols(
        pairs, symbol=symbol, venue=venue, horizon_ms=source_ms)
    fit = (fit_native if regime == "native"
           else bridge_forward_fit(fit_native, int(horizon_ms)))
    return fit, fit_native, regime


def _fit_for_horizon_cached(
    replay: Any, pairs: Any, symbol: str, venue: str, horizon_ms: int,
) -> tuple[Any, Any, str]:
    """Use the cycle's native fit cache; bridged fits are pure functions of it."""
    import market_service.microstructure as fm

    regime = require_supported(horizon_ms)
    source_ms = int(horizon_ms) if regime == "native" else max(NATIVE_HORIZONS_MS)
    native = replay.native_fits.get(source_ms)
    if native is None:
        native, _used = fm.fit_forward_ols(
            pairs, symbol=symbol, venue=venue, horizon_ms=source_ms)
        replay.native_fits[source_ms] = native
    if regime == "native":
        return native, native, regime
    bridged = replay.bridged_fits.get(int(horizon_ms))
    if bridged is None:
        bridged = bridge_forward_fit(native, int(horizon_ms))
        replay.bridged_fits[int(horizon_ms)] = bridged
    return bridged, native, regime


def _calibration_cached(replay: Any, fit_native: Any, pairs: Any, theta: Any) -> dict[str, Any]:
    import market_service.microstructure as fm

    key = (fit_native.fit_id, str(theta) if theta is not None else "")
    cached = replay.calibrations.get(key)
    if cached is None:
        cached = fm.calibration_report(fit_native, pairs, theta_ticks=theta)
        replay.calibrations[key] = cached
        while len(replay.calibrations) > 16:
            replay.calibrations.popitem(last=False)
    return dict(cached)


def _horizon_refusal(cap_name: str, scope: dict[str, Any], exc: UnsupportedHorizonError):
    """Structured refusal for an unevaluable horizon — names the domain."""
    return None, capability_log_entry(cap_name, scope, "ok", detail={
        "status": "refused",
        "reason": str(exc),
        "horizon_ms": exc.horizon_ms,
        "supported_horizons_ms": list(exc.supported),
    })


async def _forward_core(
    store: Any, symbol: str, venue: str, *, horizon_ms: int,
    window_minutes: int, tick_size: str | None, theta_ticks: Any | None = None,
    postgres: Any | None = None,
) -> dict[str, Any]:
    """Single-replay forward core: one tape read → pairs → fit → x → calibration.

    Owned by the forward plane so join/fit/distribution/scenario/forecast
    share one deterministic input window. Raises ValueError on refusal
    (no window / no fit) — callers project to their tool's refusal shape.
    """
    from decimal import Decimal

    import market_service.microstructure as fm

    frozen = _frozen_tick(symbol, venue, tick_size)
    replay = await _forward_replay(
        store, symbol, venue, window_minutes=window_minutes, tick_size=frozen,
        postgres=postgres)
    windowed, vectors, _mids, pairs, join_log = replay.inputs
    if not windowed or not vectors:
        raise ValueError("no forward observation window")
    fit, fit_native, regime = _fit_for_horizon_cached(
        replay, pairs, symbol, venue, horizon_ms)
    x = vectors[-1]
    theta = Decimal(str(theta_ticks)) if theta_ticks is not None else None
    # Calibration is measured at the SOURCE horizon (it scores in-window
    # labels, which only native horizons have); the bridged fit carries the
    # scaled sigma/se downstream.
    calibration = _calibration_cached(replay, fit_native, pairs, theta)
    return {"windowed": windowed, "vectors": vectors, "pairs": pairs,
            "join_log": join_log, "fit": fit, "fit_native": fit_native,
            "horizon_regime": regime, "x": x,
            "calibration": calibration, "theta": theta,
            "tick_size": frozen, "active_gap": replay.active_gap,
            "spans": replay.spans}


@_with_replay_cutoff
async def dispatch_calc_feature_build(
    store: RedisRuntimeStore, symbol: str, venue: str, *, window_minutes: int = 30,
    postgres: Any | None = None,
) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    """Tool: calc.feature.build — xt-v2 vector from the latest event window."""
    cap = CAPABILITIES["calc.feature.build"]
    scope = {"symbol": symbol.upper(), "venue": venue, "window_minutes": window_minutes}
    try:
        cap.validate_scope(symbol, venue)
        tick_size = _frozen_tick(symbol, venue, None)
        replay = await _forward_replay(
            store, symbol, venue, window_minutes=window_minutes,
            tick_size=tick_size, postgres=postgres)
        windowed, vectors = replay.inputs[0], replay.inputs[1]
        if not windowed:
            return None, capability_log_entry(cap.name, scope, "ok",
                detail={"status": "refused", "reason": "no events in ledger"})
        if not vectors:
            return None, capability_log_entry(cap.name, scope, "ok",
                detail={"status": "refused", "reason": "no forward feature vectors"})
        vec = vectors[-1]
        return vec.to_dict(), capability_log_entry(cap.name, scope, "ok",
            detail={"vector_version": vec.vector_version, "fields": sorted(vec.fields)})
    except CapabilityDenied as exc:
        return None, capability_log_entry(cap.name, scope, "denied", detail=str(exc))
    except Exception as exc:
        return None, capability_log_entry(cap.name, scope, "error", detail=f"{type(exc).__name__}: {exc}")


@_with_replay_cutoff
async def dispatch_calc_forward_join(
    store: RedisRuntimeStore, symbol: str, venue: str, *, window_minutes: int = 30,
    tick_size: str | None = None, postgres: Any | None = None,
) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    """Tool: calc.forward.join — (X_t, Y(h)) pairs + exclusion log."""
    from decimal import Decimal

    import market_service.microstructure as fm
    from market_service.microstructure.ofi import _mid
    cap = CAPABILITIES["calc.forward.join"]
    scope = {"symbol": symbol.upper(), "venue": venue, "window_minutes": window_minutes}
    try:
        cap.validate_scope(symbol, venue)
        tick_size = _frozen_tick(symbol, venue, tick_size)
        windowed, vecs, mids, pairs, log = await _forward_replay_inputs(
            store, symbol, venue, window_minutes=window_minutes, tick_size=tick_size,
            postgres=postgres)
        labeled_by_horizon = {
            f"ms_{h}": sum(pair.y_ticks.get(h) is not None for pair in pairs)
            for h in fm.FORWARD_HORIZONS_MS
        }
        metrics = {"n_vectors": len(vecs), "n_pairs": len(pairs),
                   "labeled_by_horizon": labeled_by_horizon}
        if not windowed:
            return None, capability_log_entry(cap.name, scope, "ok", detail={
                **metrics, "status": "refused", "reason": "no events in ledger"})
        if not pairs:
            return None, capability_log_entry(cap.name, scope, "ok", detail={
                **metrics, **log, "status": "refused", "reason": "no paired observations"})
        coverage = {"first_event_ts_ms": windowed[0].current.exchange_ts_ms,
                    "last_event_ts_ms": windowed[-1].current.exchange_ts_ms}
        return {**metrics, "exclusion_log": log, "coverage": coverage,
                "sample": [p.to_dict() for p in pairs[:5]]}, capability_log_entry(
            cap.name, scope, "ok", detail={**metrics, **log, "coverage": coverage})
    except CapabilityDenied as exc:
        return None, capability_log_entry(cap.name, scope, "denied", detail=str(exc))
    except Exception as exc:
        return None, capability_log_entry(cap.name, scope, "error", detail=f"{type(exc).__name__}: {exc}")


@_with_replay_cutoff
async def dispatch_calc_forward_fit(
    store: RedisRuntimeStore, symbol: str, venue: str, *, window_minutes: int = 30,
    horizon_ms: int = 5_000, tick_size: str | None = None, postgres: Any | None = None,
) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    """Tool: calc.forward.fit — per-horizon OLS + comparator + OOS."""
    from decimal import Decimal

    import market_service.microstructure as fm
    from market_service.microstructure.ofi import _mid
    cap = CAPABILITIES["calc.forward.fit"]
    scope = {"symbol": symbol.upper(), "venue": venue, "horizon_ms": horizon_ms}
    try:
        cap.validate_scope(symbol, venue)
        tick_size = _frozen_tick(symbol, venue, tick_size)
        replay = await _forward_replay(
            store, symbol, venue, window_minutes=window_minutes, tick_size=tick_size,
            postgres=postgres)
        windowed, vecs, mids, pairs, _join_log = replay.inputs
        if not windowed:
            return None, capability_log_entry(cap.name, scope, "ok",
                detail={"status": "refused", "reason": "no events in ledger"})
        try:
            fit, _fit_native, regime = _fit_for_horizon_cached(
                replay, pairs, symbol, venue, horizon_ms)
        except UnsupportedHorizonError as uhex:
            return _horizon_refusal(cap.name, scope, uhex)
        except ValueError as vex:
            return None, capability_log_entry(cap.name, scope, "ok",
                detail={"status": "refused", "reason": str(vex)})
        return fit.to_dict(), capability_log_entry(cap.name, scope, "ok",
            detail={"status": fit.status, "horizon_ms": horizon_ms,
                    "horizon_regime": regime, "oos_skill": fit.oos_skill})
    except CapabilityDenied as exc:
        return None, capability_log_entry(cap.name, scope, "denied", detail=str(exc))
    except Exception as exc:
        return None, capability_log_entry(cap.name, scope, "error", detail=f"{type(exc).__name__}: {exc}")


@_with_replay_cutoff
async def dispatch_calc_forward_distribution(
    store: RedisRuntimeStore, symbol: str, venue: str, *, horizon_ms: int = 5_000,
    theta_ticks: Any | None = None, window_minutes: int = 30, tick_size: str | None = None,
    postgres: Any | None = None,
) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    """Tool: calc.forward.distribution — E[Y(h)] + PI + P(>0)/P(>theta)."""
    from decimal import Decimal

    import market_service.microstructure as fm
    cap = CAPABILITIES["calc.forward.distribution"]
    scope = {"symbol": symbol.upper(), "venue": venue, "horizon_ms": horizon_ms}
    try:
        cap.validate_scope(symbol, venue)
        try:
            core = await _forward_core(
                store, symbol, venue, horizon_ms=horizon_ms,
                window_minutes=window_minutes, tick_size=tick_size,
                theta_ticks=theta_ticks, postgres=postgres)
        except UnsupportedHorizonError as uhex:
            return _horizon_refusal(cap.name, scope, uhex)
        except ValueError as vex:
            return None, capability_log_entry(cap.name, scope, "ok",
                detail={"status": "refused", "reason": f"no forward fit: {vex}"})
        fit, x, calibration = core["fit"], core["x"], core["calibration"]
        try:
            out = fm.predict_distribution(
                fit, x, theta_ticks=core["theta"], calibration=calibration)
        except ValueError as vex:
            return None, capability_log_entry(cap.name, scope, "ok",
                detail={"status": "refused", "reason": str(vex), "fit_id": fit.fit_id})
        return out, capability_log_entry(cap.name, scope, "ok",
            detail={"fit_id": fit.fit_id, "horizon_ms": horizon_ms})
    except CapabilityDenied as exc:
        return None, capability_log_entry(cap.name, scope, "denied", detail=str(exc))
    except Exception as exc:
        return None, capability_log_entry(cap.name, scope, "error", detail=f"{type(exc).__name__}: {exc}")


@_with_replay_cutoff
async def dispatch_calc_forward_scenario(
    store: RedisRuntimeStore, symbol: str, venue: str, *, horizon_ms: int = 5_000,
    targets: list[Any] | None = None, invalidations: list[Any] | None = None,
    window_minutes: int = 30, tick_size: str | None = None,
    postgres: Any | None = None,
) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    """Tool: calc.forward.scenario — horizon-native P(T)/P(S) with bands."""
    from decimal import Decimal

    import market_service.microstructure as fm
    cap = CAPABILITIES["calc.forward.scenario"]
    scope = {"symbol": symbol.upper(), "venue": venue, "horizon_ms": horizon_ms}
    try:
        cap.validate_scope(symbol, venue)
        try:
            core = await _forward_core(
                store, symbol, venue, horizon_ms=horizon_ms,
                window_minutes=window_minutes, tick_size=tick_size,
                postgres=postgres)
        except UnsupportedHorizonError as uhex:
            return _horizon_refusal(cap.name, scope, uhex)
        except ValueError as vex:
            return None, capability_log_entry(cap.name, scope, "ok",
                detail={"status": "refused", "reason": f"no distribution: {vex}"})
        fit, x = core["fit"], core["x"]
        try:
            dist = fm.predict_distribution(fit, x, calibration=core["calibration"])
        except ValueError as vex:
            return None, capability_log_entry(cap.name, scope, "ok",
                detail={"status": "refused", "reason": str(vex), "fit_id": fit.fit_id})
        windowed = core["windowed"]
        if core["active_gap"] or not windowed or windowed[-1].source_quality != "exact_feed":
            return None, capability_log_entry(cap.name, scope, "ok",
                detail={"status": "refused",
                        "reason": "latest_quote_unusable_or_capture_gap"})
        from market_service.microstructure.microprice import mid
        spot_raw = mid(windowed[-1].current)
        try:
            out = fm.evaluate_forward_scenario(fit, x, spot_price=Decimal(str(spot_raw)),
                targets=[Decimal(str(t)) for t in (targets or [])],
                invalidations=[Decimal(str(s)) for s in (invalidations or [])],
                tick_size=Decimal(str(core["tick_size"])),
                calibration=dist.get("calibration"))
        except ValueError as vex:
            return None, capability_log_entry(cap.name, scope, "ok",
                detail={"status": "refused", "reason": str(vex), "fit_id": fit.fit_id})
        out = {**out, "anchor_ts_ms": windowed[-1].current.exchange_ts_ms,
               "anchor_source": "microstructure_mid"}
        return out, capability_log_entry(cap.name, scope, "ok",
            detail={"fit_id": fit.fit_id, "horizon_ms": horizon_ms})
    except CapabilityDenied as exc:
        return None, capability_log_entry(cap.name, scope, "denied", detail=str(exc))
    except Exception as exc:
        return None, capability_log_entry(cap.name, scope, "error", detail=f"{type(exc).__name__}: {exc}")


@_with_replay_cutoff
async def dispatch_calc_forward_forecast(
    store: RedisRuntimeStore, symbol: str, venue: str, *,
    horizon_ms: int = 5_000, window_minutes: int = 30,
    tick_size: str | None = None, postgres: Any | None = None,
) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    """Canonical deterministic forward ForecastResult composition."""
    from decimal import Decimal
    import market_service.microstructure as fm
    cap = CAPABILITIES["calc.forward.forecast"]
    scope = {"symbol": symbol.upper(), "venue": venue,
             "horizon_ms": horizon_ms, "window_minutes": window_minutes}
    try:
        cap.validate_scope(symbol, venue)
        tick_size = _frozen_tick(symbol, venue, tick_size)
        replay = await _forward_replay(
            store, symbol, venue, window_minutes=window_minutes, tick_size=tick_size,
            postgres=postgres)
        windowed, vectors, _mids, pairs, join_log = replay.inputs
        if not windowed or not vectors:
            return None, capability_log_entry(
                cap.name, scope, "ok",
                detail={"status": "refused", "reason": "no forward observation window"},
            )
        fit, fit_native, horizon_regime = _fit_for_horizon_cached(
            replay, pairs, symbol, venue, horizon_ms)
        x = vectors[-1]
        # Calibration scores in-window labels: measured at the source
        # horizon, consumed beside the bridged fit.
        calibration = _calibration_cached(replay, fit_native, pairs, None)
        distribution: dict[str, Any] | None = None
        if fit.status in ("validated", "provisional"):
            try:
                distribution = fm.predict_distribution(
                    fit, x, calibration=calibration)
            except ValueError as vex:
                distribution = {
                    "status": "refused", "reason": str(vex),
                    "probability_status": "refused",
                }
        legacy_result: dict[str, Any] | None = None
        try:
            evidence_dict, _ = await _tool_fit_beta(
                store, symbol, venue,
                {"interval_seconds": 10, "window_minutes": window_minutes,
                 "tick_size": tick_size}, postgres=postgres)
            if isinstance(evidence_dict, dict):
                price_fit = _price_fit_from_dict(
                    evidence_dict.get("price_impact_fit") or {})
                depth_fit_dict = evidence_dict.get("depth_scaling_fit")
                depth_fit = (_depth_fit_from_dict(depth_fit_dict)
                             if isinstance(depth_fit_dict, dict) else None)
                if price_fit is not None and "ofi_10s" in x.fields:
                    legacy_result = fm.derive_price_delta(
                        price_fit, ofi=Decimal(x.fields["ofi_10s"]),
                        tick_size=Decimal(str(tick_size)), depth_fit=depth_fit,
                        average_depth=(Decimal(x.fields["ad_10s"])
                                      if "ad_10s" in x.fields else price_fit.mean_ad),
                    )
        except (ValueError, TypeError, ArithmeticError):
            legacy_result = None
        result = fm.assemble_forecast_result(
            symbol=symbol, venue=venue, generated_at_ms=windowed[-1].current.exchange_ts_ms,
            x=x, fit=fit, distribution=distribution, calibration=calibration,
            legacy_result=legacy_result,
        ).to_dict()
        result["diagnostics"]["forward_join"] = join_log
        result["horizon_regime"] = horizon_regime
        return result, capability_log_entry(
            cap.name, scope, "ok",
            detail={"status": result.get("validation_state"),
                    "fit_status": fit.status,
                    "horizon_regime": horizon_regime,
                    "probability_status": result.get("multivariate", {}).get("probability_status")
                    if isinstance(result.get("multivariate"), dict) else "unavailable"},
        )
    except UnsupportedHorizonError as uhex:
        return _horizon_refusal(cap.name, scope, uhex)
    except CapabilityDenied as exc:
        return None, capability_log_entry(cap.name, scope, "denied", detail=str(exc))
    except Exception as exc:
        return None, capability_log_entry(
            cap.name, scope, "error", detail=f"{type(exc).__name__}: {exc}",
        )
