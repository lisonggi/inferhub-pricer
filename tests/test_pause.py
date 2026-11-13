# -*- coding: utf-8 -*-
"""停售（pause）模块的测试 —— 只在这个模块的接口上测。

接口（seam）：
    PauseRecord(model, slug, uuid, since, until, ref_pct)
    should_resume(rec, ref_pct, now) -> (bool, why)
    PauseStore(state)  · get / put / drop / models
    status_text(rec, ref_pct, now) -> str        # 界面上那一句人话
    row_fields(rec, ref_pct) -> dict             # 停售行要带的数据

这些用例是**唯一**一份"什么时候恢复竞价"的规格：runner 与 console 都只调它。
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from inferhub_pricer.pause import (DEFAULT_PAUSE_MINUTES, RECOVER_PP, PauseRecord,
                                   PauseStore, row_fields, should_resume,
                                   status_text)

NOW = 1_700_000_000.0


def rec(ref_pct=95.0, minutes=DEFAULT_PAUSE_MINUTES, now=NOW, model="cc/m1"):
    return PauseRecord(model=model, slug="cc", uuid="u-1", since=now,
                       until=now + minutes * 60 if minutes else 0.0,
                       ref_pct=ref_pct)


class TestShouldResume(unittest.TestCase):
    """一条规则：市场主力价往回抬一格（或者到点）就恢复。"""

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

    def test_market_price_unknown_keeps_waiting(self):
        self.assertFalse(should_resume(rec(ref_pct=None), None, NOW)[0])

    def test_threshold_is_one_tick(self):
        self.assertAlmostEqual(RECOVER_PP, 0.1, places=9)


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


if __name__ == "__main__":
    unittest.main()
