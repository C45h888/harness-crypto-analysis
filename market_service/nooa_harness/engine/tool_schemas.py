"""Tool output schemas — declared per-tool output structures for the LLM layer.

Semantic authority: WHAT THE LLM CAN EXPECT FROM EACH TOOL. Every dispatch
function produces a raw dict; this module declares the expected schema as a
compact JSON-like string that gets injected into the system prompt so the
model knows exactly what fields to cite. Each schema also has a corresponding
``wrap_tool_result`` function that normalises raw results into a uniform
``ToolResult`` envelope with null fields explicitly named.

The split:
  - ``TOOL_OUTPUT_SCHEMAS`` — per-tool schema descriptions injected into
    the prompt (``kb.py`` reads them).
  - ``wrap_result(tool_name, raw)`` — wrap a raw dict into a ``ToolResult``
    with ``{tool, status, reason, data, null_fields}``.
  - ``extract_phase_summary(results, phase)`` — pull key fields per P1/P2/P3/P5
    from wrapped results for structured summary blocks.

Every schema is a single-line string so the prompt doesn't bloat. Null
discipline: ``null_fields`` is an array of field paths that are ``None``,
so the LLM never has to guess whether a missing key means "not computed"
or "zero".
"""

from __future__ import annotations

from typing import Any

# ---------------------------------------------------------------------------
# Tool output schemas — compact one-liners for prompt injection
# ---------------------------------------------------------------------------
# Each entry maps a tool name to a human-readable schema string. The LLM
# reads these as "what keys exist and what types they are". Decimal values
# appear as strings in the raw JSON but represent numeric measurements —
# the schema notes the semantic type.

