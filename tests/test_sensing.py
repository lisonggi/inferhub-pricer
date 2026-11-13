# -*- coding: utf-8 -*-
"""感知层测试：双向差分、跨轮记忆、事实构造。

这一层是"我到底有几家号"的唯一真源，算错了后面全错，所以每条等式都要钉。
"""
from __future__ import annotations

import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from inferhub_pricer import sensing                                     # noqa: E402
from inferhub_pricer.sensing import (SLOT_MAX_TTL, count_at,            # noqa: E402
                                     market_reference, measure_supply,
                                     resolve_supply, supply_units)
from tests.facts import make_facts                                      # noqa: E402


class TestMeasureSupply(unittest.TestCase):
    """一次改价 = 两条互相独立的等式，必须相等才采信。"""

    def swipe(self, p0=2.0, p1=2.9, c00=5, c10=0, age=600):
        return {"p0": p0, "p1": p1, "c00": c00, "c10": c10, "ts": time.time() - age}

    def test_two_equations_agree(self):
        swap = self.swipe()
        # 旧档少 5 家、新档多 5 家 -> 我有 5 个号
        self.assertEqual(measure_supply(swap, [(2.0, 0), (2.9, 5)]), (5, False, True))

    def test_disagreement_is_discarded(self):
        """对手同期也在动价 -> 两条等式对不上 -> 样本作废，绝不猜。"""
        swap = self.swipe()
        self.assertEqual(measure_supply(swap, [(2.0, 0), (2.9, 3)]), (None, False, True))

    def test_too_early_is_not_evaluated(self):
        """公开簿 40~60 秒才刷新，改价后立刻看等于没看。"""
        swap = self.swipe(age=1)
        self.assertEqual(measure_supply(swap, [(2.0, 0), (2.9, 5)]), (None, False, False))

    def test_zero_zero_needs_repeated_confirmation(self):
        swap = self.swipe()
        # 两条等式都落在 0：可能是真 0，也可能是簿还没刷新
        self.assertEqual(measure_supply(swap, [(2.0, 5), (2.9, 0)]), (None, True, True))

    def test_not_listed_before_uses_new_tier_only(self):
        """改价前簿里根本没有我这一档 -> 只能靠"新档多出来的"这一条。"""
        swap = self.swipe(c00=0, c10=0)
        self.assertEqual(measure_supply(swap, [(2.0, 0), (2.9, 7)]), (7, False, True))

    def test_no_swap_no_opinion(self):
        self.assertEqual(measure_supply(None, [(2.0, 5)]), (None, False, False))


class TestResolveSupply(unittest.TestCase):
    """跨轮记忆的取舍：没时间戳/太旧的一律不采信。"""

    def test_missing_timestamp_is_ignored(self):
        """老版本 state.json 里存的是裸整数（没有 ts）-> 丢掉重测。"""
        out = resolve_supply(7, None, [(2.0, 30)], routable=13)
        self.assertIsNone(out["k"])

    def test_stale_beyond_max_ttl_is_ignored(self):
        rec = {"k": 9, "ts": time.time() - SLOT_MAX_TTL - 10}
        self.assertIsNone(resolve_supply(rec, None, [(2.0, 30)], routable=13)["k"])

    def test_fresh_measurement_is_used(self):
        rec = {"k": 9, "ts": time.time() - 60, "method": "swap"}
        out = resolve_supply(rec, None, [(2.0, 30)], routable=13)
        self.assertEqual((out["k"], out["method"]), (9, "swap"))
        self.assertFalse(out["stale"])

    def test_routable_zero_wins_immediately(self):
        """平台说一个号都路由不了 -> 立刻认 0，不用等差分。"""
        out = resolve_supply({"k": 9, "ts": time.time(), "method": "swap"}, None,
                             [(2.0, 30)], routable=0)
        self.assertEqual((out["k"], out["method"]), (0, "routable0"))

    def test_swap_overrides_memory(self):
        rec = {"k": 9, "ts": time.time() - 60, "method": "swap"}
        swap = {"p0": 2.0, "p1": 2.9, "c00": 5, "c10": 0, "ts": time.time() - 600}
        out = resolve_supply(rec, swap, [(2.0, 0), (2.9, 5)], routable=13)
        self.assertEqual((out["k"], out["method"]), (5, "swap"))


class TestSupplyUnits(unittest.TestCase):
    """「我这个模型的有效供给」= 数字 + 来源，优先级必须是硬的。"""

    def test_measured_wins(self):
        self.assertEqual(supply_units(12, 20, 5, 60, 1800, False, 13, 175), (12, "measured"))

    def test_recent_sale_proves_supply(self):
        """没有实测时，最近成交证明"有货"，但仍不能把整档家数当成我的。"""
        units, source = supply_units(None, 214, 3, 60, 1800, False, 13, 173)
        self.assertEqual((units, source), (13, "sold"))       # min(214, 能接单 13)

    def test_sale_beats_a_stale_zero(self):
        """实测 0 与"最近真的成交过"矛盾时，成交是更硬的证据。"""
        units, source = supply_units(0, 5, 3, 60, 1800, False, 13, 173)
        self.assertEqual(source, "sold")
        self.assertGreater(units, 0)

    def test_not_listed_means_zero(self):
        self.assertEqual(supply_units(None, 0, 0, None, 1800, True, 13, 173), (0, "no-book"))

    def test_estimate_uses_capacity_not_whole_tier(self):
        self.assertEqual(supply_units(None, 649, 0, None, 1800, False, 13, 173), (13, "estimate"))


