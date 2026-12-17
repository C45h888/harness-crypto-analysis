"""Gap workers — the domains that had a pure module but no projecting owner.

Covers the workers added by the gold decomposition: the analysis-plane
``path_absorption``, ``auction`` and ``floor_ledger``, and the
calculation-plane ``ofi_windows`` and ``absorption`` aggregators. Pure modules
are tested directly; worker compute/probe paths run on stub instances so no
store, network or cadence is involved.
"""

from __future__ import annotations

import unittest
from typing import Any

from market_service.analysis.floor_ledger import build_floor_entry, mechanical_class
from market_service.analysis_worker.auction_worker import AuctionWorker
from market_service.analysis_worker.floor_ledger_worker import FloorLedgerWorker
from market_service.analysis_worker.path_absorption_worker import PathAbsorptionWorker
from market_service.calculations.substrates.absorption import absorption_and_walls
from market_service.calculations.substrates.ofi_windows import ofi_windows
from market_service.substrate_worker.absorption_worker import AbsorptionWorker
from market_service.substrate_worker.ofi_windows_worker import OfiWindowsWorker


def _stub(cls, **attrs):
    worker = object.__new__(cls)
    worker.symbol = "SOLUSDT"
    worker.ws_venue = "futures"
    for key, value in attrs.items():
        setattr(worker, key, value)
    return worker


def _book(mid: float, levels: int = 20, qty: float = 10.0) -> dict[str, Any]:
    return {
        "bids": [[mid - 0.01 * i, qty] for i in range(1, levels + 1)],
        "asks": [[mid + 0.01 * i, qty] for i in range(1, levels + 1)],
    }


def _density_dep(keystone: float = 99.0) -> dict[str, Any]:
    return {
        "output": {
            "fut_keystone": {"keystone": keystone},
            "spot_keystone": {"keystone": keystone - 0.1},
            "fut_top_density_bids": [{"price": 99.5, "window_qty": 4000.0}],
            "magnet_clusters": {"count": 2},
        },
    }


class OfiWindowsTests(unittest.TestCase):
    def test_windows_and_spikes(self):
        rows = [
            {"ofi": 1.0, "average_depth": 10.0, "mid_start": 100.0,
             "mid_end": 100.1, "start_ts_ms": 1_000, "end_ts_ms": 11_000},
            {"ofi": -2.0, "average_depth": 30.0, "mid_start": 100.1,
             "mid_end": 100.0, "start_ts_ms": 11_000, "end_ts_ms": 21_000},
        ]
        result = ofi_windows(rows)
        self.assertIsNotNone(result)
        self.assertEqual(result["count"], 2)
        self.assertEqual(result["interval_s"], 10.0)
        self.assertEqual(result["flips"], 1)
        self.assertTrue(result["windows"])
        self.assertEqual(len(result["spikes"]), 1)

    def test_empty_rows_are_null(self):
        self.assertIsNone(ofi_windows([]))
        self.assertIsNone(ofi_windows([{"nonsense": 1}]))

    def test_worker_compute_publishes_newest_stamp(self):
        worker = _stub(OfiWindowsWorker)
        evidence = {"ofi_rows": [
            {"ofi": 1.0, "average_depth": 10.0, "mid_start": 100.0, "mid_end": 100.1,
             "start_ts_ms": 1_000, "end_ts_ms": 11_000},
        ], "micro_status": {"ofi_interval_seconds": 10}}
        out = OfiWindowsWorker.compute(worker, evidence, 20)
        self.assertEqual(out["newest_end_ts_ms"], 11_000)

    def test_worker_probe_is_quiet_without_rows(self):
        worker = _stub(OfiWindowsWorker)
        decision = OfiWindowsWorker.probe(worker, {"ofi_rows": []}, None, 0)
        self.assertFalse(decision.fired)


class AbsorptionTests(unittest.TestCase):
    def test_empty_tape_is_null(self):
        self.assertIsNone(absorption_and_walls([], symbol="SOLUSDT", venue="futures"))
        self.assertIsNone(absorption_and_walls(None, symbol="SOLUSDT", venue="futures"))

    def test_undecodable_payloads_are_null(self):
        self.assertIsNone(
            absorption_and_walls([{"nonsense": True}], symbol="SOLUSDT", venue="futures"))

    def test_worker_compute_null_without_events(self):
        worker = _stub(AbsorptionWorker)
        self.assertEqual(
            AbsorptionWorker.compute(worker, {"event_payloads": []}, 20), {})


