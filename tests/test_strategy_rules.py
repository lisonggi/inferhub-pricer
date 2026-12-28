# -*- coding: utf-8 -*-
"""条件策略：校验 / 匹配顺序 / 三级作用域 / 冲突提示 / 决策集成。"""
from __future__ import annotations

import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import inferhub_pricer as ih
from inferhub_pricer import control, params, strategy
from inferhub_pricer import strategy_rules as rules
from inferhub_pricer.pricing import Context, Policy, Pricing, Tick
from inferhub_pricer.store import Store
from tests.facts import make_est, make_facts
from tests.fake_platform import FakeHub

LOG = ih.Log(None, verbose=False)


class TestRuleValidation(unittest.TestCase):
    def test_normalizes_value_and_keeps_order(self):
        raw = [
            {"when": {"market": "low", "op": "lt", "value": 89.95},
             "then": {"target": "low", "action": "cut", "unit": "pct"}},
            {"when": {"market": "ref", "op": "between", "min": 85, "max": 90},
             "then": {"target": "ref", "action": "match", "unit": "tier"}},
        ]
        out = rules.normalize_rules(raw)
        self.assertEqual(out[0]["when"], {"market": "low", "op": "lt", "value": 90.0})
        self.assertEqual(out[1]["when"], {"market": "ref", "op": "between",
                                          "min": 85.0, "max": 90.0})
        self.assertEqual(out[1]["then"], {"target": "ref", "action": "match", "unit": "tier"})

    def test_bad_rules_are_rejected_with_rule_number(self):
        cases = [
            {"when": {"market": "nope", "op": "lt", "value": 90},
             "then": {"target": "low", "action": "cut", "unit": "pct"}},
            {"when": {"market": "low", "op": "nope", "value": 90},
             "then": {"target": "low", "action": "cut", "unit": "pct"}},
            {"when": {"market": "low", "op": "lt", "value": 20},
             "then": {"target": "low", "action": "cut", "unit": "pct"}},
            {"when": {"market": "low", "op": "between", "min": 90, "max": 85},
             "then": {"target": "low", "action": "cut", "unit": "pct"}},
            {"when": {"market": "low", "op": "lt", "value": 90},
             "then": {"target": "low", "action": "yolo", "unit": "pct"}},
        ]
        for bad in cases:
            with self.assertRaises(ValueError) as ctx:
                rules.normalize_rules([bad])
            self.assertIn("第 1 条", str(ctx.exception))

    def test_normalizes_count_rules_per_tier(self):
        raw = [
            {"when": {"market": "ref", "metric": "count", "op": "gte", "value": 100.0},
             "then": {"target": "ref", "action": "cut", "unit": "pct"}},
            {"when": {"market": "low", "metric": "count", "op": "between",
                      "min": 1, "max": 10},
             "then": {"target": "low", "action": "match", "unit": "tier"}},
            # v7.14.0 旧写法（没有档位）：迁移成主力档的数量条件，避免整份规则失效
            {"when": {"market": "count", "op": "gte", "value": 5},
             "then": {"target": "ref", "action": "cut", "unit": "pct"}},
        ]
        out = rules.normalize_rules(raw)
        self.assertEqual(out[0]["when"], {"market": "ref", "metric": "count",
                                          "op": "gte", "value": 100})
        self.assertEqual(out[1]["when"], {"market": "low", "metric": "count",
                                          "op": "between", "min": 1, "max": 10})
        self.assertEqual(out[2]["when"], {"market": "ref", "metric": "count",
                                          "op": "gte", "value": 5})
        self.assertIsInstance(out[0]["when"]["value"], int)

    def test_bad_count_rules_are_rejected(self):
        bads = [
            {"market": "ref", "metric": "count", "op": "gte", "value": -1},
            {"market": "ref", "metric": "count", "op": "gte", "value": 1.5},
            {"market": "ref", "metric": "count", "op": "gte", "value": "abc"},
            {"market": "ref", "metric": "count", "op": "between", "min": 5, "max": 2},
            {"market": "ref", "metric": "count", "op": "gt", "value": True},
            {"market": "ref", "metric": "total", "op": "gte", "value": 5},
        ]
        for when in bads:
            with self.assertRaises(ValueError) as ctx:
                rules.normalize_rules([{"when": when,
                                        "then": {"target": "low", "action": "cut",
                                                 "unit": "pct"}}])
            self.assertIn("第 1 条", str(ctx.exception))

    def test_config_shape_and_whitelist(self):
        out = rules.normalize_config({
            "global": [],
            "upstreams": {"cbcn": []},
            "models": {"cbcn/m1": [
                {"when": {"market": "high", "op": "gt", "value": 80},
                 "then": "ref:cut:pct"}]},
            "model_default": {"cbcn/*": "ref:match:pct"},
        })
        self.assertEqual(out["upstreams"], {"cbcn": []})
        self.assertEqual(out["model_default"], {"cbcn/*": "ref:match:pct"})
        with self.assertRaises(ValueError):
            rules.normalize_config({"bogus": []})


