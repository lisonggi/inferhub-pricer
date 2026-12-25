# -*- coding: utf-8 -*-
"""实时定价：写队列、调度、以及"一拍只做该做的事"。

这些用例钉的是**新的那条路**（`session.PricingSession` / `writer.WriteQueue`），
与整轮模式共享同一份 `pricing.Pricing.evaluate`。
"""
from __future__ import annotations

import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import inferhub_pricer as ih
import inferhub_pricer.safety as safety_mod
from inferhub_pricer import feed
from inferhub_pricer import pause as pause_mod
from inferhub_pricer.control import Decision, Reason
from inferhub_pricer.intent import WriteIntent
from inferhub_pricer.pricing import Context, ModelResult, Policy, Pricing, Tick
from inferhub_pricer.session import PricingSession
from inferhub_pricer.store import ModelRecord, Store
from inferhub_pricer.writer import WriteQueue
from tests.fake_platform import FakeHub

LOG = ih.Log(None, verbose=False)


def cfg(**kw) -> dict:
    base = {"dry_run": False, "cooldown_seconds_per_model": 0, "verify_writes": True}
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


def asks(rows, slug="cc", providers=3) -> dict:
    return {slug: {"upstreamSlug": slug, "providerCount": providers, "asks": rows}}


def wired_hub(rows, points=None):
    """写进去之后回读能看见 —— 这样"下一拍"才是真实的下一拍。

    撮合簿里**必须也有我自己那一档**（平台把我的每个在架账号都算一个卖家）。
    以前这个假簿只有对手那两档，等于造了一个"我的价不在簿里"的假现场 ——
    扣自己时会把我新写进去的价当成对手，下一拍就会算出另一个锚点。
    """
    if points is None:
        pct = float(rows[0].get("pctOff") or 60.0) if rows else 60.0
        mine = round(10.0 * (1 - pct / 100.0), 8)
        # 对手两档要给得"有分量"（家数多）：扣自己是按家数扣的，几家的假档一扣就空，
        # 锚点会跟着假数据跳 —— 那不是策略的问题。
        points = tuple(sorted([(1.8, 100), (2.2, 10), (mine, 3)]))
    hub = FakeHub(market={}, cards=[card(list(points))], pool=pool(),
                  asks=asks(rows))

    def set_ask(slug, uuid, pct):
        hub.writes.append((slug, uuid, round(float(pct), 1)))
        for r in rows:
            if r["upstreamCatalogModelId"] == uuid:
                r["pctOff"] = round(float(pct), 1)
        return True

    hub.set_ask = set_ask
    return hub


class FakeClock:
    def __init__(self, start=None):
        self.t = float(start if start is not None else time.time())
        self.start = self.t

    def __call__(self):
        return self.t

    def advance(self, seconds):
        self.t += float(seconds)
        return self.t


# ---------------------------------------------------------------------------
# 写队列
# ---------------------------------------------------------------------------
class TestWriteQueue(unittest.TestCase):
    def _intent(self, model="cc/m1", target=80.0, seq=1):
        result = ModelResult(model=model, slug="cc", uuid="cc-m1", upstream_model="m1",
                             action="set", reason="match", official=10.0,
                             my_pct_off=60.0, my_price=4.0)
        return WriteIntent(slug="cc", uuid="cc-m1", model_key=model, target=target,
                           target_price=1.0, result=result, line="  x", prev_pcts=(),
                           reason="match", at=time.time(), seq=seq)

    def test_same_model_keeps_the_newest_target(self):
        hub = FakeHub()
        state: dict = {}
        q = WriteQueue(hub, cfg(), LOG)
        q.apply([self._intent(target=80.0, seq=1),
                 self._intent(target=82.0, seq=2)], Store(state))
        self.assertEqual(hub.writes, [("cc", "cc-m1", 82.0)])
        self.assertEqual(Store(state).model("cc/m1").pct_off, 82.0)

    def test_different_models_all_go_out(self):
        hub = FakeHub()
        q = WriteQueue(hub, cfg(), LOG)
        items = [self._intent(model=f"cc/m{i}", target=80.0, seq=i) for i in (1, 2, 3)]
        for i, item in enumerate(items):
            item.uuid = f"cc-m{i}"
        q.apply(items, Store({}))
        self.assertEqual(len(hub.writes), 3)

    def test_failure_is_recorded_and_not_persisted(self):
        hub = FakeHub()

        def boom(slug, uuid, pct):
            raise RuntimeError("平台 500")

        hub.set_ask = boom
        q = WriteQueue(hub, cfg(), LOG)
        item = self._intent()
        written = q.apply([item], Store({}))
        self.assertEqual(written, {})
        self.assertIn("平台 500", item.result.write_error)
        self.assertFalse(item.result.written)

    def test_verify_mismatch_schedules_one_retry_then_stops(self):
        hub = FakeHub()
        state: dict = {}
        rows = [row(pct=60.0)]                          # 平台一直显示 60，写 80 没生效
        hub.asks_data = asks(rows)
        q = WriteQueue(hub, cfg(), LOG)
        item = self._intent(target=80.0)
        item.uuid = "cc-m1"
        written = q.apply([item], Store(state))
        out = q.verify(written, Store(state))
        self.assertEqual(len(out["mismatch"]), 1)
        self.assertIsNotNone(Store(state).model("cc/m1").verify_fail)

        for _ in range(3):                              # 超过上限之后不再排重试
            q._verified.clear()
            q.verify(written, Store(state))
        self.assertFalse(q._retry_allowed("cc/m1", time.time()))


