# -*- coding: utf-8 -*-
"""控制层测试：**档位决定锚点，护栏决定底线**。

定价策略只有一个意图来源 —— 用户选的档位（惜售 / 稳价 / 抢单 / 压价 / 清仓）；
其余全是护栏（最高折扣 / 绝对底价 / 抬价额度 / 熔断 / 不领跌）与保护（砸价不跟）。

⚠ 这里删掉了四样东西，都是有意的：
  1. 「产能吃满就自动涨价」—— 产能吃满只说明现在没货，不代表市场肯出更高价。
  2. 「卖不动就自动试一格 / 对手多就自动破价」—— 便宜多少由档位说话。
  3. 「试价 -> 回撤 / 恢复到合理价 / 同步市场价」—— 那是第二个价格来源，会和档位
     锚点互相覆盖（线上表现为 20 分钟一次的极限环，见 CHANGELOG 4.7.0）。
  4. 「号池没货就不动价」—— 账号有没有额度是平台侧的事，与"该挂多少钱"无关。
"""
from __future__ import annotations

import random
import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from inferhub_pricer.control import (HOLD, SET, SKIP, Reason, decide,   # noqa: E402
                                     anchor_pct, combo_of, state_label,
                                     strategy_label)
from inferhub_pricer.params import resolve                              # noqa: E402
from inferhub_pricer.price import PCT_MAX, PCT_MIN                      # noqa: E402
from tests.facts import make_est, make_facts                            # noqa: E402

OFF = 10.0            # 官方 input 价 $10/Mtok；pctOff 80 => $2.00（一格 0.1pp = $0.01）

# 旧五档 → 新组合（只用于让老测试继续可读；新代码不再有这五个名字）
LEGACY = {"shy": ("high", "raise", "pct"),
          "steady": ("ref", "match", "pct"),
          "fast": ("ref", "cut", "pct"),
          "clear": ("low", "cut", "pct"),
          "push": ("low", "cut", "pct")}


def P(**kw) -> dict:
    return resolve(kw, "cc/m1")


def S(mode: str = "ref", action: str = "", unit: str = "pct", **kw) -> dict:
    if not action and mode in LEGACY:
        target, action, unit = LEGACY[mode]
    else:
        target = mode
        action = action or "match"
    return resolve({"strategy_target": target, "strategy_action": action,
                    "strategy_unit": unit, **kw}, "cc/m1")


def run(facts, params=None, est=None):
    return decide(facts, est if est is not None else make_est(facts.model),
                  params or P())


