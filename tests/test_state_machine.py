# -*- coding: utf-8 -*-
"""状态机测试：多个状态互相踩的时候，谁说了算。

这一份专测"跨轮记忆 × 手动操作 × 学习层"之间的相互作用 —— 也就是用户说的
"各种决策逻辑混乱、状态机也混乱"。每条用例都对应一个真实出过（或必然出）的问题：

    1. 待办销账：revert_to 已经做到了却还压着档位 -> 8 行永远"先不再抬"（线上实况）
    2. 换档位：旧档位留下的试价窗 / 冷却 / 恢复待办必须作废，否则新档位不生效
    3. 手动锁：你亲手定的价，锁定期内引擎不许覆盖；换档位立刻解锁
    4. 试价窗：刚让过价就别再追（否则每轮重启观察窗，永远测不出有没有用）
    5. 停车（没货）：不许开试价（20 分钟后会得出"降价无效"再把价弹上去）
    6. 冷却：改了原因就要连原因文案一起改，不能出现"冷却"配着"从 94.0 让到 94.1"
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
    """告诉引擎"上一轮就是稳价"：否则第一轮会被当成升级上来的那一次，先把旧待办清掉。"""
    Store(state).put_strategy_seen(0, "steady")


class TestTodosAreConsumed(unittest.TestCase):
    """一次性待办（回撤 / 恢复 / 撤回抬价）做到就销账 —— 不许压住档位。"""

    def test_deadlocked_revert_unblocks_the_gear(self):
        """**线上 8 行卡死的回归**。

        现场：档位切到「抢单」，可每一行的学习状态里还躺着
        `revert_to = 95.1`（= 抬价失败后"同步到市场价"），而我的价正好就是 95.1。
        决策每轮都去执行这条待办 -> 目标价 == 当前价 -> 变成 HOLD，于是
        `d.reason` 被改成"不用动"，引擎那行"已同步，清掉 revert_to"永远不执行。
        结果：抢单档永远不生效，界面写着"价格合适，不用动"。
        """
        state = {"estimate": {"cc/m1": {"revert_to": 80.0, "raise_ban_until": 1e12}}}
        mark_steady(state)                  # 上一轮就是稳价：这一轮才算"待办已经做到了"
        hub = hub_for(rows=[row(pct=80.0)])
        r = run(hub, state, strategy="fast").rows[0]
        self.assertEqual(r.reason, "undercut", "待办已经做到了，就该继续按档位走")
        self.assertAlmostEqual(r.target_pct_off, 80.1, places=6)
        self.assertIsNone(state["estimate"]["cc/m1"]["revert_to"], "待办必须销账")

    def test_revert_is_cleared_only_after_the_write(self):
        state = {"estimate": {"cc/m1": {"revert_to": 83.0}}}
        mark_steady(state)
        hub = hub_for(rows=[row(pct=80.0)])
        r = run(hub, state).rows[0]
        self.assertEqual(r.reason, "revert_raise")
        self.assertTrue(r.written)
        self.assertIsNone(state["estimate"]["cc/m1"]["revert_to"])

    def test_failed_write_keeps_the_todo(self):
        """写失败 / 平台不认 -> 待办留着，下一轮重试（不能悄悄吃掉）。"""
        state = {"estimate": {"cc/m1": {"revert_to": 83.0}}}
        mark_steady(state)

        def boom(slug, uuid, pct):
            raise RuntimeError("平台 500")

        hub = hub_for(rows=[row(pct=80.0)])
        hub.set_ask = boom
        r = run(hub, state).rows[0]
        self.assertEqual(r.write_error, "平台 500")
        self.assertAlmostEqual(state["estimate"]["cc/m1"]["revert_to"], 83.0, places=6)


class TestGearSwitchResetsLearning(unittest.TestCase):
    """换档位 = 一条新指令：旧档位的试价窗 / 冷却 / 待办全部作废。"""

    def test_switching_gear_clears_the_old_learning_state(self):
        state = {"meta": {"strategy_rev": 1, "strategy_seen": {"rev": 1, "value": "steady"}},
                 "estimate": {"cc/m1": {"ban_until": 1e12,
                                        "trial": {"p0": 79.9, "p1": 80.0, "dir": "cut",
                                                  "ts": time.time()}}}}
        hub = hub_for(rows=[row(pct=80.0)])
        first = run(hub, state).rows[0]
        self.assertEqual(first.action, "hold", "同一档位下：刚让过价，观察窗挡住再让")

        Store(state).bump_strategy_rev()          # 用户在界面上点了「抢单」
        r = run(hub, state, strategy="fast").rows[0]
        self.assertEqual(r.reason, "undercut", "换了档位，旧的观察窗/冷却必须作废")
        self.assertAlmostEqual(r.target_pct_off, 80.1, places=6)
        est = state["estimate"]["cc/m1"]
        self.assertIsNone(est["trial"])
        self.assertEqual(est["ban_until"], 0.0)

    def test_same_gear_again_counts_as_restart(self):
        """把档位切走再切回来、或在同一档上再点一次，都是"重新开始"的意思。"""
        state = {"meta": {"strategy_rev": 1, "strategy_seen": {"rev": 1, "value": "fast"}},
                 "estimate": {"cc/m1": {"ban_until": 1e12}}}
        hub = hub_for(rows=[row(pct=80.0)])
        self.assertEqual(run(hub, state, strategy="fast").rows[0].action, "hold")
        Store(state).bump_strategy_rev()          # 再点一次「抢单」
        self.assertEqual(run(hub, state, strategy="fast").rows[0].reason, "undercut")

    def test_old_state_is_cleaned_once_on_upgrade(self):
        """升级上来的第一轮：把旧版本留下的待办作废一次（这正是压住档位的那批东西）。"""
        state = {"estimate": {"cc/m1": {"ban_until": 1e12, "revert_to": 80.0}}}
        hub = hub_for(rows=[row(pct=80.0)])
        r = run(hub, state, strategy="fast").rows[0]
        self.assertEqual(r.reason, "undercut")     # 旧冷却/待办不再挡路
        self.assertEqual(Store(state).strategy_seen()["value"], "fast")
        est = state["estimate"]["cc/m1"]
        self.assertEqual(est["ban_until"], 0.0)
        self.assertIsNone(est["revert_to"])


class TestManualLock(unittest.TestCase):
    """你亲手定的价，锁定期内引擎不覆盖；换档位立刻解锁。"""

    def test_manual_price_is_not_overwritten(self):
        state = {}
        mark_steady(state)
        Store(state).put_manual(ManualRecord("cc/m1", pct_off=90.0, since=time.time(),
                                             until=time.time() + MANUAL_LOCK_SECONDS))
        hub = hub_for(rows=[row(pct=90.0)], points=((1.0, 50),))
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
        self.assertEqual(r.action, "set")          # 锁过期 -> 回到档位（稳价：90% -> 80%）

    def test_switching_gear_unlocks_immediately(self):
        state = {}
        Store(state).put_manual(ManualRecord("cc/m1", pct_off=90.0, since=time.time(),
                                             until=time.time() + MANUAL_LOCK_SECONDS))
        Store(state).put_strategy_seen(0, "steady")
        hub = hub_for(rows=[row(pct=90.0)], points=((1.0, 50),))
        self.assertEqual(run(hub, state, strategy="steady").rows[0].reason, "hold_manual")
        Store(state).bump_strategy_rev()
        r = run(hub, state, strategy="fast").rows[0]
        self.assertNotEqual(r.reason, "hold_manual", "换档位应该立刻解锁")
        self.assertEqual(r.action, "set")


class TestTrialAndParkInteraction(unittest.TestCase):
    """试价窗：只挡让价；没货停车不试价。"""

    def test_trial_blocks_a_second_cut_in_the_next_round(self):
        """刚让完一格，市场又往下挪一格：观察窗内不再跟着追（否则永远在重启观察窗）。"""
        state: dict = {}
        rows = [row(pct=79.9)]
        hub = hub_for(rows=rows, points=((2.0, 50),))

        def set_ask(slug, uuid, pct):                 # 模拟真实平台：写进去、读得回来
            hub.writes.append((slug, uuid, round(float(pct), 1)))
            rows[0]["pctOff"] = round(float(pct), 1)
            rows[0]["askInputPerMtok"] = f"{10.0 * (1 - float(pct) / 100.0):.6f}"
            return True

        hub.set_ask = set_ask
        first = run(hub, state, strategy="push").rows[0]      # 79.9 -> 80.3
        self.assertEqual(first.reason, "undercut")
        self.assertIsNotNone(state["estimate"]["cc/m1"]["trial"])

        hub.cards_data = [card([[1.98, 50]])]                  # 市场又便宜了一格
        second = run(hub, state, strategy="push").rows[0]
        self.assertEqual(second.reason, "hold_trial")
        self.assertEqual(second.note.count("观察窗"), 1)

    def test_parking_does_not_start_a_trial(self):
        state = {"supply": {"slots": {"cc/m1": {"k": 0, "cnt": 1, "ts": time.time(),
                                                "method": "probe"}}}}
        hub = hub_for(rows=[row(pct=60.0)], points=((2.0, 50),))
        r = run(hub, state).rows[0]
        self.assertEqual(r.reason, "park_no_supply")
        self.assertIsNone(state["estimate"]["cc/m1"]["trial"],
                          "停车不是价格实验，别给它开观察窗")


class TestRowSaysTheTruth(unittest.TestCase):
    """行上的"原因码 / 文案 / 短词 / 状态词"必须互相对得上。"""

    def test_cooldown_rewrites_the_row_text(self):
        hub = hub_for(rows=[row(pct=60.0)], points=((1.5, 50),))
        c = cfg(cooldown_seconds_per_model=300, verify_writes=False)
        state: dict = {}
        ih.Engine(hub, c, state, LOG).run(live=True)
        state["estimate"]["cc/m1"]["trial"] = None       # 观察窗先过去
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
        self.assertIn("稳价", projected["reasonText"])

    def test_verify_mismatch_drops_the_bogus_trial(self):
        """平台没认这次改价 -> 试价窗作废，否则下一轮被观察窗挡住、永远重试不了。"""
        hub = hub_for(rows=[row(pct=60.0)], points=((1.5, 50),))
        c = cfg(cooldown_seconds_per_model=300)          # 假平台收不下价 -> 回读不一致
        state: dict = {}
        r1 = ih.Engine(hub, c, state, LOG).run(live=True)
        self.assertTrue(r1.rows[0].written)
        self.assertEqual(len(r1.verify["mismatch"]), 1)
        self.assertIsNone(state["estimate"]["cc/m1"]["trial"])
        ih.Engine(hub, c, state, LOG).run(live=True)
        self.assertEqual(len(hub.writes), 2, "必须立刻重试")


if __name__ == "__main__":
    unittest.main()
