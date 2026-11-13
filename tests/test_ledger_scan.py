# -*- coding: utf-8 -*-
"""成交流水能不能「扫全」—— 这是 4.0.8 修的那个根因，用测试钉死。

背景（线上实测）：一页 100 行只覆盖约 1 分钟，一轮间隔 5 分钟 ≈ 550 行，
而引擎原来固定只翻 3 页（300 行），并且水位在第 1 页就跳到最新 —— 被截掉的那段
**永远不会重扫**。364 次扫描里有 235 次正好报「新增 300 笔」，就是撞上限的签名。

现在三条规则：
1. 按流水 **id** 去重（精确）：翻页时新行会把旧行往下挤，同一行可能被两页各读到一次，
   按时间戳判会重复计数，按 id 判不会。
2. 翻几页由**实际流量密度**决定（第 1 页量一下覆盖多少秒、要追多少秒），不再硬截。
3. 真的追不上时**说出来**（warn），不许假装齐了。
"""
from __future__ import annotations

import sys
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import inferhub_pricer as ih
import inferhub_pricer.engine as ih_engine
from tests.fake_platform import FakeHub


def led_row(rid: int, model: str = "cc/m1", seconds_ago: float = 10.0,
            amount: str = "0.0001", direction: str = "credit") -> dict:
    """一条流水。id 递增，created_at 是"多少秒前"（_ts 只认 ISO / +00 结尾）。"""
    ts = datetime.fromtimestamp(time.time() - seconds_ago, timezone.utc)
    return {"id": str(rid), "direction": direction, "model": model,
            "amount_usdc": amount, "reason": "usage",
            "created_at": ts.isoformat().replace("+00:00", "+00")}


class QuietLog:
    """收集告警的日志替身（真 Log 只往文件/控制台写）。"""

    def __init__(self) -> None:
        self.warns: list[str] = []
        self.infos: list[str] = []

    def warn(self, msg, *a, **kw):
        self.warns.append(str(msg))

    def info(self, msg, *a, **kw):
        self.infos.append(str(msg))

    def err(self, msg, *a, **kw):
        self.warns.append(str(msg))

    def decision(self, *a, **kw):
        pass


class DriftingHub:
    """每翻一页就"又来了 k 条新成交"的假平台：页码窗口会整体下移（真实平台就是这样）。

    用来验证：同一行被两页各读到一次时，靠 id 去重不会重复计数。
    """

    def __init__(self, rows, drift=3) -> None:
        self.calls = 0
        self.rows = list(rows)          # 新 -> 旧
        self.new = []                   # 每翻页时插到最前面的"新成交"
        self.drift = drift

    def ledger(self, page=1, page_size=100):
        self.calls += 1
        if self.calls > 1:
            for _ in range(self.drift):
                self.new.append(led_row(10_000_000 + self.calls * 100 + len(self.new),
                                        seconds_ago=1.0))
        rows = self.new[::-1] + self.rows          # 新成交在最前
        size = int(page_size)
        start = max(0, (int(page) - 1) * size)
        return {"rows": rows[start:start + size], "page": int(page), "pageSize": size,
                "hasMore": len(rows) > start + size}


def engine(hub, log=None) -> ih.Engine:
    return ih.Engine(hub, {"dry_run": True, "cooldown_seconds_per_model": 0},
                     {}, log or QuietLog())