# ---------------------------------------------------------------------------
# 调度
# ---------------------------------------------------------------------------
class TestSession(unittest.TestCase):
    def _session(self, rows, cfg_kw=None, clock=None):
        hub = wired_hub(rows)
        state: dict = {}
        clock = clock or FakeClock()
        session = PricingSession(hub, cfg(**(cfg_kw or {})), state, LOG, clock=clock)
        return session, hub, state, clock

    def test_writes_once_then_is_idempotent(self):
        rows = [row()]
        session, hub, _, clock = self._session(rows)
        first = session.tick()
        self.assertTrue(first["ok"])
        self.assertEqual(len(hub.writes), 1)
        clock.advance(3.0)
        second = session.tick()
        self.assertTrue(second["ok"])
        self.assertEqual(len(hub.writes), 1, "目标没变就不该再写一次（撮合簿滞后也一样）")

    def test_dry_run_never_writes(self):
        rows = [row()]
        session, hub, _, _ = self._session(rows, {"dry_run": True})
        session.tick()
        self.assertEqual(hub.writes, [])

    def test_platform_rejection_stops_repeating_the_write(self):
        """平台不认这个价：允许**立刻改回一次**，连续两次对不上就停 2 分钟。

        2026-12-07 线上：`cbcn/deepseek-v4.1-flash` 平台一直报 92.2%，引擎每拍重发
        50/55 —— 空写一整天，还把 100 次/分钟的额度顶满，撮合簿旧 16 秒。
        """
        rows = [row()]
        session, hub, _, clock = self._session(rows)
        hub.set_ask = lambda slug, uuid, pct: hub.writes.append((slug, uuid, pct)) or True
        out_rows = []
        session.on_rows = lambda rs: out_rows.extend(rs)
        session.tick()                       # 写 + 回读 -> 平台没变（第 1 次不一致）
        self.assertEqual(len(hub.writes), 1)
        clock.advance(6.0)
        session.tick()                       # 第一次不一致还允许立刻重试（第 2 次）
        self.assertEqual(len(hub.writes), 2)
        out_rows.clear()
        clock.advance(6.0)
        session.tick()                       # 连续两次对不上：停 2 分钟
        self.assertEqual(len(hub.writes), 2, "平台一直不收就不能每拍重发")
        got = {r["model"]: r for r in out_rows}
        self.assertEqual(got["cc/m1"]["reason"], "hold_write_rejected")
        clock.advance(130.0)
        out_rows.clear()
        session.tick()                       # 退避结束后可以再试一次
        self.assertEqual(len(hub.writes), 3)

    def test_a_strategy_change_keeps_manual_prices_even_in_dry_run(self):
        """手动 > 范围 > 策略：换策略只记新组合，不许解锁手动价。"""
        rows = [row()]
        hub = wired_hub(rows)
        state = {"manual": {"cc/m1": {"pct": 70.0, "ts": time.time(),
                                      "until": time.time() + 900,
                                      "mode": "countdown"}}}
        session = PricingSession(hub, cfg(dry_run=True), state, LOG, clock=FakeClock())
        self.assertIsNotNone(Store(state).manual("cc/m1", time.time()))
        session.tick()
        self.assertIsNotNone(Store(state).manual("cc/m1", time.time()),
                             "手动价只按自己的有效期结束，换策略不许覆盖它")
        self.assertIsNotNone(Store(state).strategy_seen(), "演练里也要记下这次策略")

    def test_a_pause_record_is_dropped_when_the_platform_still_says_enabled(self):
        """界面必须说平台的真实状态：演练下"停售"记录不能冒充平台已关。

        2026-12-08 用户："平台自己显示的是在售，出价台显示的停售" —— 演练根本不会
        向平台下发 PATCH，本地记录只是幻觉；下一拍就该作废，行回到"在售"。
        """
        rows = [row()]
        session, hub, state, clock = self._session(rows, {"dry_run": True})
        pause_mod.PauseStore(state).put(pause_mod.PauseRecord(
            model="cc/m1", slug="cc", uuid="cc-m1", since=clock(),
            until=0.0, ref_pct=60.0))
        out_rows = []
        session.on_rows = lambda rs: out_rows.extend(rs)
        session.tick()
        self.assertEqual(len(out_rows), 1)
        r = out_rows[0]
        self.assertNotEqual(r["reason"], "hold_paused", "平台上还在售，不能说成停售")
        self.assertTrue(r["modelEnabled"])
        self.assertIsNone(pause_mod.PauseStore(state).get("cc/m1"),
                          "没生效的停售记录要清掉")

    def test_a_fresh_live_pause_is_respected_while_the_platform_catches_up(self):
        """实盘 PATCH 刚发出去，平台要几秒~几十秒才反映；这段时间要认这条记录。"""
        rows = [row()]
        session, hub, state, clock = self._session(rows, {"dry_run": False})
        pause_mod.PauseStore(state).put(pause_mod.PauseRecord(
            model="cc/m1", slug="cc", uuid="cc-m1", since=clock(),
            until=clock() + 600, ref_pct=60.0))
        out_rows = []
        session.on_rows = lambda rs: out_rows.extend(rs)
        session.tick()
        r = out_rows[0]
        self.assertEqual(r["reason"], "hold_paused")
        self.assertFalse(r["modelEnabled"])

    def test_a_live_pause_that_never_took_effect_is_dropped(self):
        """实盘 120 秒后平台还说在售 -> 记录作废（按平台真实状态定价）。"""
        rows = [row()]
        session, hub, state, clock = self._session(rows, {"dry_run": False})
        pause_mod.PauseStore(state).put(pause_mod.PauseRecord(
            model="cc/m1", slug="cc", uuid="cc-m1", since=clock() - 200,
            until=clock() + 600, ref_pct=60.0))
        out_rows = []
        session.on_rows = lambda rs: out_rows.extend(rs)
        session.tick()
        r = out_rows[0]
        self.assertNotEqual(r["reason"], "hold_paused")
        self.assertTrue(r["modelEnabled"])
        self.assertIsNone(pause_mod.PauseStore(state).get("cc/m1"))

    def test_a_model_the_platform_disabled_is_never_re_enabled_by_us(self):
        """平台说停售、但**没有我们的停售记录**（用户在平台站点关的 / 旧实例关的）。

        2026-12-08 实测：`resume()` 以前会替用户建一条 3 分钟的停售记录，到点就
        `PATCH enabled=true` —— 用户亲手关掉的模型每 3 分钟被引擎重新上架，
        所以"全部停售"永远不生效。现在只报告事实，绝不自动上架。
        """
        rows = [row(enabled=False, enabledProviderCount=0)]
        session, hub, state, clock = self._session(rows)
        out_rows = []
        session.on_rows = lambda rs: out_rows.extend(rs)
        session.tick()
        r = out_rows[0]
        self.assertEqual(r["reason"], "hold_paused")
        self.assertFalse(r["modelEnabled"])
        self.assertIn("不是我关的", r["reasonText"])
        self.assertIsNone(pause_mod.PauseStore(state).get("cc/m1"),
                          "不许替用户建一条停售记录")
        # 再走一小时（超过默认停售时长）也不许打开
        clock.advance(3600.0)
        session.tick()
        self.assertEqual(hub.toggles, [], "引擎不许把平台关掉的模型重新上架")
        self.assertTrue(all(x.get("modelEnabled") is False for x in out_rows))

    def test_pool_is_read_every_other_tick_and_reaches_both_sides(self):
        """「在售」= 扣自己用的 k：10 秒读一次（不是每拍），行上和控制台拿同一份数。

        2026-12-07 线上教训：每拍读（20 次/分钟）把额度顶满，平台回 429、
        传输层退避几十秒，数据反而旧了 16~20 秒。宁可 10 秒读一次。
        """
        rows = [row()]
        session, hub, _, clock = self._session(rows, {"dry_run": True})
        seen = []
        session.on_pool = lambda p: seen.append(p)
        out = session.tick()
        self.assertTrue(out["ok"])
        self.assertEqual(len(seen), 1, "第一拍必须读一次在售")
        self.assertEqual(seen[0]["upstreams"][0]["routable"], 3)
        clock.advance(4.0)
        hub.pool_data = pool(routable=1)     # 两个号把额度烧完了
        out = session.tick()
        self.assertTrue(out["ok"])
        self.assertEqual(len(seen), 1, "第二拍不读（10 秒一次）")
        clock.advance(6.0)
        out = session.tick()
        self.assertTrue(out["ok"])
        self.assertEqual(len(seen), 2, "第三拍（约 10 秒后）读到新的在售数")
        self.assertEqual(seen[1]["upstreams"][0]["routable"], 1)

    def test_catalog_failure_returns_not_ok(self):
        rows = [row()]
        session, hub, _, _ = self._session(rows)
        hub.fail_catalog = RuntimeError("网络断了")
        out = session.tick()
        self.assertFalse(out["ok"])
        self.assertEqual(out["reason"], "no_catalog")

    def test_a_platform_side_reset_is_reasserted(self):
        """2026-12-01 线上：平台把我们的挂单整批改回 50%（最贵），引擎却一直说"不用动"。

        去重原来只比"我上次写成功的价"：记着 93.1%，平台上其实是 50% -> 永远不再下发，
        价格回不去。现在以平台这一刻报的 pctOff 为准。
        """
        rows = [row()]
        session, hub, _, clock = self._session(rows)
        session.tick()
        self.assertEqual(len(hub.writes), 1)
        for r in rows:                      # 平台侧把价改回 50%（最贵）
            r["pctOff"] = 50.0
            r["askInputPerMtok"] = f"{10.0 * 0.5:.6f}"
            r["askOutputPerMtok"] = f"{50.0 * 0.5:.6f}"
        clock.advance(30.0)
        out = session.tick()
        self.assertTrue(out["ok"], out)
        self.assertEqual(len(hub.writes), 2, "平台把价改回去了就必须重新写")

    def test_stale_own_price_blocks_the_tick(self):
        """过期以后**会先重读**；读不回来（接口一直失败）才整拍不动 —— 绝不拿旧价定价。"""
        rows = [row()]
        session, hub, _, clock = self._session(rows)
        session.tick()

        def boom(slug):
            raise RuntimeError("boom")

        hub.upstream_asks = boom            # 报价接口两分钟都失败
        clock.advance(120.0)
        out = session.tick()
        self.assertFalse(out["ok"])
        self.assertEqual(out["reason"], "stale_asks")

    def test_one_broken_platform_does_not_block_the_healthy_one(self):
        """2026-11-30 线上：一个平台的报价接口一直失败、沿用了几十分钟前的旧价。

        以前"最后一次成功读取"是全局的 —— 另一个平台刷成功就把时间刷新了，
        于是过期平台照样参与决策（簿和我的价都停在旧快照上，主力档成了我自己）。
        现在每个 upstream 各自记新鲜度：坏的那个跳过，好的照常定价。
        """
        rows_cc = [row("m1", "cc-m1", 60.0)]
        rows_dd = [row("m2", "dd-m2", 70.0)]
        cards = [
            card(sorted([(1.8, 100), (2.2, 10), (4.0, 3)])),
            {"id": "c2", "slug": "dd", "prefix": "dd", "models": [
                {"id": "dd-m2", "upstreamModelId": "m2",
                 "pricePointsIn": [[2.0, 100], [2.5, 10], [3.0, 3]],
                 "pricePointsOut": [], "officialIn": "10.0", "officialOut": "50.0",
                 "enabled": True}]},
        ]
        hub = FakeHub(market={}, cards=cards, pool=pool(("cc", "dd")),
                      asks={"cc": asks(rows_cc)["cc"], "dd": asks(rows_dd, slug="dd")["dd"]})
        clock = FakeClock()
        session = PricingSession(hub, cfg(), {}, LOG, clock=clock)

        self.assertTrue(session.tick()["ok"])
        original = hub.upstream_asks

        def broken(slug):
            if slug == "dd":
                raise RuntimeError("boom")
            return original(slug)

        hub.upstream_asks = broken
        clock.advance(120.0)
        session.tick()                       # 两个平台都过期：整拍不动
        clock.advance(1.0)
        out = session.tick()                 # 重新读：cc 成功、dd 失败
        self.assertTrue(out["ok"], out)
        self.assertEqual(out["rows"], 1, "坏掉的平台要跳过，不能拿旧快照继续定价")
        self.assertGreater(clock() - session._asks_at["dd"], 100.0)

    def test_same_price_is_not_written_twice_while_the_book_lags(self):
        """写进去之后撮合簿还没搬（40~60 秒）：目标没变就不发第二次 PUT。

        这条以前是靠一个写死的 30 秒窗口挡住的 —— 用户把冷却设成 0 仍然看到「冷却」。
        现在靠的是"目标与上次写成功的价相同就不发"（dedupe_writes），跟时间无关。
        """
        rows = [row()]
        session, hub, _, clock = self._session(rows)
        first = session.tick()
        self.assertEqual(len(hub.writes), 1)
        self.assertIsNotNone(first["latency_ms"], "写了就该有延迟读数")
        clock.advance(5.0)
        out = session.tick()
        self.assertTrue(out["ok"])
        self.assertEqual(len(hub.writes), 1, "目标没变：不会再发一次同样的 PUT")

    def test_request_count_per_tick(self):
        """一拍打几次请求 —— 这是"预算"这条不变量在实时模式下的落点。

        平台 100 次/分钟/账号，而且**和 MCP / 同一把 key 的别的工具共用一个桶**。
        我们稳态 ~40/分钟，明显低于 90 的自留上限，否则 429 会让传输层睡几十秒。

        第 1 拍：撮合簿 1 + 在售 1 + 行情 1 + 流水 1 + 我的报价 1 = 5
        第 2 拍（+5s）：撮合簿 1                                   = 1
        第 3 拍（+10s）：撮合簿 1 + 在售 1                          = 2
        （在售 10 秒一次、我的报价 15 秒一次、流水 120 秒一次）
        """
        rows = [row()]
        session, hub, _, clock = self._session(rows, {"dry_run": True})
        session.tick()
        self.assertEqual(hub.calls, 5)
        clock.advance(5.0)
        session.tick()
        self.assertEqual(hub.calls, 6)
        clock.advance(5.0)
        session.tick()
        self.assertEqual(hub.calls, 8)

    def test_estimate_is_not_rewritten_without_new_sales(self):
        rows = [row()]
        session, _, state, clock = self._session(rows)
        session.tick()
        first = Store(state).estimate_raw("cc/m1")
        self.assertIsNotNone(first)
        for _ in range(3):
            clock.advance(3.0)
            session.tick()
        self.assertEqual(Store(state).estimate_raw("cc/m1"), first,
                         "没有新成交就不该反复 EWMA 同一份窗口数据")