class TestStrategyLadder(unittest.TestCase):
    """目标 × 策略 × 幅度：同一份市场，只换组合，落点必须可解释、可单调。"""

    def test_combo_anchors_are_ordered(self):
        ref, floor = 94.3, 94.3
        raise_ = anchor_pct("ref", "raise", "pct", ref, floor)
        match = anchor_pct("ref", "match", "pct", ref, floor)
        cut = anchor_pct("ref", "cut", "pct", ref, floor)
        self.assertEqual((raise_, match, cut), (94.2, 94.3, 94.4))
        self.assertEqual([raise_, match, cut], sorted([raise_, match, cut]))

    def test_bad_value_falls_back_to_the_default_combo(self):
        self.assertEqual(combo_of({}), ("ref", "match", "pct"))
        self.assertEqual(combo_of({"strategy_target": "nonsense",
                                   "strategy_action": "nope",
                                   "strategy_unit": "x"}), ("ref", "match", "pct"))
        self.assertEqual(strategy_label({"strategy_target": "low",
                                         "strategy_action": "cut",
                                         "strategy_unit": "tier"}),
                         "最便宜档·压价·相邻档")

    def test_match_follows_the_market_bulk(self):
        """主力档·同价：我比主力贵 -> 跟到主力档（一分不多让）。"""
        d = run(make_facts(my_pct=78.0, book=((2.0, 30),)))
        self.assertEqual((d.action, d.reason), (SET, Reason.MATCH))
        self.assertAlmostEqual(d.target_pct_off, 80.0, places=6)       # $2.00
        self.assertAlmostEqual(d.anchor_pct_off, 80.0, places=6)

    def test_match_holds_when_already_there(self):
        d = run(make_facts(my_pct=80.0, book=((2.0, 30),)))
        self.assertEqual((d.action, d.reason), (HOLD, Reason.HOLD_AT_TARGET))
        self.assertIsNone(d.target_pct_off)
        self.assertIn("主力档", d.reason_text)
        self.assertIn("80", d.reason_text)

    def test_match_raises_back_to_the_bulk(self):
        """主力档·同价：我比主力便宜 -> 抬回主力档（不白送利润）。"""
        d = run(make_facts(my_pct=85.0, book=((2.0, 30),)))
        self.assertEqual((d.action, d.reason), (SET, Reason.RAISE_MARKET))
        self.assertAlmostEqual(d.target_pct_off, 80.0, places=6)
        self.assertAlmostEqual(d.delta_pp, 5.0, places=6)              # 抬价 -> 正数

    def test_cut_undercuts_one_tick(self):
        d = run(make_facts(my_pct=78.0, book=((2.0, 30),)), S("fast"))
        self.assertEqual((d.action, d.reason), (SET, Reason.UNDERCUT))
        self.assertAlmostEqual(d.target_pct_off, 80.1, places=6)       # $1.99

    def test_cut_by_tier_falls_back_when_there_is_no_cheaper_tier(self):
        d = run(make_facts(my_pct=78.0, book=((1.8, 5), (2.0, 30))),
                S("ref", "cut", "tier"))
        self.assertEqual(d.reason, Reason.UNDERCUT)
        self.assertAlmostEqual(d.target_pct_off, 82.1, places=6)       # 没有更便宜的档 -> 一格

    def test_raise_stays_above_the_bulk(self):
        """抬价（更贵）：挂得比目标价贵一格（宁可不出单，也不贱卖）。"""
        d = run(make_facts(my_pct=78.0, book=((2.0, 30),)), S("shy"))
        self.assertEqual((d.action, d.reason), (SET, Reason.UNDERCUT))
        self.assertAlmostEqual(d.target_pct_off, 79.9, places=6)       # $2.01
        self.assertGreater(d.target_price, 2.0, "抬价必须比目标价贵")

    def test_low_target_cuts_below_the_cheapest_seller(self):
        """目标=最便宜档 + 压价：压过全场最低一格（簿里最低 1.8，目标 1.78）。"""
        d = run(make_facts(my_pct=78.0, book=((1.8, 5), (2.0, 30))), S("clear"))
        self.assertEqual(d.reason, Reason.UNDERCUT)
        self.assertAlmostEqual(d.target_pct_off, 82.1, places=6)
        self.assertLess(d.target_price, 1.8)

    def test_no_account_or_capacity_fields_are_priced_on(self):
        """**用户要的那条回归**：事实里不再有任何"我有几个账号 / 产能"的口径。"""
        f = make_facts(my_pct=80.0, book=((2.0, 3), (2.5, 20)), my_live=3)
        for gone in ("routable", "capacity_full", "drained_ratio", "remaining_pct",
                     "tier_units"):
            self.assertFalse(hasattr(f, gone), f"Facts 里不该再有 {gone}")
        self.assertEqual(f.removed, 3)
        self.assertAlmostEqual(f.floor, 2.5)          # 只剩对手那一档
        d = run(f)
        self.assertEqual(d.action, SET)

    def test_zero_live_accounts_still_prices_normally(self):
        """号池一个能接单的账号都没有，也不许因此不动价（额度问题 ≠ 价格问题）。"""
        d = run(make_facts(my_pct=75.0, book=((2.0, 30),), my_live=0))
        self.assertEqual((d.action, d.reason), (SET, Reason.MATCH))
        self.assertAlmostEqual(d.target_pct_off, 80.0, places=6)


