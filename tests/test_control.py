# -*- coding: utf-8 -*-
"""控制层测试：七段规则 + 价格战护栏 + 学习回撤 + 硬边界 + 不变量。

控制层的判据全部是"两个实测数比大小"，所以这里的用例也都是"造两个数，看它怎么选"。
这是整个系统的钱袋子，任何一个分支变松都会直接亏钱，所以每个分支都要钉住。
"""
from __future__ import annotations

import random
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from inferhub_pricer.control import (HOLD, SET, SKIP, Reason, decide)   # noqa: E402
from inferhub_pricer.params import resolve                              # noqa: E402
from inferhub_pricer.price import (PCT_MAX, PCT_MIN, pct_of, price_of,  # noqa: E402
                                   next_cheaper_pct)
from tests.facts import make_est, make_facts                            # noqa: E402

OFF = 10.0            # 官方 input 价 $10/Mtok；pctOff 80 => $2.00（一格 0.1pp = $0.01）


def P(**kw) -> dict:
    return resolve(kw, "cc/m1")


def run(facts, params=None, est=None):
    return decide(facts, est if est is not None else make_est(facts.model),
                  params or P())


class TestPositioning(unittest.TestCase):
    """我在市场里的位置决定动作：更贵 / 同价 / 更便宜。"""

    def test_no_rivals_holds(self):
        """一个对手都没有 -> 不动（不主动降价，也不乱涨价）。"""
        d = run(make_facts(book=()))
        self.assertEqual((d.action, d.reason), (HOLD, Reason.HOLD_NO_COMPETITION))
        self.assertIsNone(d.rival_units)

    def test_costlier_with_few_rivals_matches(self):
        """我比市场贵、对手不比我多 -> 跟到最低价（一分不再多让）。"""
        d = run(make_facts(my_pct=75.0, book=((2.0, 5),), slot=25))
        self.assertEqual((d.action, d.reason), (SET, Reason.MATCH))
        self.assertAlmostEqual(d.target_pct_off, 80.0, places=6)      # $2.00

    def test_costlier_with_many_rivals_matches_without_breaking(self):
        """我比主力贵、对手很多 -> 跟到主力价就停，**不往下面破**。

        多压一格只会在对手跟价后变成"大家都便宜 0.1"，订单没多、利润永久少。
        """
        d = run(make_facts(my_pct=75.0, book=((2.0, 30),), slot=2))
        self.assertEqual((d.action, d.reason), (SET, Reason.MATCH))
        self.assertAlmostEqual(d.target_pct_off, 80.0, places=6)      # $2.00，跟平不破价

    def test_at_floor_and_dominant_does_not_start_a_price_war(self):
        """关键用例：我 71 家 vs 对手 4 家、已经同价 -> 同价不动。

        这是用户报的真实局面（他 4 个号、我 71 个号）：跟着小体量对手往下让，
        每让 0.1pp 我亏 71 份利润率、他只亏 4 份 —— 价格战对我是不对称亏损。
        """
        d = run(make_facts(my_pct=80.0, book=((2.0, 75), (3.0, 5)), slot=71))
        self.assertEqual((d.action, d.reason), (HOLD, Reason.HOLD_PRICE_WAR))
        self.assertIsNone(d.target_pct_off)                            # 一格都不让

    def test_at_tie_and_outnumbered_holds_price(self):
        """我 2 家 vs 对手 30 家、而且在成交 -> 守价，不主动破价。

        用户实测：我每压一格，对手立刻同步跟一格，价格越来越低、利润没了。
        这种局里唯一有效的动作是守住同价，让"跟着我降"变成没有收益的动作。
        """
        d = run(make_facts(my_pct=80.0, book=((2.0, 32),), slot=2,
                           market_volume=800, sales={"window_by_model": {"cc/m1": 6}}))
        self.assertEqual((d.action, d.reason), (HOLD, Reason.HOLD_TIER_TIE))
        self.assertIsNone(d.target_pct_off)

    def test_starving_at_tie_tries_exactly_one_tick(self):
        """市场有成交、我一笔没有（真的卖不动）-> 允许试一格，但只一格。"""
        d = run(make_facts(my_pct=80.0, book=((2.0, 32),), slot=2,
                           market_volume=800, sales={"window_by_model": {"cc/m1": 0}}))
        self.assertEqual((d.action, d.reason), (SET, Reason.CUT_TRIAL))
        self.assertAlmostEqual(d.target_pct_off, 80.1, places=6)

    def test_starving_but_rivals_follow_tight_holds_instead(self):
        """卖不动、但对手跟价倾向很高（我降他就降）-> 试也没用，守住。"""
        est = make_est(follow=0.8)
        d = run(make_facts(my_pct=80.0, book=((2.0, 32),), slot=2,
                           market_volume=800, sales={"window_by_model": {"cc/m1": 0}}),
                est=est)
        self.assertEqual((d.action, d.reason), (HOLD, Reason.HOLD_TIER_TIE))

    def test_cheapest_must_raise_to_still_cheapest(self):
        """我最便宜 -> 涨到"仍然最便宜"的最高价（这是纯利润）。"""
        d = run(make_facts(my_pct=85.0, book=((2.0, 10), (3.0, 3)), slot=5))
        self.assertEqual((d.action, d.reason), (SET, Reason.RAISE_MARKET))
        self.assertAlmostEqual(d.target_pct_off, 80.1, places=6)       # $1.99 < $2.00
        self.assertLess(d.target_pct_off, 85.0)                        # 确实是涨价

    def test_raise_by_a_single_tick(self):
        d = run(make_facts(my_pct=80.2, book=((2.0, 10),), slot=5))
        self.assertEqual(d.reason, Reason.RAISE_MARKET)
        self.assertAlmostEqual(d.delta_pp, 0.1, places=6)               # 0.1pp 也是钱

    def test_cannot_raise_any_more(self):
        d = run(make_facts(my_pct=80.1, book=((2.0, 10),), slot=5))
        self.assertEqual((d.action, d.reason), (HOLD, Reason.HOLD_NO_CHANGE))

    def test_capacity_full_raises_even_at_the_floor(self):
        """产能吃满（有号被抽干）-> **涨价**：供不应求，涨了也不会少卖。

        官方价 10、簿里最低 2.0（= 折扣 80%），我在 80.0（正好等于最低价）。
        涨价 = 折扣变小 = 79.9（价格 2.01）。以前这里写成 +0.1（越"涨"越便宜）。
        """
        d = run(make_facts(my_pct=80.0, book=((2.0, 30),), slot=5, drained=1.0))
        self.assertEqual((d.action, d.reason), (SET, Reason.RAISE_SUPPLY_TIGHT))
        self.assertAlmostEqual(d.target_pct_off, 79.9, places=6)
        self.assertLess(d.target_pct_off, 80.0, "涨价必须让折扣变小（价格变贵）")
        self.assertGreater(d.target_price, 2.0, "涨价之后价格必须更高")

    def test_capacity_full_raises_up_to_the_still_cheapest_cap_first(self):
        """我在更便宜的位置（82）时：一次涨到"仍然最便宜"的顶（80.1），别一格一格磨。"""
        d = run(make_facts(my_pct=82.0, book=((2.0, 30),), slot=5, drained=1.0))
        self.assertEqual(d.reason, Reason.RAISE_SUPPLY_TIGHT)
        self.assertAlmostEqual(d.target_pct_off, 80.1, places=6)
        self.assertLess(d.target_pct_off, 82.0)

    def test_capacity_full_can_go_above_the_floor(self):
        """产能吃满且已经贴着"仍最便宜"的顶 -> 允许再涨一格（接受不再是唯一最低）。"""
        d = run(make_facts(my_pct=80.1, book=((2.0, 30),), slot=5, drained=1.0))
        self.assertEqual((d.action, d.reason), (SET, Reason.RAISE_SUPPLY_TIGHT))
        self.assertAlmostEqual(d.target_pct_off, 80.0, places=6)

    def test_raise_delta_is_positive(self):
        """deltaPp 的口径：我的折扣 − 目标折扣。抬价 -> 正数（界面靠它上绿色）。"""
        d = run(make_facts(my_pct=82.0, book=((2.0, 30),), slot=5, drained=1.0))
        self.assertGreater(d.delta_pp, 0, "抬价的 deltaPp 必须是正数")

    def test_quota_nearly_empty_also_counts_as_full(self):
        d = run(make_facts(my_pct=80.0, book=((2.0, 30),), slot=5, remaining=2.0))
        self.assertEqual(d.reason, Reason.RAISE_SUPPLY_TIGHT)