class TestRuleMatching(unittest.TestCase):
    MARKET = {"low": 90.0, "ref": 88.0, "high": 80.5}

    def _rule(self, market, op, **kw):
        when = {"market": market, "op": op, **kw}
        return rules.normalize_rule({"when": when,
                                     "then": {"target": "low", "action": "cut", "unit": "pct"}})

    def test_all_operators(self):
        self.assertTrue(rules.rule_matches(self._rule("low", "gt", value=89.9), self.MARKET))
        self.assertTrue(rules.rule_matches(self._rule("low", "gte", value=90.0), self.MARKET))
        self.assertFalse(rules.rule_matches(self._rule("low", "lt", value=90.0), self.MARKET))
        self.assertTrue(rules.rule_matches(self._rule("low", "lte", value=90.0), self.MARKET))
        self.assertTrue(rules.rule_matches(self._rule("low", "eq", value=90.0), self.MARKET))
        self.assertTrue(rules.rule_matches(
            self._rule("low", "between", min=89.9, max=90.0), self.MARKET))
        self.assertFalse(rules.rule_matches(
            self._rule("low", "between", min=90.1, max=92.0), self.MARKET))

    def test_each_market_dimension_reads_its_own_price(self):
        self.assertTrue(rules.rule_matches(self._rule("ref", "eq", value=88.0), self.MARKET))
        self.assertTrue(rules.rule_matches(self._rule("high", "eq", value=80.5), self.MARKET))
        self.assertFalse(rules.rule_matches(self._rule("high", "lt", value=80.0), self.MARKET))

    def test_missing_market_value_never_matches(self):
        self.assertFalse(rules.rule_matches(
            self._rule("high", "gte", value=50.0), {"low": 90.0, "ref": 88.0}))
        self.assertFalse(rules.rule_matches(
            self._rule("ref", "gte", metric="count", value=1), self.MARKET))

    def test_count_dimension_all_operators_and_zero(self):
        market = {**self.MARKET, "low_count": 3, "ref_count": 7, "high_count": 1}
        self.assertTrue(rules.rule_matches(
            self._rule("ref", "gt", metric="count", value=6), market))
        self.assertFalse(rules.rule_matches(
            self._rule("ref", "gt", metric="count", value=7), market))
        self.assertTrue(rules.rule_matches(
            self._rule("ref", "gte", metric="count", value=7), market))
        self.assertTrue(rules.rule_matches(
            self._rule("ref", "lt", metric="count", value=8), market))
        self.assertFalse(rules.rule_matches(
            self._rule("ref", "lt", metric="count", value=7), market))
        self.assertTrue(rules.rule_matches(
            self._rule("ref", "lte", metric="count", value=7), market))
        self.assertTrue(rules.rule_matches(
            self._rule("ref", "eq", metric="count", value=7), market))
        self.assertTrue(rules.rule_matches(
            self._rule("ref", "between", metric="count", min=7, max=7), market))
        self.assertFalse(rules.rule_matches(
            self._rule("ref", "between", metric="count", min=8, max=10), market))
        # 各档人数互相独立：low_count=3，不是 ref_count=7
        self.assertTrue(rules.rule_matches(
            self._rule("low", "eq", metric="count", value=3), market))
        self.assertFalse(rules.rule_matches(
            self._rule("low", "eq", metric="count", value=7), market))
        zero = {**self.MARKET, "low_count": 0, "ref_count": 0, "high_count": 0}
        self.assertTrue(rules.rule_matches(
            self._rule("ref", "eq", metric="count", value=0), zero))
        self.assertTrue(rules.rule_matches(
            self._rule("ref", "lt", metric="count", value=1), zero))

    def test_first_match_wins(self):
        r1 = self._rule("low", "gte", value=85.0)
        r2 = self._rule("low", "gte", value=89.0)
        idx, hit = rules.match_rules([r1, r2], self.MARKET)
        self.assertEqual(idx, 0)
        self.assertEqual(hit, r1)
        r3 = self._rule("low", "lt", value=50.0)
        idx2, _ = rules.match_rules([r3, r2], self.MARKET)
        self.assertEqual(idx2, 1)


