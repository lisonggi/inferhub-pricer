# -*- coding: utf-8 -*-
"""决策规则测试：三条规则 + 两类保护 + 边界不变量。

策略只有三条（见 decide.py 顶部）：
    对手比我多 -> 压一格   对手不比我多 -> 同价   我已最便宜 -> 必须涨（哪怕一格）
所以这里的用例也按这三条组织，任何"策略性旋钮"都不该出现在参数里。
"""
from __future__ import annotations

import random
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from inferhub_pricer.decide import (HOLD, SET, SKIP, Context, Reason, decide)  # noqa: E402
from inferhub_pricer.params import resolve                                    # noqa: E402
from inferhub_pricer.price import (PCT_MAX, PCT_MIN, next_cheaper_pct,   # noqa: E402
                                   pct_of, price_of)

OFF = 10.0          # 官方 input 价 $10/Mtok；pctOff 80 => $2.00，一格 0.1pp = $0.01


def P(**kw) -> dict:
    return resolve(kw, "cc/m1")


def ctx(**kw) -> Context:
    return Context(model="cc/m1", official=kw.pop("official", OFF), **kw)


def at(pct: float) -> Context:
    """我在 pctOff 对应的价位上（没有竞品数据时用来快速造上下文）。"""
    return None


class TestThreeRules(unittest.TestCase):
    """三条规则本身。"""

    def test_nothing_to_compare_holds(self):
        d = decide(ctx(my_pct_off=60.0), P())
        self.assertEqual((d.action, d.reason), (HOLD, Reason.HOLD_NO_COMPETITION))

    def test_more_rivals_undercut_exactly_one_tick(self):
        d = decide(ctx(my_pct_off=80.0, comp_prices=(2.0,), rival_units=200, my_units=50), P())
        self.assertEqual(d.action, SET)
        self.assertEqual(d.reason, Reason.UNDERCUT)
        self.assertAlmostEqual(d.target_price, 1.99, places=6)      # 只压一格
        self.assertAlmostEqual(d.delta_pp, 0.1, places=6)

    def test_fewer_rivals_match_the_floor(self):
        for rivals in (0, 10, 50):
            d = decide(ctx(my_pct_off=60.0, comp_prices=(2.0,), rival_units=rivals,
                           my_units=50), P())
            self.assertEqual(d.action, SET)
            self.assertEqual(d.reason, Reason.MATCH)
            self.assertAlmostEqual(d.target_price, 2.0, places=6)   # 一分不让

    def test_equal_rivals_match_not_undercut(self):
        d = decide(ctx(my_pct_off=60.0, comp_prices=(2.0,), rival_units=50, my_units=50), P())
        self.assertEqual(d.reason, Reason.MATCH)

    def test_already_same_price_holds(self):
        d = decide(ctx(my_pct_off=80.0, comp_prices=(2.0,), rival_units=10, my_units=50), P())
        self.assertEqual((d.action, d.reason), (HOLD, Reason.HOLD_NO_CHANGE))

    def test_cheapest_must_raise_to_just_below_the_next(self):
        """我已最便宜 -> 必须涨到"仍然最便宜"的最高价，哪怕只涨一格。"""
        d = decide(ctx(my_pct_off=85.0, comp_prices=(2.0, 3.0), my_units=5), P())
        self.assertEqual(d.action, SET)
        self.assertEqual(d.reason, Reason.RAISE)
        self.assertAlmostEqual(d.target_price, 1.99, places=6)      # 严格低于 2.0 的最高价
        self.assertLess(d.target_pct_off, 85.0)                     # 确实是涨价（折扣变小）

    def test_raise_by_a_single_tick(self):
        d = decide(ctx(my_pct_off=80.2, comp_prices=(2.0,), my_units=5), P())
        self.assertEqual(d.reason, Reason.RAISE)
        self.assertAlmostEqual(d.delta_pp, -0.1, places=6)

    def test_cannot_raise_any_more(self):
        """已经贴到"严格低于最低价的最好价位" -> 不能再涨，就保持。"""
        d = decide(ctx(my_pct_off=80.1, comp_prices=(2.0,), my_units=5), P())
        self.assertEqual((d.action, d.reason), (HOLD, Reason.HOLD_NO_CHANGE))


    def test_must_raise_whenever_possible(self):
        """核心不变量：只要还能往上涨一格、且仍是最便宜，就必须涨（不许有死区）。"""
        rnd = random.Random(7)
        for _ in range(2000):
            official = rnd.choice([0.5, 1.0, 5.0, 10.0])
            floor = round(official * rnd.uniform(0.2, 0.6), 8)     # 安全区：不触发砸价/离群
            my_pct = round(rnd.uniform(55.0, 99.0), 1)
            p = P(max_pct_off=rnd.choice([98.0, 99.9]), min_price_pct_of_official=0.1)
            d = decide(ctx(official=official, my_pct_off=my_pct, comp_prices=(floor,),
                           rival_units=1, my_units=5, slot=1, slot_count=1), p)
            if price_of(official, my_pct) >= floor:
                continue                                           # 不比最低价便宜 -> 不适用
            want = min(max(next_cheaper_pct(pct_of(official, floor)), PCT_MIN), 99.9)
            if want <= my_pct + 1e-9:
                continue                                           # 没有可涨空间
            self.assertEqual(d.action, SET, f"{official} {floor} {my_pct} -> {d.reason}")
            self.assertAlmostEqual(d.target_pct_off, want, places=9)

    def test_one_tick_raise_is_not_blocked_by_any_deadband(self):
        d = decide(ctx(my_pct_off=80.2, comp_prices=(2.0,), my_units=5,
                       slot=1, slot_count=1), P())
        self.assertEqual(d.action, SET)
        self.assertAlmostEqual(d.delta_pp, -0.1, places=9)