TOOL_OUTPUT_SCHEMAS: dict[str, str] = {
    # ---- ns.read (the agent's only state read) ----
    "ns.read": (
        "{namespace: str, symbol: str, venue: str, key: str, "
        "source: str(redis-live), as_of_ms: int, status: str(ok), "
        "age_ms: int|null, data: <verbatim pared doc, or array for streams>} — "
        "one configured namespace per call; absent key returns null with the "
        "probed key named in the audit log (never an invented value)"
    ),
    # ---- micro package (capture / tape / fit) ----
    "micro.replay": (
        "{events: int, intervals: int, dropped: int, "
        "interval_ms: int, agreement: bool}"
    ),
    "micro.fit_beta": (
        "{price_impact_fit: {beta: str|null, se: str|null, r2: str|null, "
        "n_observations: int, status: str(validated|provisional|insufficient)}, "
        "depth_scaling_fit: {c: str|null, lambda: str|null, status: str|null}, "
        "coverage: {events_in_window: int, n_intervals: int, ...}}"
    ),

    # ---- calc-base package (split OFI/AD + OLS + derived ΔP + scenario) ----
    "calc.ofi.intervals": (
        "array[{start_ts_ms: int, end_ts_ms: int, ofi: str(decimal), "
        "event_count: int, quality: str}] — OFI-only, AD excluded"
    ),
    "calc.depth.average": (
        "{window_minutes: int, n_intervals: int, "
        "ad_per_interval: array[str(decimal)|null], mean_ad: str(decimal)|null, "
        "depth_estimator: str}"
    ),
    "calc.observation.build": (
        "array[{intervals: array[{ofi: str, delta_ticks: str, "
        "average_depth: str|null}], excluded: int}]"
    ),
    "calc.fit.price_impact": (
        "{beta: str(decimal), se: str(decimal), t_stat: str(decimal), "
        "r2: str(decimal), n: int, f_stat: str(decimal)|null, "
        "status: str(validated|provisional|insufficient)}"
    ),
    "calc.fit.depth_scaling": (
        "{c: str(decimal)|null, lambda: str(decimal)|null, "
        "r2: str(decimal)|null, n_blocks: int, status: str}"
    ),
    "calc.price.delta": (
        "{route_a_direct: {delta_ticks: str(decimal), band_lo: str(decimal), "
        "band_hi: str(decimal)}|null, "
        "route_b_depth_scaled: {delta_ticks: str, c: str, lambda: str}|null, "
        "ofi_used: str(decimal)} — null when fit gate not validated"
    ),
    "calc.derived_diagnostic": (
        "alias for calc.price.delta — same shape"
    ),
    "calc.scenario.evaluate": (
        "{target_price: str, horizon: str, direction: str(up|down), "
        "required_ofi: str(decimal), required_ofi_range: "
        "[str(decimal),str(decimal)]|null, exceedance: str(decimal), "
        "exceedance_range: [str,str]|null, fit_status: str, "
        "n_windows_usable: int|null, r2: str(decimal)|null, "
        "n_windows_checked: int, tape_tested: bool, "
        "finder_verdict: str, route_b: {...}|null}"
    ),

    # ---- calc-forward package (horizon-native stack) ----
    "calc.forward.forecast": (
        "{horizon_ms: int, generated_at_ms: int, validation_state: str, "
        "multivariate: {fit_id: str, expected_ticks: str, interval_lo_95: str|null, "
        "interval_hi_95: str|null, p_positive: str|null, probability_reason: str|null, "
        "calibration: {status: str, reason: str|null}}, "
        "diagnostics: {oos_r2: str|null, baseline_oos_r2: str|null, ...}}"
    ),
    "calc.feature.build": (
        "{vector_version: str, fields: dict[str, str], schema_hash: str, "
        "x_values: {ofi: str, average_depth: str|null, spread_bps: str|null, "
        "dmu: str|null, obi: str|null, skew: str|null, cvd: str|null}}"
    ),
    "calc.forward.join": (
        "{n_pairs: int (all observation rows, including rows missing a horizon label), "
        "exclusion_log: {excluded_total: int, excluded_<horizon_ms>: int, ...}, sample: array[{...}]}"
    ),
    "calc.forward.fit": (
        "{horizon_ms: int, fit_id: str, betas: {feature: str}, n_obs: int, n_oos: int, "
        "status: str(validated|provisional|insufficient), oos_r2: str|null, "
        "baseline_oos_r2: str|null, oos_skill: str|null}"
    ),
    "calc.forward.distribution": (
        "{horizon_ms: int, fit_id: str, expected_ticks: str, interval_lo_95: str|null, "
        "interval_hi_95: str|null, p_positive: str|null, p_above_theta: str|null, "
        "probability_status: str, probability_reason: str|null, calibration: {status: str, reason: str|null}}"
    ),
    "calc.forward.scenario": (
        "{horizon_ms: int, targets: array[{T: str, p_ge: str|null, "
        "p_lo: str, p_hi: str}], invalidations: array[{S: str, "
        "p_le: str|null}], agreement_vs_legacy: str, fit_id: str}"
    ),
    "calc.hypothesis.test": (
        "{hypothesis_id: str, effect: str(decimal), se: str(decimal), "
        "ci_95_lo: str(decimal), ci_95_hi: str(decimal), "
        "p_value: str(decimal), n: int, test_split: str(train|oos), "
        "m_tests: int, multiplicity_adj: str|null, "
        "status: str(ok|insufficient|refused)}"
    ),

    # ---- typed events ----
    "calc.events.absorption": (
        "{events: array[{ts_ms: int, side: str, replenish_count: int, price_response_ticks: str, ...}], "
        "log: {...}, replay_agreement: {agreement: bool}, "
        "comparison?: {status: str(observed|not_tested), horizon_ms: int, eligible_impulses: int, "
        "continuation_like: int, absorption_like: int, mixed_or_neither: int, reason: str}}"
    ),
    "calc.events.walls": (
        "{events: array[{...}], log: {...}, "
        "replay_agreement: {agreement: bool}}"
    ),

    # ---- decay + discipline ----
    "calc.decay.report": (
        "{horizons: array[{horizon_ms: int, oos_skill: str|null, "
        "n_train: int, regime: str, finalized: bool}], "
        "nulls: array[str]}"
    ),
    "calc.discipline.audit": (
        "{locks: {leakage: bool, time_order: bool, horizon: bool, "
        "regime: bool, baseline: bool, cost: bool, calibration: bool, "
        "multiplicity: bool, pins: bool}, "
        "go: bool, memo: str}"
    ),

    # ---- memory (agent-owned; never evidence) ----
    "memory.remember": (
        "{stored: bool, kind: str, memory_id: str|null, segment: str|null, "
        "reason: str|null} — the agent's OWN segment memory"
    ),
    "memory.recall": (
        "array[{id: str, kind: str, content: str, importance: float, "
        "tags: array[str], created_at: str}] — the agent's OWN segment"
    ),
    "memory.forget": "{forgotten: bool, memory_id: str|null, reason: str|null}",
    "memory.stats": "{configured: bool, counts: {kind: int}}",
}