class TestConflicts(unittest.TestCase):
    def _r(self, market, op, **kw):
        return rules.normalize_rule({"when": {"market": market, "op": op, **kw},
                                     "then": {"target": "ref", "action": "match", "unit": "pct"}})

    def test_overlap_on_same_market_is_reported_with_priority(self):
        items = [self._r("low", "lt", value=90.0), self._r("low", "gte", value=85.0)]
        warns = rules.conflicts(items)
        self.assertEqual(len(warns), 1)
        self.assertEqual((warns[0]["a"], warns[0]["b"]), (1, 2))
        self.assertIn("第 1 条优先", warns[0]["text"])

    def test_touching_boundaries_and_other_markets_do_not_conflict(self):
        items = [self._r("low", "lt", value=85.0), self._r("low", "gte", value=85.0),
                 self._r("ref", "gte", value=85.0)]
        self.assertEqual(rules.conflicts(items), [])

    def test_count_conflicts_are_reported_and_price_does_not_mix(self):
        items = [
            self._r("ref", "gte", metric="count", value=5),
            self._r("ref", "between", metric="count", min=1, max=8),
            self._r("ref", "lt", metric="count", value=1),
            self._r("ref", "gte", value=50.0),
        ]
        warns = rules.conflicts(items)
        self.assertEqual(len(warns), 1)
        self.assertEqual((warns[0]["a"], warns[0]["b"]), (1, 2))
        self.assertIn("第 1 条优先", warns[0]["text"])
        self.assertEqual(rules.conflicts([
            self._r("ref", "lt", metric="count", value=5),
            self._r("ref", "gte", metric="count", value=5),
        ]), [])
        self.assertEqual(rules.conflicts([
            self._r("ref", "gte", metric="count", value=5),
            self._r("low", "gte", metric="count", value=5),
        ]), [])


