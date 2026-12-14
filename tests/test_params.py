# -*- coding: utf-8 -*-
"""参数层测试：默认值、三层合并、单模型最高出价、校验、schema。"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from inferhub_pricer.params import (BY_KEY, CORE_KEYS, SPECS, defaults,   # noqa: E402
                                    effective_max_pct, fill_defaults,
                                    model_selected, prune, resolve, schema,
                                    validate_patch)


class TestSpecs(unittest.TestCase):
    def test_no_strategy_knobs(self):
        """策略是固定的三条规则，参数表里不许再出现"策略旋钮"。"""
        forbidden = {"rival_over_pct", "undercut_pct", "tie_band_pct", "deadband_pct",
                     "max_step_pp", "no_competitor_pct_off", "low_quota_pct",
                     "dump_outlier_ratio", "price_basis", "manage_unlisted",
                     "skip_when_no_capacity"}
        self.assertFalse(forbidden & set(BY_KEY), forbidden & set(BY_KEY))

    def test_strategy_combo_is_a_core_knob(self):
        """策略组合（目标 × 策略 × 幅度）是核心参数：它决定挂价落在哪一格。"""
        from inferhub_pricer.params import BY_KEY
        self.assertEqual(BY_KEY["strategy_target"].group, "core")
        self.assertEqual([k for k, _ in BY_KEY["strategy_target"].options],
                         ["high", "ref", "low"])
        self.assertEqual([k for k, _ in BY_KEY["strategy_action"].options],
                         ["raise", "match", "cut"])
        self.assertEqual([k for k, _ in BY_KEY["strategy_unit"].options],
                         ["pct", "tier"])
        self.assertEqual(BY_KEY["strategy_target"].default, "ref")
        self.assertEqual(BY_KEY["strategy_action"].default, "match")
        self.assertEqual(BY_KEY["strategy_unit"].default, "pct")

    def test_core_is_small(self):
        """核心参数只该跟"钱"有关：演练/自动跑/策略组合/熔断/主力门槛/底价/砸价线，不许再加。"""
        self.assertLessEqual(len(CORE_KEYS), 13)
        for key in ("dry_run", "auto_run", "strategy_target", "strategy_action",
                    "strategy_unit", "halt_streak", "ref_min_pct_of_mine",
                    "ref_min_units",
                    "min_price_pct_of_official", "suspicious_price_pct_of_official"):
            self.assertIn(key, CORE_KEYS)
        # AI 已经整层移除
        self.assertNotIn("ai_enabled", BY_KEY)
        self.assertNotIn("ai_prompt", BY_KEY)

    def test_halt_streak_is_a_core_knob(self):
        """熔断阈值可设：0 = 不熔断，默认 12，范围 0..1000。"""
        spec = BY_KEY["halt_streak"]
        self.assertEqual(spec.group, "core")
        self.assertEqual(spec.default, 12)
        self.assertEqual(spec.minimum, 0)
        self.assertEqual(spec.maximum, 1000)
        self.assertEqual(validate_patch({"halt_streak": 0}).applied["halt_streak"], 0)
        self.assertEqual(validate_patch({"halt_streak": 3}).applied["halt_streak"], 3)
        self.assertTrue(validate_patch({"halt_streak": -1}).errors)
        self.assertTrue(validate_patch({"halt_streak": 1001}).errors)

    def test_ref_thresholds_are_core_knobs(self):
        """主力识别门槛可设：占我的 %（默认 33.3，0=关闭）或绝对家数（默认 0=关闭）。"""
        pct = BY_KEY["ref_min_pct_of_mine"]
        units = BY_KEY["ref_min_units"]
        self.assertEqual((pct.group, units.group), ("core", "core"))
        self.assertEqual(pct.default, 33.3)
        self.assertEqual(units.default, 0)
        self.assertEqual(validate_patch({"ref_min_pct_of_mine": 0}).applied["ref_min_pct_of_mine"], 0)
        self.assertEqual(validate_patch({"ref_min_units": 50}).applied["ref_min_units"], 50)
        self.assertTrue(validate_patch({"ref_min_pct_of_mine": -1}).errors)
        self.assertTrue(validate_patch({"ref_min_units": -1}).errors)

    def test_total_count_stays_small(self):
        self.assertLessEqual(len(SPECS), 32)

    def test_the_discount_range_has_both_ends(self):
        """折扣范围 = 最低折扣 + 最高折扣（用户可设），且不能设反。"""
        self.assertLess(float(BY_KEY["min_pct_off"].default),
                        float(BY_KEY["max_pct_off"].default))
        bad = validate_patch({"min_pct_off": 90.0, "max_pct_off": 80.0}, {"max_pct_off": 98.0})
        self.assertTrue(any("最低折扣" in e for e in bad.errors), bad.errors)

    def test_per_model_range_resolves_min_and_max(self):
        """单模型覆盖（精确名优先于通配符）同时管最低和最高两端。"""
        cfg = {"max_pct_off": 99.0, "min_pct_off": 50.0,
               "model_max_pct_off": {"cc/*": 97.0, "cc/m1": 95.0},
               "model_min_pct_off": {"cc/*": 60.0, "cc/m1": 70.0}}
        p = resolve(cfg, "cc/m1")
        self.assertEqual((p["min_pct_off"], p["max_pct_off"]), (70.0, 95.0))
        p2 = resolve(cfg, "cc/m2")
        self.assertEqual((p2["min_pct_off"], p2["max_pct_off"]), (60.0, 97.0))
        p3 = resolve(cfg, "dd/m3")
        self.assertEqual((p3["min_pct_off"], p3["max_pct_off"]), (50.0, 99.0))

    def test_per_model_max_exists(self):
        self.assertIn("model_max_pct_off", BY_KEY)
        self.assertEqual(BY_KEY["model_max_pct_off"].kind, "map")

    def test_recheck_knob_exists(self):
        self.assertIn("recheck_minutes", BY_KEY)

    def test_defaults_are_deep_copied(self):
        a, b = defaults(), defaults()
        a["only_models"].append("x")
        self.assertEqual(b["only_models"], [])

    def test_fill_defaults(self):
        cfg = fill_defaults({"api_key": "k"})
        self.assertEqual(cfg["api_key"], "k")
        self.assertIs(cfg["dry_run"], True)
        self.assertEqual(cfg["max_pct_off"], 98.0)


class TestResolve(unittest.TestCase):
    def test_layers(self):
        cfg = {"max_pct_off": 95.0}
        self.assertAlmostEqual(resolve(cfg, "cc/x")["max_pct_off"], 95.0)
        over = {"max_pct_off": 99.0}
        self.assertAlmostEqual(resolve(cfg, "cc/x", over)["max_pct_off"], 99.0)

    def test_model_max_table(self):
        cfg = {"max_pct_off": 90.0,
               "model_max_pct_off": {"cc/x": 99.9, "*": 96.0}}
        self.assertAlmostEqual(resolve(cfg, "cc/x")["max_pct_off"], 99.9)   # 精确名优先
        self.assertAlmostEqual(resolve(cfg, "cc/y")["max_pct_off"], 96.0)   # 通配符
        self.assertAlmostEqual(resolve({"max_pct_off": 90.0}, "cc/y")["max_pct_off"], 90.0)

    def test_model_max_is_clamped_to_platform(self):
        cfg = {"model_max_pct_off": {"cc/x": 200}}
        self.assertAlmostEqual(resolve(cfg, "cc/x")["max_pct_off"], 99.9)

    def test_prune_drops_stale_keys(self):
        clean, stale = prune({"max_pct_off": 98.0, "rival_over_pct": 50.0, "nope": 1})
        self.assertEqual(clean, {"max_pct_off": 98.0})
        self.assertCountEqual(stale, ["rival_over_pct", "nope"])

    def test_model_selected(self):
        self.assertTrue(model_selected({}, "cc/x"))
        self.assertTrue(model_selected({"only_models": ["cc/*"]}, "cc/x"))
        self.assertFalse(model_selected({"only_models": ["aa/*"]}, "cc/x"))
        self.assertFalse(model_selected({"exclude_models": ["cc/*"]}, "cc/x"))


class TestEffectiveMax(unittest.TestCase):
    """界面要能一眼看出「这个上限是我单独给它开的，还是全局都是这个数」。"""

    def test_global(self):
        self.assertEqual(effective_max_pct({"max_pct_off": 98.0}, "cc/x"), (98.0, "global"))

    def test_per_model(self):
        cfg = {"max_pct_off": 98.0, "model_max_pct_off": {"cc/x": 99.9}}
        self.assertEqual(effective_max_pct(cfg, "cc/x"), (99.9, "model"))
        self.assertEqual(effective_max_pct(cfg, "cc/y"), (98.0, "global"))

    def test_wildcard_counts_as_model(self):
        cfg = {"max_pct_off": 98.0, "model_max_pct_off": {"cc/*": 99.5}}
        self.assertEqual(effective_max_pct(cfg, "cc/x"), (99.5, "model"))

    def test_clamped_to_platform(self):
        cfg = {"max_pct_off": 98.0, "model_max_pct_off": {"cc/x": 200}}
        self.assertEqual(effective_max_pct(cfg, "cc/x"), (99.9, "model"))

    def test_garbage_table_is_ignored(self):
        self.assertEqual(effective_max_pct({"max_pct_off": 97.0, "model_max_pct_off": []}, "cc/x"),
                         (97.0, "global"))


class TestValidate(unittest.TestCase):
    def test_coerce(self):
        r = validate_patch({"interval_seconds": "600", "max_pct_off": "97.5", "dry_run": 0})
        self.assertEqual(r.errors, [])
        self.assertIsInstance(r.applied["interval_seconds"], int)
        self.assertIsInstance(r.applied["max_pct_off"], float)
        self.assertIs(r.applied["dry_run"], False)

    def test_out_of_range(self):
        for bad in ({"max_requests_per_minute": 999}, {"max_pct_off": 20}):
            self.assertTrue(validate_patch(bad).errors, bad)

    def test_unknown_key_rejected_not_error(self):
        r = validate_patch({"bogus": 1, "max_pct_off": 97.0})
        self.assertEqual(r.rejected, ["bogus"])
        self.assertEqual(r.errors, [])

    def test_map_and_list(self):
        r = validate_patch({"model_max_pct_off": {"cc/x": 99.9}, "only_models": "cc/* aa/*"})
        self.assertEqual(r.errors, [])
        self.assertEqual(r.applied["only_models"], ["cc/*", "aa/*"])

    def test_select_validated(self):
        bad = validate_patch({"transport": "nope"})
        self.assertTrue(bad.errors)
        good = validate_patch({"transport": "curl"})
        self.assertEqual(good.applied["transport"], "curl")

    def test_masked_secret_is_ignored(self):
        r = validate_patch({"api_key": "sk-****abcd"})
        self.assertNotIn("api_key", r.applied)


class TestSchema(unittest.TestCase):
    def test_schema_shape(self):
        s = schema()
        keys = {f["key"] for f in s["fields"]}
        # 折扣范围（最高/最低折扣 + 单模型覆盖）已搬到「挂单决策」页统一设置，不再出现在参数面板
        self.assertNotIn("max_pct_off", keys)
        self.assertNotIn("min_pct_off", keys)
        self.assertNotIn("model_max_pct_off", keys)
        self.assertIn("strategy_target", keys)
        self.assertIn("strategy_action", keys)
        self.assertIn("strategy_unit", keys)
        self.assertIn("proxy_url", keys)
        self.assertNotIn("ai_enabled", keys)
        self.assertIn("api_key", keys)
        self.assertNotIn("log_file", keys)          # 只读项不给前端
        self.assertEqual([g["id"] for g in s["groups"]], ["core", "advanced"])


if __name__ == "__main__":
    unittest.main()
