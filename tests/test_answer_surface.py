"""CLI publication surfaces: host handoff and exact frozen answer read-back."""

from __future__ import annotations

import asyncio
import json
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import UUID

from click.testing import CliRunner

from market_service.commands import nooa_cli_ext
from market_service.nooa_harness import inference_runner
from market_service.nooa_harness.engine.core.answer import answer_from_record
from tests.test_engine import _collapse_turn, _engine, _staged_narration, _wake
from tests.test_output_authoring import _THIN_DERIVE, _walk_tail
from tests.test_track_characterization import _evidence_prefix

market_group = nooa_cli_ext.command


def _authored_engine(derive_turn: str):
    return _engine(llm_responses=[
        *_evidence_prefix(), *_walk_tail(), _collapse_turn(), derive_turn,
    ])


async def _authored_walk(derive_turn: str):
    """One full cycle that authors an output (collapse + derive)."""
    engine, _s, _p, _m = _authored_engine(derive_turn)
    return await engine.narrate_cycle(
        _wake(), {"decision": "fire"}, task="answer surface walk")


def _authored_run() -> dict:
    artifact, meta = asyncio.run(_authored_walk(_staged_narration("P6", final=True)))
    return {"artifact": artifact.to_dict(), "meta": meta}


def _flagged_run() -> dict:
    artifact, meta = asyncio.run(_authored_walk(_THIN_DERIVE))
    return {"artifact": artifact.to_dict(), "meta": meta}


class CycleCloseEmissionTests(unittest.TestCase):
    def test_cycle_close_carries_the_answer(self):
        run = _authored_run()
        answer = run["meta"]["answer"]
        self.assertIsNotNone(answer)
        self.assertTrue(answer.startswith("ANSWER"))
        self.assertIn("OUTPUT CONFORMANCE", answer)
        # the agent's narrative ships verbatim
        self.assertIn(run["artifact"]["interpretation"]["summary"], answer)

    def test_close_answer_equals_re_render_of_the_shipped_record(self):
        run = _authored_run()
        self.assertEqual(run["meta"]["answer"],
                         answer_from_record(run["artifact"]))

    def test_flagged_ship_answers_with_missing_blocks(self):
        run = _flagged_run()
        answer = run["meta"]["answer"]
        self.assertIsNotNone(answer)
        self.assertIn("missing (flagged)", answer)
        self.assertIn("terminal: flagged", answer)
        self.assertEqual(answer, answer_from_record(run["artifact"]))

    def test_early_failures_return_explicit_no_answer(self):
        from tests.test_cycle_characterization import capture

        for case in ("transport", "parse", "gate", "budget"):
            with self.subTest(case=case):
                run = asyncio.run(capture(case))
                self.assertNotEqual(run["meta"]["terminal"], "settled")
                self.assertIsNone(run["meta"]["answer"])
                self.assertEqual(run["meta"]["delivery"], {
                    "status": "no_answer", "available": False, "host_handoff": False,
                    "sink_acknowledged": False, "delivered": False, "error": None,
                })
                self.assertIsNone(run["artifact"]["answer_text"])
                self.assertIsNone(answer_from_record(run["artifact"]))

    def test_ledger_and_digest_shorthands_never_become_frozen_citations(self):
        draft = json.loads(_staged_narration("P6", final=True))
        draft["evidence"] = [
            {"path": path, "value": value, "interpretation": "Check this reading."}
            for path, value in (
                ("calc.depth.average → mean_ad", "15"),
                ("deterministic_state.scope.symbol", "WRONG"),
                ("ledger.observation.verdict-chosen", "not a scalar citation"),
                ("digest.acquisition.forecast_result", "not a scalar citation"),
            )
        ]
        output, _ = asyncio.run(_authored_walk(json.dumps(draft)))
        citations = {row["path"]: str(row["value"]) for row in output.answer["answer"]["evidence"]}
        self.assertEqual(citations, {
            "calc.depth.average → mean_ad": "15", "deterministic_state.scope.symbol": "BTCUSDT",
        })


