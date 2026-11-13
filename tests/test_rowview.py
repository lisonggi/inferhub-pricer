# -*- coding: utf-8 -*-
"""行契约（rowview）的规格测试。

接口（seam）：
    project(result) -> dict        # ModelResult -> 下发给前端的那一行
    keys() -> [str]                # 声明过的键（有序）
    patch(row, changes) -> dict    # 按同一张表校验过的行改写
    contract() -> dict             # 契约文件的内容（golden）

这一份测试替掉以前散落各处的 spot-check：以前同一个决策行被投影五次
（dataclass 56 字段 → 驼峰 61 键 → 手写 TS 接口 → webapp 里 4 个 {**r, **fields}），
谁也不知道哪一列是真的有人用。
"""
from __future__ import annotations

import dataclasses
import json
import re
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from inferhub_pricer import rowview
from inferhub_pricer.engine import ModelResult

GOLDEN = ROOT / "tests" / "golden" / "row_contract.json"
TYPES_TS = ROOT / "web" / "src" / "types.ts"


def result(**kw) -> ModelResult:
    base = dict(model="cc/m1", slug="cc", uuid="u-1", upstream_model="m1",
                action="set", reason="match", official=10.0)
    base.update(kw)
    return ModelResult(**base)


class TestShape(unittest.TestCase):
    def test_keys_are_unique(self):
        keys = rowview.keys()
        self.assertEqual(len(keys), len(set(keys)))

    def test_every_field_is_documented(self):
        """字段表里每一项都要有一句人话 —— 否则读代码的人还是得去翻引擎。"""
        for f in rowview.FIELDS:
            self.assertTrue(f.note and len(f.note) >= 4, f"字段 {f.key} 没有说明")
            self.assertTrue(f.key[0].islower(), f"键必须是驼峰且小写开头: {f.key}")

    def test_every_dataclass_field_is_either_exposed_or_marked_internal(self):
        """引擎加一个字段，就必须决定"给不给前端看"，不能默默产出没人用。"""
        declared = set(rowview.attrs())
        fields = {f.name for f in dataclasses.fields(ModelResult)}
        self.assertEqual(fields - declared, set(rowview.INTERNAL))
        self.assertEqual(declared & set(rowview.INTERNAL), set())

    def test_project_covers_exactly_the_declared_keys(self):
        self.assertEqual(set(rowview.project(result())), set(rowview.keys()))


class TestValues(unittest.TestCase):
    def test_prices_also_carry_pct_off(self):
        """前端以折扣为主、价格为辅 —— 所以每个价格都要带一个 *PctOff。"""
        r = rowview.project(result(official=10.0, floor=9.0, second=8.0,
                                   ref_price=9.5, market_min=7.0, last_rate=9.2))
        self.assertAlmostEqual(r["floorPctOff"], 10.0)
        self.assertAlmostEqual(r["secondPctOff"], 20.0)
        self.assertAlmostEqual(r["refPctOff"], 5.0)
        self.assertAlmostEqual(r["marketMinPctOff"], 30.0)
        self.assertAlmostEqual(r["lastRatePctOff"], 8.0)

    def test_pct_off_is_none_when_price_is_missing(self):
        r = rowview.project(result(official=10.0))
        self.assertIsNone(r["floorPctOff"])
        self.assertIsNone(r["refPctOff"])

    def test_ratios_are_rounded(self):
        r = rowview.project(result(share=0.123456, util=0.9999999, follow=0.1234567,
                                   sales_rate=1.2345678, pause_gained_pp=0.123456))
        self.assertEqual(r["share"], 0.1235)
        self.assertEqual(r["util"], 1.0)
        self.assertEqual(r["follow"], 0.123)
        self.assertEqual(r["salesRate"], 1.235)
        self.assertEqual(r["pauseGainedPp"], 0.12)

    def test_booleans_survive_rounding(self):
        r = rowview.project(result(capped=True, model_enabled=False, pause_ready=True))
        self.assertIs(r["capped"], True)
        self.assertIs(r["modelEnabled"], False)
        self.assertIs(r["pauseReady"], True)

    def test_derived_rival_over_uses_my_effective_supply(self):
        self.assertEqual(rowview.project(result(rival_units=30, my_units=10))["rivalOver"], 3.0)
        self.assertIsNone(rowview.project(result(rival_units=30, my_units=0))["rivalOver"])


class TestPatch(unittest.TestCase):
    def test_patch_returns_a_new_row(self):
        row = rowview.project(result())
        out = rowview.patch(row, {"reasonText": "已经改了", "written": True})
        self.assertEqual(out["reasonText"], "已经改了")
        self.assertIs(out["written"], True)
        self.assertEqual(row["reasonText"], "")          # 原行不动
        self.assertIs(row["written"], False)

    def test_unknown_key_is_rejected_loudly(self):
        """写错列名必须当场炸 —— 静默多一个键就是又一次「契约漂移」。"""
        with self.assertRaises(KeyError):
            rowview.patch(rowview.project(result()), {"myPctoff": 90.0})

    def test_unknown_key_in_contract_is_rejected(self):
        with self.assertRaises(KeyError):
            rowview.require(["model", "no_such_column"])


class TestGolden(unittest.TestCase):
    """契约文件是这套东西的地基：改字段必须先改 golden，改完两边都被盯住。"""

    def test_golden_file_matches_the_table(self):
        self.assertTrue(GOLDEN.exists(), f"缺契约文件，跑 `python -m inferhub_pricer.rowview` 生成 {GOLDEN}")
        got = json.loads(GOLDEN.read_text(encoding="utf-8"))
        self.assertEqual(got, rowview.contract(),
                         "字段表和 golden 不一致：改了字段就重新生成 golden")

    def test_typescript_row_matches_the_contract(self):
        """TS 的 Row 接口必须和字段表逐键相等 —— 手写接口漏一列就当场失败。"""
        src = TYPES_TS.read_text(encoding="utf-8")
        block = re.search(r"export interface Row \{(.*?)\n\}", src, re.S)
        self.assertIsNotNone(block, "types.ts 里找不到 export interface Row")
        ts_keys = set(re.findall(r"^\s{2}(\w+)\??:", block.group(1), re.M))
        self.assertEqual(ts_keys, set(rowview.keys()),
                         "types.ts 的 Row 与 rowview 字段表不一致")


if __name__ == "__main__":
    unittest.main(verbosity=2)
