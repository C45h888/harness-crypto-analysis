"""Read-surface declaration tests.

The declaration is the only thing standing between "the agent may read this"
and "the agent guesses at key names". These tests pin it to the store's own
``NAMESPACES`` table and to the tables the migrations actually leave behind,
so a new namespace or table fails the suite until someone classifies it.

This is the guard that the phantom ``market.wall_history`` tool never had: a
name advertised to the model with no plane behind it.
"""

from __future__ import annotations

import json
import re
import unittest
from pathlib import Path

from market_service.runtime.redis_store import (
    ANALYSIS_NAMES,
    NAMESPACES,
    SUBSTRATE_NAMES,
)
from market_service.runtime import surface

_REPO = Path(__file__).resolve().parents[1]

_CREATE = re.compile(r"CREATE TABLE IF NOT EXISTS\s+([a-z_]+)")
_DROP = re.compile(r"DROP TABLE IF EXISTS\s+([a-z_]+)")


def _tables_after_migrations() -> set[str]:
    """Replay CREATE/DROP across the migration history."""
    live: set[str] = set()
    # The init script is the baseline (it runs at initdb, before `alembic
    # upgrade head`); the migrations replay on top of it.
    sources = sorted((_REPO / "db" / "init").glob("*.sql"))
    sources += sorted((_REPO / "alembic" / "versions").glob("*.py"))
    for path in sources:
        text = path.read_text(encoding="utf-8", errors="ignore")
        if path.suffix == ".py":
            # Replay the migration's up-path only: ``downgrade()`` drops what
            # ``upgrade()`` created, so scanning the whole file cancels out.
            text = text.split("def downgrade", 1)[0]
        for name in _CREATE.findall(text):
            live.add(name)
        for name in _DROP.findall(text):
            live.discard(name)
    return live


class DeclarationShapeTests(unittest.TestCase):
    def test_nothing_is_unclassified(self):
        self.assertEqual(surface.validate(), [])

    def test_every_worker_projection_is_readable(self):
        readable = surface.readable_redis_ids()
        for name in SUBSTRATE_NAMES:
            self.assertIn(f"substrate.{name}", readable)
        for name in ANALYSIS_NAMES:
            self.assertIn(f"analysis.{name}", readable)

    def test_readable_count_matches_the_families(self):
        # 12 substrate + 6 analysis + 4 declared extras.
        self.assertEqual(len(surface.readable_redis_ids()), len(SUBSTRATE_NAMES) + len(ANALYSIS_NAMES) + 4)

    def test_history_and_heartbeats_are_not_readable(self):
        readable = surface.readable_redis_ids()
        for name in SUBSTRATE_NAMES:
            self.assertNotIn(f"substrate.{name}.events", readable)
            self.assertNotIn(f"substrate.{name}.supervisor", readable)
        for name in ANALYSIS_NAMES:
            self.assertNotIn(f"analysis.{name}.events", readable)
            self.assertNotIn(f"analysis.{name}.supervisor", readable)

    def test_raw_and_book_are_closed(self):
        readable = surface.readable_redis_ids()
        for ns_id in ("raw.latest", "raw.stream", "micro.raw", "micro.book",
                      "micro.events", "micro.status.events"):
            self.assertNotIn(ns_id, readable)

    def test_the_other_planes_are_closed(self):
        readable = surface.readable_redis_ids()
        for ns_id in ("inference.latest", "inference.stream",
                      "governance.latest", "governance.stream",
                      "telemetry.events", "agent.artifacts",
                      "poller.active", "poller.status"):
            self.assertNotIn(ns_id, readable)

    def test_every_closed_namespace_carries_a_reason(self):
        for item in surface.closed_redis_namespaces():
            self.assertTrue(item["reason"].strip(), item)
            self.assertNotEqual(item["reason"], "unclassified", item)

    def test_readable_and_closed_partition_the_store(self):
        readable = surface.readable_redis_ids()
        closed = {item["id"] for item in surface.closed_redis_namespaces()}
        self.assertEqual(readable | closed, set(NAMESPACES))
        self.assertFalse(readable & closed)


