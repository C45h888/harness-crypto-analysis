"""Gold decomposition phase 1 — awakened substrate/analysis functions.

Pins the newly published keys and the null discipline around them:

* ``density`` — zone depth / ratio grid / buy-sell, combined-book walls,
  magnet clusters;
* ``tape`` — price-bucketed flow per venue;
* ``technicals`` — wick rejections on the last closed bar;
* ``oi`` — long/short decomposition against the worker's own prior state;
* ``stage`` — up/down volume split.

The pure substrate functions are tested directly; the worker compute paths are
exercised through unbound compute() calls on a stub instance so no store,
network or cadence is involved.
"""

from __future__ import annotations

import unittest
from typing import Any

from market_service.analysis_worker.stage_worker import StageWorker
from market_service.calculations.substrates.density import (
    cluster_price_levels,
    combined_book_walls,
)
from market_service.calculations.substrates.positioning import (
    oi_long_short_decomposition,
)
from market_service.substrate_worker.density_worker import DensityWorker
from market_service.substrate_worker.oi_worker import OiWorker
from market_service.substrate_worker.tape_worker import TapeWorker
from market_service.substrate_worker.technicals_worker import TechnicalsWorker


def _stub(cls):
    """A worker instance without transport — compute() needs no store."""
    return object.__new__(cls)


def _book(mid: float, *, levels: int = 40, qty: float = 10.0) -> dict[str, Any]:
    return {
        "bids": [[mid - 0.01 * i, qty] for i in range(1, levels + 1)],
        "asks": [[mid + 0.01 * i, qty] for i in range(1, levels + 1)],
    }


class DensityAwakeningTests(unittest.TestCase):
    def test_cluster_price_levels_groups_by_gap(self):
        result = cluster_price_levels([100.0, 100.04, 100.2, 100.24])
        self.assertEqual(result["count"], 2)
        self.assertEqual(result["clusters"], [[100.0, 100.04], [100.2, 100.24]])
        self.assertAlmostEqual(result["spread"], 0.24, places=6)

    def test_cluster_price_levels_empty_is_not_fabricated(self):
        result = cluster_price_levels([])
        self.assertEqual(result["count"], 0)
        self.assertIsNone(result["centre"])
        self.assertIsNone(result["spread"])

    def test_combined_book_walls_finds_the_defended_level(self):
        bids = _book(100.0)["bids"]
        bids.append([99.80, 5000.0])
        asks = _book(100.0)["asks"]
        walls = combined_book_walls([], [], bids, asks, 100.02)
        self.assertEqual(len(walls["bids"]), 1)
        row = walls["bids"][0]
        self.assertAlmostEqual(row["price"], 99.80)
        self.assertAlmostEqual(row["fut_qty"], 5000.0)
        self.assertAlmostEqual(row["spot_qty"], 0.0)
        self.assertGreaterEqual(row["ratio"], 3.0)
        self.assertEqual(walls["asks"], [])

    def test_combined_book_walls_without_mid_is_empty(self):
        self.assertEqual(
            combined_book_walls([], [], [[100.0, 1.0]], [[101.0, 1.0]], None),
            {"bids": [], "asks": []},
        )

    def test_density_compute_publishes_the_awakened_keys(self):
        worker = _stub(DensityWorker)
        fut_book = _book(148.25)
        spot_book = _book(148.25)
        evidence = {
            "futures": {
                "order_book": fut_book,
                "trades_normalized": [
                    {"ts": 1, "price": 148.20, "qty": 5.0, "is_buyer_maker": False},
                ],
            },
            "spot": {"order_book": spot_book, "trades_normalized": []},
        }
        out = DensityWorker.compute(worker, evidence, 500)
        for key in ("zone_depth", "zone_ratio_grid", "zone_buy_sell",
                    "book_walls", "magnet_clusters"):
            self.assertIn(key, out)
        self.assertIsInstance(out["book_walls"], dict)
        self.assertIn("bids", out["book_walls"])

    def test_density_compute_without_mid_returns_nothing(self):
        worker = _stub(DensityWorker)
        out = DensityWorker.compute(worker, {"futures": {}, "spot": {}}, 500)
        self.assertEqual(out, {})


