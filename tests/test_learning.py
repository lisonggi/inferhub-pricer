# -*- coding: utf-8 -*-
"""自我学习：只记事实（我在这个价挂了多久、出了几单），绝不产生价格。

守住四件事：

1. 曝光按时间累加到"当时那个价位"的桶里。
2. 成交用**累计笔数差分**，重复读数不会重复计数。
3. 老数据会衰减（半衰期 24 小时），state 不会越滚越大。
4. 没有数据时给不出结论（空字符串），不要编。
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from inferhub_pricer import learning as L                       # noqa: E402

H = 3600.0


class TestBands(unittest.TestCase):
    def test_band_is_1pp_floor(self):
        self.assertEqual(L.band_of(81.4), "81.0")
        self.assertEqual(L.band_of(81.9), "81.0")
        self.assertEqual(L.band_of(82.0), "82.0")

    def test_exposure_accumulates_into_the_price_i_was_at(self):
        panel = {}
        now = 1000.0
        L.observe(panel, "cc/m1", 81.4, now)
        for k in range(1, 4):                                # 三次 10 分钟 = 半小时
            L.observe(panel, "cc/m1", 81.4, now + k * 600)
        rows = L.rows(panel["cc/m1"], now + 1800)
        self.assertEqual(len(rows), 1)
        self.assertAlmostEqual(rows[0]["pct"], 81.0)
        self.assertAlmostEqual(rows[0]["hours"], 0.5, places=2)

    def test_sales_are_counted_by_difference(self):
        panel = {}
        now = 1000.0
        L.observe(panel, "cc/m1", 81.4, now, sold_total=10)
        L.observe(panel, "cc/m1", 81.4, now + 1800, sold_total=13)   # 出了 3 单
        L.observe(panel, "cc/m1", 81.4, now + 1801, sold_total=13)   # 同一个读数：不重复计数
        rows = L.rows(panel["cc/m1"], now + 1801)
        self.assertAlmostEqual(rows[0]["sales"], 3.0, places=2)
        self.assertGreater(rows[0]["rate"], 5.0)             # 0.5h 出 3 单 ≈ 6 单/小时

    def test_a_different_price_goes_to_a_different_band(self):
        panel = {}
        now = 1000.0
        L.observe(panel, "cc/m1", 81.4, now, sold_total=0)
        L.observe(panel, "cc/m1", 81.4, now + 600, sold_total=1)     # 81 档：1 单
        L.observe(panel, "cc/m1", 82.4, now + 600, sold_total=1)     # 换到 82 档
        L.observe(panel, "cc/m1", 82.4, now + 1200, sold_total=3)    # 82 档：2 单
        rows = {r["pct"]: r for r in L.rows(panel["cc/m1"], now + 1200)}
        self.assertEqual(sorted(rows), [81.0, 82.0])
        self.assertAlmostEqual(rows[81.0]["sales"], 1.0)
        self.assertAlmostEqual(rows[82.0]["sales"], 2.0)

    def test_long_gap_does_not_inflate_exposure(self):
        """进程睡了一夜 / 停机：那段空档不能算成"在这个价上挂了 8 小时"。"""
        panel = {}
        L.observe(panel, "cc/m1", 81.4, 1000.0)
        L.observe(panel, "cc/m1", 81.4, 1000.0 + 8 * H)
        rows = L.rows(panel["cc/m1"], 1000.0 + 8 * H)
        self.assertLessEqual(rows[0]["hours"], L.MAX_HOURS_PER_OBS + 1e-6)

    def test_old_data_fades(self):
        panel = {}
        now = 1000.0
        L.observe(panel, "cc/m1", 81.4, now, sold_total=0)
        L.observe(panel, "cc/m1", 81.4, now + H, sold_total=2)
        fresh = L.rows(panel["cc/m1"], now + H)
        later = L.rows(panel["cc/m1"], now + H + 120 * H)     # 五天后
        self.assertGreater(fresh[0]["sales"], 1.5)
        self.assertLess(later[0]["sales"] if later else 0.0, 0.2)

    def test_empty_learning_says_nothing(self):
        self.assertEqual(L.describe({}, 1000.0), "")
        self.assertEqual(L.describe({"bands": {}}, 1000.0), "")

    def test_describe_is_compact_and_ordered(self):
        panel = {}
        now = 1000.0
        L.observe(panel, "cc/m1", 80.4, now, sold_total=0)
        L.observe(panel, "cc/m1", 80.4, now + H, sold_total=4)
        L.observe(panel, "cc/m1", 82.4, now + H, sold_total=4)
        L.observe(panel, "cc/m1", 82.4, now + H + 600, sold_total=4)
        text = L.describe(panel["cc/m1"], now + H + 600)
        self.assertIn("80.0", text)
        self.assertIn("82.0", text)
        self.assertIn("单", text)
        self.assertLess(text.index("80.0"), text.index("82.0"))   # 便宜的（折扣大）在前

    def test_describe_marks_my_best_rate(self):
        """★ 标出我自己最高的那个小时成交：AI 用它判断"我在不在第一梯队"。"""
        panel = {}
        now = 1000.0
        L.observe(panel, "cc/m1", 80.4, now, sold_total=0)
        L.observe(panel, "cc/m1", 80.4, now + H, sold_total=2)
        L.observe(panel, "cc/m1", 82.4, now + H, sold_total=2)
        L.observe(panel, "cc/m1", 82.4, now + H + 120, sold_total=20)
        text = L.describe(panel["cc/m1"], now + H + 120)
        self.assertIn("★82.0", text)
        self.assertIn("单/h", text)
        self.assertNotIn("★80.0", text)

    def test_prune_drops_models_nobody_saw_for_two_weeks(self):
        panel = {}
        L.observe(panel, "cc/old", 81.0, 1000.0)
        L.observe(panel, "cc/new", 81.0, 1000.0 + 20 * 86400)
        dropped = L.prune(panel, 1000.0 + 20 * 86400)
        self.assertEqual(dropped, 1)
        self.assertIn("cc/new", panel)

    def test_bands_are_capped(self):
        panel = {}
        now = 1000.0
        for i in range(40):
            L.observe(panel, "cc/m1", 60.0 + i, now + i * 60, sold_total=i)
        self.assertLessEqual(len(panel["cc/m1"]["bands"]), L.MAX_BANDS)


if __name__ == "__main__":
    unittest.main()
