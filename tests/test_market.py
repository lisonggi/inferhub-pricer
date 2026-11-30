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
                                   drop_my_stale, drop_stale, tick_of, view)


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
        """大市场里 3 家也只是零星：门槛 = max(3, 总数的 10%)。"""
        v = view([(1.0, 3), (2.0, 1000)], 10.0)
        self.assertAlmostEqual(v.ref_price, 2.0)
        self.assertEqual(v.thin_units, 3)

    def test_does_not_anchor_on_a_three_percent_tail(self):
        """线上真实簿（2026-11-22 12:00，deepseek-v4-flash，已扣我）。

        18 家（602 家卖家里的 3%）挂在 95.1%，100 家挂在 93.1%。
        拿那 18 家当市场主力价，就是让 82 个号跟着 3% 的尾巴一路往下让。
        """
        tiers = [(0.01078, 18), (0.01496, 1), (0.01518, 100), (0.0352, 102),
                 (0.04092, 82), (0.0418, 40), (0.044, 12), (0.08052, 111), (0.11, 137)]
        v = view(tiers, 0.22)
        self.assertAlmostEqual(v.floor, 0.01078, places=9)      # 最低价照旧如实
        self.assertAlmostEqual(v.ref_price, 0.01078, places=9)  # 1% 门槛下 18 家也算"有分量"
        self.assertEqual(v.ref_units, 18)

    def test_stale_tiers_are_dropped_by_the_platform_active_floor(self):
        """平台自己说了"最便宜的活跃价是 7%（93%）"，簿里 95.1% 那档就是死挂单。"""
        tiers = [(0.01078, 18), (0.01496, 1), (0.01518, 100), (0.0352, 102),
                 (0.04092, 82), (0.0418, 40), (0.044, 12), (0.08052, 111), (0.11, 137)]
        kept, dropped = drop_stale(tiers, 0.22, 7)
        self.assertEqual(dropped, 1)                            # 95.1% 那档被丢掉
        self.assertAlmostEqual(kept[0][0], 0.01496, places=9)   # 93.2%（1 家）仍是价位
        v = view(kept, 0.22)
        self.assertAlmostEqual(v.ref_price, 0.01518, places=9)
        self.assertEqual(v.ref_units, 100)

    def test_stale_filter_is_a_noop_without_the_field(self):
        tiers = [(0.01078, 18), (0.01518, 100)]
        self.assertEqual(drop_stale(tiers, 0.22, None), (tuple(tiers), 0))
        self.assertEqual(drop_stale(tiers, 0.22, 0), (tuple(tiers), 0))

    def test_stale_filter_never_wipes_the_book(self):
        """字段不可信（把所有档都判成死的）时宁可不剔。"""
        tiers = [(0.01, 5), (0.02, 5)]
        self.assertEqual(drop_stale(tiers, 10.0, 99.5), (tuple(tiers), 0))

    def test_a_glitched_active_floor_keeps_the_real_market(self):
        """线上 2026-11-30：`cheapestActivePct` 从 14 跳到 50（平台在重算）。

        旧实现"比它便宜的全剔"会把 86.3%（215 家）/ 67.8%（136）/ 50.1%（145）
        三档真实对手一起抹掉，整本簿只剩 50.0% 那一档 —— 主力价变成平台最贵价，
        引擎就"抬价"到 50%。这里钉住：有分量的档一家都不能少。
        """
        official = 1.4
        tiers = [(0.1918, 215),    # 86.3%（我 199 + 对手 16）
                 (0.4508, 136),    # 67.8%
                 (0.6986, 145),    # 50.1%
                 (0.7, 364)]       # 50.0%
        kept, dropped = drop_stale(tiers, official, 50)
        self.assertEqual(dropped, 0)
        self.assertEqual(kept, tuple(tiers))

    def test_only_the_thin_leading_tiers_can_be_dropped(self):
        """字段正常时（14 = 86.3%）：比它更便宜的、零星的死挂单还是会被剔掉。"""
        official = 1.4
        tiers = [(0.1554, 2),      # 88.9%（2 家：额度抽干的死挂单）
                 (0.1918, 215),    # 86.3%
                 (0.7, 300)]       # 50.0%
        kept, dropped = drop_stale(tiers, official, 14)
        self.assertEqual(dropped, 1)
        self.assertEqual(kept, ((0.1918, 215), (0.7, 300)))


class TestDropMyStale(unittest.TestCase):
    """我的写入没生效时（额度抽干 / 冷却），簿里某一档其实是我自己。"""

    BOOK = ((0.016, 82), (0.01634, 40), (0.0172, 30))     # 81.4% / 81.0% / 80.0%

    def test_current_price_in_the_book_means_no_guessing(self):
        kept, dropped = drop_my_stale(self.BOOK, current=0.016, recent=(0.016,),
                                      my_total=82)
        self.assertEqual((kept, dropped), (self.BOOK, 0))

    def test_my_old_price_tier_is_dropped(self):
        """现价 0.016254（81.1%）不在簿里；81.4% 那档 82 家 = 我的账号数 -> 是我。"""
        kept, dropped = drop_my_stale(self.BOOK, current=0.016254,
                                      recent=(0.016, 0.016254), my_total=82)
        self.assertEqual(dropped, 1)
        self.assertNotIn((0.016, 82), kept)

    def test_a_bigger_tier_is_not_mine(self):
        """那档 200 家 > 我的 82 家 -> 里面肯定有别人，不能整档当自己。"""
        kept, dropped = drop_my_stale(((0.016, 200), (0.02, 10)), current=0.016254,
                                      recent=(0.016,), my_total=82)
        self.assertEqual((kept, dropped), (((0.016, 200), (0.02, 10)), 0))

    def test_no_account_total_means_no_guessing(self):
        kept, dropped = drop_my_stale(self.BOOK, current=0.016254, recent=(0.016,),
                                      my_total=None)
        self.assertEqual((kept, dropped), (self.BOOK, 0))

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
