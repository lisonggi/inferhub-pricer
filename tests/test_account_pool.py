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
                                       metric="remaining", pct=150,
                                       tiers=[{"minLimit": 0, "maxLimit": 20000,
                                               "metric": "used", "pct": 70}],
                                       minRemaining=1234, checkSeconds=1)
        self.assertEqual(conf["target"], 1)
        self.assertEqual(conf["metric"], "remaining")
        self.assertEqual(conf["pct"], 100.0)
        self.assertNotIn("minRemaining", conf)                 # 老的绝对积分阈值不再保存
        self.assertEqual(conf["tiers"][0]["metric"], "used")
        self.assertEqual(conf["tiers"][0]["pct"], 70.0)
        self.assertGreaterEqual(conf["checkSeconds"], 5)
        snap = self.store.snapshot()["upstreams"]["cbcn"]
        self.assertEqual(snap["metric"], "remaining")
        self.assertEqual(snap["pct"], 100.0)
        self.assertEqual(len(snap["tiers"]), 1)
        with self.assertRaises(ValueError):
            self.store.set_upstream("cbcn", metric="both")

    def test_legacy_snapshot_migrates_to_single_metric(self):
        self.path.write_text(
            '{"upstreams":{"cbcn":{"enabled":true,"target":1,"minRemaining":15100,'
            '"maxUsedPct":80,"minRemainingPct":0,'
            '"tiers":[{"minLimit":0,"maxLimit":20000,"maxUsedPct":70,"minRemainingPct":0}]}}}',
            encoding="utf-8")
        conf = self.store.snapshot()["upstreams"]["cbcn"]
        self.assertNotIn("minRemaining", conf)
        self.assertNotIn("maxUsedPct", conf)
        self.assertNotIn("minRemainingPct", conf)
        self.assertEqual((conf["metric"], conf["pct"]), ("used", 80.0))
        self.assertEqual(conf["tiers"][0]["metric"], "used")
        self.assertEqual(conf["tiers"][0]["pct"], 70.0)

    def test_tiers_are_normalized_and_validated(self):
        tiers = normalize_tiers([
            {"minLimit": "0", "maxLimit": 20000, "metric": "used", "pct": 150},
            {"minLimit": 100000, "maxLimit": 0, "metric": "remaining", "pct": 5.5},
        ])
        self.assertEqual(tiers[0]["metric"], "used")
        self.assertEqual(tiers[0]["pct"], 100.0)
        self.assertEqual(tiers[1]["maxLimit"], 0.0)
        self.assertEqual(tiers[1]["metric"], "remaining")
        self.assertEqual(tiers[1]["pct"], 5.5)
        with self.assertRaises(ValueError):
            normalize_tiers([{"minLimit": 20000, "maxLimit": 10000}])
        with self.assertRaises(ValueError):
            normalize_tiers([{"minLimit": 0, "maxLimit": 100, "metric": "both", "pct": 5}])
        with self.assertRaises(ValueError):
            normalize_tiers("not a list")

    def test_thresholds_match_by_account_limit_and_fall_back_to_default(self):
        conf = {
            "metric": "used", "pct": 90.0,
            "tiers": [
                {"minLimit": 0.0, "maxLimit": 20000.0, "metric": "used", "pct": 80.0},
                {"minLimit": 100000.0, "maxLimit": 0.0, "metric": "remaining", "pct": 5.0},
                {"minLimit": 50000.0, "maxLimit": 50000.0, "metric": "used", "pct": 60.0},
            ],
        }
        self.assertEqual(thresholds_for(conf, 15500), ("used", 80.0))     # 小额度账号
        self.assertEqual(thresholds_for(conf, 20000), ("used", 80.0))     # 闭区间
        self.assertEqual(thresholds_for(conf, 500000), ("remaining", 5.0))  # 大额度账号
        self.assertEqual(thresholds_for(conf, 50000), ("used", 60.0))     # 只匹配这个总积分
        self.assertEqual(thresholds_for(conf, 30000), ("used", 90.0))     # 没匹配到用默认
        self.assertEqual(thresholds_for(conf, None), ("used", 90.0))      # 没读数用默认
        self.assertEqual(thresholds_for({"metric": "remaining", "pct": 30}, 1),
                         ("remaining", 30.0))                           # 没配档位用默认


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

    def _enable(self, target=1, metric="used", pct=90, tiers=None):
        self.store.set_upstream("cbcn", enabled=True, target=target,
                                metric=metric, pct=pct,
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
        self._enable(metric="used", pct=0)
        self.hub.accounts_data = [account("new")]
        self.hub.windows_data = {"new": windows(0)}
        self.store.add_tokens("cbcn", "sk-pool1111")
        self.guard.check(force=True, now=self.now)
        self.assertEqual(self.hub.added, 1)

    def test_used_percentage_triggers_refill_using_percent_not_points(self):
        """已用达到百分比就补号：平台点数不准也不影响（这里只给百分比读数）。"""
        self._enable(metric="used", pct=90)
        self.hub.accounts_data = [account("new")]
        self.hub.windows_data = {"new": windows(5000, limit=100000)}     # 已用 95%
        self.store.add_tokens("cbcn", "sk-pool1111")
        out = self.guard.check(force=True, now=self.now)
        self.assertEqual(self.hub.added, 1)
        self.assertIn("95%", out[0]["monitored"][0]["why"])
        self.assertEqual(out[0]["monitored"][0]["metric"], "used")

    def test_remaining_percentage_triggers_refill(self):
        self._enable(metric="remaining", pct=10)
        self.hub.accounts_data = [account("new")]
        self.hub.windows_data = {"new": windows(8000, limit=100000)}     # 剩余 8%
        self.store.add_tokens("cbcn", "sk-pool1111")
        out = self.guard.check(force=True, now=self.now)
        self.assertEqual(self.hub.added, 1)
        self.assertIn("剩余 8%", out[0]["monitored"][0]["why"])

    def test_metric_is_either_or_not_both(self):
        """二选一：选了「已用达到」就不看剩余；选了「剩余降到」就不看已用。"""
        self._enable(metric="used", pct=90)
        self.hub.accounts_data = [account("new")]
        # 已用 80%（没到 90）但剩余 20%：不应因为剩余少而补号
        self.hub.windows_data = {"new": windows(20000, limit=100000)}
        self.store.add_tokens("cbcn", "sk-pool1111")
        self.guard.check(force=True, now=self.now)
        self.assertEqual(getattr(self.hub, "added", 0), 0)

        # 反过来选「剩余降到 10%」：已用 95%（剩余 5%）会补；
        # 但已用 50%（剩余 50%）不补，即使「已用达到」阈值设得很低也不受影响
        self.store.set_upstream("cbcn", metric="remaining", pct=10, checkSeconds=5)
        self.store.put_state("cbcn", [], {}, None)
        self.guard._rows.clear()
        self.hub.windows_data = {"new": windows(80000, limit=100000)}    # 剩余 80%
        self.guard.check(force=True, now=self.now + 20)
        self.assertEqual(getattr(self.hub, "added", 0), 0)

    def test_different_account_limits_use_matching_tier(self):
        """总积分 15500 的账号命中自己的档位 70%；没匹配到的用默认 90%。"""
        tiers = [{"minLimit": 15500, "maxLimit": 15500, "metric": "used", "pct": 70}]
        self._enable(metric="used", pct=90, tiers=tiers)
        self.hub.accounts_data = [account("small"), account("big")]
        self.hub.windows_data = {
            "small": windows(4000, limit=15500),     # 已用 74%：命中 70% 档位 → 补号
        }
        self.store.add_tokens("cbcn", "sk-pool1111")
        out = self.guard.check(force=True, now=self.now)
        self.assertEqual(self.hub.added, 1)
        self.assertEqual(out[0]["monitored"][0]["metric"], "used")
        self.assertEqual(out[0]["monitored"][0]["pct"], 70.0)
        self.assertEqual(out[0]["monitored"][0]["why"], "已用 74.2% ≥ 阈值 70%")

    def test_unmatched_limit_uses_default_threshold(self):
        tiers = [{"minLimit": 0, "maxLimit": 20000, "metric": "used", "pct": 70}]
        self._enable(metric="used", pct=90, tiers=tiers)
        self.hub.accounts_data = [account("big")]
        self.hub.windows_data = {"big": windows(100000, limit=500000)}    # 已用 80% < 默认 90%
        self.store.add_tokens("cbcn", "sk-pool1111")
        out = self.guard.check(force=True, now=self.now)
        self.assertEqual(getattr(self.hub, "added", 0), 0)
        self.assertEqual(out[0]["monitored"][0]["pct"], 90.0)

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

    def test_log_explains_target_shortage_and_actual_tier(self):
        """日志不能只打默认阈值：要说清为什么补（目标缺口 / 哪个号触发）以及命中的档位。"""
        logs = []
        self.log.warn = lambda *a, **k: logs.append(" ".join(str(x) for x in a))
        tiers = [{"minLimit": 15000, "maxLimit": 0, "metric": "used", "pct": 14}]
        self._enable(target=2, metric="used", pct=98, tiers=tiers)
        self.hub.accounts_data = [account("new")]
        self.hub.windows_data = {"new": windows(17000, limit=17550)}   # 已用 3.1%
        self.store.add_tokens("cbcn", "sk-pool1111")
        self.guard.check(force=True, now=self.now)
        self.assertEqual(self.hub.added, 1)
        self.assertIn("健康账号 1 个 < 目标 2", logs[-1])
        self.assertIn("默认阈值 已用达到 98%", logs[-1])
        self.assertIn("总积分 ≥15000 → 已用达到 14%", logs[-1])
        self.assertEqual(self.store.snapshot()["upstreams"]["cbcn"]["tiers"][0]["pct"], 14.0)

    def test_no_token_means_error_not_loop(self):
        self._enable()
        self.hub.accounts_data = []
        out = self.guard.check(force=True, now=self.now)
        self.assertIn("token", out[0]["error"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
