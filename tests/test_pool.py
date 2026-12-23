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
        self.assertFalse(pool.classify(acc(drained="2099-12-01 00:00:00+00"))["onsale"])
        self.assertFalse(pool.classify(acc(cooling="2099-12-01 00:00:00+00"))["onsale"])
        self.assertFalse(pool.classify(acc(status=""))["onsale"])

    def test_expired_cooldown_and_drain_are_back_on_sale(self):
        now = pool.parse_stamp("2026-12-24T00:00:00Z")
        self.assertTrue(pool.classify(acc(cooling="2026-12-23T23:59:00Z"), now)["onsale"])
        self.assertTrue(pool.classify(acc(drained="2026-12-23T23:59:00Z"), now)["onsale"])
        self.assertFalse(pool.classify(acc(cooling="2026-12-24T00:01:00Z"), now)["onsale"])
        self.assertTrue(pool.classify(acc(cooling="2026-12-24T00:01:00Z"), now)["cooling"])

    def test_invalid_excludes_unchecked(self):
        self.assertTrue(pool.classify(acc(status="failed"))["invalid"])
        self.assertFalse(pool.classify(acc(status=""))["invalid"])
        self.assertTrue(pool.classify(acc(status=""))["unchecked"])

    def test_categories_are_mutually_exclusive(self):
        """失效优先于耗尽/冷却，避免同一个号被算进两类。"""
        now = pool.parse_stamp("2026-12-24T00:00:00Z")
        f = pool.classify(acc(status="failed", drained="2099-01-01T00:00:00Z"), now)
        self.assertEqual(f["category"], "invalid")
        self.assertFalse(f["drained"])
        self.assertFalse(f["cooling"])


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
        # 「全部」= 在售 + 冷却 + 失效（耗尽按 0 算）
        self.assertEqual(out["remaining"]["all"], 1600)

    def test_cooling_count_and_points_and_total_excludes_drained(self):
        now = pool.parse_stamp("2026-12-24T00:00:00Z")
        rows = [
            acc(limit=1000, used=100),                                  # 在售 900
            acc(cooling="2026-12-24T00:05:00Z", limit=500, used=100),   # 冷却 400
            acc(drained="2026-12-24T00:10:00Z", limit=800, used=100),   # 耗尽：平台说还剩 700，不算
            acc(status="failed", drained="2099-01-01T00:00:00Z",
                limit=300, used=0),                                     # 失效优先（50? 300）
        ]
        out = pool.aggregate(rows, None, now=now)
        self.assertEqual(out["total"], 4)
        self.assertEqual(out["onsale"], 1)
        self.assertEqual(out["cooling"], 1)
        self.assertEqual(out["drained"], 1)
        self.assertEqual(out["invalid"], 1)
        self.assertEqual(out["remaining"]["onsale"], 900)
        self.assertEqual(out["remaining"]["cooling"], 400)
        self.assertEqual(out["remaining"]["invalid"], 300)
        # 总共 = 在售 + 冷却 + 失效；耗尽的 700 分不算
        self.assertEqual(out["remaining"]["all"], 1600)
        self.assertAlmostEqual(out["coolingUntil"],
                               pool.parse_stamp("2026-12-24T00:05:00Z"))
        self.assertAlmostEqual(out["drainedUntil"],
                               pool.parse_stamp("2026-12-24T00:10:00Z"))
        up = out["upstreams"][0]
        self.assertEqual(up["cooling"], 1)
        self.assertEqual(up["byCat"]["cooling"]["remaining"], 400)
        self.assertEqual(up["remaining"], 1600)
        # 解冻时间列表（点开看）：按 until 升序，带账号名与类别
        self.assertEqual([(t["kind"], t["until"]) for t in out["thaws"]], [
            ("cooling", pool.parse_stamp("2026-12-24T00:05:00Z")),
            ("drained", pool.parse_stamp("2026-12-24T00:10:00Z")),
        ])
        self.assertEqual(len(up["thaws"]), 2)
        self.assertTrue(all(t["name"] for t in out["thaws"]))
        self.assertEqual((out["thaws"][0]["remaining"], out["thaws"][0]["limit"]), (400, 500))
        self.assertEqual((out["thaws"][1]["remaining"], out["thaws"][1]["limit"]), (700, 800))

    def test_summary_cooling_and_thaw_time_fallback(self):
        now = pool.parse_stamp("2026-12-24T00:00:00Z")
        rows = [acc(limit=100, used=0)]
        summary = {"totals": {"total": 2, "valid": 2, "invalid": 0, "routable": 0,
                              "drained": 1, "coolingDown": 1, "unchecked": 0},
                   "upstreams": [{"upstreamSlug": "cc", "total": 2, "valid": 2,
                                  "invalid": 0, "routable": 0, "drained": 1,
                                  "coolingDown": 1,
                                  "nextDrainEndsAt": "2026-12-24T03:00:00Z"}]}
        out = pool.aggregate(rows, summary, now=now)
        self.assertEqual(out["cooling"], 1)
        self.assertEqual(out["drained"], 1)
        self.assertEqual(out["upstreams"][0]["cooling"], 1)
        self.assertEqual(out["upstreams"][0]["drained"], 1)
        self.assertAlmostEqual(out["drainedUntil"],
                               pool.parse_stamp("2026-12-24T03:00:00Z"))

    def test_thaw_time_is_the_earliest_upcoming(self):
        now = pool.parse_stamp("2026-12-24T00:00:00Z")
        rows = [
            acc(cooling="2026-12-24T00:30:00Z", limit=100, used=0),
            acc(cooling="2026-12-24T00:10:00Z", limit=100, used=0),
        ]
        out = pool.aggregate(rows, None, now=now)
        self.assertAlmostEqual(out["coolingUntil"],
                               pool.parse_stamp("2026-12-24T00:10:00Z"))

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

    def test_upstream_counts_come_from_the_platform_summary(self):
        """每个平台的「在售」用平台摘要（= 引擎决策用的 my_live 那个字段）。

        2026-12-02 线上：账号行自己数 523、平台 `upstreams[].routable` 527、
        摘要总数 528 —— 界面上三个"在售"互相打架，用户直接问"到底哪个错了"。
        """
        rows = [acc(slug="a"), acc(slug="a"), acc(slug="a")]
        summary = {"totals": {"total": 3, "valid": 3, "invalid": 0, "routable": 3,
                              "drained": 0, "coolingDown": 0, "unchecked": 0},
                   "upstreams": [{"upstreamSlug": "a", "total": 3, "valid": 3,
                                  "invalid": 0, "routable": 2, "drained": 1,
                                  "coolingDown": 0}]}
        out = pool.aggregate(rows, summary, now=9.0)
        up = out["upstreams"][0]
        self.assertEqual(up["onsale"], 2, "平台上说 2 个在售，就显示 2 个")
        self.assertEqual(up["drained"], 1)
        self.assertEqual(out["onsale"], 3, "总数还是摘要的 3")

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

    def test_multiple_upstreams_are_not_lumped_together(self):
        """多平台：每个上游各算各的（额度单位不同、在售口径不同，不能相加）。

        线上就是这样：codebuddy-cn 156 个号、opencode-go 只有 1 个。
        界面按 `accounts.upstreams[]` 分平台显示，聚合值只做"有没有数据"的判断。
        """
        rows = [
            acc(slug="cb", limit=1000, used=0),      # 在售
            acc(slug="cb", limit=1000, used=1000, drained="x"),
            acc(slug="oc", limit=500, used=0),       # 只有 1 个号
        ]
        summary = {"totals": {"total": 3, "valid": 3, "invalid": 0, "routable": 2,
                              "drained": 1, "coolingDown": 0, "unchecked": 0,
                              "usedTokens": 1000.0, "limitTokens": 2500.0}}
        out = pool.aggregate(rows, summary, now=7.0)
        ups = {u["slug"]: u for u in out["upstreams"]}
        self.assertEqual(ups["cb"]["total"], 2)
        self.assertEqual(ups["cb"]["onsale"], 1)
        self.assertEqual(ups["cb"]["drained"], 1)
        self.assertEqual(ups["cb"]["remaining"], 1000)       # 只有在售那个号有额度
        self.assertEqual(ups["oc"]["total"], 1)
        self.assertEqual(ups["oc"]["onsale"], 1)
        self.assertEqual(ups["oc"]["remaining"], 500)        # 自己的单位，不跟 cb 相加
        # 聚合数只是"两平台加起来"的展示值；界面上不要再拿它当某一个平台
        self.assertEqual(out["total"], 3)
        self.assertEqual(out["onsale"], 2)

    def test_empty_shape_has_every_key_the_ui_reads(self):
        out = pool.empty(0.0)
        for key in ("total", "onsale", "valid", "invalid", "drained", "cooling"):
            self.assertEqual(out[key], 0)
        for field in ("remaining", "limit", "pct", "readings"):
            for kind in pool.CATS:
                self.assertIn(kind, out[field])
        self.assertEqual(out["upstreams"], [])
        self.assertIsNone(out["remaining"]["onsale"])
        self.assertIsNone(out["remaining"]["cooling"])
        self.assertIsNone(out["coolingUntil"])
        self.assertIsNone(out["drainedUntil"])
        self.assertEqual(out["thaws"], [])


