# -*- coding: utf-8 -*-
"""决策分支 + 不变量的测试（纯函数，不联网）。

核心语义：对手供给 ÷ 我的有效供给 ≤ 1 + rival_over_pct% -> 同价；否则让最小一格。
"""
from __future__ import annotations

import random
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from inferhub_pricer.decide import HOLD, SET, SKIP, Context, Reason, decide, rival_heavier
from inferhub_pricer.params import resolve
from inferhub_pricer.price import price_of

OFFICIAL = 10.0        # 官方 input 价 $10/Mtok，pctOff 90 => $1.0


def P(**kw) -> dict:
    return resolve(kw, "cc/demo")


def ctx(**kw) -> Context:
    kw.setdefault("my_pct_off", 60.0)
    kw.setdefault("my_units", 50)          # 默认"我 50 个账号能卖这个模型"
    return Context(model="cc/demo", official=kw.pop("official", OFFICIAL), **kw)


class TestSupplySourceNotes(unittest.TestCase):
    """说明文字必须写清「这个供给数是怎么来的」，以及是价格问题还是没货。"""

    def test_estimate_does_not_blame_quota(self):
        d = decide(ctx(comp_prices=(2.0,), rival_units=50, my_units=50, farm_sales=321,
                       my_units_source="estimate"), P(max_step_pp=50.0))
        self.assertIn("撮合簿里有我这一档", d.note)
        self.assertIn("不能断定是额度问题", d.note)

    def test_no_book_says_supply_not_price(self):
        d = decide(ctx(comp_prices=(2.0,), rival_units=50, my_units=0,   # 我已比最低价便宜
                       my_units_source="no-book", unlisted=True, unlisted_rounds=3),
                   P(max_step_pp=50.0))
        self.assertEqual(d.reason, Reason.HOLD_NO_MODEL_CAPACITY)      # 已经在最低价下方 -> 不动
        self.assertIn("撮合簿", d.note)
        self.assertIn("不是价格问题", d.note)
        self.assertEqual(d.my_units, 0)

    def test_no_book_parks_one_tick_below_floor(self):
        """我没货、价格还高于最低价时，只挪到最低价下方一格（好让判定继续有效）。"""
        d = decide(ctx(my_pct_off=80.0, comp_prices=(3.0,), rival_units=50, my_units=0,
                       my_units_source="no-book", unlisted=True, unlisted_rounds=3),
                   P(max_step_pp=50.0))
        self.assertEqual(d.action, SET)
        self.assertEqual(d.reason, Reason.PARK_NO_SUPPLY)
        self.assertAlmostEqual(d.target_price, 2.99, places=6)   # 比 3.0 低一格（0.1pp）

    def test_sold_note_shows_recent_sales(self):
        d = decide(ctx(comp_prices=(2.0,), rival_units=50, my_units=20,
                       my_units_source="sold", last_sale_ago=120, farm_sales=88),
                   P(max_step_pp=50.0))
        self.assertIn("2 分钟前还成交过", d.note)
        self.assertIn("88 笔", d.note)


class TestNoCompetition(unittest.TestCase):
    def test_hold_by_default(self):
        """没有竞品时默认不动：平台 defaultDiscountPct 实测是 100（白送），不能当目标。"""
        d = decide(ctx(comp_prices=(), default_pct_off=100.0), P())
        self.assertEqual(d.action, HOLD)
        self.assertEqual(d.reason, Reason.HOLD_NO_COMPETITION)

    def test_explicit_target(self):
        d = decide(ctx(comp_prices=()), P(no_competitor_pct_off=70.0, max_step_pp=50.0))
        self.assertEqual(d.action, SET)
        self.assertEqual(d.reason, Reason.NO_COMPETITION_RAISE)
        self.assertEqual(d.target_pct_off, 70.0)

    def test_unlisted_without_target(self):
        d = decide(ctx(my_pct_off=None, my_price=None, comp_prices=()), P())
        self.assertEqual(d.action, SKIP)
        self.assertEqual(d.reason, Reason.HOLD_NO_COMPETITION)