class TestProtections(unittest.TestCase):
    """两类保护：砸价不跟；没货不追价。"""

    def test_malicious_dump_is_not_followed(self):
        d = run(make_facts(my_pct=60.0, book=((0.2, 3),), slot=1),
                P(suspicious_price_pct_of_official=3.0))
        self.assertEqual((d.action, d.reason), (HOLD, Reason.HOLD_SUSPICIOUS_FLOOR))

    def test_thin_zombie_listing_is_simply_ignored(self):
        """零星僵尸挂单（2 家）不算市场：不去跟它，直接按主力价定价。"""
        d = run(make_facts(my_pct=60.0, book=((0.05, 2), (2.0, 10)), slot=1))
        self.assertGreater(d.target_price or 0, 0.05 * 10)     # 目标价远高于那个僵尸价
        self.assertEqual(d.reason, Reason.MATCH)               # 跟的是主力价那一档

    def test_fat_dump_is_still_not_followed(self):
        """有分量的崩盘（几百家一起砸到离谱价）才叫砸价，这种不跟。"""
        f = make_facts(my_pct=60.0, book=((0.02, 900),), slot=1)
        d = run(f, P(suspicious_price_pct_of_official=3.0))
        self.assertEqual((d.action, d.reason), (HOLD, Reason.HOLD_SUSPICIOUS_FLOOR))

    def test_mad_outlier_is_caught_without_the_ratio_rule(self):
        """比例规则抓不到的离群，用中位数 ± MAD 抓（稳健统计）。

        这里让离群档"有分量"（50 家），所以它成了参照价，再被 MAD 判成离群 -> 不跟。
        """
        book = ((0.5, 50), (1.0, 5), (1.02, 5), (1.05, 5))
        d = run(make_facts(my_pct=60.0, book=book, slot=1))
        self.assertEqual((d.action, d.reason), (HOLD, Reason.HOLD_SUSPICIOUS_FLOOR))
        self.assertIn("离群", d.note)

    def test_prices_against_market_bulk_not_thin_tails(self):
        """真实的 deepseek-v4-pro 局面：3 个散户跟我同价，市场主力在 94.3%（178 家）。

        旧实现：把"最低那档的 3 个散户"当对手 -> 同价不动 -> 永远钉在 97.2%（市场价 43%）。
        新实现：参照价取市场主力价 94.3% -> 抬到 94.4%（仍然低于主力价）。
        """
        book = ((0.01848, 76), (0.02376, 3), (0.033, 1), (0.03762, 178),
                (0.04092, 27), (0.0429, 1180))
        d = run(make_facts(official=0.66, my_pct=97.2, book=book, slot=73))
        self.assertEqual(d.action, SET)
        self.assertEqual(d.reason, Reason.RAISE_MARKET)
        self.assertAlmostEqual(d.target_pct_off, 94.4, places=6)
        self.assertGreater(d.target_price or 0, 0.01848 * 1.9)   # 价格翻倍
        self.assertIn("零星挂单", d.note)

    def test_no_supply_parks_one_tick_below_floor(self):
        d = run(make_facts(my_pct=60.0, book=((2.0, 30),), slot=0))
        self.assertEqual((d.action, d.reason), (SET, Reason.PARK_NO_SUPPLY))
        self.assertAlmostEqual(d.target_pct_off, 80.1, places=6)

    def test_no_supply_already_parked_holds(self):
        d = run(make_facts(my_pct=80.1, book=((2.0, 30),), slot=0))
        self.assertEqual((d.action, d.reason), (HOLD, Reason.HOLD_NO_SUPPLY))
        self.assertIn("额度问题", d.note)
        self.assertIn("不是价格问题", d.note)

    def test_no_supply_does_not_chase_a_race(self):
        """没货时市场往下砸，我也不跟着让（跟了也接不住单）。"""
        for price in (1.0, 0.5, 0.2):
            f = make_facts(my_pct=80.1, book=((price, 99),), slot=0)
            d = run(f)
            self.assertEqual(d.reason, Reason.PARK_NO_SUPPLY)
            self.assertLess(d.target_price or 1e9, price + 1e-12)        # 仍停在它下方一格


