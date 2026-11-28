# -*- coding: utf-8 -*-
"""账号池聚合：计数用平台摘要、剩余积分按类别从账号行算。"""

import unittest

from inferhub_pricer import pool


def acc(slug="cc", status="ok", enabled=True, drained=None, cooling=None,
        limit=1000, used=0):
    row = {
        "id": f"{slug}-{status}-{limit}-{used}",
        "upstreamSlug": slug,
        "enabled": enabled,
        "apiKeyCheckStatus": status,
        "drainedUntil": drained,
        "cooldownUntil": cooling,
    }
    if limit is not None:
        row["observedLimitTokens"] = limit
    if used is not None:
        row["observedUsedTokens"] = used
    return row


class TestClassify(unittest.TestCase):
    def test_onsale_needs_enabled_valid_not_drained_not_cooling(self):
        self.assertTrue(pool.classify(acc())["onsale"])
        self.assertFalse(pool.classify(acc(enabled=False))["onsale"])
        self.assertFalse(pool.classify(acc(status="failed"))["onsale"])
        self.assertFalse(pool.classify(acc(drained="2026-12-01 00:00:00+00"))["onsale"])
        self.assertFalse(pool.classify(acc(cooling="2026-12-01 00:00:00+00"))["onsale"])
        self.assertFalse(pool.classify(acc(status=""))["onsale"])

    def test_invalid_excludes_unchecked(self):
        self.assertTrue(pool.classify(acc(status="failed"))["invalid"])
        self.assertFalse(pool.classify(acc(status=""))["invalid"])
        self.assertTrue(pool.classify(acc(status=""))["unchecked"])


class TestAggregate(unittest.TestCase):
    def test_counts_and_remaining_per_category(self):
        rows = [
            acc(limit=1000, used=200),                       # 在售 / 有效
            acc(limit=500, used=0),                          # 在售 / 有效
            acc(limit=800, used=800, drained="x"),           # 耗尽 / 有效（0 剩余）
            acc(status="failed", limit=300, used=0),         # 失效（没花过）
        ]
        out = pool.aggregate(rows, None, now=1.0)
        self.assertEqual(out["total"], 4)
        self.assertEqual(out["onsale"], 2)
        self.assertEqual(out["valid"], 3)
        self.assertEqual(out["invalid"], 1)
        self.assertEqual(out["drained"], 1)
        # 在售那两家的剩余（800 + 500），耗尽的 0 不算进来
        self.assertEqual(out["remaining"]["onsale"], 1300)
        self.assertEqual(out["limit"]["onsale"], 1500)
        self.assertAlmostEqual(out["pct"]["onsale"], 86.7)
        self.assertEqual(out["remaining"]["drained"], 0)
        self.assertEqual(out["remaining"]["invalid"], 300)
        # 「全部」= 池子里所有账号的剩余（含失效那 300）
        self.assertEqual(out["remaining"]["all"], 1600)

    def test_summary_wins_on_counts(self):
        """平台说有几个在售就是几个 —— 账号行可能只翻到一页。"""
        rows = [acc(), acc()]                    # 只有两行
        summary = {"totals": {"total": 115, "valid": 115, "invalid": 0, "routable": 42,
                              "drained": 73, "coolingDown": 0, "unchecked": 0,
                              "usedTokens": 21497.0, "limitTokens": 54416.0}}
        out = pool.aggregate(rows, summary, now=2.0)
        self.assertEqual(out["total"], 115)
        self.assertEqual(out["onsale"], 42)
        self.assertEqual(out["drained"], 73)
        self.assertEqual(out["valid"], 115)
        # 全池剩余用摘要的总量（比只有两行的行数据准）
        self.assertEqual(out["limit"]["all"], 54416)
        self.assertEqual(out["remaining"]["all"], 32919)
        self.assertAlmostEqual(out["pct"]["all"], 60.5)

    def test_upstreams_list_is_merged(self):
        summary = {"upstreams": [
            {"upstreamSlug": "a", "total": 3, "routable": 2, "drained": 1},
            {"upstreamSlug": "b", "total": 1, "routable": 1, "drained": 0},
        ]}
        out = pool.aggregate([acc(), acc()], summary, now=3.0)
        self.assertEqual(out["total"], 4)
        self.assertEqual(out["onsale"], 3)
        self.assertEqual(out["drained"], 1)

    def test_missing_reading_is_not_zero(self):
        out = pool.aggregate([acc(limit=None, used=None), acc(limit=0, used=0)], None, now=4.0)
        self.assertIsNone(out["remaining"]["onsale"])
        self.assertIsNone(out["pct"]["onsale"])
        self.assertEqual(out["readings"]["onsale"], 0)

    def test_used_over_limit_is_clamped(self):
        out = pool.aggregate([acc(limit=100, used=250)], None, now=5.0)
        self.assertEqual(out["remaining"]["onsale"], 0)
        self.assertEqual(out["pct"]["onsale"], 0.0)

    def test_group_by_upstream(self):
        rows = [acc(slug="a", limit=100, used=20), acc(slug="a", drained="x", limit=50, used=50),
                acc(slug="b", limit=10, used=0)]
        out = pool.aggregate(rows, None, now=6.0)
        ups = {u["slug"]: u for u in out["upstreams"]}
        self.assertEqual(ups["a"]["total"], 2)
        self.assertEqual(ups["a"]["onsale"], 1)
        self.assertEqual(ups["a"]["drained"], 1)
        self.assertEqual(ups["a"]["remaining"], 80)      # 80 + 0
        self.assertEqual(ups["b"]["onsale"], 1)

    def test_empty_shape_has_every_key_the_ui_reads(self):
        out = pool.empty(0.0)
        for key in ("total", "onsale", "valid", "invalid", "drained", "cooling"):
            self.assertEqual(out[key], 0)
        for field in ("remaining", "limit", "pct", "readings"):
            for kind in pool.CATS:
                self.assertIn(kind, out[field])
        self.assertEqual(out["upstreams"], [])
        self.assertIsNone(out["remaining"]["onsale"])


if __name__ == "__main__":
    unittest.main()
