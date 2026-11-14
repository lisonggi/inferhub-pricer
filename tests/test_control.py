# -*- coding: utf-8 -*-
"""控制层测试：**档位决定锚点，护栏决定底线**。

定价策略只有一个意图来源 —— 用户选的档位（惜售 / 稳价 / 抢单 / 压价 / 清仓）；
其余全是护栏（最高折扣 / 绝对底价 / 让价额度 / 熔断 / 试价观察窗）与保护（砸价不跟 / 没货不追价）。

⚠ 这里删掉了两样东西，都是有意的：
  1. 「产能吃满就自动涨价」—— 产能吃满只说明现在没货，不代表市场肯出更高价。
     它每轮把价往上推一格，深折扣下每格就是几个点的价格，推着推着就没人买了。
  2. 「卖不动就自动试一格 / 对手多就自动破价」—— 便宜多少由档位说话，不用机器猜。
     想快就选抢单/压价/清仓，想守就选稳价/惜售。
"""
from __future__ import annotations

import random
import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from inferhub_pricer.control import (HOLD, SET, SKIP, Reason, decide,   # noqa: E402
                                     anchor_pct, state_label, strategy_of)
from inferhub_pricer.params import resolve                              # noqa: E402
from inferhub_pricer.price import PCT_MAX, PCT_MIN                      # noqa: E402
from tests.facts import make_est, make_facts                            # noqa: E402

OFF = 10.0            # 官方 input 价 $10/Mtok；pctOff 80 => $2.00（一格 0.1pp = $0.01）


def P(**kw) -> dict:
    return resolve(kw, "cc/m1")


def S(mode: str, **kw) -> dict:
    return resolve({"strategy": mode, **kw}, "cc/m1")


def run(facts, params=None, est=None):
    return decide(facts, est if est is not None else make_est(facts.model),
                  params or P())


