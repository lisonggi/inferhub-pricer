# -*- coding: utf-8 -*-
"""感知层测试：事实构造 + 「剔除我自己」。

这一层决定「市场主力价 / 最低价」是不是真的市场，算错了后面全错：
剔得不够，我自己的价会变成"市场主力价"，于是档位永远已对齐、抢单档一路滑到底；
剔得过头，市场主力价会往上移，白抬价。规则与代价见 sensing._remove_self。
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from inferhub_pricer.sensing import count_at, _remove_self            # noqa: E402
from tests.facts import make_facts                                    # noqa: E402


class TestRemoveSelf(unittest.TestCase):
    """剔除规则：routable 是「我最多有几家」的上界。"""

    def test_nothing_at_my_price_removes_nothing(self):
        self.assertEqual(_remove_self(0, 54), 0)

    def test_tier_not_bigger_than_my_accounts_is_all_mine(self):
        self.assertEqual(_remove_self(54, 54), 54)     # 整档剔掉
        self.assertEqual(_remove_self(10, 54), 10)     # 整档剔掉（更少也一样）

    def test_rivals_remain_when_tier_is_bigger_than_my_accounts(self):
        self.assertEqual(_remove_self(100, 54), 54)    # 剩 46 家对手

    def test_unknown_routable_only_removes_one(self):
        self.assertEqual(_remove_self(20, None), 1)
        self.assertEqual(_remove_self(20, 0), 1)


class TestBuild(unittest.TestCase):
    """平台行 -> ModelFacts。"""

    def test_missing_official_price_is_rejected(self):
        self.assertIsNone(make_facts(official=0.0))

    def test_unpriced_ask_is_not_listed(self):
        f = make_facts(my_pct=50.0, not_priced=True, book=((2.0, 5),))
        self.assertTrue(f.not_priced)
        self.assertIsNone(f.my_price)

    def test_ladder_excludes_my_own_accounts(self):
        """我这一档 30 家、能接单 12 个 -> 至少 18 家是对手（不能把自己当对手）。"""
        f = make_facts(my_pct=80.0, book=((2.0, 30), (3.0, 5)), routable=12)
        self.assertEqual(f.removed, 12)
        self.assertEqual(f.rival_units, 18)
        self.assertEqual(f.tier_units, 30)
        self.assertAlmostEqual(f.floor, 2.0, places=9)
        self.assertAlmostEqual(f.ref_price, 2.0, places=9)

    def test_whole_tier_was_me(self):
        f = make_facts(my_pct=80.0, book=((2.0, 54),), routable=54)
        self.assertIsNone(f.floor)
        self.assertEqual(f.rival_units, 0)
        self.assertEqual(f.tier_units, 54)

    def test_unknown_routable_keeps_the_tier(self):
        """读不到 routable 时只敢剔 1 家（最少假设），剩下的由「不领跌」兜底。"""
        f = make_facts(my_pct=80.0, book=((2.0, 20),), listed=175)
        self.assertEqual(f.removed, 1)
        self.assertEqual(f.rival_units, 19)

    def test_market_reference_skips_thin_tails(self):
        """零星小档不能当市场主力价。"""
        f = make_facts(my_pct=90.0,
                       book=((0.4, 1), (0.5, 2), (2.0, 300)))
        self.assertAlmostEqual(f.ref_price, 2.0, places=9)
        self.assertEqual(f.ref_units, 300)
        self.assertEqual(f.rival_units, 1)

    def test_rival_floor_pct(self):
        f = make_facts(my_pct=80.0, book=((2.0, 30),), routable=12)
        self.assertAlmostEqual(f.rival_floor_pct, 80.0, places=6)

    def test_capacity_full_from_drained_accounts(self):
        f = make_facts(drained=1.0)
        self.assertTrue(f.capacity_full)
        self.assertFalse(make_facts(drained=0.2).capacity_full)

    def test_capacity_full_from_remaining_quota(self):
        self.assertTrue(make_facts(remaining=3.0).capacity_full)
        self.assertFalse(make_facts(remaining=60.0).capacity_full)

    def test_sales_window(self):
        now = 1_000_000.0
        sales = {"by_model": {"cc/m1": now - 60}, "window_by_model": {"cc/m1": 3},
                 "window": 1800.0, "now": now}
        f = make_facts(sales=sales)
        self.assertEqual(f.my_sales, 3)
        self.assertEqual(f.last_sale_ago, 60)

    def test_count_at(self):
        self.assertEqual(count_at([(2.0, 5)], 2.0), 5)
        self.assertEqual(count_at([(2.0, 5)], 2.5), 0)
        self.assertEqual(count_at([], 2.0), 0)


if __name__ == "__main__":
    unittest.main()
