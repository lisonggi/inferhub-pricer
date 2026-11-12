# -*- coding: utf-8 -*-
"""价格网格与取整规则的测试。"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from inferhub_pricer.price import (PCT_MAX, PCT_MIN, clamp_step, finalize_pct, pct_of, pct_tick,
                      price_of, snap_down, snap_up)


class TestPrice(unittest.TestCase):
    def test_roundtrip(self):
        for official in (0.22, 1.4, 5.0, 10.0):
            for pct in (50.0, 95.1, 99.9):
                price = price_of(official, pct)
                self.assertAlmostEqual(pct_of(official, price), pct, places=9)

    def test_pct_of_guards(self):
        self.assertIsNone(pct_of(0, 1.0))
        self.assertIsNone(pct_of(-1, 1.0))
        self.assertLess(pct_of(1.0, 1.5), 0)          # 高于官方价 -> 负折扣

    def test_tick(self):
        # 0.1pp 对应官方价的 0.1%
        self.assertAlmostEqual(pct_tick(10.0), 0.01, places=12)
        self.assertAlmostEqual(pct_tick(0.22), 0.00022, places=12)

    def test_snap(self):
        self.assertEqual(snap_up(60.04), 60.1)
        self.assertEqual(snap_down(60.09), 60.0)
        self.assertEqual(snap_up(60.0), 60.0)

    def test_finalize_bounds_and_step(self):
        self.assertEqual(finalize_pct(60.04, 50.0, 99.0, up=False), 60.0)
        self.assertEqual(finalize_pct(60.04, 50.0, 99.0, up=True), 60.1)
        self.assertEqual(finalize_pct(10.0, PCT_MIN, PCT_MAX, up=False), PCT_MIN)
        self.assertEqual(finalize_pct(200.0, PCT_MIN, PCT_MAX, up=True), snap_down(PCT_MAX))

    def test_degenerate_range(self):
        self.assertEqual(finalize_pct(60.0, 90.0, 80.0, up=False), 90.0)

    def test_clamp_within_limit_untouched(self):
        self.assertEqual(clamp_step(60.0, 62.0, 5.0, 50.0, 99.0), 62.0)

    def test_clamp_never_exceeds_limit_after_snap(self):
        for limit in (0.5, 1.0, 1.5, 3.0):
            for target in (55.04, 60.06, 66.66, 92.18):
                got = clamp_step(60.0, target, limit, 50.0, 99.0)
                if got is not None:
                    self.assertLessEqual(abs(got - 60.0), limit + 1e-9,
                                         f"limit={limit} target={target} got={got}")
                    self.assertAlmostEqual(got * 10, round(got * 10), places=6)

    def test_clamp_noop(self):
        self.assertEqual(clamp_step(60.0, 60.0, 5.0, 50.0, 99.0), 60.0)
        self.assertIsNone(clamp_step(60.0, 60.05, 0.05, 50.0, 99.0))
        self.assertIsNone(clamp_step(60.0, None, 5.0, 50.0, 99.0))


if __name__ == "__main__":
    unittest.main(verbosity=2)
