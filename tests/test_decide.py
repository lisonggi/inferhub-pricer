# -*- coding: utf-8 -*-
"""决策分支 + 不变量的测试（纯函数，不联网）。"""
from __future__ import annotations

import random
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from inferhub_pricer.decide import HOLD, SET, SKIP, Context, Reason, decide
from inferhub_pricer.params import resolve
from inferhub_pricer.price import price_of

OFFICIAL = 10.0        # 官方 input 价 $10/Mtok，pctOff 90 => $1.0


def P(**kw) -> dict:
    return resolve(kw, "cc/demo")


def ctx(**kw) -> Context:
    kw.setdefault("my_pct_off", 60.0)
    return Context(model="cc/demo", official=kw.pop("official", OFFICIAL), **kw)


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


class TestCompeteBranches(unittest.TestCase):
    def test_match_when_low_supply(self):
        d = decide(ctx(my_pct_off=60.0, comp_prices=(2.0,), floor_units=2), P(max_step_pp=50.0))
        self.assertEqual(d.reason, Reason.MATCH_FLOOR_LOW_SUPPLY)
        self.assertAlmostEqual(d.target_price, 2.0, places=6)

    def test_undercut_when_crowded(self):
        d = decide(ctx(my_pct_off=60.0, comp_prices=(2.0, 2.5), floor_units=300),
                   P(max_step_pp=50.0))
        self.assertEqual(d.reason, Reason.UNDERCUT_FLOOR_DEEP_SUPPLY)
        self.assertLess(d.target_price, 2.0)

    def test_tie_low_supply_matches(self):
        # 我的价在最低价的同价带里、货少 -> 跟到最低价（不多让）
        d = decide(ctx(my_pct_off=79.9, comp_prices=(2.0,), floor_units=1),
                   P(max_step_pp=50.0, deadband_pct=0.0))
        self.assertEqual(d.reason, Reason.MATCH_FLOOR_TIE_LOW_SUPPLY)
        self.assertAlmostEqual(d.target_price, 2.0, places=6)

    def test_tie_low_supply_no_change(self):
        # 我已经正好在最低价上：不该下发任何改动
        d = decide(ctx(my_pct_off=80.0, comp_prices=(2.0,), floor_units=1), P())
        self.assertEqual(d.action, HOLD)
        self.assertEqual(d.reason, Reason.HOLD_NO_CHANGE)

    def test_tie_deep_supply_undercuts(self):
        d = decide(ctx(my_pct_off=80.0, comp_prices=(2.0,), floor_units=50), P(max_step_pp=50.0))
        self.assertEqual(d.reason, Reason.UNDERCUT_TIE_DEEP_SUPPLY)
        self.assertLess(d.target_price, 2.0)

    def test_already_cheapest_raises(self):
        d = decide(ctx(my_pct_off=85.0, comp_prices=(2.0, 3.0)), P())
        self.assertEqual(d.reason, Reason.ALREADY_CHEAPEST_RAISE)
        self.assertLess(d.target_price, 2.0)                  # 仍然最便宜
        self.assertGreater(d.target_price, 2.0 * 0.97)        # 但不多让

    def test_tier_metric_ignores_floor_units(self):
        d = decide(ctx(my_pct_off=60.0, comp_prices=(2.0, 2.5, 3.0, 4.0), floor_units=99),
                   P(supply_metric="tier", match_depth_max=1))
        self.assertEqual(d.reason, Reason.MATCH_FLOOR_LOW_SUPPLY)

    def test_total_metric(self):
        d = decide(ctx(my_pct_off=60.0, comp_prices=(2.0, 3.0), floor_units=1, supply_units=50),
                   P(supply_metric="total", match_supply_max=5))
        self.assertEqual(d.reason, Reason.UNDERCUT_FLOOR_DEEP_SUPPLY)

    def test_both_metric(self):
        cfg = P(supply_metric="both", match_floor_units_max=1, match_supply_max=1)
        d = decide(ctx(comp_prices=(2.0, 3.0), floor_units=9, supply_units=20), cfg)
        self.assertEqual(d.reason, Reason.UNDERCUT_FLOOR_DEEP_SUPPLY)
        d2 = decide(ctx(comp_prices=(2.0, 3.0), floor_units=9, supply_units=1), cfg)
        self.assertEqual(d2.reason, Reason.MATCH_FLOOR_LOW_SUPPLY)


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
        d = decide(ctx(comp_prices=(2.0, 2.5), floor_units=300, quota_remaining=5.0),
                   P(low_quota_pct=20.0))
        self.assertEqual(d.action, HOLD)
        self.assertEqual(d.reason, Reason.HOLD_LOW_QUOTA_NO_UNDERCUT)

    def test_low_quota_allows_raise(self):
        d = decide(ctx(my_pct_off=85.0, comp_prices=(2.0, 3.0), quota_remaining=5.0),
                   P(low_quota_pct=20.0))
        self.assertEqual(d.action, SET)
        self.assertEqual(d.reason, Reason.ALREADY_CHEAPEST_RAISE)

    def test_deadband(self):
        d = decide(ctx(my_pct_off=60.0, comp_prices=(4.02,)), P(deadband_pct=1.0, max_step_pp=50.0))
        self.assertEqual(d.action, HOLD)
        self.assertEqual(d.reason, Reason.HOLD_WITHIN_DEADBAND)

    def test_step_limit(self):
        d = decide(ctx(my_pct_off=60.0, comp_prices=(0.9, 0.9), floor_units=300),
                   P(max_step_pp=0.5))
        self.assertEqual(d.action, SET)
        self.assertLessEqual(abs(d.target_pct_off - 60.0), 0.5 + 1e-9)

    def test_threshold_cap_marks_capped(self):
        d = decide(ctx(my_pct_off=85.0, comp_prices=(0.6, 0.7), floor_units=300),
                   P(max_pct_off=92.0, max_step_pp=50.0))
        self.assertEqual(d.action, SET)
        self.assertEqual(d.target_pct_off, 92.0)
        self.assertTrue(d.capped)

    def test_absolute_floor(self):
        d = decide(ctx(my_pct_off=85.0, comp_prices=(0.4, 0.5), floor_units=300),
                   P(min_price_pct_of_official=5.0, max_pct_off=99.0, max_step_pp=50.0))
        self.assertEqual(d.action, SET)
        self.assertGreaterEqual(d.target_price, 0.5 - 1e-9)

    def test_min_price_abs_override(self):
        cfg = {"min_price_abs": {"cc/demo": 0.42}, "max_step_pp": 50.0, "max_pct_off": 99.0}
        d = decide(ctx(my_pct_off=85.0, comp_prices=(0.4, 0.5), floor_units=300),
                   resolve(cfg, "cc/demo"))
        self.assertGreaterEqual(d.target_price, 0.42 - 1e-9)

    def test_threshold_blocks_undercut(self):
        """折扣上限挡住了：不能更便宜时必须明说，不能装作"无需调整"。"""
        # 官方 10，我在 98%（价 0.2），对手最低 0.15（98.5%），上限 98% -> 不能再便宜
        d = decide(ctx(my_pct_off=98.0, comp_prices=(0.15,), floor_units=300),
                   P(max_pct_off=98.0))
        self.assertEqual(d.action, HOLD)
        self.assertEqual(d.reason, Reason.HOLD_AT_THRESHOLD)
        self.assertTrue(d.capped)
        self.assertIn("max_pct_off", d.note)

    def test_threshold_blocks_match(self):
        d = decide(ctx(my_pct_off=98.0, comp_prices=(0.15,), floor_units=1),
                   P(max_pct_off=98.0))
        self.assertEqual(d.reason, Reason.HOLD_AT_THRESHOLD)
        self.assertTrue(d.capped)

    def test_threshold_allows_partial_undercut(self):
        """上限允许走一部分时仍然要改，并标记 capped。"""
        d = decide(ctx(my_pct_off=90.0, comp_prices=(0.02,), floor_units=300),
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
        d = decide(ctx(my_pct_off=60.0, comp_prices=(3.0,), market_min=2.0), P(max_step_pp=50.0))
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
        d = decide(ctx(my_pct_off=60.0, comp_prices=(2.0,), floor_units=300), P(max_step_pp=50.0))
        self.assertEqual(d.reason, Reason.UNDERCUT_FLOOR_DEEP_SUPPLY)
        self.assertAlmostEqual(d.target_pct_off, 80.1)
        self.assertAlmostEqual(d.target_price, 1.99)

    def test_undercut_one_step_even_when_floor_off_grid(self):
        # floor=2.005（pctOff 79.95，不在网格上）-> 最小的一格是 80.0
        d = decide(ctx(my_pct_off=60.0, comp_prices=(2.005,), floor_units=300), P(max_step_pp=50.0))
        self.assertAlmostEqual(d.target_pct_off, 80.0)
        self.assertLess(d.target_price, 2.005)

    def test_raise_hugs_the_tie_band(self):
        # 已最便宜：涨到"仍然严格最便宜"的最高价。同价带 = 2*0.5% = 0.015 -> 最高 1.98
        d = decide(ctx(my_pct_off=95.0, comp_prices=(2.0,), floor_units=2), P(max_step_pp=50.0))
        self.assertEqual(d.reason, Reason.ALREADY_CHEAPEST_RAISE)
        self.assertAlmostEqual(d.target_price, 1.98)
        self.assertAlmostEqual(d.target_pct_off, 80.2)

    def test_optional_extra_edge_costs_profit(self):
        # 想更保险可以多让（keep_cheapest_edge_pct > 0），代价是少赚
        d = decide(ctx(my_pct_off=95.0, comp_prices=(3.0,), floor_units=2),
                   P(max_step_pp=50.0, keep_cheapest_edge_pct=5.0))
        self.assertLess(d.target_price, 3.0 * 0.96)

    def test_match_never_undercuts(self):
        # 货少 -> 直接同价，绝不比最低价更低
        d = decide(ctx(my_pct_off=60.0, comp_prices=(2.0,), floor_units=1), P(max_step_pp=50.0))
        self.assertEqual(d.reason, Reason.MATCH_FLOOR_LOW_SUPPLY)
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
                "supply_metric": rnd.choice(["floor", "total", "tier", "both"]),
                "undercut_pct": rnd.choice([0.5, 1.0, 3.0]),
                "no_competitor_pct_off": rnd.choice([None, 70.0]),
                "suspicious_price_pct_of_official": rnd.choice([0.0, 0.05]),
                "dump_outlier_ratio": rnd.choice([0.0, 4.0]),
            }
            p = resolve(cfg, "cc/x")
            c = Context(model="cc/x", official=official, my_pct_off=my_pct,
                        comp_prices=comps,
                        floor_units=rnd.choice([1, 2, 5, 30, 700]),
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
            # 4) 让价/跟价不能因为取整反向（说好更便宜就必须更便宜）；
            #    唯一例外是被单轮限幅卡住（note 里有"限幅"），这时也允许只走一部分
            step_limited = "限幅" in d.note
            if d.floor is None:
                continue                       # 无竞品分支，没有最低价可比
            band = max(d.floor * p["tie_band_pct"] / 100.0, 1.5 * official * 0.001)
            if d.reason in (Reason.UNDERCUT_FLOOR_DEEP_SUPPLY, Reason.UNDERCUT_TIE_DEEP_SUPPLY) \
                    and not d.capped and not step_limited:
                self.assertLess(d.target_price, d.floor + 1e-12)
            if d.reason in (Reason.MATCH_FLOOR_LOW_SUPPLY, Reason.MATCH_FLOOR_TIE_LOW_SUPPLY) \
                    and not d.capped and not step_limited:
                self.assertLessEqual(d.target_price, d.floor + band + 1e-12)
            # 5) 已经最便宜时不许把自己降到最低价以下（那是白让）
            if d.reason is Reason.ALREADY_CHEAPEST_RAISE and not d.capped:
                self.assertLess(d.target_price, d.floor + 1e-12)


if __name__ == "__main__":
    unittest.main(verbosity=2)
