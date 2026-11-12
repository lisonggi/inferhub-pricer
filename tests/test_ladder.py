# -*- coding: utf-8 -*-
"""竞品阶梯解析的测试：权重、剔除自己、legacy 字段、维度换算。"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from inferhub_pricer.ladder import Ladder, build_ladder, from_prices, parse_price_points


def card(points=None, legacy=None, side_in=True):
    out = {"id": "m1", "upstreamModelId": "demo"}
    key = "pricePointsIn" if side_in else "pricePointsOut"
    if points is not None:
        out[key] = points
    if legacy is not None:
        out["asksIn" if side_in else "asksOut"] = legacy
    out["officialIn"] = "10.0"
    out["officialOut"] = "50.0"
    return out


class TestLadder(unittest.TestCase):
    def test_weighted_points(self):
        ladder = build_ladder(card([(0.01056, 675), (0.01078, 107), (0.0154, 71)]),
                              my_ask=0.01078, my_providers=107)
        self.assertEqual(ladder.units, ((0.01056, 675), (0.0154, 71)))
        self.assertEqual(ladder.floor, 0.01056)
        self.assertEqual(ladder.floor_units, 675)
        self.assertEqual(ladder.supply_units, 746)
        self.assertEqual(ladder.removed, 107)

    def test_excludes_multiple_self(self):
        ladder = build_ladder(card([(2.0, 3), (3.0, 5)]), my_ask=2.0, my_providers=3)
        self.assertEqual(ladder.units, ((3.0, 5),))
        self.assertEqual(ladder.removed, 3)

    def test_partial_remove(self):
        # 我在 2.0 只占 2 个，另外 4 个是别人的
        ladder = build_ladder(card([(2.0, 6)]), my_ask=2.0, my_providers=2)
        self.assertEqual(ladder.units, ((2.0, 4),))

    def test_disabled_provider_not_excluded(self):
        ladder = build_ladder(card([(2.0, 3)]), my_ask=2.0, my_providers=0)
        self.assertEqual(ladder.units, ((2.0, 3),))
        self.assertEqual(ladder.removed, 0)

    def test_legacy_asks_array_merged(self):
        ladder = build_ladder(card(legacy=[2.0, 2.0, 3.0, 3.0, 3.0]), my_ask=None, my_providers=0)
        self.assertEqual(ladder.units, ((2.0, 2), (3.0, 3)))
        self.assertEqual(ladder.floor_units, 2)
        self.assertEqual(ladder.supply_units, 5)

    def test_empty(self):
        self.assertEqual(parse_price_points(None), ())
        self.assertEqual(parse_price_points(card(points=[])), ())
        self.assertIsNone(build_ladder(card(points=[])).floor)
        self.assertFalse(build_ladder(None))

    def test_scale_keeps_counts(self):
        ladder = build_ladder(card([(1.0, 4), (2.0, 1)]))
        scaled = ladder.scaled(5.0)
        self.assertEqual(scaled.units, ((5.0, 4), (10.0, 1)))
        self.assertEqual(scaled.floor_units, 4)

    def test_from_prices(self):
        self.assertEqual(from_prices([2.0, 2.0, 3.0]).units, ((2.0, 2), (3.0, 1)))

    def test_bad_items_ignored(self):
        ladder = build_ladder({"pricePointsIn": [[0, 5], ["x", 2], [1.5, 3], [2.0]]})
        self.assertEqual(ladder.units, ((1.5, 3), (2.0, 1)))

    def test_ladder_properties(self):
        self.assertEqual(Ladder().floor_units, 0)
        self.assertEqual(Ladder().supply_units, 0)
        self.assertEqual(Ladder().prices, ())


if __name__ == "__main__":
    unittest.main(verbosity=2)
