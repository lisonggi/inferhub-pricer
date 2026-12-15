# -*- coding: utf-8 -*-
"""感知层测试：事实构造 + 「把我在撮合簿里扣掉」。

这一层决定「市场主力档 / 最便宜档」是不是真的市场，算错了后面全错：
扣得不够，我自己的价会变成"市场主力档"，于是档位永远已对齐、抢单档一路滑到底；
扣得过头，市场主力档会往上移，白抬价。规则只有一份：`market.minus_me`。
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

    def test_a_tier_smaller_than_my_live_is_not_mine(self):
        """簿里那一档比我的在售数还少 -> 平台还没把我这一块挂上去，一家都不能扣。

        实测（2026-12-02，cbcn，在售 527）：`sum(pricePointsIn)` == `activeProviderCount`
        —— 簿里只算"在售"账号，所以我这一块的家数一定 >= 在售数。少了就是簿还没刷新。
        """
        kept, removed = minus_me(((2.0, 54),), (2.0,), 54)
        self.assertEqual((kept, removed), ((), 54))
        kept, removed = minus_me(((2.0, 10),), (2.0,), 54)
        self.assertEqual((kept, removed), (((2.0, 10),), 0))

    def test_rivals_remain_when_tier_is_bigger_than_my_accounts(self):
        kept, removed = minus_me(((2.0, 100),), (2.0,), 54)
        self.assertEqual(removed, 54)
        self.assertEqual(kept, ((2.0, 46),))          # 剩下 46 家是对手

    def test_unknown_live_only_removes_one(self):
        kept, removed = minus_me(((2.0, 20),), (2.0,), None)
        self.assertEqual((kept, removed), (((2.0, 19),), 1))

    def test_zero_live_still_removes_one(self):
        """`routable = 0` 只说明"现在没额度能接单"，不代表挂单不在簿里。

        真扣 0 家的话，我那一档就会被当成市场主力档 —— 策略就会跟自己的挂单同价。
        """
        kept, removed = minus_me(((2.0, 20),), (2.0,), 0)
        self.assertEqual((kept, removed), (((2.0, 19),), 1))

    def test_zero_live_removes_my_whole_account_count(self):
        """知道我有几个号时，`routable = 0` 就按账号总数扣 —— 那一档整档都是我。"""
        kept, removed = minus_me(((2.0, 82), (3.0, 10)), (2.0,), 0, my_total=82)
        self.assertEqual((kept, removed), (((3.0, 10),), 82))

    def test_zero_live_leaves_rivals_in_a_bigger_tier(self):
        """那一档比我的账号总数还多 -> 里面肯定有对手，只扣我的份额。"""
        kept, removed = minus_me(((2.0, 200),), (2.0,), 0, my_total=82)
        self.assertEqual((kept, removed), (((2.0, 118),), 82))

    def test_partial_publish_is_left_alone(self):
        """现价 20 + 旧价 30，我在售 40：哪一档都装不下我这一整块。

        挂单价是按 upstream 设的（写一次作用于全部账号），簿里出现"两档都不够"只可能是
        簿正在重建的中间态 —— 这一拍不扣，下一拍（几十秒）就正常了。
        绝不能像旧逻辑那样"跨价位凑够 40 家"：那会把两档里的对手当成我的号抹掉。
        """
        kept, removed = minus_me(((2.0, 20), (2.5, 30)), (2.0, 2.5), 40)
        self.assertEqual((kept, removed), (((2.0, 20), (2.5, 30)), 0))

    def test_settle_deducts_both_copies_but_only_me(self):
        """刚改完价：同一批账号可能同时在旧价和现价各挂一份 —— 两份各扣我这一份。

        2026-11-29 线上：80% 档 93 家、84.1% 档 19 家、我 13 个号（现价 80%）。
        现价那一档装得下我 -> 平台已经挂上去了，它就是我的整块（93 = 我 13 + 对手 80）；
        旧价那一档 19 家也在"我这一份"的量级（<= 1.5 × 13）-> 那是同一块的另一份，也扣 13。
        结果两边各剩 80 / 6 个对手，我一个都不剩（2026-11-30 的 364 家对手档永远不碰）。
        """
        book = ((2.4, 19), (2.5, 93))
        kept, removed = minus_me(book, (2.5, 2.4), 13, settle=True)
        self.assertEqual(removed, 26)
        self.assertEqual(kept, ((2.4, 6), (2.5, 80)))

    def test_settle_deducts_a_true_duplicate_when_both_tiers_are_my_size(self):
        """两档家数都只比我的号数多一点 -> 那是同一块挂单被挂了两份，两档都要扣。"""
        book = ((2.4, 15), (2.5, 18))
        kept, removed = minus_me(book, (2.5, 2.4), 13, settle=True)
        self.assertEqual(removed, 26)
        self.assertEqual(kept, ((2.4, 2), (2.5, 5)))

    def test_settle_does_not_touch_a_current_tier_smaller_than_my_pool(self):
        """现价档只有 29 家、我有 44 个号：说明我的新价还没发布，那档是对手。

        旧价档 44 家才是我上一轮留下的一整份；只扣旧价，现价不能动。
        """
        book = ((2.0, 29), (2.4, 44))
        kept, removed = minus_me(book, (2.0, 2.4), 44, settle=True)
        self.assertEqual(removed, 44)
        self.assertEqual(kept, ((2.0, 29),))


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
        """零星小档不能当市场主力档。"""
        f = make_facts(my_pct=90.0,
                       book=((0.4, 1), (0.5, 2), (2.0, 300)))
        self.assertAlmostEqual(f.ref_price, 2.0, places=9)
        self.assertEqual(f.ref_units, 300)

    def test_three_percent_tail_does_not_set_the_reference(self):
        """线上真实故障：18 家（3%）挂在 95.1%，把我们一路拖到 95%。

        扣掉我之后，主力档必须是 100 家那一档（93.1%），不是那 18 家的尾巴。
        """
        f = make_facts(official=0.22, my_pct=94.8, my_live=39, active_pct=7, book=(
            (0.01078, 18), (0.01144, 39), (0.01496, 1), (0.01518, 100),
            (0.0352, 102), (0.04092, 82), (0.11, 137)))
        self.assertEqual(f.removed, 39)
        self.assertEqual(f.stale, 1)                       # 95.1% 是死挂单
        self.assertAlmostEqual(f.ref_price, 0.01518, places=9)
        self.assertEqual(f.ref_units, 100)

    def test_zero_live_never_leaves_my_own_tier_untouched(self):
        """routable=0 时也要扣 1 家，否则我那一档就是"市场主力档"。"""
        f = make_facts(my_pct=80.0, my_live=0, book=((2.0, 40), (3.0, 10)))
        self.assertEqual(f.removed, 1)
        self.assertEqual(f.floor_units, 39)

    def test_my_own_stale_listing_is_not_the_reference(self):
        """额度抽干时：`asks` 还是我最后写的价，簿里却还是**旧价**那一档（= 我自己）。

        实测（2026-11-22 12:13，hy4flash-free）：我写 81.1%，簿里最便宜那档是
        81.4% × 82 家 —— 82 正好是我的账号数。只看价格永远对不上，于是那一档
        成了市场主力档，策略就跟自己的影子同价。
        平台给的 `cheapestActivePct`（20% = 80% 折扣）能把这档判成"接不了单的死挂单"。
        """
        f = make_facts(official=0.086, my_pct=81.1, my_live=0, my_total=82,
                       also_mine=(81.4,),
                       book=((0.016, 82), (0.01634, 40), (0.0172, 30)))
        self.assertEqual(f.removed, 82)                          # 按账号总数扣掉整档
        self.assertAlmostEqual(f.ref_price, 0.01634, places=9)   # 81.0% 那一档
        self.assertNotAlmostEqual(f.ref_price, 0.016, places=6)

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
