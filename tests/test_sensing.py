# -*- coding: utf-8 -*-
"""感知层测试：事实构造 + 「把我在撮合簿里扣掉」。

这一层决定「市场主力价 / 最低价」是不是真的市场，算错了后面全错：
扣得不够，我自己的价会变成"市场主力价"，于是档位永远已对齐、抢单档一路滑到底；
扣得过头，市场主力价会往上移，白抬价。规则只有一份：`market.minus_me`。
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from inferhub_pricer.market import minus_me                            # noqa: E402
from inferhub_pricer.sensing import count_at                          # noqa: E402
from tests.facts import make_facts                                    # noqa: E402


class TestRemoveSelf(unittest.TestCase):
    """扣自己：`live` = 我在架账号数（平台按账号计数，我这一档的家数就等于它）。"""

    def test_nothing_at_my_price_removes_nothing(self):
        kept, removed = minus_me(((2.0, 30),), (2.5,), 54)
        self.assertEqual((kept, removed), (((2.0, 30),), 0))

    def test_tier_not_bigger_than_my_accounts_is_all_mine(self):
        kept, removed = minus_me(((2.0, 54),), (2.0,), 54)
        self.assertEqual((kept, removed), ((), 54))
        kept, removed = minus_me(((2.0, 10),), (2.0,), 54)
        self.assertEqual((kept, removed), ((), 10))

    def test_rivals_remain_when_tier_is_bigger_than_my_accounts(self):
        kept, removed = minus_me(((2.0, 100),), (2.0,), 54)
        self.assertEqual(removed, 54)
        self.assertEqual(kept, ((2.0, 46),))          # 剩下 46 家是对手

    def test_unknown_live_only_removes_one(self):
        kept, removed = minus_me(((2.0, 20),), (2.0,), None)
        self.assertEqual((kept, removed), (((2.0, 19),), 1))

    def test_previous_price_is_also_mine(self):
        """簿刷新滞后：旧价那一档里也全是我 —— 总额度要跨两个价位共用，不能各扣一次。"""
        book = ((2.0, 20), (2.5, 30))
        kept, removed = minus_me(book, (2.0, 2.5), 40)
        self.assertEqual(removed, 40)
        self.assertEqual(kept, ((2.5, 10),))          # 先扣现价 20，再从旧价 30 里扣 20


class TestBuild(unittest.TestCase):
    """平台行 -> ModelFacts。"""

    def test_missing_official_price_is_rejected(self):
        self.assertIsNone(make_facts(official=0.0))

    def test_unpriced_ask_is_not_listed(self):
        f = make_facts(my_pct=50.0, not_priced=True, book=((2.0, 5),))
        self.assertTrue(f.not_priced)
        self.assertIsNone(f.my_price)

    def test_ladder_excludes_my_own_accounts(self):
        """我这一档 30 家、在架 12 个 -> 至少 18 家是对手（不能把自己当对手）。"""
        f = make_facts(my_pct=80.0, book=((2.0, 30), (3.0, 5)), my_live=12)
        self.assertEqual(f.removed, 12)
        self.assertEqual(f.floor_units, 18)
        self.assertAlmostEqual(f.floor, 2.0, places=9)
        self.assertAlmostEqual(f.ref_price, 2.0, places=9)

    def test_whole_tier_was_me(self):
        f = make_facts(my_pct=80.0, book=((2.0, 54),), my_live=54)
        self.assertIsNone(f.floor)
        self.assertEqual(f.floor_units, 0)

    def test_unknown_live_keeps_the_tier_minus_one(self):
        f = make_facts(my_pct=80.0, book=((2.0, 20),), listed=175)
        self.assertEqual(f.removed, 1)
        self.assertEqual(f.floor_units, 19)

    def test_market_reference_skips_thin_tails(self):
        """零星小档不能当市场主力价。"""
        f = make_facts(my_pct=90.0,
                       book=((0.4, 1), (0.5, 2), (2.0, 300)))
        self.assertAlmostEqual(f.ref_price, 2.0, places=9)
        self.assertEqual(f.ref_units, 300)

    def test_rival_floor_pct(self):
        f = make_facts(my_pct=80.0, book=((2.0, 30),), my_live=12)
        self.assertAlmostEqual(f.rival_floor_pct, 80.0, places=6)

    def test_no_account_or_capacity_facts(self):
        f = make_facts()
        for gone in ("capacity_full", "routable", "drained_ratio", "remaining_pct"):
            self.assertFalse(hasattr(f, gone), gone)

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