# ---------------------------------------------------------------------------
# ToolResult envelope — uniform wrapper every tool result passes through
# ---------------------------------------------------------------------------

def wrap_tool_result(
    tool_name: str,
    raw: Any,
    status: str = "ok",
    reason: str | None = None,
) -> dict[str, Any]:
    """Wrap a raw tool output into the uniform ``ToolResult`` envelope.

    The envelope gives the LLM a consistent structure to parse regardless
    of the tool:
      - ``tool`` — the canonical tool name
      - ``status`` — one of ok, refused, denied, error
      - ``reason`` — refusal/denial/error message (null when ok)
      - ``data`` — the tool's actual output (dict, list, or null)
      - ``null_fields`` — explicitly named field paths that are None

    ``null_fields`` is computed by recursively scanning ``data`` for None
    values. This lets the LLM distinguish "field not computed" (explicitly
    listed) from "field absent from schema" (which shouldn't happen with
    the declared schemas).
    """
    null_fields = _find_nulls(raw) if isinstance(raw, dict) else []
    return {
        "tool": tool_name,
        "status": status,
        "reason": reason,
        "data": raw,
        "null_fields": null_fields,
    }


def _find_nulls(obj: dict[str, Any], prefix: str = "") -> list[str]:
    """Recursively find all None values in a nested dict, returning path strings."""
    nulls: list[str] = []
    for key, value in obj.items():
        path = f"{prefix}.{key}" if prefix else key
        if value is None:
            nulls.append(path)
        elif isinstance(value, dict):
            nulls.extend(_find_nulls(value, path))
        elif isinstance(value, list):
            for i, item in enumerate(value):
                if isinstance(item, dict):
                    nulls.extend(_find_nulls(item, f"{path}[{i}]"))
    return nulls


# ---------------------------------------------------------------------------
# Tool argument contracts — what the agent may PASS to each tool
# ---------------------------------------------------------------------------
# Single source for arg domains. Rendered into the system prompt beside the
# output schemas: before this existed the model saw result shapes only and
# had to guess arg values (it guessed a 4h horizon the fit layer could not
# evaluate, twice, and learned nothing from the refusal). Domains are
# DERIVED at render time from the deterministic base — never restated as
# prose that can drift.

TOOL_ARG_CONTRACTS: dict[str, str] = {
    "calc.forward.join": "{window_minutes: 15|30|60}",
    "calc.price.delta": "{window_minutes: 15|30|60, interval_seconds: 10|15|30, ofi: str(decimal)|null}",
    "calc.forward.forecast": (
        "{horizon_ms: int, window_minutes: 15|30|60}"
    ),
    "calc.forward.fit": "{horizon_ms: int, window_minutes: 15|30|60}",
    "calc.forward.distribution": (
        "{horizon_ms: int, theta_ticks: str(decimal)|null, window_minutes: 15|30|60}"
    ),
    "calc.forward.scenario": (
        "{horizon_ms: int, targets: [str(decimal)], invalidations: [str(decimal)], "
        "window_minutes: 15|30|60}"
    ),
    "calc.hypothesis.test": (
        "{hypothesis_id: str (ENGINE-SUPPLIED when omitted), horizon_ms: int, "
        "m_tests: int>=1, window_minutes: 15|30|60} — fixed positive-mean test at mean X, "
        "not a test of arbitrary propositions"
    ),
    "calc.ofi.intervals": (
        "{interval_ms: int (10000 default)|interval_seconds: 10|15|30, window_minutes: 15|30|60}"
    ),
    "calc.depth.average": "{window_minutes: 15|30|60}",
    "calc.events.absorption": "{window_minutes: 15|30|60, horizon_ms?: int (host-bound for quote-response comparison)}",
    "calc.events.walls": "{window_minutes: 15|30|60}",
    "calc.decay.report": "{window_minutes: 15|30|60}",
    "calc.discipline.audit": (
        "{window_minutes: 15|30|60, cost_statement: str|null}"
    ),
    "ns.read": (
        "{namespace: str (configured family, e.g. micro.evidence|micro.events|"
        "micro.ofi|micro.status|derivatives.latest|substrate.<name>|analysis.<name>|"
        "inference.latest), symbol: str, venue: str, count: int<=200 (streams), "
        "newest_first: bool} — streams return newest-first arrays"
    ),
    "memory.remember": (
        "{kind: observation|hypothesis|note, content: str, importance: float, "
        "tags: array[str], evidence_refs: array[str], title: str|null}"
    ),
    "memory.recall": "{kind: str|null, query: str|null, limit: int <= 32}",
    "memory.forget": "{memory_id: str}",
    "memory.stats": "{}",
}


