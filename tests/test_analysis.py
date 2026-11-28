# -*- coding: utf-8 -*-
"""分析面板的口径：/publisher/analytics × 当前挂单 × 在架账号与额度。

这里钉的是**判断**，不是画图：
    没有成交时，到底是"市场没需求"还是"我贵了"还是"无在售"。
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from inferhub_pricer import analysis as an

PAYLOAD = {
    "totals": {"usage": {"24h": 12.5, "7d": 80.0, "30d": 300.0, "all": 400.0},
               "reqs": {"24h": 1200, "7d": 8000, "30d": 30000, "all": 40000}},
    "daily": [{"d": "2026-11-27", "amt": 88.9}, {"d": "2026-11-28", "amt": 179.6},
              {"d": "2026-11-28", "amt": None}],
    "upstreams": [
        {"slug": "cbcn", "prefix": "cbcn", "models": [
            {"key": "m1", "label": "M1",
             "earnings": {"24h": 10.0, "7d": 70.0, "30d": 200.0, "all": 300.0},
             "reqs": {"24h": 100, "7d": 700, "30d": 2000, "all": 3000},
             "inputTokens": {"24h": 1_000_000}, "outputTokens": {"24h": 1_000_000}},
            {"key": "m2", "label": "M2",
             "earnings": {"24h": 2.5, "7d": 10.0, "30d": 100.0, "all": 100.0},
             "reqs": {"24h": 0, "7d": 0, "30d": 0, "all": 0},
             "inputTokens": {"24h": 0}, "outputTokens": {"24h": 0}},
            {"key": "pre-rollup", "earnings": {"all": 99.0}, "reqs": {}},
        ]},
        {"slug": "ocg", "prefix": "ocg", "models": [
            {"key": "m3", "earnings": {"24h": 0}, "reqs": {"24h": 0},
             "inputTokens": {"24h": 0}, "outputTokens": {"24h": 0}},
            {"key": "m4", "earnings": {"24h": 0}, "reqs": {"24h": 0},
             "inputTokens": {"24h": 0}, "outputTokens": {"24h": 0}},
        ]},
    ],
}

LIVE = {
    "cbcn/m1": {"model": "cbcn/m1", "myPctOff": 82.0, "refPctOff": 82.0,
                "floorPctOff": 82.0, "sellers": 178},
    "cbcn/m2": {"model": "cbcn/m2", "myPctOff": 83.0, "refPctOff": 82.0,
                "floorPctOff": 82.0, "sellers": 178},
    "ocg/m3": {"model": "ocg/m3", "myPctOff": 90.0, "refPctOff": 90.0,
               "floorPctOff": 90.0, "sellers": 1},
    # 我自己停售了：有挂单价，但平台不会派单
    "ocg/m4": {"model": "ocg/m4", "myPctOff": 90.0, "refPctOff": 90.0,
               "floorPctOff": 90.0, "sellers": 1, "modelEnabled": False},
}
CAPACITY = {"cbcn": {"onsale": 35, "quota": 70.0}, "ocg": {"onsale": 0, "quota": 0.0}}


class TestProjection(unittest.TestCase):
    def test_synthetic_keys_are_dropped(self):
        rows = an.models(PAYLOAD, "24h", LIVE, CAPACITY)
        self.assertNotIn("cbcn/pre-rollup", [r["model"] for r in rows])

    def test_unit_price_is_earnings_per_token(self):
        r = next(x for x in an.models(PAYLOAD, "24h", LIVE, CAPACITY)
                 if x["model"] == "cbcn/m1")
        self.assertEqual(r["tokens"], 2_000_000)
        self.assertEqual(r["unitPrice"], 5.0)          # 10 USD / 2M tok = 5 $/Mtok

    def test_no_tokens_means_no_unit_price(self):
        r = next(x for x in an.models(PAYLOAD, "24h", LIVE, CAPACITY)
                 if x["model"] == "cbcn/m2")
        self.assertIsNone(r["unitPrice"])

    def test_gap_is_my_discount_minus_market(self):
        rows = an.models(PAYLOAD, "24h", LIVE, CAPACITY)
        self.assertEqual(next(r for r in rows if r["model"] == "cbcn/m1")["gapPp"], 0.0)
        self.assertEqual(next(r for r in rows if r["model"] == "cbcn/m2")["gapPp"], 1.0)

    def test_sorted_by_money(self):
        rows = an.models(PAYLOAD, "24h", LIVE, CAPACITY)
        self.assertEqual([r["model"] for r in rows],
                         ["cbcn/m1", "cbcn/m2", "ocg/m3", "ocg/m4"])


class TestVerdict(unittest.TestCase):
    """四种结论：有成交 / 需求差 / 价贵了 / 无在售。"""

    def _one(self, model, window="24h"):
        return next(r for r in an.models(PAYLOAD, window, LIVE, CAPACITY)
                    if r["model"] == model)

    def test_selling(self):
        self.assertEqual(self._one("cbcn/m1")["verdict"], "selling")

    def test_no_demand_when_i_am_not_more_expensive(self):
        """我不比主力贵、仍然没单 -> 需求差（不是我的定价问题）。"""
        self.assertEqual(self._one("cbcn/m2")["verdict"], "no_demand")

    def test_too_expensive_when_i_am_clearly_above(self):
        live = dict(LIVE)
        live["cbcn/m2"] = dict(live["cbcn/m2"], myPctOff=79.0)   # 比主力贵 3pp
        rows = an.models(PAYLOAD, "24h", live, CAPACITY)
        r = next(x for x in rows if x["model"] == "cbcn/m2")
        self.assertEqual(r["gapPp"], -3.0)
        self.assertEqual(r["verdict"], "too_expensive")

    def test_not_listed_is_not_a_pricing_problem(self):
        """没在架账号 + 额度耗尽 -> 无在售。不能报成"需求差"。"""
        self.assertEqual(self._one("ocg/m3")["verdict"], "not_listed")

    def test_paused_is_my_own_action(self):
        """我自己停售了 -> 停售中。既不是需求差，也不是没在售账号。"""
        self.assertEqual(self._one("ocg/m4")["verdict"], "paused")

    def test_unknown_without_a_price(self):
        live = {"cbcn/m2": {"model": "cbcn/m2"}}          # 在簿里，但没有我的折扣
        rows = an.models(PAYLOAD, "24h", live, CAPACITY)
        r = next(x for x in rows if x["model"] == "cbcn/m1")
        self.assertEqual(r["verdict"], "selling")     # reqs>0 不需要挂单也知道
        r2 = next(x for x in rows if x["model"] == "cbcn/m2")
        self.assertEqual(r2["verdict"], "unknown")

    def test_unlisted_zero_volume_models_take_no_row(self):
        """没挂单 + 这个窗口零成交 -> 不是分析对象（不然「全部 49」里一半是噪音）。"""
        rows = an.models(PAYLOAD, "24h", {}, CAPACITY)
        self.assertEqual([r["model"] for r in rows], ["cbcn/m1", "cbcn/m2"])   # m2 有收入

    def test_window_switch_changes_the_number_not_the_rules(self):
        self.assertEqual(self._one("cbcn/m2", "7d")["reqs"], 0)
        self.assertEqual(self._one("cbcn/m1", "30d")["reqs"], 2000)
        self.assertEqual(self._one("cbcn/m1", "all")["earnings"], 300.0)


class TestSummary(unittest.TestCase):
    def test_totals_and_counts(self):
        rows = an.models(PAYLOAD, "24h", LIVE, CAPACITY)
        s = an.summary(PAYLOAD, "24h", rows)
        self.assertEqual(s["earnings"], 12.5)
        self.assertEqual(s["reqs"], 1200)
        self.assertEqual(s["models"], 4)
        self.assertEqual(s["selling"], 1)
        self.assertEqual(s["idle"], 1)
        self.assertEqual(s["notListed"], 1)
        self.assertEqual(s["paused"], 1)
        self.assertIsNotNone(s["unitPrice"])

    def test_daily_drops_empty_days(self):
        days = an.daily(PAYLOAD)
        self.assertEqual(len(days), 2)
        self.assertEqual(days[-1]["amount"], 179.6)

    def test_empty_payload_is_safe(self):
        rows = an.models({}, "24h", {}, {})
        self.assertEqual(rows, [])
        s = an.summary({}, "24h", rows)
        self.assertEqual((s["earnings"], s["reqs"], s["models"]), (0.0, 0, 0))
        self.assertEqual(an.daily({}), [])


if __name__ == "__main__":
    unittest.main()
