"""A host cycle replays one bounded information set, independent of live writes."""

from __future__ import annotations

import asyncio
from collections import Counter
from decimal import Decimal
from types import SimpleNamespace

from market_service.microstructure import BestQuoteState, OrderBookEvent, event_contribution
from market_service.nooa_harness.inference.tooling.executor import execute_tool
from market_service.nooa_harness.inference.tooling.replay_adapter import (
    DEFAULT_MAX_EVENT_GAP_MS,
    _degraded_spans,
    _read_tape_payloads,
    _read_windowed_events,
    cycle_replay_tape,
    frozen_prior_outputs,
    replay_tape_provenance,
)

SYMBOL = "BTCUSDT"
VENUE = "spot"
BASE_TS = 1_760_000_000_000
TICK = Decimal("0.01")


def _tape(count: int = 130) -> list[dict]:
    quotes = []
    for i in range(count + 1):
        mid = Decimal(100) + Decimal(i * i * 17 % 41) * TICK
        half = Decimal(1 + i * 13 % 6) * TICK
        quotes.append(BestQuoteState(
            symbol=SYMBOL, venue=VENUE, update_id=i,
            exchange_ts_ms=BASE_TS + i * 1000, received_ts_ms=BASE_TS + i * 1000,
            bid_price=mid - half, ask_price=mid + half,
            bid_qty=Decimal(1 + i * i * 19 % 71) / 10,
            ask_qty=Decimal(1 + (i * 37 + i * i * 7) % 97) / 10,
        ))
    return [OrderBookEvent(a, b, event_contribution(a, b)).to_dict()
            for a, b in zip(quotes, quotes[1:])]


def _ts(row: dict) -> int:
    return row["current"]["exchange_ts_ms"]


class _Redis:
    def __init__(self, rows=()):
        self.rows = list(rows)
        self.transitions = [{"to_state": "running", "updated_at_ms": BASE_TS}]
        self.status = {"state": "running", "updated_at_ms": BASE_TS, "sequence_gaps": 99}
        self.reads = Counter()

    async def read(self, namespace, *, ids, count=None, newest_first=True):
        self.reads[namespace] += 1
        await asyncio.sleep(0)
        if namespace == "poller.active":
            return [SYMBOL]
        if namespace == "micro.status":
            return self.status
        rows = {"micro.events": self.rows, "micro.status.events": self.transitions}[namespace]
        return (rows[::-1] if newest_first else rows)[:count]

    def ns(self, namespace):
        return SimpleNamespace(
            kind="latest" if namespace == "micro.status" else "stream",
            template=f"{namespace}:{{venue}}:{{symbol}}", age_fields=("updated_at_ms",),
        )

    def key(self, namespace, **ids):
        return self.ns(namespace).template.format(**ids)


class _Postgres:
    def __init__(self, rows=()):
        self.rows = list(rows)
        self.history = [{"run_id": "original"}]
        self.queries = []
        self.watermark_reads = 0
        self.history_reads = 0
        self.down = False

    async def latest_microstructure_tape_ts(self, symbol, venue):
        self.watermark_reads += 1
        if self.down:
            raise OSError("durable tape unavailable")
        return max(map(_ts, self.rows), default=None)

    async def read_microstructure_tape_events(self, symbol, venue, *, start_ts_ms, end_ts_ms, limit):
        self.queries.append((start_ts_ms, end_ts_ms, limit))
        return [row for row in self.rows if start_ts_ms <= _ts(row) <= end_ts_ms][:limit]

    async def read_recent_canonical_outputs(self, symbol, *, venue, limit):
        self.history_reads += 1
        return self.history[:limit]


async def _tool(redis, postgres, name, **args):
    return await execute_tool(redis, name, {"symbol": SYMBOL, **args},
                              venue=VENUE, postgres=postgres)


