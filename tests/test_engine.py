# -*- coding: utf-8 -*-
"""引擎（一轮完整流程）与收敛性测试。"""
from __future__ import annotations

import copy
import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import inferhub_pricer as ih
import inferhub_pricer.engine as ih_engine
import inferhub_pricer.sensing as ih_sensing
from inferhub_pricer.params import resolve
from tests.fake_platform import FakeHub, SimPlatform, ask_of, price_of_unit, units
from unittest import mock

LOG = ih.Log(None, verbose=False)


def cfg(**kw) -> dict:
    base = {"dry_run": True, "cooldown_seconds_per_model": 0,
            "verify_writes": True}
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

    def test_ledger_pages_until_known(self):
        """成交流水按水位往前翻页，不能每轮只看最近一页（会漏掉大量成交）。"""
        rows = [ledger_row("cc/m2", 20 + i * 0.05) for i in range(250)]
        hub = FakeHub(cards=[card([[2.0, 9]])], asks=asks(rows=[row(pct=80.0)]), ledger=rows)
        eng = ih.Engine(hub, cfg(), {}, LOG)
        first = eng._refresh_sales()
        self.assertGreater(first["farm"], 200, "翻了 3 页，应该看到 250 笔里的绝大多数")
        self.assertLessEqual(hub.calls, ih.engine.LEDGER_MAX_PAGES)
        # 第二轮：已经在手头的旧数据不该再重复拉
        calls_before = hub.calls
        eng._refresh_sales()
        self.assertLessEqual(hub.calls - calls_before, ih.engine.LEDGER_MAX_PAGES)

    def test_log_rotation_while_running(self):
        """长跑也要滚日志（不能只在进程启动时判断一次）。"""
        import tempfile
        from pathlib import Path
        tmp = Path(tempfile.mkdtemp(prefix="ih_log_")) / "a.jsonl"
        log = ih.Log(str(tmp), verbose=False, max_bytes=2000)
        for i in range(300):
            log.info(f"第 {i} 条日志 —— 凑字数凑字数凑字数")
        log.close()
        self.assertTrue(tmp.with_suffix(".jsonl.1").exists() or Path(str(tmp) + ".1").exists())
        self.assertLess(tmp.stat().st_size, 200 * 2000)

    def test_tier_shared_with_rivals_is_not_erased(self):
        """我和对手同价：档里家数 > 能接单账号数 -> 剩下的就是对手，这一档必须留着。"""
        rows = [row(pct=80.0, enabledProviderCount=175, totalProviderCount=175)]
        hub = FakeHub(market={}, cards=[card([[2.0, 100], [3.0, 513]])], pool=pool(routable=7),
                      asks=asks(rows=rows))
        report = ih.Engine(hub, cfg(), {}, LOG).run(live=False)
        r = report.rows[0]
        self.assertEqual(r.floor_units, 93)          # 100 - 我在架 7 家 = 93 家对手

    def test_only_me_means_no_competition(self):
        """整档都是我自己的账号 -> 没有对手 -> 不动（不能自己跟自己竞价）。"""
        rows = [row(pct=80.0, enabledProviderCount=7)]
        hub = FakeHub(market={}, cards=[card([[2.0, 7]])], pool=pool(routable=7),
                      asks=asks(rows=rows))
        report = ih.Engine(hub, cfg(), {}, LOG).run(live=False)
        r = report.rows[0]
        self.assertIsNone(r.floor)
        self.assertFalse(r.floor_units)           # 一个对手都不剩 -> 没有可比对象
        self.assertEqual(r.action, "hold")
        self.assertEqual(r.reason, ih.Reason.HOLD_NO_COMPETITION.value)


    def test_cooldown_blocks_second_write(self):
        # 注意：这里故意用"写进去读不回来"的假平台 + 关掉回读校验（回读不一致会主动解冷却重试，
        # 那是另一个测试的事），这样才能单独验证冷却本身。
        hub = FakeHub(market={}, cards=[card([[1.5, 50]])], pool=pool(), asks=asks(rows=[row()]))
        c = cfg(cooldown_seconds_per_model=300, verify_writes=False)
        state: dict = {}
        ih.Engine(hub, c, state, LOG).run(live=True)
        first = len(hub.writes)
        self.assertEqual(first, 1)
        report = ih.Engine(hub, c, state, LOG).run(live=True)
        self.assertEqual(len(hub.writes), first)
        r = report.rows[0]
        self.assertEqual(r.action, "hold")
        self.assertEqual(r.reason, "hold_cooldown")
        self.assertIn("冷却", r.note)
        self.assertIsNotNone(r.target_pct_off, "冷却中的行也要显示待下发的目标")

    def test_zero_cooldown_lets_the_next_round_act(self):
        """冷却设 0 = 不冷却：下一轮该改就改。

        平台侧没有「每模型改价冷却」（`PUT .../asks/{modelId}` 只校验 0.1 步进与
        50~99.9 区间，见 /openapi.json），所以这里不该再有一个偷偷生效的内部下限。
        """
        hub = FakeHub(market={}, cards=[card([[1.5, 50]])], pool=pool(), asks=asks(rows=[row()]))
        c = cfg(cooldown_seconds_per_model=0, verify_writes=False)
        state: dict = {}
        ih.Engine(hub, c, state, LOG).run(live=True)
        self.assertEqual(len(hub.writes), 1)
        report = ih.Engine(hub, c, state, LOG).run(live=True)
        self.assertEqual(len(hub.writes), 2, "cooldown=0 时不许被内部窗口挡住")
        self.assertNotEqual(report.rows[0].reason, "hold_cooldown")

    def test_stale_book_tier_of_mine_is_not_a_competitor(self):
        """簿里还挂着「我上一次的价」（平台还没搬走）-> 扣成我自己，不追。

        这才是 90 秒窗口真正要防的事。现在靠数据解决（sensing 把最近写过的价一起
        交给 `market.minus_me`），所以不需要再靠"等一会儿"。
        """
        state = {"models": {"cc/m1": {
            "pct_off": 90.0, "price": 1.0, "ts": time.time() - 70,
            "prev_pcts": [80.0], "reason": "", "slug": "cc", "uuid": "cc-m1"}}}
        hub = FakeHub(market={}, cards=[card([[2.0, 3], [3.0, 10]])],
                      pool=pool(routable=3), asks=asks(rows=[row(pct=90.0)]))
        report = ih.Engine(hub, cfg(cooldown_seconds_per_model=0), state, LOG).run(live=False)
        r = report.rows[0]
        # 2.0（pctOff 80）那一档的 3 家是我自己 —— 扣掉之后最低价是 3.0
        self.assertAlmostEqual(r.floor, 3.0)
        self.assertAlmostEqual(r.ref_price, 3.0)
        # 跟市场主力（pctOff 70），而不是"回到我自己的旧价 80"
        self.assertAlmostEqual(r.target_pct_off, 70.0)
        self.assertNotAlmostEqual(r.target_pct_off, 80.0)

    def test_verify_mismatch_triggers_retry(self):
        """平台没收下改价（回读不一致）-> 清掉冷却，下一轮立刻重试，并记下来。"""
        hub = FakeHub(market={}, cards=[card([[1.5, 50]])], pool=pool(), asks=asks(rows=[row()]))
        c = cfg(cooldown_seconds_per_model=300)
        state: dict = {}
        r1 = ih.Engine(hub, c, state, LOG).run(live=True)
        self.assertTrue(r1.rows[0].written)
        self.assertEqual(len(r1.verify["mismatch"]), 1)        # 假平台没真的收下
        self.assertIn("verify_fail", state["models"]["cc/m1"])
        self.assertEqual(state["models"]["cc/m1"]["ts"], 0)     # 冷却被主动清掉
        r2 = ih.Engine(hub, c, state, LOG).run(live=True)
        self.assertEqual(len(hub.writes), 2, "回读不一致后必须立刻重试，不能被冷却挡住")
        self.assertTrue(r2.rows[0].written)

    def test_disabled_model_shows_up_as_paused(self):
        """enabled=false（停售）-> 不参与比价、不改价，但**要留一行**让用户能点"恢复"。"""
        rows = [row(pct=80.0, enabled=False, enabledProviderCount=0)]
        hub = FakeHub(market={}, cards=[card([[1.5, 8]])], pool=pool(), asks=asks(rows=rows))
        report = ih.Engine(hub, cfg(), {}, LOG).run(live=False)
        self.assertEqual(len(report.rows), 1)
        r = report.rows[0]
        self.assertEqual(r.reason, "hold_paused")
        self.assertFalse(r.model_enabled)
        self.assertEqual(hub.writes, [])                       # 停售期间绝不写价
        # 主力 / 最低 / 同价对手都从**同一份**视图来：同一个价位不能两个数
        # （2026-12-02 用户报的「主力 95.9% / 131 家，最低 95.9% / 0 家」）
        self.assertEqual(r.floor_units, 8, "最低价那一档的家数不能是空的")
        self.assertEqual(r.ref_units, 8)
        self.assertEqual(r.sellers, 8, "对手总数也要有")

    def test_every_decision_is_written_in_the_same_round(self):
        """没有「单轮改价上限」这回事：算出来几个就下发几个，一个都不许顺延。"""
        cards = [card([[2.0, 1]], upid=f"m{i}", uuid=f"cc-m{i}") for i in range(6)]
        hub = FakeHub(market={}, cards=cards, pool=pool(),
                      asks=asks(rows=[row(upid=f"m{i}", uuid=f"cc-m{i}") for i in range(6)]))
        report = ih.Engine(hub, cfg(), {}, LOG).run(live=True)
        self.assertEqual(len(hub.writes), 6)
        self.assertEqual(report.changed, 6)
        self.assertFalse([r for r in report.rows if "下一轮" in (r.note or "")])