class TestProviderCalibration(unittest.TestCase):
    """账号级校准：在售账号 × 每个模型的 pctOff -> {模型: {折扣: 我的账号数}}。"""

    def _accounts(self):
        return [
            {"id": "a1", "upstreamSlug": "cc", "enabled": True,
             "apiKeyCheckStatus": "ok"},
            {"id": "a2", "upstreamSlug": "cc", "enabled": True,
             "apiKeyCheckStatus": "ok"},
            {"id": "a3", "upstreamSlug": "cc", "enabled": True,
             "apiKeyCheckStatus": "ok",
             "drainedUntil": "2099-01-01T00:00:00Z"},
        ]

    def _asks(self, pct=60.0):
        return [{"upstreamModelId": "m1", "enabled": True, "pctOff": pct,
                 "planBlockedProviderCount": 0, "substitutionPausedProviderCount": 0}]

    def test_reads_only_active_accounts_and_counts_tiers(self):
        hub = FakeHub(cards=[card([[2.0, 1]])], pool=pool(routable=2),
                      accounts=self._accounts())
        hub.provider_asks_data = {"a1": self._asks(60.0), "a2": self._asks(60.0),
                                  "a3": self._asks(50.0)}
        out = feed.read_my_tiers(hub, [card([[2.0, 1]])], pool(routable=2), cfg(),
                                 now=time.time())
        self.assertEqual(out, {"cc/m1": {60.0: 2}},
                         "抽干的账号不算；同一个模型上的折扣档按账号数累加")

    def test_skips_calibration_when_there_are_too_many_active_accounts(self):
        hub = FakeHub(cards=[card([[2.0, 1]])], pool=pool(routable=2),
                      accounts=self._accounts())
        hub.provider_asks_data = {"a1": self._asks(60.0), "a2": self._asks(60.0)}
        out = feed.read_my_tiers(hub, [card([[2.0, 1]])], pool(routable=2), cfg(),
                                 now=time.time(), max_active=1)
        self.assertEqual(out, {}, "在售号太多时不做逐账号查询（保护请求预算）")

    def test_session_calibrates_only_after_a_model_looks_partial(self):
        """扣掉的我比在售少 -> 下一拍才做账号级校准；稳态不多打接口。"""
        rows = [row(pct=60.0)]
        points = [(1.8, 100), (2.2, 10), (4.0, 2)]     # 在售 3、簿里我这一档只有 2
        hub = FakeHub(market={}, cards=[card(points)], pool=pool(routable=3),
                      asks=asks(rows))
        hub.accounts_data = [
            {"id": "a1", "upstreamSlug": "cc", "enabled": True,
             "apiKeyCheckStatus": "ok"},
            {"id": "a2", "upstreamSlug": "cc", "enabled": True,
             "apiKeyCheckStatus": "ok"},
            {"id": "a3", "upstreamSlug": "cc", "enabled": True,
             "apiKeyCheckStatus": "ok"},
        ]
        hub.provider_asks_data = {"a1": self._asks(60.0), "a2": self._asks(60.0),
                                  "a3": self._asks(60.0)}
        state: dict = {}
        clock = FakeClock()
        session = PricingSession(hub, cfg(), state, LOG, clock=clock)
        first = session.tick()
        self.assertTrue(first["ok"])
        self.assertEqual(session.calibrated_tiers(), {},
                         "第一拍先按观察到的部分块决策，不额外打接口")
        calls_after_first = hub.calls
        clock.advance(5.0)
        session.tick()
        self.assertEqual(session.calibrated_tiers(), {"cc/m1": {60.0: 3}})
        self.assertGreaterEqual(hub.calls - calls_after_first, 4,
                                "账号列表 1 次 + 3 个在售账号各 1 次")