class TestSupplyRatio(unittest.TestCase):
    """用户的核心诉求：数量差不多就同价，别白让利润。"""

    def test_same_count_matches(self):
        """对手 50、我 50 → 同价（不多让一分）。"""
        d = decide(ctx(comp_prices=(2.0,), rival_units=50, my_units=50), P(max_step_pp=50.0))
        self.assertEqual(d.reason, Reason.MATCH_RIVAL_BALANCED)
        self.assertAlmostEqual(d.target_price, 2.0, places=6)
        self.assertFalse(d.rival_heavy)

    def test_slightly_fewer_me_still_matches(self):
        """对手 50、我 40 → 1.25× ≤ 1.5× → 还是同价。"""
        d = decide(ctx(comp_prices=(2.0,), rival_units=50, my_units=40), P(max_step_pp=50.0))
        self.assertEqual(d.reason, Reason.MATCH_RIVAL_BALANCED)
        self.assertAlmostEqual(d.target_price, 2.0, places=6)

    def test_rival_much_more_undercuts(self):
        """对手 100、我 40 → 2.5× > 1.5× → 让最小一格。"""
        d = decide(ctx(comp_prices=(2.0, 2.5), rival_units=100, my_units=40), P(max_step_pp=50.0))
        self.assertEqual(d.reason, Reason.UNDERCUT_RIVAL_HEAVY)
        self.assertLess(d.target_price, 2.0)

    def test_threshold_is_configurable(self):
        """阈值调成 200%：对手 2 倍也还能同价。"""
        d = decide(ctx(comp_prices=(2.0,), rival_units=100, my_units=40),
                   P(rival_over_pct=200.0, max_step_pp=50.0))
        self.assertEqual(d.reason, Reason.MATCH_RIVAL_BALANCED)

    def test_zero_threshold_undercuts_whenever_rival_more(self):
        """阈值 0：只要对手比我多就让价；一样多则同价。"""
        d = decide(ctx(comp_prices=(2.0,), rival_units=51, my_units=50),
                   P(rival_over_pct=0.0, max_step_pp=50.0))
        self.assertEqual(d.reason, Reason.UNDERCUT_RIVAL_HEAVY)
        d2 = decide(ctx(comp_prices=(2.0,), rival_units=50, my_units=50),
                    P(rival_over_pct=0.0, max_step_pp=50.0))
        self.assertEqual(d2.reason, Reason.MATCH_RIVAL_BALANCED)

    def test_tie_balanced_holds(self):
        """我已经在最低价上，而且数量差不多 → 不动。"""
        d = decide(ctx(my_pct_off=80.0, comp_prices=(2.0,), rival_units=50, my_units=50), P())
        self.assertEqual(d.action, HOLD)
        self.assertEqual(d.reason, Reason.HOLD_NO_CHANGE)

    def test_tie_heavy_undercuts_one_step(self):
        """我在最低价上但对手明显更多 → 让一格甩开。"""
        d = decide(ctx(my_pct_off=80.0, comp_prices=(2.0,), rival_units=200, my_units=50),
                   P(max_step_pp=50.0))
        self.assertEqual(d.reason, Reason.UNDERCUT_RIVAL_HEAVY)
        self.assertAlmostEqual(d.target_pct_off, 80.1)

    def test_no_capacity_holds(self):
        """我这个模型一个能卖的账号都没有 → 让价没意义，不动。"""
        d = decide(ctx(comp_prices=(2.0,), rival_units=50, my_units=0), P(max_step_pp=50.0))
        self.assertEqual(d.action, HOLD)
        self.assertEqual(d.reason, Reason.HOLD_NO_MODEL_CAPACITY)

    def test_unknown_my_supply_is_conservative(self):
        """我的有效供给未知 → 保守同价，不拿未知去赌。"""
        d = decide(ctx(comp_prices=(2.0,), rival_units=500, my_units=None), P(max_step_pp=50.0))
        self.assertEqual(d.reason, Reason.MATCH_RIVAL_BALANCED)

    def test_note_explains_the_numbers(self):
        d = decide(ctx(comp_prices=(2.0,), rival_units=100, my_units=40), P(max_step_pp=50.0))
        self.assertIn("100", d.note)
        self.assertIn("40", d.note)
        self.assertIn("2.50", d.note)          # 比值

    def test_raising_ignores_supply(self):
        """我已最便宜：不管对手多少，都要涨价贴同价带上沿。"""
        for rival, mine in ((1, 500), (500, 1), (50, 50)):
            d = decide(ctx(my_pct_off=95.0, comp_prices=(2.0,), rival_units=rival, my_units=mine),
                       P(max_step_pp=50.0))
            self.assertEqual(d.reason, Reason.ALREADY_CHEAPEST_RAISE, (rival, mine))