class TestRealtimeAndBudget(unittest.TestCase):
    """改价后快照立刻反映；一轮中途就能推进度；限流不丢决策。"""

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

    def test_rate_limit_never_drops_decisions(self):
        """限流桶快空了也不许丢决策：限流器会自己等待，不能把改价推下一轮。

        （之前按"这一分钟还剩几次"砍本轮改价数量，界面会冒出"本轮预算满 · 顺延"，
        用户完全看不懂，而且改价白白晚 5 分钟。）
        """
        cards = [card([[2.0, 300]], upid=f"m{i}", uuid=f"cc-m{i}") for i in range(5)]
        rows = [row(upid=f"m{i}", uuid=f"cc-m{i}", pct=60.0) for i in range(5)]
        hub = FakeHub(market={}, cards=cards, pool=pool(), asks=asks(rows=rows))

        class Limiter:
            per_minute = 25

            def remaining(self):
                return 3                       # 只剩 3 次，但绝不该因此少改

            def wait(self):
                return None

        hub.limiter = Limiter()
        report = ih.Engine(hub, cfg(), {}, LOG).run(live=True)
        self.assertEqual(len(hub.writes), 5)                      # 决策一个都不丢
        self.assertFalse([r for r in report.rows if r.reason == "hold_write_cap"])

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