def test_forecast_distribution_and_fit_reuse_first_tape_despite_live_changes():
    tape = _tape()
    withheld = 24  # Previously unseen durable backfill inside the old time cutoff.
    postgres = _Postgres(tape[:withheld] + tape[withheld + 1:95])
    redis = _Redis(tape[90:120])  # Includes overlap with durable rows.
    cutoff = _ts(tape[119])

    async def run():
        async with cycle_replay_tape():
            first, first_receipt = await _tool(redis, postgres, "calc.forward.fit")
            assert first["status"] in {"validated", "provisional"}, first_receipt
            assert first["replay_cutoff_ts_ms"] == cutoff
            assert first_receipt["detail"]["replay_cutoff_ts_ms"] == cutoff
            initial_dist, _ = await _tool(redis, postgres, "calc.forward.distribution")
            initial_forecast, _ = await _tool(redis, postgres, "calc.forward.forecast")
            audit, _ = await _tool(redis, postgres, "calc.discipline.audit")
            assert audit["memo_template"]["fit_ids"]["5000"] == first["fit_id"]
            assert audit["replay_cutoff_ts_ms"] == cutoff
            assert first["n_train_purged"] > 0
            assert first["oos_cut"] == first["n_train"] + first["n_train_purged"]
            assert first["oos_cutoff_ts_ms"] < cutoff
            assert initial_dist["calibration"]["fit_id"] == first["fit_id"]
            assert initial_dist["calibration"]["oos_cutoff_ts_ms"] == first["oos_cutoff_ts_ms"]
            assert initial_forecast["diagnostics"]["n_train_purged"] == first["n_train_purged"]

            # Exercise appends, an older backfill, stream trim, and even an
            # in-place mutation of a nested object returned by our fake store.
            postgres.rows.insert(withheld, tape[withheld])
            postgres.rows.extend(tape[95:129])
            postgres.history[0]["run_id"] = "changed"
            redis.rows[0]["current"]["bid_qty"] = "500"
            redis.rows = tape[120:]
            redis.transitions.append({"to_state": "gap", "updated_at_ms": cutoff - 8000})
            redis.status["state"] = "gap"

            later_fit, _ = await _tool(redis, postgres, "calc.forward.fit")
            later_dist, dist_receipt = await _tool(redis, postgres, "calc.forward.distribution")
            later_forecast, forecast_receipt = await _tool(redis, postgres, "calc.forward.forecast")
            assert later_fit == first
            assert later_dist == initial_dist
            assert later_forecast == initial_forecast
            assert later_dist["fit_id"] == later_forecast["multivariate"]["fit_id"] == first["fit_id"]
            assert later_forecast["generated_at_ms"] == cutoff
            assert dist_receipt["detail"]["replay_cutoff_ts_ms"] == cutoff
            assert forecast_receipt["detail"]["replay_cutoff_ts_ms"] == cutoff
            assert frozen_prior_outputs(redis, SYMBOL, VENUE) == ({"run_id": "original"},)
            assert len(await _read_tape_payloads(redis, SYMBOL, VENUE, postgres=postgres)) == 119

        assert redis.reads["micro.events"] == redis.reads["micro.status.events"] == 1
        assert postgres.watermark_reads == postgres.history_reads == len(postgres.queries) == 1
        start, end, limit = postgres.queries[0]
        assert 0 < end - start <= 6 * 60 * 60_000 and end == _ts(tape[94])
        assert limit > 0
        assert replay_tape_provenance(redis, SYMBOL, VENUE) == {}

        async with cycle_replay_tape():
            refreshed, _ = await _tool(redis, postgres, "calc.forward.fit")
            assert refreshed["replay_cutoff_ts_ms"] == _ts(tape[-1])
            assert refreshed["fit_id"] != first["fit_id"]
            assert frozen_prior_outputs(redis, SYMBOL, VENUE) == ({"run_id": "changed"},)

    asyncio.run(run())


