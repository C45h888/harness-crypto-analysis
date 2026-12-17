"""Tool router — single entry point for the narration loop (extracted verbatim)."""
from __future__ import annotations

from typing import Any

from market_service.runtime.scope import CANONICAL_VENUE

from ..capability import CAPABILITIES, CapabilityDenied, capability_log_entry
from .history_adapter import _tool_fit_beta
from .registry import TOOL_NAMES, _normalize_tool_name
from .replay_adapter import _forward_replay_inputs  # noqa: F401 (shared core)
from .tick_guard import _resolved_tick_for_dispatch
from .tools_evidence import (
    dispatch_calc_decay_report,
    dispatch_calc_discipline_audit,
    dispatch_calc_events,
    dispatch_calc_hypothesis_test,
)
from .tools_forward import (
    dispatch_calc_feature_build,
    dispatch_calc_forward_distribution,
    dispatch_calc_forward_fit,
    dispatch_calc_forward_forecast,
    dispatch_calc_forward_join,
    dispatch_calc_forward_scenario,
)
from .tools_legacy import (
    dispatch_calc_ad_average,
    dispatch_calc_derived_diagnostic,
    dispatch_calc_fit_depth_scaling,
    dispatch_calc_fit_price_impact,
    dispatch_calc_observation_build,
    dispatch_calc_ofi_intervals,
    dispatch_calc_scenario_evaluate,
)
from .tools_market import (
    dispatch_assemble_evidence,
    dispatch_memory_remember,
    dispatch_memory_recall,
    dispatch_memory_forget,
    dispatch_memory_stats,
    dispatch_ns_read,
    dispatch_replay,
)

