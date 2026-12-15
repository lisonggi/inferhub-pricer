# -*- coding: utf-8 -*-
"""备用账号池：只监控少量号、低额度补号、只加不停、token 不入库。"""
from __future__ import annotations

import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from inferhub_pricer.account_pool import AccountPoolGuard, AccountPoolStore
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
                                       minRemaining=1234, checkSeconds=1)
        self.assertEqual(conf["target"], 1)
        self.assertEqual(conf["minRemaining"], 1234.0)
        self.assertGreaterEqual(conf["checkSeconds"], 5)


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

    def _enable(self, target=1, threshold=100000):
        self.store.set_upstream("cbcn", enabled=True, target=target,
                                minRemaining=threshold, checkSeconds=5)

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
        self.store.set_upstream("cbcn", enabled=True, target=1,
                                minRemaining=0, checkSeconds=5)
        self.hub.accounts_data = [account("new")]
        self.hub.windows_data = {"new": windows(0)}
        self.store.add_tokens("cbcn", "sk-pool1111")
        self.guard.check(force=True, now=self.now)
        self.assertEqual(self.hub.added, 1)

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