class TestMarketReference(unittest.TestCase):
    """参照价必须取"市场主力价"，不能被零星小档牵着走。"""

    def test_skips_thin_tiers(self):
        """真实的 deepseek-v4-pro 档位（已剔除我的 73 个号）：3/1 家的零星档跳过，
        参照价 = 94.3%（178 家）。"""
        tiers = [(0.02376, 3), (0.033, 1), (0.03762, 178),
                 (0.04092, 27), (0.0429, 1180)]
        ref, units, thin = market_reference(tiers)
        self.assertAlmostEqual(ref, 0.03762, places=9)
        self.assertEqual(units, 178)
        self.assertEqual(thin, 4)                # 比主力价便宜、但只是零星的卖家

    def test_uses_cheapest_when_everything_is_fat(self):
        self.assertEqual(market_reference([(1.0, 50), (1.2, 40)])[0], 1.0)

    def test_falls_back_when_all_tiers_are_thin(self):
        ref, units, _ = market_reference([(1.0, 1), (1.1, 2)])
        self.assertAlmostEqual(ref, 1.0, places=9)      # 全零星 -> 退回最便宜
        self.assertEqual(units, 1)

    def test_empty(self):
        self.assertEqual(market_reference([]), (None, 0, 0))


class TestBuild(unittest.TestCase):
    """平台行 -> ModelFacts。"""

    def test_missing_official_price_is_rejected(self):
        self.assertIsNone(make_facts(official=0.0))

    def test_unpriced_ask_is_not_listed(self):
        f = make_facts(my_pct=50.0, not_priced=True, book=((2.0, 5),))
        self.assertTrue(f.not_priced)
        self.assertIsNone(f.my_price)

    def test_ladder_excludes_my_own_accounts(self):
        """我这一档 20 家、实测我有 12 家 -> 对手 8 家（不能把自己当对手）。"""
        f = make_facts(my_pct=80.0, book=((2.0, 20), (3.0, 5)), slot=12)
        self.assertEqual(f.my_units, 12)
        self.assertEqual(f.rival_units, 8)
        self.assertEqual(f.rivals_same_price, 8)
        self.assertAlmostEqual(f.floor, 2.0, places=9)

    def test_uncalibrated_only_removes_one(self):
        """还没量出来时只敢剔 1 家 —— 剔整档会误判"我最便宜"然后乱涨价。"""
        f = make_facts(my_pct=80.0, book=((2.0, 20),), listed=175)
        self.assertEqual(f.rival_units, 19)

    def test_all_mine_means_no_rivals(self):
        f = make_facts(my_pct=80.0, book=((2.0, 7),), slot=7)
        self.assertIsNone(f.floor)
        self.assertEqual(f.my_units, 7)

    def test_capacity_full_from_drained_accounts(self):
        f = make_facts(drained=1.0)
        self.assertTrue(f.capacity_full)
        self.assertFalse(make_facts(drained=0.2).capacity_full)

    def test_capacity_full_from_remaining_quota(self):
        self.assertTrue(make_facts(remaining=3.0).capacity_full)
        self.assertFalse(make_facts(remaining=60.0).capacity_full)

    def test_dominant_flag(self):
        self.assertTrue(make_facts(book=((2.0, 75),), slot=71).dominant)
        self.assertFalse(make_facts(book=((2.0, 32),), slot=2).dominant)

    def test_unlisted_needs_two_rounds(self):
        """我比最低价还便宜、簿里却没我这一档：等两轮再下结论（躲目录延迟）。"""
        on, streak = sensing.book_state(2.0, 3.0, False, False, 0)
        self.assertEqual((on, streak), (False, 1))
        on, streak = sensing.book_state(2.0, 3.0, False, on, streak)
        self.assertEqual((on, streak), (True, 2))
        # 平台把我挂回来了 -> 立刻退出
        self.assertEqual(sensing.book_state(2.0, 2.0, False, True, 2), (False, 0))

    def test_laggy_catalog_keeps_previous_state(self):
        self.assertEqual(sensing.book_state(2.0, 3.0, True, True, 2), (True, 2))

    def test_count_at(self):
        self.assertEqual(count_at([(2.0, 5)], 2.0), 5)
        self.assertEqual(count_at([(2.0, 5)], 2.5), 0)
        self.assertEqual(count_at([], 2.0), 0)


if __name__ == "__main__":
    unittest.main()