class TestScopesAndDefaults(unittest.TestCase):
    def _rule(self, market="low", op="lt", value=90.0, target="low", action="cut", unit="pct"):
        return {"when": {"market": market, "op": op, "value": value},
                "then": {"target": target, "action": action, "unit": unit}}

    def _cfg(self):
        return {
            "strategy_target": "ref", "strategy_action": "match", "strategy_unit": "pct",
            "upstream_strategy": {"oc": "low:cut:pct"},
            "strategy_rules": {
                "global": [self._rule(value=90.0, target="low", action="cut")],
                "upstreams": {"oc": [self._rule(value=80.0, target="high", action="raise")]},
                "models": {"cc/m1": [self._rule(op="gte", value=95.0,
                                                 target="ref", action="match")]},
                "model_default": {"cc/m1": "high:raise:tier", "cc/*": "low:cut:pct"},
            },
        }

    def test_model_rule_beats_upstream_and_global(self):
        res = strategy.resolve_for(self._cfg(), "cc", "cc/m1", {"low": 96.0})
        self.assertEqual(res["source"], "model")
        self.assertEqual(res["ruleIndex"], 1)
        self.assertEqual(res["combo"], {"strategy_target": "ref",
                                        "strategy_action": "match",
                                        "strategy_unit": "pct"})

    def test_model_default_combo_when_no_rule_matches(self):
        res = strategy.resolve_for(self._cfg(), "cc", "cc/m1", {"low": 70.0})
        self.assertEqual(res["source"], "model")
        self.assertIsNone(res["ruleIndex"])
        self.assertEqual(res["combo"], {"strategy_target": "high",
                                        "strategy_action": "raise",
                                        "strategy_unit": "tier"})

    def test_upstream_rule_and_default(self):
        res = strategy.resolve_for(self._cfg(), "oc", "oc/m2", {"low": 75.0})
        self.assertEqual(res["source"], "upstream")
        self.assertEqual(res["ruleIndex"], 1)
        self.assertEqual(res["combo"]["strategy_target"], "high")
        # 上游规则没命中 -> 用上游默认组合；不会掉回全局规则（全局那条 lt 90 在 85 本来会命中）
        res2 = strategy.resolve_for(self._cfg(), "oc", "oc/m2", {"low": 85.0})
        self.assertEqual(res2["source"], "upstream")
        self.assertIsNone(res2["ruleIndex"])
        self.assertEqual(res2["combo"], {"strategy_target": "low",
                                         "strategy_action": "cut",
                                         "strategy_unit": "pct"})

    def test_global_rule_and_wildcard_default(self):
        res = strategy.resolve_for(self._cfg(), "cc", "cc/m2", {"low": 80.0})
        self.assertEqual(res["source"], "global")
        self.assertEqual(res["ruleIndex"], 1)
        self.assertEqual(res["combo"]["strategy_action"], "cut")
        # 通配符默认组合：规则没命中时用 cc/* 的 low:cut:pct（覆盖全局 ref:match:pct）
        cfg = self._cfg()
        cfg["strategy_rules"]["global"] = []
        res2 = strategy.resolve_for(cfg, "cc", "cc/m2", {"low": 80.0})
        self.assertEqual(res2["source"], "model")
        self.assertEqual(res2["combo"], {"strategy_target": "low",
                                         "strategy_action": "cut",
                                         "strategy_unit": "pct"})

    def test_empty_rule_list_blocks_inheritance(self):
        cfg = self._cfg()
        cfg["strategy_rules"]["models"]["cc/m1"] = []
        res = strategy.resolve_for(cfg, "cc", "cc/m1", {"low": 96.0})
        self.assertEqual(res["ruleIndex"], None)
        self.assertEqual(res["source"], "model")          # 默认组合仍是模型的
        cfg["strategy_rules"]["model_default"].pop("cc/m1")
        cfg["strategy_rules"]["model_default"].pop("cc/*")
        res2 = strategy.resolve_for(cfg, "cc", "cc/m1", {"low": 96.0})
        self.assertEqual(res2["ruleIndex"], None)
        self.assertEqual(res2["combo"], {"strategy_target": "ref",
                                         "strategy_action": "match",
                                         "strategy_unit": "pct"})

    def test_settings_payload_has_scopes_and_effective_rules(self):
        out = strategy.settings(self._cfg(), ["cc", "oc"],
                                {"cc/m1": "cc", "oc/m2": "oc"})
        self.assertEqual(out["global"]["comboLabel"], "主力档·同价·0.1pp")
        self.assertTrue(out["upstreams"]["oc"]["ownRules"])
        self.assertEqual(out["upstreams"]["oc"]["rulesSource"], "upstream")
        self.assertTrue(out["models"]["cc/m1"]["ownRules"])
        self.assertEqual(out["models"]["cc/m1"]["rulesSource"], "model")
        self.assertEqual(out["models"]["cc/m1"]["parentCombo"]["strategy_target"], "ref")