def test_first_namespace_read_freezes_quality_and_later_window_expansion():
    tape = _tape()
    redis = _Redis(tape)
    redis.transitions.append({"to_state": "reconnecting", "updated_at_ms": _ts(tape[-10])})
    redis.status["state"] = "reconnecting"

    async def run():
        async with cycle_replay_tape():
            first, _ = await _tool(redis, None, "ns.read", namespace="micro.events", count=2)
            assert [_ts(r) for r in first["data"]] == [_ts(tape[-1]), _ts(tape[-2])]
            assert first["replay_cutoff_ts_ms"] == _ts(tape[-1])
            first["data"][0]["current"]["bid_qty"] = "999"
            redis.rows[-1]["current"]["bid_qty"] = "500"
            redis.transitions.append({"to_state": "running", "updated_at_ms": _ts(tape[-8])})
            redis.status["state"] = "running"

            narrow, _ = await _tool(redis, None, "calc.forward.join", window_minutes=1)
            wider, _ = await _tool(redis, None, "calc.forward.join", window_minutes=15)
            assert narrow["n_vectors"] < wider["n_vectors"]
            assert wider["labeled_by_horizon"]["ms_5000"] < wider["n_pairs"]
            assert narrow["coverage"]["last_event_ts_ms"] == wider["coverage"]["last_event_ts_ms"]
            assert wider["replay_cutoff_ts_ms"] == _ts(tape[-1])

            frozen, _ = await _tool(redis, None, "ns.read", namespace="micro.events", count=1)
            status, _ = await _tool(redis, None, "ns.read", namespace="micro.status")
            transitions, _ = await _tool(redis, None, "ns.read", namespace="micro.status.events")
            assert frozen["data"][0]["current"]["bid_qty"] not in {"999", "500"}
            assert status["data"]["state"] == "reconnecting"
            assert transitions["data"][0]["to_state"] == "reconnecting"
            _, windowed, _, _, _ = await _read_windowed_events(redis, SYMBOL, VENUE, window_minutes=15)
            spans = await _degraded_spans(redis, SYMBOL, VENUE, windowed=windowed,
                                          max_event_gap_ms=DEFAULT_MAX_EVENT_GAP_MS)
            assert len(spans) == 1  # Latest status's cumulative sequence_gaps is not quality.
            assert spans[0]["start_ts_ms"] == _ts(tape[-10])
            assert spans[0]["end_ts_ms"] > _ts(tape[-1])
            assert redis.reads["micro.events"] == redis.reads["micro.status.events"] == 1

    asyncio.run(run())


def test_concurrent_first_reads_and_empty_or_degraded_source_stay_cycle_local():
    tape = _tape(12)
    redis = _Redis()
    postgres = _Postgres(tape[:4])
    postgres.down = True

    async def first_cycle(frozen, refresh):
        async with cycle_replay_tape():
            assert redis.reads["micro.events"] == 0  # Lazy; entering a scope does not read.
            reads = await asyncio.gather(*[
                _read_windowed_events(redis, SYMBOL, VENUE, window_minutes=15, postgres=postgres)
                for _ in range(3)
            ])
            assert all(read[0] == [] for read in reads)
            assert redis.reads["micro.events"] == postgres.watermark_reads == 1
            assert replay_tape_provenance(redis, SYMBOL, VENUE) == {"replay_cutoff_ts_ms": None}
            frozen.set()
            await refresh.wait()
            assert not await _read_tape_payloads(redis, SYMBOL, VENUE, postgres=postgres)

    async def second_cycle(frozen, refresh):
        await frozen.wait()
        postgres.down = False
        redis.rows.extend(tape[2:])
        async with cycle_replay_tape():
            events, _, _, end, _ = await _read_windowed_events(
                redis, SYMBOL, VENUE, window_minutes=15, postgres=postgres,
            )
            assert len(events) == len(tape)
            assert end == _ts(tape[-1])
        refresh.set()

    async def run():
        frozen, refresh = asyncio.Event(), asyncio.Event()
        async with asyncio.timeout(5):
            await asyncio.gather(first_cycle(frozen, refresh), second_cycle(frozen, refresh))
        assert redis.reads["micro.events"] == postgres.watermark_reads == 2

    asyncio.run(run())


def test_absorption_horizon_variant_compares_only_on_request():
    tape = _tape(12)
    redis = _Redis(tape)

    async def run():
        async with cycle_replay_tape():
            legacy, _ = await _tool(redis, None, "calc.events.absorption")
            assert {"events", "log", "replay_agreement"} <= legacy.keys()
            assert "comparison" not in legacy
            bound, receipt = await _tool(redis, None, "calc.events.absorption", horizon_ms=5_000)
            assert set(bound) == {"comparison", "replay_cutoff_ts_ms"}
            assert bound["comparison"]["horizon_ms"] == 5_000
            assert receipt["detail"]["replay_cutoff_ts_ms"] == _ts(tape[-1])
            for invalid in ("5 seconds", None, True, 900_000):
                refused, refusal = await _tool(redis, None, "calc.events.absorption", horizon_ms=invalid)
                assert refusal["result"] == "ok"
                assert refused["comparison"]["status"] == "not_tested"
                assert refused["comparison"]["reason"]
            assert redis.reads["micro.status.events"] == 1

    asyncio.run(run())