class TestRivalHeavier(unittest.TestCase):
    def test_boundaries(self):
        self.assertFalse(rival_heavier(50, 50, 50))        # 1.00x ≤ 1.5x
        self.assertFalse(rival_heavier(75, 50, 50))        # 1.50x ≤ 1.5x（边界算同价）
        self.assertTrue(rival_heavier(76, 50, 50))         # 1.52x > 1.5x
        self.assertFalse(rival_heavier(0, 0, 50))          # 都没人
        self.assertTrue(rival_heavier(1, 0, 50))           # 我有 0 个


class TestGuards(unittest.TestCase):
    def test_suspicious_floor(self):
        d = decide(ctx(comp_prices=(0.2,)), P(suspicious_price_pct_of_official=3.0))
        self.assertEqual(d.action, HOLD)
        self.assertEqual(d.reason, Reason.HOLD_SUSPICIOUS_FLOOR)

    def test_dump_outlier(self):
        d = decide(ctx(comp_prices=(0.05, 2.0)), P())
        self.assertEqual(d.reason, Reason.HOLD_SUSPICIOUS_FLOOR)

    def test_outlier_disabled(self):
        d = decide(ctx(comp_prices=(0.05, 2.0)), P(dump_outlier_ratio=0.0,
                                                  suspicious_price_pct_of_official=0.0))
        self.assertNotEqual(d.reason, Reason.HOLD_SUSPICIOUS_FLOOR)

    def test_low_quota_blocks_undercut(self):
        d = decide(ctx(comp_prices=(2.0, 2.5), rival_units=300, my_units=10,
                       quota_remaining=5.0), P(low_quota_pct=20.0))
        self.assertEqual(d.action, HOLD)
        self.assertEqual(d.reason, Reason.HOLD_LOW_QUOTA_NO_UNDERCUT)

    def test_low_quota_allows_raise(self):
        d = decide(ctx(my_pct_off=85.0, comp_prices=(2.0, 3.0), quota_remaining=5.0),
                   P(low_quota_pct=20.0))
        self.assertEqual(d.action, SET)
        self.assertEqual(d.reason, Reason.ALREADY_CHEAPEST_RAISE)

    def test_deadband(self):
        d = decide(ctx(my_pct_off=60.0, comp_prices=(4.02,), rival_units=10, my_units=50),
                   P(deadband_pct=1.0, max_step_pp=50.0))
        self.assertEqual(d.action, HOLD)
        self.assertEqual(d.reason, Reason.HOLD_WITHIN_DEADBAND)

    def test_step_limit(self):
        d = decide(ctx(my_pct_off=60.0, comp_prices=(0.9, 0.9), rival_units=300, my_units=10),
                   P(max_step_pp=0.5))
        self.assertEqual(d.action, SET)
        self.assertLessEqual(abs(d.target_pct_off - 60.0), 0.5 + 1e-9)

    def test_threshold_cap_marks_capped(self):
        d = decide(ctx(my_pct_off=85.0, comp_prices=(0.6, 0.7), rival_units=300, my_units=10),
                   P(max_pct_off=92.0, max_step_pp=50.0))
        self.assertEqual(d.action, SET)
        self.assertEqual(d.target_pct_off, 92.0)
        self.assertTrue(d.capped)

    def test_absolute_floor(self):
        d = decide(ctx(my_pct_off=85.0, comp_prices=(0.4, 0.5), rival_units=300, my_units=10),
                   P(min_price_pct_of_official=5.0, max_pct_off=99.0, max_step_pp=50.0))
        self.assertEqual(d.action, SET)
        self.assertGreaterEqual(d.target_price, 0.5 - 1e-9)

    def test_min_price_abs_override(self):
        cfg = {"min_price_abs": {"cc/demo": 0.42}, "max_step_pp": 50.0, "max_pct_off": 99.0}
        d = decide(ctx(my_pct_off=85.0, comp_prices=(0.4, 0.5), rival_units=300, my_units=10),
                   resolve(cfg, "cc/demo"))
        self.assertGreaterEqual(d.target_price, 0.42 - 1e-9)

    def test_threshold_blocks_undercut(self):
        """折扣上限挡住了：不能更便宜时必须明说，不能装作"无需调整"。"""
        # 官方 10，我在 98%（价 0.2），对手最低 0.15（98.5%），上限 98% -> 不能再便宜
        d = decide(ctx(my_pct_off=98.0, comp_prices=(0.15,), rival_units=300, my_units=10),
                   P(max_pct_off=98.0))
        self.assertEqual(d.action, HOLD)
        self.assertEqual(d.reason, Reason.HOLD_AT_THRESHOLD)
        self.assertTrue(d.capped)
        self.assertIn("max_pct_off", d.note)

    def test_threshold_blocks_match(self):
        d = decide(ctx(my_pct_off=98.0, comp_prices=(0.15,), rival_units=10, my_units=50),
                   P(max_pct_off=98.0))
        self.assertEqual(d.reason, Reason.HOLD_AT_THRESHOLD)
        self.assertTrue(d.capped)

    def test_threshold_allows_partial_undercut(self):
        """上限允许走一部分时仍然要改，并标记 capped。"""
        d = decide(ctx(my_pct_off=90.0, comp_prices=(0.02,), rival_units=300, my_units=10),
                   P(max_pct_off=92.0, max_step_pp=50.0))
        self.assertEqual(d.action, SET)
        self.assertTrue(d.capped)
        self.assertEqual(d.target_pct_off, 92.0)

    def test_no_official(self):
        d = decide(Context(model="cc/x", official=0.0), P())
        self.assertEqual(d.action, SKIP)
        self.assertEqual(d.reason, Reason.SKIP_NO_OFFICIAL_PRICE)

    def test_unlisted_skip_and_suggest(self):
        d = decide(ctx(my_pct_off=None, my_price=None, comp_prices=(2.0,)), P())
        self.assertEqual(d.action, SKIP)
        self.assertEqual(d.reason, Reason.SKIP_NOT_LISTED)
        self.assertIsNotNone(d.target_pct_off)             # 给出建议但不写

    def test_unlisted_manage(self):
        d = decide(ctx(my_pct_off=None, my_price=None, comp_prices=(2.0,), manage_unlisted=True), P())
        self.assertEqual(d.action, SET)
        self.assertEqual(d.reason, Reason.ENTER_MARKET_MATCH_FLOOR)
        self.assertAlmostEqual(d.target_price, 2.0, places=6)

    def test_market_min_adds_cheaper(self):
        d = decide(ctx(my_pct_off=60.0, comp_prices=(3.0,), market_min=2.0, rival_units=10,
                       my_units=50), P(max_step_pp=50.0))
        self.assertAlmostEqual(d.floor, 2.0)
        self.assertAlmostEqual(d.target_price, 2.0, places=6)

    def test_market_min_ignored_when_it_is_me(self):
        # 我的价就是市场最低价 -> 不重复插入
        d = decide(ctx(my_pct_off=80.0, my_price=2.0, comp_prices=(3.0,), market_min=2.0), P())
        self.assertAlmostEqual(d.floor, 3.0)