class TestUsageWindows(unittest.TestCase):
    """剩余积分必须按**全部额度窗口**算（账号行只带其中一个）。

    线上事故（2026-12-02）：574 个账号、每个有 19 个窗口（bonus1..19 + monthly），
    只按账号行的 `observedWindow` 算 = 47 万，平台号码池页面的剩余是 69 万 / 总量 158 万。
    """

    def _row(self, pid, limit=100, used=100):
        row = acc(limit=limit, used=used)
        row["id"] = pid
        return row

    def test_every_window_counts(self):
        row = self._row("p1")                       # 行里那个窗口已经用完
        windows = {"p1": [
            {"windowKind": "bonus2", "usedTokens": 100, "limitTokens": 100,
             "resetAt": "2026-12-31T00:00:00Z"},
            {"windowKind": "bonus4", "usedTokens": 10, "limitTokens": 1000,
             "resetAt": "2026-12-31T00:00:00Z"},
            {"windowKind": "monthly", "usedTokens": 0, "limitTokens": 500,
             "resetAt": "2026-12-31T00:00:00Z"},
        ]}
        out = pool.aggregate([row], None, now=1.0, windows=windows)
        self.assertEqual(out["limit"]["onsale"], 1600)
        self.assertEqual(out["remaining"]["onsale"], 1490)

    def test_expired_window_is_ignored(self):
        row = self._row("p2", limit=100, used=0)
        windows = {"p2": [
            {"usedTokens": 50, "limitTokens": 100, "resetAt": "2020-01-01T00:00:00Z"},
            {"usedTokens": 10, "limitTokens": 200, "resetAt": "2026-12-31T00:00:00Z"},
        ]}
        out = pool.aggregate([row], None, now=1.7e9, windows=windows)   # 2023-11
        self.assertEqual(out["limit"]["onsale"], 200)
        self.assertEqual(out["remaining"]["onsale"], 190)

    def test_account_without_windows_falls_back_to_the_row(self):
        row = self._row("p3", limit=100, used=40)
        out = pool.aggregate([row], None, now=1.0, windows={})
        self.assertEqual(out["remaining"]["onsale"], 60)

    def test_windows_without_readings_fall_back_to_the_row(self):
        row = self._row("p4", limit=100, used=40)
        windows = {"p4": [{"windowKind": "demo", "limitTokens": None,
                           "usedTokens": None, "resetAt": None}]}
        out = pool.aggregate([row], None, now=1.0, windows=windows)
        self.assertEqual(out["remaining"]["onsale"], 60)

    def test_all_total_prefers_windows_over_the_summary(self):
        """摘要的 used/limit 也是"每个账号一个窗口"，一样偏小 —— 有窗口就按窗口算。"""
        rows = [self._row("p5", limit=100, used=0)]
        summary = {"totals": {"total": 1, "valid": 1, "routable": 1, "drained": 0,
                              "invalid": 0, "unchecked": 0, "coolingDown": 0,
                              "usedTokens": 0.0, "limitTokens": 100.0}}
        windows = {"p5": [{"usedTokens": 0, "limitTokens": 300,
                           "resetAt": "2026-12-31T00:00:00Z"}]}
        out = pool.aggregate(rows, summary, now=1.0, windows=windows)
        self.assertEqual(out["limit"]["all"], 300)
        self.assertEqual(out["remaining"]["all"], 300)


    def test_all_models_on_flag(self):
        """所有账号都开着全部模型 -> 某模型可用账号数 = 在售账号数；否则只能给上限。"""
        on = pool.aggregate([dict(acc(slug="a"), modelCount=25, enabledModelCount=25)],
                            None, now=1.0)
        self.assertTrue(on["upstreams"][0]["allModelsOn"])
        off = pool.aggregate([
            dict(acc(slug="a"), modelCount=25, enabledModelCount=25),
            dict(acc(slug="a"), modelCount=25, enabledModelCount=20),
        ], None, now=1.0)
        self.assertFalse(off["upstreams"][0]["allModelsOn"])


if __name__ == "__main__":
    unittest.main()