class TestStrategyLadder(unittest.TestCase):
    """五个档位 = 五个落点。同一份市场，只换档位，目标价必须单调往便宜里走。"""

    def test_the_ladder_is_monotone(self):
        ref, floor = 94.3, 94.3
        anchors = [anchor_pct(m, ref, floor) for m in ("shy", "steady", "fast", "push")]
        self.assertEqual(anchors, [94.0, 94.3, 94.4, 94.6])
        self.assertEqual(anchors, sorted(anchors), "档位越高必须越便宜")
        self.assertAlmostEqual(anchor_pct("clear", ref, floor), 94.4)   # 压过全场最低一格

    def test_bad_value_falls_back_to_steady(self):
        self.assertEqual(strategy_of({}), "steady")
        self.assertEqual(strategy_of({"strategy": "nonsense"}), "steady")

    def test_steady_matches_the_market_bulk(self):
        """稳价：我比主力贵 -> 跟到主力价（一分不多让）。"""
        d = run(make_facts(my_pct=75.0, book=((2.0, 30),), slot=25))
        self.assertEqual((d.action, d.reason), (SET, Reason.MATCH))
        self.assertAlmostEqual(d.target_pct_off, 80.0, places=6)       # $2.00
        self.assertAlmostEqual(d.anchor_pct_off, 80.0, places=6)

    def test_steady_holds_when_already_there(self):
        d = run(make_facts(my_pct=80.0, book=((2.0, 30),), slot=5))
        self.assertEqual((d.action, d.reason), (HOLD, Reason.HOLD_AT_TARGET))
        self.assertIsNone(d.target_pct_off)
        # 不再是那句"价格合适，不用动"：必须说清是哪个档位、锚点在哪一格
        self.assertIn("稳价", d.reason_text)
        self.assertIn("80", d.reason_text)

    def test_steady_raises_back_to_the_bulk(self):
        """稳价：我比主力便宜 -> 抬回主力价（不白送利润）。"""
        d = run(make_facts(my_pct=85.0, book=((2.0, 30),), slot=5))
        self.assertEqual((d.action, d.reason), (SET, Reason.RAISE_MARKET))
        self.assertAlmostEqual(d.target_pct_off, 80.0, places=6)
        self.assertAlmostEqual(d.delta_pp, 5.0, places=6)              # 抬价 -> 正数

    def test_fast_undercuts_one_tick(self):
        d = run(make_facts(my_pct=80.0, book=((2.0, 30),), slot=5), S("fast"))
        self.assertEqual((d.action, d.reason), (SET, Reason.UNDERCUT))
        self.assertAlmostEqual(d.target_pct_off, 80.1, places=6)       # $1.99

    def test_push_undercuts_three_ticks(self):
        d = run(make_facts(my_pct=80.0, book=((2.0, 30),), slot=5), S("push"))
        self.assertEqual(d.reason, Reason.UNDERCUT)
        self.assertAlmostEqual(d.target_pct_off, 80.3, places=6)

    def test_shy_stays_above_the_bulk(self):
        """惜售：挂得比主力贵（宁可不出单，也不贱卖）。"""
        d = run(make_facts(my_pct=80.0, book=((2.0, 30),), slot=5), S("shy"))
        self.assertEqual((d.action, d.reason), (SET, Reason.RAISE_MARKET))
        self.assertAlmostEqual(d.target_pct_off, 79.7, places=6)       # $2.03
        self.assertGreater(d.target_price, 2.0, "惜售必须比主力贵")

    def test_clear_undercuts_the_cheapest_seller(self):
        """清仓：压过全场最低一格（簿里最低 2.0，目标 1.99）。"""
        d = run(make_facts(my_pct=80.0, book=((2.0, 30), (2.2, 5)), slot=5), S("clear"))
        self.assertEqual(d.reason, Reason.UNDERCUT)
        self.assertAlmostEqual(d.target_pct_off, 80.1, places=6)
        self.assertLess(d.target_price, 2.0)

    def test_capacity_full_no_longer_raises_by_itself(self):
        """**用户报的那个 bug 的回归**：产能吃满不再自动涨价。

        以前「货快卖光了，往贵里调」每轮把价推高一格 -> 深折扣下每格几个点 ->
        推着推着就没人买了。现在价由档位说话：产能吃满不构成涨价的理由。
        """
        d = run(make_facts(my_pct=80.0, book=((2.0, 30),), slot=5, drained=1.0))
        self.assertEqual((d.action, d.reason), (HOLD, Reason.HOLD_AT_TARGET))
        self.assertIsNone(d.target_pct_off)
        self.assertNotIn("涨价", d.note)

    def test_no_quota_holds_instead_of_guessing(self):
        """号池一个能接单的账号都没有 -> 不动价（额度问题，不是价格问题）。"""
        d = run(make_facts(my_pct=75.0, book=((2.0, 30),), slot=5, routable=0))
        self.assertEqual((d.action, d.reason), (HOLD, Reason.HOLD_NO_QUOTA))
        self.assertIsNone(d.target_pct_off)
        self.assertIn("额度问题", d.note)


