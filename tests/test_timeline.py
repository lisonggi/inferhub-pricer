# -*- coding: utf-8 -*-
"""决策日志 -> 时间线：增量读、轮转、分桶、聚合。

这块的判据只有一条：**读出来的数必须和日志里写的一致**（不补零、不插值、不重复计）。
"""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from inferhub_pricer import timeline as tl


def iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def decision(ts: float, model: str, *, farm=10, my_price=0.028, my_pct=82.0,
             floor=0.027, official=0.22, sellers=200, rate=1.5) -> str:
    return json.dumps({
        "ts": iso(ts), "level": "decision", "model": model, "action": "hold",
        "farm_sales": farm, "sales_rate": rate, "my_price": my_price,
        "my_pct_off": my_pct, "floor": floor, "official": official,
        "sellers": sellers,
    }, ensure_ascii=False)


class TimelineTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="ih_tl_"))
        self.log = self.tmp / "pricing.log.jsonl"
        self.bak = self.tmp / "pricing.log.jsonl.1"
        self.now = 1_800_000_000.0
        self.t = tl.Timeline([self.log], clock=lambda: self.now)

    def tearDown(self):
        import shutil
        shutil.rmtree(self.tmp, ignore_errors=True)

    def write(self, lines, path=None, mode="a"):
        p = path or self.log
        with p.open(mode, encoding="utf-8") as fh:
            for line in lines:
                fh.write(line + "\n")

    # -- 解析 --------------------------------------------------------------
    def test_only_decision_lines_with_a_good_timestamp_count(self):
        self.write([
            json.dumps({"ts": iso(self.now - 60), "level": "info", "msg": "hi"}),
            decision(self.now - 50, "cbcn/a"),
            json.dumps({"ts": "not-a-time", "level": "decision", "model": "cbcn/a"}),
        ])
        self.assertEqual(self.t.poll(), 1)
        self.assertEqual(list(self.t.points), ["cbcn/a"])

    def test_floor_price_is_converted_to_the_same_scale_as_my_discount(self):
        """floor=0.027 / official=0.22 -> 最便宜档折扣 87.73%，和我 82% 同一把尺子。"""
        p = tl.point_of(json.loads(decision(self.now, "cbcn/a")))
        self.assertIsNotNone(p)
        self.assertAlmostEqual(p[6], 87.73, places=2)

    def test_a_pending_set_uses_the_price_it_is_writing(self):
        """还没上架的模型，平台读数是 50% 的默认值；画图要用这一拍写下去的价。"""
        row = json.loads(decision(self.now, "cbcn/a", my_pct=50.0, my_price=0.11))
        row.update({"action": "set", "target_pct_off": 82.0, "target_price": 0.0396})
        p = tl.point_of(row)
        self.assertEqual(p[3], 0.0396)
        self.assertEqual(p[5], 82.0)

    def test_a_blocked_write_keeps_the_old_price(self):
        row = json.loads(decision(self.now, "cbcn/a", my_pct=50.0, my_price=0.11))
        row.update({"action": "set", "target_pct_off": 82.0, "target_price": 0.0396,
                    "safety_blocked": "absurd"})
        p = tl.point_of(row)
        self.assertEqual(p[3], 0.11)
        self.assertEqual(p[5], 50.0)

    # -- 增量 --------------------------------------------------------------
    def test_poll_only_reads_the_new_tail(self):
        self.write([decision(self.now - 120, "cbcn/a", farm=1)])
        self.assertEqual(self.t.poll(), 1)
        self.write([decision(self.now - 60, "cbcn/a", farm=2)])
        self.assertEqual(self.t.poll(), 1)
        self.assertEqual([p[1] for p in self.t.points["cbcn/a"]], [1, 2])

    def test_a_half_written_line_waits_for_its_newline(self):
        self.write([decision(self.now - 30, "cbcn/a")])
        with self.log.open("a", encoding="utf-8") as fh:
            fh.write(decision(self.now, "cbcn/a")[:40])       # 没写完
        self.assertEqual(self.t.poll(), 1)
        with self.log.open("a", encoding="utf-8") as fh:
            fh.write(decision(self.now, "cbcn/a")[40:] + "\n")
        self.assertEqual(self.t.poll(), 1)
        self.assertEqual(len(self.t.points["cbcn/a"]), 2)

    def test_rotation_rereads_both_files_without_duplicates(self):
        self.write([decision(self.now - 300, "cbcn/a", farm=5),
                    decision(self.now - 240, "cbcn/a", farm=6)])
        self.t.poll()
        # 轮转：当前 -> .1；新当前只放一条
        import os
        os.replace(self.log, self.bak)
        self.write([decision(self.now - 60, "cbcn/a", farm=9)])
        self.t.files = [self.bak, self.log]
        self.assertEqual(self.t.poll(), 3)
        self.assertEqual([p[1] for p in self.t.points["cbcn/a"]], [5, 6, 9])

    # -- 查询 --------------------------------------------------------------
    def test_series_takes_the_last_point_in_each_bucket(self):
        for i in range(3):
            self.write([decision(self.now - 600 + i * 60, "cbcn/a", farm=10 + i,
                                 my_pct=82.0 + i, floor=0.027)])
        self.t.poll()
        rows = self.t.series("cbcn/a", 1, buckets=60)       # 1 小时 / 60 桶 = 1 分钟一桶
        self.assertEqual(len(rows), 3)
        self.assertEqual(rows[-1]["n"], 12)
        self.assertEqual(rows[-1]["myPct"], 84.0)
        self.assertEqual(rows[-1]["gapPp"], -3.73)          # 我比最便宜档贵 3.7pp

    def test_series_window_drops_the_old_points(self):
        self.write([decision(self.now - 7200, "cbcn/a", farm=1),
                    decision(self.now - 60, "cbcn/a", farm=2)])
        self.t.poll()
        self.assertEqual(len(self.t.series("cbcn/a", 1)), 1)

    def test_aggregate_sums_each_model_latest_reading(self):
        self.write([decision(self.now - 120, "cbcn/a", farm=10, sellers=100),
                    decision(self.now - 120, "cbcn/b", farm=5, sellers=50),
                    decision(self.now - 60, "cbcn/a", farm=20, sellers=110)])
        self.t.poll()
        rows = self.t.aggregate(1, buckets=10)
        self.assertEqual(rows[-1]["n"], 25)                 # a=20 + b=5
        self.assertEqual(rows[-1]["sellers"], 160)

    def test_stale_models_drop_out_of_the_aggregate(self):
        self.write([decision(self.now - 7 * 3600, "cbcn/old", farm=99),
                    decision(self.now - 60, "cbcn/a", farm=4)])
        self.t.poll()
        rows = self.t.aggregate(8, buckets=10)
        self.assertEqual(rows[-1]["n"], 4)                  # 7 小时前的 99 笔不算「现在」

    def test_old_points_are_pruned(self):
        self.write([decision(self.now - 30 * 3600, "cbcn/a", farm=1)])
        self.now += 0                                   # 同一时刻：点太旧，连读都不读
        self.assertEqual(self.t.poll(), 0)
        self.assertEqual(self.t.points, {})

    def test_models_lists_the_busiest_first(self):
        self.write([decision(self.now - 60, "cbcn/a", farm=3),
                    decision(self.now - 60, "cbcn/b", farm=30)])
        self.t.poll()
        self.assertEqual([m["model"] for m in self.t.models()], ["cbcn/b", "cbcn/a"])
        self.assertEqual(int(self.t.coverage["to"]), int(self.now - 60))


if __name__ == "__main__":
    unittest.main()