class TestLearning(unittest.TestCase):
    """降价无效 -> 回撤 + 锁定；降价试次还在观察 -> 不重复下结论。"""

    def test_rollback_after_ineffective_cut(self):
        est = make_est(rollback=True, ban_until=1e12)
        d = run(make_facts(my_pct=80.5, book=((2.0, 30),), slot=5), est=est)
        self.assertEqual((d.action, d.reason), (SET, Reason.ROLLBACK_INEFFECTIVE))
        self.assertAlmostEqual(d.target_pct_off, 80.4, places=6)        # 涨回一格

    def test_banned_model_does_not_cut_again(self):
        """卖不动、但上次往下试无效 -> 这次不再试（HOLD_LEARNING）。"""
        est = make_est(ban_until=1e12)
        d = run(make_facts(my_pct=80.0, book=((2.0, 32),), slot=2,
                           market_volume=800, sales={"window_by_model": {"cc/m1": 0}}),
                est=est)
        self.assertEqual((d.action, d.reason), (HOLD, Reason.HOLD_LEARNING))

    def test_revert_after_failed_raise(self):
        """抬价后成交掉了 -> 撤回原价（lose-reverse）。"""
        est = make_est(revert_to=97.2)
        d = run(make_facts(official=0.66, my_pct=94.4,
                           book=((0.03762, 178), (0.0429, 1180)), slot=73), est=est)
        self.assertEqual((d.action, d.reason), (SET, Reason.REVERT_RAISE))
        self.assertAlmostEqual(d.target_pct_off, 97.2, places=6)

    def test_ban_does_not_block_raising(self):
        """锁定的是"降价"，不是涨价 —— 涨价永远是安全的。"""
        est = make_est(ban_until=1e12)
        d = run(make_facts(my_pct=85.0, book=((2.0, 10),), slot=5), est=est)
        self.assertEqual((d.action, d.reason), (SET, Reason.RAISE_MARKET))


