"""Legacy Route A/B plane — OFI/AD/OLS/scenario.evaluate (extracted verbatim from dispatch.py monolith)."""
from __future__ import annotations

from typing import Any

from ..capability import CAPABILITIES, CapabilityDenied, capability_log_entry
from .history_adapter import (
    _depth_fit_from_dict,
    _load_prior_block_fits,
    _price_fit_from_dict,
    _tool_fit_beta,
)
from .replay_adapter import _forward_replay, _with_replay_cutoff
from .registry import _bounded
from .tick_guard import _frozen_tick

@_with_replay_cutoff
async def dispatch_calc_ofi_intervals(
    store: RedisRuntimeStore, symbol: str, venue: str, *, interval_ms: int = 10_000, window_minutes: int = 30,
    postgres: Any | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Tool: calc.ofi.intervals — deterministic OFI per interval (no AD)."""
    import market_service.microstructure as fm
    cap = CAPABILITIES["calc.ofi_intervals"]
    scope = {"symbol": symbol.upper(), "venue": venue, "interval_ms": interval_ms, "window_minutes": window_minutes}
    try:
        cap.validate_scope(symbol, venue)
        replay = await _forward_replay(
            store, symbol, venue, window_minutes=window_minutes,
            tick_size=_frozen_tick(symbol, venue, None), postgres=postgres,
        )
        windowed = replay.inputs[0]
        intervals = fm.replay_intervals(
            windowed, interval_ms=interval_ms, degraded_spans=replay.spans,
        )
        # Return OFI-only projection (paper Cont OFI_k), AD stripped for split discipline
        projected = [{"start_ts_ms": i.start_ts_ms, "end_ts_ms": i.end_ts_ms, "ofi": str(i.ofi), "event_count": i.event_count, "quality": i.quality} for i in intervals]
        # Cover the largest documented window (60m) at the canonical 10s
        # cadence before applying the context bound. Aggregates are computed
        # before truncation; the list projection is bounded for prompts.
        return _bounded(projected, 400), capability_log_entry(cap.name, scope, "ok", detail={"intervals": len(intervals), "note": "AD excluded — use calc.depth.average separately"})
    except CapabilityDenied as exc:
        return [], capability_log_entry(cap.name, scope, "denied", detail=str(exc))
    except Exception as exc:
        return [], capability_log_entry(cap.name, scope, "error", detail=f"{type(exc).__name__}: {exc}")


@_with_replay_cutoff
async def dispatch_calc_ad_average(
    store: RedisRuntimeStore, symbol: str, venue: str, *, window_minutes: int = 30,
    postgres: Any | None = None,
) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    """Tool: calc.depth.average — AD per block, separate from OFI (paper AD_i)."""
    from decimal import Decimal

    import market_service.microstructure as fm
    cap = CAPABILITIES["calc.ad_average"]
    scope = {"symbol": symbol.upper(), "venue": venue, "window_minutes": window_minutes}
    try:
        cap.validate_scope(symbol, venue)
        replay = await _forward_replay(
            store, symbol, venue, window_minutes=window_minutes,
            tick_size=_frozen_tick(symbol, venue, None), postgres=postgres,
        )
        windowed = replay.inputs[0]
        intervals = fm.replay_intervals(
            windowed, interval_ms=10_000, degraded_spans=replay.spans,
        )
        # AD per block via DepthAverager semantics: mean (qB+qA)/2
        ads = [str(i.average_depth) if i.average_depth is not None else None for i in intervals]
        valid_ads = [a for a in ads if a is not None]
        mean_ad = str(sum(Decimal(a) for a in valid_ads) / len(valid_ads)) if valid_ads else None
        result = {"window_minutes": window_minutes, "n_intervals": len(intervals), "ad_per_interval": _bounded(ads, 200), "mean_ad": mean_ad, "depth_estimator": fm.DEPTH_ESTIMATOR, "note": "OFI excluded — use calc.ofi.intervals separately; ν·OFI heteroskedastic"}
        return result, capability_log_entry(cap.name, scope, "ok", detail={"mean_ad": mean_ad, "n": len(valid_ads)})
    except CapabilityDenied as exc:
        return None, capability_log_entry(cap.name, scope, "denied", detail=str(exc))
    except Exception as exc:
        return None, capability_log_entry(cap.name, scope, "error", detail=f"{type(exc).__name__}: {exc}")


@_with_replay_cutoff
async def dispatch_calc_observation_build(
    store: RedisRuntimeStore, symbol: str, venue: str, *, interval_seconds: int = 10, window_minutes: int = 30,
    postgres: Any | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Tool: calc.observation.build — join OFI+AD+ΔP → observations (ΔP ticks vs OFI)."""
    from decimal import Decimal

    import market_service.microstructure as fm
    cap = CAPABILITIES["calc.observation_build"]
    scope = {"symbol": symbol.upper(), "venue": venue, "interval_seconds": interval_seconds, "window_minutes": window_minutes}
    try:
        cap.validate_scope(symbol, venue)
        replay = await _forward_replay(
            store, symbol, venue, window_minutes=window_minutes,
            tick_size=_frozen_tick(symbol, venue, None), postgres=postgres,
        )
        windowed = replay.inputs[0]
        intervals = fm.replay_intervals(
            windowed, interval_ms=interval_seconds * 1000, degraded_spans=replay.spans,
        )
        from market_service.microstructure.tick import resolve_tick_size
        observations, excluded = fm.build_observations(intervals, tick_size=resolve_tick_size(symbol, venue))
        proj = [{"ofi": str(o.ofi), "delta_ticks": str(o.delta_ticks), "average_depth": str(o.average_depth) if o.average_depth else None, "quality": o.quality} for o in observations[:50]]
        return proj, capability_log_entry(cap.name, scope, "ok", detail={"n_observations": len(observations), "excluded": excluded, "note": "ΔP = α+β·OFI observations ready for calc.fit.price_impact"})
    except CapabilityDenied as exc:
        return [], capability_log_entry(cap.name, scope, "denied", detail=str(exc))
    except Exception as exc:
        return [], capability_log_entry(cap.name, scope, "error", detail=f"{type(exc).__name__}: {exc}")


@_with_replay_cutoff
async def dispatch_calc_fit_price_impact(
    store: RedisRuntimeStore, symbol: str, venue: str, *, interval_seconds: int = 10, window_minutes: int = 30,
    postgres: Any | None = None,
) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    """Tool: calc.fit.price_impact — OLS ΔP=α+β·OFI (HC0), takes split observations."""
    from decimal import Decimal

    import market_service.microstructure as fm
    cap = CAPABILITIES["calc.fit_price_impact"]
    scope = {"symbol": symbol.upper(), "venue": venue, "interval_seconds": interval_seconds}
    try:
        cap.validate_scope(symbol, venue)
        replay = await _forward_replay(
            store, symbol, venue, window_minutes=window_minutes,
            tick_size=_frozen_tick(symbol, venue, None), postgres=postgres,
        )
        windowed = replay.inputs[0]
        intervals = fm.replay_intervals(
            windowed, interval_ms=interval_seconds * 1000, degraded_spans=replay.spans,
        )
        from market_service.microstructure.tick import resolve_tick_size
        fit, _ = fm.fit_price_impact(intervals, symbol=symbol, venue=venue, tick_size=resolve_tick_size(symbol, venue), interval_seconds=interval_seconds)
        return fit.to_dict(), capability_log_entry(cap.name, scope, "ok", detail={"beta": str(fit.beta), "status": fit.status})
    except CapabilityDenied as exc:
        return None, capability_log_entry(cap.name, scope, "denied", detail=str(exc))
    except Exception as exc:
        return None, capability_log_entry(cap.name, scope, "error", detail=f"{type(exc).__name__}: {exc}")


@_with_replay_cutoff
async def dispatch_calc_fit_depth_scaling(
    store: RedisRuntimeStore, symbol: str, venue: str, *, interval_seconds: int = 10, window_minutes: int = 30,
    postgres: Any | None = None,
) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    """Tool: calc.fit.depth_scaling — lnβ = ln c − λ ln AD across blocks.

    A single window yields ONE β, so the log-log fit is unidentified from it.
    Blocks = prior block fits from the durable ledger (same source
    ``micro.fit_beta`` uses) + the current window's fit. Fewer than
    ``MIN_DEPTH_BLOCKS`` usable blocks returns status ``insufficient`` with
    null coefficients — never a fabricated value.
    """
    from decimal import Decimal

    import market_service.microstructure as fm
    cap = CAPABILITIES["calc.fit_depth_scaling"]
    scope = {"symbol": symbol.upper(), "venue": venue, "interval_seconds": interval_seconds}
    try:
        cap.validate_scope(symbol, venue)
        tick = Decimal(_frozen_tick(symbol, venue, None))
        replay = await _forward_replay(
            store, symbol, venue, window_minutes=window_minutes,
            tick_size=str(tick), postgres=postgres,
        )
        windowed = replay.inputs[0]
        intervals = fm.replay_intervals(
            windowed, interval_ms=interval_seconds * 1000, degraded_spans=replay.spans,
        )
        if not intervals:
            return None, capability_log_entry(
                cap.name, scope, "ok",
                detail={"status": "insufficient", "reason": "no intervals"},
            )
        fit, _ = fm.fit_price_impact(
            intervals, symbol=symbol, venue=venue, tick_size=tick,
            interval_seconds=interval_seconds,
        )
        prior = await _load_prior_block_fits(
            postgres, symbol, venue, interval_seconds=interval_seconds, store=store,
        )
        depth_fit = fm.fit_depth_scaling(
            [*prior, fit], symbol=symbol, venue=venue,
        )
        return depth_fit.to_dict(), capability_log_entry(
            cap.name, scope, "ok",
            detail={"status": depth_fit.status, "n_blocks": depth_fit.n_blocks,
                    "note": "derived, not prediction"},
        )
    except CapabilityDenied as exc:
        return None, capability_log_entry(cap.name, scope, "denied", detail=str(exc))
    except Exception as exc:
        return None, capability_log_entry(cap.name, scope, "error", detail=f"{type(exc).__name__}: {exc}")


@_with_replay_cutoff
async def dispatch_calc_derived_diagnostic(
    store: RedisRuntimeStore, symbol: str, venue: str,
    *, interval_seconds: int = 10, window_minutes: int = 30,
    ofi: Any | None = None, postgres: Any | None = None,
) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    """Tool: calc.price.delta (alias calc.derived_diagnostic) — NUMERIC derived ΔP.

    P5 derivation endpoint: an OFI scenario value (or the latest closed
    interval's OFI by default) is run through the FITTED models via
    ``fitting.derive_price_delta`` — route A direct plus route B
    depth-scaled when c/λ identify. Refuses (result None, never zero) on
    gate-failed fits, empty tapes, or unparseable inputs.
    """
    from decimal import Decimal

    import market_service.microstructure as fm
    from market_service.microstructure.tick import resolve_tick_size

    cap = CAPABILITIES["calc.derived_diagnostic"]
    scope = {"symbol": symbol.upper(), "venue": venue,
              "interval_seconds": interval_seconds,
              "window_minutes": window_minutes, "ofi": ofi}
    try:
        cap.validate_scope(symbol, venue)
        evidence_dict, _fit_log = await _tool_fit_beta(
            store, symbol, venue,
            {"interval_seconds": interval_seconds,
             "window_minutes": window_minutes,
             "tick_size": str(resolve_tick_size(symbol, venue))},
            postgres=postgres,
        )
        if not isinstance(evidence_dict, dict):
            return None, capability_log_entry(
                cap.name, scope, "ok",
                detail={"status": "refused", "reason": "no evidence window"},
            )
        price_fit = _price_fit_from_dict(evidence_dict.get("price_impact_fit") or {})
        if price_fit is None:
            return None, capability_log_entry(
                cap.name, scope, "ok",
                detail={"status": "refused", "reason": "unparseable price fit"},
            )
        dsf_dict = evidence_dict.get("depth_scaling_fit")
        depth_fit = (_depth_fit_from_dict(dsf_dict)
                     if isinstance(dsf_dict, dict) else None)
        if ofi is not None:
            try:
                ofi_dec = Decimal(str(ofi))
            except Exception:
                return None, capability_log_entry(
                    cap.name, scope, "ok",
                    detail={"status": "refused",
                            "reason": f"unparseable ofi scenario: {ofi!r}"},
                )
            ofi_source = "scenario_arg"
        else:
            replay = await _forward_replay(
                store, symbol, venue, window_minutes=window_minutes,
                tick_size=_frozen_tick(symbol, venue, None), postgres=postgres,
            )
            intervals = fm.replay_intervals(
                replay.inputs[0], interval_ms=interval_seconds * 1_000,
                degraded_spans=replay.spans,
            )
            exact = [interval for interval in intervals
                     if interval.quality == "exact_feed" and interval.event_count > 0]
            if not exact:
                return None, capability_log_entry(
                    cap.name, scope, "ok",
                    detail={"status": "refused",
                            "reason": "no closed intervals for default OFI"},
                )
            ofi_dec = exact[-1].ofi
            ofi_source = "latest_closed_exact_interval"
        tick_size = Decimal(str(evidence_dict.get("tick_size") or _frozen_tick(symbol, venue)))
        try:
            derived = fm.derive_price_delta(
                price_fit, ofi=ofi_dec, tick_size=tick_size,
                depth_fit=depth_fit, average_depth=price_fit.mean_ad,
            )
        except ValueError as vex:
            return None, capability_log_entry(
                cap.name, scope, "ok",
                detail={"status": "refused", "reason": str(vex),
                        "fit_id": price_fit.fit_id},
            )
        route_b = derived.get("route_b_depth_scaled") or {}
        result = {
            "formula": "ΔP_k = α_i + c·OFI_k/AD_i^λ + (ν_i·OFI_k + ε_k)",
            "ofi": str(ofi_dec),
            "ofi_source": ofi_source,
            **derived,
            "units": {"price_unit": "ticks", "tick_size": str(tick_size)},
            "heteroskedasticity": {
                "flag": derived.get("heteroskedasticity_flag"),
                "warning": ("ν·OFI term: error variance grows with |OFI| — "
                              "bands widen on large flow; diagnostic, never a point prediction"),
            },
            "status": "derived_ok",
        }
        route_a = derived.get("route_a_direct") or {}
        return result, capability_log_entry(
            cap.name, scope, "ok",
            detail={"status": "derived_ok",
                    "delta_ticks": route_a.get("delta_ticks"),
                    "route_b": route_b.get("status")},
        )
    except CapabilityDenied as exc:
        return None, capability_log_entry(cap.name, scope, "denied", detail=str(exc))
    except Exception as exc:
        return None, capability_log_entry(
            cap.name, scope, "error", detail=f"{type(exc).__name__}: {exc}",
        )


@_with_replay_cutoff
async def dispatch_calc_scenario_evaluate(
    store: RedisRuntimeStore, symbol: str, venue: str,
    *, target_price: Any | None = None, horizon: str = "1h",
    interval_seconds: int = 10, window_minutes: int = 30,
    tick_size: str | None = None, postgres: Any | None = None,
) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    """Tool: calc.scenario.evaluate — price-target scenario vs tape — NUMERIC.

    Interaction-plane endpoint: a target price plus a horizon (15m|1h|4h)
    is run through the FITTED models (`fitting.evaluate_scenario`) —
    required horizon flow vs the empirical rolling-sum OFI distribution at
    that horizon, direction-matched exceedance, SE-band range, route-B
    cross-check. The current price is resolved INSIDE the tool — collated
    snapshot (mark ?? last) first, then the TTL-bounded derivatives cache
    (funding.mark_price); never agent-supplied, never recomputed in-prompt.
    The winning source is recorded on ``price_source``. Refuses (result
    None, never zero) on gate-failed fits, β≈0, missing price, unparseable
    inputs, or thin tapes.
    """
    from decimal import Decimal, InvalidOperation

    import market_service.microstructure as fm
    cap = CAPABILITIES["calc.scenario.evaluate"]
    scope = {"symbol": symbol.upper(), "venue": venue,
              "interval_seconds": interval_seconds,
              "window_minutes": window_minutes, "target_price": target_price,
              "horizon": horizon}
    try:
        cap.validate_scope(symbol, venue)
        tick_size = _frozen_tick(symbol, venue, tick_size)
        try:
            target_dec = Decimal(str(target_price))
        except (InvalidOperation, ValueError, TypeError):
            return None, capability_log_entry(
                cap.name, scope, "ok",
                detail={"status": "refused",
                        "reason": f"unparseable target_price: {target_price!r}"},
            )
        if target_dec <= 0:
            return None, capability_log_entry(
                cap.name, scope, "ok",
                detail={"status": "refused", "reason": "target_price must be positive"},
            )
        evidence_dict, _fit_log = await _tool_fit_beta(
            store, symbol, venue,
            {"interval_seconds": interval_seconds,
             "window_minutes": window_minutes, "tick_size": tick_size},
            postgres=postgres,
        )
        if not isinstance(evidence_dict, dict):
            return None, capability_log_entry(
                cap.name, scope, "ok",
                detail={"status": "refused",
                        "reason": "no_intervals: no evidence window for the fitted models"},
            )
        price_fit = _price_fit_from_dict(evidence_dict.get("price_impact_fit") or {})
        if price_fit is None:
            return None, capability_log_entry(
                cap.name, scope, "ok",
                detail={"status": "refused", "reason": "unparseable price fit"},
            )
        dsf_dict = evidence_dict.get("depth_scaling_fit")
        depth_fit = (_depth_fit_from_dict(dsf_dict)
                     if isinstance(dsf_dict, dict) else None)
        if not target_dec.is_finite():
            return None, capability_log_entry(
                cap.name, scope, "ok",
                detail={"status": "refused", "reason": "target_price must be finite"},
            )
        replay = await _forward_replay(
            store, symbol, venue, window_minutes=window_minutes,
            tick_size=_frozen_tick(symbol, venue, tick_size), postgres=postgres,
        )
        windowed = replay.inputs[0]
        if not windowed:
            return None, capability_log_entry(
                cap.name, scope, "ok",
                detail={"status": "refused",
                        "reason": "no_intervals: no captured events in window"},
            )
        from market_service.microstructure.microprice import mid
        if replay.active_gap or windowed[-1].source_quality != "exact_feed":
            return None, capability_log_entry(
                cap.name, scope, "ok",
                detail={"status": "refused",
                        "reason": "latest_quote_unusable_or_capture_gap"},
            )
        current_dec = mid(windowed[-1].current)
        price_source = "microstructure_mid"
        intervals = fm.replay_intervals(
            windowed, interval_ms=interval_seconds * 1_000,
            degraded_spans=replay.spans,
        )
        tick_dec = Decimal(_frozen_tick(symbol, venue, tick_size))
        try:
            result = fm.evaluate_scenario(
                target_dec, current_dec, tick_dec, price_fit, intervals,
                interval_seconds=interval_seconds, horizon=horizon,
                depth_fit=depth_fit, average_depth=price_fit.mean_ad,
            )
        except ValueError as vex:
            return None, capability_log_entry(
                cap.name, scope, "ok",
                detail={"status": "refused", "reason": str(vex),
                        "fit_id": price_fit.fit_id},
            )
        result["price_source"] = price_source
        result["anchor_ts_ms"] = windowed[-1].current.exchange_ts_ms
        result["units"] = {"price_unit": "ticks", "tick_size": str(tick_dec)}
        result["status"] = "evaluated_ok"
        result["forecast_result"] = fm.assemble_forecast_result(
            symbol=symbol, venue=venue,
            generated_at_ms=windowed[-1].current.exchange_ts_ms,
            scenario=result,
        ).to_dict()
        return result, capability_log_entry(
            cap.name, scope, "ok",
            detail={"status": "evaluated_ok",
                    "direction": result["direction"],
                    "required_ofi": result["required_ofi"],
                    "exceedance": result["exceedance"],
                    "route_b": (result.get("route_b") or {}).get("status")},
        )
    except CapabilityDenied as exc:
        return None, capability_log_entry(cap.name, scope, "denied", detail=str(exc))
    except Exception as exc:
        return None, capability_log_entry(
            cap.name, scope, "error", detail=f"{type(exc).__name__}: {exc}",
        )