class TestProtections(unittest.TestCase):
    """保护：砸价不跟；没货不追价。"""

    def test_no_rivals_holds(self):
        d = run(make_facts(book=()))
        self.assertEqual((d.action, d.reason), (HOLD, Reason.HOLD_NO_COMPETITION))

    def test_malicious_dump_is_not_followed(self):
        d = run(make_facts(my_pct=60.0, book=((0.2, 3),), slot=1),
                P(suspicious_price_pct_of_official=3.0))
        self.assertEqual((d.action, d.reason), (HOLD, Reason.HOLD_SUSPICIOUS_FLOOR))

    def test_thin_zombie_listing_is_simply_ignored(self):
        """零星僵尸挂单（2 家）不算市场：不去跟它，按主力价那一档定价。"""
        d = run(make_facts(my_pct=60.0, book=((0.05, 2), (2.0, 10)), slot=1))
        self.assertGreater(d.target_price or 0, 0.05 * 10)
        self.assertEqual(d.reason, Reason.MATCH)

    def test_fat_dump_is_still_not_followed(self):
        d = run(make_facts(my_pct=60.0, book=((0.02, 900),), slot=1),
                P(suspicious_price_pct_of_official=3.0))
        self.assertEqual((d.action, d.reason), (HOLD, Reason.HOLD_SUSPICIOUS_FLOOR))

    def test_mad_outlier_is_caught_without_the_ratio_rule(self):
        book = ((0.5, 50), (1.0, 5), (1.02, 5), (1.05, 5))
        d = run(make_facts(my_pct=60.0, book=book, slot=1))
        self.assertEqual((d.action, d.reason), (HOLD, Reason.HOLD_SUSPICIOUS_FLOOR))
        self.assertIn("离群", d.note)

    def test_prices_against_market_bulk_not_thin_tails(self):
        """真实局面：3 个散户跟我同价，市场主力在 94.3%（178 家）。

        参照价必须取市场主力价，不能被零星小档牵着走。
        """
        book = ((0.01848, 76), (0.02376, 3), (0.033, 1), (0.03762, 178),
                (0.04092, 27), (0.0429, 1180))
        d = run(make_facts(official=0.66, my_pct=97.2, book=book, slot=73))
        self.assertEqual(d.action, SET)
        self.assertEqual(d.reason, Reason.RAISE_MARKET)
        self.assertAlmostEqual(d.target_pct_off, 94.3, places=6)       # 主力价那一档
        self.assertAlmostEqual(d.anchor_pct_off, 94.3, places=6)
        self.assertGreater(d.target_price or 0, 0.01848 * 1.9)         # 价格翻倍

    def test_no_supply_parks_one_tick_below_floor(self):
        d = run(make_facts(my_pct=60.0, book=((2.0, 30),), slot=0))
        self.assertEqual((d.action, d.reason), (SET, Reason.PARK_NO_SUPPLY))
        self.assertAlmostEqual(d.target_pct_off, 80.1, places=6)

    def test_no_supply_already_parked_holds(self):
        d = run(make_facts(my_pct=80.1, book=((2.0, 30),), slot=0, routable=8))
        self.assertEqual((d.action, d.reason), (HOLD, Reason.HOLD_NO_SUPPLY))
        # 说清"是供给问题，不是价格问题"，但**不能**把 routable=8 说成"额度没了"
        self.assertIn("不是价格问题", d.note)
        self.assertIn("号池里还有 8 个", d.note)


class TestLearning(unittest.TestCase):
    """降价无效 -> 回撤 + 本额度周期内不再往下让；抬价无效 -> 撤回。"""

    def test_rollback_after_ineffective_cut(self):
        est = make_est(rollback=True, ban_until=1e12)
        d = run(make_facts(my_pct=80.5, book=((2.0, 30),), slot=5), est=est)
        self.assertEqual((d.action, d.reason), (SET, Reason.ROLLBACK_INEFFECTIVE))
        self.assertAlmostEqual(d.target_pct_off, 80.4, places=6)       # 涨回一格

    def test_banned_model_does_not_cut_again(self):
        """档位想让我让价，但上次往下试无效 -> 这一周期不再让。"""
        est = make_est(ban_until=1e12)
        d = run(make_facts(my_pct=75.0, book=((2.0, 30),), slot=5), est=est)
        self.assertEqual((d.action, d.reason), (HOLD, Reason.HOLD_LEARNING))

    def test_revert_after_failed_raise(self):
        est = make_est(revert_to=97.2)
        d = run(make_facts(official=0.66, my_pct=94.4,
                           book=((0.03762, 178), (0.0429, 1180)), slot=73), est=est)
        self.assertEqual((d.action, d.reason), (SET, Reason.REVERT_RAISE))
        self.assertAlmostEqual(d.target_pct_off, 97.2, places=6)

    def test_ban_does_not_block_raising(self):
        """锁定的是"降价"，不是涨价 —— 涨价永远安全。"""
        est = make_est(ban_until=1e12)
        d = run(make_facts(my_pct=85.0, book=((2.0, 30),), slot=5), est=est)
        self.assertEqual((d.action, d.reason), (SET, Reason.RAISE_MARKET))