class TestLedgerScanCoversEverything(unittest.TestCase):
    def test_drift_does_not_double_count(self):
        """翻页漂移导致的重复读，按 id 去重后每条流水恰好记一次（不多不少）。"""
        rows = [led_row(1000 - i, seconds_ago=5.0 + i) for i in range(250)]
        hub = DriftingHub(rows, drift=5)
        eng = engine(hub)
        eng._refresh_sales()
        hub.drift = 0                       # 关掉漂移：只剩"之前被挤到前面的那几条"还没算
        eng._refresh_sales()
        # 把两次扫描期间出现过的所有流水 id 收齐，逐个比对笔数
        distinct = {int(r["id"]) for r in hub.rows} | {int(r["id"]) for r in hub.new}
        counted = ih.Store(eng.state).ledger().counts["cc/m1"]
        self.assertEqual(counted, len(distinct), "每条流水应当恰好记一次（重复读不能重复计数）")

    def test_pages_deeper_than_the_old_fixed_cap(self):
        """流量密集时不能硬截在 300 行：该翻几页翻几页，一直翻到以前算过的边界。"""
        # 600 笔，覆盖约 10 分钟；首轮没有水位 -> 应该一直翻到没有更多
        rows = [led_row(100_000 - i, seconds_ago=2.0 + i) for i in range(600)]
        hub = FakeHub(ledger=rows)
        eng = engine(hub)
        out = eng._refresh_sales()
        self.assertEqual(out["count_by_model"]["cc/m1"], 600, "600 笔必须一笔不漏")
        self.assertGreater(hub.calls, 3, "超过老上限 3 页，说明不再硬截")

    def test_dense_traffic_catches_up_in_one_round(self):
        """两轮之间攒了 550 笔（5 分钟 × 110 笔/分钟）：一轮之内要全部追上。"""
        # 历史 900 笔；最新的一笔在 300 秒前 —— 相当于"上一轮是 5 分钟前跑的"
        rows = [led_row(200_000 - i, seconds_ago=300.0 + i * 0.5) for i in range(900)]
        hub = FakeHub(ledger=rows)
        log = QuietLog()
        eng = engine(hub, log)

        first = eng._refresh_sales()          # 首轮：把历史都吃进来
        self.assertEqual(first["count_by_model"]["cc/m1"], 900)

        # 这 5 分钟里又来了 550 笔：k=0 最旧（299 秒前，id 最小），k=549 最新（0 秒前，id 最大）
        fresh = [led_row(300_000 + k, seconds_ago=299.0 * (1 - k / 549.0)) for k in range(550)]
        fresh.sort(key=lambda r: int(r["id"]), reverse=True)      # 平台给的是 新 -> 旧
        hub.ledger_rows = fresh + hub.ledger_rows

        second = eng._refresh_sales()
        self.assertEqual(second["new_by_model"]["cc/m1"], 550, "这 550 笔必须全部记上")
        self.assertEqual(log.warns, [], "追上了就不该报警")

    def test_says_out_loud_when_it_cannot_catch_up(self):
        """真的追不上（超过上限）时必须告警，不许假装齐了。"""
        rows = [led_row(400_000 - i, seconds_ago=1.0 + i * 0.5) for i in range(5000)]
        hub = FakeHub(ledger=rows)
        log = QuietLog()
        engine(hub, log)._refresh_sales()
        self.assertTrue(any("未追上" in w for w in log.warns), log.warns)
        self.assertGreaterEqual(hub.calls, ih_engine.LEDGER_MAX_PAGES)

    def test_amounts_accumulate_per_model(self):
        """收入按模型累加；退款/debit 记成负数。"""
        rows = [
            led_row(1, "cc/a", 30.0, amount="0.010000"),
            led_row(2, "cc/a", 20.0, amount="0.005000"),
            led_row(3, "cc/b", 15.0, amount="0.002500"),
            led_row(4, "cc/a", 10.0, amount="0.001000", direction="debit"),
        ]
        hub = FakeHub(ledger=rows)
        out = engine(hub)._refresh_sales()
        self.assertAlmostEqual(out["amount_by_model"]["cc/a"], 0.014, places=6)
        self.assertAlmostEqual(out["amount_by_model"]["cc/b"], 0.0025, places=6)

    def test_old_state_without_ids_still_dedups_by_time(self):
        """老状态文件没有 id 水位：仍按时间戳判重，不会把历史重新算一遍。"""
        rows = [led_row(1, seconds_ago=30.0), led_row(2, seconds_ago=20.0)]
        hub = FakeHub(ledger=rows)
        eng = engine(hub)
        eng._refresh_sales()
        # 抹掉 id 水位，只留时间戳（模拟从 4.0.7 升上来）
        led = ih.Store(eng.state).ledger()
        led.last_id = 0
        ih.Store(eng.state).put_ledger(led)
        again = eng._refresh_sales()
        self.assertEqual(again["new_by_model"], {}, "老状态不能把已算过的流水再算一遍")


if __name__ == "__main__":
    unittest.main(verbosity=2)
