"""Canonical publication: frozen host handoff, sink ack, and independent writes."""

from __future__ import annotations

import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from market_service.nooa_harness.engine.core import context
from market_service.nooa_harness.engine.core.answer import answer_from_record
from market_service.nooa_harness.engine.fsm import GovernanceEventKind
from market_service.nooa_harness.engine.failure_fsm import FAILURE_FSM, FailureKind
from market_service.nooa_harness.engine.loop_states import LoopTerminal
from tests.test_engine import _engine, _wake


class PlacementSemanticsTests(unittest.IsolatedAsyncioTestCase):
    def _authored_engine(self):
        from tests.test_engine import _collapse_turn, _staged_narration as _sn
        from tests.test_engine import (
            _TRACK_ASSEMBLE, _TRACK_DISCIPLINE, _TRACK_FORECAST,
            _TRACK_HYPOTHESIZE, _TRACK_INTERPRET, _track_tools,
        )

        turns = [
            _sn("P1", tools=[{"name": "ns.read", "args": {"namespace": "micro.status", "symbol": "BTCUSDT", "venue": "spot"}},
                             {"name": "micro.fit_beta"},
                             {"name": "ns.read", "args": {"namespace": "derivatives.latest", "symbol": "BTCUSDT", "venue": "spot"}}]),
            _sn("P2", tools=[{"name": "calc.depth.average"},
                             {"name": "ns.read", "args": {"namespace": "derivatives.latest", "symbol": "BTCUSDT", "venue": "spot"}}]),
            _sn("P5", tools=[{"name": "calc.price.delta"}]),
            _track_tools(*_TRACK_ASSEMBLE),
            _track_tools(*_TRACK_INTERPRET),
            _track_tools(*_TRACK_FORECAST),
            _track_tools(*_TRACK_HYPOTHESIZE),
            _sn("P6", final=True),
            _track_tools(*_TRACK_DISCIPLINE),
            _sn("P6", final=True),
            _collapse_turn(),
            _sn("P6", final=True),
        ]
        return _engine(llm_responses=turns)

    async def test_host_handoff_places_the_canonical_row_without_a_sink_ack(self):
        engine, _store, postgres, _m = self._authored_engine()
        engine._deliver_answer = AsyncMock()
        output, meta = await engine.narrate_cycle(
            _wake(), {"decision": "fire"}, task="canonical placement walk")
        self.assertEqual(meta["terminal"], "settled")
        self.assertEqual(meta["delivery"], {
            "status": "host_handoff", "available": True, "host_handoff": True,
            "sink_acknowledged": False, "delivered": False, "error": None,
        })
        self.assertFalse(meta["final_validation"]["delivered"])
        engine._deliver_answer.assert_not_awaited()
        self.assertEqual(meta["run_record_errors"], [])
        # ONE canonical row: the frozen answer of record + the run record
        self.assertEqual(len(postgres.inserted), 1)
        row = postgres.inserted[0]
        self.assertEqual(row.run_id, output.run_id)
        self.assertEqual(row.answer_text, meta["answer"])
        self.assertEqual(row.answer_text, answer_from_record(row.to_dict()))
        self.assertIsNotNone(row.answer)
        # insert lands the record (pending); the refresh closes the terminal
        self.assertEqual(row.terminal, "pending_settlement")
        self.assertEqual(postgres.updated[-1].terminal, "settled")
        self.assertIn("ledger", row.run_record["deterministic_state"])
        receipt = output.run_record["deterministic_state"]["loop_receipts"][-1]
        self.assertNotIn("confirm", receipt["steps"])

    async def test_injected_async_sink_acknowledges_exact_frozen_text(self):
        engine, store, postgres, _m = self._authored_engine()
        engine.answer_sink = AsyncMock(return_value=None)
        output, meta = await engine.narrate_cycle(_wake(), {"decision": "fire"})
        self.assertEqual(meta["terminal"], "settled")
        self.assertEqual(meta["delivery"], {
            "status": "sink_acknowledged", "available": True, "host_handoff": True,
            "sink_acknowledged": True, "delivered": True, "error": None,
        })
        engine.answer_sink.assert_awaited_once_with(output.answer_text)
        self.assertEqual(output.answer_text, meta["answer"])
        self.assertEqual(output.answer_text, postgres.updated[-1].answer_text)
        self.assertEqual(output.answer_text, store.published[-1].answer_text)
        receipt = output.run_record["deterministic_state"]["loop_receipts"][-1]
        self.assertIn("confirm", receipt["steps"])

    async def test_write_failure_does_not_veto_sink_ack(self):
        engine, _store, postgres, _m = self._authored_engine()

        async def _boom(output):
            raise RuntimeError("durable ledger down")

        sink = []
        engine.answer_sink = sink.append
        postgres.insert_canonical_output = _boom
        postgres.update_canonical_output = AsyncMock(return_value=False)
        output, meta = await engine.narrate_cycle(
            _wake(), {"decision": "fire"}, task="write-failure walk")
        self.assertEqual(meta["terminal"], "settled")
        self.assertEqual(meta["delivery"]["status"], "sink_acknowledged")
        self.assertEqual(meta["persistence"]["postgres_status"], "failed")
        self.assertEqual(meta["persistence"]["redis_status"], "skipped")
        self.assertTrue(any("durable ledger down" in e["error"]
                            for e in meta["run_record_errors"]))
        self.assertEqual(sink, [meta["answer"]])
        self.assertEqual(meta["answer"], output.answer_text)

    async def test_delivery_failure_is_honest_and_terminal(self):
        engine, _store, postgres, _m = self._authored_engine()

        def _sink(answer_text):
            raise RuntimeError("surface unreachable")

        engine.answer_sink = _sink
        output, meta = await engine.narrate_cycle(
            _wake(), {"decision": "fire"}, task="delivery-failure walk")
        self.assertEqual(meta["terminal"], "delivery_failed")
        self.assertEqual(meta["delivery"], {
            "status": "sink_failed", "available": True, "host_handoff": True,
            "sink_acknowledged": False, "delivered": False,
            "error": "RuntimeError: surface unreachable",
        })
        self.assertFalse(meta["final_validation"]["delivered"])
        self.assertEqual(meta["final_validation"]["delivery_error"], meta["delivery"]["error"])
        # The sink error does not remove the host's frozen answer or block the write.
        self.assertEqual(meta["run_record_errors"], [])
        self.assertEqual(len(postgres.inserted), 1)
        self.assertTrue(output.answer_text)
        self.assertEqual(postgres.inserted[0].answer_text, output.answer_text)
        self.assertEqual(meta["answer"], output.answer_text)

    async def test_render_failures_never_offer_text_to_a_sink(self):
        for failure in (RuntimeError("broken renderer"), None):
            with self.subTest(failure=failure):
                engine, store, postgres, _m = self._authored_engine()
                engine.answer_sink = AsyncMock()
                with patch("market_service.nooa_harness.engine.core.answer.render_answer",
                           side_effect=failure, return_value=" \n"):
                    output, meta = await engine.narrate_cycle(_wake(), {"decision": "fire"})
                self.assertEqual(output.terminal, "delivery_failed")
                self.assertEqual(meta["delivery"]["status"], "render_failed")
                self.assertTrue(meta["delivery"]["error"])
                self.assertFalse(meta["delivery"]["available"])
                self.assertFalse(meta["delivery"]["host_handoff"])
                self.assertFalse(meta["delivery"]["sink_acknowledged"])
                engine.answer_sink.assert_not_awaited()
                self.assertIsNone(meta["answer"])
                self.assertIsNone(output.answer_text)
                self.assertIsNotNone(output.answer["conformance"])
                self.assertEqual(output.to_dict(), postgres.updated[-1].to_dict())
                self.assertEqual(output.to_dict(), store.published[-1].to_dict())

    async def test_redis_only_deployment_projects_without_claiming_durable_write(self):
        engine, store, _postgres, _m = self._authored_engine()
        engine.postgres = None
        output, meta = await engine.narrate_cycle(
            _wake(), {"decision": "fire"}, task="redis-only walk")
        self.assertEqual(meta["terminal"], "settled")
        self.assertEqual(meta["delivery"]["status"], "host_handoff")
        for receipt in (meta["persistence"], meta["persistence"]["final_trace"]):
            self.assertFalse(receipt["postgres"])
            self.assertEqual(receipt["postgres_status"], "not_configured")
            self.assertTrue(receipt["redis"])
        self.assertTrue(meta["run_record_errors"])
        self.assertEqual(store.published[-1].answer_text, output.answer_text)

    async def test_initial_and_final_projection_failures_are_both_reported(self):
        engine, store, postgres, _m = self._authored_engine()
        store.publish_canonical_output = AsyncMock(side_effect=[
            RuntimeError("initial projection down"), RuntimeError("final projection down"),
        ])
        output, meta = await engine.narrate_cycle(_wake(), {"decision": "fire"})
        self.assertEqual(meta["terminal"], "settled")
        self.assertEqual(meta["delivery"]["status"], "host_handoff")
        self.assertEqual(meta["run_record_errors"], [
            {"source": "run_record", "error": "RuntimeError: initial projection down"},
            {"source": "run_record", "error": "RuntimeError: final projection down"},
        ])
        self.assertEqual(meta["persistence"]["final_trace"]["redis_status"], "failed")
        self.assertEqual(postgres.updated[-1].answer_text, output.answer_text)
        self.assertNotIn("final_trace", output.run_record["deterministic_state"]["persistence"])

    async def test_wake_denial_without_context_returns_diagnostics_without_a_write(self):
        engine, store, postgres, _m = self._authored_engine()
        engine.settings = SimpleNamespace(symbols=("SOLUSDT",))
        engine.answer_sink = AsyncMock()
        output, meta = await engine.narrate_cycle(_wake(), {"decision": "fire"})
        self.assertEqual(meta["terminal"], "infra_failed")
        self.assertEqual(output.terminal, meta["terminal"])
        self.assertIn("symbol_not_captured", meta["governance_denial"])
        self.assertEqual(meta["delivery"], {
            "status": "no_answer", "available": False, "host_handoff": False,
            "sink_acknowledged": False, "delivered": False, "error": None,
        })
        self.assertIsNone(meta["answer"])
        self.assertIsNone(output.answer_text)
        engine.answer_sink.assert_not_awaited()
        self.assertEqual(postgres.inserted, [])
        self.assertEqual(store.published, [])

    async def test_late_governance_denial_preserves_actual_sink_ack(self):
        engine, _store, postgres, _m = self._authored_engine()
        engine.answer_sink = AsyncMock()
        must_govern = context._must_govern

        def deny_settle(controller, kind, *args, **kwargs):
            if kind is GovernanceEventKind.SETTLE:
                raise context.GovernanceDenied("settle denied", controller)
            return must_govern(controller, kind, *args, **kwargs)

        with patch.object(context, "_must_govern", side_effect=deny_settle):
            output, meta = await engine.narrate_cycle(_wake(), {"decision": "fire"})
        self.assertEqual(meta["terminal"], "infra_failed")
        self.assertEqual(meta["governance_denial"], "settle denied")
        self.assertEqual(meta["delivery"]["status"], "sink_acknowledged")
        engine.answer_sink.assert_awaited_once_with(output.answer_text)
        self.assertEqual(len(postgres.inserted), 1)
        self.assertEqual(postgres.updated[0].run_id, output.run_id)


