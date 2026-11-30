# -*- coding: utf-8 -*-
"""「这个价允不允许」的规格测试。

接口（seam）：
    bounds(official, max_pct_off=…, max_ask_price=…, min_price_pct_of_official=…) -> Bounds
    Bounds.lo / .hi / .abs_floor_pct
    Bounds.clamp(pct) / .fits(pct) / .explain(pct)
"""
from __future__ import annotations

import re
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
ROOT = Path(__file__).resolve().parents[1]

from inferhub_pricer.bounds import Bounds, bounds
from inferhub_pricer.price import PCT_MAX, PCT_MIN


class TestPlatformGrid(unittest.TestCase):
    def test_no_moat_means_the_platform_grid(self):
        b = bounds(10.0)
        self.assertEqual((b.lo, b.hi), (PCT_MIN, PCT_MAX))

    def test_moat_caps_the_cheap_side(self):
        self.assertAlmostEqual(bounds(10.0, max_pct_off=97.5).hi, 97.5)

    def test_moat_above_the_platform_ceiling_is_ignored(self):
        self.assertAlmostEqual(bounds(10.0, max_pct_off=150).hi, PCT_MAX)

    def test_platform_max_ask_raises_the_expensive_side(self):
        """平台限制最贵挂单价：maxAskIn 越便宜，你能卖的最贵价也跟着往下压。"""
        self.assertAlmostEqual(bounds(10.0, max_ask_price=4.0).lo, 60.0)
        self.assertAlmostEqual(bounds(10.0, max_ask_price=8.0).lo, PCT_MIN)  # 压不到 50 以下


class TestDiscountRange(unittest.TestCase):
    """折扣范围 = 最低折扣（最贵那一端）+ 最高折扣（最便宜那一端），都是用户设的。"""

    def test_min_pct_off_raises_the_expensive_side(self):
        b = bounds(10.0, min_pct_off=65.0)
        self.assertAlmostEqual(b.lo, 65.0)
        self.assertEqual(b.hi, PCT_MAX)

    def test_both_ends_are_configurable(self):
        b = bounds(10.0, min_pct_off=70.0, max_pct_off=85.0)
        self.assertEqual((b.lo, b.hi), (70.0, 85.0))
        self.assertEqual(b.clamp(60.0), 70.0)      # 太贵 -> 抬到最低折扣
        self.assertEqual(b.clamp(95.0), 85.0)      # 太便宜 -> 收进最高折扣

    def test_a_silly_range_never_inverts(self):
        b = bounds(10.0, min_pct_off=90.0, max_pct_off=80.0)
        self.assertLessEqual(b.lo, b.hi)

    def test_platform_min_still_wins(self):
        self.assertGreaterEqual(bounds(10.0, min_pct_off=10.0).lo, PCT_MIN)


class TestAbsoluteFloor(unittest.TestCase):
    def test_absolute_floor_caps_the_cheap_side(self):
        # 官方价 10，底价 = 官方价的 30% = 3.0 -> pctOff 最多 70
        b = bounds(10.0, max_pct_off=99.9, min_price_pct_of_official=30.0)
        self.assertAlmostEqual(b.hi, 70.0)
        self.assertAlmostEqual(b.abs_floor_pct, 70.0)

    def test_takes_the_tighter_of_the_two(self):
        b = bounds(10.0, max_pct_off=60.0, min_price_pct_of_official=30.0)
        self.assertAlmostEqual(b.hi, 60.0)          # 护城河更紧

    def test_no_official_price_means_no_absolute_floor(self):
        self.assertIsNone(bounds(0, min_price_pct_of_official=30.0).abs_floor_pct)

    def test_never_inverts_the_range(self):
        b = bounds(10.0, max_pct_off=40.0)          # 护城河比平台下限还低
        self.assertLessEqual(b.lo, b.hi)


class TestClampAndExplain(unittest.TestCase):
    def setUp(self):
        # 护城河 90%，绝对底价 = 官方价的 10% -> 折扣 90%（两个上限刚好重合）
        self.b = bounds(10.0, max_pct_off=90.0, min_price_pct_of_official=10.0)
        self.assertAlmostEqual(self.b.hi, 90.0)

    def test_clamp_pulls_into_the_range_on_the_0_1_grid(self):
        self.assertEqual(self.b.clamp(99.3), 90.0)
        self.assertEqual(self.b.clamp(10.0), PCT_MIN)
        self.assertEqual(self.b.clamp(60.04), 60.1)      # 吸附到 0.1，宁可更便宜

    def test_fits(self):
        self.assertTrue(self.b.fits(85.0))
        self.assertTrue(self.b.fits(self.b.hi))
        self.assertFalse(self.b.fits(90.1))

    def test_explain_is_silent_when_it_fits(self):
        self.assertEqual(self.b.explain(85.0), "")

    def test_explain_names_the_boundary_it_breaks(self):
        too_cheap = self.b.explain(95.0)
        self.assertIn("还便宜", too_cheap)
        too_expensive = self.b.explain(20.0)
        self.assertIn("还贵", too_expensive)

    def test_explain_says_absolute_floor_when_that_is_the_binding_one(self):
        b = bounds(10.0, max_pct_off=99.9, min_price_pct_of_official=30.0)
        self.assertIn("绝对底价", b.explain(80.0))


class TestOneDefinitionOfAllowed(unittest.TestCase):
    """决策路径与手动改价路径必须用同一个区间定义。"""

    def test_control_and_console_share_it(self):
        import inferhub_pricer.control as control
        import inferhub_pricer.webapp as webapp
        from inferhub_pricer import bounds as bounds_mod
        self.assertIs(control.Bounds, bounds_mod.Bounds)
        self.assertFalse(hasattr(control, "_clamp_pct"))
        src = open(webapp.__file__, encoding="utf-8").read()
        self.assertIn("bounds_mod.bounds(", src)
        self.assertNotIn("lo = PCT_MIN", src)


class TestFrontendGridMatchesTheBackend(unittest.TestCase):
    """前端不许自己发明平台网格：PriceDialog 的兜底默认值必须等于 price.py 的常数。"""

    def test_price_dialog_default_matches_price_py(self):
        from inferhub_pricer.price import PCT_MAX, PCT_MIN, TICK_PP
        src = (ROOT / "web" / "src" / "components" / "RangeDialog.tsx").read_text(encoding="utf-8")
        m = re.search(r"grid = \{ min: ([\d.]+), max: ([\d.]+), tick: ([\d.]+) \}", src)
        self.assertIsNotNone(m, "RangeDialog 里找不到 grid 兜底默认值")
        self.assertAlmostEqual(float(m.group(1)), PCT_MIN)
        self.assertAlmostEqual(float(m.group(2)), PCT_MAX)
        self.assertAlmostEqual(float(m.group(3)), TICK_PP)


if __name__ == "__main__":
    unittest.main(verbosity=2)