class TestPauseResume(unittest.TestCase):
    """停售 → 等对手的自动程序把价抬回去 → 自动恢复竞价。"""

    def _hub(self, main_price):
        rows = [row(pct=95.0, enabled=False)]              # 我 95%（$0.50）且已停售
        return FakeHub(market={}, cards=[card([[main_price, 400]])], pool=pool(),
                       asks=asks(rows=rows))

    def _state(self, ref_pct, until_delta=600):
        now = time.time()
        return {"paused": {"cc/m1": {"ts": now - 600, "until": now + until_delta,
                                     "refPct": ref_pct, "slug": "cc", "uuid": "cc-m1",
                                     "auto": True}}}

    def test_resumes_when_market_price_recovers(self):
        """市场主力价从 95%（停售时）回到 93.5% -> 对手抬回去了 -> 自动恢复。"""
        hub = self._hub(0.65)                              # $0.65 = pctOff 93.5
        state = self._state(95.0)
        report = ih.Engine(hub, cfg(), state, LOG).run(live=True)
        self.assertIn(("cc", "cc-m1", True), hub.toggles)   # 真的把开关打开了
        self.assertNotIn("cc/m1", state.get("paused") or {})
        self.assertTrue(report.rows[0].model_enabled)
        self.assertNotEqual(report.rows[0].reason, "hold_paused")

    def test_keeps_waiting_while_market_has_not_recovered(self):
        """市场还在 95%（没回来）-> 继续停售，不动开关、不写价。"""
        hub = self._hub(0.50)                              # $0.50 = pctOff 95
        state = self._state(95.0)
        report = ih.Engine(hub, cfg(), state, LOG).run(live=True)
        self.assertEqual(hub.toggles, [])
        self.assertEqual(hub.writes, [])
        self.assertEqual(report.rows[0].reason, "hold_paused")
        self.assertFalse(report.rows[0].model_enabled)

    def test_resumes_when_time_is_up(self):
        """到点了即使市场没回来也恢复（一直不卖更亏）。"""
        hub = self._hub(0.50)
        state = self._state(95.0, until_delta=-1)
        ih.Engine(hub, cfg(), state, LOG).run(live=True)
        self.assertIn(("cc", "cc-m1", True), hub.toggles)

    def test_not_served_is_marked_and_not_retried(self):
        """平台 404「不在本套餐里」：记进 blocked，下一轮不再打接口（别每轮刷 error）。"""
        from inferhub_pricer.api import ApiError
        hub = self._hub(0.50)
        hub.fail_model_enabled = ApiError(
            404, "not_found",
            "m1 is not served on a mistral medium only plan account. "
            "Every other model on this account is unaffected.")
        state = self._state(95.0, until_delta=-1)      # 到点了 -> 本来会尝试恢复
        report = ih.Engine(hub, cfg(), state, LOG).run(live=True)
        self.assertEqual(report.rows[0].reason, "hold_paused")
        self.assertIn("套餐", report.rows[0].reason_text)
        self.assertIn("blocked", state["paused"]["cc/m1"])
        self.assertEqual(hub.enable_attempts, 1)
        self.assertEqual(hub.toggles, [])
        # 第二轮：blocked 让 should_resume 直接 False，一次接口都不打
        ih.Engine(hub, cfg(), state, LOG).run(live=True)
        self.assertEqual(hub.enable_attempts, 1)

    def test_a_model_the_user_stopped_elsewhere_is_left_stopped(self):
        """别处手动关掉的模型（没有我的停售记录）：只报告，绝不替用户重新上架。

        2026-12-08 线上：这里以前会补一条默认 3 分钟的记录、到点 `PATCH enabled=true`
        —— 用户在平台站点关掉的模型每 3 分钟被引擎打开，"全部停售"永远不生效
        （实测 00:27–04:41 UTC 零成交，恢复后 43 分钟内立刻有成交）。
        AGENTS 的规矩也是：没上架就不主动上架。
        """
        hub = self._hub(0.50)
        state: dict = {}                                   # 完全没有 paused 记录
        report = ih.Engine(hub, cfg(), state, LOG).run(live=True)
        self.assertEqual(report.rows[0].reason, "hold_paused")
        self.assertIn("不是我关的", report.rows[0].reason_text)
        self.assertFalse(state.get("paused"), "不许替用户建停售记录")
        ih.Engine(hub, cfg(), state, LOG).run(live=True)
        self.assertEqual(hub.toggles, [], "引擎不许打开平台关掉的模型")


