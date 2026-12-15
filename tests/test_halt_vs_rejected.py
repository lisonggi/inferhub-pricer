# -*- coding: utf-8 -*-
"""「熔断」和「这一轮被拒绝」是两件不同的事 —— 混在一起就会出一个点了没用的按钮。

线上真事：界面显示「解除熔断 14」，点下去提示「没有需要解除的熔断」。
原因：前端拿 reasonKind === "safety" 当熔断计数，而这一类里有四种东西：

    熔断      连续同向改价触发，持续 30 分钟，**可以解除**
    防砸价    有人挂出离谱低价，这单不跟        —— 当轮判断，下一轮重判
    额度用完  今天的抬价额度花光了              —— 明天自动恢复
    价格异常  算出来的目标价离谱，拒绝执行      —— 当轮判断

后三种没有"解除"这个动作。所以每行必须由后端说清：halted（能不能解除）、dumping（防砸价）、
actionLabel（动作列那一格短词），前端不许自己按 reasonKind 猜。
"""
from __future__ import annotations

import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import inferhub_pricer as ih
from inferhub_pricer import control, safety
from inferhub_pricer.control import Reason
from tests.fake_platform import FakeHub

LOG = ih.Log(None, verbose=False)


def cfg(**kw) -> dict:
    base = {"dry_run": False, "cooldown_seconds_per_model": 0, "verify_writes": True}
    base.update(kw)
    return base


def row(upid="m1", uuid="cc-m1", pct=84.0, **kw) -> dict:
    r = {
        "upstreamCatalogModelId": uuid, "upstreamModelId": upid,
        "enabled": True, "enabledProviderCount": 1,
        "officialInputPerMtok": "10.0", "officialOutputPerMtok": "50.0",
        "askInputPerMtok": f"{10.0 * (1 - pct / 100.0):.6f}",
        "askOutputPerMtok": f"{50.0 * (1 - pct / 100.0):.6f}",
        "pctOff": pct, "maxAskIn": 5.0, "maxAskOut": 25.0, "defaultDiscountPct": 100.0,
        "avgPriceIn": 1.0, "avgPriceRequests": 800, "modelStatus": "ok", "modality": "text",
    }
    r.update(kw)
    return r


def card(points, upid="m1", uuid="cc-m1") -> dict:
    return {"id": "c1", "slug": "cc", "prefix": "cc", "models": [
        {"id": uuid, "upstreamModelId": upid, "pricePointsIn": points,
         "pricePointsOut": [[p * 5, c] for p, c in points],
         "officialIn": "10.0", "officialOut": "50.0", "enabled": True}]}


def hub_for(rows, points=((1.6, 300),)):
    return FakeHub(market={}, cards=[card(list(points))],
                   pool={"upstreams": [{"upstreamSlug": "cc", "upstreamPrefix": "cc",
                                        "total": 3, "routable": 3, "avgRemainingPct": 70.0}]},
                   asks={"cc": {"upstreamSlug": "cc", "providerCount": 3, "asks": rows}})


class TestHaltedIsARealState(unittest.TestCase):
    def test_halted_row_says_it_and_can_be_cleared(self):
        # day 必须是"今天"：跨天那一轮安全层会把预算清零（顺带清掉旧的 halted 记录）
        state = {"safety": {"day": safety._today(time.time()), "cut_ticks": 0, "models": {},
                            "halted": {"cc/m1": time.time() + 600}, "streaks": {}}}
        # 让这一轮的决策是"想深层抬价"（清仓档：比最便宜档还便宜一格），熔断才会挡在它前面
        hub = hub_for([row(pct=84.0)], points=((1.4, 300),))
        report = ih.Engine(hub, cfg(strategy="clear"), state, LOG).run(live=True)
        r = report.rows[0]
        self.assertTrue(r.halted, "在熔断期里的行必须标出来（否则没有解除的入口）")
        self.assertEqual(r.row()["actionLabel"], "熔断")
        self.assertFalse(r.dumping)

        out = safety.clear(state)
        self.assertEqual(out["freed"], 1)
        self.assertIsNone(safety.halted_until(state, "cc/m1"))

    def test_not_halted_rows_are_not_counted(self):
        """没有熔断的时候，「解除熔断」一个都不该解 —— 但界面也不该说"有 14 个熔断"。"""
        state = {}
        report = ih.Engine(hub_for([row()]), cfg(), state, LOG).run(live=True)
        self.assertFalse(report.rows[0].halted)
        self.assertEqual(safety.clear(state)["freed"], 0)


class TestDumpingIsNotAHalt(unittest.TestCase):
    def test_dumping_row_is_flagged_but_not_halted(self):
        """有人挂出离谱低价（低于恶意砸价线）：这一档不跟，但那不是熔断，解除也没用。

        底下还有正经市场（5.0 x 50 家）时，照常用它定价 —— 只把那档砸价挂单忽略掉，
        并把这一行标成「有人砸价」（界面上的计数靠它）。
        """
        rows = [row(pct=84.0)]                             # 我 1.6
        # 最便宜档 0.02 = 官方价的 0.2%，低于默认砸价线 0.5% -> 绝对线判砸价
        hub = hub_for(rows, points=((0.02, 10), (5.0, 50)))
        state = {}
        report = ih.Engine(hub, cfg(), state, LOG).run(live=True)
        r = report.rows[0]
        self.assertTrue(r.dumping, "砸价没被标出来")
        self.assertFalse(r.halted, "砸价不是熔断")
        self.assertIn("砸价", r.note)
        self.assertEqual(safety.clear(state)["freed"], 0)

    def test_dumping_only_book_is_not_followed(self):
        """整本簿都低于砸价线 -> 不跟（这时才真的不动）。"""
        rows = [row(pct=84.0)]
        hub = hub_for(rows, points=((0.02, 10), (0.03, 5)))
        state = {}
        report = ih.Engine(hub, cfg(), state, LOG).run(live=True)
        r = report.rows[0]
        self.assertEqual(r.action, "hold")
        self.assertEqual(r.action_label, "防砸价")
        self.assertTrue(r.dumping)
        self.assertFalse(r.halted)


class TestShortLabels(unittest.TestCase):
    """动作列那一格短词：一个状态一个词，全由后端给。"""

    def test_each_state_has_its_own_word(self):
        self.assertEqual(control.short_label(Reason.HOLD_HALTED), "熔断")
        self.assertEqual(control.short_label(Reason.HOLD_SUSPICIOUS_FLOOR), "防砸价")
        self.assertEqual(control.short_label(Reason.HOLD_BUDGET), "今日不再让")
        self.assertEqual(control.short_label(Reason.HOLD_ABSURD), "价格异常")
        self.assertEqual(control.short_label(Reason.HOLD_STALE_DATA), "数据过期")
        self.assertEqual(control.short_label(Reason.HOLD_PAUSED), "停售")
        self.assertEqual(control.short_label(Reason.UNDERCUT), "改价")
        self.assertEqual(control.short_label(Reason.HOLD_NO_CHANGE), "不动")

    def test_capped_wins(self):
        """被最高折扣顶住的，一律说封顶（它不是熔断，也不是"不动"）。"""
        self.assertEqual(control.short_label(Reason.HOLD_AT_THRESHOLD, capped=True), "封顶")


if __name__ == "__main__":
    unittest.main(verbosity=2)
