"""Auction analysis worker — who is winning the continuous double auction.

Wakes on the tape substrate's state stream, fires when the composed auction
verdict changed against its own last projection, and computes the auction
views over the live books and tape:

* ``microprice`` per venue (skew + multi-slice depth imbalance);
* ``initiated_flow`` / ``flow_persistence`` per venue;
* ``auction_verdict`` — the five-signal winner with its reasons.

Compute imports exactly ONE analysis module: ``market_service.analysis.auction``.
"""

from __future__ import annotations

from typing import Any

from market_service.analysis.auction import (
    auction_verdict,
    flow_persistence,
    initiated_flow,
    microprice,
)
from market_service.analysis_worker.core import AnalysisPlaneMixin
from market_service.substrate_worker.contracts import (
    ArtifactBundle,
    CadenceProfile,
    TriggerDecision,
)
from market_service.substrate_worker.core import SubstrateWorkerCore


def _venue_view(venue: dict[str, Any]) -> dict[str, Any]:
    book = venue.get("order_book") or {}
    trades = venue.get("trades_normalized") or []
    return {
        "microprice": microprice(book),
        "flow": initiated_flow(trades),
        "persistence": flow_persistence(trades),
    }


def _derivatives(evidence: dict[str, Any], deps: dict[str, Any]) -> dict[str, Any]:
    fut = evidence.get("futures") or {}
    funding = fut.get("funding") or {}
    taker = fut.get("taker_buy_sell") or []
    oi_out = ((deps.get("oi") or {}).get("output") or {})
    inflow = (oi_out.get("inflow_outflow") or {}).get("1h") or {}

    funding_rate = None
    for key in ("last_funding_rate", "lastFundingRate"):
        value = funding.get(key)
        if isinstance(value, (int, float)):
            funding_rate = float(value)
            break
        if isinstance(value, str):
            try:
                funding_rate = float(value)
                break
            except ValueError:
                continue

    taker_ratio = None
    if taker and isinstance(taker[-1], dict):
        raw = taker[-1].get("buy_sell_ratio")
        try:
            taker_ratio = float(raw) if raw is not None else None
        except (TypeError, ValueError):
            taker_ratio = None

    return {
        "funding": funding_rate,
        "taker_buy_ratio": taker_ratio,
        "oi_change_pct": inflow.get("change_pct"),
    }


class AuctionWorker(AnalysisPlaneMixin, SubstrateWorkerCore):
    SUBSTRATE_NAME = "auction"
    INPUT_STREAMS = ("substrate:tape",)
    DEPENDENCIES = ("tape", "oi")
    DERIVATIVE_INPUTS = ()
    CADENCE = CadenceProfile(cooldown_s=60, staleness_s=600)

    def probe(
        self, window: dict[str, Any], last_state: dict[str, Any] | None, now_ms: int,
    ) -> TriggerDecision:
        deps = window.get("substrate_dependencies") or {}
        if not isinstance(deps.get("tape"), dict):
            return TriggerDecision(fired=False, source="probe",
                                   predicates={"reason": "no_tape"})
        state = self._state(window, deps)
        if state is None:
            return TriggerDecision(fired=False, source="probe",
                                   predicates={"reason": "no_book"})
        verdict, _ = auction_verdict(state)
        prev = ((last_state or {}).get("output") or {}).get("verdict")
        if prev == verdict:
            return TriggerDecision(fired=False, source="probe", predicates={})
        return TriggerDecision(fired=True, source="probe",
                               predicates={"verdict": verdict, "prior": prev})

    @staticmethod
    def _state(evidence: dict[str, Any], deps: dict[str, Any]) -> dict[str, Any] | None:
        spot = evidence.get("spot") or {}
        fut = evidence.get("futures") or {}
        if not (spot.get("order_book") or {}).get("bids") or \
           not (fut.get("order_book") or {}).get("bids"):
            return None
        return {
            "spot": _venue_view(spot),
            "futures": _venue_view(fut),
            "derivatives": _derivatives(evidence, deps),
        }

    def compute(
        self, evidence: dict[str, Any], depth: int,
        artifacts: ArtifactBundle | None = None,
    ) -> dict[str, Any]:
        deps = evidence.get("substrate_dependencies") or {}
        state = self._state(evidence, deps)
        if state is None:
            # Null discipline: no books on both venues — no auction call.
            return {}
        verdict, reasons = auction_verdict(state)
        return {
            "verdict": verdict,
            "reasons": reasons,
            "spot": state["spot"],
            "futures": state["futures"],
            "derivatives": state["derivatives"],
        }