def tool_arg_block() -> str:
    """Render the argument contracts + the horizon domain (derived)."""
    from market_service.microstructure.horizon_bridge import (
        LONG_HORIZONS_MS,
        NATIVE_HORIZONS_MS,
    )

    native = ", ".join(str(h) for h in NATIVE_HORIZONS_MS)
    long_h = ", ".join(str(h) for h in LONG_HORIZONS_MS)
    lines = [
        "TOOL ARGUMENT CONTRACTS (pass EXACTLY these keys; values outside a "
        "domain are refused with the supported set — re-call with a supported "
        "value, never the same one):",
        f"  horizon_ms domain: native {{{native}}} ms fit directly; long "
        f"{{{long_h}}} ms are answered through the LONG-HORIZON BRIDGE "
        "(native fit projected to H: sigma scaled sqrt(H/h0), drift carried, "
        "skill decayed — stated, not proven, and the fit reports "
        "status=provisional / extrapolated). Any other horizon_ms is refused "
        "with supported_horizons_ms listed.",
    ]
    for tool_name in sorted(TOOL_ARG_CONTRACTS):
        lines.append(f"  {tool_name}: {TOOL_ARG_CONTRACTS[tool_name]}")
    return "\n".join(lines)


def tool_schema_block() -> str:
    """Render the tool schemas block for injection into the system prompt.

    Returns a compact string listing each tool and its output schema,
    plus a note about the ToolResult envelope.
    """
    lines = [
        "TOOL OUTPUT SCHEMAS (every tool returns a ToolResult envelope; "
        "cite fields from the ``data`` key; ``null_fields`` names what "
        "was not computed):",
    ]
    for tool_name in sorted(TOOL_OUTPUT_SCHEMAS):
        schema = TOOL_OUTPUT_SCHEMAS[tool_name]
        lines.append(f"  {tool_name}: {schema}")
    lines.append(
        "ToolResult envelope: ``{tool: str, status: str(ok|refused|denied|error), "
        "reason: str|null, data: <per-tool schema>, null_fields: array[str]}``. "
        "A ``status`` of ``refused`` means the tool declined deterministically "
        "(cite the reason); ``denied`` means the tool was out of scope or "
        "unauthorized; ``error`` means an exception occurred. Every numeric "
        "value you cite must name the exact path from ``data``."
    )
    return "\n".join(lines) + "\n\n" + tool_arg_block()

# ---------------------------------------------------------------------------
# Phase-level summary extraction
# ---------------------------------------------------------------------------
# These functions pull the key fields from wrapped tool results that each
# phase cares about, producing a compact summary block the prompt can show
# alongside the raw JSON.

def _ns_data(results: dict[str, Any], namespace: str) -> Any:
    """Unwrap one ns.read result (namespace-keyed, `ns.read` fallback)."""
    entry = results.get(namespace)
    if entry is None and namespace != "ns.read":
        entry = results.get("ns.read")
        if isinstance(entry, dict) and entry.get("namespace") != namespace:
            entry = None
    if isinstance(entry, dict):
        data = entry.get("data", entry)
        return data
    return entry


def extract_p1_summary(results: dict[str, Any]) -> list[str]:
    """Extract P1-significant fields: OFI value, quality, intervals count."""
    lines: list[str] = []
    ofi = results.get("calc.ofi.intervals")
    if ofi and isinstance(ofi, dict) and ofi.get("data"):
        data = ofi["data"]
        if isinstance(data, list) and data:
            n = len(data)
            qualities = set(d.get("quality") for d in data if isinstance(d, dict))
            qual_str = ",".join(sorted(q for q in qualities if q)) if qualities else "?"
            lines.append(f"OFI: {n} intervals, quality=[{qual_str}]")
    cap = _ns_data(results, "micro.status")
    if isinstance(cap, dict):
        lines.append(f"capture: state={cap.get('state')}, gaps={cap.get('sequence_gaps')}")
    intervals = _ns_data(results, "micro.ofi")
    if isinstance(intervals, list) and intervals:
        lines.append(f"ns micro.ofi: {len(intervals)} rows")
    return lines


