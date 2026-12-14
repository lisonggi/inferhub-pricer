# -*- coding: utf-8 -*-
"""多平台（多 upstream）：档位、账号池、分析、时间线都必须各算各的。

线上就是两个平台：`codebuddy-cn`（156 个号）和 `opencode-go`（1 个号）。
把两边的数加在一起、或者拿一个平台的档位去套另一个，都会直接错到钱上：

  · 账号池：额度不是同一种单位，加在一起既没意义又会误导（ocg 根本没读数）；
  · 卖法：产能和竞争格局完全不同，一个平台设成「抢单」不该把另一个也带下去；
  · 分析：平台的 totals 是全局的，按平台看必须从逐模型行重新汇总。
"""
from __future__ import annotations

import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import inferhub_pricer as ih
from inferhub_pricer import analysis, params, pool as pool_mod, strategy, timeline
from inferhub_pricer.pricing import Context, Policy, Pricing, Tick
from inferhub_pricer.store import MANUAL_LOCK_SECONDS, ManualRecord, Store
from tests.fake_platform import FakeHub

LOG = ih.Log(None, verbose=False)


# ---------------------------------------------------------------------------
# 小工具：一条 upstream 的目录卡 + 我的报价
# ---------------------------------------------------------------------------
def card(slug="cc", prefix="cc", upid="m1", uuid="cc-m1", points=((2.0, 60),)) -> dict:
    return {"id": f"card-{slug}", "slug": slug, "prefix": prefix, "models": [
        {"id": uuid, "upstreamModelId": upid, "pricePointsIn": list(points),
         "pricePointsOut": [[p * 5, c] for p, c in points],
         "officialIn": "10.0", "officialOut": "50.0", "enabled": True}]}


def row(uuid="cc-m1", upid="m1", pct=60.0) -> dict:
    return {
        "upstreamCatalogModelId": uuid, "upstreamModelId": upid, "enabled": True,
        "enabledProviderCount": 1, "officialInputPerMtok": "10.0",
        "officialOutputPerMtok": "50.0",
        "askInputPerMtok": f"{10.0 * (1 - pct / 100.0):.6f}",
        "askOutputPerMtok": f"{50.0 * (1 - pct / 100.0):.6f}",
        "pctOff": pct, "maxAskIn": 5.0, "maxAskOut": 25.0,
        "defaultDiscountPct": 100.0, "avgPriceIn": 1.0, "modelStatus": "ok",
        "modality": "text",
    }


def pool(slugs=(("cc", 3), ("oc", 1))) -> dict:
    return {"upstreams": [{"upstreamSlug": s, "upstreamPrefix": s, "total": n,
                           "routable": n, "avgRemainingPct": 70.0} for s, n in slugs]}


def asks(rows_by_slug) -> dict:
    return {slug: {"upstreamSlug": slug, "providerCount": 1, "asks": rows}
            for slug, rows in rows_by_slug.items()}


class TestPerPlatformStrategy(unittest.TestCase):
    """一个平台设成「抢单」，另一个还是「稳价」—— 同一拍里各按各的来。"""

    def _run(self, slug, prefix, uuid, cfg):
        book = ((2.0, 50), (4.0, 1))       # 对手主力 2.0（80%）；4.0 那一档是我
        hub = FakeHub(market={}, cards=[card(slug, prefix, uuid=uuid, points=book)],
                      pool=pool(((slug, 1),)), asks=asks({slug: [row(uuid=uuid, pct=60.0)]}))
        state: dict = {}
        pricing = Pricing(hub, cfg, state, LOG)
        ctx = Context(slug=slug, prefix=prefix,
                      by_uuid={uuid: card(slug, prefix, uuid=uuid, points=book)["models"][0]},
                      by_upid={uuid.split("-")[-1]: card(slug, prefix, uuid=uuid,
                                                         points=book)["models"][0]},
                      market={}, my_live=1, my_total=1, store=Store(state),
                      sales={}, cooldown=0.0, live=False, now=time.time(),
                      tick=Tick(), policy=Policy())
        return pricing.evaluate(row(uuid=uuid, pct=60.0), ctx)

    def test_each_platform_uses_its_own_combo(self):
        cfg = {"strategy_target": "ref", "strategy_action": "match", "strategy_unit": "pct",
               "upstream_strategy": {"oc": "low:cut:tier"}}
        cc = self._run("cc", "cc", "cc-m1", cfg)
        oc = self._run("oc", "oc", "oc-m1", cfg)
        self.assertEqual(cc.strategy_label, "主力价·同价·折扣")
        self.assertEqual(oc.strategy_label, "最低价·压价·挡位")
        self.assertNotEqual(cc.anchor_pct_off, oc.anchor_pct_off)

    def test_without_an_override_it_follows_the_global_combo(self):
        r = self._run("zz", "zz", "zz-m1",
                      {"strategy_target": "ref", "strategy_action": "cut",
                       "strategy_unit": "pct"})
        self.assertEqual(r.strategy_label, "主力价·压价·折扣")