class TestRecover(unittest.TestCase):
    """抢单无效 -> 恢复合理价格（用户："对手持续跟价，恢复合理价格"）。"""

    def test_recovers_to_the_pre_war_price(self):
        est = make_est(anchor_pct=94.0, recover_to=94.0, rollback=True)
        d = run(make_facts(my_pct=96.0, book=((0.6, 500),), slot=70), est=est)
        self.assertEqual((d.action, d.reason), (SET, Reason.RECOVER_PRICE))
        self.assertAlmostEqual(d.target_pct_off, 94.0, places=6)   # 回到战前那个价
        self.assertLess(d.target_pct_off, 96.0)                    # 确实是涨价

    def test_recover_respects_my_cap(self):
        """恢复也会被自己的最高出价管住（最多只能抬到上限那个位置）。"""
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
        """绝对底价（官方价 5% = $0.50）挡住让价：pctOff 95 已经是地板，再让就破底价。"""
        d = run(make_facts(my_pct=95.0, book=((0.4, 300),), slot=10),
                P(min_price_pct_of_official=5.0, max_pct_off=99.9))
        self.assertEqual((d.action, d.reason), (HOLD, Reason.HOLD_AT_THRESHOLD))

    def test_absolute_floor_still_allows_raising(self):
        """比绝对底价还便宜时，往上收到地板价是允许的（涨价永远安全）。"""
        d = run(make_facts(my_pct=98.0, book=((0.4, 300),), slot=10),
                P(min_price_pct_of_official=5.0, max_pct_off=99.9))
        self.assertEqual(d.action, SET)
        self.assertAlmostEqual(d.target_pct_off, 95.0, places=6)

    def test_per_model_max_pct_off_is_respected(self):
        """单模型最高出价：全局 98 让不下去的模型，单独设 99.9 就能让。"""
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
        f = make_facts(official=0.0)
        self.assertIsNone(f)
        from inferhub_pricer.sensing import ModelFacts
        from inferhub_pricer.control import Reason as R
        d = decide(ModelFacts(model="cc/m1", official=0.0), make_est(), P())
        self.assertEqual(d.reason, R.SKIP_NO_OFFICIAL_PRICE)