class TestDecisionIntegration(unittest.TestCase):
    """和真实决策链一起跑：条件策略 → 选组合 → 锚点 → 折扣范围夹住。"""

    def _decide(self, cfg, facts):
        p = params.resolve(cfg, facts.model)
        market = control.market_pcts(facts)
        resolved = strategy.resolve_for(cfg, "cc", facts.model, market)
        p.update(resolved["combo"])
        d = control.decide(facts, make_est(facts.model), p)
        return d, resolved

    def test_bot_undercut_within_range_then_stop_at_cap(self):
        """对手最低价 90% / 最高折扣 89.9%：范围外不追，夹在 89.9% 封顶不动。"""
        cfg = {
            "strategy_target": "ref", "strategy_action": "match", "strategy_unit": "pct",
            "strategy_rules": {"global": [
                {"when": {"market": "low", "op": "lt", "value": 89.9},
                 "then": {"target": "low", "action": "cut", "unit": "pct"}},
                {"when": {"market": "low", "op": "gte", "value": 89.9},
                 "then": {"target": "low", "action": "match", "unit": "pct"}},
            ]},
        }
        p = {"max_pct_off": 89.9, "min_pct_off": 50.0}
        # 市场最低价 1.0 -> 折扣 90%（9.0? 90 折扣）；我 89.9%
        facts = make_facts(official=10.0, my_pct=89.9, my_live=1,
                           book=((1.01, 1), (1.0, 7), (1.48, 8)))
        d, res = self._decide({**cfg, **p}, facts)
        self.assertEqual(res["ruleIndex"], 2)
        self.assertEqual(d.action, control.HOLD)
        self.assertEqual(d.reason, control.Reason.HOLD_AT_THRESHOLD)
        self.assertTrue(d.capped)
        self.assertIn("89.9", d.reason_text)

        # 对手最低价 1.1 -> 折扣 89.0%（< 89.9）；我 88.0% 更贵 -> 压价一格到 89.1%
        facts2 = make_facts(official=10.0, my_pct=88.0, my_live=1,
                            book=((1.2, 1), (1.1, 7), (1.48, 8)))
        d2, res2 = self._decide({**cfg, **p}, facts2)
        self.assertEqual(res2["ruleIndex"], 1)
        self.assertEqual(d2.action, control.SET)
        self.assertAlmostEqual(d2.target_pct_off, 89.1, places=1)
        self.assertEqual(d2.reason, control.Reason.UNDERCUT)

    def test_high_metric_condition(self):
        cfg = {
            "strategy_target": "ref", "strategy_action": "match", "strategy_unit": "pct",
            "strategy_rules": {"global": [
                {"when": {"market": "high", "op": "gt", "value": 75.0},
                 "then": {"target": "high", "action": "match", "unit": "pct"}},
            ]},
        }
        # 最贵对手价 2.0 -> 折扣 80%（>75）-> 命中；我 4.0 那一档被扣掉
        facts = make_facts(official=10.0, my_pct=60.0, my_live=1,
                           book=((1.8, 1), (2.0, 20), (4.0, 1)))
        d, res = self._decide(cfg, facts)
        self.assertEqual(res["ruleIndex"], 1)
        self.assertAlmostEqual(d.anchor_pct_off, 80.0, places=1)

    def test_opponent_count_condition_is_per_tier_and_per_model(self):
        cfg = {
            "strategy_target": "ref", "strategy_action": "match", "strategy_unit": "pct",
            "strategy_rules": {"global": [
                {"when": {"market": "ref", "metric": "count", "op": "gte", "value": 100},
                 "then": {"target": "ref", "action": "cut", "unit": "pct"}},
                {"when": {"market": "ref", "metric": "count", "op": "lt", "value": 100},
                 "then": {"target": "ref", "action": "match", "unit": "pct"}},
            ]},
        }
        # 我 1 个号在 2.0（80%）：主力档那一档 11-1=10 个对手号 -> 同价
        ten = make_facts(official=10.0, my_pct=80.0, my_live=1,
                         book=((2.0, 11), (4.0, 1)))
        self.assertEqual(control.market_pcts(ten)["ref_count"], 10)
        _, res_ten = self._decide(cfg, ten)
        self.assertEqual(res_ten["ruleIndex"], 2)
        self.assertEqual(res_ten["combo"]["strategy_target"], "ref")
        self.assertEqual(res_ten["combo"]["strategy_action"], "match")
        # 另一个模型：主力档那一档 101-1=100 个对手号 -> 压价
        hundred = make_facts(official=10.0, my_pct=80.0, my_live=1, model="cc/m2",
                             book=((2.0, 101), (4.0, 1)))
        self.assertEqual(control.market_pcts(hundred)["ref_count"], 100)
        _, res_hundred = self._decide(cfg, hundred)
        self.assertEqual(res_hundred["ruleIndex"], 1)
        self.assertEqual(res_hundred["combo"]["strategy_target"], "ref")
        self.assertEqual(res_hundred["combo"]["strategy_action"], "cut")


