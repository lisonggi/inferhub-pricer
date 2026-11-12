# -*- coding: utf-8 -*-
"""引擎（一轮完整流程）与收敛性测试。"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import inferhub_pricer as ih
from inferhub_pricer.params import resolve
from tests.fake_platform import FakeHub, SimPlatform, ask_of, price_of_unit, units

LOG = ih.Log(None, verbose=False)


def cfg(**kw) -> dict:
    base = {"dry_run": True, "max_step_pp": 50.0, "cooldown_seconds_per_model": 0,
            "max_writes_per_cycle": 0, "verify_writes": True}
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


def pool(slugs=("cc",), routable=3) -> dict:
    return {"upstreams": [{"upstreamSlug": s, "upstreamPrefix": s, "total": 3,
                           "routable": routable, "avgRemainingPct": 70.0} for s in slugs]}


def asks(slug="cc", rows=None, providers=3) -> dict:
    return {slug: {"upstreamSlug": slug, "providerCount": providers, "asks": rows or []}}


class TestCycle(unittest.TestCase):
    def test_dry_run_makes_no_writes(self):
        hub = FakeHub(market={}, cards=[card([[2.0, 1], [3.0, 1]])],
                      pool=pool(), asks=asks(rows=[row()]))
        report = ih.Engine(hub, cfg(), {}, LOG).run(live=False)
        self.assertEqual(hub.writes, [])
        self.assertEqual(report.examined, 1)
        self.assertEqual(report.changed, 0)
        self.assertEqual(report.rows[0].action, "set")       # 演练：算出目标但不写
        self.assertEqual(report.summary()["would_change"], 1)

    def test_live_writes_and_verifies(self):
        rows = [row()]
        hub = FakeHub(market={}, cards=[card([[2.0, 1], [3.0, 1]])],
                      pool=pool(), asks=asks(rows=rows))

        def set_ask(slug, uuid, pct):                        # 写进去，回读就能看见
            hub.writes.append((slug, uuid, round(float(pct), 1)))
            rows[0]["pctOff"] = round(float(pct), 1)
            return True

        hub.set_ask = set_ask
        report = ih.Engine(hub, cfg(), {}, LOG).run(live=True)
        self.assertEqual(len(hub.writes), 1)
        self.assertEqual(report.changed, 1)
        self.assertEqual(report.verify["checked"], 1)
        self.assertEqual(report.verify["ok"], 1)
        self.assertEqual(report.verify["mismatch"], [])

    def test_verify_detects_mismatch(self):
        rows = [row()]
        hub = FakeHub(market={}, cards=[card([[2.0, 1]])], pool=pool(), asks=asks(rows=rows))
        hub.set_ask = lambda slug, uuid, pct: hub.writes.append((slug, uuid, pct)) or True
        report = ih.Engine(hub, cfg(), {}, LOG).run(live=True)   # 平台没接受 -> 回读不一致
        self.assertEqual(report.verify["checked"], 1)
        self.assertEqual(report.verify["ok"], 0)
        self.assertEqual(len(report.verify["mismatch"]), 1)

    def test_my_supply_shown_and_not_counted_as_rival(self):
        """我自己的账号必须在"对手供给"里被剔除，单独显示为"我的有效供给"。"""
        rows = [row(pct=80.0, enabledProviderCount=7, totalProviderCount=20)]
        hub = FakeHub(market={}, cards=[card([[2.0, 30], [3.0, 5]])], pool=pool(routable=7),
                      asks=asks(rows=rows))
        report = ih.Engine(hub, cfg(), {}, LOG).run(live=False)
        r = report.rows[0]
        self.assertAlmostEqual(r.my_price, 2.0, places=6)      # 我就在最低价那一档
        self.assertEqual(r.my_units, 7)                        # 我的有效供给
        self.assertEqual(r.my_model_enabled, 7)                # 该模型上我挂着的账号
        self.assertEqual(r.routable, 7)
        self.assertEqual(r.my_units_total, 20)
        self.assertEqual(r.rival_units, 23)                    # 30 - 我自己的 7
        self.assertEqual(r.supply, 28)                         # 35 - 7
        self.assertEqual(r.row()["myUnits"], 7)
        self.assertEqual(r.row()["rivalUnits"], 23)
        self.assertAlmostEqual(r.row()["rivalOver"], 23 / 7, places=2)

    def test_effective_supply_is_per_model(self):
        """有效供给 = min(该模型上我启用且没被套餐挡的账号, 该 upstream 当前能接单的账号)。

        同一个账号可能 cbcn/glm-5.3 有额度、cbcn/xxx 就被套餐挡住 —— 所以不能拿
        upstream 的账号总数当供给（这里 20 个），也不能拿 175 那种"挂着但没额度"的数。
        """
        rows = [row(pct=80.0, enabledProviderCount=7, planBlockedProviderCount=2,
                    totalProviderCount=20)]
        hub = FakeHub(market={}, cards=[card([[2.0, 30], [3.0, 5]])], pool=pool(routable=3),
                      asks=asks(rows=rows))
        report = ih.Engine(hub, cfg(), {}, LOG).run(live=False)
        r = report.rows[0]
        self.assertEqual(r.my_model_enabled, 5)                # 7 - 2 被套餐挡住
        self.assertEqual(r.my_units, 3)                        # min(5, 当前能接单 3)
        self.assertEqual(r.my_units_total, 20)                 # upstream 账号总数（仅展示）
        self.assertEqual(r.routable, 3)
        self.assertEqual(r.rival_units, 25)                    # 30 - 我挂着的 5

    def test_only_me_means_no_competition(self):
        """整档都是我自己的账号 -> 没有对手 -> 不动（不能自己跟自己竞价）。"""
        rows = [row(pct=80.0, enabledProviderCount=7)]
        hub = FakeHub(market={}, cards=[card([[2.0, 7]])], pool=pool(), asks=asks(rows=rows))
        report = ih.Engine(hub, cfg(), {}, LOG).run(live=False)
        r = report.rows[0]
        self.assertIsNone(r.floor)
        self.assertEqual(r.rival_units, 0)
        self.assertEqual(r.my_units, 3)                        # min(本模型 7, 能接单 3)
        self.assertEqual(r.my_model_enabled, 7)
        self.assertEqual(r.action, "hold")
        self.assertEqual(r.reason, ih.Reason.HOLD_NO_COMPETITION.value)

    def test_disabled_model_not_counted_as_rival(self):
        """enabled=false（我没在卖）-> 我不参与剔除，但这一行本来也会被跳过。"""
        rows = [row(pct=80.0, enabled=False, enabledProviderCount=0)]
        hub = FakeHub(market={}, cards=[card([[2.0, 3]])], pool=pool(), asks=asks(rows=rows))
        report = ih.Engine(hub, cfg(), {}, LOG).run(live=False)
        self.assertEqual(report.rows, [])

    def test_cooldown_blocks_second_write(self):
        hub = FakeHub(market={}, cards=[card([[2.0, 1]])], pool=pool(), asks=asks(rows=[row()]))
        c = cfg(cooldown_seconds_per_model=300)
        state: dict = {}
        ih.Engine(hub, c, state, LOG).run(live=True)
        first = len(hub.writes)
        report = ih.Engine(hub, c, state, LOG).run(live=True)
        self.assertEqual(len(hub.writes), first)
        r = report.rows[0]
        self.assertEqual(r.action, "hold")
        self.assertEqual(r.reason, "hold_cooldown")
        self.assertIn("冷却", r.note)
        self.assertIsNotNone(r.target_pct_off, "冷却中的行也要显示待下发的目标")

    def test_write_cap_marks_pending_target(self):
        cards = [card([[2.0, 1]], upid=f"m{i}", uuid=f"cc-m{i}") for i in range(3)]
        hub = FakeHub(market={}, cards=cards, pool=pool(),
                      asks=asks(rows=[row(upid=f"m{i}", uuid=f"cc-m{i}") for i in range(3)]))
        report = ih.Engine(hub, cfg(max_writes_per_cycle=1), {}, LOG).run(live=True)
        pending = [r for r in report.rows if r.reason == "hold_write_cap"]
        self.assertEqual(len(pending), 2)
        self.assertTrue(all(r.target_pct_off is not None for r in pending))

class TestRealtimeAndBudget(unittest.TestCase):
    """改价后快照立刻反映；一轮中途就能推进度；写入按限流预算封顶。"""

    def test_write_updates_snapshot_immediately(self):
        """下发成功后，"我的出价"必须马上变成新价（否则界面要等下一轮才更新）。"""
        rows = [row(pct=60.0)]
        hub = FakeHub(market={}, cards=[card([[2.0, 300]])], pool=pool(), asks=asks(rows=rows))

        def set_ask(slug, uuid, pct):
            hub.writes.append((slug, uuid, round(float(pct), 1)))
            rows[0]["pctOff"] = round(float(pct), 1)
            return True

        hub.set_ask = set_ask
        report = ih.Engine(hub, cfg(), {}, LOG).run(live=True)
        r = report.rows[0]
        self.assertTrue(r.written)
        self.assertEqual(r.my_pct_off, r.target_pct_off)      # 我的出价 = 刚下发的新价
        self.assertEqual(r.prev_pct_off, 60.0)                # 旧价单独留着给界面显示
        self.assertLess(r.my_price, 2.0)
        body = r.row()
        self.assertEqual(body["myPctOff"], body["targetPctOff"])
        self.assertEqual(body["prevPctOff"], 60.0)

    def test_progress_callback_streams_rows(self):
        """每处理完一个模型就回调一次，前端才能边跑边刷新。"""
        cards = [card([[2.0, 300]], upid=f"m{i}", uuid=f"cc-m{i}") for i in range(3)]
        hub = FakeHub(market={}, cards=cards, pool=pool(),
                      asks=asks(rows=[row(upid=f"m{i}", uuid=f"cc-m{i}", pct=60.0) for i in range(3)]))
        seen = []

        def on_progress(rows, report):
            seen.append((len(rows), report.examined))

        ih.Engine(hub, cfg(), {}, LOG, on_progress=on_progress).run(live=False)
        self.assertEqual([n for n, _ in seen], [1, 2, 3])     # 逐个增长，不是最后才给

    def test_rate_budget_caps_writes(self):
        """限流桶只剩几次就只改几个，其余顺延 —— 不去硬撞限流。"""
        cards = [card([[2.0, 300]], upid=f"m{i}", uuid=f"cc-m{i}") for i in range(5)]
        rows = [row(upid=f"m{i}", uuid=f"cc-m{i}", pct=60.0) for i in range(5)]
        hub = FakeHub(market={}, cards=cards, pool=pool(), asks=asks(rows=rows))

        class Limiter:
            per_minute = 25

            def remaining(self):
                return 3

            def wait(self):
                return None

        hub.limiter = Limiter()
        report = ih.Engine(hub, cfg(), {}, LOG).run(live=True)
        self.assertLessEqual(len(hub.writes), 1)              # 3 - 预留(2) = 1 次写入
        pending = [r for r in report.rows if r.reason == "hold_write_cap"]
        self.assertTrue(pending)
        self.assertTrue(all(r.target_pct_off is not None for r in pending))

    def test_reads_do_not_scale_with_model_count(self):
        """读请求是批量的：模型从 1 个变成 6 个，采集阶段请求数不变。"""
        def reads_for(n):
            cards = [card([[2.0, 300]], upid=f"m{i}", uuid=f"cc-m{i}") for i in range(n)]
            hub = FakeHub(market={}, cards=cards, pool=pool(),
                          asks=asks(rows=[row(upid=f"m{i}", uuid=f"cc-m{i}") for i in range(n)]))
            report = ih.Engine(hub, cfg(), {}, LOG).run(live=False)
            return report.reads, report.calls, len(report.rows)

        r1, c1, n1 = reads_for(1)
        r6, c6, n6 = reads_for(6)
        self.assertEqual((n1, n6), (1, 6))
        self.assertEqual(r1, r6)                              # 采集请求数不随模型数增长
        self.assertLessEqual(c6, r6)                          # dry-run 没有写请求

    def test_summary_reports_reads_and_writes(self):
        rows = [row(pct=60.0)]
        hub = FakeHub(market={}, cards=[card([[2.0, 300]])], pool=pool(), asks=asks(rows=rows))
        report = ih.Engine(hub, cfg(), {}, LOG).run(live=False)
        s = report.summary()
        for k in ("reads", "writes", "calls"):
            self.assertIn(k, s)
        self.assertEqual(s["writes"], 0)


class TestCycleMore(unittest.TestCase):
    """TestCycle 的续篇：写入上限、过滤与各种降级。"""

    def test_max_writes_per_cycle(self):
        cards = [card([[2.0, 1]], upid=f"m{i}", uuid=f"cc-m{i}") for i in range(3)]
        for c in cards:
            c["models"][0]["pricePointsIn"] = [[2.0, 1]]
        hub = FakeHub(market={}, cards=cards, pool=pool(),
                      asks=asks(rows=[row(upid=f"m{i}", uuid=f"cc-m{i}") for i in range(3)]))
        report = ih.Engine(hub, cfg(max_writes_per_cycle=2), {}, LOG).run(live=True)
        self.assertEqual(len(hub.writes), 2)
        self.assertEqual(report.changed, 2)
        notes = [r.note for r in report.rows if "顺延" in r.note]
        self.assertEqual(len(notes), 1)

    def test_only_owned_upstreams_queried(self):
        """目录卡里有很多 upstream，但只有 pool 里我确实有账号的才会被请求。"""
        queried = []
        cards = [card([[2.0, 1]])]
        for slug in ("xx", "yy", "zz"):
            cards.append({"id": f"c-{slug}", "slug": slug, "prefix": slug, "models": [
                {"id": f"{slug}-m", "upstreamModelId": "m", "pricePointsIn": [[1.0, 1]],
                 "officialIn": "1.0", "officialOut": "2.0"}]})
        hub = FakeHub(market={}, cards=cards, pool=pool(slugs=("cc",)), asks=asks(rows=[row()]))

        def upstream_asks(slug):
            queried.append(slug)
            return {"upstreamSlug": slug, "providerCount": 3,
                    "asks": [row()] if slug == "cc" else []}

        hub.upstream_asks = upstream_asks
        ih.Engine(hub, cfg(), {}, LOG).run(live=False)
        self.assertEqual(queried, ["cc"])

    def test_skips_upstream_without_capacity(self):
        hub = FakeHub(market={}, cards=[card([[2.0, 1]])], pool=pool(routable=0),
                      asks=asks(rows=[row()]))
        report = ih.Engine(hub, cfg(), {}, LOG).run(live=False)
        self.assertEqual(report.examined, 0)
        self.assertEqual(hub.writes, [])

    def test_survives_market_failure(self):
        hub = FakeHub(market={}, cards=[card([[2.0, 1]])], pool=pool(), asks=asks(rows=[row()]))
        hub.fail_market = RuntimeError("boom")
        report = ih.Engine(hub, cfg(), {}, LOG).run(live=False)
        self.assertEqual(report.examined, 1)      # 只用目录卡也能决策

    def test_survives_pool_failure(self):
        hub = FakeHub(market={}, cards=[card([[2.0, 1]])], pool=pool(), asks=asks(rows=[row()]))
        hub.fail_pool = RuntimeError("boom")
        report = ih.Engine(hub, cfg(upstreams=["cc"]), {}, LOG).run(live=False)
        self.assertEqual(report.examined, 1)      # 显式配置的 upstream 兜底

    def test_catalog_failure_aborts_cleanly(self):
        hub = FakeHub(market={}, cards=[card([[2.0, 1]])], pool=pool(), asks=asks(rows=[row()]))
        hub.fail_catalog = RuntimeError("boom")
        report = ih.Engine(hub, cfg(), {}, LOG).run(live=False)
        self.assertEqual(report.rows, [])
        self.assertEqual(hub.writes, [])

    def test_upstream_asks_failure_is_isolated(self):
        hub = FakeHub(market={}, cards=[card([[2.0, 1]])], pool=pool(), asks=asks(rows=[row()]))
        hub.fail_asks = RuntimeError("boom")
        report = ih.Engine(hub, cfg(), {}, LOG).run(live=False)
        self.assertEqual(report.rows, [])

    def test_only_models_filter(self):
        hub = FakeHub(market={}, cards=[card([[2.0, 1]])], pool=pool(), asks=asks(rows=[row()]))
        report = ih.Engine(hub, cfg(only_models=["kiro/*"]), {}, LOG).run(live=False)
        self.assertEqual(report.examined, 0)

    def test_unlisted_row_skipped_without_manage(self):
        rows = [row(enabled=False, enabledProviderCount=0)]
        hub = FakeHub(market={}, cards=[card([[2.0, 1]])], pool=pool(), asks=asks(rows=rows))
        report = ih.Engine(hub, cfg(), {}, LOG).run(live=False)
        self.assertEqual(report.examined, 0)


class TestBasis(unittest.TestCase):
    def test_output_basis_scales_floor(self):
        hub = FakeHub(market={}, cards=[card([[2.0, 1], [4.0, 1]])], pool=pool(),
                      asks=asks(rows=[row()]))
        report = ih.Engine(hub, cfg(price_basis="output", max_step_pp=50.0), {}, LOG).run(live=False)
        r = report.rows[0]
        self.assertAlmostEqual(r.official, 50.0)     # 按 output 官方价比较
        self.assertAlmostEqual(r.floor, 10.0)        # 2.0 × (50/10)

    def test_blended_basis(self):
        hub = FakeHub(market={}, cards=[card([[2.0, 1], [4.0, 1]])], pool=pool(),
                      asks=asks(rows=[row()]))
        report = ih.Engine(hub, cfg(price_basis="blended", max_step_pp=50.0), {}, LOG).run(live=False)
        r = report.rows[0]
        self.assertAlmostEqual(r.official, 0.8 * 10.0 + 0.2 * 50.0)
        self.assertAlmostEqual(r.floor, 2.0 * (0.8 + 0.2 * 5.0))

    def test_missing_official_row_ignored(self):
        rows = [row(officialInputPerMtok="", officialOutputPerMtok="")]
        hub = FakeHub(market={}, cards=[card([[2.0, 1]])], pool=pool(), asks=asks(rows=rows))
        report = ih.Engine(hub, cfg(), {}, LOG).run(live=False)
        self.assertEqual(report.examined, 0)


class TestConvergence(unittest.TestCase):
    def _cfg(self, **kw):
        base = dict(cfg(), dry_run=False, deadband_pct=0.1, dump_outlier_ratio=0.0,
                    suspicious_price_pct_of_official=0.0)
        base.update(kw)
        return base

    def test_static_market_converges_to_floor(self):
        """货多的市场：一路让价到最低价下方，然后停手。"""
        plat = SimPlatform([
            dict(slug="cc", upid="opus", official_in=5.0, official_out=25.0, my_pct=60.0,
                 comps_in=[(0.20, 30), (0.22, 12), (0.25, 5)], last_rate=0.5)])
        state: dict = {}
        c = self._cfg()
        for _ in range(12):
            plat.step(c, state)
        m = plat.models[0]
        mine = ask_of(m["official_in"], m["my_pct"])
        self.assertLess(mine, min(price_of_unit(x) for x in m["comps_in"]))
        self.assertEqual([w for w in plat.write_log if w[0] >= plat.round - 3], [],
                         f"收敛后仍在改价: {plat.write_log[-5:]}")

    def test_low_supply_matches_and_stops(self):
        """对手 1 家、我 1 家 -> 数量差不多 -> 同价，不抢。"""
        plat = SimPlatform([
            dict(slug="cc", upid="opus", official_in=5.0, official_out=25.0, my_pct=60.0,
                 comps_in=[(0.20, 1)], last_rate=0.5)])
        state: dict = {}
        c = self._cfg()
        for _ in range(12):
            plat.step(c, state)
        m = plat.models[0]
        self.assertAlmostEqual(ask_of(m["official_in"], m["my_pct"]), 0.20, places=6)
        self.assertEqual([w for w in plat.write_log if w[0] >= plat.round - 3], [])

    def test_rival_much_more_undercuts_then_stops(self):
        """对手 60 家、我 1 家 -> 对手明显更多 -> 让一格抢单，然后停手。"""
        plat = SimPlatform([
            dict(slug="cc", upid="opus", official_in=5.0, official_out=25.0, my_pct=60.0,
                 comps_in=[(0.20, 60)], last_rate=0.5)])
        state: dict = {}
        c = self._cfg()
        for _ in range(12):
            plat.step(c, state)
        m = plat.models[0]
        self.assertLess(ask_of(m["official_in"], m["my_pct"]), 0.20)
        self.assertEqual([w for w in plat.write_log if w[0] >= plat.round - 3], [])

    def test_raises_when_cheapest_and_stops(self):
        plat = SimPlatform([
            dict(slug="cc", upid="opus", official_in=0.6, official_out=2.4, my_pct=95.0,
                 comps_in=[(0.06, 4), (0.10, 3)], last_rate=0.03)])
        state: dict = {}
        c = self._cfg()
        for _ in range(25):
            plat.step(c, state)
        m = plat.models[0]
        mine = ask_of(m["official_in"], m["my_pct"])
        self.assertLess(mine, 0.06)                      # 仍然最便宜
        self.assertGreater(mine, 0.05)                   # 但不是白让
        self.assertEqual([w for w in plat.write_log if w[0] >= plat.round - 3], [])

    def test_undercutting_race_stops_at_my_floor(self):
        """对手每轮都比我便宜 5%：我必须跟到底价然后停手（不无限内卷）。"""
        def react(round_no, sim):
            m = sim.models[0]
            mine = sim.my_ask(m)
            if mine:
                m["comps_in"] = [(round(mine * 0.95, 6), 50), (round(mine * 1.4, 6), 5)]

        plat = SimPlatform([dict(slug="cc", upid="opus", official_in=5.0, official_out=25.0,
                                 my_pct=90.0, comps_in=[(0.3, 40)], last_rate=0.5)], react=react)
        state: dict = {}
        c = self._cfg(max_pct_off=99.0, min_price_pct_of_official=1.0, max_step_pp=50.0)
        for _ in range(40):
            plat.step(c, state)
        mine = ask_of(5.0, plat.models[0]["my_pct"])
        self.assertGreaterEqual(mine, 5.0 * 0.01 - 1e-9)      # 永不跌破自己的底价
        self.assertEqual([w for w in plat.write_log if w[0] >= plat.round - 4], [],
                         f"到底价后仍在内卷: {plat.write_log[-6:]}")

    def test_random_markets_converge(self):
        """30 个随机市场 × 随机参数：必须到达不动点，且全程不越界。"""
        import random
        rnd = random.Random(4242)
        for i in range(30):
            official = rnd.choice([0.15, 1.4, 5.0, 30.0])
            n = rnd.randint(1, 3)
            comps = [(round(official * rnd.uniform(0.02, 0.45), 6), rnd.choice([1, 2, 8, 60]))
                     for _ in range(n)]
            plat = SimPlatform([dict(slug="cc", upid="m", official_in=official,
                                     official_out=official * 5, my_pct=80.0,
                                     comps_in=comps, last_rate=official * 0.1)])
            c = self._cfg(max_pct_off=rnd.choice([95.0, 99.0]),
                          min_price_pct_of_official=rnd.choice([0.0, 1.0]),
                          max_step_pp=rnd.choice([1.0, 5.0, 50.0]),
                          undercut_pct=rnd.choice([0.5, 1.0, 3.0]),
                          rival_over_pct=rnd.choice([0.0, 50.0, 300.0]))
            state: dict = {}
            for _ in range(60):
                plat.step(c, state)
            mine = ask_of(official, plat.models[0]["my_pct"])
            p = resolve(c, "cc/m")
            floor_price = official * p["min_price_pct_of_official"] / 100.0
            self.assertGreaterEqual(mine, max(floor_price, 0.0) - 1e-9, f"case {i} 跌破底价")
            self.assertLessEqual(plat.models[0]["my_pct"], p["max_pct_off"] + 1e-9, f"case {i} 超出阈值")
            self.assertEqual([w for w in plat.write_log if w[0] >= plat.round - 3], [],
                             f"case {i} 未收敛: {plat.write_log[-4:]}")

    def test_never_below_absolute_floor_in_race(self):
        def react(round_no, sim):
            m = sim.models[0]
            mine = sim.my_ask(m)
            if mine:
                m["comps_in"] = [(round(mine * 0.99, 8), 40)]
                plat.floor_seen = min(getattr(plat, "floor_seen", 1e9), mine * 0.99)

        plat = SimPlatform([dict(slug="cc", upid="m", official_in=10.0, official_out=40.0,
                                 my_pct=90.0, comps_in=[(1.0, 40)], last_rate=1.0)], react=react)
        state: dict = {}
        c = self._cfg(min_price_abs={"cc/m": 0.05}, max_step_pp=50.0, max_pct_off=99.9)
        for _ in range(30):
            plat.step(c, state)
        mine = ask_of(10.0, plat.models[0]["my_pct"])
        self.assertGreaterEqual(mine, 0.05 - 1e-9)


class TestSupplySweep(unittest.TestCase):
    """供给巡场 + 「价格问题 / 额度问题」归因。"""

    @staticmethod
    def accounts(n, prefix="cc"):
        return [{"id": f"p{i}", "upstreamPrefix": prefix, "displayName": f"#{i}"} for i in range(n)]

    @staticmethod
    def per_model(**req):
        """{模型: 成交次数} -> 单账号的 provider asks 行。"""
        return [{"upstreamModelId": m, "totalTokenRequests": c, "enabled": True,
                 "modelStatus": "available"} for m, c in req.items()]

    def test_sweep_merges_accounts_per_model(self):
        """巡场按「账号 × 模型」累计：这个账号在这个模型上有没有真成交。"""
        accts = self.accounts(3)
        hub = FakeHub(pool=pool(), accounts=accts, provider_asks={
            "p0": self.per_model(m1=126, m2=0),
            "p1": self.per_model(m1=0, m2=0),
            "p2": self.per_model(m1=0, m2=7),
        })
        eng = ih.Engine(hub, cfg(), {}, LOG)
        agg = eng._sweep_supply(8)
        self.assertEqual(agg["cc/m1"], {"alive": 1, "swept": 3, "ts": agg["cc/m1"]["ts"]})
        self.assertEqual(agg["cc/m2"]["alive"], 1)
        self.assertEqual(agg["cc/m2"]["swept"], 3)
        # 第二轮不该重复扫同一批账号（按最近巡访时间轮转）
        again = eng._sweep_supply(8)
        self.assertEqual(again["cc/m1"]["swept"], 3)

    def test_evidence_gate(self):
        """证据不够 -> estimate（不能凭空断定没额度）；够了但成交过 -> sweep 外推。"""
        eu = ih.engine._effective_units
        # 只巡到 5 个账号、都零成交 -> 证据不足，退回名义估算
        self.assertEqual(eu({"swept": 5, "alive": 0}, listed=7, capacity=3,
                            accounts_total=175, others_selling=900, cheap_rounds=99),
                         (3, "estimate", 5, 0))
        # 巡够 20 个、其中 4 个真成交过 -> 按比例外推到全部账号，且不超过当前能接单数
        units, src, swept, alive = eu({"swept": 20, "alive": 4}, listed=175, capacity=54,
                                      accounts_total=175, others_selling=900, cheap_rounds=0)
        self.assertEqual((src, swept, alive), ("sweep", 20, 4))
        self.assertLessEqual(units, 54)
        self.assertGreater(units, 0)

    def test_zero_without_cheapest_rounds_is_not_quota(self):
        """我还没最便宜（= 价格问题）时，零成交**不能**归因成没额度。"""
        eu = ih.engine._effective_units
        self.assertEqual(eu({"swept": 30, "alive": 0}, listed=175, capacity=54,
                            accounts_total=175, others_selling=900, cheap_rounds=2)[1],
                         "estimate")
        # 别人今天在这个模型上也没成交 -> 模型本身冷，别冤枉自己
        self.assertEqual(eu({"swept": 30, "alive": 0}, listed=175, capacity=54,
                            accounts_total=175, others_selling=3, cheap_rounds=9)[1],
                         "estimate")

    def test_quota_attribution_end_to_end(self):
        """连续 3 轮「我已是最便宜 + 够多账号零成交 + 别人在卖」-> 判无额度、不让价。"""
        accts = self.accounts(21)
        zero = self.per_model(m1=0)
        hub = FakeHub(market={}, cards=[card([[2.0, 50], [3.0, 5]])], pool=pool(),
                      asks=asks(rows=[row(pct=80.0, marketEarningProvidersToday=900)]),
                      accounts=accts,
                      provider_asks={a["id"]: zero for a in accts})
        state: dict = {}
        c = cfg(supply_sweep_per_round=25)
        notes = []
        for _ in range(3):
            report = ih.Engine(hub, c, state, LOG).run(live=False)
            notes.append(report.rows[0])
        last = notes[-1]
        self.assertEqual(last.my_units, 0)
        self.assertEqual(last.my_units_source, "sweep-no-quota")
        self.assertEqual(last.action, "hold")
        self.assertEqual(last.reason, ih.Reason.HOLD_NO_MODEL_CAPACITY.value)
        self.assertIn("额度", last.note)
        self.assertGreaterEqual(last.swept_accounts, 20)
        # 前两轮还不能下这个结论（否则就是拿价格问题当额度问题）
        self.assertEqual(notes[0].my_units_source, "estimate")
        self.assertEqual(notes[1].my_units_source, "estimate")

    def test_cheapest_counter_resets_when_not_cheapest(self):
        """一旦我比人贵（价格问题），连续最便宜计数立刻归零。"""
        hub = FakeHub(market={}, cards=[card([[1.0, 5]])], pool=pool(),
                      asks=asks(rows=[row(pct=60.0)]),          # 我 4.0 比最低 1.0 贵
                      accounts=self.accounts(2),
                      provider_asks={"p0": self.per_model(m1=0), "p1": self.per_model(m1=0)})
        state: dict = {}
        c = cfg(supply_sweep_per_round=5)
        for _ in range(2):
            ih.Engine(hub, c, state, LOG).run(live=False)
        self.assertEqual((state["supply"]["cheap"]).get("cc/m1"), 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
