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
                                   drop_my_stale, drop_stale, minus_me_tiers,
                                   my_units, tick_of, view)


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
    """view 就是「市场主力档」的唯一算法：跳过零星小档，取第一个有分量的价位。"""

    def test_skips_thin_tiers(self):
        """真实的 deepseek-v4-pro 档位（已剔除我的 73 个号）：3/1 家的零星档跳过。"""
        tiers = [(0.02376, 3), (0.033, 1), (0.03762, 178), (0.04092, 27), (0.0429, 1180)]
        v = view(tiers, 0.0397)
        self.assertAlmostEqual(v.ref_price, 0.03762, places=9)
        self.assertEqual(v.ref_units, 178)
        self.assertEqual(v.thin_units, 4)          # 比主力档便宜、但只是零星的卖家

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
        拿那 18 家当市场主力档，就是让 82 个号跟着 3% 的尾巴一路往下让。
        """
        tiers = [(0.01078, 18), (0.01496, 1), (0.01518, 100), (0.0352, 102),
                 (0.04092, 82), (0.0418, 40), (0.044, 12), (0.08052, 111), (0.11, 137)]
        v = view(tiers, 0.22)
        self.assertAlmostEqual(v.floor, 0.01078, places=9)      # 最便宜档照旧如实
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
        三档真实对手一起抹掉，整本簿只剩 50.0% 那一档 —— 主力档变成平台最贵价，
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


class TestMyBlockDoesNotSetTheMarket(unittest.TestCase):
    """我占多数的档不能当主力档（线上 2026-11-30：cbcn 价格被自己钉在 93.1%）。

    实测簿（`deepseek-v4-flash`，官方价 1.4，已扣掉我的 199 家）：
        93.1% × 55（剩下的跟价）/ 81.4% × 73 / 67.8% × 136 / 50.1% × 145 / 50.0% × 209
    93.1% 那一档本来是「我 199 + 跟价 55」—— 拿它当主力档，`稳价` 永远"已对齐"。
    规则（`market._reference`）：同一价上的对手不到我这份挂单的 1/3（199/3 ≈ 66），
    这一档就不算市场 —— 55 家跳过，73 家的 81.4% 算市场。
    """

    OFFICIAL = 1.4
    RIVALS = ((0.0966, 55),      # 93.1%（我 199 家的那一档，扣完只剩 55）
              (0.2604, 73),      # 81.4%
              (0.4508, 136),     # 67.8%
              (0.6986, 145),     # 50.1%
              (0.7, 209))        # 50.0%

    def test_tiers_where_i_dominate_are_skipped(self):
        v = view(self.RIVALS, self.OFFICIAL, my_block=199)
        self.assertAlmostEqual(v.ref_price, 0.2604, places=9)     # 81.4%
        self.assertEqual(v.ref_units, 73)
        # 最便宜档照旧如实：那是我的价，界面/不领跌都还要它
        self.assertAlmostEqual(v.floor, 0.0966, places=9)

    def test_a_small_block_does_not_skip_anything(self):
        """只有 1 个号（opencode-go）时规则不起作用：55 家那档是真的市场。"""
        v = view(self.RIVALS, self.OFFICIAL, my_block=1)
        self.assertAlmostEqual(v.ref_price, 0.0966, places=9)

    def test_landing_price_is_stable(self):
        """抬到 81.4% 之后（那一档变成 73 家对手 + 我 199）就停住，不往上再跳一档。

        扣完我之后，抬价前/后的对手簿是同一本（{55, 73, 136, 145, 209}），
        所以主力档仍然是 81.4% —— 而那时它就是我的价，下一拍 anchor == 我的价 -> 不动。
        少这一条就会变成棘轮：每次跳一档，一路跳到平台允许的最贵价。
        """
        v = view(self.RIVALS, self.OFFICIAL, my_block=199)
        self.assertAlmostEqual(v.ref_price, 0.2604, places=9)      # 81.4% = 落点
        self.assertEqual(v.ref_units, 73)

    def test_when_every_tier_is_mine_fall_back_to_the_cheapest(self):
        """全簿都是"我 + 零星跟价"：没有市场可言，退回最便宜那档（= 不动）。"""
        v = view([(0.0966, 55), (0.2604, 40)], self.OFFICIAL, my_block=199)
        self.assertAlmostEqual(v.ref_price, 0.0966, places=9)

    def test_ref_thresholds_are_configurable(self):
        """门槛可调：占我的 % 或绝对家数，满足其一即可；都为 0 则不做过滤。"""
        # 我 359 家；对手档 20 / 100 / 72 —— 默认 33.3% 全部不够 -> 退回最便宜那档 20 家
        tiers = ((1.3, 20), (1.4, 100), (1.5, 72))
        off = 10.0
        v0 = view(tiers, off, my_block=359)
        self.assertAlmostEqual(v0.ref_price, 1.3, places=9)

        # 占比调到 20%：100 家 >= 359×20% = 71.8 -> 1.4 那档算主力
        v1 = view(tiers, off, my_block=359, min_pct_of_mine=20)
        self.assertAlmostEqual(v1.ref_price, 1.4, places=9)
        self.assertEqual(v1.ref_units, 100)

        # 只设绝对家数 50（占比关闭）：100 家 >= 50 -> 同样是 1.4（20 家不够）
        v2 = view(tiers, off, my_block=359, min_pct_of_mine=0, min_units=50)
        self.assertAlmostEqual(v2.ref_price, 1.4, places=9)
        self.assertEqual(v2.ref_units, 100)

        # 占比很严（30%）但绝对家数 50：满足其一（100 >= 50）仍算
        v3 = view(tiers, off, my_block=359, min_pct_of_mine=30, min_units=50)
        self.assertAlmostEqual(v3.ref_price, 1.4, places=9)

        # 两条都关闭 = 不做"我占多数"过滤 -> 第一个有分量档（20 家 >= 3）就是 1.3
        v4 = view(tiers, off, my_block=359, min_pct_of_mine=0, min_units=0)
        self.assertAlmostEqual(v4.ref_price, 1.3, places=9)

    def test_user_threshold_is_not_blocked_by_the_one_percent_market_share(self):
        """21 个号、20% 门槛（4.2 家）：7 家那一档就是主力，不能被全市场 1% 当成零星。

        2026-12-24 线上：簿里 82.1%×7（更便宜）/ 82.0%×2355（我 21 + 对手 2344）/
        50.1%×25 / 50.0%×32。总卖家 2400+，1% = 25 家 -> 7 家被当成零星跳过，
        主力档落到 82.0% 的 2344 家上，"主力·同价"永远已对齐、追不到那 7 家。
        """
        tiers = ((0.03938, 7), (0.0396, 2344), (0.10978, 25), (0.11, 32))
        v = view(tiers, 0.22, my_block=21, min_pct_of_mine=20)
        self.assertAlmostEqual(v.ref_price, 0.03938, places=9)
        self.assertEqual(v.ref_units, 7)

        # 绝对家数门槛同样优先于 1% 门槛（满足其一即可）
        v2 = view(tiers, 0.22, my_block=21, min_pct_of_mine=0, min_units=5)
        self.assertAlmostEqual(v2.ref_price, 0.03938, places=9)
        self.assertEqual(v2.ref_units, 7)

        # 用户门槛没达标时仍照旧跳过（7 < 21×50% = 10.5）
        v3 = view(tiers, 0.22, my_block=21, min_pct_of_mine=50)
        self.assertAlmostEqual(v3.ref_price, 0.0396, places=9)
        self.assertEqual(v3.ref_units, 2344)

    def test_user_threshold_still_ignores_one_or_two_seller_noise(self):
        """用户门槛再低，1~2 家的零星单也不算市场（至少 3 家）。"""
        tiers = ((0.03938, 2), (0.0396, 100))
        v = view(tiers, 0.22, my_block=1, min_pct_of_mine=20)
        self.assertAlmostEqual(v.ref_price, 0.0396, places=9)
        self.assertEqual(v.ref_units, 100)


class TestMyUnits(unittest.TestCase):
    """`my_units` 是"我这一整块挂单几家"的唯一定义（扣自己 / 判我占多数共用）。"""

    def test_live_count_wins(self):
        self.assertEqual(my_units(199, 342), 199)
        self.assertEqual(my_units(1, 1), 1)

    def test_zero_live_falls_back_to_the_account_total(self):
        self.assertEqual(my_units(0, 342), 342)
        self.assertEqual(my_units(None, 342), 342)

    def test_nothing_known_means_one(self):
        self.assertEqual(my_units(None, None), 1)
        self.assertEqual(my_units(0, 0), 1)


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

    def test_current_price_tier_far_below_my_block_does_not_block_the_search(self):
        """现价那一档只有 93 家（是对手），我的旧块 358 家在旧价 —— 仍要认出旧块。

        2026-12-15 线上：刚把 85.1 改到 85.0，簿里 85.0 只有 93 家同价对手，
        85.1 那 358 家才是我的旧块；以前"现价在簿里就 return"会放过 358 家，
        主力档掉回我自己的旧价 -> 压价档每拍 -0.1。
        """
        tiers = ((0.02235, 358), (0.0225, 93), (0.043, 3684))
        kept, dropped = drop_my_stale(
            tiers, current=0.0225, recent=(0.0225, 0.02235),
            my_total=573, my_block=359)
        self.assertEqual(dropped, 1)
        self.assertNotIn((0.02235, 358), kept, "旧块要删")
        self.assertIn((0.0225, 93), kept, "现价那一档永远不当旧块删")

    def test_no_account_total_means_no_guessing(self):
        kept, dropped = drop_my_stale(self.BOOK, current=0.016254, recent=(0.016,),
                                      my_total=None)
        self.assertEqual((kept, dropped), (self.BOOK, 0))

    def test_opponent_cluster_at_a_recent_price_is_not_my_stale_tier(self):
        """线上 2026-12-15：我 359 个号；85.0% 有 97 家对手，被 recent 里的 85% 误删。

        簿里 85%（97 家）是真实对手，我的旧块是 71.4%（358 家 ≈ 359）。
        给了 my_block=359 后，97 远小于我这一整块（<50%），绝不能当我的旧挂单删掉。
        """
        tiers = ((0.02235, 20), (0.0225, 97), (0.0429, 358),
                 (0.04305, 68), (0.0445, 3684), (0.075, 4))
        kept, dropped = drop_my_stale(
            tiers, current=0.04425,
            recent=(0.0225, 0.04425, 0.0429),
            my_total=573, my_block=359)
        self.assertEqual(dropped, 1)
        self.assertIn((0.0225, 97), kept, "85% 那档 97 家对手不能被当成我的旧挂单")
        self.assertNotIn((0.0429, 358), kept, "71.4% 那档 358 家 ≈ 我 359 个号，才是我的旧挂单")

    def test_only_the_closest_candidate_is_dropped(self):
        """最多只丢一档：两个候选都像我这份挂单时，挑家数最接近的那一档。"""
        tiers = ((0.02, 100), (0.03, 95), (0.04, 20))
        kept, dropped = drop_my_stale(
            tiers, current=0.05, recent=(0.03, 0.02),
            my_total=120, my_block=100)
        self.assertEqual(dropped, 1)
        self.assertNotIn((0.02, 100), kept)
        self.assertEqual(kept, ((0.03, 95), (0.04, 20)))

    def test_empty(self):
        v = view([], 10.0)
        self.assertIsNone(v.floor)
        self.assertIsNone(v.ref_price)
        self.assertEqual((v.floor_units, v.ref_units, v.thin_units, v.sellers), (0, 0, 0, 0))
        self.assertEqual(v.flag, "")


class TestMinusMeTiers(unittest.TestCase):
    """账号级校准后的扣自己：按"每个价位上配置了我的几个号"逐档有界扣。"""

    def test_each_configured_tier_is_deducted_by_its_own_count(self):
        """平台按账号分批生效：2 个号在 90.1、3 个号还在 90.0 -> 两档各扣各的。"""
        book = ((1.485, 2), (1.50, 5), (1.515, 100))
        kept, removed = minus_me_tiers(book, [(1.485, 2), (1.50, 3)], block=5)
        self.assertEqual(removed, 5)
        self.assertEqual(kept, ((1.50, 2), (1.515, 100)), "每档只扣我配置的数，同价对手留下")

    def test_partial_tier_is_whole_mine(self):
        """配置了 6 个号，簿里现价档只有 5 家 -> 整档都是我的（只挂出去 5 个）。"""
        book = ((1.50, 5), (1.505, 19), (1.515, 2388))
        kept, removed = minus_me_tiers(book, [(1.50, 6)], block=5)
        self.assertEqual(removed, 5)
        self.assertEqual(kept, ((1.505, 19), (1.515, 2388)))

    def test_lag_old_tier_is_deducted_but_opponent_cluster_is_not(self):
        """簿还没刷新：配置的新价档不在簿里，旧价档 7 家 = 我 6 + 1 对手 -> 扣 6。"""
        book = ((1.50, 7), (1.505, 19))
        kept, removed = minus_me_tiers(book, [(1.485, 6)], block=6,
                                       recent=(1.50,), settle=True)
        self.assertEqual(removed, 6)
        self.assertEqual(kept, ((1.50, 1), (1.505, 19)))
        # 旧价档 19 家 > 1.5×6 -> 对手聚集档，绝不碰
        kept2, removed2 = minus_me_tiers(((1.50, 19),), [(1.485, 6)], block=6,
                                         recent=(1.50,), settle=True)
        self.assertEqual((removed2, kept2), (0, ((1.50, 19),)))

    def test_settle_duplicate_copy_is_deducted_once_more(self):
        """同一块挂单被平台在旧价 + 现价各挂一份：两档都扣我这一份。"""
        book = ((1.50, 6), (1.485, 6))
        kept, removed = minus_me_tiers(book, [(1.485, 6)], block=6,
                                       recent=(1.50,), settle=True)
        self.assertEqual(removed, 12)
        self.assertEqual(kept, ())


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
    """「市场主力档」只有这一份：老的两份实现必须已经不在了。"""

    def test_sensing_no_longer_owns_the_algorithm(self):
        import inferhub_pricer.sensing as sensing
        self.assertFalse(hasattr(sensing, "market_reference"))

    def test_console_no_longer_owns_a_second_pricing_brain(self):
        import inferhub_pricer.webapp as webapp
        self.assertFalse(hasattr(webapp, "_market_ref_pct"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
