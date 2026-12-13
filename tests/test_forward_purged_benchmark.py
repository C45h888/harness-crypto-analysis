"""Fixed-tape Route C purge regression, not an estimate of live skill."""

from __future__ import annotations

from decimal import Decimal, localcontext

import pytest

import market_service.microstructure as fm


SYMBOL = "BTCUSDT"
VENUE = "spot"
TICK = Decimal("0.01")
START_MS = 1_735_689_600_000
HORIZON_MS = 5_000
FEATURES = ("ofi_10s", "ad_10s")


def _quote_tape() -> list[fm.OrderBookEvent]:
    quotes = []
    mid = Decimal("65000.00")
    for i in range(127):
        mid += ((17 * i * i + 5 * i) % 9 - 4) * TICK
        half_spread = (1 + (13 * i % 4)) * TICK
        ts_ms = START_MS + 1_000 * i + 37 * (i % 11)
        quotes.append(fm.BestQuoteState(
            symbol=SYMBOL, venue=VENUE, update_id=i + 1,
            exchange_ts_ms=ts_ms, received_ts_ms=ts_ms + i % 7,
            bid_price=mid - half_spread, ask_price=mid + half_spread,
            bid_qty=Decimal(1 + (19 * i * i % 71)) / 100,
            ask_qty=Decimal(1 + (37 * i + 7 * i * i) % 97) / 100,
        ))
    return [fm.OrderBookEvent(prev, curr, fm.event_contribution(prev, curr))
            for prev, curr in zip(quotes, quotes[1:])]


def _reference_metrics(
    train: list[fm.ForwardObservation],
    oos: list[fm.ForwardObservation],
    *,
    ofi_only: bool = False,
) -> tuple[Decimal, Decimal, Decimal]:
    """Closed-form centered regression for the two features (or OFI alone)."""
    def row(pair: fm.ForwardObservation) -> tuple[Decimal, Decimal, Decimal]:
        label = pair.y_ticks[HORIZON_MS]
        assert label is not None
        return Decimal(pair.x.fields[FEATURES[0]]), Decimal(pair.x.fields[FEATURES[1]]), Decimal(label)

    with localcontext() as ctx:
        ctx.prec = 40
        rows = [row(pair) for pair in train]
        x_mean, depth_mean, y_mean = (sum(col) / len(rows) for col in zip(*rows))
        x, depth, y = zip(*[(x - x_mean, d - depth_mean, y - y_mean) for x, d, y in rows])

        def dot(a, b):
            return sum(u * v for u, v in zip(a, b))

        xx, xy = dot(x, x), dot(x, y)
        if ofi_only:
            beta_x, beta_depth = xy / xx, Decimal(0)
        else:
            dd, xd, dy = dot(depth, depth), dot(x, depth), dot(depth, y)
            det = xx * dd - xd * xd
            beta_x, beta_depth = (xy * dd - xd * dy) / det, (xx * dy - xy * xd) / det
        errors, centered_y = [], []
        for pair in oos:
            ofi, ad, actual = row(pair)
            prediction = y_mean + beta_x * (ofi - x_mean) + beta_depth * (ad - depth_mean)
            errors.append(actual - prediction)
            centered_y.append(actual - y_mean)
        sse = dot(errors, errors)
        return (1 - sse / dot(centered_y, centered_y),
                sum(map(abs, errors)) / len(errors), (sse / len(errors)).sqrt())


def test_route_c_purges_cross_cutoff_labels_on_a_fixed_oos_fold():
    events = _quote_tape()
    _, mids, pairs, _ = fm.replay_forward_window(
        events, symbol=SYMBOL, venue=VENUE, tick_size=TICK,
        window_start_ms=events[0].current.exchange_ts_ms,
        window_end_ms=events[-1].current.exchange_ts_ms,
    )
    labeled = [pair for pair in pairs if pair.y_ticks[HORIZON_MS] is not None]
    assert len(labeled) == 121
    historical_train, oos = labeled[:84], labeled[84:]
    purged_train, crossing = historical_train[:79], historical_train[79:]
    cutoff = START_MS + 85_296
    assert oos[0].x.ts_ms == cutoff

    # Independently scan the tape to pin the actual first matching quote, not t+h.
    stamps = [ts for ts, _ in mids]
    for pair in labeled:
        actual_ts = next(ts for ts in stamps if ts >= pair.x.ts_ms + HORIZON_MS)
        assert pair.resolved_target_ts_ms[HORIZON_MS] == actual_ts
    assert all(pair.resolved_target_ts_ms[HORIZON_MS] < cutoff for pair in purged_train)
    assert all(pair.resolved_target_ts_ms[HORIZON_MS] >= cutoff for pair in crossing)
    assert crossing[0].x.ts_ms + HORIZON_MS < cutoff
    assert crossing[0].resolved_target_ts_ms[HORIZON_MS] == cutoff

    fit, _ = fm.fit_forward_ols(
        pairs, symbol=SYMBOL, venue=VENUE, horizon_ms=HORIZON_MS, feature_keys=list(FEATURES),
    )
    assert fit.oos_cutoff_ts_ms == cutoff
    assert fit.oos_cut == len(historical_train)
    assert fit.n_train == len(purged_train)
    assert fit.n_train_purged == len(crossing)
    assert fit.n_train_unresolved == 0
    assert fit.n_oos == len(oos)
    assert fit.n_obs == len(labeled)
    assert fit.split_method == "time-ordered-70/30-purged-by-label-end-v1"

    # The historical control differs only in train-label admission. Both model
    # variants and both OFI comparators score the same holdout; no score direction is assumed.
    purged = _reference_metrics(purged_train, oos)
    historical = _reference_metrics(historical_train, oos)
    purged_ofi = _reference_metrics(purged_train, oos, ofi_only=True)[:2]
    historical_ofi = _reference_metrics(historical_train, oos, ofi_only=True)[:2]
    assert purged != pytest.approx(historical)  # The tape distinguishes the two policies.
    assert purged_ofi != pytest.approx(historical_ofi)
    for actual, expected in zip((fit.oos_r2, fit.oos_mae, fit.oos_rmse), purged):
        assert actual is not None
        assert Decimal(actual) == pytest.approx(expected)
    for actual, expected in zip((fit.baseline_oos_r2, fit.baseline_oos_mae), purged_ofi):
        assert actual is not None
        assert Decimal(actual) == pytest.approx(expected)