class FloorLedgerTests(unittest.TestCase):
    def test_mechanical_classes(self):
        self.assertEqual(mechanical_class(-0.5), "A.CAPITULATION")
        self.assertEqual(mechanical_class(0.6), "B.ROTATION_UP_CONFIRMED")
        self.assertEqual(mechanical_class(0.4), "B.ROTATION_UP_WARN")
        self.assertEqual(mechanical_class(0.1), "C.STABLE")
        self.assertIsNone(mechanical_class(None))

    def test_entry_without_prior_is_unknown(self):
        entry = build_floor_entry(captured_at_ms=1_700_000_000_000,
                                  symbol="SOLUSDT", top1=100.0)
        self.assertIsNone(entry["mechanical_cls"])
        self.assertEqual(entry["effective_label"], "UNKNOWN")
        self.assertIsNone(entry["prior_age_min"])

    def test_entry_with_prior_labels_rotation(self):
        entry = build_floor_entry(
            captured_at_ms=1_700_000_000_000, symbol="SOLUSDT", top1=100.6,
            prior_top1=100.0, prior_captured_at_ms=1_699_999_400_000,
            keystone_fut=99.2, prior_keystone_fut=99.0,
        )
        self.assertEqual(entry["mechanical_cls"], "B.ROTATION_UP_CONFIRMED")
        self.assertIn("KEYSTONE ROTATION UP", entry["effective_label"])
        self.assertAlmostEqual(entry["prior_age_min"], 10.0, places=3)
        self.assertFalse(entry["stale_prior_exception"])

    def test_worker_appends_to_the_ledger(self):
        worker = _stub(FloorLedgerWorker)
        evidence = {
            "observed_at_ms": 1_700_000_000_000,
            "futures": {"order_book": _book(100.0)},
            "spot": {"order_book": _book(100.0)},
            "substrate_dependencies": {"density": _density_dep()},
            "own_last_output": {
                "entry": {"top1": 99.9, "captured_at_ms": 1_699_999_000_000},
                "floor_rows": [{"top1": 99.9}],
            },
        }
        out = FloorLedgerWorker.compute(worker, evidence, 20)
        self.assertIn("entry", out)
        self.assertEqual(len(out["floor_rows"]), 2)
        self.assertEqual(out["floor_rows"][-1]["top1"], 99.5)

    def test_worker_null_without_magnet(self):
        worker = _stub(FloorLedgerWorker)
        evidence = {"substrate_dependencies": {"density": {"output": {}}}}
        self.assertEqual(FloorLedgerWorker.compute(worker, evidence, 20), {})


class PathAbsorptionTests(unittest.TestCase):
    def test_compute_publishes_fuel_and_paths(self):
        worker = _stub(PathAbsorptionWorker)
        evidence = {
            "futures": {"order_book": _book(100.0)},
            "substrate_dependencies": {
                "density": _density_dep(),
                "delta": {"output": {"tbr_last_pct": 55.0}},
                "oi": {"output": {"inflow_outflow": {"1h": {"change_pct": 1.2}}}},
            },
        }
        out = PathAbsorptionWorker.compute(worker, evidence, 20)
        self.assertIn("fuel_ratio", out)
        self.assertIn("simulated_ascent", out)
        self.assertIn("simulated_descent", out)
        self.assertEqual(out["tbr_oi_combo"], "NEW LONGS OPENING (real buyer demand)")

    def test_compute_null_without_book(self):
        worker = _stub(PathAbsorptionWorker)
        evidence = {"futures": {"order_book": {}},
                    "substrate_dependencies": {"density": _density_dep()}}
        self.assertEqual(PathAbsorptionWorker.compute(worker, evidence, 20), {})

    def test_probe_quiet_without_density(self):
        worker = _stub(PathAbsorptionWorker)
        decision = PathAbsorptionWorker.probe(worker, {"substrate_dependencies": {}},
                                              None, 0)
        self.assertFalse(decision.fired)


class AuctionTests(unittest.TestCase):
    def test_compute_publishes_verdict(self):
        worker = _stub(AuctionWorker)
        evidence = {
            "spot": {"order_book": _book(100.0),
                     "trades_normalized": [
                         {"price": 100.0, "qty": 5.0, "is_buyer_maker": False}]},
            "futures": {"order_book": _book(100.0),
                        "trades_normalized": [
                            {"price": 100.0, "qty": 5.0, "is_buyer_maker": False}],
                        "funding": {"last_funding_rate": "0.0001"},
                        "taker_buy_sell": [{"buy_sell_ratio": "1.2"}]},
            "substrate_dependencies": {
                "tape": {"output": {}},
                "oi": {"output": {"inflow_outflow": {"1h": {"change_pct": 2.0}}}},
            },
        }
        out = AuctionWorker.compute(worker, evidence, 20)
        self.assertIn("verdict", out)
        self.assertTrue(out["reasons"])
        self.assertIn("spot", out)
        self.assertIn("futures", out)

    def test_compute_null_without_books(self):
        worker = _stub(AuctionWorker)
        evidence = {"spot": {}, "futures": {},
                    "substrate_dependencies": {"tape": {"output": {}}}}
        self.assertEqual(AuctionWorker.compute(worker, evidence, 20), {})


if __name__ == "__main__":
    unittest.main(verbosity=2)