class TestEvaluateIsShared(unittest.TestCase):
    """整轮与实时调的是同一个 evaluate；差异只在 Policy 上。"""

    def _ctx(self, state, tick, policy, live=True, now=None, points=None, my_live=3):
        model = card(list(points or [[2.0, 1]]))["models"][0]
        return Context(slug="cc", prefix="cc", by_uuid={"cc-m1": model},
                       by_upid={"m1": model},
                       market={}, my_live=my_live, my_total=my_live, store=Store(state),
                       sales={}, live=live,
                       now=now if now is not None else time.time(),
                       tick=tick, policy=policy)

    def test_only_logs_when_the_conclusion_changes_in_realtime(self):
        calls = []
        log = ih.Log(None, verbose=False)
        log.decision = lambda rec: calls.append(rec)
        state: dict = {}
        hub = FakeHub()
        pricing = Pricing(hub, cfg(), state, log)
        tick = Tick()
        ctx = self._ctx(state, tick, Policy(log_unchanged=False))
        for _ in range(3):
            pricing.evaluate(row(), ctx)
        self.assertEqual(len(calls), 1, "同样的结论不该刷三遍日志")

    def test_ref_thresholds_from_config_reach_sensing(self):
        """主力识别门槛配置真的进 sensing.build：默认退回 20 家小档，设绝对 50 家选 100 家那档。"""
        points = [[1.3, 20], [1.4, 100], [1.5, 359]]
        now = time.time()

        def evaluate_with(conf):
            state: dict = {}
            pricing = Pricing(FakeHub(), conf, state, LOG)
            ctx = self._ctx(state, Tick(), Policy(), now=now, points=points, my_live=359)
            return pricing.evaluate(row(pct=85.0), ctx)

        r_default = evaluate_with(cfg())
        self.assertAlmostEqual(r_default.ref_price, 1.3, places=6)
        self.assertEqual(r_default.ref_units, 20)

        r_units = evaluate_with(cfg(ref_min_units=50))
        self.assertAlmostEqual(r_units.ref_price, 1.4, places=6)
        self.assertEqual(r_units.ref_units, 100)

        r_pct = evaluate_with(cfg(ref_min_pct_of_mine=20))
        self.assertAlmostEqual(r_pct.ref_price, 1.4, places=6)
        self.assertEqual(r_pct.ref_units, 100)

    def test_round_mode_still_logs_every_time(self):
        calls = []
        log = ih.Log(None, verbose=False)
        log.decision = lambda rec: calls.append(rec)
        state: dict = {}
        pricing = Pricing(FakeHub(), cfg(), state, log)
        tick = Tick()
        ctx = self._ctx(state, tick, Policy())
        for _ in range(2):
            pricing.evaluate(row(), ctx)
        self.assertEqual(len(calls), 2)

    def test_no_hidden_settle_window(self):
        """没有"写后等 N 秒"：平台收下 80、市场紧接着挪一格，就该立刻跟。"""
        state: dict = {}
        hub = FakeHub()
        pricing = Pricing(hub, cfg(), state, LOG)
        tick = Tick()
        now = time.time()
        ctx = self._ctx(state, tick, Policy(), now=now)
        pricing.evaluate(row(), ctx)
        self.assertEqual(len(tick.pending), 1)
        self.assertEqual(tick.pending[0].target, 80.0)
        # 平台已经收下 80，紧接着市场又往下挪了一格：间隔 5 秒 -> 该改就改
        Store(state).put_model(ModelRecord("cc/m1", pct_off=80.0, price=2.0,
                                           since=now, reason="match",
                                           slug="cc", uuid="cc-m1"))
        tick2 = Tick()
        ctx2 = self._ctx(state, tick2, Policy(), now=now + 5, points=[[1.8, 1]])
        result = pricing.evaluate(row(pct=80.0), ctx2)
        self.assertNotEqual(result.reason, "hold_cooldown")
        self.assertEqual(len(tick2.pending), 1, "市场挪了一格就该跟")

    def test_same_target_as_last_write_is_not_sent_again(self):
        """平台上已经就是这个价了 —— 再发一次同样的 PUT 只是白烧额度。"""
        state: dict = {}
        now = time.time()
        prev = ModelRecord("cc/m1", pct_off=80.0, price=2.0, since=now,
                           reason="match", slug="cc", uuid="cc-m1")
        Store(state).put_model(prev)
        pricing = Pricing(FakeHub(), cfg(), state, LOG)
        tick = Tick()
        ctx = self._ctx(state, tick, Policy(dedupe_writes=True), now=now + 1)
        d = Decision(model="cc/m1", action="set", reason=Reason.MATCH,
                     official=10.0, my_pct_off=60.0, my_price=4.0,
                     floor=2.0, target_pct_off=80.0, target_price=2.0)
        out, why = pricing._gate(d, ctx, "cc/m1", prev, now + 1)
        self.assertEqual(why, "")
        self.assertEqual(out.reason, Reason.HOLD_NO_CHANGE)
        self.assertFalse(out.will_write)


