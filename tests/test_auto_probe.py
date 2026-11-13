# -*- coding: utf-8 -*-
"""给"自动重测供给"加测试：判定没号的要定期复查、冷却、暂停、号池抽干。"""
from __future__ import annotations

import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import inferhub_pricer as ih
import inferhub_pricer.engine as ih_engine


def mrow(model="cc/m1", *, my_units=14, source="measured", slot_stale=False,
         slot_method="probe", last_sale_ago=3600.0, model_enabled=True, routable=60):
    """造一行"决策结果"，只填自动重测关心的字段。"""
    r = ih.engine.ModelResult(model=model, slug="cc", uuid="u-1", upstream_model=model.split("/")[-1],
                              action="hold", reason="hold_no_change", official=2.0)
    r.my_units = my_units
    r.my_units_source = source
    r.slot_stale = slot_stale
    r.slot_method = slot_method
    r.last_sale_ago = last_sale_ago
    r.model_enabled = model_enabled
    r.routable = routable
    return r


class TestAutoProbeCandidates(unittest.TestCase):
    def setUp(self):
        self.state: dict = {}
        self.engine = ih.Engine(None, {"dry_run": False}, self.state, ih.Log(None, verbose=False))

    def test_zero_slots_is_rechecked_even_if_it_sold_a_minute_ago(self):
        """判定"没号"的格子要定期复查 —— 额度回来自动跟上（不看多久没卖）。"""
        row = mrow(my_units=0, source="measured", last_sale_ago=60.0)
        self.assertEqual(self.engine.auto_probe_candidates([row]), ["cc/m1"])

    def test_fresh_and_selling_is_left_alone(self):
        """刚卖出去过、实测又新鲜 -> 别去打扰（探针要抬价）。"""
        row = mrow(slot_stale=False, last_sale_ago=120.0)
        self.assertEqual(self.engine.auto_probe_candidates([row]), [])

    def test_stale_and_idle_is_picked(self):
        row = mrow(slot_stale=True, last_sale_ago=3600.0)
        self.assertEqual(self.engine.auto_probe_candidates([row]), ["cc/m1"])

    def test_never_sold_counts_as_idle(self):
        row = mrow(slot_stale=True, last_sale_ago=None)
        self.assertEqual(self.engine.auto_probe_candidates([row]), ["cc/m1"])

    def test_cooldown_blocks_a_second_probe(self):
        row = mrow(my_units=0)
        ih.Store(self.state).put_probe("cc/m1", time.time())
        self.assertEqual(self.engine.auto_probe_candidates([row]), [])

    def test_cooldown_expires(self):
        row = mrow(my_units=0)
        ih.Store(self.state).put_probe("cc/m1",
                                       time.time() - ih_engine.AUTO_PROBE_COOLDOWN - 1)
        self.assertEqual(self.engine.auto_probe_candidates([row]), ["cc/m1"])

    def test_paused_model_is_skipped(self):
        row = mrow(model_enabled=False, my_units=0)
        self.assertEqual(self.engine.auto_probe_candidates([row]), [])

    def test_drained_pool_is_skipped(self):
        """号池一个能接单的都没有：探针也测不出东西，等 pool 恢复。"""
        row = mrow(my_units=0, routable=0)
        self.assertEqual(self.engine.auto_probe_candidates([row]), [])

    def test_zero_slot_beats_stale_and_only_one_per_round(self):
        rows = [mrow("cc/slow", my_units=30, slot_stale=True, last_sale_ago=7200.0),
                mrow("cc/zero", my_units=0),
                mrow("cc/zero2", my_units=0, last_sale_ago=None)]
        picked = self.engine.auto_probe_candidates(rows)
        self.assertEqual(len(picked), 1, "一轮最多自动测一个（省限流额度）")
        self.assertEqual(picked[0], "cc/zero2", "没号的优先，其中越久没卖的越靠前")


if __name__ == "__main__":
    unittest.main(verbosity=2)
