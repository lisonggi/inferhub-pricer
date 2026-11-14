# -*- coding: utf-8 -*-
"""决策必须建立在"这一刻真读到的数据"上。

用户的原话：「数据都不对，那么决策就不对，所以决策要实时根据数据决定。」

这条约束拆成四条，每条都有测试盯着：

1. **刷新 = 零副作用。** 演练（dry-run）连跨轮记忆都不许动。以前 dry-run 会把
   state 改在内存里再丢掉，一次「刷新」就能把"该回撤 / 该同步市场价"的意图悄悄抹掉 ——
   下一轮真跑时就不撤了，而用户以为只是看了你一眼。
2. **每一行都带 dataAt。** 决策是拿什么时刻读到的数据算的，界面上看得见。
3. **数据旧了宁可不动。** 从读到算到写，如果已经过去太久（读取慢 / 限流排队），
   这一轮就不改价 —— 拿旧数据下单比不动更糟。
4. **校准不碰停售的格。** 停售 = 不派单，探针不该去改它的价。
"""
from __future__ import annotations

import copy
import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import inferhub_pricer as ih
import inferhub_pricer.engine as ih_engine
from tests.fake_platform import FakeHub, SimPlatform

LOG = ih.Log(None, verbose=False)


def cfg(**kw) -> dict:
    base = {"dry_run": True, "cooldown_seconds_per_model": 0, "verify_writes": True}
    base.update(kw)
    return base


def row(upid="m1", uuid="cc-m1", pct=60.0, **kw) -> dict:
    r = {
        "upstreamCatalogModelId": uuid, "upstreamModelId": upid,
        "enabled": True, "enabledProviderCount": 1,
        "officialInputPerMtok": "10.0", "officialOutputPerMtok": "50.0",
        "askInputPerMtok": f"{10.0 * (1 - pct / 100.0):.6f}",
        "askOutputPerMtok": f"{50.0 * (1 - pct / 100.0):.6f}",
        "pctOff": pct, "maxAskIn": 5.0, "maxAskOut": 25.0, "defaultDiscountPct": 100.0,
        "avgPriceIn": 1.0, "modelStatus": "ok", "modality": "text",
    }
    r.update(kw)
    return r


def card(points, upid="m1", uuid="cc-m1") -> dict:
    return {"id": "c1", "slug": "cc", "prefix": "cc", "models": [
        {"id": uuid, "upstreamModelId": upid, "pricePointsIn": points,
         "pricePointsOut": [[p * 5, c] for p, c in points],
         "officialIn": "10.0", "officialOut": "50.0", "enabled": True}]}


def pool(routable=3) -> dict:
    return {"upstreams": [{"upstreamSlug": "cc", "upstreamPrefix": "cc", "total": 3,
                           "routable": routable, "avgRemainingPct": 70.0}]}


def asks(rows, slug="cc", providers=3) -> dict:
    return {slug: {"upstreamSlug": slug, "providerCount": providers, "asks": rows or []}}


def hub_for(rows=None, points=((2.0, 1), (3.0, 1))):
    return FakeHub(market={}, cards=[card(list(points))], pool=pool(),
                   asks=asks(rows if rows is not None else [row()]))


class TestRefreshHasNoSideEffects(unittest.TestCase):
    """「刷新」是只读的：不写价 —— 也不许动跨轮记忆（那一份记忆就是下一轮的决策依据）。"""

    def test_dry_run_leaves_no_trace_in_state(self):
        state = {}
        hub = hub_for()
        ih.Engine(hub, cfg(), state, LOG).run(live=False)
        self.assertEqual(state, {}, "演练/刷新不许在跨轮记忆里留下任何东西")
        self.assertEqual(hub.writes, [])

    def test_refresh_cannot_cancel_a_pending_rollback(self):
        """真跑一轮（写下 state：改价记录 / 供给实测 / 试价窗口）之后，
        一次刷新不能把这份记忆改掉一点点 —— 否则"该回撤"的意图就没了。"""
        rows = [row()]
        hub = hub_for(rows=rows)
        state = {}
        ih.Engine(hub, cfg(), state, LOG).run(live=True)      # 真跑：写价 + 落盘记忆
        self.assertTrue(state, "真跑之后 state 应该有东西（否则这条测试没有意义）")

        before = copy.deepcopy(state)
        writes_before = list(hub.writes)
        ih.Engine(hub, cfg(), state, LOG).run(live=False)     # 刷新
        self.assertEqual(state, before, "刷新改动了跨轮记忆：下一轮的决策会基于被污染的数据")
        self.assertEqual(hub.writes, writes_before, "刷新竟然写了价")

    def test_refresh_does_not_burn_the_cut_budget_or_trip_the_breaker(self):
        """演练不许消耗让价额度、也不许真的把模型熔断（否则点几次刷新就没额度了）。"""
        state = {}
        hub = hub_for()
        for _ in range(3):
            ih.Engine(hub, cfg(), state, LOG).run(live=False)
        self.assertNotIn("safety", state, f"演练改动了安全层状态: {state.get('safety')}")


class TestEveryRowSaysWhenItsDataWasRead(unittest.TestCase):
    def test_rows_carry_data_at(self):
        t0 = time.time()
        report = ih.Engine(hub_for(), cfg(), {}, LOG).run(live=False)
        self.assertTrue(report.rows)
        for r in report.rows:
            self.assertIsNotNone(r.data_at, f"{r.model} 没说数据是什么时候读的")
            self.assertGreaterEqual(r.data_at, t0)
            self.assertIn("dataAt", r.row(), "行契约里没有 dataAt，界面就看不到")

    def test_paused_rows_also_carry_it(self):
        """停售的格也照常出数据（对手行情 + 回升进度），所以也得有时间。"""
        rows = [row(enabled=False, enabledProviderCount=0)]
        report = ih.Engine(hub_for(rows=rows), cfg(), {}, LOG).run(live=False)
        self.assertTrue(report.rows)
        self.assertIsNotNone(report.rows[0].data_at)