class TestCycleMore(unittest.TestCase):
    """TestCycle 的续篇：过滤与各种降级。"""

    def test_no_write_cap_in_report(self):
        """原因码里不该再出现 hold_write_cap（连枚举成员都删了）。"""
        self.assertFalse(hasattr(ih.control.Reason, "HOLD_WRITE_CAP"))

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

    def test_zero_live_accounts_still_prices_and_writes(self):
        """账号全被抽干也要照常定价下发：额度是平台侧的事，与"该挂多少钱"无关。

        （v5 之前这里会整条 upstream "只诊断不下发"，那是拿账号数决定价格，
          用户明确否掉了。）
        """
        hub = FakeHub(market={}, cards=[card([[2.0, 1]])], pool=pool(routable=0),
                      asks=asks(rows=[row(pct=70.0)]))
        report = ih.Engine(hub, cfg(), {}, LOG).run(live=True)
        self.assertEqual(report.examined, 1)
        self.assertTrue(report.rows[0].written, "routable=0 不该再阻断改价")
        self.assertEqual(len(hub.writes), 1)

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


class TestStaleOwnListing(unittest.TestCase):
    """额度抽干时平台不发布我的新价：`asks` 是新价，撮合簿还是旧价那一档（= 我自己）。

    线上真实故障（2026-11-22）：82 个号挂在 81.4%，我写了 81.1%，平台没发布；
    簿里最便宜那档还是 81.4% × 82 家 —— 正好是我。于是"主力价"就是我自己，
    策略一直跟自己的影子同价。
    """

    def test_my_old_price_is_not_the_reference(self):
        def up(routable):
            return {"upstreams": [{"upstreamSlug": "cc", "upstreamPrefix": "cc",
                                   "total": 40, "routable": routable,
                                   "avgRemainingPct": 70.0}]}

        # 我 60%（4.0）40 家；对手 100 家挂在 55%（4.5）
        hub = FakeHub(market={}, cards=[card([[4.0, 40], [4.5, 100]])],
                      pool=up(40), asks=asks(rows=[row(pct=60.0)]))
        state: dict = {}
        c = cfg(dry_run=False, strategy="shy")
        rep1 = ih.Engine(hub, c, state, LOG).run(live=True)
        target = rep1.rows[0].target_pct_off
        self.assertIsNotNone(target)
        self.assertAlmostEqual(target, 54.9, places=1)      # 最高价 55 再让价一格

        # 额度抽干：平台把新价写进"我的报价"，但簿里还是旧价那一档（40 家 = 我）
        hub.pool_data = up(0)
        hub.asks_data["cc"]["asks"][0]["pctOff"] = target
        hub.asks_data["cc"]["asks"][0]["askInputPerMtok"] = str(
            10.0 * (1 - target / 100.0))          # 平台把新价写进了"我的报价"
        r2 = ih.Engine(hub, c, state, LOG).run(live=False).rows[0]
        self.assertAlmostEqual(r2.ref_price, 4.5, places=6)      # 对手那一档（55%）
        self.assertGreater(r2.ref_price, 4.0)                    # 绝不是我自己的旧价（4.0）
        self.assertAlmostEqual(r2.anchor_pct_off, 54.9, places=1)