class TestProtections(unittest.TestCase):
    """两类保护：恶意砸价不跟；没货不追价。"""

    def test_malicious_dump_is_not_followed(self):
        d = decide(ctx(my_pct_off=80.0, comp_prices=(0.2,), rival_units=9, my_units=1),
                   P(suspicious_price_pct_of_official=3.0))
        self.assertEqual((d.action, d.reason), (HOLD, Reason.HOLD_SUSPICIOUS_FLOOR))

    def test_outlier_zombie_listing_is_not_followed(self):
        d = decide(ctx(my_pct_off=80.0, comp_prices=(0.05, 2.0), my_units=1), P())
        self.assertEqual((d.action, d.reason), (HOLD, Reason.HOLD_SUSPICIOUS_FLOOR))

    def test_no_supply_parks_one_tick_below_floor(self):
        """我没货 -> 不追价，但停在最低价下方一格（保证每轮还能判定）。"""
        d = decide(ctx(my_pct_off=60.0, comp_prices=(2.0,), rival_units=50, my_units=0), P())
        self.assertEqual(d.action, SET)
        self.assertEqual(d.reason, Reason.PARK_NO_SUPPLY)
        self.assertAlmostEqual(d.target_price, 1.99, places=6)

    def test_no_supply_already_parked_holds(self):
        d = decide(ctx(my_pct_off=80.1, comp_prices=(2.0,), rival_units=50, my_units=0), P())
        self.assertEqual((d.action, d.reason), (HOLD, Reason.HOLD_NO_SUPPLY))

    def test_no_supply_does_not_chase_a_race(self):
        """没货时最低价一路往下，我也不跟（跟了也接不住单）。"""
        for price in (2.0, 1.0, 0.5):
            d = decide(ctx(my_pct_off=80.1, comp_prices=(price,), rival_units=99, my_units=0), P())
            if price < 2.0:
                self.assertEqual(d.action, SET)          # 只是挪到新车位（停车）
                self.assertEqual(d.reason, Reason.PARK_NO_SUPPLY)


class TestBounds(unittest.TestCase):
    """钱相关的硬边界。"""

    def test_never_past_max_pct_off(self):
        d = decide(ctx(my_pct_off=85.0, comp_prices=(0.6, 0.7), rival_units=300, my_units=10),
                   P(max_pct_off=92.0))
        self.assertEqual((d.action, d.reason), (HOLD, Reason.HOLD_AT_THRESHOLD))

    def test_never_past_absolute_min_price(self):
        d = decide(ctx(my_pct_off=85.0, comp_prices=(0.4, 0.5), rival_units=300, my_units=10),
                   P(min_price_pct_of_official=5.0, max_pct_off=99.9))
        self.assertEqual((d.action, d.reason), (HOLD, Reason.HOLD_AT_THRESHOLD))

    def test_per_model_max_pct_off_is_respected(self):
        """单模型最高出价：全局 98 让不下去的模型，单独设 99.9 就能让。"""
        kw = dict(my_pct_off=85.0, comp_prices=(0.15, 0.2), rival_units=300, my_units=1)
        blocked = decide(ctx(**kw), P())
        self.assertEqual((blocked.action, blocked.reason), (HOLD, Reason.HOLD_AT_THRESHOLD))
        allowed = decide(ctx(**kw), resolve({"model_max_pct_off": {"cc/m1": 99.9}}, "cc/m1"))
        self.assertEqual(allowed.action, SET)
        self.assertEqual(allowed.reason, Reason.UNDERCUT)
        self.assertGreater(allowed.target_pct_off, 98.0)

    def test_wildcard_model_max(self):
        p = resolve({"model_max_pct_off": {"cc/*": 99.5}}, "cc/m1")
        self.assertAlmostEqual(p["max_pct_off"], 99.5)

    def test_exact_model_beats_wildcard(self):
        p = resolve({"max_pct_off": 97.0,
                     "model_max_pct_off": {"cc/*": 99.5, "cc/m1": 96.0}}, "cc/m1")
        self.assertAlmostEqual(p["max_pct_off"], 96.0)

    def test_unpriced_model_is_skipped(self):
        d = decide(ctx(my_pct_off=None, my_price=None, comp_prices=(2.0,), my_units=1), P())
        self.assertEqual((d.action, d.reason), (SKIP, Reason.SKIP_NOT_LISTED))

    def test_no_official_price_is_skipped(self):
        d = decide(Context(model="cc/m1", official=0.0, comp_prices=(2.0,)), P())
        self.assertEqual(d.reason, Reason.SKIP_NO_OFFICIAL_PRICE)


