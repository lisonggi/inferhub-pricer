# -*- coding: utf-8 -*-
"""估计层测试：在线统计量必须"少样本不乱动、有明显的量才改主意"。

这一层决定"降价到底有没有用"，所以每个算法都要能单独验证：
分桶 EWMA、UCB 上界、变化点检测、降价试次（延迟反馈 + 双重差分）。
"""
from __future__ import annotations

import dataclasses
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from inferhub_pricer.estimate import (BAN_PERIOD, TRIAL_WINDOW,       # noqa: E402
                                      ModelEstimate, start_trial, update)
from tests.facts import make_facts                                    # noqa: E402

T0 = 1_700_000_000.0
SIX_MIN = 360.0


class TestRateEstimate(unittest.TestCase):
    """价位 -> 成交速率（笔/分钟）。"""

    def test_first_round_has_no_rate(self):
        """第一轮没有时间差，算不出速率（不能凭空给个 0 然后当成"卖不动"）。"""
        est = update(None, make_facts(), new_sales=3, now=T0)
        self.assertIsNone(est.rate)
        self.assertEqual(est.cum, 3)

    def test_rate_from_sales_per_minute(self):
        f = make_facts(my_pct=80.0)
        est = update(None, f, 0, now=T0)
        est = update(est, f, 6, now=T0 + 600)          # 10 分钟 6 笔
        self.assertAlmostEqual(est.rate, 0.6, places=6)
        self.assertAlmostEqual(est.rate_at(80.0), 0.6, places=6)
        self.assertEqual(est.samples_at(80.0), 1)

    def test_rate_uses_window_average_not_the_burst(self):
        """补拉流水时一次收到几百笔，不能把速率顶成几百/分钟（会毁掉降价试次基线）。"""
        f = make_facts(my_pct=80.0)
        est = update(None, f, 0, now=T0)
        # 本轮"新增"300 笔，但 30 分钟窗口里其实一共 300 笔 -> 10 笔/分钟
        est = update(est, f, 300, window_sales=300, window=1800.0, now=T0 + 600)
        self.assertAlmostEqual(est.rate, 10.0, places=6)

    def test_ewma_weights_recent_more(self):
        f = make_facts(my_pct=80.0)
        est = update(None, f, 0, now=T0)
        est = update(est, f, 6, now=T0 + 600)          # 0.6/min
        est = update(est, f, 60, now=T0 + 1200)        # 下一秒 10 分钟 60 笔 -> 6/min
        self.assertGreater(est.rate, 0.6)
        self.assertLess(est.rate, 6.0)                 # 但不会一步跳到 6

    def test_per_price_buckets(self):
        """不同价位的成交速率分开记（这是学"价格-需求"曲线的最小单位）。"""
        f80 = make_facts(my_pct=80.0)
        f90 = make_facts(my_pct=90.0)
        est = update(None, f80, 0, now=T0)
        est = update(est, f80, 6, now=T0 + 600)        # 80% 处 0.6/min
        est = update(est, f90, 30, now=T0 + 1200)      # 90% 处 3/min
        self.assertAlmostEqual(est.rate_at(80.0), 0.6, places=6)
        self.assertGreater(est.rate_at(90.0), 2.0)     # 便宜了卖得更快

    def test_ucb_is_optimistic_when_samples_are_few(self):
        f = make_facts(my_pct=80.0)
        est = update(None, f, 0, now=T0)
        est = update(est, f, 6, now=T0 + 600)
        self.assertGreater(est.ucb(80.0), est.rate_at(80.0))

    def test_ucb_shrinks_with_more_samples(self):
        f = make_facts(my_pct=80.0)
        est = update(None, f, 0, now=T0)
        est = update(est, f, 6, now=T0 + 600)
        first = est.ucb(80.0) - est.rate_at(80.0)
        now = T0 + 600
        for _ in range(30):
            now += 600
            est = update(est, f, 6, now=now)
        later = est.ucb(80.0) - est.rate_at(80.0)
        self.assertLess(later, first)

    def test_ucb_unknown_bucket_is_none(self):
        self.assertIsNone(ModelEstimate(model="cc/m1").ucb(80.0))


class TestShareAndCapacity(unittest.TestCase):
    def test_share_from_market_volume(self):
        f = make_facts(my_pct=80.0, market_volume=50)
        est = update(None, f, 5, window_sales=5, now=T0)
        self.assertAlmostEqual(est.share, 0.1, places=6)

    def test_no_market_volume_no_share(self):
        est = update(None, make_facts(my_pct=80.0), 5, window_sales=5, now=T0)
        self.assertIsNone(est.share)

    def test_util_from_remaining_quota(self):
        est = update(None, make_facts(remaining=40.0), 0, now=T0)
        self.assertAlmostEqual(est.util, 0.6, places=6)

    def test_util_from_drained_accounts(self):
        est = update(None, make_facts(drained=0.8), 0, now=T0)
        self.assertAlmostEqual(est.util, 0.8, places=6)