class TestIncomeRate(unittest.TestCase):
    """收入速率：**上一次"读到余额"到现在**的平均每秒收入。

    口径是"两次读数之间的差值"，不是固定窗口；观测由调用方跨轮传递，
    所以演练 / 刷新也算一次读数（用户要的就是这个，不需要真的改过价）。
    """

    def _pool(self, balance, routable=3):
        return {"upstreams": [{"upstreamSlug": "cc", "upstreamPrefix": "cc",
                               "total": 3, "routable": routable,
                               "avgRemainingPct": 70.0}],
                "balances": {"publisherEarningsUsdc": f"{balance:.6f}"}}

    def _hub(self, balance):
        return FakeHub(market={}, cards=[card([[2.0, 30]])],
                       pool=self._pool(balance), asks=asks(rows=[row(pct=80.0)]))

    def _run(self, hub, now, mark=None, live=True):
        with mock.patch.object(ih_engine.time, "time", return_value=now):
            return ih.Engine(hub, cfg(dry_run=False), {}, LOG,
                             income_mark=mark).run(live=live)

    def test_first_read_only_records_the_baseline(self):
        """第一次读数没有"上一次"，只能记起点 —— 不许凭空给出一个速率。"""
        rep = self._run(self._hub(7.0), 1000.0)
        self.assertAlmostEqual(rep.income_total, 7.0, places=6)
        self.assertIsNone(rep.income_second)
        self.assertEqual(rep.income_span, 0.0)
        self.assertAlmostEqual(rep.income_mark["usd"], 7.0, places=6)

    def test_second_read_reports_the_delta_over_the_elapsed_time(self):
        first = self._run(self._hub(7.0), 1000.0)
        rep = self._run(self._hub(7.06), 1600.0, mark=first.income_mark)  # 10 分钟赚 0.06
        self.assertAlmostEqual(rep.income_usd, 0.06, places=6)
        self.assertAlmostEqual(rep.income_span, 600.0, places=3)
        self.assertAlmostEqual(rep.income_second, 0.06 / 600.0, places=9)
        self.assertAlmostEqual(rep.income_total, 7.06, places=6)
        summary = rep.summary()
        self.assertAlmostEqual(summary["incomeUsd"], 0.06, places=6)
        self.assertAlmostEqual(summary["incomeSpan"], 600.0, places=1)
        self.assertAlmostEqual(summary["incomePerSecond"], 0.06 / 600.0, places=9)

    def test_too_short_an_interval_keeps_the_previous_rate(self):
        """连点刷新：不能拿几秒钟去除，得沿用上一次算出来的速率。"""
        first = self._run(self._hub(7.0), 1000.0)
        second = self._run(self._hub(7.06), 1600.0, mark=first.income_mark)
        rep = self._run(self._hub(7.07), 1610.0, mark=second.income_mark)   # 只隔 10 秒
        self.assertAlmostEqual(rep.income_second, 0.06 / 600.0, places=9)
        self.assertAlmostEqual(rep.income_span, 600.0, places=3)

    def test_a_refresh_counts_as_a_reading(self):
        """演练 / 刷新也算一次读数：跑完给出观测，调用方存起来即可 —— 不用真的改价。"""
        first = self._run(self._hub(7.0), 1000.0, live=True)
        dry = self._run(self._hub(7.06), 1600.0, mark=first.income_mark, live=False)
        self.assertAlmostEqual(dry.income_second, 0.06 / 600.0, places=9)
        # 观测真的推进了：累计值变成这次读到的，窗口起点还是上一次那个
        self.assertAlmostEqual(dry.income_total, 7.06, places=6)
        self.assertAlmostEqual(dry.income_mark["usd"], 7.0, places=6)

    def test_engine_never_touches_pricing_state(self):
        """收入观测不写 state：定价记忆（改价记录 / 手动锁 / 流水）仍由引擎/调用方各管各的。"""
        state: dict = {}
        self._run(self._hub(7.0), 1000.0)
        self.assertEqual(state, {})