def extract_p2_summary(results: dict[str, Any]) -> list[str]:
    """Extract P2-significant fields: mean AD, depth scaling, fit status."""
    lines: list[str] = []
    ad = results.get("calc.depth.average")
    if ad and isinstance(ad, dict) and ad.get("data"):
        d = ad["data"]
        lines.append(f"AD: mean={d.get('mean_ad')}, n={d.get('n_intervals')}")
    pif = results.get("calc.fit.price_impact")
    if pif and isinstance(pif, dict) and pif.get("data"):
        d = pif["data"]
        lines.append(f"ΔP~OFI: beta={d.get('beta')}, r2={d.get('r2')}, status={d.get('status')}")
    dsf = results.get("calc.fit.depth_scaling")
    if dsf and isinstance(dsf, dict) and dsf.get("data"):
        d = dsf["data"]
        lines.append(f"depth: c={d.get('c')}, λ={d.get('lambda')}, status={d.get('status')}")
    return lines


def extract_p3_summary(results: dict[str, Any]) -> list[str]:
    """Extract P3-significant fields: worker freshness via ns.read namespaces."""
    lines: list[str] = []
    for key, entry in results.items():
        if not isinstance(key, str):
            continue
        if not (key.startswith("substrate.") or key.startswith("analysis.")):
            continue
        data = entry.get("data", entry) if isinstance(entry, dict) else entry
        if not isinstance(data, dict):
            continue
        avail = data.get("available", True)
        age = entry.get("age_ms", "?") if isinstance(entry, dict) else "?"
        lines.append(f"  {key}: {'✓' if avail else '✗'}, age={age}ms")
    deriv = _ns_data(results, "derivatives.latest")
    if isinstance(deriv, dict):
        lines.append(f"derivatives: observed_at_ms={deriv.get('observed_at_ms')}")
    return lines


def extract_p5_summary(results: dict[str, Any]) -> list[str]:
    """Extract P5-significant fields: ΔP, scenario verdict, hypothesis test."""
    lines: list[str] = []
    delta = results.get("calc.price.delta") or results.get("calc.derived_diagnostic")
    if delta and isinstance(delta, dict) and delta.get("data"):
        d = delta["data"]
        rA = d.get("route_a_direct") if isinstance(d, dict) else None
        if rA:
            lines.append(f"ΔP: {rA.get('delta_ticks')}t "
                         f"band=[{rA.get('band_lo')}, {rA.get('band_hi')}]")
    fore = results.get("calc.forward.forecast")
    if fore and isinstance(fore, dict) and fore.get("data"):
        d = fore["data"]
        ft = d.get("forward_target", {})
        lines.append(f"forward: Y({ft.get('horizon_ms')}ms)={ft.get('y_pred')}")
    scen = results.get("calc.scenario.evaluate")
    if scen and isinstance(scen, dict) and scen.get("data"):
        d = scen["data"]
        lines.append(f"scenario: target={d.get('target_price')}, "
                     f"exceedance={d.get('exceedance')}, "
                     f"verdict={d.get('finder_verdict')}")
    ht = results.get("calc.hypothesis.test")
    if ht and isinstance(ht, dict) and ht.get("data"):
        d = ht["data"]
        lines.append(f"test: H0={d.get('hypothesis_id')}, "
                     f"p={d.get('p_value')}, status={d.get('status')}")
    return lines


def build_phase_summary_block(results: dict[str, Any]) -> str:
    """Build a compact per-phase summary block from wrapped tool results.

    The output is a short section like::

        PHASE SUMMARIES:
          P1: OFI 180 intervals (estimated), capture=running
          P2: mean AD=2.1M, ΔP~OFI beta=0.042(r2=0.31), c=0.5(provisional)
          P3: tape ✓ age=12s, density ✓ age=45s, ...
          P5: ΔP=-1.2t band=[-3.1,+0.7], scenario exceedance=0.42

    This block is appended to the prompt AFTER the raw PASS RESULTS section
    so the model sees both the full detail and the curated summary.
    """
    p1 = extract_p1_summary(results)
    p2 = extract_p2_summary(results)
    p3 = extract_p3_summary(results)
    p5 = extract_p5_summary(results)
    sections = []
    if p1:
        sections.append("P1: " + "; ".join(p1))
    if p2:
        sections.append("P2: " + "; ".join(p2))
    if p3:
        sections.append("P3:\n" + "\n".join(p3))
    if p5:
        sections.append("P5: " + "; ".join(p5))
    if not sections:
        return ""
    return "PHASE SUMMARIES (key fields extracted from tool outputs):\n" + "\n".join(sections) + "\n\n"


