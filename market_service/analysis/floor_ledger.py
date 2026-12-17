"""Floor ledger — the cross-cycle magnet/keystone record.

Pure builder for one floor row plus its comparison against the previous row.
The classification thresholds mirror the retired shell formatter exactly so a
reader sees the same labels after the authority moved upstream.

Null discipline: with no prior row the mechanical class is ``None`` and the
label reads ``UNKNOWN`` — never an implied "stable".
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Iterable

CAPITULATION_DELTA = -0.30
ROTATION_UP_CONFIRMED = 0.50
ROTATION_UP_WARN = 0.30
STALE_PRIOR_MINUTES = 90.0
TRAIL_ROWS = 15


def _num(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    try:
        return float(str(value).strip())
    except (TypeError, ValueError):
        return None


def _utc(ms: Any) -> str | None:
    number = _num(ms)
    if not number:
        return None
    return datetime.fromtimestamp(number / 1000, tz=timezone.utc).strftime(
        "%Y-%m-%d %H:%M:%SZ")


def mechanical_class(delta: float | None) -> str | None:
    """Classify the magnet move against the prior row."""
    if delta is None:
        return None
    if delta < CAPITULATION_DELTA:
        return "A.CAPITULATION"
    if delta > ROTATION_UP_CONFIRMED:
        return "B.ROTATION_UP_CONFIRMED"
    if delta > ROTATION_UP_WARN:
        return "B.ROTATION_UP_WARN"
    return "C.STABLE"


def build_floor_entry(
    *,
    captured_at_ms: int | None,
    symbol: str,
    top1: float | None,
    window_qty: float | None = None,
    mid_fut: float | None = None,
    mid_spot: float | None = None,
    prior_top1: float | None = None,
    prior_captured_at_ms: int | None = None,
    keystone_fut: float | None = None,
    prior_keystone_fut: float | None = None,
    keystone_spot: float | None = None,
    prior_keystone_spot: float | None = None,
    trail_prices: Iterable[float] = (),
    cluster_count: int | None = None,
) -> dict[str, Any]:
    """One floor row: the magnet state and its delta against the prior row."""
    top1 = _num(top1)
    prior_top1 = _num(prior_top1)
    delta = (top1 - prior_top1) if (top1 is not None and prior_top1 is not None) else None
    mechanical = mechanical_class(delta)

    trail_values: list[float] = []
    for price in trail_prices:
        value = _num(price)
        if value is not None:
            trail_values.append(round(value, 2))
    trail = sorted(set(trail_values))
    label_suppressed = len(trail) > 2

    kf, pkf = _num(keystone_fut), _num(prior_keystone_fut)
    fut_delta = (kf - pkf) if (kf is not None and pkf is not None) else None
    ks, pks = _num(keystone_spot), _num(prior_keystone_spot)
    spot_delta = (ks - pks) if (ks is not None and pks is not None) else None

    effective = mechanical or "UNKNOWN"
    if label_suppressed:
        effective += " magnet (label suppressed, churn)"
    if fut_delta is not None and fut_delta > 0:
        effective += f" / KEYSTONE ROTATION UP +{fut_delta:.2f}"
    elif fut_delta is not None and fut_delta < 0:
        effective += f" / KEYSTONE ROTATION DOWN {fut_delta:.2f}"

    captured = _num(captured_at_ms)
    prior_captured = _num(prior_captured_at_ms)
    prior_age_min = (
        (captured - prior_captured) / 60_000.0
        if (captured is not None and prior_captured is not None) else None
    )

    return {
        "captured_at_ms": int(captured) if captured is not None else None,
        "ts": _utc(captured_at_ms),
        "symbol": symbol,
        "top1": top1,
        "window_qty": _num(window_qty),
        "mid": _num(mid_fut),
        "mid_spot": _num(mid_spot),
        "prior_top1": prior_top1,
        "delta_vs_prior": delta,
        "mechanical_cls": mechanical,
        "effective_label": effective,
        "label_suppressed": label_suppressed,
        "distinct_top1_15": len(trail),
        "clusters": cluster_count,
        "keystone_fut_delta": fut_delta,
        "keystone_spot_delta": spot_delta,
        "prior_age_min": prior_age_min,
        "stale_prior_exception": (
            bool(prior_age_min > STALE_PRIOR_MINUTES) if prior_age_min is not None else None
        ),
    }