class TestUndercutHonoursStrategy(unittest.TestCase):
    """用户拍板（2026-12-14）：设置了「压价」就要真的压，不再被"不领跌"挡。

    "别拿自己当参照"由 `market.minus_me` 保证（扣掉我在簿里的那一块，见 TestSelfRemoval）；
    恶意砸价由 `market.legit` 保证。策略说什么就执行什么。
    """

    def test_fast_undercuts_even_when_tied_with_the_cheapest(self):
        d = run(make_facts(my_pct=80.0, book=((2.0, 30),)), S("fast"))
        self.assertEqual((d.action, d.reason), (SET, Reason.UNDERCUT))
        self.assertAlmostEqual(d.target_pct_off, 80.1, places=6)

    def test_push_undercuts_even_when_tied_with_the_cheapest(self):
        d = run(make_facts(my_pct=80.0, book=((2.0, 30),)), S("push"))
        self.assertEqual((d.action, d.reason), (SET, Reason.UNDERCUT))

    def test_clear_undercuts_even_when_i_am_the_cheapest(self):
        d = run(make_facts(my_pct=80.0, book=((2.0, 30),)), S("clear"))
        self.assertEqual((d.action, d.reason), (SET, Reason.UNDERCUT))

    def test_cut_is_allowed_when_the_market_has_already_moved_below_me(self):
        """市场比我先动了（主力更便宜）-> 跟跌。"""
        d = run(make_facts(my_pct=78.0, book=((2.0, 30),)), S("fast"))
        self.assertEqual((d.action, d.reason), (SET, Reason.UNDERCUT))
        self.assertAlmostEqual(d.target_pct_off, 80.1, places=6)

    def test_raise_is_never_blocked(self):
        """抬价永远放行：市场涨上去还不跟 = 白丢利润。"""
        d = run(make_facts(my_pct=85.0, book=((2.0, 30),)))
        self.assertEqual((d.action, d.reason), (SET, Reason.RAISE_MARKET))


class TestSelfRemoval(unittest.TestCase):
    """扣自己：`my_live` = 我在架账号数（= /publisher/pool 的 routable）。

    规则只有一条（`market.minus_me`）：从簿里扣掉 `my_live` 家，读不到就扣 1 家。
    关键不变量 —— **扣完之后参照价不能是我自己的价**，否则整个策略就变成跟着自己走。
    """

    def test_whole_tier_was_me_so_there_is_no_competition(self):
        """整档都是我 -> 没有对手 -> 设到这个模型允许的最低折扣（最贵一端）。"""
        d = run(make_facts(my_pct=80.0, book=((2.0, 54),), my_live=54))
        self.assertEqual((d.action, d.reason), (SET, Reason.SET_LOWEST))
        self.assertAlmostEqual(d.target_pct_off, 50.0, places=1)
        self.assertFalse(d.capped)
        self.assertTrue(d.range_clamped)

    def test_rivals_sharing_my_price_keep_the_tier(self):
        f = make_facts(my_pct=80.0, book=((2.0, 100),), my_live=54)
        self.assertEqual(f.removed, 54)
        self.assertEqual(f.floor_units, 46)
        self.assertAlmostEqual(f.floor, 2.0)

    def test_my_own_cheap_price_is_not_judged_as_a_dump(self):
        """线上真实故障：我停在自己的低价上（比全场便宜 13 倍）-> 被当成砸价。

        扣掉我这一档之后，主力档应该是真正的人群，而不是我自己的影子。
        """
        f = make_facts(official=0.086, my_pct=98.6, my_live=54,
                       book=((0.001204, 54), (0.016254, 114), (0.01634, 72)))
        self.assertEqual(f.removed, 54)
        d = run(f)
        self.assertNotEqual(d.reason, Reason.HOLD_SUSPICIOUS_FLOOR)
        self.assertEqual((d.action, d.reason), (SET, Reason.RAISE_MARKET))
        self.assertAlmostEqual(d.target_pct_off, 81.1, places=1)

    def test_unknown_live_only_removes_one(self):
        f = make_facts(my_pct=80.0, book=((2.0, 7),))
        self.assertEqual(f.removed, 1)
        self.assertEqual(f.floor_units, 6)

    def test_unknown_live_cut_still_follows_the_strategy(self):
        """读不到 k 时只扣 1 家：参照价可能落在我这一档上。

        「同价」这时是已对齐（不动）；「压价」按策略便宜一格 —— 用户拍板。
        "别拿自己当参照"由 `minus_me` 在 k 已知时保证（见 TestSelfRemoval）。
        """
        book = ((2.0, 30),)          # 整档都在我这个价上
        d = run(make_facts(my_pct=80.0, book=book), S("steady"))
        self.assertEqual(d.action, HOLD)
        for mode in ("fast", "push", "clear"):
            d = run(make_facts(my_pct=80.0, book=book), S(mode))
            self.assertEqual((d.action, d.reason), (SET, Reason.UNDERCUT),
                             f"{mode} 应该按策略便宜一格")
            self.assertAlmostEqual(d.target_pct_off, 80.1, places=6)


