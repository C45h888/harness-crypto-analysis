"""Canonical scalar evidence selected for the reasoning and answer surfaces.

A missing value is not a zero, an unavailable probability is not a missing
point estimate, and a fit or tape timestamp is part of the evidence's lineage.
"""
from __future__ import annotations

import re
from typing import Any

from market_service.runtime.horizons import NATIVE_HORIZONS_MS

from .predicates import resolve_basis_path, unwrap_tool_data

ABSORPTION_TOOL = "calc.events.absorption"
OOS_RECEIPT_FIELDS = (
    "split_method", "oos_cutoff_ts_ms", "n_train", "n_oos", "n_train_purged",
    "n_train_unresolved", "n_oos_unresolved",
)
FIXED_TEST_H0 = "E[ΔP | X at the sample mean] ≤ 0"
FIXED_TEST_H1 = "E[ΔP | X at the sample mean] > 0"

_DISTRIBUTION_FIELDS = (
    "fit_id", "horizon_ms", "expected_ticks", "interval_lo_95", "interval_hi_95",
    "probability_status", "probability_reason", "calibration.status", "calibration.reason",
    "p_positive", "p_above_theta", "calibration_scope", "calibration.horizon_ms",
)
_COMPARISON_FIELDS = (
    "status", "horizon_ms", "eligible_impulses", "continuation_like", "absorption_like",
    "mixed_or_neither", "excluded_impulses", "reason",
)


def requests_flow_comparison(task: str | None) -> bool:
    text = task or ""
    return (re.search(r"\b(?:continuation|continuing|follow[- ]through)\b", text, re.I) is not None
            and re.search(r"\b(?:absorption|absorbed)\b", text, re.I) is not None)


def comparison_horizon(plan: dict[str, Any] | None) -> int:
    """Use the default for an omitted horizon, never for a refused one."""
    plan = plan or {}
    if plan.get("horizon_regime") == "unsupported":
        return 0  # not a native horizon; the comparison returns not_tested
    return plan.get("forecast_horizon_ms") or NATIVE_HORIZONS_MS["5s"]


def comparison_status(task: str | None, accumulated: dict[str, Any], *,
                      horizon_ms: int | None = None,
                      refusals: dict[str, Any] | None = None) -> dict[str, Any]:
    """Expose only a current-run comparison at the asked (or default) horizon."""
    if not requests_flow_comparison(task):
        return {}
    horizon = horizon_ms if horizon_ms is not None else NATIVE_HORIZONS_MS["5s"]
    if horizon == 0:
        return {"status": "not_tested", "horizon_ms": None,
                "reason": "the requested horizon could not be bound to the quote-response comparison"}
    payload = unwrap_tool_data(accumulated.get(ABSORPTION_TOOL))
    found = payload.get("comparison") if isinstance(payload, dict) else None
    if (isinstance(found, dict) and found.get("horizon_ms") == horizon
            and found.get("status") in ("observed", "not_tested")):
        return {k: found[k] for k in _COMPARISON_FIELDS if k in found}
    reason = (refusals or {}).get(ABSORPTION_TOOL)
    return {"status": "not_tested", "horizon_ms": horizon,
            "reason": str(reason)[:250] if reason else
            "no matched quote-response comparison was collected at the requested horizon"}


def evidence_rows(accumulated: dict[str, Any], *, refusals: dict[str, Any] | None = None,
                  horizon_ms: int | None = None) -> list[dict[str, Any]]:
    """Select bounded, exact current-run paths (no synthetic null citations)."""
    horizon = horizon_ms if horizon_ms is not None else NATIVE_HORIZONS_MS["5s"]
    fields = {
        "calc.forward.join": ("replay_cutoff_ts_ms", "coverage.first_event_ts_ms", "coverage.last_event_ts_ms", "n_pairs",
                              f"labeled_by_horizon.ms_{horizon}", f"exclusion_log.excluded_{horizon}",
                              "exclusion_log.excluded_total"),
        "calc.ofi.intervals": ("[0].ofi",),
        "calc.depth.average": ("mean_ad", "n_intervals"),
        ABSORPTION_TOOL: tuple(f"comparison.{key}" for key in _COMPARISON_FIELDS),
        "calc.forward.fit": ("fit_id", "status", "horizon_ms", "n_obs", "oos_r2",
                             "baseline_oos_r2", "oos_skill", *OOS_RECEIPT_FIELDS,
                             "bridge.source_horizon_ms", "bridge.source_oos.fit_id"),
        "calc.forward.distribution": _DISTRIBUTION_FIELDS,
        "calc.forward.forecast": ("validation_state", "generated_at_ms", "diagnostics.oos_r2",
                                  "diagnostics.baseline_oos_r2",
                                  *(f"diagnostics.{key}" for key in OOS_RECEIPT_FIELDS),
                                  *(f"multivariate.{key}" for key in _DISTRIBUTION_FIELDS)),
        "calc.price.delta": ("route_a_direct.delta_ticks", "route_a_direct.delta_quote", "status"),
        "calc.hypothesis.test": ("hypothesis_id", "status", "horizon_ms", "effect", "se", "p_value", "n"),
        "calc.discipline.audit": ("verdict", "checks.leakage.pass", "checks.leakage.detail"),
    }
    rows = []
    for tool, keys in fields.items():
        for key in keys:
            path = f"{tool} → {key}"
            _, resolved, value = resolve_basis_path(path, accumulated)
            if resolved is not None and isinstance(value, (int, float, str, bool)):
                rows.append({"path": path, "value": value})
    for tool, reason in (refusals or {}).items():
        if tool.startswith("calc.") and reason:
            rows.append({"path": f"{tool} → refusal", "value": str(reason)[:250]})
    return rows