class FailureVocabularyTests(unittest.TestCase):
    def test_delivery_failed_routes_to_its_own_terminal(self):
        verdict = FAILURE_FSM.classify(FailureKind.DELIVERY_FAILED.value)
        self.assertIs(verdict.terminal, LoopTerminal.DELIVERY_FAILED)
        self.assertTrue(verdict.terminates)

    def test_delivery_failed_is_distinct_from_infra(self):
        self.assertIsNot(LoopTerminal.DELIVERY_FAILED, LoopTerminal.INFRA_FAILED)
        self.assertIn(LoopTerminal.DELIVERY_FAILED,
                      set(LoopTerminal) - {LoopTerminal.SETTLED})


class ReaderMigrationTests(unittest.IsolatedAsyncioTestCase):
    async def test_prior_ledger_recall_reads_canonical_rows(self):
        from market_service.nooa_harness.engine.ledger import (
            LedgerKind, record_entry,
        )

        state: dict = {}
        record_entry(state, LedgerKind.OBSERVATION,
                     {"stage": "verdict-chosen", "chosen": "H0"})
        record = {
            "run_id": "00000000-0000-0000-0000-000000000001",
            "status": "provisional",
            "run_record": {"deterministic_state": state},
        }
        engine, _store, postgres, _m = _engine(llm_responses=[])
        postgres.read_canonical_output = _async_returns(record)
        rows, block = await engine._recall_ledger()
        self.assertTrue(rows)
        self.assertIn("verdict-chosen", block)

    async def test_wake_high_water_reads_canonical_rows(self):
        record = {
            "run_id": "00000000-0000-0000-0000-000000000001",
            "status": "provisional",
            "completed_at": "2026-01-01T00:00:00+00:00",
            "run_record": {"deterministic_state": {
                "coverage": {"events_total": 5000},
                "price_impact_fit": {"beta": "0.001", "status": "validated"},
            }},
        }
        engine, _store, postgres, _m = _engine(llm_responses=[])
        postgres.read_canonical_output = _async_returns(record)
        headline = await engine.collect_snapshot()
        self.assertEqual(headline["last_artifact_events_total"], 5000)
        self.assertEqual(headline["last_artifact_capture_state"], None)


def _async_returns(value):
    async def _call(*args, **kwargs):
        return value

    return _call


if __name__ == "__main__":
    unittest.main(verbosity=2)