class TestProtections(unittest.TestCase):
    """保护：砸价不跟；零星僵尸单忽略。"""

    def test_no_rivals_sets_the_lowest_discount(self):
        """没有对手 -> 不再原地不动，设到允许的最低折扣（最贵一端，默认 50%）。"""
        d = run(make_facts(my_pct=80.0, book=()), P(max_pct_off=89.9))
        self.assertEqual((d.action, d.reason), (SET, Reason.SET_LOWEST))
        self.assertAlmostEqual(d.target_pct_off, 50.0, places=1)
        self.assertFalse(d.capped)
        self.assertTrue(d.range_clamped)
        self.assertIn("没有别的卖家", d.reason_text)

    def test_no_rivals_already_at_lowest_discount_holds_ceiling(self):
        d = run(make_facts(my_pct=50.0, book=()), P())
        self.assertEqual((d.action, d.reason), (HOLD, Reason.HOLD_AT_CEILING))
        self.assertIsNone(d.target_pct_off)

    def test_no_rivals_still_respects_manual_price(self):
        """手动 > 范围 > 策略：有手动锁时，没对手也不改价。"""
        f = make_facts(my_pct=80.0, book=())
        f.manual_pct, f.manual_until = 80.0, time.time() + 600
        d = run(f, P(max_pct_off=89.9))
        self.assertEqual((d.action, d.reason), (HOLD, Reason.HOLD_MANUAL))
        self.assertIsNone(d.target_pct_off)

    def test_no_rivals_respects_min_discount_bound(self):
        """落点是该模型生效的最低折扣（不是固定 50）：平台 / 全局 / 单模型谁最贵听谁。"""
        d = run(make_facts(my_pct=80.0, book=()), P(min_pct_off=60.0))
        self.assertEqual((d.action, d.reason), (SET, Reason.SET_LOWEST))
        self.assertAlmostEqual(d.target_pct_off, 60.0, places=1)
        # 平台允许的最贵价（maxAsk=4 -> 官方 10 的 60% 折扣）
        d2 = run(make_facts(my_pct=80.0, book=(), max_ask=4.0), P())
        self.assertEqual((d2.action, d2.reason), (SET, Reason.SET_LOWEST))
        self.assertAlmostEqual(d2.target_pct_off, 60.0, places=1)
        # 单模型最低折扣覆盖全局：以模型的 75% 为落点
        d3 = run(make_facts(my_pct=80.0, book=()),
                 P(model_min_pct_off={"cc/m1": 75.0}))
        self.assertEqual((d3.action, d3.reason), (SET, Reason.SET_LOWEST))
        self.assertAlmostEqual(d3.target_pct_off, 75.0, places=1)

    def test_malicious_dump_is_not_followed(self):
        f = make_facts(my_pct=60.0, book=((0.2, 3),), sus_pct=3.0)
        d = run(f)
        self.assertEqual((d.action, d.reason), (HOLD, Reason.HOLD_SUSPICIOUS_FLOOR))

    def test_thin_zombie_listing_is_simply_ignored(self):
        """零星僵尸挂单（2 家）不算市场：不去跟它，按主力档那一档定价。"""
        d = run(make_facts(my_pct=60.0, book=((0.05, 2), (2.0, 10))))
        self.assertGreater(d.target_price or 0, 0.05 * 10)
        self.assertEqual(d.reason, Reason.MATCH)

    def test_fat_dump_is_still_not_followed(self):
        f = make_facts(my_pct=60.0, book=((0.02, 900),), sus_pct=3.0)
        d = run(f)
        self.assertEqual((d.action, d.reason), (HOLD, Reason.HOLD_SUSPICIOUS_FLOOR))

    def test_clear_does_not_chase_a_thin_zombie(self):
        """清仓是唯一会去跟"全场最便宜档"的档位 —— 那条尾巴像僵尸单时改用主力档。"""
        book = ((0.5, 2), (1.0, 20), (1.02, 20), (1.05, 20))
        d = run(make_facts(my_pct=60.0, book=book), S("clear"))
        self.assertEqual(d.action, SET)
        self.assertAlmostEqual(d.target_pct_off, 90.1, places=6)   # 主力 90% + 一格
        self.assertIn("僵尸", d.note)

    def test_clear_follows_a_normal_cheapest(self):
        """没有离群：清仓照旧压过全场最低一格。"""
        book = ((0.8, 10), (1.0, 20), (1.02, 20))
        d = run(make_facts(my_pct=60.0, book=book), S("clear"))
        self.assertEqual(d.action, SET)
        self.assertAlmostEqual(d.target_pct_off, 92.1, places=6)

    def test_a_big_cheap_tier_is_the_market_not_a_dump(self):
        """大几十家撑着的便宜档就是市场 —— 不能一边说它是主力档、一边说它是砸价。"""
        book = ((0.5, 50), (1.0, 5), (1.02, 5), (1.05, 5))
        d = run(make_facts(my_pct=60.0, book=book))
        self.assertEqual((d.action, d.reason), (SET, Reason.MATCH))
        self.assertAlmostEqual(d.target_pct_off, 95.0, places=6)      # 跟着 0.5 走（95%）

    def test_prices_against_market_bulk_not_thin_tails(self):
        """真实局面：3 个散户跟我同价，市场主力在 94.3%（178 家）。

        参照价必须取市场主力档，不能被零星小档牵着走。
        """
        book = ((0.01848, 76), (0.02376, 3), (0.033, 1), (0.03762, 178),
                (0.04092, 27), (0.0429, 1180))
        d = run(make_facts(official=0.66, my_pct=97.2, book=book, my_live=73))
        self.assertEqual(d.action, SET)
        self.assertEqual(d.reason, Reason.RAISE_MARKET)
        self.assertAlmostEqual(d.target_pct_off, 94.3, places=6)       # 主力档那一档
        self.assertAlmostEqual(d.anchor_pct_off, 94.3, places=6)
        self.assertGreater(d.target_price or 0, 0.01848 * 1.9)         # 价格翻倍