async def execute_tool(
    store: RedisRuntimeStore, name: str, args: dict[str, Any],
    *, postgres: Any | None = None, memory: Any | None = None,
    settings: Any | None = None,
    session_id: str | None = None, segment: str | None = None,
    venue: str | None = None,
) -> tuple[Any, dict[str, Any]]:
    """Execute one tool call by public name with scope validation + audit.

    This is the single entry point the narration loop uses for the LLM's
    ``tool_calls``. Unknown tool names and out-of-scope dispatches return a
    structured ``denied`` result — never an exception to the caller.

    Injected dependencies (two-plane boundary pass, 2026-09-04):
    - ``store``    — the engine's own Redis connection (shared, never rebuilt)
    - ``postgres`` — the engine's durable store, for fit tools' prior cycles
    - ``memory``   — the engine's MemoryNode, for the agent memory.* tools
    - ``settings`` — the operator Settings (tolerated by every tool).
    - ``venue``    — the ENGINE's venue, threaded from the cycle. Tool calls
      never carry a venue (the model is not asked for one), so this was
      previously defaulted to the literal ``"spot"`` — which silently routed
      EVERY dispatch to the legacy venue while capture wrote ``futures``, and
      returned zero OFI intervals with no error anywhere.
    """
    canonical = _normalize_tool_name(name)
    if canonical is None:
        attempted = {
            "name": name,
            "arg_keys": sorted(args.keys()) if isinstance(args, dict) else None,
        }
        return None, capability_log_entry(
            "tool.unknown", {"name": name}, "denied",
            detail={"attempted": attempted, "allowed": sorted(TOOL_NAMES)},
        )
    name = canonical
    symbol = str(args.get("symbol", "")).upper()
    # Identity precedence: explicit arg > the engine's cycle venue > the
    # Settings scope > the canonical venue. The last resort is CANONICAL_VENUE
    # (futures — the venue capture writes), never the legacy "spot" literal
    # that silently routed every dispatch to a venue with no data.
    resolved_venue = args.get("venue") or venue
    if not resolved_venue and settings is not None:
        resolved_venue = getattr(settings, "venue", None)
    venue = str(resolved_venue or CANONICAL_VENUE).strip().lower()
    # Liveness gate (Plane A): refuse symbols nothing captures — one check
    # for every tool, so a phantom can never reach a dispatch. Live set =
    # Redis control key when the store can answer, else the injected
    # Settings, else skip (the wake/inference-runner guards own that path).
    # Structured denial, never an exception to the caller.
    _active: tuple[str, ...] | None = None
    if store is not None:
        try:
            _control = await store.read("poller.active", ids={})
        except Exception:  # noqa: BLE001 — best-effort liveness
            _control = None
        if _control:
            _active = tuple(_control)
    if _active is None and settings is not None:
        _syms = tuple(getattr(settings, "symbols", ()) or ())
        if _syms:
            _active = _syms
    if _active and symbol and symbol not in {s.upper() for s in _active}:
        return None, capability_log_entry(
            name, {"symbol": symbol, "venue": venue}, "denied",
            detail={
                "reason": "symbol_not_captured",
                "symbol": symbol,
                "active_symbols": list(_active),
            },
        )
    if name == "ns.read":
        try:
            _count = args.get("count")
            _count = int(_count) if _count is not None else None
        except (TypeError, ValueError):
            return None, capability_log_entry(
                name, {"symbol": symbol, "venue": venue}, "denied",
                detail="count must be an integer",
            )
        return await dispatch_ns_read(
            store, symbol, namespace=str(args.get("namespace") or ""),
            venue=venue, count=_count,
            newest_first=bool(args.get("newest_first", True)), postgres=postgres,
        )
    if name == "micro.replay":
        payloads = list(args.get("event_payloads") or [])
        return dispatch_replay(
            payloads, symbol=symbol, venue=venue,
            interval_ms=int(args.get("interval_ms") or 10_000),
        )
    if name == "micro.fit_beta":
        return await _tool_fit_beta(store, symbol, venue, args, postgres=postgres)
    if name == "calc.ofi.intervals":
        try:
            if "interval_seconds" in args:
                seconds = args["interval_seconds"]
                if isinstance(seconds, bool) or seconds not in (10, 15, 30):
                    raise ValueError("interval_seconds outside [10, 15, 30]")
                interval_ms = int(seconds) * 1_000
            else:
                interval_ms = args.get("interval_ms", 10_000)
                if isinstance(interval_ms, bool) or not isinstance(interval_ms, int) \
                        or not 0 < interval_ms <= 3_600_000:
                    raise ValueError("interval_ms must be an integer in (0, 3600000]")
        except (TypeError, ValueError) as exc:
            return None, capability_log_entry(
                "tool.denied-arguments:calc.ofi.intervals",
                {"symbol": symbol, "venue": venue}, "denied", detail=str(exc),
            )
        return await dispatch_calc_ofi_intervals(
            store, symbol, venue, interval_ms=interval_ms,
            window_minutes=int(args.get("window_minutes") or 30), postgres=postgres,
        )
    if name == "calc.depth.average":
        return await dispatch_calc_ad_average(store, symbol, venue, window_minutes=int(args.get("window_minutes") or 30), postgres=postgres)
    if name == "calc.observation.build":
        return await dispatch_calc_observation_build(store, symbol, venue, interval_seconds=int(args.get("interval_seconds") or 10), window_minutes=int(args.get("window_minutes") or 30), postgres=postgres)
    if name == "calc.fit.price_impact":
        return await dispatch_calc_fit_price_impact(store, symbol, venue, interval_seconds=int(args.get("interval_seconds") or 10), window_minutes=int(args.get("window_minutes") or 30), postgres=postgres)
    if name == "calc.fit.depth_scaling":
        return await dispatch_calc_fit_depth_scaling(store, symbol, venue, postgres=postgres)
    if name in ("calc.derived_diagnostic", "calc.price.delta"):
        return await dispatch_calc_derived_diagnostic(
            store, symbol, venue,
            interval_seconds=int(args.get("interval_seconds") or 10),
            window_minutes=int(args.get("window_minutes") or 30),
            ofi=args.get("ofi"), postgres=postgres,
        )
    if name == "calc.scenario.evaluate":
        return await dispatch_calc_scenario_evaluate(
            store, symbol, venue,
            target_price=args.get("target_price"),
            horizon=str(args.get("horizon") or "1h"),
            interval_seconds=int(args.get("interval_seconds") or 10),
            window_minutes=int(args.get("window_minutes") or 30),
            tick_size=_resolved_tick_for_dispatch(symbol, venue, args),
            postgres=postgres,
        )
    if name == "calc.feature.build":
        return await dispatch_calc_feature_build(
            store, symbol, venue, window_minutes=int(args.get("window_minutes") or 30), postgres=postgres)
    if name == "calc.forward.join":
        return await dispatch_calc_forward_join(
            store, symbol, venue, window_minutes=int(args.get("window_minutes") or 30),
            tick_size=_resolved_tick_for_dispatch(symbol, venue, args), postgres=postgres)
    if name == "calc.forward.fit":
        return await dispatch_calc_forward_fit(
            store, symbol, venue, window_minutes=int(args.get("window_minutes") or 30),
            horizon_ms=int(args.get("horizon_ms") or 5000),
            tick_size=_resolved_tick_for_dispatch(symbol, venue, args), postgres=postgres)
    if name == "calc.forward.distribution":
        theta = args.get("theta_ticks")
        return await dispatch_calc_forward_distribution(
            store, symbol, venue, horizon_ms=int(args.get("horizon_ms") or 5000),
            theta_ticks=theta, window_minutes=int(args.get("window_minutes") or 30),
            tick_size=_resolved_tick_for_dispatch(symbol, venue, args), postgres=postgres)
    if name == "calc.forward.scenario":
        return await dispatch_calc_forward_scenario(
            store, symbol, venue, horizon_ms=int(args.get("horizon_ms") or 5000),
            targets=list(args.get("targets") or []), invalidations=list(args.get("invalidations") or []),
            window_minutes=int(args.get("window_minutes") or 30),
            tick_size=_resolved_tick_for_dispatch(symbol, venue, args), postgres=postgres)
    if name == "calc.forward.forecast":
        return await dispatch_calc_forward_forecast(
            store, symbol, venue, horizon_ms=int(args.get("horizon_ms") or 5000),
            window_minutes=int(args.get("window_minutes") or 30),
            tick_size=_resolved_tick_for_dispatch(symbol, venue, args), postgres=postgres)
    if name == "calc.hypothesis.test":
        return await dispatch_calc_hypothesis_test(
            store, symbol, venue, hypothesis_id=str(args.get("hypothesis_id") or ""),
            horizon_ms=int(args.get("horizon_ms") or 5000),
            m_tests=int(args.get("m_tests") or 1),
            window_minutes=int(args.get("window_minutes") or 30),
            h0=(str(args["h0"]) if args.get("h0") else None),
            h1=(str(args["h1"]) if args.get("h1") else None),
            tick_size=_resolved_tick_for_dispatch(symbol, venue, args), postgres=postgres)
    if name in ("calc.events.absorption", "calc.events.walls"):
        kind = "absorption" if name.endswith("absorption") else "walls"
        comparison = ({"horizon_ms": args["horizon_ms"]}
                      if kind == "absorption" and "horizon_ms" in args else {})
        return await dispatch_calc_events(
            store, symbol, venue, kind=kind, window_minutes=int(args.get("window_minutes") or 30),
            postgres=postgres, **comparison)
    if name == "calc.decay.report":
        return await dispatch_calc_decay_report(
            store, symbol, venue, window_minutes=int(args.get("window_minutes") or 30),
            tick_size=_resolved_tick_for_dispatch(symbol, venue, args), postgres=postgres)
    if name == "calc.discipline.audit":
        return await dispatch_calc_discipline_audit(
            store, symbol, venue, window_minutes=int(args.get("window_minutes") or 30),
            tick_size=_resolved_tick_for_dispatch(symbol, venue, args),
            cost_statement=args.get("cost_statement"), postgres=postgres)
    if name == "memory.remember":
        return await dispatch_memory_remember(
            symbol, venue, args=args, memory=memory,
            session_id=session_id, segment=segment,
        )
    if name == "memory.recall":
        return await dispatch_memory_recall(
            symbol, venue, args=args, memory=memory,
            session_id=session_id, segment=segment,
        )
    if name == "memory.forget":
        return await dispatch_memory_forget(
            symbol, venue, args=args, memory=memory,
            session_id=session_id, segment=segment,
        )
    if name == "memory.stats":
        return await dispatch_memory_stats(
            symbol, venue, args=args, memory=memory,
            session_id=session_id, segment=segment,
        )
    return None, capability_log_entry(
        "tool.unrouted", {"name": name}, "denied", detail="no dispatch path",
    )