# ---------------------------------------------------------------------------
# 熔断：时间窗，不是轮数
# ---------------------------------------------------------------------------
class TestStreakWindow(unittest.TestCase):
    NOW = 1_700_000_000.0

    def _cut(self):
        return Decision(model="cc/m1", action="set", reason=Reason.UNDERCUT,
                        official=10.0, my_pct_off=97.0, my_price=0.3,
                        floor=0.25, target_pct_off=98.0, target_price=0.2)

    def test_twelve_within_ten_minutes_trips(self):
        state: dict = {}
        for i in range(11):
            out, why = safety_mod.screen(self._cut(), state, now=self.NOW + i)
            self.assertEqual(why, "", f"第 {i + 1} 次不该熔断")
        out, why = safety_mod.screen(self._cut(), state, now=self.NOW + 11)
        self.assertEqual(why, "streak")
        self.assertTrue(safety_mod.halted_until(state, "cc/m1", self.NOW + 12))

    def test_cuts_outside_the_window_do_not_add_up(self):
        state: dict = {}
        for i in range(6):
            safety_mod.screen(self._cut(), state, now=self.NOW + i)
        later = self.NOW + safety_mod.STREAK_WINDOW_SECONDS + 60
        for i in range(6):
            out, why = safety_mod.screen(self._cut(), state, now=later + i)
            self.assertEqual(why, "", "11 分钟前的抬价不该算进这一窗")

    def test_raising_price_does_not_count(self):
        state: dict = {}
        up = Decision(model="cc/m1", action="set", reason=Reason.RAISE_MARKET,
                      official=10.0, my_pct_off=98.0, my_price=0.2,
                      floor=0.25, target_pct_off=97.0, target_price=0.3)
        for i in range(20):
            out, why = safety_mod.screen(up, state, now=self.NOW + i)
            self.assertEqual(why, "")
        self.assertFalse(safety_mod.halted_until(state, "cc/m1", self.NOW + 1))

    def test_legacy_integer_streak_does_not_crash(self):
        state = {"safety": {"streaks": {"cc/m1": 7}}}
        out, why = safety_mod.screen(self._cut(), state, now=self.NOW)
        self.assertEqual(why, "")

    def test_gate_passes_halt_streak_from_config(self):
        """配置里的 halt_streak 真的传到安全层：0 不熔断、2 连让两下就熔断。"""
        now = time.time()

        def ctx_for(state):
            return Context(slug="cc", prefix="cc", by_uuid={}, by_upid={}, market={},
                           my_live=1, my_total=1, store=Store(state), sales={},
                           live=True, now=now, tick=Tick(), policy=Policy())

        state = {}
        pricing = Pricing(FakeHub(), cfg(halt_streak=0), state, LOG)
        ctx = ctx_for(state)
        for i in range(20):
            out, why = pricing._gate(self._cut(), ctx, "cc/m1", None, now + i * 0.01)
            self.assertEqual((out.action, why), ("set", ""))

        state2 = {}
        pricing2 = Pricing(FakeHub(), cfg(halt_streak=2), state2, LOG)
        ctx2 = ctx_for(state2)
        self.assertEqual(pricing2._gate(self._cut(), ctx2, "cc/m1", None, now)[1], "")
        self.assertEqual(pricing2._gate(self._cut(), ctx2, "cc/m1", None, now + 0.01)[1],
                         "streak")


