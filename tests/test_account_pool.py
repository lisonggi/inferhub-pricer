# -*- coding: utf-8 -*-
"""备用账号池：只监控少量号、低额度补号、只加不停、token 不入库。"""
from __future__ import annotations

import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from inferhub_pricer.account_pool import (
    AccountPoolGuard,
    AccountPoolStore,
    normalize_tiers,
    thresholds_for,
)
from inferhub_pricer.log import Log
from tests.fake_platform import FakeHub


def account(pid, slug="cbcn", **kw):
    row = {"id": pid, "displayName": pid, "upstreamSlug": slug, "enabled": True,
           "apiKeyCheckStatus": "ok"}
    row.update(kw)
    return row


def windows(remaining, limit=100000):
    limit = max(limit, remaining)        # 剩余不能超过总额度，否则会被夹成 limit
    return [{"windowKind": "monthly", "limitTokens": limit,
             "usedTokens": max(0, limit - remaining)}]


class TestStore(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "account_pool.json"
        self.store = AccountPoolStore(self.path)

    def tearDown(self):
        self.tmp.cleanup()

    def test_tokens_are_saved_masked_and_deduplicated(self):
        out = self.store.add_tokens("cbcn", "sk-aaaa1111\nsk-bbbb2222\nsk-aaaa1111\n")
        self.assertEqual(out["added"], 2)              # 同一次粘贴里的重复先去掉
        again = self.store.add_tokens("cbcn", "sk-aaaa1111")
        self.assertEqual((again["added"], again["duplicates"]), (0, 1))
        snap = self.store.snapshot()
        self.assertEqual(len(snap["tokens"]), 2)
        self.assertNotIn("sk-aaaa1111", str(snap))          # 接口只给掩码
        self.assertTrue(all("…" in t["hint"] for t in snap["tokens"]))
        # 文件里必须有原始 token（否则补号时没法用），但不在 API 快照里
        raw = self.path.read_text(encoding="utf-8")
        self.assertIn("sk-aaaa1111", raw)

    def test_upstream_config_clamps(self):
        conf = self.store.set_upstream("cbcn", enabled=True, target=1,
                                       maxUsedPct=150, minRemainingPct=-5,
                                       tiers=[{"minLimit": 0, "maxLimit": 20000,
                                               "maxUsedPct": 70, "minRemainingPct": 15}],
                                       minRemaining=1234, checkSeconds=1)
        self.assertEqual(conf["target"], 1)
        self.assertEqual(conf["maxUsedPct"], 100.0)
        self.assertEqual(conf["minRemainingPct"], 0.0)
        self.assertNotIn("minRemaining", conf)                 # 老的绝对积分阈值不再保存
        self.assertEqual(conf["tiers"][0]["maxUsedPct"], 70.0)
        self.assertGreaterEqual(conf["checkSeconds"], 5)
        snap = self.store.snapshot()["upstreams"]["cbcn"]
        self.assertEqual(snap["maxUsedPct"], 100.0)
        self.assertEqual(snap["minRemainingPct"], 0.0)
        self.assertEqual(len(snap["tiers"]), 1)

    def test_legacy_snapshot_strips_absolute_threshold(self):
        self.path.write_text(
            '{"upstreams":{"cbcn":{"enabled":true,"target":1,"minRemaining":15100}}}',
            encoding="utf-8")
        conf = self.store.snapshot()["upstreams"]["cbcn"]
        self.assertNotIn("minRemaining", conf)
        self.assertEqual((conf["maxUsedPct"], conf["minRemainingPct"]), (0.0, 0.0))
        self.assertEqual(conf["tiers"], [])

    def test_tiers_are_normalized_and_validated(self):
        tiers = normalize_tiers([
            {"minLimit": "0", "maxLimit": 20000, "maxUsedPct": 150, "minRemainingPct": -1},
            {"minLimit": 100000, "maxLimit": 0, "maxUsedPct": 95.5, "minRemainingPct": 5},
        ])
        self.assertEqual(tiers[0]["maxUsedPct"], 100.0)
        self.assertEqual(tiers[0]["minRemainingPct"], 0.0)
        self.assertEqual(tiers[1]["maxLimit"], 0.0)
        self.assertEqual(tiers[1]["maxUsedPct"], 95.5)
        with self.assertRaises(ValueError):
            normalize_tiers([{"minLimit": 20000, "maxLimit": 10000}])
        with self.assertRaises(ValueError):
            normalize_tiers("not a list")

    def test_thresholds_match_by_account_limit_and_fall_back_to_default(self):
        conf = {
            "maxUsedPct": 90.0, "minRemainingPct": 10.0,
            "tiers": [
                {"minLimit": 0.0, "maxLimit": 20000.0, "maxUsedPct": 80.0, "minRemainingPct": 20.0},
                {"minLimit": 100000.0, "maxLimit": 0.0, "maxUsedPct": 95.0, "minRemainingPct": 5.0},
            ],
        }
        self.assertEqual(thresholds_for(conf, 15500), (80.0, 20.0))     # 小额度账号
        self.assertEqual(thresholds_for(conf, 20000), (80.0, 20.0))     # 闭区间
        self.assertEqual(thresholds_for(conf, 500000), (95.0, 5.0))     # 大额度账号
        self.assertEqual(thresholds_for(conf, 50000), (90.0, 10.0))     # 没匹配到用默认
        self.assertEqual(thresholds_for(conf, None), (90.0, 10.0))      # 没读数用默认
        self.assertEqual(thresholds_for({"maxUsedPct": 70, "minRemainingPct": 30}, 1),
                         (70.0, 30.0))                               # 没配档位用默认


class TestGuard(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = AccountPoolStore(Path(self.tmp.name) / "account_pool.json")
        self.hub = FakeHub()
        self.now = 1_700_000_000.0
        self.log = Log(None, verbose=False)
        self.log.warn = lambda *a, **k: None
        self.guard = AccountPoolGuard(self.store, lambda: self.hub,
                                      lambda: {"dry_run": False}, self.log)

    def tearDown(self):
        self.tmp.cleanup()

    def _enable(self, target=1, max_used=90, min_rem=0, tiers=None):
        self.store.set_upstream("cbcn", enabled=True, target=target,
                                maxUsedPct=max_used, minRemainingPct=min_rem,
                                tiers=tiers or [], checkSeconds=5)

    def test_monitors_existing_accounts_first_and_does_not_add_when_healthy(self):
        self._enable()
        self.hub.accounts_data = [account("new"), account("old")]
        self.hub.windows_data = {"new": windows(500000), "old": windows(500000)}
        self.store.add_tokens("cbcn", "sk-pool1111")
        out = self.guard.check(force=True, now=self.now)
        self.assertEqual(out[0]["healthy"], 1)
        self.assertEqual(getattr(self.hub, "added", 0), 0)
        self.assertEqual(len(self.store.snapshot()["tokens"]), 1)      # token 没动

    def test_low_credit_adds_one_new_account_and_keeps_old(self):
        self._enable()
        self.hub.accounts_data = [account("new"), account("old")]
        self.hub.windows_data = {"new": windows(1000)}                 # 低于阈值
        self.store.add_tokens("cbcn", "sk-pool1111")
        out = self.guard.check(force=True, now=self.now)
        self.assertEqual(out[0]["healthy"], 1)
        self.assertEqual(self.hub.added, 1)
        self.assertEqual(len(self.hub.accounts_data), 3)               # 只加不停
        self.assertEqual(len(self.store.snapshot()["tokens"]), 0)
        self.assertIn("acc-2", self.store.monitored("cbcn"))
        self.assertNotIn("new", self.store.monitored("cbcn"))          # 低额度号移出监控

    def test_transient_add_failure_keeps_the_token_for_next_round(self):
        """网络/429 这类失败不能把备用 token 吃掉（只有平台明确说 key 不行才删）。"""
        self._enable()
        self.hub.accounts_data = []
        self.store.add_tokens("cbcn", "sk-pool1111")
        def boom(slug, keys, label=""):
            raise RuntimeError("429 too many requests")
        self.hub.add_providers = boom
        out = self.guard.check(force=True, now=self.now)
        self.assertIn("已保留", out[0]["error"])
        self.assertEqual(len(self.store.snapshot()["tokens"]), 1)

    def test_new_account_is_not_refilled_twice_before_it_shows_up(self):
        """刚补的号平台还没出现在列表里时，不能被当成"又不健康"再补一个。"""
        self._enable()
        self.hub.accounts_data = [account("new")]
        self.hub.windows_data = {"new": windows(1000)}
        self.store.add_tokens("cbcn", "sk-pool1111\nsk-pool2222")
        self.guard.check(force=True, now=self.now)
        self.assertEqual(self.hub.added, 1)
        # 同一个 cached rows / 新号还没出现在 accounts_data 的窗口里
        self.guard.check(force=True, now=self.now + 10)
        self.assertEqual(self.hub.added, 1, "新号的乐观窗口内不能再补第二个")
        self.assertEqual(len(self.store.snapshot()["tokens"]), 1)

    def test_zero_threshold_still_refills_a_drained_account(self):
        """阈值 0 不是“永不补”：剩余 0 的号必须换掉，否则平台不派单、挂单价消失。"""
        self._enable(max_used=0, min_rem=0)
        self.hub.accounts_data = [account("new")]
        self.hub.windows_data = {"new": windows(0)}
        self.store.add_tokens("cbcn", "sk-pool1111")
        self.guard.check(force=True, now=self.now)
        self.assertEqual(self.hub.added, 1)

    def test_used_percentage_triggers_refill_using_percent_not_points(self):
        """已用达到百分比就补号：平台点数不准也不影响（这里只给百分比读数）。"""
        self._enable(max_used=90, min_rem=0)
        self.hub.accounts_data = [account("new")]
        self.hub.windows_data = {"new": windows(5000, limit=100000)}     # 已用 95%
        self.store.add_tokens("cbcn", "sk-pool1111")
        out = self.guard.check(force=True, now=self.now)
        self.assertEqual(self.hub.added, 1)
        self.assertIn("95%", out[0]["monitored"][0]["why"])

    def test_remaining_percentage_triggers_refill(self):
        self._enable(max_used=0, min_rem=10)
        self.hub.accounts_data = [account("new")]
        self.hub.windows_data = {"new": windows(8000, limit=100000)}     # 剩余 8%
        self.store.add_tokens("cbcn", "sk-pool1111")
        self.guard.check(force=True, now=self.now)
        self.assertEqual(self.hub.added, 1)

    def test_healthy_percentage_does_not_refill(self):
        self._enable(max_used=90, min_rem=10)
        self.hub.accounts_data = [account("new")]
        self.hub.windows_data = {"new": windows(20000, limit=100000)}    # 已用 80% / 剩 20%
        self.store.add_tokens("cbcn", "sk-pool1111")
        self.guard.check(force=True, now=self.now)
        self.assertEqual(getattr(self.hub, "added", 0), 0)

    def test_different_account_limits_use_matching_tier(self):
        """小额度账号用档位 70%，没匹配到档位的大额度账号用默认 90%。"""
        tiers = [{"minLimit": 0, "maxLimit": 20000, "maxUsedPct": 70, "minRemainingPct": 0}]
        self._enable(max_used=90, min_rem=0, tiers=tiers)
        self.hub.accounts_data = [account("small"), account("big")]
        self.hub.windows_data = {
            "small": windows(4000, limit=15500),     # 已用 74%：命中 70% 档位 → 补号
        }
        self.store.add_tokens("cbcn", "sk-pool1111")
        out = self.guard.check(force=True, now=self.now)
        self.assertEqual(self.hub.added, 1)
        self.assertEqual(out[0]["monitored"][0]["maxUsedPct"], 70.0)
        self.assertEqual(out[0]["monitored"][0]["why"], "已用 74.2% ≥ 阈值 70%")

    def test_unmatched_limit_uses_default_threshold(self):
        tiers = [{"minLimit": 0, "maxLimit": 20000, "maxUsedPct": 70, "minRemainingPct": 0}]
        self._enable(max_used=90, min_rem=0, tiers=tiers)
        self.hub.accounts_data = [account("big")]
        self.hub.windows_data = {"big": windows(100000, limit=500000)}    # 已用 80% < 默认 90%
        self.store.add_tokens("cbcn", "sk-pool1111")
        out = self.guard.check(force=True, now=self.now)
        self.assertEqual(getattr(self.hub, "added", 0), 0)
        self.assertEqual(out[0]["monitored"][0]["maxUsedPct"], 90.0)

    def test_dry_run_never_adds_and_keeps_the_token(self):
        self._enable()
        self.guard = AccountPoolGuard(self.store, lambda: self.hub,
                                      lambda: {"dry_run": True}, self.log)
        self.hub.accounts_data = [account("new")]
        self.hub.windows_data = {"new": windows(1000)}
        self.store.add_tokens("cbcn", "sk-pool1111")
        out = self.guard.check(force=True, now=self.now)
        self.assertEqual(getattr(self.hub, "added", 0), 0)
        self.assertEqual(len(self.store.snapshot()["tokens"]), 1)
        self.assertIn("演练", out[0]["error"])

    def test_only_monitored_ids_are_queried(self):
        """频繁检测不能变成全账号扫描：只看监控里的号。"""
        self._enable(target=1)
        self.hub.accounts_data = [account("new"), account("other1"), account("other2")]
        self.hub.windows_data = {"new": windows(500000)}
        seen = {}
        original = self.hub.usage_windows
        def spy(ids, chunk=100):
            seen["ids"] = list(ids)
            return original(ids, chunk)
        self.hub.usage_windows = spy
        self.guard.check(force=True, now=self.now)
        self.assertEqual(seen["ids"], ["new"])

    def test_no_token_means_error_not_loop(self):
        self._enable()
        self.hub.accounts_data = []
        out = self.guard.check(force=True, now=self.now)
        self.assertIn("token", out[0]["error"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