class TestProfitFirst(unittest.TestCase):
    """让价只让一格、涨价贴着同价带上沿 —— 利润最大化。"""

    def test_undercut_is_one_step_only(self):
        # floor=2.0 对应 pctOff 80.0 -> 只让到 80.1（价 1.99），绝不白让 1%
        d = decide(ctx(my_pct_off=60.0, comp_prices=(2.0,), rival_units=300, my_units=10),
                   P(max_step_pp=50.0))
        self.assertEqual(d.reason, Reason.UNDERCUT_RIVAL_HEAVY)
        self.assertAlmostEqual(d.target_pct_off, 80.1)
        self.assertAlmostEqual(d.target_price, 1.99)

    def test_undercut_one_step_even_when_floor_off_grid(self):
        # floor=2.005（pctOff 79.95，不在网格上）-> 最小的一格是 80.0
        d = decide(ctx(my_pct_off=60.0, comp_prices=(2.005,), rival_units=300, my_units=10),
                   P(max_step_pp=50.0))
        self.assertAlmostEqual(d.target_pct_off, 80.0)
        self.assertLess(d.target_price, 2.005)

    def test_raise_hugs_the_tie_band(self):
        # 已最便宜：涨到"仍然严格最便宜"的最高价。同价带 = 2*0.5% = 0.015 -> 最高 1.98
        d = decide(ctx(my_pct_off=95.0, comp_prices=(2.0,)), P(max_step_pp=50.0))
        self.assertEqual(d.reason, Reason.ALREADY_CHEAPEST_RAISE)
        self.assertAlmostEqual(d.target_price, 1.98)
        self.assertAlmostEqual(d.target_pct_off, 80.2)

    def test_match_never_undercuts(self):
        # 数量差不多 -> 直接同价，绝不比最低价更低
        d = decide(ctx(my_pct_off=60.0, comp_prices=(2.0,), rival_units=50, my_units=50),
                   P(max_step_pp=50.0))
        self.assertEqual(d.reason, Reason.MATCH_RIVAL_BALANCED)
        self.assertAlmostEqual(d.target_price, 2.0)