class RefusalTests(unittest.TestCase):
    def test_readable_namespace_resolves_to_its_spec(self):
        spec = surface.require_readable("substrate.tape")
        self.assertEqual(spec.id, "substrate.tape")

    def test_closed_namespace_is_refused_with_the_reason(self):
        with self.assertRaises(surface.SurfaceRefusal) as ctx:
            surface.require_readable("raw.latest")
        self.assertIn("Unnormalised", ctx.exception.reason)
        self.assertEqual(ctx.exception.to_dict()["namespace"], "raw.latest")

    def test_inference_is_refused_for_the_interpretation_reason(self):
        with self.assertRaises(surface.SurfaceRefusal) as ctx:
            surface.require_readable("inference.latest")
        self.assertIn("past answer", ctx.exception.reason)

    def test_unknown_namespace_is_refused(self):
        with self.assertRaises(surface.SurfaceRefusal) as ctx:
            surface.require_readable("market.wall_history")
        self.assertIn("no such namespace", ctx.exception.reason)


class PostgresClassificationTests(unittest.TestCase):
    def test_the_declared_tables_are_the_ones_the_migrations_leave(self):
        self.assertEqual(_tables_after_migrations(), set(surface.KNOWN_POSTGRES_TABLES))

    def test_dropped_tables_are_not_declared(self):
        for dead in ("market_run", "wall_snapshot", "keystone_history",
                     "inference_artifact", "signal_event", "market_snapshot"):
            self.assertNotIn(dead, surface.KNOWN_POSTGRES_TABLES)

    def test_three_series_are_readable(self):
        self.assertEqual(
            [series for series, _, _ in surface.READABLE_POSTGRES],
            ["runs", "substrate", "evidence"],
        )

    def test_every_closed_table_has_a_reason(self):
        for table, reason in surface.CLOSED_POSTGRES:
            self.assertTrue(reason.strip(), table)


class ToolContractTests(unittest.TestCase):
    def test_five_tools_named_once(self):
        names = [tool["name"] for tool in surface.tool_schemas()]
        self.assertEqual(
            names,
            ["market.surface", "market.availability", "market.snapshot",
             "market.read", "market.history"],
        )
        self.assertEqual(len(names), len(set(names)))

    def test_every_tool_has_an_object_schema(self):
        for tool in surface.tool_schemas():
            self.assertIsInstance(tool["parameters"], dict, tool["name"])
            self.assertEqual(tool["parameters"]["type"], "object")

    def test_read_enum_is_generated_from_the_declaration(self):
        read = next(t for t in surface.tool_schemas() if t["name"] == "market.read")
        enum = read["parameters"]["properties"]["namespace"]["enum"]
        self.assertEqual(set(enum), set(surface.readable_redis_ids()))

    def test_history_enum_is_generated_from_the_declaration(self):
        history = next(t for t in surface.tool_schemas() if t["name"] == "market.history")
        enum = history["parameters"]["properties"]["series"]["enum"]
        self.assertEqual(enum, [series for series, _, _ in surface.READABLE_POSTGRES])

    def test_schemas_are_json_serializable(self):
        json.dumps(surface.tool_schemas())


class PromptRenderingTests(unittest.TestCase):
    def test_prompt_names_both_sources(self):
        text = surface.prompt_section()
        self.assertIn("Redis live projections", text)
        self.assertIn("Postgres durable series", text)
        self.assertIn("substrate.tape", text)
        self.assertIn("runs", text)
        self.assertIn("evidence", text)

    def test_prompt_marks_closed_families(self):
        text = surface.prompt_section()
        self.assertIn("CLOSED", text)
        self.assertIn("raw.*", text)
        self.assertIn("inference.*", text)

    def test_prompt_respects_the_char_cap(self):
        for cap in (600, 1200, 4000):
            self.assertLessEqual(len(surface.prompt_section(max_chars=cap)), cap)

    def test_prompt_is_deterministic(self):
        self.assertEqual(surface.prompt_section(), surface.prompt_section())


class ManifestTests(unittest.TestCase):
    def test_surface_is_json_safe_and_sound(self):
        payload = surface.surface()
        self.assertEqual(payload["unclassified"], [])
        json.dumps(payload)

    def test_describe_reports_the_tool_names(self):
        described = surface.describe()
        self.assertEqual(len(described["tools"]), 5)
        self.assertEqual(described["unclassified"], [])


if __name__ == "__main__":
    unittest.main()
