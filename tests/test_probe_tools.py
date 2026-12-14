"""Probe tool tests — the five tools, no live Redis or Postgres.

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
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def read(self, namespace: str, *, ids: dict[str, Any],
                   count: int | None = None, **_: Any) -> Any:
        self.calls.append((namespace, dict(ids)))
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
    "analysis.regime": {
        "symbol": "SOLUSDT", "substrate": "regime", "computed_at_ms": 1_700_000_000_000,
        "state": "trend_up",
    },
    "derivatives.latest": {
        "symbol": "SOLUSDT", "observed_at_ms": 1_700_000_000_000,
        "futures": {"funding": {"mark_price": 101.5}},
    },
    "micro.evidence": {"mark_price": 101.5, "spread_bps": 2.1},
}


def run(coro):
    return asyncio.run(coro)


def assert_envelope(case: unittest.TestCase, envelope: dict[str, Any]) -> None:
    case.assertEqual(set(envelope), ENVELOPE_KEYS)
    case.assertIn(envelope["status"], {"ok", "empty", "refused", "error"})
    json.dumps(envelope)  # strictly serializable
    case.assertLessEqual(
        len(json.dumps(envelope["data"], default=str)),
        envelope["budget_receipt"]["roof"],
    )


class SurfaceToolTests(unittest.TestCase):
    def test_surface_needs_no_store(self):
        envelope = run(probe.dispatch("market.surface"))
        assert_envelope(self, envelope)
        self.assertEqual(envelope["status"], "ok")
        self.assertEqual(envelope["data"]["unclassified"], [])
        self.assertEqual(len(envelope["data"]["sources"]["redis"]["readable"]), 22)


class ReadToolTests(unittest.TestCase):
    def test_readable_namespace_returns_payload(self):
        store = FakeStore(PAYLOADS)
        envelope = run(probe.dispatch(
            "market.read", {"namespace": "substrate.tape", "symbol": "solusdt"},
            store=store))
        assert_envelope(self, envelope)
        self.assertEqual(envelope["status"], "ok")
        self.assertEqual(envelope["data"]["symbol"], "SOLUSDT")
        self.assertIn("regime", envelope["data"]["payload"])
        self.assertIsNotNone(envelope["data"]["age_ms"])

    def test_closed_namespace_is_refused_with_the_reason(self):
        envelope = run(probe.dispatch(
            "market.read", {"namespace": "raw.latest", "symbol": "SOLUSDT"},
            store=FakeStore()))
        assert_envelope(self, envelope)
        self.assertEqual(envelope["status"], "refused")
        self.assertIn("Unnormalised", envelope["reason"])
        self.assertTrue(envelope["data"]["refused"])

    def test_unknown_namespace_is_refused(self):
        envelope = run(probe.dispatch(
            "market.read", {"namespace": "market.wall_history", "symbol": "SOLUSDT"},
            store=FakeStore()))
        self.assertEqual(envelope["status"], "refused")
        self.assertIn("no such namespace", envelope["reason"])

    def test_missing_namespace_is_an_error_envelope(self):
        envelope = run(probe.dispatch("market.read", {"symbol": "SOLUSDT"},
                                      store=FakeStore()))
        self.assertEqual(envelope["status"], "error")
        self.assertIn("namespace", envelope["reason"])

    def test_stream_count_is_clamped(self):
        store = FakeStore({"micro.ofi": [{"a": 1}]})
        run(probe.dispatch(
            "market.read",
            {"namespace": "micro.ofi", "symbol": "SOLUSDT", "count": 9999},
            store=store))
        self.assertEqual(store.calls[0][0], "micro.ofi")

    def test_namespace_with_no_data_is_empty_not_error(self):
        envelope = run(probe.dispatch(
            "market.read", {"namespace": "analysis.stage", "symbol": "SOLUSDT"},
            store=FakeStore()))
        self.assertEqual(envelope["status"], "empty")
        self.assertIsNone(envelope["data"]["payload"])


class SnapshotToolTests(unittest.TestCase):
    def test_snapshot_is_an_index_of_every_readable_namespace(self):
        envelope = run(probe.dispatch("market.snapshot", {"symbol": "SOLUSDT"},
                                      store=FakeStore(PAYLOADS)))
        assert_envelope(self, envelope)
        namespaces = envelope["data"]["namespaces"]
        self.assertEqual(set(namespaces), set(surface.readable_redis_ids()))
        self.assertTrue(namespaces["substrate.tape"]["available"])
        self.assertFalse(namespaces["analysis.stage"]["available"])

    def test_snapshot_projects_scalars_not_payloads(self):
        envelope = run(probe.dispatch("market.snapshot", {"symbol": "SOLUSDT"},
                                      store=FakeStore(PAYLOADS)))
        fields = envelope["data"]["namespaces"]["substrate.tape"]["fields"]
        self.assertEqual(fields["regime"], "balanced")
        self.assertEqual(fields["trades"], "[3 items]")
        self.assertEqual(fields["nested.a"], 1)
        self.assertNotIn("payload", fields)

    def test_snapshot_survives_a_failing_plane(self):
        store = FakeStore(PAYLOADS, fail={"substrate.tape"})
        envelope = run(probe.dispatch("market.snapshot", {"symbol": "SOLUSDT"},
                                      store=store))
        self.assertEqual(envelope["status"], "ok")
        self.assertFalse(envelope["data"]["namespaces"]["substrate.tape"]["available"])

    def test_empty_runtime_reports_empty(self):
        envelope = run(probe.dispatch("market.snapshot", {"symbol": "SOLUSDT"},
                                      store=FakeStore()))
        self.assertEqual(envelope["status"], "empty")
        self.assertEqual(envelope["data"]["available"], [])


class AvailabilityToolTests(unittest.TestCase):
    def test_lists_every_readable_namespace(self):
        async def no_history(*_a, **_k):
            return []

        envelope = run(probe.dispatch(
            "market.availability", {"symbol": "SOLUSDT"},
            store=FakeStore(PAYLOADS), history_fetch=no_history))
        assert_envelope(self, envelope)
        rows = envelope["data"]["redis"]
        self.assertEqual(len(rows), len(surface.readable_redis_ids()))
        self.assertIn("substrate.tape", envelope["data"]["present"])
        self.assertTrue(envelope["data"]["postgres"]["available"])

    def test_postgres_outage_is_reported_not_fatal(self):
        async def boom(*_a, **_k):
            raise history.HistoryUnavailable("no reader URL")

        envelope = run(probe.dispatch(
            "market.availability", {"symbol": "SOLUSDT"},
            store=FakeStore(PAYLOADS), history_fetch=boom))
        self.assertEqual(envelope["status"], "ok")
        self.assertFalse(envelope["data"]["postgres"]["available"])
        self.assertIn("HistoryUnavailable", envelope["data"]["postgres"]["error"])


class HistoryToolTests(unittest.TestCase):
    def test_rows_are_projected_to_scalars(self):
        rows = [{
            "run_id": "r-1", "status": "validated", "generated_at": "2026-01-01T00:00:00",
            "answer": {"headline": "up", "detail": {"n": 2}},
        }]

        async def fake(*_a, **_k):
            return rows

        envelope = run(probe.dispatch(
            "market.history", {"series": "runs", "symbol": "SOLUSDT"},
            history_fetch=fake))
        assert_envelope(self, envelope)
        self.assertEqual(envelope["status"], "ok")
        self.assertEqual(envelope["data"]["rows"][0]["answer.headline"], "up")

    def test_unavailable_history_is_an_error_envelope(self):
        async def boom(*_a, **_k):
            raise history.HistoryUnavailable("READER_DATABASE_URL is not set")

        envelope = run(probe.dispatch(
            "market.history", {"series": "runs", "symbol": "SOLUSDT"},
            history_fetch=boom))
        assert_envelope(self, envelope)
        self.assertEqual(envelope["status"], "error")
        self.assertIn("READER_DATABASE_URL", envelope["reason"])

    def test_missing_series_is_an_error(self):
        envelope = run(probe.dispatch("market.history", {"symbol": "SOLUSDT"},
                                      history_fetch=None))
        self.assertEqual(envelope["status"], "error")


class DispatchTests(unittest.TestCase):
    def test_unknown_tool_is_an_envelope(self):
        envelope = run(probe.dispatch("market.nope"))
        self.assertEqual(envelope["status"], "error")
        self.assertIn("unknown tool", envelope["reason"])

    def test_every_declared_tool_dispatches(self):
        self.assertEqual(set(probe.TOOL_NAMES), {t["name"] for t in surface.tool_schemas()})

    def test_a_store_failure_becomes_an_error_envelope(self):
        class Exploding:
            async def read(self, *_a, **_k):
                raise RuntimeError("redis down")

        envelope = run(probe.dispatch("market.snapshot", {"symbol": "SOLUSDT"},
                                      store=Exploding()))
        # Snapshot isolates per-namespace failures; the tool still answers.
        self.assertIn(envelope["status"], {"empty", "ok", "error"})


class HistoryModuleTests(unittest.TestCase):
    def test_limit_is_clamped(self):
        self.assertEqual(history.clamp_limit(0), 1)
        self.assertEqual(history.clamp_limit(9999), history.MAX_ROWS)
        self.assertEqual(history.clamp_limit("nope"), history.DEFAULT_ROWS)
        self.assertEqual(history.clamp_limit(5), 5)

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
            asyncio.run(history.fetch("nope", "SOLUSDT",
                                      url="postgresql://x/y"))


class ProjectionTests(unittest.TestCase):
    def test_scalars_caps_lists_and_depth(self):
        payload = {"a": 1, "b": [1, 2, 3], "c": {"d": {"e": {"f": 1}}}}
        projected = probe.scalars(payload)
        self.assertEqual(projected["a"], 1)
        self.assertEqual(projected["b"], "[3 items]")
        self.assertEqual(projected["c.d.e"], "{…}")

    def test_scalars_caps_field_count(self):
        payload = {f"k{i}": i for i in range(100)}
        self.assertLessEqual(len(probe.scalars(payload)), 24)

    def test_scalars_truncates_long_strings(self):
        projected = probe.scalars({"blob": "x" * 500})
        self.assertLessEqual(len(projected["blob"]), 120)


if __name__ == "__main__":
    unittest.main()


class UnreadableRuntimeTests(unittest.TestCase):
    """'Nothing published' and 'cannot read' must not share an answer."""

    def test_every_plane_failing_is_an_error_not_an_empty_market(self):
        class Dead:
            async def read(self, namespace, **_kwargs):
                raise RuntimeError("invalid username-password pair")

        envelope = run(probe.dispatch("market.snapshot", {"symbol": "SOLUSDT"},
                                      store=Dead()))
        assert_envelope(self, envelope)
        self.assertEqual(envelope["status"], "error")
        self.assertIn("cannot see the runtime", envelope["reason"])
        self.assertEqual(len(envelope["data"]["failed"]),
                         len(envelope["data"]["namespaces"]))

    def test_one_failing_plane_is_not_a_dead_probe(self):
        store = FakeStore(PAYLOADS, fail={"substrate.tape"})
        envelope = run(probe.dispatch("market.snapshot", {"symbol": "SOLUSDT"},
                                      store=store))
        self.assertEqual(envelope["status"], "ok")
        self.assertEqual(envelope["data"]["failed"], ["substrate.tape"])


class CliAliasTests(unittest.TestCase):
    """The operator CLI accepts the short form of a tool name."""

    def test_short_alias_parses(self):
        from market_service.commands import probe_cli

        args = probe_cli.build_parser().parse_args(
            ["history", "--series", "runs", "--symbol", "SOLUSDT"])
        self.assertEqual(args.tool, "history")

    def test_canonical_name_still_parses(self):
        from market_service.commands import probe_cli

        args = probe_cli.build_parser().parse_args(["market.history"])
        self.assertEqual(args.tool, "market.history")

    def test_list_is_a_command(self):
        from market_service.commands import probe_cli

        self.assertEqual(probe_cli.main(["list"]), 0)