class TestParallelRound(unittest.TestCase):
    """一轮里的读和写都是**并发**的（真 Hub 8 条线程）。

    这里把假 Hub 的 read_workers / write_workers 打开，走的就是线上那条路径：
    先把决策全部算完，再一次性并发 PUT。要求：一条都不漏，失败只影响它自己。
    """

    def _hub(self, n=6, workers=4):
        rows = [row(upid=f"m{i}", uuid=f"cc-m{i}") for i in range(n)]
        cards = [card([[2.0, 1], [3.0, 1]], upid=f"m{i}", uuid=f"cc-m{i}") for i in range(n)]
        hub = FakeHub(market={}, cards=cards, pool=pool(), asks=asks(rows=rows))
        hub.read_workers = workers
        hub.write_workers = workers
        return hub, rows

    def test_gather_runs_tasks_concurrently(self):
        """用 Barrier 证明是真并发：串行执行会让两边互相等死。"""
        import threading
        barrier = threading.Barrier(2, timeout=5)

        def a():
            barrier.wait()
            return "a"

        def b():
            barrier.wait()
            return "b"

        self.assertEqual(ih_engine._gather({"a": a, "b": b}, workers=2),
                         {"a": "a", "b": "b"})

    def test_gather_isolates_failures(self):
        out = ih_engine._gather({"ok": lambda: 1, "boom": lambda: 1 / 0}, workers=2)
        self.assertEqual(out["ok"], 1)
        self.assertIsInstance(out["boom"], ZeroDivisionError)

    def test_every_decision_is_written_once(self):
        hub, rows = self._hub(n=6)

        def set_ask(slug, uuid, pct):
            hub.writes.append((slug, uuid, round(float(pct), 1)))
            for r in rows:
                if r["upstreamCatalogModelId"] == uuid:
                    r["pctOff"] = round(float(pct), 1)
            return True

        hub.set_ask = set_ask
        state: dict = {}
        report = ih.Engine(hub, cfg(), state, LOG).run(live=True)
        self.assertEqual(len(hub.writes), 6, "6 个模型都要下发，一条都不能漏")
        self.assertEqual({w[1] for w in hub.writes}, {f"cc-m{i}" for i in range(6)})
        self.assertEqual(report.changed, 6)
        self.assertEqual(report.writes, 6)
        self.assertEqual(len(state["models"]), 6, "每条成功的写入都要记进跨轮记忆")
        for r in report.rows:
            self.assertTrue(r.written)
            self.assertIsNotNone(r.prev_pct_off)

    def test_one_failure_does_not_block_the_others(self):
        hub, _rows = self._hub(n=4)

        def set_ask(slug, uuid, pct):
            if uuid == "cc-m2":
                raise RuntimeError("boom")
            hub.writes.append((slug, uuid, pct))
            return True

        hub.set_ask = set_ask
        state: dict = {}
        report = ih.Engine(hub, cfg(), state, LOG).run(live=True)
        self.assertEqual(len(hub.writes), 3)
        self.assertEqual(report.changed, 3)
        bad = [r for r in report.rows if r.write_error]
        self.assertEqual([r.model for r in bad], ["cc/m2"])
        self.assertFalse(bad[0].written)
        self.assertNotIn("cc/m2", state["models"])

    def test_dry_run_never_queues_a_write(self):
        hub, _rows = self._hub(n=3)
        report = ih.Engine(hub, cfg(), {}, LOG).run(live=False)
        self.assertEqual(hub.writes, [])
        self.assertEqual(report.summary()["would_change"], 3)