class TestBounds(unittest.TestCase):
    """钱相关的硬边界。"""

    def test_never_past_max_pct_off(self):
        d = run(make_facts(my_pct=92.0, book=((0.6, 300),)), P(max_pct_off=92.0))
        self.assertEqual((d.action, d.reason), (HOLD, Reason.HOLD_AT_THRESHOLD))
        self.assertTrue(d.capped)

    def test_never_past_absolute_min_price(self):
        d = run(make_facts(my_pct=95.0, book=((0.4, 300),)),
                P(min_price_pct_of_official=5.0, max_pct_off=99.9))
        self.assertEqual((d.action, d.reason), (HOLD, Reason.HOLD_AT_THRESHOLD))

    def test_absolute_floor_still_allows_raising(self):
        d = run(make_facts(my_pct=98.0, book=((0.4, 300),)),
                P(min_price_pct_of_official=5.0, max_pct_off=99.9))
        self.assertEqual(d.action, SET)
        self.assertAlmostEqual(d.target_pct_off, 95.0, places=6)

    def test_most_expensive_bound_is_not_labelled_capped(self):
        """顶到最低折扣 / 平台最贵价那一端不叫「封顶」（那是最高折扣那一端）。"""
        d = run(make_facts(my_pct=50.0, book=((5.0, 30),)), S("ref", "raise", "tier"))
        self.assertEqual(d.action, HOLD)
        self.assertEqual(d.reason, Reason.HOLD_AT_CEILING)
        self.assertFalse(d.capped)
        self.assertEqual(state_label(d.reason), "最贵价")

    def test_tier_falls_back_to_one_tick_when_the_next_tier_is_far(self):
        """隔着一整簇（>5pp）不算"相邻档"：退回 0.1pp，别一把跳到几十 pp 外。"""
        # 主力 82.8%，市场另一簇在 50% —— 抬价不该跳到 50
        self.assertEqual(anchor_pct("ref", "raise", "tier", 82.8, 82.8, (50.0, 82.8)), 82.7)
        self.assertEqual(anchor_pct("ref", "cut", "tier", 50.0, 50.0, (50.0, 95.0)), 50.1)

    def test_per_model_max_pct_off_is_respected(self):
        kw = dict(my_pct=98.0, book=((0.15, 300), (0.2, 10)))
        blocked = run(make_facts(**kw), P())
        self.assertEqual((blocked.action, blocked.reason), (HOLD, Reason.HOLD_AT_THRESHOLD))
        allowed = run(make_facts(**kw),
                      resolve({"model_max_pct_off": {"cc/m1": 99.9}}, "cc/m1"))
        self.assertEqual(allowed.action, SET)
        self.assertGreater(allowed.target_pct_off, 98.0)

    def test_unpriced_model_is_skipped(self):
        d = run(make_facts(my_pct=None, not_priced=True, book=((2.0, 30),)))
        self.assertEqual((d.action, d.reason), (SKIP, Reason.SKIP_NOT_LISTED))

    def test_no_official_price_is_skipped(self):
        self.assertIsNone(make_facts(official=0.0))
        from inferhub_pricer.sensing import ModelFacts
        d = decide(ModelFacts(model="cc/m1", official=0.0), make_est(), P())
        self.assertEqual(d.reason, Reason.SKIP_NO_OFFICIAL_PRICE)