class TestPricingWiring(unittest.TestCase):
    """Pricing.evaluate 真的走条件策略，并把来源/第几条写进行里。"""

    def _run(self, cfg):
        slug, prefix, uuid = "cc", "cc", "cc-m1"
        points = ((2.0, 50), (4.0, 1))      # 对手 2.0（80%）；4.0 那一档是我
        card = {"id": "card-cc", "slug": slug, "prefix": prefix, "models": [
            {"id": uuid, "upstreamModelId": "m1", "pricePointsIn": list(points),
             "pricePointsOut": [[p * 5, c] for p, c in points],
             "officialIn": "10.0", "officialOut": "50.0", "enabled": True}]}
        row = {"upstreamCatalogModelId": uuid, "upstreamModelId": "m1", "enabled": True,
               "enabledProviderCount": 1, "officialInputPerMtok": "10.0",
               "officialOutputPerMtok": "50.0", "askInputPerMtok": "4.0",
               "askOutputPerMtok": "20.0", "pctOff": 60.0, "maxAskIn": 5.0,
               "maxAskOut": 25.0, "defaultDiscountPct": 100.0, "avgPriceIn": 1.0,
               "modelStatus": "ok", "modality": "text"}
        hub = FakeHub()
        state: dict = {}
        pricing = Pricing(hub, cfg, state, LOG)
        ctx = Context(slug=slug, prefix=prefix,
                      by_uuid={uuid: card["models"][0]},
                      by_upid={"m1": card["models"][0]},
                      market={}, my_live=1, my_total=1, store=Store(state),
                      sales={}, live=False, now=time.time(),
                      tick=Tick(), policy=Policy())
        return pricing.evaluate(row, ctx)

    def test_rule_hit_sets_label_source_and_rule_number(self):
        cfg = {"strategy_target": "ref", "strategy_action": "match", "strategy_unit": "pct",
               "strategy_rules": {"global": [
                   {"when": {"market": "low", "op": "gte", "value": 80.0},
                    "then": {"target": "ref", "action": "cut", "unit": "pct"}},
               ]}}
        r = self._run(cfg)
        self.assertEqual(r.strategy_label, "主力档·压价·0.1pp")
        self.assertEqual(r.strategy_source, "global")
        self.assertEqual(r.strategy_rule, 1)

    def test_model_default_overrides_global_combo(self):
        cfg = {"strategy_target": "ref", "strategy_action": "match", "strategy_unit": "pct",
               "strategy_rules": {"model_default": {"cc/m1": "low:cut:tier"}}}
        r = self._run(cfg)
        self.assertEqual(r.strategy_label, "最便宜档·压价·相邻档")
        self.assertEqual(r.strategy_source, "model")
        self.assertIsNone(r.strategy_rule)

    def test_count_rule_hits_in_pricing(self):
        cfg = {"strategy_target": "ref", "strategy_action": "match", "strategy_unit": "pct",
               "strategy_rules": {"global": [
                   {"when": {"market": "ref", "metric": "count", "op": "gte", "value": 40},
                    "then": {"target": "high", "action": "match", "unit": "pct"}},
               ]}}
        r = self._run(cfg)
        self.assertEqual(r.strategy_label, "最贵档·同价·0.1pp")
        self.assertEqual(r.strategy_source, "global")
        self.assertEqual(r.strategy_rule, 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
