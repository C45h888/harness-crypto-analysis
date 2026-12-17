"""Absorption substrate worker — iceberg absorption and wall lifecycle.

Bounded to exactly ONE substrate: ``calculations.substrates.absorption``.
The typed detectors in ``market_service.microstructure.events`` had no
projecting owner — only the inference plane called them, on demand. This
worker closes that gap in the calculation plane, next to the capture that
writes the event tape.

Probe: the event window advanced against this worker's own last projection.
Compute emits the detected absorption events, wall lifecycles and the replay
agreement. Null discipline: an unread or empty tape produces no output rather
than an empty "no events" verdict.
"""

from __future__ import annotations

from typing import Any

from market_service.calculations.substrates.absorption import absorption_and_walls
from market_service.substrate_worker.contracts import (
    ArtifactBundle,
    CadenceProfile,
    TriggerDecision,
)
from market_service.substrate_worker.core import SubstrateWorkerCore

#: Persisted best-quote transition events read per fire.
EVENT_ROWS = 600


def _newest_ts(payloads: Any) -> int | None:
    newest = None
    for row in payloads or ():
        if not isinstance(row, dict):
            continue
        current = row.get("current") or {}
        try:
            value = int(current.get("exchange_ts_ms") or 0)
        except (TypeError, ValueError):
            continue
        newest = value if newest is None else max(newest, value)
    return newest


class AbsorptionWorker(SubstrateWorkerCore):
    SUBSTRATE_NAME = "absorption"
    INPUT_STREAMS = ("raw",)
    CADENCE = CadenceProfile(cooldown_s=60, staleness_s=600)

    async def _cached_evidence(self, now_ms: int) -> dict[str, Any]:
        """Raw window + the persisted microstructure event tape."""
        evidence = await super()._cached_evidence(now_ms)
        ids = {"venue": self.ws_venue, "symbol": self.symbol}
        try:
            payloads = await self.store.read(
                "micro.events", ids=ids, count=EVENT_ROWS, newest_first=True)
        except Exception:
            payloads = None
        rows = list(payloads) if isinstance(payloads, list) else []
        rows.reverse()  # detectors expect chronological order
        return {**evidence, "event_payloads": rows}

    def probe(
        self, window: dict[str, Any], last_state: dict[str, Any] | None, now_ms: int,
    ) -> TriggerDecision:
        newest = _newest_ts(window.get("event_payloads"))
        if newest is None:
            return TriggerDecision(fired=False, source="probe",
                                   predicates={"reason": "no_events"})
        prev = ((last_state or {}).get("output") or {}).get("newest_event_ts_ms")
        if prev == newest:
            return TriggerDecision(fired=False, source="probe", predicates={})
        return TriggerDecision(fired=True, source="probe",
                               predicates={"newest_event_ts_ms": newest})

    def compute(
        self, evidence: dict[str, Any], depth: int,
        artifacts: ArtifactBundle | None = None,
    ) -> dict[str, Any]:
        payloads = evidence.get("event_payloads") or []
        result = absorption_and_walls(
            payloads, symbol=self.symbol, venue=self.ws_venue)
        if result is None:
            # Null discipline: an unread or empty tape is not "no events".
            return {}
        return {**result, "newest_event_ts_ms": _newest_ts(payloads)}