def build_data_check_block(accumulated: dict[str, Any]) -> str:
    """Deterministic DATA CHECKS for the refined stage (pure, never raises).

    Core-computed reads over the accumulated payloads — the model checks
    THESE values before its next call instead of guessing readiness:
    base means / n_pairs exit gate, fit status / r2 / n, distribution
    presence, and the legal-next list derived from
    ``chain.TOOL_PRECONDITIONS``. Rendered on reasoning follow-ups only.
    Empty when nothing has accumulated yet.
    """
    try:
        from .core.chain import base_summary as _base_summary
        from .core.chain import check_tool_preconditions as _check
        from .core.chain import (
            DECAY_TOOL as _DECAY,
            DELTA_TOOL as _DELTA,
            DISTRIBUTION_TOOL as _DIST,
            FIT_TOOL as _FIT,
            FORECAST_TOOL as _FORECAST,
            JOIN_TOOL as _JOIN,
            FORWARD_SCENARIO_TOOL as _SCEN,
            HYPOTHESIS_TOOL as _HYP,
        )
    except Exception:
        return ""
    try:
        def _data(value: Any) -> Any:
            if isinstance(value, dict) and "tool" in value and "data" in value:
                return value.get("data")
            return value
        base = _base_summary(accumulated)
        fit_data = _data(accumulated.get(_FIT))
        fit_status = fit_data.get("status") if isinstance(fit_data, dict) else None
        fit_r2: Any = None
        fit_n: Any = None
        if isinstance(fit_data, dict):
            fit_r2 = fit_data.get("oos_r2")
            fit_n = fit_data.get("n_obs")
        dist_present = _data(accumulated.get(_DIST)) is not None
        delta_present = _data(accumulated.get(_DELTA)) is not None
        if not accumulated:
            return ""
        lines = [
            "DATA CHECKS (deterministic reads — check these before your next call; "
            "PROOF = your 2b tool calls this cycle, DIGEST = receipt status only, "
            "never proof):",
            f"  base: mean_ofi={base.get('mean_ofi')} mean_ad={base.get('mean_ad')} "
            f"n_pairs={base.get('n_pairs')} qualities={base.get('qualities') or []} "
            f"exit_gate={'OPEN' if base.get('base_complete') else 'CLOSED (earn join.n_pairs>0 first)'}",
            f"  fit: status={fit_status} oos_r2={fit_r2} n_obs={fit_n}",
            f"  distribution: {'present' if dist_present else 'absent'}; "
            f"delta: {'present' if delta_present else 'absent'}",
        ]
        legal: list[str] = []
        for tool in (_JOIN, _FIT, _DIST, _DELTA, _DECAY, _FORECAST, _SCEN, _HYP):
            try:
                ok, _ = _check(tool, accumulated)
            except Exception:
                ok = False
            if ok:
                legal.append(tool)
        lines.append(
            f"  legal next (preconditions met): {', '.join(legal) or 'none — earn the base/fit first'}"
        )
        if fit_status == "insufficient":
            lines.append(
                "  fit insufficient → reform window_minutes (wider) and re-call "
                "calc.forward.fit; do NOT advance to distribution/delta"
            )
        # Digest-fallback line (failure substrate, bounded once): shown only
        # after a failed 2b forecast call — a reform aim, never proof.
        try:
            _fb = accumulated.get("forecast.digest_fallback")
            if isinstance(_fb, dict):
                lines.append(
                    f"  DIGEST FALLBACK (failed-call aim only, not proof): "
                    f"forecast Y={_fb.get('y_pred')} "
                    f"state={_fb.get('validation_state')} — re-call "
                    "calc.forward.forecast with different args to earn proof"
                )
        except Exception:
            pass
        return "\n".join(lines) + "\n\n"
    except Exception:
        return ""


__all__ = [
    "TOOL_OUTPUT_SCHEMAS",
    "TOOL_ARG_CONTRACTS",
    "wrap_tool_result",
    "tool_schema_block",
    "tool_arg_block",
    "build_data_check_block",
    "extract_p1_summary",
    "extract_p2_summary",
    "extract_p3_summary",
    "extract_p5_summary",
    "build_phase_summary_block",
]