class TestInvariants(unittest.TestCase):
    """随机参数 + 随机市场：输出必须永远合法。"""

    def test_fuzz(self):
        rnd = random.Random(20260101)
        for _ in range(400):
            official = rnd.choice([0.022, 0.15, 1.4, 5.0, 30.0])
            my_pct = rnd.choice([50.0, 60.0, 85.0, 95.0, 98.5, 99.9, None])
            n = rnd.randint(0, 4)
            comps = tuple(round(official * rnd.uniform(0.004, 0.45), 6) for _ in range(n))
            cfg = {
                "max_pct_off": rnd.choice([90.0, 97.0, 99.0, 99.9]),
                "min_price_pct_of_official": rnd.choice([0.0, 0.1, 1.0, 5.0]),
                "max_step_pp": rnd.choice([0.2, 1.0, 5.0, 50.0]),
                "deadband_pct": rnd.choice([0.0, 0.3, 2.0]),
                "tie_band_pct": rnd.choice([0.0, 0.5, 2.0]),
                "rival_over_pct": rnd.choice([0.0, 50.0, 200.0]),
                "undercut_pct": rnd.choice([0.5, 1.0, 3.0]),
                "no_competitor_pct_off": rnd.choice([None, 70.0]),
                "suspicious_price_pct_of_official": rnd.choice([0.0, 0.05]),
                "dump_outlier_ratio": rnd.choice([0.0, 4.0]),
            }
            p = resolve(cfg, "cc/x")
            c = Context(model="cc/x", official=official, my_pct_off=my_pct,
                        comp_prices=comps,
                        rival_units=rnd.choice([0, 1, 2, 5, 30, 700]),
                        my_units=rnd.choice([0, 1, 3, 50, 500]),
                        supply_units=rnd.choice([None, 3, 50, 900]),
                        quota_remaining=rnd.choice([None, 5.0, 80.0]))
            d = decide(c, p)

            self.assertIn(d.action, (SET, HOLD, SKIP))
            if d.action == HOLD:
                self.assertIsNone(d.target_pct_off)
                self.assertIsNone(d.target_price)
            if d.action != SET:
                continue
            # 1) 一定在平台的 0.1 网格和合法区间上
            self.assertAlmostEqual(d.target_pct_off * 10, round(d.target_pct_off * 10), places=6)
            self.assertGreaterEqual(d.target_pct_off, 50.0 - 1e-9)
            self.assertLessEqual(d.target_pct_off, 99.9 + 1e-9)
            self.assertAlmostEqual(d.target_price, price_of(official, d.target_pct_off), places=9)
            # 2) 一定真的改变（否则不该 set）
            if my_pct is not None:
                self.assertGreater(abs(d.target_pct_off - my_pct), 1e-9)
                self.assertLessEqual(abs(d.target_pct_off - my_pct), p["max_step_pp"] + 1e-9)
            # 3) 自己的阈值/底价永远是硬约束
            floor_price = official * p["min_price_pct_of_official"] / 100.0
            self.assertGreaterEqual(d.target_price, max(floor_price, p["min_price_abs"]) - 1e-9)
            self.assertLessEqual(d.target_pct_off, max(p["max_pct_off"], 50.0) + 1e-9)
            # 4) 让价/同价不能因为取整反向；唯一例外是被单轮限幅卡住
            step_limited = "限幅" in d.note
            if d.floor is None:
                continue                       # 无竞品分支，没有最低价可比
            band = max(d.floor * p["tie_band_pct"] / 100.0, 1.5 * official * 0.001)
            if d.reason is Reason.UNDERCUT_RIVAL_HEAVY and not d.capped and not step_limited:
                self.assertLess(d.target_price, d.floor + 1e-12)
            if d.reason is Reason.MATCH_RIVAL_BALANCED and not d.capped and not step_limited:
                self.assertLessEqual(d.target_price, d.floor + band + 1e-12)
            # 5) 已经最便宜时不许把自己降到最低价以下（那是白让）
            if d.reason is Reason.ALREADY_CHEAPEST_RAISE and not d.capped:
                self.assertLess(d.target_price, d.floor + 1e-12)


if __name__ == "__main__":
    unittest.main(verbosity=2)