class TestTrial(unittest.TestCase):
    """降价试次：延迟反馈 + 前后对比。"""

    def pre(self, my_pct=80.5, sales=6, minutes=10):
        f = make_facts(my_pct=my_pct)
        est = update(None, f, 0, now=T0)
        return update(est, f, sales, now=T0 + minutes * 60)

    def test_both_directions_start_a_trial(self):
        """涨价和降价都要观察：这是 win-continue / lose-reverse 的两半。"""
        est = self.pre()
        cut = start_trial(est, make_facts(my_pct=80.5), 81.0, now=T0 + 600)
        self.assertEqual(cut.trial["dir"], "cut")
        raised = start_trial(est, make_facts(my_pct=80.5), 79.0, now=T0 + 600)
        self.assertEqual(raised.trial["dir"], "raise")

    def test_failed_raise_syncs_to_market_price(self):
        """涨价后成交掉太多（对手没跟着涨上来）-> 同步到市场价，不是回到更低的价。

        用户："恢复合理价格无效，对手没有恢复，同步到对手价格"。
        """
        facts0 = make_facts(my_pct=80.5, book=((2.0, 50),))      # 市场主力价 pctOff 80
        est = start_trial(self.pre(), facts0, 79.0, now=T0 + 600)
        later = T0 + 600 + TRIAL_WINDOW + 60
        est = update(est, make_facts(my_pct=79.0, book=((2.0, 50),)),
                     new_sales=0, now=later)
        self.assertAlmostEqual(est.revert_to or 0, 80.0, places=6)   # 80 = 市场主力价
        self.assertIsNone(est.trial)

    def test_failed_raise_without_market_falls_back_to_old_price(self):
        """没有对手价可参照时，退回抬价前的价（保守方向）。"""
        est = start_trial(self.pre(), make_facts(my_pct=80.5, book=()), 79.0, now=T0 + 600)
        later = T0 + 600 + TRIAL_WINDOW + 60
        est = update(est, make_facts(my_pct=79.0, book=()), new_sales=0, now=later)
        self.assertAlmostEqual(est.revert_to or 0, 80.5, places=6)

    def test_raise_that_keeps_sales_stays(self):
        est = start_trial(self.pre(), make_facts(my_pct=80.5), 79.0, now=T0 + 600)
        later = T0 + 600 + TRIAL_WINDOW + 60
        est = update(est, make_facts(my_pct=79.0), new_sales=40, now=later)
        self.assertIsNone(est.revert_to)
        self.assertIsNone(est.trial)

    def test_trial_is_pending_until_window_ends(self):
        est = start_trial(self.pre(), make_facts(my_pct=80.5), 81.0, now=T0 + 600)
        self.assertTrue(est.trial_pending(T0 + 600 + TRIAL_WINDOW - 10))
        self.assertFalse(est.trial_pending(T0 + 600 + TRIAL_WINDOW + 10))

    def test_failed_cut_recovers_the_pre_war_price(self):
        """抢单无效 -> 恢复到"战前能卖动的价格"，不是只回撤一格。"""
        facts0 = make_facts(my_pct=94.0, book=((0.6, 500),))     # 战前：我在 94%
        est = start_trial(self.pre(my_pct=94.0), facts0, 96.0, now=T0 + 600)  # 往下试两格
        self.assertAlmostEqual(est.sellable_pct or 0, 94.0, places=6)
        later = T0 + 600 + TRIAL_WINDOW + 60
        est = update(est, make_facts(my_pct=96.0, book=((0.6, 500),)),
                     new_sales=0, now=later)
        self.assertTrue(est.rollback)
        self.assertAlmostEqual(est.recover_to or 0, 94.0, places=6)
        self.assertGreater(est.ban_until, later)

    def test_effective_cut_moves_the_sellable_price_down(self):
        """这一格真换来了量 -> 它成为新的合理价格。"""
        facts0 = make_facts(my_pct=94.0, book=((0.6, 500),), market_volume=100)
        est = start_trial(self.pre(my_pct=94.0), facts0, 94.5, now=T0 + 600)
        later = T0 + 600 + TRIAL_WINDOW + 60
        est = update(est, make_facts(my_pct=94.5, book=((0.6, 500),)),
                     new_sales=200, now=later)
        self.assertFalse(est.rollback)
        self.assertAlmostEqual(est.sellable_pct or 0, 94.5, places=6)
        self.assertIsNone(est.recover_to)

    def test_no_extra_sales_means_rollback(self):
        """降价后成交没变多 -> 判定无效，回撤并锁一个周期。"""
        est = start_trial(self.pre(), make_facts(my_pct=80.5), 81.0, now=T0 + 600)
        later = T0 + 600 + TRIAL_WINDOW + 60
        est = update(est, make_facts(my_pct=81.0), new_sales=0, now=later)
        self.assertTrue(est.rollback)
        self.assertGreater(est.ban_until, later)
        self.assertIsNone(est.trial)

    def test_more_sales_means_keep_it(self):
        est = start_trial(self.pre(), make_facts(my_pct=80.5), 81.0, now=T0 + 600)
        later = T0 + 600 + TRIAL_WINDOW + 60
        est = update(est, make_facts(my_pct=81.0), new_sales=60, now=later)
        self.assertFalse(est.rollback)
        self.assertEqual(est.ban_until, 0.0)

    def test_ban_expires(self):
        est = self.pre()
        est.rollback, est.ban_until = True, T0 + BAN_PERIOD
        self.assertTrue(est.banned(T0 + 10))
        self.assertFalse(est.banned(T0 + BAN_PERIOD + 1))

    def test_follow_detected_when_rivals_cut_too(self):
        """我降价后对手也跟着降 -> follow 上调（控制层据此更不愿意再降）。"""
        est = start_trial(self.pre(), make_facts(my_pct=80.5, book=((2.0, 30),)), 81.0,
                          now=T0 + 600)
        later = T0 + 600 + TRIAL_WINDOW + 60
        est = update(est, make_facts(my_pct=81.0, book=((1.9, 30),)), new_sales=0, now=later)
        self.assertAlmostEqual(est.follow, 1.0, places=6)

    def test_no_follow_when_rivals_stand_still(self):
        est = start_trial(self.pre(), make_facts(my_pct=80.5, book=((2.0, 30),)), 81.0,
                          now=T0 + 600)
        later = T0 + 600 + TRIAL_WINDOW + 60
        est = update(est, make_facts(my_pct=81.0, book=((2.0, 30),)), new_sales=0, now=later)
        self.assertAlmostEqual(est.follow, 0.0, places=6)