class TestStrategyChangePerPlatform(unittest.TestCase):
    """换一个平台的策略组合：只记组合，**不动手动价**（手动 > 范围 > 策略）。"""

    def _state(self):
        now = time.time()
        state: dict = {}
        Store(state).put_manual(ManualRecord("cc/m1", 90.0, since=now,
                                             until=now + MANUAL_LOCK_SECONDS))
        Store(state).put_manual(ManualRecord("oc/m1", 90.0, since=now,
                                             until=now + MANUAL_LOCK_SECONDS))
        Store(state).put_strategy_seen(0, {"cc": "ref:match:pct", "oc": "ref:match:pct"})
        return state

    def test_strategy_change_never_unlocks_manual(self):
        state = self._state()
        cfg = {"upstream_strategy": {"oc": "ref:cut:pct"}}
        ups = {"cc": {"prefix": "cc"}, "oc": {"prefix": "oc"}}
        strategy.adopt(Store(state), cfg, ups, LOG)
        manual = state.get("manual") or {}
        self.assertIn("cc/m1", manual)
        self.assertIn("oc/m1", manual, "手动价只按自己的有效期结束，换策略不许覆盖它")

    def test_nothing_changed_keeps_every_lock(self):
        state = self._state()
        cfg = {"strategy_target": "ref", "strategy_action": "match", "strategy_unit": "pct"}
        ups = {"cc": {"prefix": "cc"}, "oc": {"prefix": "oc"}}
        strategy.adopt(Store(state), cfg, ups, LOG)
        self.assertEqual(len(state.get("manual") or {}), 2)

    def test_same_combo_again_keeps_every_lock(self):
        """版本号变了但每个平台的组合都没变 = 用户又点了一次同一档；手动价仍然保留。"""
        state = self._state()
        Store(state).bump_strategy_rev()
        cfg = {"strategy_target": "ref", "strategy_action": "match", "strategy_unit": "pct"}
        ups = {"cc": {"prefix": "cc"}, "oc": {"prefix": "oc"}}
        strategy.adopt(Store(state), cfg, ups, LOG)
        self.assertEqual(len(state.get("manual") or {}), 2)


class TestEffectiveStrategyLookup(unittest.TestCase):
    def test_override_and_default(self):
        cfg = {"upstream_strategy": {"codebuddy-cn": "ref:cut:pct"}}
        self.assertEqual(params.upstream_strategy(cfg, "codebuddy-cn"),
                         {"strategy_target": "ref", "strategy_action": "cut",
                          "strategy_unit": "pct"})
        self.assertIsNone(params.upstream_strategy(cfg, "opencode-go"))
        self.assertEqual(
            params.strategy_by_upstream(cfg, ["codebuddy-cn", "opencode-go"],
                                        {"strategy_target": "ref",
                                         "strategy_action": "match",
                                         "strategy_unit": "pct"}),
            {"codebuddy-cn": {"strategy_target": "ref", "strategy_action": "cut",
                              "strategy_unit": "pct"},
             "opencode-go": {"strategy_target": "ref", "strategy_action": "match",
                             "strategy_unit": "pct"}},
        )

    def test_bad_value_is_rejected_when_saving(self):
        out = params.validate_patch({"upstream_strategy": {"cc": "yolo"}})
        self.assertEqual(out.applied, {})
        self.assertTrue(out.errors)

    def test_valid_value_is_accepted(self):
        out = params.validate_patch({"upstream_strategy": {"cc": "ref:cut:pct"}})
        self.assertEqual(out.applied["upstream_strategy"], {"cc": "ref:cut:pct"})
        self.assertEqual(out.errors, [])

    def test_it_is_not_a_money_knob(self):
        self.assertEqual(params.BY_KEY["upstream_strategy"].group, "advanced")