class TestStaleDataNeverBecomesAPrice(unittest.TestCase):
    """数据旧了，就宁可这一轮不动 —— 绝不拿几分钟前的价去下单。"""

    def test_stale_row_holds_even_in_live(self):
        hub = hub_for()
        old = ih_engine.DECISION_FRESH_SECONDS
        ih_engine.DECISION_FRESH_SECONDS = -1          # 让"读到现在"永远算太旧
        try:
            report = ih.Engine(hub, cfg(dry_run=False), {}, LOG).run(live=True)
        finally:
            ih_engine.DECISION_FRESH_SECONDS = old
        self.assertEqual(hub.writes, [], "数据过期了还写价")
        r = report.rows[0]
        self.assertEqual(r.action, "hold")
        self.assertEqual(r.reason, "hold_stale_data")
        self.assertIsNone(r.target_pct_off)
        self.assertIn("旧", r.reason_text + r.note)

    def test_fresh_row_still_writes(self):
        """反证：正常情况下照改不误（守卫不能把功能挡死）。"""
        hub = hub_for()
        report = ih.Engine(hub, cfg(dry_run=False), {}, LOG).run(live=True)
        self.assertEqual(len(hub.writes), 1)
        self.assertEqual(report.changed, 1)


class TestCalibrationRespectsPause(unittest.TestCase):
    def test_paused_models_are_not_probed(self):
        """停售的格不参与比价，校准也不许去挪它的价。"""
        rows = [row(), row(upid="m2", uuid="cc-m2", enabled=False, enabledProviderCount=0)]
        hub = hub_for(rows=rows)
        out = ih.Engine(hub, cfg(), {}, LOG).calibrate_slots(live=False)
        self.assertTrue(out.get("planned"), out)
        self.assertIn("m1", out["planned"])
        self.assertNotIn("m2", out["planned"], "校准探针去碰了停售的模型")

    def test_dry_calibration_writes_nothing(self):
        hub = hub_for()
        state = {}
        ih.Engine(hub, cfg(), state, LOG).calibrate_slots(live=False)
        self.assertEqual(hub.writes, [])
        self.assertEqual(state, {}, "演练校准不该落地任何东西")


class TestCapacityFullNoLongerDriftsThePrice(unittest.TestCase):
    """产能吃满**不再是涨价的理由**（用户："货快卖光了，往贵里调，搞的都他妈卖不出去了"）。

    以前：产能吃满 -> 每轮把价往上推一格 -> 深折扣下每格几个点 -> 推着推着没人买了。
    现在：价由档位说话，产能吃满只影响"要不要紧"，不影响价格。
    """

    def _hub(self, pct, points=((0.57, 400),)):
        return FakeHub(
            market={}, cards=[card(list(points))],
            pool={"upstreams": [{"upstreamSlug": "cc", "upstreamPrefix": "cc",
                                 "total": 3, "routable": 3, "avgRemainingPct": 2.0}]},
            asks=asks([row(pct=pct)]),
        )

    def test_capacity_full_holds_at_the_anchor(self):
        """我正好在锚点上（= 主力价 94.3 档）-> 产能吃满也一动不动。"""
        rep = ih.Engine(self._hub(94.3), cfg(), {}, LOG).run(live=False)
        r = rep.rows[0]
        self.assertEqual(r.action, "hold")
        self.assertIsNone(r.target_pct_off)
        self.assertNotIn("涨价", r.reason_text + (r.note or ""))

    def test_strategy_decides_the_direction(self):
        """同一份市场：稳价档不动，抢单档让一格，惜售档抬到主力价上面。"""
        steady = ih.Engine(self._hub(94.3), cfg(), {}, LOG).run(live=False).rows[0]
        self.assertEqual(steady.action, "hold")

        fast = ih.Engine(self._hub(94.3), cfg(strategy="fast"), {}, LOG).run(live=False).rows[0]
        self.assertAlmostEqual(fast.target_pct_off, 94.4, places=6)      # 比主力便宜一格

        shy = ih.Engine(self._hub(94.3), cfg(strategy="shy"), {}, LOG).run(live=False).rows[0]
        self.assertAlmostEqual(shy.target_pct_off, 94.0, places=6)       # 比主力贵
        self.assertGreater(shy.target_price or 0, shy.my_price or 0)


class TestDecisionUsesThisRoundsData(unittest.TestCase):
    def test_price_follows_the_book_that_was_just_read(self):
        """同一份 state，市场变了 -> 决策立刻跟着变（决策读的是当轮现读的簿，不是上一轮快照）。"""
        plat = SimPlatform([dict(slug="cc", upid="m1", official_in=2.0, official_out=10.0,
                                 my_pct=95.0, comps_in=[(0.14, 8)], last_rate=1.0)])
        state = {}
        first = ih.Engine(plat.hub(), cfg(), state, LOG).run(live=False)
        self.assertIsNotNone(first.rows[0].target_pct_off)

        # 对手整体更便宜了：市场主力价下移 -> 我的目标价必须跟着下移（同一次快照不可能做到）
        for m in plat.models:
            m["comps_in"] = [(0.12, 8)]
        second = ih.Engine(plat.hub(), cfg(), state, LOG).run(live=False)
        a = first.rows[0].target_pct_off
        b = second.rows[0].target_pct_off
        self.assertGreater(b, a, f"市场更便宜了，目标价却没跟着变：{a} -> {b}")


if __name__ == "__main__":
    unittest.main(verbosity=2)
