"""Probe tool tests — one tool, no live Redis or Postgres.

The probe is the only process that will hold data credentials, so its
contract is tested against a fake store: envelope shape, refusal semantics,
projection bounds, and the rule that a tool failure is an envelope rather
than an exception.
"""

from __future__ import annotations

import asyncio
import json
import os
import unittest
from typing import Any

from market_service.runtime import history, probe, surface

ENVELOPE_KEYS = {"tool", "status", "reason", "data", "null_fields", "budget_receipt"}


class FakeStore:
    """Minimal stand-in for RedisRuntimeStore.read()."""

    def __init__(self, payloads: dict[str, Any] | None = None,
                 fail: set[str] | None = None) -> None:
        self.payloads = payloads or {}
        self.fail = fail or set()
        self.calls: list[tuple[str, dict[str, Any], Any]] = []

    async def read(self, namespace: str, *, ids: dict[str, Any],
                   count: int | None = None, **_: Any) -> Any:
        self.calls.append((namespace, dict(ids), count))
        if namespace in self.fail:
            raise RuntimeError("plane unavailable")
        return self.payloads.get(namespace)

    async def close(self) -> None:
        return None


PAYLOADS: dict[str, Any] = {
    "substrate.tape": {
        "symbol": "SOLUSDT", "substrate": "tape", "computed_at_ms": 1_700_000_000_000,
        "regime": "balanced", "cvd_1m": 12_345.5, "nested": {"a": 1, "b": {"c": 2}},
        "trades": [{"p": 1}, {"p": 2}, {"p": 3}],
    },
    "inference.latest": {
        "symbol": "SOLUSDT", "status": "validated", "terminal": "settled",
        "generated_at": "2026-01-01T00:00:00+00:00",
    },
    "raw.stream": [{"observed_at_ms": 1_700_000_000_000, "price": 101.5}],
}


def run(coro):
    return asyncio.run(coro)


def assert_envelope(case: unittest.TestCase, envelope: dict[str, Any]) -> None:
    case.assertEqual(set(envelope), ENVELOPE_KEYS)
    case.assertIn(envelope["status"], {"ok", "empty", "refused", "error"})
    json.dumps(envelope)  # strictly serializable


class RedisReadTests(unittest.TestCase):
    def test_readable_namespace_returns_payload_and_age(self):
        envelope = run(probe.dispatch(
            "ns.read", {"namespace": "substrate.tape", "symbol": "solusdt"},
            store=FakeStore(PAYLOADS)))
        assert_envelope(self, envelope)
        self.assertEqual(envelope["status"], "ok")
        self.assertEqual(envelope["data"]["namespace"], "substrate.tape")
        self.assertEqual(envelope["data"]["symbol"], "SOLUSDT")
        self.assertEqual(envelope["data"]["source"], "redis-live")
        self.assertIn("regime", envelope["data"]["payload"])
        self.assertIsNotNone(envelope["data"]["age_ms"])

    def test_interpretation_is_readable(self):
        envelope = run(probe.dispatch(
            "ns.read", {"namespace": "inference.latest", "symbol": "SOLUSDT"},
            store=FakeStore(PAYLOADS)))
        self.assertEqual(envelope["status"], "ok")
        self.assertEqual(envelope["data"]["payload"]["status"], "validated")

    def test_raw_stream_is_readable_and_bounded(self):
        store = FakeStore(PAYLOADS)
        envelope = run(probe.dispatch(
            "ns.read", {"namespace": "raw.stream", "symbol": "SOLUSDT", "count": 9999},
            store=store))
        self.assertEqual(envelope["status"], "ok")
        self.assertEqual(store.calls[0][2], probe.MAX_COUNT)

    def test_closed_namespace_is_refused_with_the_reason(self):
        envelope = run(probe.dispatch(
            "ns.read", {"namespace": "governance.latest", "symbol": "SOLUSDT"},
            store=FakeStore()))
        assert_envelope(self, envelope)
        self.assertEqual(envelope["status"], "refused")
        self.assertIn("Governance", envelope["reason"])
        self.assertTrue(envelope["data"]["refused"])

    def test_unknown_namespace_is_refused(self):
        envelope = run(probe.dispatch(
            "ns.read", {"namespace": "market.wall_history", "symbol": "SOLUSDT"},
            store=FakeStore()))
        self.assertEqual(envelope["status"], "refused")
        self.assertIn("no such namespace", envelope["reason"])

    def test_missing_namespace_is_an_error_envelope(self):
        envelope = run(probe.dispatch("ns.read", {"symbol": "SOLUSDT"},
                                      store=FakeStore()))
        self.assertEqual(envelope["status"], "error")
        self.assertIn("namespace", envelope["reason"])

    def test_namespace_with_no_data_is_empty_not_error(self):
        envelope = run(probe.dispatch(
            "ns.read", {"namespace": "analysis.stage", "symbol": "SOLUSDT"},
            store=FakeStore()))
        self.assertEqual(envelope["status"], "empty")
        self.assertIsNone(envelope["data"]["payload"])

    def test_a_store_failure_becomes_an_error_envelope(self):
        class Exploding:
            async def read(self, *_a, **_k):
                raise RuntimeError("redis down")

        envelope = run(probe.dispatch("ns.read",
                                      {"namespace": "substrate.tape",
                                       "symbol": "SOLUSDT"},
                                      store=Exploding()))
        assert_envelope(self, envelope)
        self.assertEqual(envelope["status"], "error")
        self.assertIn("redis down", envelope["reason"])