class TestRecover(unittest.TestCase):
    def test_recovers_to_the_pre_war_price(self):
        est = make_est(anchor_pct=94.0, recover_to=94.0, rollback=True)
        d = run(make_facts(my_pct=96.0, book=((0.6, 500),), slot=70), est=est)
        self.assertEqual((d.action, d.reason), (SET, Reason.RECOVER_PRICE))
        self.assertAlmostEqual(d.target_pct_off, 94.0, places=6)
        self.assertLess(d.target_pct_off, 96.0)

    def test_recover_respects_my_cap(self):
        est = make_est(anchor_pct=97.0, recover_to=97.0)
        d = run(make_facts(my_pct=98.0, book=((0.15, 500),), slot=70),
                P(max_pct_off=96.0), est=est)
        self.assertEqual(d.action, "set")
        self.assertAlmostEqual(d.target_pct_off, 96.0, places=6)
        self.assertTrue(d.capped)


class TestBounds(unittest.TestCase):
    """钱相关的硬边界。"""

    def test_never_past_max_pct_off(self):
        d = run(make_facts(my_pct=92.0, book=((0.6, 300),), slot=10), P(max_pct_off=92.0))
        self.assertEqual((d.action, d.reason), (HOLD, Reason.HOLD_AT_THRESHOLD))
        self.assertTrue(d.capped)

    def test_never_past_absolute_min_price(self):
        d = run(make_facts(my_pct=95.0, book=((0.4, 300),), slot=10),
                P(min_price_pct_of_official=5.0, max_pct_off=99.9))
        self.assertEqual((d.action, d.reason), (HOLD, Reason.HOLD_AT_THRESHOLD))

    def test_absolute_floor_still_allows_raising(self):
        d = run(make_facts(my_pct=98.0, book=((0.4, 300),), slot=10),
                P(min_price_pct_of_official=5.0, max_pct_off=99.9))
        self.assertEqual(d.action, SET)
        self.assertAlmostEqual(d.target_pct_off, 95.0, places=6)

    def test_per_model_max_pct_off_is_respected(self):
        kw = dict(my_pct=98.0, book=((0.15, 300), (0.2, 10)), slot=1)
        blocked = run(make_facts(**kw), P())
        self.assertEqual((blocked.action, blocked.reason), (HOLD, Reason.HOLD_AT_THRESHOLD))
        allowed = run(make_facts(**kw),
                      resolve({"model_max_pct_off": {"cc/m1": 99.9}}, "cc/m1"))
        self.assertEqual(allowed.action, SET)
        self.assertGreater(allowed.target_pct_off, 98.0)

    def test_unpriced_model_is_skipped(self):
        d = run(make_facts(my_pct=None, not_priced=True, book=((2.0, 30),), slot=1))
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
            slot = rnd.choice([0, 1, 5, 71])
            p = P(strategy=rnd.choice(["shy", "steady", "fast", "push", "clear"]),
                  max_pct_off=rnd.choice([92.0, 98.0, 99.9]),
                  min_price_pct_of_official=rnd.choice([0.1, 1.0, 5.0]),
                  suspicious_price_pct_of_official=rnd.choice([0.0, 0.5, 3.0]))
            f = make_facts(official=official, my_pct=my_pct, book=((floor, rival + slot),),
                           slot=slot)
            if f is None:
                continue
            d = decide(f, make_est(), p)
            self.assertIn(d.strategy, ("shy", "steady", "fast", "push", "clear"))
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
            self.assertNotEqual(d.reason, Reason.HOLD_NO_QUOTA)           # 只有 routable<=0 才拦
            if d.reason is Reason.UNDERCUT:                               # 让价必须真便宜
                self.assertLess(d.delta_pp, 0)
            if d.reason is Reason.RAISE_MARKET:                           # 抬价必须真变贵
                self.assertGreater(d.delta_pp, 0)


class TestNotes(unittest.TestCase):
    """给用户看的说明必须说清「我几家 / 对手几家 / 落到哪一格」。"""

    def test_mentions_both_sides(self):
        d = run(make_facts(my_pct=75.0, book=((2.0, 20),), slot=12))
        self.assertIn("我 12 家", d.note)
        self.assertIn("对手", d.note)

    def test_says_where_the_number_came_from(self):
        d = run(make_facts(my_pct=75.0, book=((2.0, 20),), slot=12))
        self.assertIn("差分实测", d.note)

    def test_explains_the_ladder_and_the_anchor(self):
        d = run(make_facts(my_pct=75.0, book=((2.0, 20),), slot=12), S("fast"))
        self.assertIn("「抢单」档", d.note)
        self.assertIn("锚点", d.note)


