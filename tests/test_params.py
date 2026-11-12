# -*- coding: utf-8 -*-
"""参数层测试：默认值 / 合并 / 校验 / 前端 schema。"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from inferhub_pricer.params import (BY_KEY, SPECS, defaults, model_selected, resolve, schema,
                       validate_patch)


class TestDefaults(unittest.TestCase):
    def test_every_spec_has_default(self):
        d = defaults()
        for spec in SPECS:
            self.assertIn(spec.key, d)

    def test_defaults_are_deep_copied(self):
        a = defaults()
        a["only_models"].append("x")
        a["model_overrides"]["m"] = {"max_pct_off": 90}
        b = defaults()
        self.assertEqual(b["only_models"], [])
        self.assertEqual(b["model_overrides"], {})

    def test_key_numbers(self):
        d = defaults()
        self.assertEqual(d["supply_metric"], "floor")
        self.assertEqual(d["match_floor_units_max"], 3)
        self.assertEqual(d["max_pct_off"], 99.0)
        self.assertEqual(d["transport"], "auto")
        self.assertIsNone(d["no_competitor_pct_off"])
        self.assertTrue(d["dry_run"])


class TestResolve(unittest.TestCase):
    def test_layers(self):
        cfg = {"undercut_pct": 2.0, "model_overrides": {"cc/x": {"undercut_pct": 3.0}}}
        base = resolve(cfg, "cc/y")
        self.assertEqual(base["undercut_pct"], 2.0)
        over = resolve(cfg, "cc/x", cfg["model_overrides"]["cc/x"])
        self.assertEqual(over["undercut_pct"], 3.0)

    def test_unknown_keys_ignored(self):
        p = resolve({"nonsense": 1}, "cc/x")
        self.assertNotIn("nonsense", p)

    def test_min_price_abs_table(self):
        cfg = {"min_price_abs": {"cc/x": 0.05, "*": 0.01}}
        self.assertAlmostEqual(resolve(cfg, "cc/x")["min_price_abs"], 0.05)
        self.assertAlmostEqual(resolve(cfg, "cc/y")["min_price_abs"], 0.01)

    def test_min_price_abs_number_and_override(self):
        cfg = {"min_price_abs": 0.02}
        self.assertAlmostEqual(resolve(cfg, "cc/x")["min_price_abs"], 0.02)
        over = {"min_price_abs": {"cc/x": 0.3}}
        self.assertAlmostEqual(resolve(cfg, "cc/x", over)["min_price_abs"], 0.3)
        self.assertAlmostEqual(resolve(cfg, "cc/z", over)["min_price_abs"], 0.02)


class TestValidate(unittest.TestCase):
    def test_types(self):
        r = validate_patch({"interval_seconds": "600", "undercut_pct": 1, "dry_run": 0})
        self.assertFalse(r.errors)
        self.assertEqual(r.applied["interval_seconds"], 600)
        self.assertIsInstance(r.applied["undercut_pct"], float)
        self.assertIs(r.applied["dry_run"], False)

    def test_range(self):
        for patch in ({"max_pct_off": 12}, {"interval_seconds": 5},
                      {"max_requests_per_minute": 999}, {"max_step_pp": 0}):
            r = validate_patch(patch)
            self.assertTrue(r.errors, patch)
            with self.assertRaises(ValueError):
                r.raise_if_invalid()

    def test_select(self):
        self.assertIn("supply_metric", validate_patch({"supply_metric": "nope"}).errors[0])
        self.assertEqual(validate_patch({"supply_metric": "tier"}).applied["supply_metric"], "tier")

    def test_list_from_string(self):
        r = validate_patch({"only_models": "cc/*, kiro/*  cbcn/*"})
        self.assertEqual(r.applied["only_models"], ["cc/*", "kiro/*", "cbcn/*"])

    def test_unknown_and_readonly_rejected(self):
        r = validate_patch({"bogus": 1, "log_file": "x.log"})
        self.assertEqual(sorted(r.rejected), ["bogus", "log_file"])
        self.assertEqual(r.applied, {})

    def test_masked_key_ignored(self):
        r = validate_patch({"api_key": "sk-airo-****"})
        self.assertEqual(r.applied, {})
        self.assertFalse(r.errors)
        self.assertEqual(validate_patch({"api_key": "sk-real"}).applied["api_key"], "sk-real")

    def test_nullable_float(self):
        self.assertIsNone(validate_patch({"no_competitor_pct_off": ""}).applied["no_competitor_pct_off"])
        self.assertEqual(validate_patch({"no_competitor_pct_off": 70}).applied["no_competitor_pct_off"], 70.0)

    def test_cross_check(self):
        r = validate_patch({"min_pct_off": 95}, base={"max_pct_off": 90.0})
        self.assertTrue(r.errors)

    def test_map(self):
        self.assertEqual(validate_patch({"model_overrides": {"cc/x": {"a": 1}}}).applied["model_overrides"],
                         {"cc/x": {"a": 1}})
        self.assertTrue(validate_patch({"model_overrides": [1, 2]}).errors)


class TestSelectAndSchema(unittest.TestCase):
    def test_model_selected(self):
        cfg = {"only_models": ["cc/*"], "exclude_models": ["cc/bad*"]}
        self.assertTrue(model_selected(cfg, "cc/opus"))
        self.assertFalse(model_selected(cfg, "cc/bad-1"))
        self.assertFalse(model_selected(cfg, "kiro/x"))
        self.assertTrue(model_selected({}, "anything"))

    def test_schema(self):
        s = schema()
        keys = {f["key"] for f in s["fields"]}
        self.assertIn("supply_metric", keys)
        self.assertIn("max_pct_off", keys)
        self.assertIn("api_key", keys)
        self.assertNotIn("log_file", keys)         # 只读项不给 UI
        self.assertEqual([g["id"] for g in s["groups"]][0], "connection")
        field = next(f for f in s["fields"] if f["key"] == "supply_metric")
        self.assertEqual(len(field["options"]), 4)
        self.assertTrue(next(f for f in s["fields"] if f["key"] == "api_key")["secret"])
        for f in s["fields"]:
            self.assertIn(f["group"], {g["id"] for g in s["groups"]})
            self.assertIn(f["kind"], {"int", "float", "float?", "bool", "str", "select", "list", "map"})
        self.assertEqual(set(BY_KEY), {spec.key for spec in SPECS})


if __name__ == "__main__":
    unittest.main(verbosity=2)
