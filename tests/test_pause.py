# -*- coding: utf-8 -*-
"""停售（pause）模块的测试 —— 只在这个模块的接口上测。

接口（seam）：
    PauseRecord(model, slug, uuid, since, until, ref_pct, blocked="")
    should_resume(rec, ref_pct, now) -> (bool, why)
    PauseStore(state)  · get / put / drop / models
    status_text(rec, ref_pct, now) -> str        # 界面上那一句人话
    row_fields(rec, ref_pct) -> dict             # 停售行要带的数据
    mark_not_served(rec) -> PauseRecord          # 平台说"不在本套餐里"：永久挡住自动恢复

这些用例是**唯一**一份"什么时候恢复竞价"的规格：runner 与 console 都只调它。
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from inferhub_pricer.pause import (BLOCKED_NOT_SERVED, DEFAULT_PAUSE_MINUTES, RECOVER_PP,
                                   PauseRecord, PauseStore, cleared_fields, mark_not_served,
                                   row_fields, should_resume, status_text)

NOW = 1_700_000_000.0


def rec(ref_pct=95.0, minutes=DEFAULT_PAUSE_MINUTES, now=NOW, model="cc/m1"):
    return PauseRecord(model=model, slug="cc", uuid="u-1", since=now,
                       until=now + minutes * 60 if minutes else 0.0,
                       ref_pct=ref_pct)


class TestShouldResume(unittest.TestCase):
    """一条规则：市场主力档往回抬一格（或者到点）就恢复。"""

    def test_one_tick_of_recovery_is_enough(self):
        """0.1pp 就算回升 —— 折扣的步进就是 0.1，等 1pp 几乎等不到。"""
        ok, why = should_resume(rec(ref_pct=95.1), 95.0, NOW)
        self.assertTrue(ok)
        self.assertIn("95.1", why)

    def test_flat_market_keeps_waiting(self):
        ok, why = should_resume(rec(ref_pct=95.0), 95.0, NOW)
        self.assertFalse(ok)
        self.assertIn("还没", why)

    def test_market_moving_down_keeps_waiting(self):
        """市场更便宜了（折扣变大）说明还在打，继续等。"""
        self.assertFalse(should_resume(rec(ref_pct=95.0), 96.0, NOW)[0])

    def test_timeout_resumes_even_if_market_is_flat(self):
        ok, why = should_resume(rec(ref_pct=95.0, minutes=3), 95.0, NOW + 3 * 60 + 1)
        self.assertTrue(ok)
        self.assertIn("时长", why)

    def test_manual_pause_never_times_out(self):
        """「一直停」= until 为 0：只能手动恢复，不能到点自己开。"""
        ok, _why = should_resume(rec(ref_pct=95.0, minutes=0), 95.0, NOW + 86400)
        self.assertFalse(ok)

    def test_manual_pause_ignores_market_recovery(self):
        """「一直停」也不认"市场回升"那条 —— 2026-12-02 线上就是这么自己解开的。

        实测日志：19:51:38 停售（一直停）-> 19:52:03 "自动恢复竞价 —— 市场主力档从
        95.3% 回到 95%（对手抬回去了 0.3pp）"，25 秒就解开；用户再设一次又解开。
        """
        ok, why = should_resume(rec(ref_pct=95.3, minutes=0), 95.0, NOW + 10)
        self.assertFalse(ok, "一直停不许被市场回升解开")
        self.assertIn("手动恢复", why)

    def test_manual_pause_status_never_says_resuming(self):
        r = rec(ref_pct=95.3, minutes=0)
        text = status_text(r, 95.0, NOW + 10)
        self.assertIn("一直停", text)
        self.assertNotIn("正在恢复", text)
        self.assertFalse(row_fields(r, 95.0)["pauseReady"], "一直停永远不算 ready")

    def test_market_price_unknown_keeps_waiting(self):
        self.assertFalse(should_resume(rec(ref_pct=None), None, NOW)[0])

    def test_threshold_is_one_tick(self):
        self.assertAlmostEqual(RECOVER_PP, 0.1, places=9)

    def test_not_served_never_resumes(self):
        """平台说「不在本套餐里」是永久条件：到点、市场回升都不许再自动恢复。

        线上实测（2026-11-28）：4 个模型每 20 秒各刷一条 404 error，记录永远删不掉。
        """
        blocked = mark_not_served(rec(ref_pct=95.0, minutes=0))
        ok, why = should_resume(blocked, 94.0, NOW + 86400)   # 市场回升 + 早早到点
        self.assertFalse(ok)
        self.assertEqual(why, BLOCKED_NOT_SERVED)
        self.assertFalse(should_resume(blocked, 95.0, NOW)[0])

    def test_not_served_survives_roundtrip(self):
        """blocked 要落盘：重启之后仍然不许自动重试。"""
        blocked = mark_not_served(rec(ref_pct=95.0))
        again = PauseRecord.from_dict("cc/m1", blocked.to_dict())
        self.assertEqual(again, blocked)
        self.assertFalse(should_resume(again, 94.0, NOW + 86400)[0])

    def test_legacy_record_without_blocked_still_works(self):
        """老 state 里没有 blocked 键：默认空串，行为与以前完全一致。"""
        r = PauseRecord.from_dict("cc/m1", {"ts": NOW, "until": NOW + 300,
                                            "refPct": 95.0, "slug": "cc", "uuid": "u-1"})
        self.assertEqual(r.blocked, "")
        self.assertTrue(should_resume(r, 94.0, NOW)[0])


class TestRecord(unittest.TestCase):
    def test_roundtrip(self):
        a = rec(ref_pct=95.25, minutes=5)
        b = PauseRecord.from_dict("cc/m1", a.to_dict())
        self.assertEqual(a, b)

    def test_expired(self):
        self.assertFalse(rec(minutes=5).expired(NOW + 60))
        self.assertTrue(rec(minutes=5).expired(NOW + 5 * 60 + 1))
        self.assertFalse(rec(minutes=0).expired(NOW + 86400))     # 一直停

    def test_gained_and_need(self):
        r = rec(ref_pct=95.3)
        self.assertAlmostEqual(r.gained_pp(95.0), 0.3, places=6)
        self.assertAlmostEqual(r.need_pp(95.0), 0.0, places=6)
        self.assertAlmostEqual(rec(ref_pct=95.0).need_pp(94.8), 0.0, places=6)
        self.assertAlmostEqual(rec(ref_pct=95.0).need_pp(95.0), RECOVER_PP, places=6)


class TestStore(unittest.TestCase):
    def test_put_get_drop(self):
        state = {}
        store = PauseStore(state)
        self.assertFalse(store)
        store.put(rec())
        self.assertTrue(store)
        self.assertEqual(store.get("cc/m1").ref_pct, 95.0)
        self.assertEqual(store.models(), ["cc/m1"])
        store.drop("cc/m1")
        self.assertIsNone(store.get("cc/m1"))

    def test_reads_legacy_dict_records(self):
        """老版本把记录写成裸字典，读的时候要能认（升级不丢停售状态）。"""
        state = {"paused": {"cc/m1": {"ts": NOW, "until": NOW + 300,
                                      "refPct": 95.0, "slug": "cc", "uuid": "u-1"}}}
        r = PauseStore(state).get("cc/m1")
        self.assertEqual(r.slug, "cc")
        self.assertAlmostEqual(r.ref_pct, 95.0)

    def test_items_is_a_snapshot(self):
        store = PauseStore({})
        store.put(rec())
        items = store.items()
        store.drop("cc/m1")
        self.assertEqual(len(items), 1)          # 迭代中删除不会炸


class TestRowShape(unittest.TestCase):
    """停售行要带给界面的东西：涨跌、还差多少、剩余时间、够不够恢复了。"""

    def test_row_fields(self):
        r = rec(ref_pct=95.2, minutes=5)
        f = row_fields(r, 95.0)
        self.assertAlmostEqual(f["pauseRefPct"], 95.2)
        self.assertAlmostEqual(f["pauseGainedPp"], 0.2)
        self.assertAlmostEqual(f["pauseNeedPp"], 0.0)
        self.assertTrue(f["pauseReady"])
        self.assertAlmostEqual(f["pauseUntil"], NOW + 300)

    def test_row_fields_waiting(self):
        f = row_fields(rec(ref_pct=95.0, minutes=0), 95.0)
        self.assertFalse(f["pauseReady"])
        self.assertAlmostEqual(f["pauseNeedPp"], 0.1)
        self.assertIsNone(f["pauseUntil"])       # 一直停 -> 没有到点时间

    def test_status_text_says_what_is_happening(self):
        text = status_text(rec(ref_pct=95.0, minutes=5), 95.0, NOW + 60)
        self.assertIn("停售", text)
        self.assertIn("4 分", text)              # 还有 4 分多
        ready = status_text(rec(ref_pct=95.2), 95.0, NOW)
        self.assertIn("恢复", ready)

    def test_status_text_and_row_fields_say_blocked(self):
        """停售行要能解释「为什么不会自己回来」，而不是显示 0:00 像卡住了。"""
        blocked = mark_not_served(rec(ref_pct=95.0, minutes=5))
        text = status_text(blocked, 95.0, NOW + 3600)
        self.assertIn("停售", text)
        self.assertIn("套餐", text)
        f = row_fields(blocked, 95.0)
        self.assertEqual(f["pauseBlocked"], BLOCKED_NOT_SERVED)
        # 恢复之后要把这个标记一起清掉，否则行上会一直挂着"套餐不提供"
        self.assertIn("pauseBlocked", cleared_fields())
        self.assertIsNone(cleared_fields()["pauseBlocked"])
        self.assertIsNone(row_fields(rec(ref_pct=95.0), 95.0)["pauseBlocked"])


if __name__ == "__main__":
    unittest.main()