class SurfaceNamespaceTests(unittest.TestCase):
    def test_surface_namespace_lists_the_declaration(self):
        envelope = run(probe.dispatch("ns.read",
                                      {"namespace": probe.SURFACE_NAMESPACE}))
        assert_envelope(self, envelope)
        self.assertEqual(envelope["status"], "ok")
        data = envelope["data"]
        self.assertIn("inference.latest", data["redis"]["readable"])
        self.assertIn("raw.stream", data["redis"]["readable"])
        self.assertIn("governance.latest", data["redis"]["closed"])
        self.assertEqual(data["unclassified"], [])

    def test_surface_needs_no_symbol(self):
        envelope = run(probe.dispatch("ns.read",
                                      {"namespace": probe.SURFACE_NAMESPACE}))
        self.assertEqual(envelope["status"], "ok")


class PostgresReadTests(unittest.TestCase):
    def test_series_rows_are_projected_to_scalars(self):
        rows = [{
            "run_id": "r-1", "status": "validated",
            "generated_at": "2026-01-01T00:00:00",
            "answer": {"headline": "up", "detail": {"n": 2}},
        }]

        async def fake(*_a, **_k):
            return rows

        envelope = run(probe.dispatch(
            "ns.read", {"namespace": "runs", "symbol": "SOLUSDT"},
            history_fetch=fake))
        assert_envelope(self, envelope)
        self.assertEqual(envelope["status"], "ok")
        self.assertEqual(envelope["data"]["source"], "postgres-durable")
        self.assertEqual(envelope["data"]["rows"][0]["answer.headline"], "up")

    def test_unavailable_history_is_an_error_envelope(self):
        async def boom(*_a, **_k):
            raise history.HistoryUnavailable("READER_DATABASE_URL is not set")

        envelope = run(probe.dispatch(
            "ns.read", {"namespace": "runs", "symbol": "SOLUSDT"},
            history_fetch=boom))
        assert_envelope(self, envelope)
        self.assertEqual(envelope["status"], "error")
        self.assertIn("READER_DATABASE_URL", envelope["reason"])

    def test_substrate_series_passes_the_worker_name(self):
        seen: dict = {}

        async def fake(_series, _symbol, **kwargs):
            seen.update(kwargs)
            return []

        run(probe.dispatch(
            "ns.read", {"namespace": "substrate", "symbol": "SOLUSDT",
                        "substrate": "tape"},
            history_fetch=fake))
        self.assertEqual(seen["substrate"], "tape")


class DispatchTests(unittest.TestCase):
    def test_unknown_tool_is_an_envelope(self):
        envelope = run(probe.dispatch("market.nope"))
        self.assertEqual(envelope["status"], "error")
        self.assertIn("unknown tool", envelope["reason"])

    def test_the_only_tool_is_ns_read(self):
        self.assertEqual(probe.TOOL_NAMES, ("ns.read",))
        self.assertEqual([t["name"] for t in surface.tool_schemas()], ["ns.read"])