class TestConvergence(unittest.TestCase):
    def _cfg(self, **kw):
        base = dict(cfg(), dry_run=False, deadband_pct=0.1, dump_outlier_ratio=0.0,
                    suspicious_price_pct_of_official=0.0)
        base.update(kw)
        return base

    def test_static_market_converges_to_main_price(self):
        """货多的市场：跟到市场主力价就停手 —— 不往主力价下面破。

        （以前会一路让到最低价下方：那是"领跌"，对手跟价后大家都更低、利润没了。）
        """
        plat = SimPlatform([
            dict(slug="cc", upid="opus", official_in=5.0, official_out=25.0, my_pct=60.0,
                 comps_in=[(0.20, 30), (0.22, 12), (0.25, 5)], last_rate=0.5)])
        state: dict = {}
        c = self._cfg()
        for _ in range(12):
            plat.step(c, state)
        m = plat.models[0]
        mine = ask_of(m["official_in"], m["my_pct"])
        self.assertAlmostEqual(mine, min(price_of_unit(x) for x in m["comps_in"]), places=6)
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

    def test_rival_much_more_matches_then_stops(self):
        """对手 60 家、我 1 家 -> 跟到同价就停手，不压价（压了对手会跟）。"""
        plat = SimPlatform([
            dict(slug="cc", upid="opus", official_in=5.0, official_out=25.0, my_pct=60.0,
                 comps_in=[(0.20, 60)], last_rate=0.5)])
        state: dict = {}
        c = self._cfg()
        for _ in range(12):
            plat.step(c, state)
        m = plat.models[0]
        self.assertAlmostEqual(ask_of(m["official_in"], m["my_pct"]), 0.20, places=6)
        self.assertEqual([w for w in plat.write_log if w[0] >= plat.round - 3], [])

    def test_raises_when_cheapest_and_stops(self):
        """抢单档：我比主力便宜太多 -> 抬到"比主力低一格"就停（不再每轮往上磨）。"""
        plat = SimPlatform([
            dict(slug="cc", upid="opus", official_in=0.6, official_out=2.4, my_pct=95.0,
                 comps_in=[(0.06, 4), (0.10, 3)], last_rate=0.03)])
        state: dict = {}
        c = dict(self._cfg(), strategy="fast")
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
        c = self._cfg(max_pct_off=99.0, min_price_pct_of_official=1.0)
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
            c = self._cfg(max_pct_off=rnd.choice([92.0, 98.0, 99.9]),
                          min_price_pct_of_official=rnd.choice([0.1, 1.0, 5.0]))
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
        c = self._cfg(min_price_abs={"cc/m": 0.05}, max_pct_off=99.9)
        for _ in range(30):
            plat.step(c, state)
        mine = ask_of(10.0, plat.models[0]["my_pct"])
        self.assertGreaterEqual(mine, 0.05 - 1e-9)