class TestInvariants(unittest.TestCase):
    """随机抽查：落 0.1 网格、不越界、方向对、不许在没货时追价。"""

    def test_fuzz(self):
        rnd = random.Random(20261114)
        for _ in range(3000):
            official = rnd.choice([0.5, 1.0, 3.0, 10.0, 60.0])
            my_pct = rnd.choice([50.0, 70.0, 85.0, 95.0, 98.0, 99.5])
            floor = round(official * rnd.uniform(0.02, 0.6), 8)
            rival = rnd.choice([1, 12, 300])
            slot = rnd.choice([0, 1, 5, 71])
            drained = rnd.choice([None, 0.0, 1.0])
            p = P(max_pct_off=rnd.choice([92.0, 98.0, 99.9]),
                  min_price_pct_of_official=rnd.choice([0.1, 1.0, 5.0]),
                  suspicious_price_pct_of_official=rnd.choice([0.0, 0.5, 3.0]))
            f = make_facts(official=official, my_pct=my_pct, book=((floor, rival + slot),),
                           slot=slot, drained=drained)
            d = decide(f, make_est(), p)
            if d.action != SET:
                continue
            t = d.target_pct_off
            self.assertIsNotNone(t)
            self.assertGreaterEqual(t, PCT_MIN - 1e-9)
            self.assertLessEqual(t, PCT_MAX + 1e-9)
            self.assertLessEqual(t, min(p["max_pct_off"], 99.9) + 1e-9)      # 不越护城河
            self.assertAlmostEqual(round(t * 10) / 10, t, places=9)           # 落 0.1 网格
            need = official * p["min_price_pct_of_official"] / 100.0
            self.assertGreaterEqual(d.target_price, need - 1e-9)             # 不破底价
            # 被绝对底价 / 护城河顶住时停在边界上（capped），允许比最低价贵
            bounded = d.capped or abs(d.target_price - need) < 1e-9
            if slot == 0:                                                     # 没货只停车
                self.assertEqual(d.reason, Reason.PARK_NO_SUPPLY)
                self.assertTrue(bounded or d.target_price < floor + 1e-12)
            if d.reason in (Reason.UNDERCUT, Reason.CUT_TRIAL, Reason.PARK_NO_SUPPLY):
                self.assertTrue(bounded or d.target_price < floor + 1e-12)    # 让价必须真便宜
            if d.reason is Reason.RAISE_MARKET:
                self.assertTrue(bounded or d.target_price < floor + 1e-12)    # 涨价也必须最便宜


class TestNotes(unittest.TestCase):
    """给用户看的说明必须说清「我几家 / 对手几家 / 这个数怎么来的」。"""

    def test_mentions_both_sides(self):
        d = run(make_facts(my_pct=80.0, book=((2.0, 20),), slot=12))
        self.assertIn("我 12 家", d.note)
        self.assertIn("对手", d.note)

    def test_says_where_the_number_came_from(self):
        d = run(make_facts(my_pct=80.0, book=((2.0, 20),), slot=12))
        self.assertIn("差分实测", d.note)

    def test_price_war_note_explains_asymmetry(self):
        d = run(make_facts(my_pct=80.0, book=((2.0, 75),), slot=71))
        self.assertIn("不发起价格战", d.note)
        self.assertIn("71", d.note)

    def test_capacity_note_explains_why_raise(self):
        d = run(make_facts(my_pct=80.0, book=((2.0, 30),), slot=5, drained=1.0))
        self.assertIn("产能吃满", d.note)


if __name__ == "__main__":
    unittest.main()