class TestInvariants(unittest.TestCase):
    """随机抽查不变量：落 0.1 网格、不越界、方向正确。"""

    def test_fuzz(self):
        rnd = random.Random(20261113)
        for _ in range(3000):
            official = rnd.choice([0.5, 1.0, 3.0, 10.0, 60.0])
            my_pct = rnd.choice([None] + [50.0, 70.0, 85.0, 95.0, 98.0, 99.5])
            floor = round(official * rnd.uniform(0.01, 0.5), 8)
            comps = (floor,) if rnd.random() < 0.6 else (floor, floor * 1.4)
            my_units = rnd.choice([None, 0, 1, 12, 50])
            rival_units = rnd.choice([0, 1, 12, 500])
            p = P(max_pct_off=rnd.choice([92.0, 98.0, 99.9]),
                  min_price_pct_of_official=rnd.choice([0.1, 1.0, 5.0]),
                  suspicious_price_pct_of_official=rnd.choice([0.0, 0.5, 3.0]))
            d = decide(ctx(official=official, my_pct_off=my_pct, comp_prices=comps,
                           my_units=my_units, rival_units=rival_units), p)
            if d.action != SET:
                continue
            t = d.target_pct_off
            self.assertIsNotNone(t)
            self.assertGreaterEqual(t, PCT_MIN - 1e-9)
            self.assertLessEqual(t, PCT_MAX + 1e-9)
            self.assertLessEqual(t, min(p["max_pct_off"], 99.9) + 1e-9)      # 不越护城河
            self.assertAlmostEqual(round(t * 10) / 10, t, places=9)           # 落在 0.1 网格
            self.assertGreaterEqual(d.target_price,
                                    official * p["min_price_pct_of_official"] / 100.0 - 1e-9)
            if d.reason is Reason.RAISE:
                self.assertLess(d.target_price, d.floor + 1e-12)              # 涨价也必须最便宜
            if d.reason is Reason.UNDERCUT:
                self.assertLess(d.target_price, d.floor + 1e-12)              # 让价必须真便宜
            if my_pct is not None:
                self.assertLessEqual(abs(d.target_pct_off - my_pct), 100.0)


class TestSupplyNote(unittest.TestCase):
    """给用户看的说明必须说清「我几家 / 对手几家 / 这个数怎么来的」。"""

    def test_mentions_both_sides_and_method(self):
        c = ctx(my_pct_off=80.0, comp_prices=(2.0,), rival_units=8, my_units=12,
                my_units_source="measured", slot_method="swap", slot_age=30)
        d = decide(c, P())
        self.assertIn("对手 8 家", d.note)
        self.assertIn("我 12 家", d.note)
        self.assertIn("差分", d.note)

    def test_no_book_says_not_a_price_problem(self):
        c = ctx(my_pct_off=80.0, comp_prices=(3.0,), rival_units=513, my_units=0,
                my_units_source="no-book", unlisted=True, unlisted_rounds=3)
        d = decide(c, P())
        self.assertIn("没把我的卖单挂出去", d.note)
        self.assertIn("不是价格问题", d.note)

    def test_uncalibrated_is_said_out_loud(self):
        c = ctx(my_pct_off=80.0, comp_prices=(2.0,), rival_units=8, my_units=None)
        d = decide(c, P())
        self.assertIn("还没量出来", d.note)

    def test_raise_blocked_when_tier_might_be_shared(self):
        """还没量出我几家、而这一档明显不止我 —— 先不涨价（怕涨到同价对手头上）。"""
        c = ctx(my_pct_off=85.0, comp_prices=(2.0, 3.0), my_units=20, slot=None, slot_count=20)
        d = decide(c, P())
        self.assertEqual((d.action, d.reason), (HOLD, Reason.HOLD_NO_CALIBRATION))


if __name__ == "__main__":
    unittest.main()
