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

    def test_my_supply_shown_and_not_counted_as_rival(self):
        """校准后：我自己的那一档要成套剔除（不当对手），并显示成我的有效供给。"""
        rows = [row(pct=80.0, enabledProviderCount=7, totalProviderCount=20)]
        hub = FakeHub(market={}, cards=[card([[2.0, 30], [3.0, 5]])], pool=pool(routable=7),
                      asks=asks(rows=rows))
        state = {"supply": {"slots": {"cc/m1": {"k": 7, "cnt": 30,
                                                "ts": time.time(), "method": "probe"}}}}
        report = ih.Engine(hub, cfg(), state, LOG).run(live=False)
        r = report.rows[0]
        self.assertAlmostEqual(r.my_price, 2.0, places=6)      # 我就在最低价那一档
        self.assertEqual(r.my_units, 7)                        # 我的有效供给（实测槽位）
        self.assertEqual(r.my_model_enabled, 7)                # upstream 级口径（仅参考）
        self.assertEqual(r.routable, 7)
        self.assertEqual(r.my_units_total, 20)
        self.assertEqual(r.rival_units, 23)                    # 30 - 我自己的 7
        self.assertEqual(r.supply, 28)                         # 35 - 7
        self.assertEqual(r.row()["myUnits"], 7)
        self.assertEqual(r.row()["rivalUnits"], 23)
        self.assertAlmostEqual(r.row()["rivalOver"], 23 / 7, places=2)

    def test_effective_supply_comes_from_the_book(self):
        """有效供给 = 撮合簿里我这一档的家数（首轮用能接单数封顶），不是 upstream 的 175。

        `enabledProviderCount` 实测是 upstream 级的（21 个模型全是 175），不能按模型用。
        """
        rows = [row(pct=80.0, enabledProviderCount=7, planBlockedProviderCount=2,
                    totalProviderCount=20)]
        hub = FakeHub(market={}, cards=[card([[2.0, 30], [3.0, 5]])], pool=pool(routable=3),
                      asks=asks(rows=rows))
        report = ih.Engine(hub, cfg(), {}, LOG).run(live=False)
        r = report.rows[0]
        self.assertEqual(r.my_model_enabled, 5)                # upstream 级 7 - 2（仅参考）
        self.assertEqual(r.my_units, 3)                        # min(簿里 30, 能接单 3)
        self.assertEqual(r.my_units_total, 20)                 # upstream 账号总数（仅展示）
        self.assertEqual(r.routable, 3)
        # 还没校准 -> 用「能接单账号数」当剔除上界（3 家），剩下的才是对手
        self.assertEqual(r.rival_units, 27)

    def test_swap_delta_measures_my_units(self):
        """改一次价 -> 拿"改前簿/改后簿"做双向差分 -> 精确量出我在这个模型有几家。

        pctOff 是按模型统一下发的，所以我动一次价，我这 k 个账号会整批一起走：
            ① 旧档少了几家 = k      ② 新档多了几家 = k
        两条必须相等（对手同期也在动价时会对不上，那就作废重测）。
        """
        rows = [row(pct=80.0)]                                 # 我 2.0，簿里这一档只有我 1 家
        hub = FakeHub(market={}, cards=[card([[2.0, 1], [3.0, 50]])], pool=pool(routable=26),
                      asks=asks(rows=rows))

        def set_ask(slug, uuid, pct):                          # 真实平台：写进去能读回来
            hub.writes.append((slug, uuid, round(float(pct), 1)))
            rows[0]["pctOff"] = round(float(pct), 1)
            rows[0]["askInputPerMtok"] = f"{10.0 * (1 - float(pct) / 100.0):.6f}"
            return True

        hub.set_ask = set_ask
        state: dict = {}
        with mock.patch.object(ih_sensing, "SWAP_MIN_AGE", 0):
            r1 = ih.Engine(hub, cfg(), state, LOG).run(live=True)
            self.assertEqual(r1.rows[0].action, "set")
            self.assertEqual(len(hub.writes), 1, hub.writes)
            swap = state["supply"]["swap"]["cc/m1"]
            self.assertAlmostEqual(swap["p0"], 2.0, places=6)
            self.assertEqual(swap["c00"], 1)                   # 改前：那一档 1 家
            p1 = swap["p1"]
            # 平台把我和我这 1 个账号整批挪到了新价；旧价那一档 0 家，新价那一档 1 家
            hub.cards_data = [card([[p1, 1], [3.0, 50]])]
            rows[0]["pctOff"] = round(100 * (1 - p1 / 10.0), 1)
            rows[0]["askInputPerMtok"] = f"{p1:.6f}"
            r2 = ih.Engine(hub, cfg(), state, LOG).run(live=True)
        self.assertEqual(state["supply"]["slots"]["cc/m1"]["k"], 1)
        self.assertEqual(state["supply"]["slots"]["cc/m1"]["method"], "swap")
        self.assertEqual(r2.rows[0].my_units, 1)
        self.assertNotIn("cc/m1", state["supply"].get("swap") or {})

    def test_rival_drift_poisons_the_sample(self):
        """对手同期也在动价 -> 两条等式对不上 -> 绝不能当成 0，样本必须丢弃。"""
        now = time.time()
        base = {"p0": 2.0, "p1": 2.9, "c00": 5, "c10": 0, "ts": now - 600}
        self.assertEqual(ih_sensing.measure_supply(dict(base), [(2.0, 0), (2.9, 3)]),
                         (None, False, True))                 # ①=5 ②=3 -> 丢弃
        self.assertEqual(ih_sensing.measure_supply(dict(base), [(2.0, 0), (2.9, 5)]),
                         (5, False, True))                    # ①=5 ②=5 -> 采信

    def test_zero_needs_three_strikes(self):
        """k=0 与"簿还没刷新"表现完全一样 -> 必须连续攒够 3 次才敢认 0。"""
        rows = [row(pct=80.0)]
        hub = FakeHub(market={}, cards=[card([[2.0, 5], [3.0, 50]])], pool=pool(routable=26),
                      asks=asks(rows=rows))
        state: dict = {}
        swap = {"cc/m1": {"p0": 2.0, "p1": 2.9, "c00": 5, "c10": 0, "ts": time.time() - 300}}
        with mock.patch.object(ih_sensing, "SWAP_MIN_AGE", 0):
            for i in range(1, 4):
                state.setdefault("supply", {})["swap"] = dict(swap)   # 每次给一份"全 0"样本
                eng = ih.Engine(hub, cfg(), state, LOG)
                eng.run(live=False)
                state = copy.deepcopy(eng.state)      # 演练不落盘：记忆由调用方往下传
                slots = state["supply"].get("slots") or {}
                if i < 3:
                    self.assertNotIn("cc/m1", slots, f"第 {i} 次还不该认 0：{slots}")
                else:
                    self.assertEqual(slots["cc/m1"]["k"], 0)

    def test_shared_tier_is_never_flattened(self):
        """别人也挂在我的价位上时，绝不能把整档都当成自己剔光然后再涨价。"""
        rows = [row(pct=80.0, enabledProviderCount=175, totalProviderCount=175)]
        state = {"supply": {"slots": {"cc/m1": {"k": 12, "cnt": 20, "ts": time.time(),
                                                "method": "probe"}}}}
        hub = FakeHub(market={}, cards=[card([[2.0, 20], [3.0, 5]])], pool=pool(routable=26),
                      asks=asks(rows=rows))
        report = ih.Engine(hub, cfg(), state, LOG).run(live=False)
        r = report.rows[0]
        self.assertEqual(r.my_units, 12)                       # 实测：我在这一档 12 家
        self.assertEqual(r.rival_units, 8)                     # 20 - 12 = 8 个真对手
        self.assertAlmostEqual(r.floor, 2.0, places=6)         # 最低价仍是我这一档
        # 不许涨到同价对手头上：我这一档就是主力价，稳价档应该原地不动
        self.assertEqual(r.reason, ih.Reason.HOLD_AT_TARGET.value)
        self.assertEqual(r.anchor_pct_off, 80.0)

    def test_no_routable_account_means_zero_units(self):
        """平台说一个账号都不能路由 -> 任何模型的有效挂出都是 0（精确结论）。"""
        hub = FakeHub(market={}, cards=[card([[2.0, 5], [3.0, 50]])], pool=pool(routable=0),
                      asks=asks(rows=[row(pct=80.0)]))
        report = ih.Engine(hub, cfg(), {}, LOG).run(live=False)
        self.assertEqual(report.rows[0].my_units, 0)

    def test_shares_price_with_competitor_never_raises_above_them(self):
        """关键回归：别人也挂在我的价位上时，绝不能把整档剔光再涨到他头上。

        这正是"我用 upstream 的 175 当剔除数"会犯的错：剔光整档 -> floor 被抬到下一档
        -> '我已最便宜' -> 涨价 -> 比同价对手贵，白丢单。
        """
        # 我这档 20 家（我 12 + 别人 8），下一档 3.0
        rows = [row(pct=80.0, enabledProviderCount=175, totalProviderCount=175)]
        state = {"supply": {"slots": {"cc/m1": {"k": 12, "cnt": 20,
                                                 "ts": time.time(), "method": "probe"}}}}
        hub = FakeHub(market={}, cards=[card([[2.0, 20], [3.0, 5]])], pool=pool(routable=26),
                      asks=asks(rows=rows))
        report = ih.Engine(hub, cfg(), state, LOG).run(live=False)
        r = report.rows[0]
        self.assertEqual(r.my_units, 12)
        self.assertEqual(r.rival_units, 8)                    # 20 - 我 12 = 8 个真对手
        self.assertAlmostEqual(r.floor, 2.0, places=6)        # 最低价还是 2.0，没被剔光
        self.assertEqual(r.reason, ih.Reason.HOLD_AT_TARGET.value)
        self.assertEqual(r.anchor_pct_off, 80.0)

    def test_calibrates_slot_after_unique_write(self):
        """上一轮自己挪过价（只有我能占的价）-> 这轮簿里出现它 -> 用差分把家数量出来。"""
        rows = [row(pct=80.0)]                                # 我 2.0，簿里最低 3.0
        hub = FakeHub(market={}, cards=[card([[3.0, 5]])], pool=pool(routable=26),
                      asks=asks(rows=rows))

        def set_ask(slug, uuid, pct):
            hub.writes.append((slug, uuid, round(float(pct), 1)))
            rows[0]["pctOff"] = round(float(pct), 1)
            rows[0]["askInputPerMtok"] = f"{10.0 * (1 - float(pct) / 100.0):.6f}"
            return True

        hub.set_ask = set_ask
        state: dict = {}
        with mock.patch.object(ih_sensing, "SWAP_MIN_AGE", 0):
            ih.Engine(hub, cfg(), state, LOG).run(live=True)
            target = (state["supply"]["swap"]["cc/m1"])["p1"]
            self.assertGreater(target, 0)
            # 额度回来了：平台把我这一档挂出来，一共 4 家（我 4 个账号）
            hub.cards_data = [card([[target, 4], [3.0, 5]])]
            rows[0]["pctOff"] = round(100 * (1 - target / 10.0), 1)
            rows[0]["askInputPerMtok"] = f"{target:.6f}"
            report = ih.Engine(hub, cfg(), state, LOG).run(live=True)
        self.assertEqual(state["supply"]["slots"]["cc/m1"]["k"], 4)
        self.assertEqual(report.rows[0].my_units, 4)

    def test_zero_price_counts_as_unlisted(self):
        """ask=0（还没定价）不能当成"我最便宜"去主动上架。"""
        rows = [row(pct=50.0, askInputPerMtok="0.00000000")]
        hub = FakeHub(market={}, cards=[card([[2.0, 5]])], pool=pool(routable=26),
                      asks=asks(rows=rows))
        report = ih.Engine(hub, cfg(), {}, LOG).run(live=False)
        r = report.rows[0]
        self.assertEqual(r.action, "skip")
        self.assertEqual(r.reason, ih.Reason.SKIP_NOT_LISTED.value)
        self.assertEqual(hub.writes, [])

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

    def test_book_supply_measured_from_own_tier(self):
        """簿里我这一档有 12 家 -> 我的有效供给就是 12（不是 upstream 的 175）。"""
        rows = [row(pct=80.0, enabledProviderCount=175, totalProviderCount=175)]
        hub = FakeHub(market={}, cards=[card([[2.0, 12], [3.0, 513]])], pool=pool(routable=26),
                      asks=asks(rows=rows))
        report = ih.Engine(hub, cfg(), {}, LOG).run(live=False)
        self.assertEqual(report.rows[0].my_units, 12)

    def test_sold_does_not_report_the_whole_tier(self):
        """最近成交过只能证明"有货"，绝不能把整档家数当成我的家数。

        实测踩过的坑：deepseek-v4-flash 那一档 214 家（我最多 13 个号），
        结果界面显示"我 214 家"，对手比较直接失效。
        """
        rows = [row(pct=80.0, enabledProviderCount=173, totalProviderCount=173)]
        from datetime import datetime, timezone
        just_now = datetime.now(timezone.utc).isoformat().replace("+00:00", "+00")
        hub = FakeHub(market={}, cards=[card([[2.0, 214], [3.0, 50]])],
                      pool=pool(routable=13), asks=asks(rows=rows),
                      ledger=[{"model": "cc/m1", "created_at": just_now}])
        report = ih.Engine(hub, cfg(), {}, LOG).run(live=False)
        r = report.rows[0]
        self.assertEqual(r.my_units_source, "sold")
        self.assertEqual(r.my_units, 13)                       # min(214, 能接单 13)
        self.assertEqual(r.rival_units, 201)                   # 214 - 能接单 13（未实测时按上界剔）

    def test_only_me_means_no_competition(self):
        """整档都是我自己的账号（已校准）-> 没有对手 -> 不动（不能自己跟自己竞价）。"""
        rows = [row(pct=80.0, enabledProviderCount=7)]
        hub = FakeHub(market={}, cards=[card([[2.0, 7]])], pool=pool(), asks=asks(rows=rows))
        state = {"supply": {"slots": {"cc/m1": {"k": 7, "cnt": 7,
                                                "ts": time.time(), "method": "probe"}}}}
        report = ih.Engine(hub, cfg(), state, LOG).run(live=False)
        r = report.rows[0]
        self.assertIsNone(r.floor)
        self.assertFalse(r.rival_units)           # 一个对手都不剩 -> 没有可比对象
        self.assertEqual(r.my_units, 7)                        # 实测槽位
        self.assertEqual(r.my_model_enabled, 7)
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
        # 观察窗先过去：否则决策会停在"试价观察中"（那也是对的），测不到冷却本身
        state["estimate"]["cc/m1"]["trial"] = None
        report = ih.Engine(hub, c, state, LOG).run(live=True)
        self.assertEqual(len(hub.writes), first)
        r = report.rows[0]
        self.assertEqual(r.action, "hold")
        self.assertEqual(r.reason, "hold_cooldown")
        self.assertIn("冷却", r.note)
        self.assertIsNotNone(r.target_pct_off, "冷却中的行也要显示待下发的目标")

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
        hub = FakeHub(market={}, cards=[card([[2.0, 3]])], pool=pool(), asks=asks(rows=rows))
        report = ih.Engine(hub, cfg(), {}, LOG).run(live=False)
        self.assertEqual(len(report.rows), 1)
        r = report.rows[0]
        self.assertEqual(r.reason, "hold_paused")
        self.assertFalse(r.model_enabled)
        self.assertEqual(hub.writes, [])                       # 停售期间绝不写价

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

    def test_manual_stop_without_a_record_still_opens_the_switch(self):
        """别处手动关掉的模型：没有停售记录也要补一条，而且到点后真的打开平台开关。"""
        hub = self._hub(0.50)
        state: dict = {}                                   # 完全没有 paused 记录
        report = ih.Engine(hub, cfg(), state, LOG).run(live=True)
        self.assertEqual(report.rows[0].reason, "hold_paused")
        rec = state["paused"]["cc/m1"]
        self.assertEqual((rec["slug"], rec["uuid"]), ("cc", "cc-m1"))
        self.assertGreater(rec["until"], time.time())      # 补了一条默认窗口
        rec["until"] = time.time() - 1                     # 把窗口拨到过去
        ih.Engine(hub, cfg(), state, LOG).run(live=True)
        self.assertIn(("cc", "cc-m1", True), hub.toggles)  # 开关真的开了
        self.assertNotIn("cc/m1", state.get("paused") or {})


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

    def test_no_capacity_upstream_is_diagnosed_but_not_written(self):
        """账号全被抽干时：不下发任何改价，但**行照常出来**（否则界面变空表像坏了）。"""
        hub = FakeHub(market={}, cards=[card([[2.0, 1]])], pool=pool(routable=0),
                      asks=asks(rows=[row()]))
        report = ih.Engine(hub, cfg(), {}, LOG).run(live=True)
        self.assertEqual(hub.writes, [])
        self.assertEqual(report.examined, 1)
        self.assertFalse(report.rows[0].written)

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


