# -*- coding: utf-8 -*-
"""income.advance —— 收入速率的唯一实现。"""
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

    def test_second_reading_reports_the_delta_over_the_elapsed_time(self):
        m = income.advance({}, 7.0, 1000.0)
        m = income.advance(m, 7.06, 1600.0)
        self.assertAlmostEqual(m["delta"], 0.06, places=6)
        self.assertAlmostEqual(m["span"], 600.0, places=3)
        self.assertAlmostEqual(m["perSecond"], 0.06 / 600.0, places=9)

    def test_short_span_keeps_the_previous_rate_and_the_baseline(self):
        """5 秒一刷：间隔太短时不推进起点，否则会拿几秒去除出一个离谱的数。"""
        m = income.advance({}, 7.0, 1000.0)
        m = income.advance(m, 7.06, 1600.0)
        prev_rate = m["perSecond"]
        m2 = income.advance(m, 7.07, 1605.0)          # 只隔 5 秒
        self.assertEqual(m2["perSecond"], prev_rate)
        self.assertEqual(m2["at"], 1600.0, "起点不该被推走")
        # "这一段赚了多少"沿用上一次测到的那个区间（和 span 配对，避免自相矛盾）
        self.assertAlmostEqual(m2["delta"], 0.06, places=6)
        self.assertEqual(m2["total"], 7.07, "累计值仍然要更新（界面要显示最新余额）")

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