class CliCloseSurfaceTests(unittest.TestCase):
    def test_run_prints_the_answer_at_close(self):
        from market_service.nooa_harness.engine.core.answer import compose_answer
        from tests.test_answer_composer import (
            _authored, _conformance, _gate, _meta)

        answer = compose_answer(_authored(), _gate(), _conformance(), _meta())
        fake = {
            "status": "provisional", "symbol": "BTCUSDT", "venue": "spot",
            "answer": answer,
            "run_id": "00000000-0000-0000-0000-000000000001",
            "record": {}, "cycle": {"terminal": "settled"},
        }
        with patch("market_service.nooa_harness.inference_runner.run_inference_once",
                   new=AsyncMock(return_value=fake)):
            result = CliRunner().invoke(
                market_group, ["inference", "run", "BTCUSDT", "--force"])
        self.assertEqual(result.exit_code, 0, result.output)
        # the answer is the close surface: it leads stdout...
        self.assertTrue(result.output.startswith(answer))
        # ...and the machine metadata stays beside it
        self.assertIn('"run_id"', result.output)

    def test_run_json_only_is_one_machine_readable_document(self):
        fake = {"status": "provisional", "answer": "Authored prose",
                "record": {"answer": {"summary": "Authored prose"}},
                "cycle": {"terminal": "settled"}}
        with patch("market_service.nooa_harness.inference_runner.run_inference_once",
                   new=AsyncMock(return_value=fake)):
            result = CliRunner().invoke(
                market_group, ["inference", "run", "BTCUSDT", "--force", "--json"])
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertEqual(json.loads(result.stdout), fake)

    def test_run_without_authored_answer_prints_metadata_only(self):
        fake = {"status": "provisional", "symbol": "BTCUSDT", "venue": "spot",
                "answer": None, "record": {}, "cycle": {}}
        with patch("market_service.nooa_harness.inference_runner.run_inference_once",
                   new=AsyncMock(return_value=fake)):
            result = CliRunner().invoke(
                market_group, ["inference", "run", "BTCUSDT", "--force"])
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertNotIn("ANSWER", result.output)


class AnswerSubcommandTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._record = _authored_run()["artifact"]

    def _invoke(self, args, record, source="postgres"):
        async def _load(symbol, venue, run_id=None, redis_only=False):
            return source, record

        with patch("market_service.commands.nooa_cli_ext._load_run_record",
                   new=_load):
            return CliRunner().invoke(market_group, args)

    def test_answer_uses_verbatim_frozen_bytes_not_re_rendered_text(self):
        frozen = "\x1b[31mΔP\x1b[0m: inconclusive  \n\n"
        record = {**self._record, "answer_text": frozen}
        self.assertNotEqual(frozen, answer_from_record(record))
        result = self._invoke(["inference", "answer", "BTCUSDT"], record)
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertEqual(result.stdout_bytes, (frozen + "\n").encode())

    def test_redis_fallback_record_reads_the_same_frozen_text(self):
        result = self._invoke(["inference", "answer", "BTCUSDT"], self._record,
                              source="redis")
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertEqual(result.stdout, self._record["answer_text"] + "\n")

    def test_legacy_unversioned_record_without_a_frozen_field_can_render(self):
        record = dict(self._record)
        record.pop("answer_text")
        record.pop("schema_version")
        result = self._invoke(["inference", "answer", "BTCUSDT"], record)
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertEqual(result.stdout, answer_from_record(record) + "\n")

    def test_canonical_null_after_render_failure_does_not_reconstruct_an_answer(self):
        record = {**self._record, "answer_text": None, "terminal": "delivery_failed"}
        self.assertIsNotNone(answer_from_record(record))  # Draft still exists for audit.
        result = self._invoke(["inference", "answer", "BTCUSDT"], record)
        self.assertNotEqual(result.exit_code, 0)
        self.assertEqual(result.stdout, "")
        self.assertIn("none was frozen", result.stderr)

    def test_exact_run_record_selection(self):
        seen = {}

        async def _load(symbol, venue, run_id=None, redis_only=False):
            seen["run_id"] = run_id
            return "postgres", self._record

        with patch("market_service.commands.nooa_cli_ext._load_run_record",
                   new=_load):
            result = CliRunner().invoke(
                market_group,
                ["inference", "answer", "BTCUSDT",
                 "--run-id", "00000000-0000-0000-0000-000000000001"])
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertEqual(seen["run_id"],
                         "00000000-0000-0000-0000-000000000001")

    def _invoke_exact_after_postgres_miss(self, run_id, latest):
        module = "market_service.commands.nooa_cli_ext"
        settings = SimpleNamespace(database_url="pg", redis_url="redis",
                                   redis_key_prefix="test", redis_stream_maxlen=20)
        postgres = SimpleNamespace(connect=AsyncMock(), close=AsyncMock(),
                                   read_canonical_output=AsyncMock(return_value=None))
        redis = SimpleNamespace(read=AsyncMock(return_value=latest), close=AsyncMock())
        with patch(f"{module}._settings", return_value=settings), patch(
            f"{module}.PostgresRuntimeStore", return_value=postgres,
        ), patch(f"{module}.RedisRuntimeStore", return_value=redis):
            result = CliRunner().invoke(market_group, [
                "inference", "answer", "BTCUSDT", "--venue", "spot", "--run-id", run_id,
            ])
        redis.read.assert_awaited_once_with(
            "inference.latest", ids={"symbol": "BTCUSDT", "venue": "spot"},
        )
        return result

    def test_exact_run_postgres_miss_does_not_render_another_redis_run(self):
        result = self._invoke_exact_after_postgres_miss(
            "00000000-0000-0000-0000-000000000001",
            {"run_id": "00000000-0000-0000-0000-000000000002",
             "answer_text": "Answer for another run"})
        self.assertNotEqual(result.exit_code, 0)
        self.assertIn("no run record", result.output)
        self.assertNotIn("Answer for another run", result.output)

    def test_exact_run_postgres_miss_accepts_matching_redis_run(self):
        result = self._invoke_exact_after_postgres_miss(
            "00000000-0000-0000-0000-00000000000A",
            {"run_id": "00000000-0000-0000-0000-00000000000a",
             "answer_text": "Frozen answer for the exact run"})
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertEqual(result.output, "Frozen answer for the exact run\n")

    def test_malformed_run_id_is_a_click_error(self):
        result = CliRunner().invoke(market_group, [
            "inference", "answer", "BTCUSDT", "--venue", "spot", "--run-id", "nope",
        ])
        self.assertEqual(result.exit_code, 2, result.output)
        self.assertIn("expected a run UUID", result.output)

    def test_missing_run_record_is_an_honest_error(self):
        result = self._invoke(["inference", "answer", "ETHUSDT"], None)
        self.assertNotEqual(result.exit_code, 0)
        self.assertIn("no run record", result.output)

    def test_degraded_run_record_never_authors_an_answer(self):
        record = json.loads(json.dumps(self._record))
        record["interpretation"] = None
        record["answer_text"] = None
        result = self._invoke(["inference", "answer", "BTCUSDT"], record)
        self.assertNotEqual(result.exit_code, 0)
        self.assertIn("no authored answer", result.output)

    def test_retired_artifact_alias_is_rejected(self):
        # Pre-canonical read paths are removed: --artifact-id is no option.
        result = self._invoke(
            ["inference", "answer", "BTCUSDT", "--artifact-id", "x"],
            self._record)
        self.assertNotEqual(result.exit_code, 0)
        result = self._invoke(
            ["inference", "read", "BTCUSDT", "--artifact-id", "x"],
            self._record)
        self.assertNotEqual(result.exit_code, 0)

    def test_help_blesses_answer_vs_record_contract(self):
        def _flat(result):
            return " ".join(result.output.split())
        answer_help = CliRunner().invoke(
            market_group, ["inference", "answer", "--help"])
        self.assertIn("authoritative deliverable", _flat(answer_help))
        self.assertIn("inference read", _flat(answer_help))
        read_help = CliRunner().invoke(
            market_group, ["inference", "read", "--help"])
        self.assertIn("diagnostic record", _flat(read_help))
        self.assertIn("inference answer", _flat(read_help))


