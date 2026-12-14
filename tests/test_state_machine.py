# -*- coding: utf-8 -*-
"""状态机测试：多个状态互相踩的时候，谁说了算。

这一份专测"跨轮记忆 × 用户操作 × 档位"之间的相互作用。每条用例都对应一个
真实出过（或必然出）的问题：

    1. 手动锁：你亲手定的价，锁定期内引擎不许覆盖；换档位立刻解锁
    2. 换档位：把档位切走再切回来、或同一档再点一次，都是"重新开始"
    3. 行文案：改了原因就要连原因文案 / 短词 / 状态词一起改
    4. 回读不一致：必须立刻重试，不能被冷却或别的状态挡住

价格只有一个来源（档位锚点），所以这里不再有"试价窗 / 回撤 / 恢复 / 停车"之间
的互踩 —— 那条链路已经整个删掉了（见 CHANGELOG 4.7.0）。
"""
from __future__ import annotations

import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import inferhub_pricer as ih
from inferhub_pricer.store import MANUAL_LOCK_SECONDS, ManualRecord, Store
from tests.fake_platform import FakeHub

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


def hub_for(rows=None, points=((2.0, 50),)):
    return FakeHub(market={}, cards=[card(list(points))], pool=pool(),
                   asks=asks(rows if rows is not None else [row(pct=80.0)]))


def run(hub, state, **kw):
    return ih.Engine(hub, cfg(**kw), state, LOG).run(live=True)


def mark_steady(state) -> None:
    """告诉引擎"上一轮就是 主力价·同价·折扣"：否则第一轮会被当成升级上来的那一次。"""
    Store(state).put_strategy_seen(0, {"cc": "ref:match:pct"})


class TestStrategySwitch(unittest.TestCase):
    """换策略组合 = 一条新指令；但**手动价**是更高优先级，不会被换策略解锁。"""

    def test_switching_strategy_keeps_the_manual_price(self):
        state = {}
        Store(state).put_manual(ManualRecord("cc/m1", pct_off=90.0, since=time.time(),
                                             until=time.time() + MANUAL_LOCK_SECONDS))
        Store(state).put_strategy_seen(0, {"cc": "ref:match:pct"})
        hub = hub_for(rows=[row(pct=90.0)], points=((2.0, 50),))
        self.assertEqual(run(hub, state).rows[0].reason, "hold_manual")

        Store(state).bump_strategy_rev()          # 用户在界面上换了策略
        r = run(hub, state, strategy_action="cut").rows[0]
        self.assertEqual(r.reason, "hold_manual", "手动 > 策略：换策略不许覆盖手动价")
        self.assertEqual(r.action, "hold")

    def test_same_strategy_again_is_still_a_new_instruction(self):
        """在同一组合上再点一次 = 重新开始（版本号 +1），但手动价仍然留着。"""
        state = {"meta": {"strategy_rev": 1,
                          "strategy_seen": {"rev": 1, "map": {"cc": "ref:cut:pct"}}}}
        Store(state).put_manual(ManualRecord("cc/m1", pct_off=90.0, since=time.time(),
                                             until=time.time() + MANUAL_LOCK_SECONDS))
        hub = hub_for(rows=[row(pct=90.0)], points=((2.0, 50),))
        self.assertEqual(run(hub, state, strategy_action="cut").rows[0].reason, "hold_manual")
        Store(state).bump_strategy_rev()          # 再点一次同一组合
        self.assertEqual(run(hub, state, strategy_action="cut").rows[0].reason, "hold_manual")

    def test_first_identification_keeps_existing_manual_locks(self):
        """升级上来的第一轮：手动价是用户的意图，不能因为"第一次识别"就被清掉。"""
        state = {}
        Store(state).put_manual(ManualRecord("cc/m1", pct_off=90.0, since=time.time(),
                                             until=time.time() + MANUAL_LOCK_SECONDS))
        hub = hub_for(rows=[row(pct=90.0)], points=((2.0, 50),))
        r = run(hub, state, strategy_action="cut").rows[0]
        self.assertEqual(r.reason, "hold_manual")
        self.assertEqual(Store(state).strategy_seen()["map"], {"cc": "ref:cut:pct"})