class TestInvariants(unittest.TestCase):
    """随机抽查：落 0.1 网格、不越界、方向对；五个档位都要过。"""

    def test_fuzz(self):
        rnd = random.Random(20261115)
        for _ in range(3000):
            official = rnd.choice([0.5, 1.0, 3.0, 10.0, 60.0])
            my_pct = rnd.choice([50.0, 70.0, 85.0, 95.0, 98.0, 99.5])
            floor = round(official * rnd.uniform(0.02, 0.6), 8)
            rival = rnd.choice([1, 12, 300])
            my_live = rnd.choice([None, 1, 5, 71])
            p = P(strategy_target=rnd.choice(["high", "ref", "low"]),
                  strategy_action=rnd.choice(["raise", "match", "cut"]),
                  strategy_unit=rnd.choice(["pct", "tier"]),
                  max_pct_off=rnd.choice([92.0, 98.0, 99.9]),
                  min_price_pct_of_official=rnd.choice([0.1, 1.0, 5.0]),
                  suspicious_price_pct_of_official=rnd.choice([0.0, 0.5, 3.0]))
            f = make_facts(official=official, my_pct=my_pct, book=((floor, rival),),
                           my_live=my_live)
            if f is None:
                continue
            d = decide(f, make_est(), p)
            self.assertIn("·", d.strategy)
            if d.action != SET:
                continue
            t = d.target_pct_off
            self.assertIsNotNone(t)
            self.assertGreaterEqual(t, PCT_MIN - 1e-9)
            self.assertLessEqual(t, PCT_MAX + 1e-9)
            self.assertLessEqual(t, min(p["max_pct_off"], 99.9) + 1e-9)   # 不越护城河
            self.assertAlmostEqual(round(t * 10) / 10, t, places=9)        # 落 0.1 网格
            need = official * p["min_price_pct_of_official"] / 100.0
            self.assertGreaterEqual(d.target_price, need - 1e-9)          # 不破底价
            if d.reason is Reason.UNDERCUT:                               # 抬价必须真便宜
                self.assertLess(d.delta_pp, 0)
            if d.reason is Reason.RAISE_MARKET:                           # 抬价必须真变贵
                self.assertGreater(d.delta_pp, 0)