class TapeAwakeningTests(unittest.TestCase):
    def test_price_bucketed_flow_per_venue(self):
        worker = _stub(TapeWorker)
        worker.horizons = ()
        worker._horizon_folds = {}
        evidence = {
            "fetch_window_ms": 900_000,
            "futures": {
                "order_book": _book(100.0),
                "trades_normalized": [
                    {"ts": 1_000, "price": 100.01, "qty": 3.0, "is_buyer_maker": False},
                    {"ts": 2_000, "price": 100.02, "qty": 1.0, "is_buyer_maker": True},
                ],
            },
            "spot": {"order_book": _book(100.0), "trades_normalized": []},
        }
        out = TapeWorker.compute(worker, evidence, 20)
        self.assertIn("futures_price_bucketed_flow", out)
        self.assertIn("spot_price_bucketed_flow", out)
        rows = out["futures_price_bucketed_flow"]
        self.assertTrue(rows)
        self.assertEqual({r["price"] for r in rows}, {100.0})
        self.assertAlmostEqual(rows[0]["buy"], 3.0)
        self.assertAlmostEqual(rows[0]["sell"], 1.0)
        self.assertEqual(out["spot_price_bucketed_flow"], [])


class TechnicalsAwakeningTests(unittest.TestCase):
    def test_wick_rejections_on_last_bar(self):
        worker = _stub(TechnicalsWorker)
        worker.horizons = ()
        worker._horizon_folds = {}
        klines = [
            [0, 100.0, 101.0, 99.0, 100.5, 10.0],
            [1, 100.5, 102.0, 100.0, 101.0, 12.0],
        ]
        out = TechnicalsWorker.compute(worker, {"futures": {"klines": klines}}, 20)
        self.assertIn("wick_rejections", out)
        self.assertIsInstance(out["wick_rejections"], list)

    def test_no_klines_returns_nothing(self):
        worker = _stub(TechnicalsWorker)
        worker.horizons = ()
        worker._horizon_folds = {}
        self.assertEqual(TechnicalsWorker.compute(worker, {"futures": {}}, 20), {})


class OiAwakeningTests(unittest.TestCase):
    def test_decomposition_labels_the_legs(self):
        result = oi_long_short_decomposition(
            {"oi": 100.0, "top_long_contracts": 60.0, "top_short_contracts": 40.0},
            {"oi": 110.0, "top_long_contracts": 70.0, "top_short_contracts": 40.0},
        )
        self.assertIsNotNone(result)
        self.assertAlmostEqual(result["d_oi"], -10.0)
        self.assertEqual(result["label"], "LONGS CLOSING")

    def test_decomposition_is_null_without_a_prior(self):
        self.assertIsNone(oi_long_short_decomposition({"oi": 100.0}, None))
        self.assertIsNone(oi_long_short_decomposition(None, {"oi": 100.0}))

    def test_oi_compute_publishes_null_on_cold_start(self):
        worker = _stub(OiWorker)
        evidence = {
            "futures": {
                "order_book": _book(100.0),
                "open_interest": {"open_interest": "1000"},
                "top_ls": [{"long_account": "0.6"}],
                "global_ls": [{"long_account": "0.55"}],
            },
        }
        out = OiWorker.compute(worker, evidence, 500)
        self.assertIn("oi_decomposition", out)
        self.assertIsNone(out["oi_decomposition"])

    def test_oi_compute_uses_own_last_output(self):
        worker = _stub(OiWorker)
        evidence = {
            "futures": {
                "order_book": _book(100.0),
                "open_interest": {"open_interest": "1000"},
                "top_ls": [{"long_account": "0.6"}],
                "global_ls": [{"long_account": "0.55"}],
            },
            "own_last_output": {
                "weighted_contracts": {
                    "oi": 900.0, "top_long_contracts": 500.0,
                    "top_short_contracts": 400.0,
                },
            },
        }
        out = OiWorker.compute(worker, evidence, 500)
        self.assertIsNotNone(out["oi_decomposition"])
        self.assertAlmostEqual(out["oi_decomposition"]["d_oi"], 100.0)


class StageAwakeningTests(unittest.TestCase):
    def test_volume_split_is_published(self):
        worker = _stub(StageWorker)
        klines = [
            [0, 100.0, 101.0, 99.0, 100.5, 10.0],
            [1, 100.5, 102.0, 100.0, 99.5, 30.0],
        ]
        evidence = {"futures": {"klines": klines}}
        out = StageWorker.compute(worker, evidence, 20)
        self.assertIn("vol_direction_split", out)
        split = out["vol_direction_split"]
        self.assertAlmostEqual(split["up_vol"], 10.0)
        self.assertAlmostEqual(split["down_vol"], 30.0)

    def test_volume_split_is_null_without_klines(self):
        worker = _stub(StageWorker)
        self.assertEqual(StageWorker.compute(worker, {"futures": {}}, 20), {})


if __name__ == "__main__":
    unittest.main(verbosity=2)
