# -*- coding: utf-8 -*-
"""安全层测试：动作屏蔽（不该发的绝不发）+ 熔断。

这一层之前一条测试都没有，而它恰好是"最后一道防线"：
一条错代码把 71 个号打到 99.9%，十分钟就能把一天的利润打光。
拦下来的原因必须和「被最高出价挡住」区分开 —— 界面上给熔断模型"放开上限"是没意义的。
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from inferhub_pricer.control import HOLD, SET, Reason, decide   # noqa: E402
from inferhub_pricer.params import resolve                      # noqa: E402
from inferhub_pricer.price import pct_of, price_of              # noqa: E402
from inferhub_pricer.safety import (HALT_SECONDS,               # noqa: E402
                                    MAX_CUT_TICKS_PER_MODEL_DAY,
                                    MAX_DIRECTION_STREAK, halted_until, screen)
from tests.facts import make_est, make_facts                    # noqa: E402

NOW = 1_700_000_000.0


def P(**kw) -> dict:
    return resolve(kw, "cc/m1")


def cut(**kw):
    """造一个"往下抬价"的决策。

    官方价 10、簿里最低 1.4（= 折扣 86%）、我在 84%（更贵）-> 稳价档要把我让到 86%。
    """
    facts = make_facts(my_pct=84.0, book=((1.4, 300),), **kw)
    d = decide(facts, make_est(facts.model), P(max_pct_off=99.9))
    assert d.action == SET and d.delta_pp < 0, d
    return d


def deep_cut(**kw):
    """比市场最便宜档还深 0.2pp 的抬价（抢单/压价/清仓档那种）。

    预算和熔断都只盯"比最便宜档还便宜"的部分 —— 从 84% 一步跟到最便宜档 86% 不算抬价。
    """
    d = cut(**kw)
    pct = round(pct_of(d.official, d.floor) + 0.2, 1)
    d.target_pct_off = pct
    d.target_price = price_of(d.official, pct)
    d.delta_pp = round(d.my_pct_off - pct, 2)
    return d


def raise_(**kw):
    """造一个"往上抬价"的决策：我比市场主力档便宜。"""
    facts = make_facts(my_pct=94.0, book=((2.0, 300),), **kw)
    d = decide(facts, make_est(facts.model), P(max_pct_off=99.9))
    assert d.action == SET, d
    return d


class TestShielding(unittest.TestCase):
    """动作屏蔽：危险的改价直接不可选，而不是事后追悔。"""

    def test_normal_cut_passes(self):
        d = cut()
        out, why = screen(d, {}, now=NOW)
        self.assertEqual(out.action, SET)
        self.assertEqual(why, "")

    def test_target_far_below_floor_in_pp_is_rejected(self):
        """目标折扣比市场最便宜档那一档还便宜 3pp 以上 -> 只有算错了才会这样，直接拒。"""
        d = cut()
        d.target_pct_off = round(pct_of(d.official, d.floor) + 5.0, 1)
        d.target_price = price_of(d.official, d.target_pct_off)
        out, why = screen(d, {}, now=NOW)
        self.assertEqual((out.action, why), (HOLD, "below_floor"))
        self.assertIsInstance(out.note, str)
        self.assertIn("便宜太多", out.reason_text)

    def test_a_raise_that_is_still_deeper_than_the_floor_is_allowed(self):
        """我本来就比市场最便宜档还深（历史遗留），往上抬回 90% 是**抬价**，不是算错。

        90% 仍然比最便宜档 80% 深 10pp —— 以前不分方向，深价永远抬不回来
        （「折扣范围」被当成价格异常，2026-12-01 用户报的）。
        """
        facts = make_facts(official=10.0, my_pct=95.0, book=((2.0, 300),), my_live=1)
        d = decide(facts, make_est(facts.model), P(max_pct_off=99.9))
        # 目标 90% 仍然比最便宜档 80% 深 10pp，但方向是抬价（95% -> 90%）
        d.action, d.reason = SET, Reason.UNDERCUT
        d.target_pct_off = 90.0
        d.target_price = price_of(d.official, 90.0)
        d.capped = d.range_clamped = False
        out, why = screen(d, {}, NOW)
        self.assertEqual((out.action, why), (SET, ""))
        self.assertAlmostEqual(out.target_pct_off, 90.0, places=6)

    def test_a_price_clamped_into_the_users_range_is_not_absurd(self):
        """用户把折扣范围设成 90~99、平台上的价是 83.3（太贵）：引擎把它收进区间到 90。

        90% 比市场最便宜档 83.3% 深 6.7pp —— 但这是**用户自己设的范围**，不是算错。
        以前这一条会被判成「价格异常」，价格永远收不进区间（2026-12-01 用户报的）。
        """
        facts = make_facts(official=10.0, my_pct=83.3, book=((1.667, 400),), my_live=1)
        d = decide(facts, make_est(facts.model), P(min_pct_off=90.0, max_pct_off=99.0))
        self.assertEqual(d.action, SET)
        self.assertTrue(d.range_clamped)                # 被用户的范围夹过
        self.assertFalse(d.capped)                      # 顶的是最低折扣，不算「封顶」
        self.assertAlmostEqual(d.target_pct_off, 90.0, places=6)
        out, why = screen(d, {}, now=NOW)
        self.assertEqual((out.action, why), (SET, ""))
        self.assertAlmostEqual(out.target_pct_off, 90.0, places=6)

    def test_wrong_price_magnitude_is_rejected(self):
        """价格量级错（不到最便宜档的一半）也要拦 —— 那是字段/单位混了，不是抬价。"""
        d = cut()
        d.target_price = float(d.floor) * 0.4
        out, why = screen(d, {}, now=NOW)
        self.assertEqual((out.action, why), (HOLD, "below_floor"))

    def test_两格抬价在深折扣下不算算错(self):
        """线上真事故：官方价 1.5、最便宜档 $0.0276（折扣 98.16%），目标 $0.0247（98.37%）。

        只差 0.21pp —— 正常的让两格。可它在**价格**上便宜了 11%，于是旧护栏（按价格 10% 判）
        把它判成"算错了，已拒绝"，14/19 个模型每轮都这样，一动不动。
        """
        official = 1.5
        floor_pct = round(pct_of(official, 0.0276), 2)          # 98.16
        target_pct = round(floor_pct + 0.2, 1)                  # 98.4（两格）
        from inferhub_pricer.control import Decision
        d = Decision(model="cc/m1", action=SET, reason=Reason.UNDERCUT,
                     official=official, my_pct_off=98.2,
                     my_price=price_of(official, 98.2),
                     floor=0.0276, target_pct_off=target_pct,
                     target_price=price_of(official, target_pct))
        self.assertLess(d.target_price, float(d.floor) * 0.9)   # 价格上确实便宜了 10% 以上
        out, why = screen(d, {}, now=NOW)
        self.assertEqual((out.action, why), (SET, ""), "这是正常抬价，不该被当成算错了")

    def test_blocked_reason_is_not_at_threshold(self):
        """安全层拦下的原因码不能是 hold_at_threshold（那是"已经到最高折扣"）。

        以前它复用了 hold_at_threshold，结果界面上「N 个到顶了 → 一键 99.9%」
        会把停手的模型也算进去，用户点了也没用（它们不是被上限挡的）。
        """
        d = cut()
        d.target_price = float(d.floor) * 0.4
        out, _ = screen(d, {}, now=NOW)
        self.assertEqual(out.reason, Reason.HOLD_ABSURD)
        self.assertFalse(out.capped)                     # 不是"上限挡住"
        self.assertTrue(out.reason_text.startswith("目标价"))

    def test_every_reason_has_plain_chinese_text(self):
        """每个原因码都要有一句中文明白话，而且不能是代码名（界面只显示这句）。"""
        from inferhub_pricer.control import REASON_TEXT, text_for
        for reason in Reason:
            text = text_for(reason)
            self.assertTrue(text, f"{reason.value} 没有中文说明")
            self.assertNotIn("_", text, f"{reason.value} 的中文说明里混进了代码名: {text}")
            self.assertIs(REASON_TEXT.get(reason), text)


class TestBudget(unittest.TestCase):
    """抬价预算：低于市场最便宜档的部分才记账（跟平价不算抬价）。"""

    def _deep_cut(self):
        """比市场最便宜档再深 1pp（10 格）= 真抬价，花预算；但没有离谱到"算错了"。"""
        d = cut()
        d.target_pct_off = round(pct_of(d.official, d.floor) + 1.0, 1)
        d.target_price = price_of(d.official, d.target_pct_off)
        d.delta_pp = round(d.my_pct_off - d.target_pct_off, 2)
        return d

    def test_deep_cut_burns_budget(self):
        d = self._deep_cut()
        state = {}
        out, why = screen(d, state, now=NOW)
        self.assertEqual(out.action, SET)
        self.assertGreater(state["safety"]["cut_ticks"], 0)

    def test_budget_never_blocks_any_more(self):
        """「该让必须让」：就算今天已经让到手软，也不许拦（2026-12-02 用户要求）。

        以前这里会 HOLD + "额度用完"。实际后果：用户把 23 个模型的范围设成 90~95，
        一步让掉 198 格，之后一整天所有模型都被挡住 —— 设置根本执行不下去。
        现在只记账（面板能说"今天让了多少格"），不拦。
        """
        d = self._deep_cut()
        state: dict = {}
        screen(d, state, now=NOW)                        # 先让它把"今天"写上
        day = state["safety"]["day"]
        state["safety"]["cut_ticks"] = 10 ** 6
        state["safety"]["models"][d.model] = {"cut_ticks": MAX_CUT_TICKS_PER_MODEL_DAY,
                                              "day": day}
        out, why = screen(d, state, now=NOW)
        self.assertEqual((out.action, why), (SET, ""), "预算花光也得让它让")
        self.assertGreater(state["safety"]["cut_ticks"], 10 ** 6, "账还是要记")

    def test_matching_floor_does_not_burn_budget(self):
        """跟到最便宜档（不比它更深）不算抬价，不花预算。"""
        d = cut()
        d.target_pct_off = pct_of(d.official, d.floor)   # 正好等于市场最便宜档
        state = {}
        out, why = screen(d, state, now=NOW)
        self.assertEqual((out.action, why), (SET, ""))
        self.assertEqual(state["safety"]["cut_ticks"], 0)

    def test_raising_never_blocked_by_budget(self):
        """涨价永不花预算、永不被预算拦。"""
        state = {"safety": {"day": None, "cut_ticks": 10 ** 6, "models": {}}}
        out, why = screen(raise_(), state, now=NOW)
        self.assertEqual((out.action, why), (SET, ""))


class TestHalt(unittest.TestCase):
    """熔断：某个模型连着往便宜里调 -> 它自己停手 30 分钟，到点恢复。"""

    def _halt_one(self, state):
        """把这个模型连续深层抬价直到它被熔断。"""
        d = deep_cut()
        for _ in range(MAX_DIRECTION_STREAK):
            out, why = screen(d, state, now=NOW)
            if why == "streak":
                return d
            self.assertEqual(out.action, SET)
        self.fail("连续同向改价必须触发熔断")

    def test_streak_halts_and_recovers(self):
        state = {}
        d = self._halt_one(state)
        self.assertGreater(state["safety"]["halted"][d.model], NOW)

        out, why = screen(d, state, now=NOW + 60)
        self.assertEqual((out.action, why), (HOLD, "halted"))
        self.assertEqual(out.reason, Reason.HOLD_HALTED)
        self.assertIn("一键解除", out.reason_text)        # 告诉用户能手动解除

        out, why = screen(d, state, now=NOW + HALT_SECONDS + 1)
        self.assertEqual((out.action, why), (SET, ""))   # 到点自己恢复

    def test_halt_is_per_model(self):
        """一个模型被停手，不能把别的模型一起冻住。"""
        state = {}
        d = self._halt_one(state)
        other = raise_()                                 # 另一个模型的抬价
        out, why = screen(other, state, now=NOW + 60)
        self.assertEqual((out.action, why), (SET, ""))
        # 另一个模型自己的抬价也不受影响
        state["safety"]["halted"].pop(d.model)
        other_cut = deep_cut()
        other_cut.model = "cc/m2"
        out, why = screen(other_cut, state, now=NOW + 60)
        self.assertEqual((out.action, why), (SET, ""))

    def test_manual_clear_all(self):
        """一键解除：所有模型的停手都放掉，连续计数也清零。"""
        from inferhub_pricer.safety import clear
        state = {}
        d = self._halt_one(state)
        state["safety"]["halted"]["cc/other"] = NOW + 600
        out = clear(state)
        self.assertEqual(out["freed"], 2)
        self.assertEqual(state["safety"]["halted"], {})
        self.assertEqual(state["safety"]["streaks"], {})
        self.assertEqual(screen(d, state, now=NOW + 60)[1], "")   # 立刻能改

    def test_manual_clear_single(self):
        """单个解除：只放掉点名的那个模型。"""
        from inferhub_pricer.safety import clear
        state = {}
        d = self._halt_one(state)
        state["safety"]["halted"]["cc/other"] = NOW + 600
        out = clear(state, [d.model])
        self.assertEqual(out["freed"], 1)
        self.assertNotIn(d.model, state["safety"]["halted"])
        self.assertIn("cc/other", state["safety"]["halted"])
        # 被点名解除的那个能改价了，没点名的仍然停着
        self.assertEqual(screen(d, state, now=NOW + 60)[1], "")
        other_cut = deep_cut()
        other_cut.model = "cc/other"
        self.assertEqual(screen(other_cut, state, now=NOW + 60)[1], "halted")

    def test_clear_never_refunds_todays_budget(self):
        """解除停手只清停手状态，不退还已经花掉的抬价额度。"""
        from inferhub_pricer.safety import clear
        state = {}
        self._halt_one(state)
        spent = state["safety"]["cut_ticks"]
        self.assertGreater(spent, 0)
        clear(state)
        self.assertEqual(state["safety"]["cut_ticks"], spent)

    def test_halt_does_not_touch_holds(self):
        """本来就是 HOLD 的行不该去碰熔断状态。"""
        facts = make_facts(my_pct=60.0, book=((0.2, 3),), sus_pct=3.0)
        d = decide(facts, make_est(facts.model), P())
        self.assertEqual(d.action, HOLD)
        state = {}
        out, why = screen(d, state, now=NOW)
        self.assertEqual((out.action, why), (HOLD, ""))
        self.assertEqual(state, {})

    def test_custom_streak_limit_trips_at_configured_count(self):
        """用户把阈值设成 3：第 3 次连续抬价才熔断（不是固定 12）。"""
        state = {}
        d = deep_cut()
        for i in range(2):
            out, why = screen(d, state, now=NOW + i, cfg={"halt_streak": 3})
            self.assertEqual((out.action, why), (SET, ""), f"第 {i + 1} 次不该熔断")
        out, why = screen(d, state, now=NOW + 2, cfg={"halt_streak": 3})
        self.assertEqual((out.action, why), (HOLD, "streak"))
        self.assertIn("3 次", out.reason_text)
        self.assertGreater(state["safety"]["halted"][d.model], NOW + 2)

    def test_zero_means_never_halt(self):
        """halt_streak=0 = 不熔断：让多少次都不触发，也不解除牛一分钱预算记账。"""
        state = {}
        d = deep_cut()
        for i in range(50):
            out, why = screen(d, state, now=NOW + i, cfg={"halt_streak": 0})
            self.assertEqual((out.action, why), (SET, ""), f"第 {i + 1} 次不该被拦")
        self.assertFalse(state.get("safety", {}).get("halted"))
        self.assertGreater(state["safety"]["cut_ticks"], 0)
        self.assertIsNone(halted_until(state, d.model, NOW + 1,
                                       cfg={"halt_streak": 0}))

    def test_zero_bypasses_an_old_halt_record(self):
        """以前已经熔断过的模型，把阈值改成 0 之后立刻放行（不再被旧记录冻住）。"""
        state = {}
        d = deep_cut()
        screen(d, state, now=NOW)                    # 先把"今天"写上（跨天会清空状态）
        state["safety"]["halted"]["cc/m1"] = NOW + 600
        out, why = screen(d, state, now=NOW + 1, cfg={"halt_streak": 0})
        self.assertEqual((out.action, why), (SET, ""))
        self.assertEqual(screen(d, state, now=NOW + 1)[1], "halted")   # 不传 cfg = 默认阈值仍拦