class TestNotes(unittest.TestCase):
    """给用户看的说明必须说清「主力档在哪、对手几家、落到哪一格」。"""

    def test_mentions_the_market_and_the_rivals(self):
        d = run(make_facts(my_pct=75.0, book=((2.0, 20),)))
        self.assertIn("主力档", d.note)
        self.assertIn("对手共", d.note)

    def test_explains_the_ladder_and_the_anchor(self):
        d = run(make_facts(my_pct=75.0, book=((2.0, 20),)), S("fast"))
        self.assertIn("「主力档·压价·0.1pp」", d.note)
        self.assertIn("锚点", d.note)


class TestStateGates(unittest.TestCase):
    """状态互斥：手动锁 > 号池没货 > 档位锚点（不领跌在锚点里面）。"""

    def test_manual_lock_wins_and_says_so(self):
        """你亲手定的价，锁定期内档位不许覆盖它。"""
        f = make_facts(my_pct=90.0, book=((2.0, 30),))
        f.manual_pct, f.manual_until = 90.0, time.time() + 600
        d = run(f, S("fast"))
        self.assertEqual((d.action, d.reason), (HOLD, Reason.HOLD_MANUAL))
        self.assertIn("手动", d.reason_text)
        self.assertEqual(state_label(d.reason), "手动锁")
        self.assertIn("主力档·压价·0.1pp", d.note)   # 说明里要写清组合本来想挂哪一格

    def test_manual_lock_lets_go_when_it_expires(self):
        f = make_facts(my_pct=90.0, book=((2.0, 30),))
        f.manual_until = time.time() - 1
        d = run(f, S("fast"))
        self.assertEqual(d.action, SET)       # 锁过期 -> 回到档位

    def test_every_state_has_a_label(self):
        for reason in Reason:
            self.assertTrue(state_label(reason), f"{reason.value} 没有状态词")


if __name__ == "__main__":
    unittest.main()

