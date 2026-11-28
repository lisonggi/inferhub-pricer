# -*- coding: utf-8 -*-
"""income.advance —— 收入速率的唯一实现（滑动窗口）。"""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from inferhub_pricer import income


class TestIncomeAdvance(unittest.TestCase):
    def test_first_reading_only_records_the_baseline(self):
        m = income.advance({}, 7.0, 1000.0)
        self.assertEqual(m["total"], 7.0)
        self.assertEqual(m["usd"], 7.0)
        self.assertEqual(m["at"], 1000.0)
        self.assertIsNone(m["perSecond"])
        self.assertIsNone(m["delta"])
        self.assertEqual(m["span"], 0.0)
        self.assertEqual(m["samples"], [[1000.0, 7.0]])

    def test_second_reading_reports_the_delta_over_the_elapsed_time(self):
        m = income.advance({}, 7.0, 1000.0)
        m = income.advance(m, 7.06, 1600.0)
        self.assertAlmostEqual(m["delta"], 0.06, places=6)
        self.assertAlmostEqual(m["span"], 600.0, places=3)
        self.assertAlmostEqual(m["perSecond"], 0.06 / 600.0, places=9)

    def test_every_read_recomputes_over_the_window(self):
        """滑动窗口：窗口够长之后，**每次读数都重算**（点了「刷新收入」必须有反应）。

        以前是"间隔 < 30 秒就沿用上一次的数"，于是十有八九点了刷新速率不动；
        现在窗口起点还是 1000，但 1605 这次读到的余额会把速率重算一遍。
        """
        m = income.advance({}, 7.0, 1000.0)
        m = income.advance(m, 7.06, 1060.0)
        prev = m["perSecond"]
        m2 = income.advance(m, 7.07, 1065.0)          # 只隔 5 秒
        self.assertEqual(m2["at"], 1000.0, "窗口起点不该被推走")
        self.assertAlmostEqual(m2["span"], 65.0, places=3)
        self.assertAlmostEqual(m2["perSecond"], 0.07 / 65.0, places=9)
        self.assertNotEqual(m2["perSecond"], prev, "每次读数都要重算，不能沿用旧值")
        self.assertAlmostEqual(m2["delta"], 0.07, places=6)
        self.assertEqual(m2["total"], 7.07, "累计值仍然要更新（界面要显示最新余额）")

    def test_short_window_keeps_the_previous_rate(self):
        """刚启动（窗口还没到 30 秒）不算速率，别拿几秒去除。"""
        m = income.advance({}, 7.0, 1000.0)
        m2 = income.advance(m, 7.001, 1010.0)         # 只过了 10 秒
        self.assertIsNone(m2["perSecond"])
        self.assertIsNone(m2["delta"])
        self.assertEqual(m2["total"], 7.001)

    def test_old_samples_leave_the_window(self):
        """超过窗口的读数要丢掉：否则"最近 5 分钟"会越来越像"开服以来"。"""
        m = income.advance({}, 7.0, 1000.0)
        m = income.advance(m, 7.1, 1100.0)
        m = income.advance(m, 7.5, 1400.0)            # 距 1000 已 400 秒 > 300 秒窗口
        self.assertEqual(m["at"], 1100.0)
        self.assertAlmostEqual(m["span"], 300.0, places=3)
        self.assertAlmostEqual(m["perSecond"], 0.4 / 300.0, places=9)

    def test_samples_are_bounded(self):
        m = {}
        for i in range(income.KEEP + 40):
            m = income.advance(m, 7.0 + i * 0.001, 1000.0 + i * 0.5)
        self.assertLessEqual(len(m["samples"]), income.KEEP)

    def test_old_mark_without_samples_still_works(self):
        """升级前存下来的 mark 只有 at/usd（没有序列）—— 不能把速率清零。"""
        old = {"total": 7.06, "usd": 7.0, "at": 1000.0, "source": "balance",
               "span": 600.0, "perSecond": 0.0001, "delta": 0.06}
        m = income.advance(old, 7.08, 1200.0)
        self.assertAlmostEqual(m["span"], 200.0, places=3)
        self.assertAlmostEqual(m["perSecond"], 0.08 / 200.0, places=9)

    def test_switching_source_does_not_subtract(self):
        """余额口径和流水累加口径不能相减（会得出一个假的巨量收入）。"""
        m = income.advance({}, 7.0, 1000.0, source="balance")
        m2 = income.advance(m, 0.5, 1600.0, source="ledger")
        self.assertIsNone(m2["perSecond"])
        self.assertEqual(m2["source"], "ledger")
        self.assertEqual(m2["at"], 1600.0)

    def test_missing_total_keeps_the_mark(self):
        m = income.advance({}, 7.0, 1000.0)
        self.assertEqual(income.advance(m, None, 1600.0), m)

    def test_fields_are_what_the_ui_shows(self):
        m = income.advance(income.advance({}, 7.0, 1000.0), 7.06, 1600.0)
        f = income.fields(m)
        self.assertEqual(set(f), {"perSecond", "usd", "total", "span", "at", "source"})
        self.assertAlmostEqual(f["usd"], 0.06, places=6)
        self.assertEqual(f["total"], 7.06)


if __name__ == "__main__":
    unittest.main(verbosity=2)