class TestStateGates(unittest.TestCase):
    """状态互斥：手动锁 > 没货停车 > 一次性待办 > 试价窗 > 档位锚点。

    这一组全是"状态互相踩"的回归 —— 每一个都对应线上真的出过（或必然出）的问题。
    """

    def test_manual_lock_wins_and_says_so(self):
        """你亲手定的价，锁定期内档位不许覆盖它。"""
        f = make_facts(my_pct=90.0, book=((2.0, 30),), slot=5)
        f.manual_pct, f.manual_until = 90.0, time.time() + 600
        d = run(f, S("fast"))
        self.assertEqual((d.action, d.reason), (HOLD, Reason.HOLD_MANUAL))
        self.assertIn("手动", d.reason_text)
        self.assertEqual(state_label(d.reason), "手动锁")
        self.assertIn("抢单", d.note)          # 说明里要写清档位本来想挂哪一格

    def test_manual_lock_lets_go_when_it_expires(self):
        f = make_facts(my_pct=90.0, book=((2.0, 30),), slot=5)
        f.manual_until = time.time() - 1
        d = run(f, S("fast"))
        self.assertEqual(d.action, SET)       # 锁过期 -> 回到档位

    def test_satisfied_todo_is_consumed_not_a_deadlock(self):
        """**线上 8 行卡死的回归**：档位是抢单，可待办写着"先不再抬"。

        revert_to 已经等于当前价 = 待办已经做到了 -> 销账，继续走档位。
        以前这里直接 return hold（reason 又被改成"价格合适"），于是待办永远销不掉，
        档位永远不生效。
        """
        est = make_est(revert_to=80.0, raise_ban_until=1e12)
        d = run(make_facts(my_pct=80.0, book=((2.0, 30),), slot=5), S("fast"), est=est)
        self.assertIn("revert_to", d.consumed)
        self.assertEqual((d.action, d.reason), (SET, Reason.UNDERCUT))
        self.assertAlmostEqual(d.target_pct_off, 80.1, places=6)

    def test_applied_todo_is_marked_for_the_write(self):
        est = make_est(revert_to=83.0)
        d = run(make_facts(my_pct=80.0, book=((2.0, 30),), slot=5), est=est)
        self.assertEqual((d.action, d.reason), (SET, Reason.REVERT_RAISE))
        self.assertEqual(d.applied, ("revert_to",))

    def test_satisfied_recover_is_consumed(self):
        est = make_est(recover_to=80.0)
        d = run(make_facts(my_pct=80.0, book=((2.0, 30),), slot=5), S("fast"), est=est)
        self.assertIn("recover_to", d.consumed)

    def test_stale_rollback_is_consumed(self):
        """回撤的条件已经不成立（对手也降了）-> 待办过期，不能留着下一轮乱动。"""
        est = make_est(rollback=True)
        d = run(make_facts(my_pct=80.0, book=((2.0, 30),), slot=5), est=est)
        self.assertIn("rollback", d.consumed)

    def test_trial_blocks_another_cut(self):
        """刚让过一格：观察窗内不再往下追（否则每轮都在重启观察窗）。"""
        est = make_est(trial={"p0": 79.9, "p1": 80.0, "dir": "cut", "ts": time.time()})
        d = run(make_facts(my_pct=80.0, book=((2.0, 30),), slot=5), S("push"), est=est)
        self.assertEqual((d.action, d.reason), (HOLD, Reason.HOLD_TRIAL))
        self.assertIn("分钟", d.reason_text)

    def test_trial_does_not_block_a_raise(self):
        """抬价永远放行：市场涨上去还不跟 = 白丢利润。"""
        est = make_est(trial={"p0": 79.9, "p1": 80.5, "dir": "cut", "ts": time.time()})
        d = run(make_facts(my_pct=83.0, book=((2.0, 30),), slot=5), est=est)
        self.assertEqual(d.action, SET)
        self.assertAlmostEqual(d.target_pct_off, 80.0, places=6)

    def test_every_state_has_a_label(self):
        for reason in Reason:
            self.assertTrue(state_label(reason), f"{reason.value} 没有状态词")


if __name__ == "__main__":
    unittest.main()
