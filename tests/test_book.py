# -*- coding: utf-8 -*-
"""撮合簿 → 定价的整链测试：**市场主力价里不能有我，价格必须一轮收敛**。

这两件事是用户最在意的（原话："如果把自己当成了主力整个策略就会出问题"）：
  1. 扣得不够 -> 主力价变成我自己 -> 永远"已对齐"，或者抢单档追着自己的影子下滑；
  2. 扣得太多 / 每轮扣法变一次 -> 参照价跳档 -> 每 5 分钟漂 0.1pp，永不停止。

用的簿是 2026-11-22 03:20 UTC 线上 `cbcn/deepseek-v4-flash` 的真实档位。
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from inferhub_pricer import control, sensing              # noqa: E402
from inferhub_pricer.params import resolve                # noqa: E402
from inferhub_pricer.price import pct_of, price_of         # noqa: E402

OFFICIAL = 0.22

# 线上真实簿里"别人的"档（把我那一档 84.7x44 摘掉之后剩下的）
OPPONENTS = (
    (0.03234, 29),      # 85.3%
    (0.03256, 57),      # 85.2%
    (0.03476, 91),      # 84.2%
    (0.0418, 91),       # 81.0%
    (0.044, 12),        # 80.0%
    (0.08074, 202),     # 63.3%（远离的死档）
    (0.11, 181),        # 50.0%（平台价格上限档）
)
K = 44                  # = /publisher/pool 的 routable（实测）


def _book(my_pct, k=K, opponents=OPPONENTS):
    """撮合簿 = 别人的档 + 我在当前价上的 k 家（平台就是这么算的）。"""
    merged: dict = {}
    for price, cnt in opponents:
        merged[round(price, 10)] = merged.get(round(price, 10), 0) + cnt
    if my_pct is not None and k > 0:
        price = round(price_of(OFFICIAL, my_pct), 8)
        merged[price] = merged.get(price, 0) + k
    return [[p, c] for p, c in sorted(merged.items())]


def cycle(mode, start_pct, rounds=20, k=K, opponents=OPPONENTS, my_live=None):
    """跑若干轮：每轮按当前价重建簿 -> 决策 -> 搬到目标价。返回每轮 (my, target, reason)。"""
    p = resolve({"strategy": mode, "max_pct_off": 99.0}, "cc/m1")
    live = k if my_live is None else my_live
    my = start_pct
    out = []
    for _ in range(rounds):
        row = {"officialInputPerMtok": str(OFFICIAL),
               "pctOff": str(my), "askInputPerMtok": str(price_of(OFFICIAL, my)),
               "enabled": True}
        card = {"pricePointsIn": _book(my, k, opponents)}
        facts = sensing.build(row, card, {}, "cc/m1", my_live=live, sales={})
        d = control.decide(facts, None, p)
        out.append((my, d.target_pct_off, d.action, d.reason))
        if d.action != control.SET or d.target_pct_off is None:
            break
        my = d.target_pct_off
    return out


class TestConvergence(unittest.TestCase):
    """五档都要**一轮到位**，然后停住（不许每轮 0.1pp 来回）。"""

    def test_every_tier_converges_in_one_move(self):
        for mode in ("shy", "steady", "fast", "push", "clear"):
            with self.subTest(mode=mode):
                path = cycle(mode, 84.7)
                sets = [step for step in path if step[2] == control.SET]
                self.assertEqual(len(sets), 1, f"{mode} 应该只改一次价：{path}")
                self.assertNotEqual(path[-1][2], control.SET, f"{mode} 没有收敛：{path}")

    def test_tiers_land_in_the_designed_order(self):
        ends = {}
        for mode in ("shy", "steady", "fast", "push", "clear"):
            path = cycle(mode, 84.7)
            ends[mode] = path[-1][0]
        self.assertLess(ends["shy"], ends["steady"])        # 惜售更贵（pctOff 更小）
        self.assertLess(ends["steady"], ends["fast"])       # 抢单更便宜
        self.assertLess(ends["fast"], ends["push"])         # 压价更便宜
        self.assertAlmostEqual(ends["steady"], 85.3, places=1)
        self.assertAlmostEqual(ends["fast"], 85.4, places=1)


class TestNeverMyOwnReference(unittest.TestCase):
    """我是市场里最便宜的那个时，主力价必须来自**别人**。"""

    # 对手都比我贵（70.0% / 63.3% / 50.0%）
    OPP = ((0.066, 91), (0.08074, 202), (0.11, 181))

    def test_steady_raises_to_the_real_market_not_to_itself(self):
        path = cycle("steady", 85.0, opponents=self.OPP)
        self.assertEqual(path[0][2], control.SET)
        self.assertAlmostEqual(path[0][1], 70.0, places=1)   # 抬到对手主力价
        self.assertAlmostEqual(path[-1][0], 70.0, places=1)  # 然后停住

    def test_removed_equals_my_live_accounts(self):
        row = {"officialInputPerMtok": str(OFFICIAL), "pctOff": "85.0",
               "askInputPerMtok": str(price_of(OFFICIAL, 85.0)), "enabled": True}
        f = sensing.build(row, {"pricePointsIn": _book(85.0)}, {}, "cc/m1",
                          my_live=K, sales={})
        self.assertEqual(f.removed, K)
        # 我这一档正好 44 家 -> 扣完就没了，主力价落到 85.3（别人的那一档）
        self.assertAlmostEqual(pct_of(OFFICIAL, f.ref_price), 85.3, places=1)

    def test_rivals_sharing_my_price_survive(self):
        """这一档 100 家、我只占 44 家 -> 剩下 56 家是对手，主力价就是我这个价。"""
        opponents = ((0.03366, 100 - K),) + OPPONENTS[3:]
        f = sensing.build(
            {"officialInputPerMtok": str(OFFICIAL), "pctOff": "84.7",
             "askInputPerMtok": str(price_of(OFFICIAL, 84.7)), "enabled": True},
            {"pricePointsIn": _book(84.7, opponents=opponents)}, {}, "cc/m1",
            my_live=K, sales={})
        self.assertEqual(f.removed, K)
        self.assertAlmostEqual(pct_of(OFFICIAL, f.ref_price), 84.7, places=1)
        self.assertEqual(f.floor_units, 100 - K)


class TestSettleWindowDoesNotFlip(unittest.TestCase):
    """刚改完价：平台会同时保留旧价 + 现价两份我的整块挂单。

    2026-11-29 线上实测（cbcn/kimi-k2.7）：我在 80% 时主力=84.1%，我在 84.1% 时
    主力=80%，每 8 秒来回改价。两档的家数其实是同一批账号被平台在旧价和现价各算
    了一遍：80% 档 93 家（我 13 + 对手 80），84.1% 档 19 家（我 13 + 对手 6）。
    只扣当前价那一档，另一档就留下 13 个"我"，刚好把它推过"有分量"的线。
    """

    # 80% / 84.1%，再放一个更远的档位，保证卖家总数不被测试簿缩水
    BOOK = ((price_of(OFFICIAL, 84.1), 19), (price_of(OFFICIAL, 80.0), 93), (0.11, 600))

    def test_reference_is_stable_on_both_sides_of_the_move(self):
        for my_pct, old_pct, want_units in (
            (80.0, 84.1, 80),      # 80 档 93 - 13，84.1 档 19 - 13 = 6（太薄）
            (84.1, 80.0, 80),
        ):
            with self.subTest(my=my_pct):
                row = {"officialInputPerMtok": str(OFFICIAL), "pctOff": str(my_pct),
                       "askInputPerMtok": str(price_of(OFFICIAL, my_pct)), "enabled": True}
                f = sensing.build(
                    row, {"pricePointsIn": [list(x) for x in self.BOOK]}, {}, "cc/m1",
                    my_live=13, also_mine=(old_pct,), mine_age=8.0, sales={})
                self.assertAlmostEqual(pct_of(OFFICIAL, f.ref_price), 80.0, places=1,
                                       msg=f"my={my_pct} ref={f.ref_price} note={f.market_note}")
                self.assertEqual(f.ref_units, want_units)
                self.assertEqual(f.floor_units, 6, "84.1% 档里只剩 6 个对手")


class TestPausedSnapshot(unittest.TestCase):
    """停售行 / 停售探测用的市场快照：也必须是"扣掉我"之后的数。

    「回升一格就恢复」拿 ref_pct 比大小；里面含我自己的话，等于拿自己的价当市场。
    """

    def test_market_snapshot_deducts_me(self):
        from inferhub_pricer.pricing import market_snapshot
        card = {"pricePointsIn": [[1.0, K], [2.0, 10]]}      # 1.0 = 官方价 10 的 90%
        ref_pct, ref_units, floor_pct = market_snapshot(
            card, 10.0, my_pct=90.0, my_live=K)
        self.assertAlmostEqual(ref_pct, 80.0, places=1)       # 我那一档被扣光了
        self.assertEqual(ref_units, 10)
        self.assertAlmostEqual(floor_pct, 80.0, places=1)

    def test_market_snapshot_without_me_keeps_the_whole_book(self):
        from inferhub_pricer.pricing import market_snapshot
        card = {"pricePointsIn": [[1.0, 5], [2.0, 10]]}
        ref_pct, ref_units, _ = market_snapshot(card, 10.0)
        self.assertAlmostEqual(ref_pct, 90.0, places=1)
        self.assertEqual(ref_units, 5)


class TestStaleBook(unittest.TestCase):
    """簿刷新滞后：旧价那一档里也全是我，必须一起扣掉。"""

    def test_previous_price_is_deducted_too(self):
        """刚改完价（10 秒前）：簿里还留着我 84.7 那一档的 44 家 -> 先扣旧价。"""
        stale = ((0.03366, K),) + OPPONENTS            # 0.03366 = 84.7%（我上一次的价）
        row = {"officialInputPerMtok": str(OFFICIAL), "pctOff": "85.3",
               "askInputPerMtok": str(price_of(OFFICIAL, 85.3)), "enabled": True}
        f = sensing.build(row, {"pricePointsIn": [[p, c] for p, c in stale]}, {},
                          "cc/m1", my_live=K, also_mine=(84.7,), mine_age=10.0, sales={})
        self.assertEqual(f.removed, K)
        self.assertAlmostEqual(pct_of(OFFICIAL, f.ref_price), 85.3, places=1)

    def test_steady_state_deducts_my_current_tier_not_the_old_ones(self):
        """稳定状态（上次改价是 15 分钟前）：簿里我已经在现价那一档，旧价那两档是对手。

        线上 2026-11-29 的 bug：额度被旧价档（其实全是对手）吃光了，我自己那 k 家
        一个没扣 -> 界面"主力 71 家"里 53 家是我自己 -> 主力价就是我自己 -> 反复让价。
        """
        current = round(price_of(OFFICIAL, 85.3), 8)   # 0.03234：我在这一档
        old = round(price_of(OFFICIAL, 85.2), 8)       # 0.03256：我上一轮的价，现在全是对手
        book = [[current, K + 18],                     # 62 家 = 我 44 + 对手 18
                [old, 100]]                            # 100 家全是对手
        row = {"officialInputPerMtok": str(OFFICIAL), "pctOff": "85.3",
               "askInputPerMtok": str(price_of(OFFICIAL, 85.3)), "enabled": True}
        f = sensing.build(row, {"pricePointsIn": book}, {}, "cc/m1",
                          my_live=K, also_mine=(85.2,), mine_age=900.0, sales={})
        self.assertEqual(f.removed, K, "扣的还是我 44 家")
        self.assertEqual(f.floor_units, 18, "最低档里不能有我（62 - 44）")
        self.assertEqual(f.ref_units, 18, "主力家数里不能有我")
        self.assertAlmostEqual(pct_of(OFFICIAL, f.ref_price), 85.3, places=1)
        self.assertEqual(f.sellers, K + 18 + 100 - K, "全簿也扣掉我 44 家")


if __name__ == "__main__":
    unittest.main()