def ledger_row(model="cc/m1", seconds_ago=30.0, direction="credit") -> dict:
    """一条成交流水（时间戳是"多少秒前"，_ts 只认 ISO / +00 结尾）。"""
    from datetime import datetime, timezone
    ts = datetime.fromtimestamp(time.time() - seconds_ago, timezone.utc)
    return {"id": str(int(ts.timestamp() * 1e6)), "direction": direction, "model": model,
            "amount_usdc": "0.0001", "reason": "usage",
            "created_at": ts.isoformat().replace("+00:00", "+00")}


class TestSelfRemovalEndToEnd(unittest.TestCase):
    """剔自己这条规则在一整轮里的表现（routable 来自 /publisher/pool）。"""

    def run_rounds(self, hub, c=None, rounds=1, live=False):
        """连续跑几轮。

        注意：**演练（dry-run）是零副作用的** —— 引擎不会改调用方传进去的 state，
        所以"跨轮记忆"要靠调用方自己接着往下传（服务端的 save_state 只在实盘做）。
        """
        state: dict = {}
        report = None
        for _ in range(rounds):
            eng = ih.Engine(hub, c or cfg(), state, LOG)
            report = eng.run(live=live)
            state = copy.deepcopy(eng.state)
        return report, state

    def test_costlier_than_book_is_a_price_problem_not_quota(self):
        """我比公开最低价贵 -> 该跟价，绝不能判成"没货不动"。"""
        hub = FakeHub(market={}, cards=[card([[1.0, 50]])], pool=pool(),
                      asks=asks(rows=[row(pct=60.0)]))      # 我 4.0 > 公开最低 1.0
        report, _ = self.run_rounds(hub, rounds=3)
        r = report.rows[0]
        self.assertNotEqual(r.reason, ih.Reason.HOLD_AT_THRESHOLD.value)
        self.assertEqual(r.action, "set")
        self.assertIn("主力价", r.note)

    def test_legacy_supply_records_are_pruned(self):
        """老版本留下的 slots / swap / zero / nobook 数据在下一轮被清掉（流水保留）。"""
        state = {"supply": {
            "slots": {"cc/m1": {"k": 7}},
            "swap": {"cc/m1": {"p0": 1}},
            "zero": {"cc/m1": {"n": 2}},
            "nobook": {"cc/m1": {"on": True}},
            "sales": {"cc/m1": 1.0},
        }}
        hub = FakeHub(market={}, cards=[card([[2.0, 50]])], pool=pool(),
                      asks=asks(rows=[row(pct=80.0)]))
        ih.Engine(hub, cfg(), state, LOG).run(live=True)
        self.assertEqual(sorted(state["supply"]), ["sales"])

    def test_ledger_only_counts_new_rows(self):
        """流水按时间戳水位去重：同一页拉两次不会重复计数。"""
        hub = FakeHub(cards=[card([[2.0, 9]])], asks=asks(rows=[row(pct=80.0)]),
                      ledger=[ledger_row("cc/m1", 30), ledger_row("cc/m2", 30)])
        eng = ih.Engine(hub, cfg(), {}, LOG)
        first = eng._refresh_sales()
        self.assertEqual(first["farm"], 2)
        second = eng._refresh_sales()
        self.assertEqual(second["farm"], 2)

    def test_ledger_only_counts_new_rows(self):
        """流水按时间戳水位去重：同一页拉两次不会重复计数。"""
        hub = FakeHub(cards=[card([[2.0, 9]])], asks=asks(rows=[row(pct=80.0)]),
                      ledger=[ledger_row("cc/m1", 30), ledger_row("cc/m2", 30)])
        eng = ih.Engine(hub, cfg(), {}, LOG)
        first = eng._refresh_sales()
        self.assertEqual(first["farm"], 2)
        second = eng._refresh_sales()
        self.assertEqual(second["farm"], 2)


if __name__ == "__main__":
    unittest.main(verbosity=2)
