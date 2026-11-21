# -*- coding: utf-8 -*-
"""市场视图（market）的规格测试。

接口（seam）：
    tick_of(official) -> float
    collapse(prices, official) -> ((价位, 家数), ...)      # 原始价格列表 -> 阶梯
    view(tiers, official, sus_pct=..., ratio=...) -> MarketView

这一份规格替掉原来散在三处的「市场价」算法：
    sensing.market_reference  /  webapp.PublicMarket._build 里自带的 0.5 tick 与 4.0
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from inferhub_pricer.market import (DUMP_OUTLIER_RATIO, THIN_MIN_UNITS, collapse,
                                   tick_of, view)


class TestTick(unittest.TestCase):
    def test_one_tick_is_a_tenth_of_a_point(self):
        self.assertAlmostEqual(tick_of(10.0), 0.01, places=12)
        self.assertAlmostEqual(tick_of(0.22), 0.00022, places=12)

    def test_no_official_price_means_no_tolerance(self):
        self.assertEqual(tick_of(None), 0.0)
        self.assertEqual(tick_of(0), 0.0)


class TestCollapse(unittest.TestCase):
    """公开目录给的是「一个一个卖家的价」，同一个价要合成一档。"""

    def test_same_price_folds_into_one_tier(self):
        tiers = collapse([2.0, 2.0, 2.0, 3.0], 10.0)
        self.assertEqual(tiers, ((2.0, 3), (3.0, 1)))

    def test_half_a_tick_counts_as_the_same_price(self):
        """0.5 格以内算同价 —— 平台改价后目录里的尾数会飘（这就是以前两套容差的由来）。"""
        tiers = collapse([2.0, 2.005, 2.02], 10.0)      # 10 的 0.1pp = 0.01，半格 = 0.005
        self.assertEqual(tiers, ((2.0, 2), (2.02, 1)))

    def test_bad_prices_are_dropped(self):
        self.assertEqual(collapse([0, None, -1.0, 1.5], 10.0), ((1.5, 1),))  # type: ignore[list-item]

    def test_empty(self):
        self.assertEqual(collapse([], 10.0), ())


class TestView(unittest.TestCase):
    """view 就是「市场主力价」的唯一算法：跳过零星小档，取第一个有分量的价位。"""

    def test_skips_thin_tiers(self):
        """真实的 deepseek-v4-pro 档位（已剔除我的 73 个号）：3/1 家的零星档跳过。"""
        tiers = [(0.02376, 3), (0.033, 1), (0.03762, 178), (0.04092, 27), (0.0429, 1180)]
        v = view(tiers, 0.0397)
        self.assertAlmostEqual(v.ref_price, 0.03762, places=9)
        self.assertEqual(v.ref_units, 178)
        self.assertEqual(v.thin_units, 4)          # 比主力价便宜、但只是零星的卖家

    def test_floor_is_the_cheapest_tier_even_if_thin(self):
        v = view([(1.0, 1), (2.0, 50), (3.0, 40)], 10.0)
        self.assertAlmostEqual(v.floor, 1.0)
        self.assertEqual(v.floor_units, 1)
        self.assertAlmostEqual(v.second, 2.0)
        self.assertEqual(v.second_units, 50)
        self.assertEqual(v.sellers, 91)
        self.assertAlmostEqual(v.max_price, 3.0)

    def test_uses_cheapest_when_everything_is_fat(self):
        self.assertAlmostEqual(view([(1.0, 50), (1.2, 40)], 10.0).ref_price, 1.0)

    def test_falls_back_when_all_tiers_are_thin(self):
        v = view([(1.0, 1), (1.1, 2)], 10.0)
        self.assertAlmostEqual(v.ref_price, 1.0, places=9)   # 全零星 -> 退回最便宜
        self.assertEqual(v.ref_units, 1)

    def test_thin_threshold_scales_with_the_market(self):
        """大市场里 3 家也只是零星：门槛 = max(3, 总数的 1%)。"""
        v = view([(1.0, 3), (2.0, 1000)], 10.0)
        self.assertAlmostEqual(v.ref_price, 2.0)
        self.assertEqual(v.thin_units, 3)

    def test_empty(self):
        v = view([], 10.0)
        self.assertIsNone(v.floor)
        self.assertIsNone(v.ref_price)
        self.assertEqual((v.floor_units, v.ref_units, v.thin_units, v.sellers), (0, 0, 0, 0))
        self.assertEqual(v.flag, "")


class TestFlag(unittest.TestCase):
    """砸价/僵尸挂单的判定也归这里 —— 界面上两个页签看同一份结论。"""

    def test_nothing_suspicious(self):
        self.assertEqual(view([(5.0, 10), (6.0, 10)], 7.0, sus_pct=0.5).flag, "")

    def test_below_the_absolute_line_is_a_dump(self):
        v = view([(0.2, 1), (5.0, 100)], 7.0, sus_pct=3.0)      # 3% × 7 = 0.21 > 0.2
        self.assertEqual(v.flag, "dump")

    def test_four_times_cheaper_than_the_next_tier_is_an_outlier(self):
        v = view([(1.0, 1), (5.0, 100)], 7.0)
        self.assertEqual(v.flag, "outlier")
        self.assertEqual(DUMP_OUTLIER_RATIO, 4.0)

    def test_a_single_tier_can_never_be_an_outlier(self):
        self.assertEqual(view([(1.0, 1)], 7.0).flag, "")


class TestOneImplementation(unittest.TestCase):
    """「市场主力价」只有这一份：老的两份实现必须已经不在了。"""

    def test_sensing_no_longer_owns_the_algorithm(self):
        import inferhub_pricer.sensing as sensing
        self.assertFalse(hasattr(sensing, "market_reference"))

    def test_console_no_longer_owns_a_second_pricing_brain(self):
        import inferhub_pricer.webapp as webapp
        self.assertFalse(hasattr(webapp, "_market_ref_pct"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
