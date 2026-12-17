"""OFI window substrate — deterministic statistics over completed intervals.

Pure math over the persisted ``micro.ofi`` interval rows (dicts carrying
``ofi``/``average_depth``/``mid_start``/``mid_end``/``start_ts_ms``/
``end_ts_ms``). Nothing here reads a store; the worker supplies the rows.

Null discipline: an empty or unusable row set returns ``None`` rather than a
fabricated zero.
"""

from __future__ import annotations

import statistics
from typing import Any, Iterable

WINDOW_BUCKETS: tuple[int, ...] = (1, 3, 6, 12, 30, 60, 120)


def _num(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    try:
        return float(str(value).strip())
    except (TypeError, ValueError):
        return None


def _ts(value: Any) -> int | None:
    number = _num(value)
    return int(number) if number is not None else None


def ofi_windows(
    rows: Iterable[dict[str, Any]],
    *,
    interval_seconds: float | None = None,
) -> dict[str, Any] | None:
    """Aggregate OFI intervals into window statistics and depth spikes.

    ``rows`` may arrive newest-first (the store's stream order); they are
    re-ordered oldest-first here. ``interval_seconds`` overrides the interval
    derived from the row timestamps.
    """
    ordered = [r for r in (rows or []) if isinstance(r, dict)]
    if not ordered:
        return None
    ordered = sorted(ordered, key=lambda r: _ts(r.get("start_ts_ms")) or 0)

    interval = interval_seconds
    if not interval and len(ordered) >= 2:
        diffs = []
        for a, b in zip(ordered, ordered[1:]):
            t1, t2 = _ts(a.get("start_ts_ms")), _ts(b.get("start_ts_ms"))
            if t1 is not None and t2 is not None and t2 > t1:
                diffs.append((t2 - t1) / 1000.0)
        interval = statistics.median(diffs) if diffs else None
    interval = interval or 10.0

    ofi_vals: list[float] = []
    depth_vals: list[float] = []
    mid_moves: list[float] = []
    for row in ordered:
        ofi = _num(row.get("ofi"))
        depth = _num(row.get("average_depth"))
        mid_start = _num(row.get("mid_start"))
        mid_end = _num(row.get("mid_end"))
        if ofi is not None:
            ofi_vals.append(ofi)
        if depth is not None:
            depth_vals.append(depth)
        mid_moves.append((mid_end - mid_start) if (mid_start is not None and mid_end is not None) else 0.0)

    n = min(len(ofi_vals), len(mid_moves))
    ofi_vals = ofi_vals[-n:] if n else []
    mid_moves = mid_moves[-n:] if n else []

    if not ofi_vals and not depth_vals:
        # Null discipline: rows that carry no usable numbers are not a window.
        return None

    windows: list[dict[str, Any]] = []
    for buckets in WINDOW_BUCKETS:
        part = ofi_vals[-buckets:]
        if not part:
            continue
        windows.append({
            "buckets": len(part),
            "seconds": round(len(part) * interval),
            "sum": sum(part),
            "mean": statistics.fmean(part),
            "median": statistics.median(part),
            "positive": sum(1 for v in part if v > 0),
            "negative": sum(1 for v in part if v < 0),
        })

    flips = sum(1 for a, b in zip(ofi_vals, ofi_vals[1:]) if (a > 0) != (b > 0))
    corr = None
    if len(ofi_vals) >= 3 and len(mid_moves) >= 3:
        try:
            corr = statistics.correlation(ofi_vals, mid_moves)
        except (statistics.StatisticsError, ValueError):
            corr = None

    depth_median = statistics.median(depth_vals) if depth_vals else None
    spikes: list[dict[str, Any]] = []
    if depth_vals and depth_median:
        for row in ordered:
            depth = _num(row.get("average_depth"))
            if depth is not None and depth >= 1.5 * depth_median:
                mid_start = _num(row.get("mid_start")) or 0.0
                mid_end = _num(row.get("mid_end")) or 0.0
                spikes.append({
                    "ts": _ts(row.get("end_ts_ms")),
                    "depth": depth,
                    "ratio": depth / depth_median,
                    "ofi": _num(row.get("ofi")),
                    "mid_move": mid_end - mid_start,
                })

    return {
        "count": len(ordered),
        "interval_s": interval,
        "span_s": round(max(0, len(ordered) - 1) * interval),
        "windows": windows,
        "flips": flips,
        "corr": corr,
        "depth_median": depth_median,
        "depth_mean": statistics.fmean(depth_vals) if depth_vals else None,
        "depth_max": max(depth_vals) if depth_vals else None,
        "depth_min": min(depth_vals) if depth_vals else None,
        "spikes": spikes,
        "last": ofi_vals[-12:],
    }