class TestConsoleWiring(unittest.TestCase):
    """开关打开后，控制台真的会起实时定价并拿到行（不是只有单元测试能跑）。"""

    def test_switch_starts_the_session_and_fills_rows(self):
        import json
        import tempfile

        from inferhub_pricer import defaults
        from inferhub_pricer import webapp as srv

        tmp = Path(tempfile.mkdtemp(prefix="ih_rt_"))
        cfg_path = tmp / "config.json"
        conf = defaults()
        conf.update({"api_key": "k", "dry_run": True, "auto_run": False,
                     "realtime_repricing": True, "upstreams": [], "only_models": [],
                     "exclude_models": [], "model_max_pct_off": {},
                     "log_file": str(tmp / "log.jsonl"),
                     "state_file": str(tmp / "state.json"), "webhook_url": ""})
        cfg_path.write_text(json.dumps(conf, ensure_ascii=False), encoding="utf-8")

        console = srv.Console(cfg_path, demo=True)   # demo：跳过 verify_key 与后台真网络读
        hub = wired_hub([row()])
        console.hub = hub                           # demo 下 get_hub() 直接返回它
        console._realtime = lambda: True            # type: ignore[method-assign]
        try:
            deadline = time.time() + 8.0
            while time.time() < deadline and not (console.session and console.session.running):
                time.sleep(0.05)
            self.assertIsNotNone(console.session, "开关打开了却没起实时定价")
            self.assertTrue(console.session.running)

            deadline = time.time() + 8.0
            while time.time() < deadline and not (console.last or {}).get("rows"):
                time.sleep(0.05)
            rows = (console.last or {}).get("rows") or []
            self.assertTrue(rows, "实时定价跑了一拍却没有行")
            self.assertEqual(rows[0]["model"], "cc/m1")
            self.assertTrue(console.status()["realtime"])
            self.assertIsNone(console.status()["nextRunIn"], "实时模式不该再有倒计时")
        finally:
            if console.session is not None:
                console.session.stop()


if __name__ == "__main__":
    unittest.main()
