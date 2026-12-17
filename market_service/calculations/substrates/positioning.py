"""Positioning substrate — open-interest wall + contract composition math.

Owns the pure OI-derived primitives: seller-wall cluster search
(``find_walls``), OI-weighted long/short contract splits, windowed OI
inflow/outflow, and implied dollar-per-contract. Lifted verbatim from
``market_service.analysis.oi`` (move-don't-rewrite); the analysis module
keeps a re-export shim so historical import paths resolve to these SAME
objects.

Pure math; never touches Binance, Redis, or another substrate.
"""

from __future__ import annotations


def find_walls(asks: list[list[float]], price: float, lo_dist: float, hi_dist: float,
               window: float = 0.05, top_n: int = 5) -> list[dict]:
    """Densest rolling ask-cluster centres within ``[price+lo_dist, price+hi_dist]``.

    A seller wall is a concentrated ask cluster above price. Returns the top-N
    clusters as ``{"price", "qty"}`` sorted by cluster quantity descending.

    Legacy source: oi_analysis.find_walls.
    """
    lo, hi = price + lo_dist, price + hi_dist
    seen: set[float] = set()
    clusters: list[dict] = []
    for p, _ in asks:
        p = float(p)
        if not (lo <= p <= hi):
            continue
        c = round(p, 4)
        if c in seen:
            continue
        seen.add(c)
        qty = sum(q for ap, q in asks if p - window / 2 <= float(ap) <= p + window / 2)
        clusters.append({"price": p, "qty": qty})
    clusters.sort(key=lambda c: c["qty"], reverse=True)
    return clusters[:top_n]


def oi_implied_value(rows: list[dict], last_n: int = 8) -> dict:
    """Implied dollar-per-contract from OI notional / OI contracts.

    Rising $/contract while OI is flat = longs adding at higher prices;
    falling while OI rises = shorts/leverage adding. Returns the series plus
    the percentage change over the window.
    """
    bars = rows[-last_n:] if rows else []
    implied = []
    for r in bars:
        oi = r.get("oi")
        oi_val = r.get("oi_value")
        per = (oi_val / oi) if oi and oi_val is not None else None
        implied.append({"bucket": r.get("bucket"), "oi": oi,
                        "oi_value": oi_val, "implied_per_contract": per})
    change = None
    if len(implied) >= 2 and implied[0]["implied_per_contract"]:
        first = implied[0]["implied_per_contract"]
        last = implied[-1]["implied_per_contract"]
        if first:
            change = (last - first) / first * 100
    return {"bars": implied, "implied_per_contract_change_pct": change}


def oi_weighted_contracts(oi: float, top_long_pct: float | None, global_long_pct: float | None) -> dict:
    """Approximate long/short CONTRACT counts = OI * long% per cohort.

    Composition signal: how the open interest splits between top traders and
    the global crowd. Legacy source: oi_analysis_run's OI-weighted positioning.
    """
    out: dict = {"oi": oi}
    if top_long_pct is not None:
        out["top_long_contracts"] = oi * top_long_pct
        out["top_short_contracts"] = oi * (1 - top_long_pct)
    if global_long_pct is not None:
        out["global_long_contracts"] = oi * global_long_pct
        out["global_short_contracts"] = oi * (1 - global_long_pct)
    return out


def oi_inflow_outflow(oi_series: list[float], windows_bars: tuple[int, ...] = (12, 24, 48, 72, 144)) -> dict:
    """Windowed OI change (bars of 5min) — inflow (+) / outflow (-) per horizon."""
    out: dict = {}
    for n in windows_bars:
        if len(oi_series) >= n + 1:
            first, last = oi_series[-n - 1], oi_series[-1]
            change = last - first
            out[f"{n * 5 // 60}h"] = {
                "change": change,
                "change_pct": (change / first * 100) if first else None,
            }
    return out


def oi_long_short_decomposition(
    current: dict | None,
    prior: dict | None,
) -> dict | None:
    """Decompose the open-interest change between two weighted splits.

    ``current``/``prior`` are ``oi_weighted_contracts`` outputs
    (``oi``/``top_long_contracts``/``top_short_contracts``). The result splits
    the OI delta into a level effect (delta at the current long share) and a
    ratio effect (the remainder), and labels which side added or closed.

    Pure and deterministic. Returns ``None`` when either side is missing or
    carries no usable numbers — never a fabricated decomposition.
    """
    if not isinstance(current, dict) or not isinstance(prior, dict):
        return None

    def _num(value):
        return float(value) if isinstance(value, (int, float)) else None

    cur_oi, pri_oi = _num(current.get("oi")), _num(prior.get("oi"))
    cur_long, pri_long = _num(current.get("top_long_contracts")), _num(prior.get("top_long_contracts"))
    cur_short, pri_short = _num(current.get("top_short_contracts")), _num(prior.get("top_short_contracts"))
    if None in (cur_oi, pri_oi, cur_long, pri_long, cur_short, pri_short):
        return None

    d_oi = cur_oi - pri_oi
    d_long = cur_long - pri_long
    d_short = cur_short - pri_short
    share = (cur_long / cur_oi) if cur_oi else None
    level_effect = d_oi * share if share is not None else None
    ratio_effect = (d_oi - level_effect) if level_effect is not None else None

    if d_long < 0 and d_short > 0:
        label = "LONGS CLOSING, SHORTS ADDING"
    elif d_long < 0 and d_short <= 0:
        label = "LONGS CLOSING"
    elif d_long >= 0 and d_short < 0:
        label = "SHORTS CLOSING"
    else:
        label = "BOTH SIDES ADDING"

    return {
        "d_oi": d_oi,
        "d_long": d_long,
        "d_short": d_short,
        "long_share": share,
        "level_effect": level_effect,
        "ratio_effect": ratio_effect,
        "label": label,
    }