class TestSupply(unittest.TestCase):
    """有效供给的精准判据：撮合簿里有没有我这一档 + 我自己的成交流水。"""

    def run_rounds(self, hub, c=None, rounds=1, live=False):
        """连续跑几轮。

        注意：**演练（dry-run）是零副作用的** —— 引擎不会改调用方传进去的 state，
        所以"跨轮记忆"要靠调用方自己接着往下传（服务端的 save_state 只在实盘做）。
        这里显式 deepcopy 上一轮的记忆，就是在演服务端那一步。
        """
        state: dict = {}
        report = None
        for _ in range(rounds):
            eng = ih.Engine(hub, c or cfg(), state, LOG)
            report = eng.run(live=live)
            state = copy.deepcopy(eng.state)
        return report, state

    def test_in_book_means_supply(self):
        """我的价在撮合簿里（== 公开最低价）-> 平台认我这条卖单，按名义供给比价。"""
        hub = FakeHub(market={}, cards=[card([[2.0, 50], [3.0, 5]])], pool=pool(routable=7),
                      asks=asks(rows=[row(pct=80.0)]))
        report, _ = self.run_rounds(hub)
        r = report.rows[0]
        self.assertTrue(r.my_units > 0)
        self.assertEqual(r.my_units_source, "estimate")     # 簿里有我，只是最近没成交
        self.assertEqual(r.rival_units, 43)                  # 50 - 能接单 7（我自己的账号已剔除）

    def test_unlisted_means_zero_supply(self):
        """我比公开最低价还便宜，撮合簿里却没有我这一档 -> 平台没挂我的单 = 我没有供给。

        这就是 cbcn/deepseek-v4.1-flash 的真实情况：便宜好几格却一单不出。
        """
        rows = [row(pct=80.0)]                     # 我 2.0；簿里最低 3.0（= pctOff 70）
        hub = FakeHub(market={}, cards=[card([[3.0, 513], [4.0, 5]])], pool=pool(routable=41),
                      asks=asks(rows=rows))

        def set_ask(slug, uuid, pct):              # 写进去并回读可见（模拟真实平台）
            hub.writes.append((slug, uuid, round(float(pct), 1)))
            rows[0]["pctOff"] = round(float(pct), 1)
            rows[0]["askInputPerMtok"] = f"{10.0 * (1 - float(pct) / 100.0):.6f}"
            return True

        hub.set_ask = set_ask
        # 清仓档：一直压在场内最低价下面一格，"簿里没我"这个状态才成立
        # （稳价档会把我抬进主力那一档，那是另一件事：跟平）
        report, state = self.run_rounds(hub, c=cfg(strategy="clear"), rounds=4, live=True)
        r = report.rows[0]
        self.assertEqual(r.my_units, 0)
        self.assertEqual(r.my_units_source, "no-book")
        self.assertTrue(r.unlisted)
        self.assertEqual(r.unlisted_rounds, 4)
        self.assertEqual(r.action, "hold")
        self.assertEqual(r.reason, ih.Reason.HOLD_NO_SUPPLY.value)
        self.assertIn("撮合簿", r.note)
        self.assertIn("不是价格问题", r.note)
        # 不追价：最终停在「最低价下方一格」，且从没比它更便宜；稳定后不再改价
        self.assertEqual(hub.writes[-1][2], 70.1)
        self.assertTrue(all(w[2] >= 70.1 for w in hub.writes), hub.writes)
        self.assertEqual(len(hub.writes), 1, hub.writes)     # 停车一次之后就不再动

    def test_resumes_pricing_when_supply_returns(self):
        """不一刀切：额度刷新 / 新增账号后簿里重新出现我这一档 -> 立刻恢复正常比价。"""
        hub = FakeHub(market={}, cards=[card([[3.0, 513], [4.0, 5]])], pool=pool(routable=41),
                      asks=asks(rows=[row(pct=80.0)]))
        report, state = self.run_rounds(hub, rounds=2, live=True)
        self.assertEqual(report.rows[0].my_units_source, "no-book")

        # 额度回来了：平台重新把我的 3.0 挂进簿里（撮合簿出现我这一档）
        # 主力价在 $3.2（513 家），我挂在 $3.0 -> 我比主力便宜，该抬价
        hub.cards_data = [card([[3.0, 5], [3.2, 513]])]
        hub.asks_data = asks(rows=[row(pct=70.0)])
        hub.writes.clear()
        report = ih.Engine(hub, cfg(), state, LOG).run(live=True)
        r = report.rows[0]
        self.assertNotEqual(r.my_units_source, "no-book")
        self.assertGreater(r.my_units, 0)
        self.assertEqual(r.unlisted_rounds, 0)
        self.assertEqual(r.action, "set")                   # 我比主力价便宜 -> 抬到主力价下面
        self.assertTrue(hub.writes)                         # 恢复改价
        self.assertLess(hub.writes[-1][2], 70.0)            # 更贵的方向（涨价）

    def test_unlisted_needs_two_rounds(self):
        """只差一轮不下结论：改价后公开目录会滞后，先等一轮再判。"""
        hub = FakeHub(market={}, cards=[card([[3.0, 513]])], pool=pool(),
                      asks=asks(rows=[row(pct=80.0)]))
        report, _ = self.run_rounds(hub)
        self.assertEqual(report.rows[0].my_units_source, "estimate")

    def test_recent_sale_proves_supply(self):
        """最近真成交过 -> 一定是有效供给（覆盖目录延迟等一切意外）。"""
        hub = FakeHub(market={}, cards=[card([[3.0, 513]])], pool=pool(),
                      asks=asks(rows=[row(pct=80.0)]),
                      ledger=[ledger_row("cc/m1", 60), ledger_row("cc/other", 20)])
        report, _ = self.run_rounds(hub, rounds=3)
        r = report.rows[0]
        self.assertEqual(r.my_units_source, "sold")
        self.assertLessEqual(r.last_sale_ago, 120)
        self.assertGreater(r.my_units, 0)

    def test_costlier_than_book_is_not_quota(self):
        """我比公开最低价贵、簿里也没我这一档 -> 是价格问题，不能判成没货。"""
        hub = FakeHub(market={}, cards=[card([[1.0, 50]])], pool=pool(),
                      asks=asks(rows=[row(pct=60.0)]))      # 我 4.0 > 公开最低 1.0
        report, _ = self.run_rounds(hub, rounds=3)
        self.assertEqual(report.rows[0].my_units_source, "estimate")
        self.assertGreater(report.rows[0].my_units, 0)

    def test_recovers_when_platform_lists_me_again(self):
        """平台重新把我挂出来（簿里最低价跌到我的价）-> 立刻退出"没挂出去"状态。"""
        hub = FakeHub(market={}, cards=[card([[3.0, 513]])], pool=pool(routable=41),
                      asks=asks(rows=[row(pct=80.0)]))
        state: dict = {}
        for _ in range(2):
            eng = ih.Engine(hub, cfg(), state, LOG)
            eng.run(live=False)
            state = copy.deepcopy(eng.state)          # 演练不落盘：记忆由调用方往下传
        self.assertTrue(state["supply"]["nobook"]["cc/m1"]["on"])

        hub.cards_data = [card([[2.0, 400], [3.0, 5]])]      # 簿里最低价跌到我的 2.0
        eng = ih.Engine(hub, cfg(), state, LOG)                # 演练不写调用方的 state
        report = eng.run(live=False)
        r = report.rows[0]
        self.assertFalse(r.unlisted)
        self.assertEqual(r.unlisted_rounds, 0)
        self.assertEqual(r.my_units_source, "estimate")
        self.assertGreater(r.my_units, 0)
        self.assertFalse(eng.state["supply"]["nobook"]["cc/m1"]["on"])

    def test_laggy_catalog_is_ignored(self):
        """两份公开数据对不上（/catalog 档位 vs /market 最低价）-> 目录还没刷新，不下结论。"""
        hub = FakeHub(market={"cc/m1": {"minAskIn": 4.0}},
                      cards=[card([[3.0, 513]])], pool=pool(),
                      asks=asks(rows=[row(pct=80.0)]))       # 我 2.0，簿里 3.0，但 market 说 4.0
        report, _ = self.run_rounds(hub, rounds=3)
        self.assertFalse(report.rows[0].unlisted)
        self.assertEqual(report.rows[0].unlisted_rounds, 0)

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