class TestComboLandsOnRealTiers(unittest.TestCase):
    """组合落在市场**真实存在**的价位上；幅度=档位 时取相邻真实档。"""

    LADDER = (80.0, 88.0, 90.0, 95.0)      # 真实价位（折扣 %，升序 = 从贵到便宜）

    def test_targets_pick_high_ref_low(self):
        self.assertEqual(anchor_pct("high", "match", "pct", 90.0, 95.0, self.LADDER), 80.0)
        self.assertEqual(anchor_pct("ref", "match", "pct", 90.0, 95.0, self.LADDER), 90.0)
        self.assertEqual(anchor_pct("low", "match", "pct", 90.0, 95.0, self.LADDER), 95.0)

    def test_action_by_pct_is_one_tick(self):
        self.assertEqual(anchor_pct("ref", "raise", "pct", 90.0, 95.0, self.LADDER), 89.9)
        self.assertEqual(anchor_pct("ref", "match", "pct", 90.0, 95.0, self.LADDER), 90.0)
        self.assertEqual(anchor_pct("ref", "cut", "pct", 90.0, 95.0, self.LADDER), 90.1)

    def test_action_by_tier_is_the_neighbouring_real_tier(self):
        self.assertEqual(anchor_pct("ref", "raise", "tier", 90.0, 95.0, self.LADDER), 88.0)
        self.assertEqual(anchor_pct("ref", "cut", "tier", 90.0, 95.0, self.LADDER), 95.0)

    def test_falls_back_to_one_tick_without_neighbours(self):
        """单档市场（没有邻居档可贴）：退回 0.1pp。"""
        ladder = (90.0,)
        self.assertEqual(anchor_pct("ref", "cut", "tier", 90.0, 90.0, ladder), 90.1)
        self.assertEqual(anchor_pct("ref", "raise", "tier", 90.0, 90.0, ladder), 89.9)

    def test_range_filters_out_the_tiers_i_do_not_want(self):
        """折扣范围之外的档位不参与选择：比最高折扣还便宜的档不能落。"""
        d = run(make_facts(my_pct=70.0, book=((0.8, 30), (1.0, 30), (1.2, 30))),
                S("low", "cut", "pct", min_pct_off=50.0, max_pct_off=90.0))
        # 92% 那档比允许的最便宜位置 90% 还便宜 -> 落到 90%（封顶），不去碰它
        self.assertAlmostEqual(d.target_pct_off, 90.0, places=1)
        self.assertTrue(d.capped)

    def test_lowest_cut_tier_is_clamped_by_max_pct_off_not_jumped_dearer(self):
        """2026-12-15 线上：最便宜档 90%、最高折扣 89.9%、「最便宜档·压价·相邻档」。

        市场真实最低档 90% 不能被范围提前删掉；锚点应是 90% 压一格 = 90.1%，
        再被范围夹到 89.9%。我本来就在 89.9% -> 封顶不动，不能抬到 85.2%。
        """
        facts = make_facts(official=10.0, my_pct=89.9, my_live=1,
                           book=((1.01, 1), (1.0, 7), (1.48, 8)))   # 89.9%(我) / 90% / 85.2%
        params = S("low", "cut", "tier", min_pct_off=50.0, max_pct_off=89.9)
        d = run(facts, params)
        self.assertEqual(d.action, HOLD)
        self.assertEqual(d.reason, Reason.HOLD_AT_THRESHOLD)
        self.assertAlmostEqual(d.anchor_pct_off, 90.1, places=1)
        self.assertTrue(d.capped)
        self.assertIn("89.9", d.reason_text)

    def test_lowest_cut_tier_moves_to_the_cap_when_i_am_dearer(self):
        """同场景我当前更贵（88.0%）：应压到 89.9%（范围上界），不是跳回 85.2%。"""
        facts = make_facts(official=10.0, my_pct=88.0, my_live=1,
                           book=((1.2, 1), (1.0, 7), (1.48, 8)))    # 88.0%(我) / 90% / 85.2%
        params = S("low", "cut", "tier", min_pct_off=50.0, max_pct_off=89.9)
        d = run(facts, params)
        self.assertEqual((d.action, d.reason), (SET, Reason.UNDERCUT))
        self.assertAlmostEqual(d.target_pct_off, 89.9, places=1)
        self.assertTrue(d.capped)
        self.assertIn("89.9", d.reason_text)

    def test_high_target_is_clamped_at_min_pct_off_not_skipped_dearer(self):
        """「最贵档」同理：最贵的真实档在范围外（低于最低折扣）时，夹到边界，
        不能跳过它去选更便宜、范围里的下一档。"""
        facts = make_facts(official=10.0, my_pct=92.0, my_live=1,
                           book=((1.2, 1), (1.5, 7), (1.6, 8)))     # 最高档 85% 低于 lo=88
        params = S("high", "match", "pct", min_pct_off=88.0, max_pct_off=99.0)
        d = run(facts, params)
        self.assertEqual(d.action, SET)
        self.assertAlmostEqual(d.target_pct_off, 88.0, places=1)
        self.assertEqual(d.reason, Reason.RAISE_MARKET)