class HistoryModuleTests(unittest.TestCase):
    def test_limit_is_clamped(self):
        self.assertEqual(history.clamp_limit(0), 1)
        self.assertEqual(history.clamp_limit(9999), history.MAX_ROWS)
        self.assertEqual(history.clamp_limit("nope"), history.DEFAULT_ROWS)

    def test_reader_url_never_falls_back_to_the_writer_url(self):
        old_r = os.environ.pop("READER_DATABASE_URL", None)
        old_d = os.environ.get("DATABASE_URL")
        os.environ["DATABASE_URL"] = "postgresql://admin:secret@postgres/db"
        try:
            with self.assertRaises(history.HistoryUnavailable):
                history.reader_url()
        finally:
            os.environ.pop("DATABASE_URL", None)
            if old_d is not None:
                os.environ["DATABASE_URL"] = old_d
            if old_r is not None:
                os.environ["READER_DATABASE_URL"] = old_r

    def test_unknown_series_is_rejected_before_connecting(self):
        with self.assertRaises(ValueError):
            asyncio.run(history.fetch("nope", "SOLUSDT", url="postgresql://x/y"))


class ProjectionTests(unittest.TestCase):
    def test_scalars_caps_lists_and_depth(self):
        projected = probe.scalars({"a": 1, "b": [1, 2, 3], "c": {"d": {"e": {"f": 1}}}})
        self.assertEqual(projected["a"], 1)
        self.assertEqual(projected["b"], "[3 items]")
        self.assertEqual(projected["c.d.e"], "{…}")

    def test_scalars_caps_field_count(self):
        self.assertLessEqual(len(probe.scalars({f"k{i}": i for i in range(100)})), 24)

    def test_scalars_truncates_long_strings(self):
        self.assertLessEqual(len(probe.scalars({"blob": "x" * 500})["blob"]), 120)


class CliAliasTests(unittest.TestCase):
    def test_short_alias_parses(self):
        from market_service.commands import probe_cli

        args = probe_cli.build_parser().parse_args(
            ["read", "--namespace", "runs", "--symbol", "SOLUSDT"])
        self.assertEqual(args.tool, "read")

    def test_list_is_a_command(self):
        from market_service.commands import probe_cli

        self.assertEqual(probe_cli.main(["list"]), 0)


if __name__ == "__main__":
    unittest.main()


class ViewModeTests(unittest.TestCase):
    """A read must be citable, not a 123k blob that collapses to a preview."""

    def test_dict_payload_is_projected_by_default(self):
        store = FakeStore({"inference.latest": {
            "status": "validated", "answer": {"headline": "up"},
            "deep": {"a": {"b": {"c": 1}}},
        }})
        envelope = run(probe.dispatch(
            "ns.read", {"namespace": "inference.latest", "symbol": "SOLUSDT"},
            store=store))
        self.assertEqual(envelope["status"], "ok")
        self.assertEqual(envelope["data"]["mode"], "view")
        self.assertEqual(envelope["data"]["payload"]["answer.headline"], "up")
        self.assertLess(envelope["budget_receipt"]["chars"], 8000)

    def test_full_mode_returns_the_payload_whole(self):
        store = FakeStore({"inference.latest": {"status": "validated"}})
        envelope = run(probe.dispatch(
            "ns.read", {"namespace": "inference.latest", "symbol": "SOLUSDT",
                        "mode": "full"},
            store=store))
        self.assertEqual(envelope["data"]["mode"], "full")
        self.assertEqual(envelope["data"]["payload"]["status"], "validated")

    def test_stream_entries_are_projected_per_entry(self):
        store = FakeStore({"raw.stream": [
            {"observed_at_ms": 1, "trades_normalized": [{"p": 1}]},
            {"observed_at_ms": 2, "trades_normalized": [{"p": 2}]},
        ]})
        envelope = run(probe.dispatch(
            "ns.read", {"namespace": "raw.stream", "symbol": "SOLUSDT", "count": 2},
            store=store))
        payload = envelope["data"]["payload"]
        self.assertEqual(len(payload), 2)
        self.assertEqual(payload[0]["trades_normalized"], "[1 items]")
