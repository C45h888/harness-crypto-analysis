"""Point-in-time OOS provenance across joins, calibration, audit, and output."""

from dataclasses import replace
from decimal import Decimal

import market_service.microstructure as fm
from market_service.microstructure.discipline import discipline_audit
from market_service.microstructure.fitting_route_c import verified_oos_pairs
from market_service.microstructure.horizon_bridge import bridge_forward_fit
from market_service.runtime.horizons import LONG_HORIZON_ORDER
from tests.test_forward_purged_benchmark import FEATURES, HORIZON_MS as H, SYMBOL, TICK, VENUE, _quote_tape
from tests.test_trackd_d6_d11 import _fit_pairs, _vec


def _frozen_pairs():
    events = _quote_tape()
    return fm.replay_forward_window(
        events, symbol=SYMBOL, venue=VENUE, tick_size=TICK,
        window_start_ms=events[0].current.exchange_ts_ms,
        window_end_ms=events[-1].current.exchange_ts_ms,
    )[2]


def _fit(pairs):
    return fm.fit_forward_ols(pairs, symbol=SYMBOL, venue=VENUE, horizon_ms=H, feature_keys=list(FEATURES))[0]


def test_quote_in_a_gap_after_the_nominal_horizon_cannot_resolve_label():
    x = _vec(10_000)
    mids = [(x.ts_ms, Decimal(100)), (x.ts_ms + H + 900, Decimal(101))]
    (pair,), _ = fm.build_forward_observations([x], mids, tick_size=TICK, venue=VENUE)
    assert pair.resolved_target_ts_ms[H] == x.ts_ms + H + 900
    assert fm.ForwardObservation.from_dict(pair.to_dict()) == pair
    (blocked,), _ = fm.build_forward_observations(
        [x], mids, tick_size=TICK, venue=VENUE,
        quality_spans=[{"start_ts_ms": x.ts_ms + H + 100, "end_ts_ms": x.ts_ms + H + 500,
                        "quality": "capture_gap"}],
    )
    assert blocked.excluded[H] == "capture_gap"
    assert H not in blocked.resolved_target_ts_ms and blocked.y_ticks[H] is None
    (no_anchor,), _ = fm.build_forward_observations([x], mids[-1:], tick_size=TICK, venue=VENUE)
    assert no_anchor.excluded[H] == "missing_anchor_quote"


def test_changing_a_purged_label_cannot_change_oos_predictions_or_baseline():
    pairs = _frozen_pairs()
    fit = _fit(pairs)
    train_edge = fit.oos_cut - fit.n_train_purged
    edge = pairs[train_edge]
    assert edge.x.ts_ms + H < fit.oos_cutoff_ts_ms == edge.resolved_target_ts_ms[H]
    changed = list(pairs)
    changed[train_edge] = replace(edge, y_ticks={**edge.y_ticks, H: "73"})
    updated = _fit(changed[::-1])
    assert (updated.oos_betas, updated.oos_r2, updated.baseline_oos_r2, updated.comparator) == (
        fit.oos_betas, fit.oos_r2, fit.baseline_oos_r2, fit.comparator,
    )
    assert updated.betas != fit.betas and updated.fit_id != fit.fit_id
    original_holdout = verified_oos_pairs(fit, pairs)
    assert verified_oos_pairs(updated, changed) == original_holdout
    assert verified_oos_pairs(fit, pairs[::-1]) == original_holdout
    assert fm.calibration_report(fit, pairs[::-1])["n"] == fit.n_oos
    assert fm.calibration_report(fit, changed)["reason"] == "purged_oos_population_unverified"
    assert fm.ForwardFit.from_dict(fit.to_dict()) == fit


def test_tied_first_oos_timestamp_keeps_tape_order_but_never_leaks_into_train():
    rows = [p for p in _frozen_pairs() if p.y_ticks[H] is not None]
    cut = len(rows) * 7 // 10
    cutoff = rows[cut].x.ts_ms
    rows[cut - 1] = replace(rows[cut - 1], x=replace(rows[cut - 1].x, ts_ms=cutoff),
                            resolved_target_ts_ms=rows[cut].resolved_target_ts_ms)
    fit = _fit(rows)
    assert fit.oos_cutoff_ts_ms == cutoff
    assert fit.n_train + fit.n_train_purged == fit.oos_cut
    assert all(p.x.ts_ms < cutoff for p in rows[:fit.n_train])
    assert verified_oos_pairs(fit, rows) == rows[cut:]
    rows[cut - 1], rows[cut] = rows[cut], rows[cut - 1]
    swapped = _fit(rows)
    assert swapped.oos_betas == fit.oos_betas
    assert verified_oos_pairs(swapped, rows) == rows[cut:]
    assert swapped.fit_id != fit.fit_id