class TestChangePoint(unittest.TestCase):
    """Page-Hinkley：成交机制变了就把旧样本的置信度减半。"""

    def test_sustained_jump_triggers_reset(self):
        f = make_facts(my_pct=80.0)
        est = update(None, f, 0, now=T0)
        now = T0
        for _ in range(10):                        # 先是一段"卖得很少"
            now += SIX_MIN
            est = update(est, f, 0, now=now)
        quiet_n = est.samples_at(80.0)
        for _ in range(40):                        # 成交量突然放大
            now += SIX_MIN
            est = update(est, f, 300, now=now)
        self.assertGreater(est.shift_ts, 0)
        self.assertLess(est.samples_at(80.0), quiet_n + 40)     # 样本没全留下


class TestPersistence(unittest.TestCase):
    def test_state_roundtrip(self):
        f = make_facts(my_pct=80.0, market_volume=50)
        est = update(None, f, 0, now=T0)
        est = update(est, f, 6, window_sales=3, now=T0 + 600)
        est = start_trial(est, f, 81.0, now=T0 + 700)
        again = ModelEstimate.from_state("cc/m1", est.to_state())
        self.assertEqual(again.model, "cc/m1")
        self.assertAlmostEqual(again.rate, est.rate, places=9)
        self.assertAlmostEqual(again.share, est.share, places=9)
        self.assertEqual(again.samples_at(80.0), est.samples_at(80.0))
        self.assertEqual(again.trial, est.trial)

    def test_empty_state_is_safe(self):
        est = ModelEstimate.from_state("cc/m1", None)
        self.assertEqual(est.buckets, {})
        self.assertIsNone(est.rate)

    def test_garbage_state_is_safe(self):
        est = ModelEstimate.from_state("cc/m1", {"buckets": ["nope"], "rate": "x"})
        self.assertEqual(est.buckets, {})
        self.assertIsNone(est.rate)

    def test_state_contains_exactly_the_dataclass_fields(self):
        """加一个字段就必须自动进 state —— 手写清单漏一个键就在静默丢学习状态。"""
        keys = set(ModelEstimate(model="cc/m1").to_state())
        names = {f.name for f in dataclasses.fields(ModelEstimate)} - {"model"}
        self.assertEqual(keys, names)

    def test_every_field_survives_a_round_trip(self):
        est = ModelEstimate(
            model="cc/m1",
            buckets={"943": {"n": 3, "rate": 1.5, "at": 100.0}},
            rate=1.25, rate_prev=1.0, share=0.375, util=0.5, follow=0.25,
            cum=42.0, trial={"ts": 100.0, "pct": 94.3, "kind": "cut"}, rollback=True,
            sellable_pct=94.0, recover_to=94.1, revert_to=94.2,
            raise_ban_until=200.0, ban_until=300.0,
            ph_mean=0.5, ph_var=0.25, ph_sum=1.5, ph_min=-1.0, ph_max=2.0, ph_n=7,
            shift_ts=150.0, updated=160.0, notes={"why": "test"},
        )
        back = ModelEstimate.from_state("cc/m1", est.to_state())
        self.assertEqual(back, est)

    def test_zero_rate_reads_back_as_unknown(self):
        """老口径：Optional[float] 的 0 当作"没有"（不能因为一次 0 就把速率钉死）。"""
        est = ModelEstimate(model="cc/m1", rate=0.0)
        self.assertIsNone(ModelEstimate.from_state("cc/m1", est.to_state()).rate)

    def test_non_dict_buckets_are_dropped(self):
        est = ModelEstimate.from_state("cc/m1", {"buckets": {"a": {"n": 1}, "b": "x"}})
        self.assertEqual(est.buckets, {"a": {"n": 1}})


if __name__ == "__main__":
    unittest.main()
