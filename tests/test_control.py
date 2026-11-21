# -*- coding: utf-8 -*-
"""控制层测试：**档位决定锚点，护栏决定底线**。

定价策略只有一个意图来源 —— 用户选的档位（惜售 / 稳价 / 抢单 / 压价 / 清仓）；
其余全是护栏（最高折扣 / 绝对底价 / 让价额度 / 熔断 / 不领跌）与保护
（砸价不跟 / 号池没货不猜价）。

⚠ 这里删掉了三样东西，都是有意的：
  1. 「产能吃满就自动涨价」—— 产能吃满只说明现在没货，不代表市场肯出更高价。
  2. 「卖不动就自动试一格 / 对手多就自动破价」—— 便宜多少由档位说话。
  3. 「试价 -> 回撤 / 恢复到合理价 / 同步市场价」—— 那是第二个价格来源，会和档位
     锚点互相覆盖（线上表现为 20 分钟一次的极限环，见 CHANGELOG 4.7.0）。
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
        d = run(make_facts(my_pct=78.0, book=((2.0, 30),)))
        self.assertEqual((d.action, d.reason), (SET, Reason.MATCH))
        self.assertAlmostEqual(d.target_pct_off, 80.0, places=6)       # $2.00
        self.assertAlmostEqual(d.anchor_pct_off, 80.0, places=6)

    def test_steady_holds_when_already_there(self):
        d = run(make_facts(my_pct=80.0, book=((2.0, 30),)))
        self.assertEqual((d.action, d.reason), (HOLD, Reason.HOLD_AT_TARGET))
        self.assertIsNone(d.target_pct_off)
        # 不再是那句"价格合适，不用动"：必须说清是哪个档位、锚点在哪一格
        self.assertIn("稳价", d.reason_text)
        self.assertIn("80", d.reason_text)

    def test_steady_raises_back_to_the_bulk(self):
        """稳价：我比主力便宜 -> 抬回主力价（不白送利润）。"""
        d = run(make_facts(my_pct=85.0, book=((2.0, 30),)))
        self.assertEqual((d.action, d.reason), (SET, Reason.RAISE_MARKET))
        self.assertAlmostEqual(d.target_pct_off, 80.0, places=6)
        self.assertAlmostEqual(d.delta_pp, 5.0, places=6)              # 抬价 -> 正数

    def test_fast_undercuts_one_tick(self):
        d = run(make_facts(my_pct=78.0, book=((2.0, 30),)), S("fast"))
        self.assertEqual((d.action, d.reason), (SET, Reason.UNDERCUT))
        self.assertAlmostEqual(d.target_pct_off, 80.1, places=6)       # $1.99

    def test_push_undercuts_three_ticks(self):
        d = run(make_facts(my_pct=78.0, book=((2.0, 30),)), S("push"))
        self.assertEqual(d.reason, Reason.UNDERCUT)
        self.assertAlmostEqual(d.target_pct_off, 80.3, places=6)

    def test_shy_stays_above_the_bulk(self):
        """惜售：挂得比主力贵（宁可不出单，也不贱卖）。"""
        d = run(make_facts(my_pct=78.0, book=((2.0, 30),)), S("shy"))
        self.assertEqual((d.action, d.reason), (SET, Reason.UNDERCUT))
        self.assertAlmostEqual(d.target_pct_off, 79.7, places=6)       # $2.03
        self.assertGreater(d.target_price, 2.0, "惜售必须比主力贵")

    def test_clear_undercuts_the_cheapest_seller(self):
        """清仓：压过全场最低一格（簿里最低 1.8，目标 1.78）。"""
        d = run(make_facts(my_pct=78.0, book=((1.8, 5), (2.0, 30))), S("clear"))
        self.assertEqual(d.reason, Reason.UNDERCUT)
        self.assertAlmostEqual(d.target_pct_off, 82.1, places=6)
        self.assertLess(d.target_price, 1.8)

    def test_capacity_full_no_longer_raises_by_itself(self):
        """**用户报的那个 bug 的回归**：产能吃满不再自动涨价。"""
        d = run(make_facts(my_pct=80.0, book=((2.0, 30),), drained=1.0))
        self.assertEqual((d.action, d.reason), (HOLD, Reason.HOLD_AT_TARGET))
        self.assertIsNone(d.target_pct_off)
        self.assertNotIn("涨价", d.note)

    def test_no_quota_holds_instead_of_guessing(self):
        """号池一个能接单的账号都没有 -> 不动价（额度问题，不是价格问题）。"""
        d = run(make_facts(my_pct=75.0, book=((2.0, 30),), routable=0))
        self.assertEqual((d.action, d.reason), (HOLD, Reason.HOLD_NO_QUOTA))
        self.assertIsNone(d.target_pct_off)
        self.assertIn("额度问题", d.note)


class TestDontLead(unittest.TestCase):
    """不领跌：市场已经在我的价上，再让就是领着全市场往下滑。

    这条护栏存在的前提是「剔自己」剔得够（见 sensing._remove_self）：
    如果剔得不够，市场主力价会等于我自己的价，于是每轮都"再让一格"，一路滑到底。
    """

    def test_fast_holds_when_the_market_is_already_at_my_price(self):
        d = run(make_facts(my_pct=80.0, book=((2.0, 30),)), S("fast"))
        self.assertEqual((d.action, d.reason), (HOLD, Reason.HOLD_LEADING))
        self.assertIsNone(d.target_pct_off)

    def test_push_holds_when_the_market_is_already_at_my_price(self):
        d = run(make_facts(my_pct=80.0, book=((2.0, 30),)), S("push"))
        self.assertEqual((d.action, d.reason), (HOLD, Reason.HOLD_LEADING))

    def test_clear_holds_when_i_am_tied_with_the_cheapest(self):
        d = run(make_facts(my_pct=80.0, book=((2.0, 30),)), S("clear"))
        self.assertEqual((d.action, d.reason), (HOLD, Reason.HOLD_LEADING))

    def test_cut_is_allowed_when_the_market_has_already_moved_below_me(self):
        """市场比我先动了（主力更便宜）-> 跟跌，不算领跌。"""
        d = run(make_facts(my_pct=78.0, book=((2.0, 30),)), S("fast"))
        self.assertEqual((d.action, d.reason), (SET, Reason.UNDERCUT))
        self.assertAlmostEqual(d.target_pct_off, 80.1, places=6)

    def test_raise_is_never_blocked(self):
        """抬价永远放行：市场涨上去还不跟 = 白丢利润。"""
        d = run(make_facts(my_pct=85.0, book=((2.0, 30),)))
        self.assertEqual((d.action, d.reason), (SET, Reason.RAISE_MARKET))

    def test_state_label(self):
        d = run(make_facts(my_pct=80.0, book=((2.0, 30),)), S("fast"))
        self.assertEqual(state_label(d.reason), "不领跌")


class TestSelfRemoval(unittest.TestCase):
    """剔自己：`routable` 是能接单的账号数上界。

        档里家数 <= routable  -> 可能全是我，整档剔掉
        档里家数 >  routable  -> 剩下的必有对手，这一档留在簿里
    """

    def test_whole_tier_was_me_so_there_is_no_competition(self):
        d = run(make_facts(my_pct=80.0, book=((2.0, 54),), routable=54))
        self.assertEqual((d.action, d.reason), (HOLD, Reason.HOLD_NO_COMPETITION))

    def test_rivals_sharing_my_price_keep_the_tier(self):
        f = make_facts(my_pct=80.0, book=((2.0, 100),), routable=54)
        self.assertEqual(f.removed, 54)
        self.assertEqual(f.rival_units, 46)
        self.assertAlmostEqual(f.floor, 2.0)

    def test_my_own_cheap_price_is_not_judged_as_a_dump(self):
        """线上真实故障：我停在自己的低价上（比全场便宜 13 倍）-> 被当成砸价。

        剔掉我这一档之后，主力价应该是真正的人群，而不是我自己的影子。
        """
        f = make_facts(official=0.086, my_pct=98.6, routable=54,
                       book=((0.001204, 54), (0.016254, 114), (0.01634, 72)))
        self.assertEqual(f.removed, 54)
        d = run(f)
        self.assertNotEqual(d.reason, Reason.HOLD_SUSPICIOUS_FLOOR)
        self.assertEqual((d.action, d.reason), (SET, Reason.RAISE_MARKET))
        self.assertAlmostEqual(d.target_pct_off, 81.1, places=1)

    def test_unknown_routable_only_removes_one(self):
        f = make_facts(my_pct=80.0, book=((2.0, 7),))
        self.assertEqual(f.removed, 1)
        self.assertEqual(f.rival_units, 6)


class TestProtections(unittest.TestCase):
    """保护：砸价不跟；零星僵尸单忽略。"""

    def test_no_rivals_holds(self):
        d = run(make_facts(book=()))
        self.assertEqual((d.action, d.reason), (HOLD, Reason.HOLD_NO_COMPETITION))

    def test_malicious_dump_is_not_followed(self):
        d = run(make_facts(my_pct=60.0, book=((0.2, 3),)),
                P(suspicious_price_pct_of_official=3.0))
        self.assertEqual((d.action, d.reason), (HOLD, Reason.HOLD_SUSPICIOUS_FLOOR))

    def test_thin_zombie_listing_is_simply_ignored(self):
        """零星僵尸挂单（2 家）不算市场：不去跟它，按主力价那一档定价。"""
        d = run(make_facts(my_pct=60.0, book=((0.05, 2), (2.0, 10))))
        self.assertGreater(d.target_price or 0, 0.05 * 10)
        self.assertEqual(d.reason, Reason.MATCH)

    def test_fat_dump_is_still_not_followed(self):
        d = run(make_facts(my_pct=60.0, book=((0.02, 900),)),
                P(suspicious_price_pct_of_official=3.0))
        self.assertEqual((d.action, d.reason), (HOLD, Reason.HOLD_SUSPICIOUS_FLOOR))

    def test_clear_does_not_chase_a_thin_zombie(self):
        """清仓是唯一会去跟"全场最低价"的档位 —— 那条尾巴像僵尸单时改用主力价。"""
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
        """大几十家撑着的便宜档就是市场 —— 不能一边说它是主力价、一边说它是砸价。"""
        book = ((0.5, 50), (1.0, 5), (1.02, 5), (1.05, 5))
        d = run(make_facts(my_pct=60.0, book=book))
        self.assertEqual((d.action, d.reason), (SET, Reason.MATCH))
        self.assertAlmostEqual(d.target_pct_off, 95.0, places=6)      # 跟着 0.5 走（95%）

    def test_prices_against_market_bulk_not_thin_tails(self):
        """真实局面：3 个散户跟我同价，市场主力在 94.3%（178 家）。

        参照价必须取市场主力价，不能被零星小档牵着走。
        """
        book = ((0.01848, 76), (0.02376, 3), (0.033, 1), (0.03762, 178),
                (0.04092, 27), (0.0429, 1180))
        d = run(make_facts(official=0.66, my_pct=97.2, book=book, routable=73))
        self.assertEqual(d.action, SET)
        self.assertEqual(d.reason, Reason.RAISE_MARKET)
        self.assertAlmostEqual(d.target_pct_off, 94.3, places=6)       # 主力价那一档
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
            routable = rnd.choice([None, 1, 5, 71])
            p = P(strategy=rnd.choice(["shy", "steady", "fast", "push", "clear"]),
                  max_pct_off=rnd.choice([92.0, 98.0, 99.9]),
                  min_price_pct_of_official=rnd.choice([0.1, 1.0, 5.0]),
                  suspicious_price_pct_of_official=rnd.choice([0.0, 0.5, 3.0]))
            f = make_facts(official=official, my_pct=my_pct, book=((floor, rival),),
                           routable=routable)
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
            if d.reason is Reason.UNDERCUT:                               # 让价必须真便宜
                self.assertLess(d.delta_pp, 0)
            if d.reason is Reason.RAISE_MARKET:                           # 抬价必须真变贵
                self.assertGreater(d.delta_pp, 0)


class TestNotes(unittest.TestCase):
    """给用户看的说明必须说清「主力价在哪、对手几家、落到哪一格」。"""

    def test_mentions_the_market_and_the_rivals(self):
        d = run(make_facts(my_pct=75.0, book=((2.0, 20),)))
        self.assertIn("主力价", d.note)
        self.assertIn("对手共", d.note)

    def test_explains_the_ladder_and_the_anchor(self):
        d = run(make_facts(my_pct=75.0, book=((2.0, 20),)), S("fast"))
        self.assertIn("「抢单」档", d.note)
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
        self.assertIn("抢单", d.note)          # 说明里要写清档位本来想挂哪一格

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