def test_legacy_labels_can_fit_a_point_but_cannot_produce_verified_oos():
    pairs = _frozen_pairs()
    legacy = []
    for p in pairs:
        payload = p.to_dict()
        del payload["resolved_target_ts_ms"]
        legacy.append(fm.ForwardObservation.from_dict(payload))
    fit = _fit(legacy)
    assert fit.estimation_status == "fitted"
    assert fit.n_train == fit.n_oos == 0
    assert fit.n_train_unresolved == fit.oos_cut
    assert fit.n_oos_unresolved == fit.n_obs - fit.oos_cut
    assert fit.oos_r2 is None and fit.baseline_oos_r2 is None
    assert fm.calibration_report(fit, legacy)["reason"] == "purged_oos_population_unverified"
    assert not discipline_audit(forward_pairs=legacy, fits={H: fit})["checks"]["leakage"]["pass"]


def test_bad_and_unresolved_rows_cannot_change_calibration_membership_silently():
    rows = [p for p in _frozen_pairs() if p.y_ticks[H] is not None]
    rows[0] = replace(rows[0], y_ticks={**rows[0].y_ticks, H: "NaN"})
    rows[1] = replace(rows[1], resolved_target_ts_ms={H: rows[1].x.ts_ms + H - 1})
    rows[-1] = replace(rows[-1], resolved_target_ts_ms={})
    fit = _fit(rows)
    assert fit.n_obs == len(rows) - 1 and fit.n_excluded == 1
    assert fit.n_train_unresolved == 1 and fit.n_oos_unresolved == 1
    assert verified_oos_pairs(fit, rows) == rows[1 + fit.oos_cut:-1]
    assert fm.calibration_report(fit, rows)["n"] == fit.n_oos
    changed_receipt = replace(fit, oos_cut=fit.n_train)
    assert fm.calibration_report(changed_receipt, rows)["reason"] == "purged_oos_population_unverified"


def test_probability_scope_and_composition_do_not_promote_another_fits_calibration():
    fit, pairs, _ = _fit_pairs()
    # Unit fixture: isolate calibration receipt binding from validation rules.
    fit = replace(fit, status="validated", validation_status="validated")
    assert fit.validation_status == "validated"
    x = _vec(10_000)
    # Simulate a reliability pass; this test checks receipt binding, not reliability.
    calibration = {**fm.calibration_report(fit, pairs), "status": "passed"}
    dist = fm.predict_distribution(fit, x, calibration=calibration)
    assert dist["p_positive"] is not None
    mismatched = {**calibration, "fit_id": "another-fit"}
    refused = fm.predict_distribution(fit, x, calibration=mismatched)
    assert refused["probability_reason"] == "calibration_scope_mismatch"
    assert refused["expected_ticks"] == dist["expected_ticks"]
    assert refused["p_positive"] is None
    assert fm.predict_distribution(fit, x, calibration=calibration, theta_ticks=Decimal(1))[
        "p_above_theta"] is None
    forecast = fm.assemble_forecast_result(symbol=SYMBOL, venue=VENUE, generated_at_ms=x.ts_ms,
                                           x=x, fit=fit, distribution=refused, calibration=mismatched).to_dict()
    assert forecast["multivariate"]["probability_status"] == "refused"
    assert forecast["diagnostics"]["n_train_purged"] == fit.n_train_purged

    bridge = bridge_forward_fit(fit, LONG_HORIZON_ORDER[0])
    assert bridge.oos_r2 is None and bridge.n_oos == 0
    assert bridge.bridge["source_oos"]["oos_cutoff_ts_ms"] == fit.oos_cutoff_ts_ms
    projection = fm.predict_distribution(bridge, x, calibration=calibration)
    assert projection["calibration_scope"] == "source_horizon_only"
    assert projection["p_positive"] is None
    assert projection["probability_reason"] == "long_horizon_calibration_not_tested"
    assert not discipline_audit(forward_pairs=pairs, fits={bridge.horizon_ms: bridge})["checks"]["time_order"]["pass"]
