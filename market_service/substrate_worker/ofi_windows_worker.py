"""OFI-window substrate worker — window statistics over completed OFI intervals.

Bounded to exactly ONE substrate: ``calculations.substrates.ofi_windows``.
Capture publishes completed intervals on ``micro.ofi`` and nothing downstream
summarised them; this worker closes that gap in the calculation plane, next to
the capture that writes them.

Probe: a new completed interval arrived against this worker's own last
projection. Compute emits the window sums, flip count, OFI/mid correlation and
depth spikes. Null discipline: no usable intervals → no output.
"""

from __future__ import annotations

from typing import Any

from market_service.calculations.substrates.ofi_windows import ofi_windows
from market_service.substrate_worker.contracts import (
    ArtifactBundle,
    CadenceProfile,
    TriggerDecision,
)
from market_service.substrate_worker.core import SubstrateWorkerCore

#: Completed OFI intervals read per fire (the stream is newest-first).
OFI_ROWS = 240


def _newest_end_ts(rows: Any) -> int | None:
    newest = None
    for row in rows or ():
        if not isinstance(row, dict):
            continue
        try:
            value = int(row.get("end_ts_ms") or 0)
        except (TypeError, ValueError):
            continue
        newest = value if newest is None else max(newest, value)
    return newest


class OfiWindowsWorker(SubstrateWorkerCore):
    SUBSTRATE_NAME = "ofi_windows"
    INPUT_STREAMS = ("raw",)
    CADENCE = CadenceProfile(cooldown_s=30, staleness_s=300)

    async def _cached_evidence(self, now_ms: int) -> dict[str, Any]:
        """Raw window + the OFI interval stream and the capture status."""
        evidence = await super()._cached_evidence(now_ms)
        ids = {"venue": self.ws_venue, "symbol": self.symbol}
        try:
            rows = await self.store.read("micro.ofi", ids=ids, count=OFI_ROWS)
        except Exception:
            rows = None
        try:
            status = await self.store.read("micro.status", ids=ids)
        except Exception:
            status = None
        return {
            **evidence,
            "ofi_rows": rows if isinstance(rows, list) else [],
            "micro_status": status if isinstance(status, dict) else {},
        }

    def probe(
        self, window: dict[str, Any], last_state: dict[str, Any] | None, now_ms: int,
    ) -> TriggerDecision:
        newest = _newest_end_ts(window.get("ofi_rows"))
        if newest is None:
            return TriggerDecision(fired=False, source="probe",
                                   predicates={"reason": "no_ofi_rows"})
        prev = ((last_state or {}).get("output") or {}).get("newest_end_ts_ms")
        if prev == newest:
            return TriggerDecision(fired=False, source="probe", predicates={})
        return TriggerDecision(fired=True, source="probe",
                               predicates={"newest_end_ts_ms": newest})

    def compute(
        self, evidence: dict[str, Any], depth: int,
        artifacts: ArtifactBundle | None = None,
    ) -> dict[str, Any]:
        rows = evidence.get("ofi_rows") or []
        status = evidence.get("micro_status") or {}
        interval = status.get("ofi_interval_seconds")
        try:
            interval = float(interval) if interval is not None else None
        except (TypeError, ValueError):
            interval = None
        result = ofi_windows(rows, interval_seconds=interval)
        if result is None:
            # Null discipline: no intervals — no window statistics.
            return {}
        return {**result, "newest_end_ts_ms": _newest_end_ts(rows)}