class TestPoolPerPlatform(unittest.TestCase):
    def _rows(self):
        return [
            {"upstreamSlug": "cc", "enabled": True, "apiKeyCheckStatus": "ok",
             "observedLimitTokens": 1000, "observedUsedTokens": 200},
            {"upstreamSlug": "cc", "enabled": True, "apiKeyCheckStatus": "bad-key",
             "observedLimitTokens": 500, "observedUsedTokens": 500},
            {"upstreamSlug": "oc", "enabled": True, "apiKeyCheckStatus": "ok"},
        ]

    def test_each_platform_carries_its_own_numbers(self):
        out = pool_mod.aggregate(self._rows(), None, now=1.0)
        ups = {u["slug"]: u for u in out["upstreams"]}
        self.assertEqual(ups["cc"]["total"], 2)
        self.assertEqual(ups["cc"]["onsale"], 1)
        self.assertEqual(ups["cc"]["invalid"], 1)
        self.assertEqual(ups["oc"]["total"], 1)
        self.assertIsNone(ups["oc"]["remaining"], "oc 没读数 = None，不是 0")
        # 每个平台还要分得清"哪一类还剩多少"
        self.assertEqual(ups["cc"]["byCat"]["onsale"]["remaining"], 800)
        self.assertEqual(ups["cc"]["byCat"]["invalid"]["remaining"], 0)
        self.assertIsNone(ups["oc"]["byCat"]["onsale"]["remaining"])


class TestAnalysisByPlatform(unittest.TestCase):
    def _payload(self):
        def model(key):
            return {"key": key, "label": key,
                    "reqs": {"24h": 10}, "earnings": {"24h": 1.0},
                    "inputTokens": {"24h": 1000}, "outputTokens": {"24h": 0}}
        return {"upstreams": [{"slug": "cc", "prefix": "cbcn", "models": [model("m1")]},
                              {"slug": "oc", "prefix": "ocg", "models": [model("m2")]}],
                "totals": {"reqs": {"24h": 20}, "usage": {"24h": 2.0}}}

    def test_models_keep_their_upstream(self):
        rows = analysis.models(self._payload(), "24h")
        self.assertEqual({r["upstream"] for r in rows}, {"cc", "oc"})

    def test_summary_from_rows_is_the_platform_total(self):
        rows = [r for r in analysis.models(self._payload(), "24h") if r["upstream"] == "oc"]
        # 平台 totals 是全局的（20 笔 / $2）；按平台看只能从行汇总
        total = analysis.summary(None, "24h", rows)
        self.assertEqual(total["reqs"], 10)
        self.assertAlmostEqual(total["earnings"], 1.0, places=6)


class TestTimelineByPlatform(unittest.TestCase):
    def test_prefix_limits_the_aggregate(self):
        tl = timeline.Timeline(files=(), keep_seconds=3600, clock=lambda: 1000.0)
        # 点要在"现在"之前（时间线按桶取"≤ 桶末尾的最后一个点"，刚好等于 now 的点还没落桶）
        tl.points = {
            "cbcn/m1": [(900.0, 5, None, None, None, None, None, 3)],
            "ocg/m1": [(900.0, 7, None, None, None, None, None, 1)],
        }
        rows = tl.aggregate(1.0, prefix="cbcn")
        self.assertTrue(rows)
        self.assertEqual(rows[-1]["n"], 5, "只算 cbcn 的成交")
        self.assertEqual(rows[-1]["sellers"], 3)
        both = tl.aggregate(1.0)
        self.assertEqual(both[-1]["n"], 12)


if __name__ == "__main__":
    unittest.main(verbosity=2)
