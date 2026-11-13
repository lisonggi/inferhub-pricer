# -*- coding: utf-8 -*-
"""探针落点：必须挪到"簿里没人站"的价位再出价。

用户的原话："找一个折扣低的、没有人出价的位置去出价"。
新价位本来是空的 -> 簿里新冒出来的这几家必然全是我的号；读数最干净，
也不用赌别的卖家在这几十秒里不动。
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import inferhub_pricer as ih
from tests.fake_platform import SimPlatform


def plan_of(models) -> dict:
    plat = SimPlatform(models)
    eng = ih.Engine(plat.hub(), {"dry_run": True}, {}, ih.Log(None, verbose=False))
    out = eng.calibrate_slots(live=False)
    return out


class TestProbeLandsOnAFreeTier(unittest.TestCase):
    def test_steps_past_an_occupied_tier(self):
        """-2pp 正好压在别人档位（0.15 有 5 家）-> 再让一格到 0.152，那儿没人。"""
        out = plan_of([dict(slug="cc", upid="m1", official_in=2.0, official_out=10.0,
                            my_pct=94.5, comps_in=[(0.15, 5), (0.14, 2)], last_rate=1.0)])
        self.assertTrue(out["ok"])
        self.assertEqual(out["planned"]["m1"]["to"], 92.4)
        self.assertTrue(out["planned"]["m1"]["free"], "落点必须是没人出价的价位")

    def test_no_nudge_when_the_tier_is_already_empty(self):
        """-2pp 那儿本来就没人 -> 不废话，直接用。"""
        out = plan_of([dict(slug="cc", upid="m1", official_in=2.0, official_out=10.0,
                            my_pct=94.5, comps_in=[(0.13, 3)], last_rate=1.0)])
        self.assertEqual(out["planned"]["m1"]["to"], 92.5)
        self.assertTrue(out["planned"]["m1"]["free"])

    def test_global_calibration_also_lands_on_free_tiers(self):
        """全局校准走的是同一套落点逻辑：每一格的 to 都得是没人出价的价位。"""
        out = plan_of([
            dict(slug="cc", upid="m1", official_in=2.0, official_out=10.0,
                 my_pct=94.5, comps_in=[(0.15, 5), (0.14, 2)], last_rate=1.0),
            dict(slug="cc", upid="m2", official_in=4.0, official_out=20.0,
                 my_pct=96.0, comps_in=[(0.164, 3)], last_rate=1.0),
        ])
        self.assertTrue(out["ok"])
        self.assertEqual(len(out["planned"]), 2, "全局校准要把每一格都排进计划")
        for mid, p in out["planned"].items():
            self.assertTrue(p["free"], f"{mid} 的落点被别人占着：{p}")

    def test_never_walks_past_the_platform_ceiling(self):
        """再往贵让会越过平台允许的最贵价时，就停在允许的边界上，不会越界。"""
        out = plan_of([dict(slug="cc", upid="m1", official_in=2.0, official_out=10.0,
                            my_pct=90.0, comps_in=[(0.22, 4)], last_rate=1.0)])
        if not out.get("planned"):
            self.assertIn("没有可探测的模型", out.get("error") or "")
            return
        to = out["planned"]["m1"]["to"]
        self.assertGreaterEqual(to, 50.0)         # 平台折扣下限
        self.assertLess(to, 90.0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