class RunRecordRoundTripTests(unittest.TestCase):
    def test_json_host_handoff_matches_exact_postgres_and_redis_readback(self):
        engine, store, postgres, _m = _authored_engine(_staged_narration("P6", final=True))
        settings = SimpleNamespace(symbols=("BTCUSDT",), venue="spot", database_url="pg",
                                   redis_url="redis", redis_key_prefix="test", redis_stream_maxlen=20)
        stored_pg, stored_redis = {}, {}

        async def write_pg(output):
            stored_pg[output.run_id] = output.to_json()
            return True

        async def write_redis(output):
            stored_redis["latest"] = output.to_json()
            return "projection-id"

        async def read_pg(symbol, run_id, *, venue):
            row = json.loads(stored_pg[run_id])
            row["run_id"] = UUID(row["run_id"])  # asyncpg returns a UUID, not text.
            return row

        async def read_redis(namespace, ids):
            self.assertEqual((namespace, ids), ("inference.latest", {"symbol": "BTCUSDT", "venue": "spot"}))
            return json.loads(stored_redis["latest"])

        engine.acquire_manual_wake = AsyncMock(return_value=(_wake(), {"decision": "fire"}))
        engine.close = AsyncMock()
        postgres.insert_canonical_output = postgres.update_canonical_output = write_pg
        store.publish_canonical_output = write_redis
        probe = SimpleNamespace(read=AsyncMock(return_value=["BTCUSDT"]), close=AsyncMock())
        pg_reader = SimpleNamespace(connect=AsyncMock(), close=AsyncMock(),
                                    read_canonical_output=AsyncMock(side_effect=read_pg))
        redis_reader = SimpleNamespace(read=AsyncMock(side_effect=read_redis), close=AsyncMock())
        cli = CliRunner()
        with (
            patch.object(inference_runner.Settings, "from_env", return_value=settings),
            patch.object(inference_runner, "RedisRuntimeStore", return_value=probe),
            patch.object(inference_runner, "_build_engine", new=AsyncMock(return_value=engine)),
            patch.object(nooa_cli_ext, "PostgresRuntimeStore", return_value=pg_reader),
            patch.object(nooa_cli_ext, "RedisRuntimeStore", return_value=redis_reader),
        ):
            run = cli.invoke(market_group, [
                "inference", "run", "BTCUSDT", "--venue", "spot", "--json",
            ])
            self.assertEqual(run.exit_code, 0, run.output)
            result = json.loads(run.stdout)
            run_id = result["run_id"]
            args = ["BTCUSDT", "--venue", "spot", "--run-id", run_id]
            answer = cli.invoke(market_group, ["inference", "answer", *args])
            pg = cli.invoke(market_group, ["inference", "read", *args])
            redis = cli.invoke(market_group, ["inference", "read", *args, "--redis-only"])

        for readback in (answer, pg, redis):
            self.assertEqual(readback.exit_code, 0, readback.output)
        self.assertEqual(result["cycle"]["terminal"], "settled")
        self.assertEqual(result["cycle"]["delivery"]["status"], "host_handoff")
        self.assertFalse(result["cycle"]["delivery"]["delivered"])
        frozen = result["record"]["answer_text"]
        self.assertEqual(result["answer"], frozen)
        self.assertEqual(result["cycle"]["answer"], frozen)
        self.assertEqual(answer.stdout_bytes, (frozen + "\n").encode())
        self.assertEqual(json.loads(pg.stdout), {"source": "postgres", "record": result["record"]})
        self.assertEqual(json.loads(redis.stdout), {"source": "redis", "record": result["record"]})
        self.assertIn("final_trace", result["cycle"]["persistence"])
        self.assertNotIn("final_trace", result["record"]["run_record"]["deterministic_state"]["persistence"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
