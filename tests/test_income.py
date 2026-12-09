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

    def test_a_withdrawal_is_not_negative_income(self):
        """提现：累计余额变小了 —— 不能算成"负收入"（线上报过：收入变成负数）。"""
        m = income.advance({}, 100.0, 1000.0)
        m = income.advance(m, 110.0, 1600.0)
        self.assertAlmostEqual(m["delta"], 10.0, places=6)
        m = income.advance(m, 60.0, 1660.0)           # 提现 50
        self.assertEqual(m["total"], 60.0)             # 余额照常显示最新的
        self.assertIsNone(m["delta"])                  # 不能说"这一段赚了 $-50"
        self.assertIsNone(m["perSecond"])              # 也不显示负速率
        m = income.advance(m, 66.0, 1720.0)            # 提现后重新攒够 30 秒
        self.assertAlmostEqual(m["delta"], 6.0, places=6)
        self.assertGreater(m["perSecond"], 0.0)

    def test_a_withdrawal_while_the_app_was_down_is_also_handled(self):
        old = {"total": 100.0, "usd": 90.0, "at": 900.0, "source": "balance",
               "span": 600.0, "perSecond": 0.01, "delta": 6.0,
               "samples": [[900.0, 90.0], [1500.0, 100.0]]}
        m = income.advance(old, 40.0, 1560.0)          # 停机期间提现过
        self.assertIsNone(m["perSecond"])
        self.assertEqual(m["total"], 40.0)

    def test_a_window_poisoned_by_a_withdrawal_is_reset(self):
        """升级前的 state 里已经存着"提现前 → 提现后"的负窗口：下一次读数就纠正。"""
        bad = {"total": 1.76, "usd": 231.47, "at": 1000.0, "source": "balance",
               "span": 292.0, "perSecond": -0.78, "delta": -229.71,
               "samples": [[1000.0, 231.47], [1100.0, 231.5], [1200.0, 1.76]]}
        m = income.advance(bad, 1.77, 1210.0)
        self.assertIsNone(m["perSecond"])              # 不再沿用那个负速率
        self.assertIsNone(m["delta"])
        self.assertEqual(m["total"], 1.77)
        m = income.advance(m, 1.80, 1250.0)            # 40 秒后按新余额算
        self.assertAlmostEqual(m["delta"], 0.03, places=6)

    def test_fields_are_what_the_ui_shows(self):
        m = income.advance(income.advance({}, 7.0, 1000.0), 7.06, 1600.0)
        f = income.fields(m)
        self.assertEqual(set(f), {"perSecond", "usd", "total", "span", "at", "source"})
        self.assertAlmostEqual(f["usd"], 0.06, places=6)
        self.assertEqual(f["total"], 7.06)

    def test_changing_the_account_set_restarts_the_window(self):
        """加 / 换 key = 换了账户：余额没有可比性，不能把"多出来的余额"当收入。

        多账号时余额是几个账号加起来的 —— 新加一把 key，合并余额会突然涨，
        以前的实现会把它算成"这一窗口赚了 $N"。
        """
        m = income.advance({}, 10.0, 1000.0, sig="A")
        m = income.advance(m, 10.5, 1600.0, sig="A")
        self.assertAlmostEqual(m["delta"], 0.5, places=6)
        jumped = income.advance(m, 40.5, 1605.0, sig="A+B")     # 多了一个账号
        self.assertIsNone(jumped["perSecond"], "换了账号集合，旧窗口不能继续用")
        self.assertIsNone(jumped["delta"])
        self.assertEqual(jumped["total"], 40.5)
        later = income.advance(jumped, 40.8, 1660.0, sig="A+B")
        self.assertAlmostEqual(later["delta"], 0.3, places=6)

    def test_legacy_mark_without_a_signature_is_not_reset(self):
        m = income.advance({}, 10.0, 1000.0)                     # 老 state：没有 sig
        m = income.advance(m, 10.2, 1600.0, sig="A")
        self.assertIsNotNone(m["perSecond"], "升级上来不该把已有的窗口丢掉")


class TestIncomeCombine(unittest.TestCase):
    """多账号：显示的总额 / 速率 = 各账号之和。"""

    def _mark(self, total, per, delta, span, at):
        return {"total": total, "perSecond": per, "delta": delta,
                "span": span, "at": at, "source": "balance"}

    def test_totals_and_rates_are_sums(self):
        a = self._mark(10.0, 0.01, 0.6, 60.0, 1000.0)
        b = self._mark(30.0, 0.02, 1.2, 60.0, 1000.0)
        out = income.combine([a, b])
        self.assertEqual(out["total"], 40.0)
        self.assertAlmostEqual(out["perSecond"], 0.03, places=9)
        self.assertAlmostEqual(out["delta"], 1.8, places=6)
        f = income.fields(out)
        self.assertEqual(f["total"], 40.0)

    def test_a_new_account_without_a_rate_makes_the_total_rate_unknown(self):
        a = self._mark(10.0, 0.01, 0.6, 60.0, 1000.0)
        b = self._mark(30.0, None, None, 0.0, 1000.0)      # 刚加进来，还没攒够
        out = income.combine([a, b])
        self.assertEqual(out["total"], 40.0, "余额还是总和")
        self.assertIsNone(out["perSecond"], "宁可显示 —，也不拿一半的账号冒充全部")
        self.assertIsNone(out["delta"])

    def test_empty_is_empty(self):
        self.assertEqual(income.combine([]), {})
        self.assertEqual(income.combine([{}, None]), {})


if __name__ == "__main__":
    unittest.main(verbosity=2)