class TestManualLock(unittest.TestCase):
    """你亲手定的价，锁定期内引擎不覆盖。"""

    def test_manual_price_is_not_overwritten(self):
        state = {}
        mark_steady(state)
        Store(state).put_manual(ManualRecord("cc/m1", pct_off=90.0, since=time.time(),
                                             until=time.time() + MANUAL_LOCK_SECONDS))
        hub = hub_for(rows=[row(pct=90.0)], points=((2.0, 50),))
        r = run(hub, state).rows[0]
        self.assertEqual(r.reason, "hold_manual")
        self.assertEqual(r.action, "hold")
        self.assertIsNotNone(r.manual_until)
        self.assertEqual(hub.writes, [], "锁定期间一个价都不许写")

    def test_expired_lock_hands_control_back(self):
        state = {}
        mark_steady(state)
        Store(state).put_manual(ManualRecord("cc/m1", pct_off=90.0, since=time.time() - 900,
                                             until=time.time() - 1))
        hub = hub_for(rows=[row(pct=90.0)], points=((2.0, 50),))
        r = run(hub, state).rows[0]
        self.assertEqual(r.action, "set")          # 锁过期 -> 回到档位（稳价：抬回 80%）
        self.assertAlmostEqual(r.target_pct_off, 80.0, places=6)


class TestRowSaysTheTruth(unittest.TestCase):
    """行上的"原因码 / 文案 / 短词 / 状态词"必须互相对得上。"""

    def test_cooldown_rewrites_the_row_text(self):
        hub = hub_for(rows=[row(pct=60.0)], points=((1.5, 50),))
        c = cfg(cooldown_seconds_per_model=300, verify_writes=False)
        state: dict = {}
        ih.Engine(hub, c, state, LOG).run(live=True)
        r = ih.Engine(hub, c, state, LOG).run(live=True).rows[0]
        self.assertEqual(r.reason, "hold_cooldown")
        self.assertIn("冷却", r.reason_text)
        self.assertEqual(r.action_label, "冷却")

    def test_labels_and_state_come_from_the_same_reason(self):
        hub = hub_for(rows=[row(pct=80.0)])
        r = run(hub, {}).rows[0]
        self.assertEqual(r.reason, "hold_at_target")
        self.assertEqual(r.action_label, "已对齐")
        projected = r.row()
        self.assertEqual(projected["stateLabel"], "已对齐")
        self.assertIn("主力价", projected["reasonText"])

    def test_dont_lead_is_a_first_class_state(self):
        hub = hub_for(rows=[row(pct=80.0)], points=((2.0, 50),))
        r = ih.Engine(hub, cfg(strategy_action="cut"), {}, LOG).run(live=False).rows[0]
        self.assertEqual(r.reason, "hold_leading")
        self.assertEqual(r.action_label, "不领跌")
        self.assertEqual(r.row()["stateLabel"], "不领跌")

    def test_verify_mismatch_retries_immediately(self):
        """平台没收下改价 -> 清冷却，下一轮立刻重试。"""
        hub = hub_for(rows=[row(pct=60.0)], points=((1.5, 50),))
        c = cfg(cooldown_seconds_per_model=300)
        state: dict = {}
        r1 = ih.Engine(hub, c, state, LOG).run(live=True)
        self.assertTrue(r1.rows[0].written)
        self.assertEqual(len(r1.verify["mismatch"]), 1)
        ih.Engine(hub, c, state, LOG).run(live=True)
        self.assertEqual(len(hub.writes), 2, "必须立刻重试")


if __name__ == "__main__":
    unittest.main()
