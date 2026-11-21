# -*- coding: utf-8 -*-
"""估计层测试：在线统计量必须"少样本不乱动"。

这一层只解释行情（成交多快 / 份额 / 产能 / 机制变化），**不决定价格**：
价格意图只有一个来源 —— 用户选的档位（见 control.decide）。
"""
from __future__ import annotations

import dataclasses
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from inferhub_pricer.estimate import ModelEstimate, update            # noqa: E402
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
        """补拉流水时一次收到几百笔，不能把速率顶成几百/分钟。"""
        f = make_facts(my_pct=80.0)
        est = update(None, f, 0, now=T0)
        # 本轮"新增"300 笔，但 30 分钟窗口里其实一共 300 笔 -> 10 笔/分钟
        est = update(est, f, 300, window_sales=300, window=1800.0, now=T0 + 600)
        self.assertAlmostEqual(est.rate, 10.0, places=6)

    def test_ewma_weights_recent_more(self):
        f = make_facts(my_pct=80.0)
        est = update(None, f, 0, now=T0)
        est = update(est, f, 6, now=T0 + 600)          # 0.6/min
        est = update(est, f, 60, now=T0 + 1200)        # 接下来 10 分钟 60 笔 -> 6/min
        self.assertGreater(est.rate, 0.6)
        self.assertLess(est.rate, 6.0)                 # 但不会一步跳到 6

    def test_per_price_buckets(self):
        """不同价位的成交速率分开记（这是"价格-需求"曲线的最小单位）。"""
        f80 = make_facts(my_pct=80.0)
        f90 = make_facts(my_pct=90.0)
        est = update(None, f80, 0, now=T0)
        est = update(est, f80, 6, now=T0 + 600)        # 80% 处 0.6/min
        est = update(est, f90, 30, now=T0 + 1200)      # 90% 处 3/min
        self.assertAlmostEqual(est.rate_at(80.0), 0.6, places=6)
        self.assertGreater(est.rate_at(90.0), 2.0)     # 便宜了卖得更快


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
        again = ModelEstimate.from_state("cc/m1", est.to_state())
        self.assertEqual(again.model, "cc/m1")
        self.assertAlmostEqual(again.rate, est.rate, places=9)
        self.assertAlmostEqual(again.share, est.share, places=9)
        self.assertEqual(again.samples_at(80.0), est.samples_at(80.0))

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
            rate=1.25, rate_prev=1.0, share=0.375, util=0.5, cum=42.0,
            ph_mean=0.5, ph_var=0.25, ph_sum=1.5, ph_min=-1.0, ph_max=2.0, ph_n=7,
            shift_ts=150.0, updated=160.0, notes={"why": "test"},
        )
        back = ModelEstimate.from_state("cc/m1", est.to_state())
        self.assertEqual(back, est)

    def test_old_state_keys_are_dropped(self):
        """老版本的 trial / recover_to / revert_to 读的时候直接忽略（不再有这条链路）。"""
        old = {"rate": 1.0, "trial": {"p0": 1, "p1": 2}, "rollback": True,
               "sellable_pct": 94.0, "recover_to": 94.0, "revert_to": 95.0,
               "ban_until": 1e12, "raise_ban_until": 1e12, "follow": 0.5}
        est = ModelEstimate.from_state("cc/m1", old)
        self.assertAlmostEqual(est.rate, 1.0, places=6)
        for name in ("trial", "rollback", "sellable_pct", "recover_to", "revert_to",
                     "ban_until", "raise_ban_until", "follow"):
            self.assertFalse(hasattr(est, name), f"{name} 应该已经删掉了")

    def test_zero_rate_reads_back_as_unknown(self):
        """老口径：Optional[float] 的 0 当作"没有"（不能因为一次 0 就把速率钉死）。"""
        est = ModelEstimate(model="cc/m1", rate=0.0)
        self.assertIsNone(ModelEstimate.from_state("cc/m1", est.to_state()).rate)

    def test_non_dict_buckets_are_dropped(self):
        est = ModelEstimate.from_state("cc/m1", {"buckets": {"a": {"n": 1}, "b": "x"}})
        self.assertEqual(est.buckets, {"a": {"n": 1}})


if __name__ == "__main__":
    unittest.main()
