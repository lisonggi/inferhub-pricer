# -*- coding: utf-8 -*-
"""撮合簿 → 定价的整链测试：**市场主力档里不能有我，价格必须一轮收敛**。

这两件事是用户最在意的（原话："如果把自己当成了主力整个策略就会出问题"）：
  1. 扣得不够 -> 主力档变成我自己 -> 永远"已对齐"，或者抢单档追着自己的影子下滑；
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
        for mode in ("shy", "steady", "fast", "clear"):
            path = cycle(mode, 84.7)
            ends[mode] = path[-1][0]
        self.assertLess(ends["shy"], ends["steady"])        # 抬价更贵（pctOff 更小）
        self.assertLess(ends["steady"], ends["fast"])       # 压价更便宜
        self.assertLessEqual(ends["fast"], ends["clear"])   # 目标=最便宜档 不会更贵
        self.assertAlmostEqual(ends["steady"], 85.3, places=1)
        self.assertAlmostEqual(ends["fast"], 85.4, places=1)


class TestNeverMyOwnReference(unittest.TestCase):
    """我是市场里最便宜的那个时，主力档必须来自**别人**。"""

    # 对手都比我贵（70.0% / 63.3% / 50.0%）
    OPP = ((0.066, 91), (0.08074, 202), (0.11, 181))

    def test_steady_raises_to_the_real_market_not_to_itself(self):
        path = cycle("steady", 85.0, opponents=self.OPP)
        self.assertEqual(path[0][2], control.SET)
        self.assertAlmostEqual(path[0][1], 70.0, places=1)   # 抬到对手主力档
        self.assertAlmostEqual(path[-1][0], 70.0, places=1)  # 然后停住

    def test_removed_equals_my_live_accounts(self):
        row = {"officialInputPerMtok": str(OFFICIAL), "pctOff": "85.0",
               "askInputPerMtok": str(price_of(OFFICIAL, 85.0)), "enabled": True}
        f = sensing.build(row, {"pricePointsIn": _book(85.0)}, {}, "cc/m1",
                          my_live=K, sales={})
        self.assertEqual(f.removed, K)
        # 我这一档正好 44 家 -> 扣完就没了，主力档落到 85.3（别人的那一档）
        self.assertAlmostEqual(pct_of(OFFICIAL, f.ref_price), 85.3, places=1)

    def test_rivals_sharing_my_price_survive(self):
        """这一档 100 家、我只占 44 家 -> 剩下 56 家是对手，主力档就是我这个价。"""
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

    修法：只扣**一份**（挑"家数最像我一整份挂单"的那档），绝不每档都扣 ——
    2026-11-30 线上事故就是"每档都扣"把一个 364 家的对手档抹掉了 199 家，
    主力档从 86.3% 跳到 50.0%，两分钟一个 36pp 的来回。
    """

    # 80% / 84.1%，再放一个更远的档位，保证卖家总数不被测试簿缩水
    BOOK = ((price_of(OFFICIAL, 84.1), 19), (price_of(OFFICIAL, 80.0), 93), (0.11, 600))

    def test_reference_is_stable_on_both_sides_of_the_move(self):
        """两边都停在 84.1%：6 家对手 ≥ 我 13 家的 33.3%（4.33）→ 按门槛算有分量。

        旧版还被全市场 1% 零星门槛挡着（总数 686 → 要 7 家），于是选 80% 的 80 家；
        用户门槛优先后 6 家也算，两边稳定在同一档（不再 80 ↔ 84.1 来回）。
        """
        for my_pct, old_pct in ((80.0, 84.1), (84.1, 80.0)):
            with self.subTest(my=my_pct):
                row = {"officialInputPerMtok": str(OFFICIAL), "pctOff": str(my_pct),
                       "askInputPerMtok": str(price_of(OFFICIAL, my_pct)), "enabled": True}
                f = sensing.build(
                    row, {"pricePointsIn": [list(x) for x in self.BOOK]}, {}, "cc/m1",
                    my_live=13, also_mine=(old_pct,), mine_age=8.0, sales={})
                self.assertAlmostEqual(pct_of(OFFICIAL, f.ref_price), 84.1, places=1,
                                       msg=f"my={my_pct} ref={f.ref_price} note={f.market_note}")
                self.assertEqual(f.floor_units, 6, "84.1% 档里只剩 6 个对手")
                # 每家只扣自己一次：同价对手数 = 那一档家数 − 我在售数
                self.assertEqual(f.rivals_at_mine, 80 if my_pct == 80.0 else 6,
                                 f"my={my_pct} 同价对手数不对")

    def test_a_fat_opponent_cluster_is_never_deducted(self):
        """线上 2026-11-30：我在 86.3%（199 个号），旧价 50.0% 那档 364 家**全是对手**。

        旧逻辑按"每档都扣"抹掉了 199 家对手 -> 主力档跳到 50.0% -> 引擎抬价到
        50.0%（平台最贵价）-> 下一拍再让回 86.3%。这条钉住"只扣一份"。
        """
        book = [[price_of(OFFICIAL, 86.3), 199 + 16],      # 我 199 + 对手 16
                [price_of(OFFICIAL, 67.8), 136],
                [price_of(OFFICIAL, 50.0), 364]]           # 对手的聚集档（不是我的旧价）
        row = {"officialInputPerMtok": str(OFFICIAL), "pctOff": "86.3",
               "askInputPerMtok": str(price_of(OFFICIAL, 86.3)), "enabled": True}
        f = sensing.build(row, {"pricePointsIn": book}, {}, "cc/m1",
                          my_live=199, also_mine=(50.0,), mine_age=8.0, sales={})
        self.assertEqual(f.removed, 199, "只扣我这一份")
        self.assertEqual(f.floor_units, 16, "我这一档里只剩 16 个对手")
        # 扣完只剩 16 家（不到我 199 家的一半）-> 这一档不参与选主力档，
        # 主力档落到下一个有分量的真对手档（见 market._reference / 2026-11-30）
        self.assertAlmostEqual(pct_of(OFFICIAL, f.ref_price), 67.8, places=1)
        self.assertEqual(f.sellers, 16 + 136 + 364, "对手的聚集档一家都不能少")


class TestPlatformFieldGlitch(unittest.TestCase):
    """线上 2026-11-30：`cheapestActivePct` 抽风，主力档变成平台最贵价，价格被顶到 50%。

    用户看到的就是"价格从 86.3% 跳到 50%，过两分钟又跳回来，改档位/改最高折扣都没用"。
    """

    OFFICIAL = 1.4
    BOOK = [[0.1918, 215],      # 86.3%（我 199 + 对手 16）
            [0.4508, 136],      # 67.8%
            [0.6986, 145],      # 50.1%
            [0.7, 364]]         # 50.0%（平台允许的最贵价）

    def _facts(self, active_pct):
        row = {"officialInputPerMtok": str(self.OFFICIAL), "pctOff": "86.3",
               "askInputPerMtok": "0.1918", "enabled": True,
               "cheapestActivePct": active_pct, "maxAskIn": "0.7"}
        return sensing.build(row, {"pricePointsIn": [list(x) for x in self.BOOK]}, {},
                             "cc/m1", my_live=199, sales={})

    def test_a_glitched_field_does_not_park_the_price_at_the_top(self):
        p = resolve({"strategy": "steady", "max_pct_off": 99.0}, "cc/m1")
        for active_pct in (14, 50, 99.5, None):
            with self.subTest(cheapestActivePct=active_pct):
                f = self._facts(active_pct)
                # 我 199 家占着 86.3% 那一档（扣完只剩 16 家）-> 它不算主力档；
                # 主力档是下一个有分量的真对手档 67.8%
                self.assertAlmostEqual(pct_of(self.OFFICIAL, f.ref_price), 67.8, places=1)
                d = control.decide(f, None, p)
                self.assertNotEqual(d.target_pct_off, 50.0,
                                    f"主力档被字段带偏了：{d.note}")

    def test_a_glitched_field_does_not_wipe_the_opponents(self):
        f = self._facts(50)
        self.assertEqual(f.removed, 199, "只扣我这一份")
        kept = {round(pct_of(self.OFFICIAL, p), 1): c for p, c in f.rival_book}
        self.assertEqual(kept.get(67.8), 136)
        self.assertEqual(kept.get(50.1), 145)
        self.assertEqual(kept.get(50.0), 364)


class TestCapIsAGuardrailNotAPrice(unittest.TestCase):
    """最高折扣只是护栏：收紧它把价格顶到上限，**取消后必须回到档位的锚点**。"""

    def test_tightening_then_clearing_the_cap_moves_the_price_both_ways(self):
        # 先按稳价收敛到对手的主力档
        path = cycle("steady", 84.7, rounds=3)
        anchor = path[-1][0]
        self.assertAlmostEqual(anchor, 85.3, places=1)

        # 收紧到 80：锚点 85.3 比它便宜 -> 夹到 80（封顶），价格被抬到 80
        p = resolve({"strategy": "steady", "max_pct_off": 80.0}, "cc/m1")
        row = {"officialInputPerMtok": str(OFFICIAL), "pctOff": str(anchor),
               "askInputPerMtok": str(price_of(OFFICIAL, anchor)), "enabled": True}
        f = sensing.build(row, {"pricePointsIn": _book(anchor)}, {}, "cc/m1",
                          my_live=K, sales={})
        d = control.decide(f, None, p)
        self.assertEqual(d.action, control.SET)
        self.assertAlmostEqual(d.target_pct_off, 80.0, places=1)
        self.assertTrue(d.capped, "被最高折扣夹住时要标成封顶")

        # 取消（放回 99）：必须回到 85.3，不能停在 80
        p2 = resolve({"strategy": "steady", "max_pct_off": 99.0}, "cc/m1")
        row2 = {"officialInputPerMtok": str(OFFICIAL), "pctOff": "80.0",
                "askInputPerMtok": str(price_of(OFFICIAL, 80.0)), "enabled": True}
        f2 = sensing.build(row2, {"pricePointsIn": _book(80.0)}, {}, "cc/m1",
                           my_live=K, sales={})
        d2 = control.decide(f2, None, p2)
        self.assertEqual(d2.action, control.SET, f"取消封顶后应该动：{d2.note}")
        self.assertAlmostEqual(d2.target_pct_off, 85.3, places=1)


class TestMyBlockDoesNotPinThePrice(unittest.TestCase):
    """2026-11-30 线上：cbcn 价格被自己钉在 93.1%（比下一个卖家便宜 11.7pp）。

    原因不是扣自己扣错了，而是**扣完还剩 55 家跟我同价** —— 主力档落在"我这一档"上，
    `稳价` 永远"已对齐"。规则：我加进去会占 ≥ 2/3 的档不算主力档（market._reference）。
    """

    OFFICIAL = 1.4
    MINE = 199
    TOTAL = 342
    # [价位, 家数]：我 199 家在 93.1%，其余是对手的档
    BOOK = [[0.0966, 254],      # 93.1%（我 199 + 跟价 55）
            [0.2604, 73],       # 81.4%
            [0.4508, 136],      # 67.8%
            [0.6986, 145],      # 50.1%
            [0.7, 209]]         # 50.0%

    def _facts(self, my_pct):
        row = {"officialInputPerMtok": str(self.OFFICIAL), "pctOff": str(my_pct),
               "askInputPerMtok": str(price_of(self.OFFICIAL, my_pct)), "enabled": True}
        return sensing.build(row, {"pricePointsIn": [list(x) for x in self.BOOK]}, {},
                             "cc/m1", my_live=self.MINE, my_total=self.TOTAL, sales={})

    def test_steady_raises_off_my_own_price(self):
        p = resolve({"strategy": "steady", "max_pct_off": 99.0}, "cc/m1")
        f = self._facts(93.1)
        self.assertAlmostEqual(pct_of(self.OFFICIAL, f.ref_price), 81.4, places=1)
        d = control.decide(f, None, p)
        self.assertEqual(d.action, control.SET, d.note)
        self.assertAlmostEqual(d.target_pct_off, 81.4, places=1)

    def test_it_stops_after_one_move(self):
        """落到 81.4% 之后必须停住 —— 不然就是一路跳到平台最贵价的棘轮。"""
        p = resolve({"strategy": "steady", "max_pct_off": 99.0}, "cc/m1")
        book = [[0.0966, 55],                 # 93.1%：我已经离开，只剩跟价的 55 家
                [0.2604, 73 + self.MINE],     # 81.4%：我 199 + 对手 73
                [0.4508, 136], [0.6986, 145], [0.7, 209]]
        row = {"officialInputPerMtok": str(self.OFFICIAL), "pctOff": "81.4",
               "askInputPerMtok": str(price_of(self.OFFICIAL, 81.4)), "enabled": True}
        f = sensing.build(row, {"pricePointsIn": book}, {}, "cc/m1",
                          my_live=self.MINE, my_total=self.TOTAL, sales={})
        d = control.decide(f, None, p)
        self.assertEqual(d.action, control.HOLD, d.note)
        self.assertEqual(d.reason, control.Reason.HOLD_AT_TARGET)

    def test_a_single_account_platform_is_untouched(self):
        """opencode-go 只有 1 个号：我占不到多数，主力档照旧是最便宜的有分量档。"""
        p = resolve({"strategy": "steady", "max_pct_off": 99.0}, "og/m1")
        book = [[0.0966, 8],        # 93.1%：我 1 家 + 7 个对手（真实市场）
                [0.2604, 73],       # 81.4%
                [0.4508, 136],      # 67.8%
                [0.7, 209]]         # 50.0%
        row = {"officialInputPerMtok": str(self.OFFICIAL), "pctOff": "93.1",
               "askInputPerMtok": str(price_of(self.OFFICIAL, 93.1)), "enabled": True}
        f = sensing.build(row, {"pricePointsIn": book}, {}, "og/m1",
                          my_live=1, my_total=1, sales={})
        self.assertEqual(f.ref_units, 7, "扣掉我 1 家，还剩 7 个对手")
        self.assertAlmostEqual(pct_of(self.OFFICIAL, f.ref_price), 93.1, places=1)
        d = control.decide(f, None, p)
        self.assertEqual(d.action, control.HOLD, d.note)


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
        一个没扣 -> 界面"主力 71 家"里 53 家是我自己 -> 主力档就是我自己 -> 反复抬价。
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


class TestStaleMemoryNeverEatsOpponents(unittest.TestCase):
    """2026-12-10 线上 `cbcn/glm-5.2`：我在 50%（0.7）的 85 家 = 全部在售号，
    对手在 80%（0.28）50 家。

    80% 正好是我最后一次写过的价 —— `drop_my_stale` 把 50 家对手当成"我的陈旧挂单"
    整档抹掉，界面上就变成"对手 0 家 / 没对手"（那一拍 `removed_mine=85,
    stale_dropped=1`，135 - 85 - 50 = 0）。

    我的那一块已经被 `minus_me` 认出来扣掉了，就不该再猜第二档是我。
    """

    def test_an_opponent_tier_that_matches_an_old_price_survives(self):
        official, my_pct, k, total = 1.4, 50.0, 85, 90
        my_price = round(price_of(official, my_pct), 8)
        book = [[0.28, 50], [my_price, k]]          # 0.28 = 80%（我上一轮的价，现在是对手）
        row = {"officialInputPerMtok": str(official), "pctOff": str(my_pct),
               "askInputPerMtok": str(my_price), "enabled": True}
        f = sensing.build(row, {"pricePointsIn": book}, {}, "cbcn/glm-5.2",
                          my_live=k, my_total=total,
                          also_mine=(80.0,), mine_age=1800.0, sales={})
        self.assertEqual(f.removed, k, "我这一块按在售数扣掉")
        self.assertEqual(f.sellers, 50, "剩下的 50 家是对手，不是我的陈旧挂单")
        self.assertAlmostEqual(pct_of(official, f.ref_price), 80.0, places=1)
        self.assertEqual(f.stale, 0)


class TestBookNotUpdated(unittest.TestCase):
    """簿里"我那一档"和在售账号数对不上时，怎么扣才不亏钱。

    扣自己用的 k = **在售账号数**（`/publisher/pool` 的 `routable`，界面上的「在售」）。
    但簿里我那一档的家数可能比它少（2026-12-02 实测：cbcn 在售 305，
    `kimi-k3.1-pro` 那一档只有 214 家）。两条边界：

        现价那一档 >= 在售数  ->  装得下我全部在售号，多出来的是同价对手（精确）
        现价那一档 <  在售数  ->  只有一部分号挂出去了；这一档的家数无从拆分。
                                  整档都算我的（方向是主力档往上移 = 抬价，不亏钱）；
                                  反过来把自己的价当市场价，就会跟着自己往下让（11-30 事故）。
    """

    def _facts(self, book, my_pct, live=527, total=573, also_mine=(), age=None,
               prev_tier=None):
        row = {"officialInputPerMtok": str(OFFICIAL), "pctOff": str(my_pct),
               "askInputPerMtok": str(price_of(OFFICIAL, my_pct)), "enabled": True}
        return sensing.build(row, {"pricePointsIn": [list(x) for x in book]}, {},
                             "cc/m1", my_live=live, my_total=total,
                             also_mine=also_mine, mine_age=age, sales={},
                             prev_tier=prev_tier, prev_tier_pct=my_pct)

    def test_a_partial_book_is_treated_as_mine_not_as_rivals(self):
        """簿里这一档 203 家、在售 527：不知道拆几成，就整档当成我的。

        方向是"主力档往上移"（抬价），而不是"把我自己的挂单算进市场"（跟跌）。
        界面同时不给同价对手数（`rivals_at_mine` 空）—— 说不准就不编。
        """
        book = [[price_of(OFFICIAL, 95.0), 203],      # 远小于在售 527
                [price_of(OFFICIAL, 80.0), 539]]
        f = self._facts(book, 95.0)
        self.assertEqual(f.removed, 203, "整档都当成我的扣掉（上限口径）")
        self.assertIsNone(f.book_synced)
        self.assertIsNone(f.rivals_at_mine, "拆不开就不编对手数")
        kept = {round(pct_of(OFFICIAL, p), 1): c for p, c in f.rival_book}
        self.assertEqual(kept.get(95.0, 0), 0)
        self.assertEqual(kept.get(80.0), 539, "别动别人的档")

    def test_all_accounts_drained_never_wipes_a_competitor_cluster(self):
        """在售 0（全抽干）时，簿里"我现价"那一档不可能是我的 —— 全是对手。

        2026-12-04 线上：170 个号全抽干，`asks` 仍报 50.1%，簿里 50.1% 有 134 家对手、
        88% 那档 12 家。拿账号总数（170）当 k → 整档对手被当成我扣掉，主力档从 88%
        跳到 50%，引擎"抬价"到平台允许的最贵价。在售 0 就该只按 1 家扣。
        """
        book = [[price_of(OFFICIAL, 88.0), 12],
                [price_of(OFFICIAL, 50.1), 134]]
        f = self._facts(book, 50.1, live=0, total=170, age=3600.0)
        self.assertEqual(f.removed, 1, "最多只扣 1 家（我一个号都接不了单）")
        kept = {round(pct_of(OFFICIAL, p), 1): c for p, c in f.rival_book}
        self.assertEqual(kept.get(50.1), 133, "对手的聚集档一家都不能多扣")
        self.assertEqual(round(pct_of(OFFICIAL, f.ref_price), 1), 88.0,
                         "主力档还是便宜那一档，不能被抬到最贵")

    def test_partial_own_tier_is_deducted_in_settle_when_no_tier_holds_my_block(self):
        """2026-12-25 线上 deepseek-v4.1-flash：平台按账号分批生效新价。

        在售 11、平台现价 90.3%、簿里 90.3%×4（我这一批刚生效的 4 个号）、
        90.0%×9（对手）、89.9%×2369…；刚写过 90.1%（ask 行还没跟上，prev_tier_pct=90.1）。
        没有任何一档装得下 11 家 -> 现价那 4 家必须整档算我的扣掉，不能当主力档。
        """
        off = 0.15
        book = [[round(price_of(off, 90.3), 8), 4],
                [round(price_of(off, 90.0), 8), 9],
                [round(price_of(off, 89.9), 8), 2369],
                [round(price_of(off, 85.0), 8), 67]]
        row = {"officialInputPerMtok": str(off), "pctOff": "90.3",
               "askInputPerMtok": str(round(price_of(off, 90.3), 8)), "enabled": True}
        f = sensing.build(row, {"pricePointsIn": book}, {}, "cbcn/deepseek-v4.1-flash",
                          my_live=11, my_total=117, also_mine=(90.1,),
                          mine_age=5.0, sales={}, prev_tier=0, prev_tier_pct=90.1,
                          ref_min_pct_of_mine=20.0)
        self.assertEqual(f.removed, 4, "现价那 4 家是我自己的号，整档扣掉")
        kept = {round(pct_of(off, p), 1): c for p, c in f.rival_book}
        self.assertEqual(kept.get(90.3, 0), 0)
        self.assertAlmostEqual(pct_of(off, f.ref_price), 90.0, places=1)
        self.assertEqual(f.ref_units, 9)

    def test_a_stale_tier_reading_never_deducts_the_opponent_cluster(self):
        """稳定状态（不是刚写完）：写价那一刻的档位家数早被对手进出磨平了。

        2026-12-04 线上（在售只剩 1 个号）：旧价 81% 那一档有 145 家对手，现价 88%
        那一档 12 家（我 + 11 个同价对手）。`prev_tier` 记的是 12、现在还是 12 →
        "没涨" → 旧逻辑优先去扣**旧价**那一档（那个号是我），于是我留在现价档、
        主力档又变成我自己的价。判据必须只在刚写完的 settle 窗口里用。
        """
        book = [[price_of(OFFICIAL, 81.0), 145],
                [price_of(OFFICIAL, 88.0), 12]]
        f = self._facts(book, 88.0, live=1, also_mine=(81.0,),
                        age=3600.0, prev_tier=12)
        self.assertEqual(f.removed, 1, "扣的是现价那一档（不是旧价的对手聚集档）")
        kept = {round(pct_of(OFFICIAL, p), 1): c for p, c in f.rival_book}
        self.assertEqual(kept.get(81.0), 145, "旧价那一档全是对手，一家都不能动")
        self.assertEqual(kept.get(88.0), 11)
        self.assertTrue(f.book_synced)
        self.assertEqual(f.rivals_at_mine, 11)

    def test_published_gate_uses_live_not_total(self):
        """539 家 = 在售 527 + 12 个同价对手。账号总数 573 不参与判断。"""
        book = [[price_of(OFFICIAL, 95.0), 539]]
        f = self._facts(book, 95.0)
        self.assertTrue(f.book_synced)
        self.assertEqual(f.removed, 527, "扣的是在售数，不是账号总数")
        self.assertEqual(f.rivals_at_mine, 12)

    def test_lag_deducts_the_old_price_tier_only(self):
        """刚改完价：簿里还在旧价（531 = 我 527 + 4 个对手），现价那档只有 3 个对手。"""
        book = [[price_of(OFFICIAL, 95.0), 3],
                [price_of(OFFICIAL, 90.0), 531]]
        f = self._facts(book, 95.0, also_mine=(90.0,), age=10.0)
        self.assertEqual(f.removed, 527, "我这一块在旧价那一档")
        kept = {round(pct_of(OFFICIAL, p), 1): c for p, c in f.rival_book}
        self.assertEqual(kept.get(90.0), 4)
        self.assertEqual(kept.get(95.0), 3)
        self.assertIsNone(f.rivals_at_mine, "我还没挂到 95.0，那一档不是我的对手数")


class TestPartialOwnBlock(unittest.TestCase):
    """2026-12-25 线上：kimi-k3.1-pro / deepseek-v4.1-flash 在售 6~11，平台簿里我那一档
    只有 4~6 家（每个模型有效挂出的号不一样 / 新价按账号分批生效）—— 自己和自己打架。"""

    OFFICIAL = 2.0

    def _row(self, pct=90.0):
        return {"officialInputPerMtok": str(self.OFFICIAL), "pctOff": str(pct),
                "askInputPerMtok": str(round(price_of(self.OFFICIAL, pct), 8)),
                "enabled": True}

    def _book(self, mine=5, rival=19):
        return [[round(price_of(self.OFFICIAL, 90.0), 8), mine],
                [round(price_of(self.OFFICIAL, 89.9), 8), rival],
                [round(price_of(self.OFFICIAL, 89.8), 8), 2388]]

    def test_calibrated_partial_tier_is_removed_and_price_holds(self):
        """账号级校准说 6 个号都在 90.0%，簿里现价档只有 5 家：
        整档 5 家都是我的 -> 扣掉 -> 主力档落到 89.9%（19 家）-> 压价一格正好是
        现价 90.0% -> 不动（不会再追自己写到 90.1 再写回来）。"""
        facts = sensing.build(
            self._row(90.0), {"pricePointsIn": self._book()}, {}, "cbcn/kimi-k3.1-pro",
            my_live=6, my_total=117, mine_age=5.0, sales={},
            prev_tier=5, prev_tier_pct=90.0,
            my_tiers={90.0: 6}, ref_min_pct_of_mine=20.0)
        self.assertEqual(facts.removed, 5)
        self.assertEqual(facts.effective_units, 5)
        self.assertEqual(facts.effective_pct, 90.0)
        kept = {round(pct_of(self.OFFICIAL, p), 1): c for p, c in facts.rival_book}
        self.assertEqual(kept.get(90.0, 0), 0, "自己的部分块不能留在对手簿里")
        self.assertAlmostEqual(pct_of(self.OFFICIAL, facts.ref_price), 89.9, places=1)
        self.assertEqual(facts.ref_units, 19)
        p = resolve({"strategy_target": "ref", "strategy_action": "cut",
                     "strategy_unit": "pct", "max_pct_off": 99.0},
                    "cbcn/kimi-k3.1-pro")
        d = control.decide(facts, None, p)
        self.assertNotEqual(d.action, control.SET, "压价一格就是现价，必须停住")

    def test_observed_effective_units_stops_old_opponent_cluster_stealing_me(self):
        """没有校准（过期）时用上一拍观察到的有效块 5：旧价 90.1% 有 19 家对手，
        即使 published=False 也必须扣现价这一档，不能去扣对手聚集档。"""
        book = self._book()
        book.insert(0, [round(price_of(self.OFFICIAL, 90.1), 8), 19])
        facts = sensing.build(
            self._row(90.0), {"pricePointsIn": book}, {}, "cbcn/kimi-k3.1-pro",
            my_live=11, my_total=117, also_mine=(90.1,), mine_age=5.0, sales={},
            prev_tier=5, prev_tier_pct=90.0,
            effective_units=5, effective_pct=90.0,
            ref_min_pct_of_mine=20.0)
        self.assertEqual(facts.removed, 5)
        kept = {round(pct_of(self.OFFICIAL, p), 1): c for p, c in facts.rival_book}
        self.assertEqual(kept.get(90.0, 0), 0, "现价档自己的 5 个号扣干净")
        self.assertEqual(kept.get(90.1), 19, "旧价档的对手聚集档一家都不能动")
        self.assertAlmostEqual(pct_of(self.OFFICIAL, facts.ref_price), 90.1, places=1,
                               msg="对手确实站在更便宜的 90.1% 上，主力档可以是它；"
                                   "绝不能是 90.0% 我自己")


    def test_fresh_calibration_overrides_an_older_smaller_effective_block(self):
        """在售号恢复变多（11 个）时，上一拍记的有效块 2 不能把新账压住：
        账号级核对说 11 个号都配置在 90.0%，簿里还在旧价 90.1%×11 -> 整块 11 扣掉。"""
        book = [[round(price_of(self.OFFICIAL, 90.1), 8), 11],
                [round(price_of(self.OFFICIAL, 89.9), 8), 19]]
        facts = sensing.build(
            self._row(90.0), {"pricePointsIn": book}, {}, "cbcn/kimi-k3.1-pro",
            my_live=11, my_total=117, also_mine=(90.1,), mine_age=30.0, sales={},
            effective_units=2, effective_pct=90.0,
            my_tiers={90.0: 11}, ref_min_pct_of_mine=20.0)
        self.assertEqual(facts.removed, 11)
        kept = {round(pct_of(self.OFFICIAL, p), 1): c for p, c in facts.rival_book}
        self.assertEqual(kept.get(90.1, 0), 0)
        self.assertAlmostEqual(pct_of(self.OFFICIAL, facts.ref_price), 89.9, places=1)


class TestBookLagOneStep(unittest.TestCase):
    """簿永远慢一拍：刚写完新价，簿里我的整块还在**旧价**那一档。

    2026-12-02 线上（cbcn/hy4-preview，真实簿）：

        81.4% × 3   80.0% × 11   68.0% × 14
        67.8% × 301   ← 全是同价对手（我还在 50.1% 时它就已经是 301）
        50.1% × 444   ← 我 299 + 对手 145
        50.0% × 682

    我把价从 50.1% 写到 67.8% 之后，簿还没刷新：67.8% 那一档"装得下我"（301 ≥ 299），
    于是那 301 个对手被当成我的号扣掉 299 家 -> 剩下的 2 家让主力档跳到 50.1%
    -> 下一拍又抬回 50.1% -> 再下一拍再让回 67.8%：16 秒一个来回。

    判据不是"装得下"，而是**写之前那一档有几家**（`prev_tier`）：一点没涨 = 还没挂上去。
    """

    OFFICIAL = 0.834
    BOOK = None

    def _book(self, current=444, target=301):
        from inferhub_pricer.price import price_of
        return [[price_of(self.OFFICIAL, 81.4), 3],
                [price_of(self.OFFICIAL, 80.0), 11],
                [price_of(self.OFFICIAL, 68.0), 14],
                [price_of(self.OFFICIAL, 67.8), target],
                [price_of(self.OFFICIAL, 50.1), current],
                [price_of(self.OFFICIAL, 50.0), 682]]

    def _facts(self, book, prev_tier=301):
        from inferhub_pricer.price import price_of
        row = {"officialInputPerMtok": str(self.OFFICIAL), "pctOff": "67.8",
               "askInputPerMtok": str(price_of(self.OFFICIAL, 67.8)), "enabled": True}
        return sensing.build(row, {"pricePointsIn": book}, {}, "cbcn/hy4-preview",
                             my_live=299, also_mine=(50.1,), mine_age=5.0, sales={},
                             prev_tier=prev_tier, prev_tier_pct=67.8)

    def test_the_book_still_has_my_block_at_the_old_price(self):
        f = self._facts(self._book())
        kept = {round(pct_of(self.OFFICIAL, p), 1): c for p, c in f.rival_book}
        self.assertEqual(f.removed, 299, "扣的是旧价那一档的我")
        self.assertEqual(kept.get(67.8), 301, "现价那 301 家是对手，一家都不能少")
        self.assertEqual(kept.get(50.1), 145)
        self.assertAlmostEqual(pct_of(self.OFFICIAL, f.ref_price), 67.8, places=1)
        self.assertFalse(f.book_synced, "簿还没挂上我这次的价格")
        self.assertIsNone(f.rivals_at_mine)

    def test_once_the_book_grows_by_my_block_it_is_mine(self):
        """簿刷新了：67.8% 那一档从 301 涨到 600（我 299 家到了）—— 这才是我的。"""
        f = self._facts(self._book(current=145, target=600))
        self.assertEqual(f.removed, 299)
        self.assertTrue(f.book_synced)
        self.assertEqual(f.rivals_at_mine, 301)
        self.assertAlmostEqual(pct_of(self.OFFICIAL, f.ref_price), 67.8, places=1)


class TestMainPriceAfterStaleDrop(unittest.TestCase):
    """2026-12-15 线上：85% 的 97 家对手被 drop_my_stale 误删 -> 71.3%（68 家）成了主力。

    簿（官方价 0.15）：
        85.1% 20 / 85.0% 97 / 71.4% 358（我的旧块）/ 71.3% 68 / 70.3% 3684 / 50% 4
    我刚写 85.0，平台簿还没刷新；现价 70.5 不在簿里 -> removed==0 -> 才轮到 drop_my_stale。
    正确：只丢 71.4%（≈ 我 359 个号），85.0 的 97 家留下来，且 >= 家数门槛 30 -> 主力 85%。
    """
    OFFICIAL = 0.15

    def test_real_opponent_tier_survives_and_becomes_the_reference(self):
        prices = [(price_of(self.OFFICIAL, p), c) for p, c in (
            (85.1, 20), (85.0, 97), (71.4, 358), (71.3, 68),
            (70.3, 3684), (50.0, 4))]
        book = [[round(p, 8), c] for p, c in prices]
        row = {"officialInputPerMtok": str(self.OFFICIAL), "pctOff": "70.5",
               "askInputPerMtok": str(round(price_of(self.OFFICIAL, 70.5), 8)),
               "enabled": True}
        facts = sensing.build(
            row, {"pricePointsIn": book}, {}, "cbcn/deepseek-v4.1-flash",
            my_live=359, my_total=573,
            also_mine=(85.0, 70.5, 71.4), sales={},
            ref_min_units=30)
        self.assertIsNotNone(facts)
        self.assertAlmostEqual(pct_of(self.OFFICIAL, facts.ref_price), 85.0, places=1)
        self.assertEqual(facts.ref_units, 97, "85.0% 那档 97 家对手必须留下来当主力")
        self.assertAlmostEqual(facts.rival_floor_pct, 85.1, places=1)   # 20 家那档还在

    def test_my_block_one_account_short_is_still_deducted(self):
        """在售 359、簿里我这一档 358（刷新时序差 1 家）：刚写完的 90 秒里也要扣掉。

        2026-12-15 线上：358 < 359 -> minus_me 认不出，主力档=我的价；「压价」每拍 -0.1。
        现在允许差 2%（`MY_BLOCK_TOLERANCE_PCT`）以内，358 就是我的块。
        """
        book = ((round(price_of(self.OFFICIAL, 85.1), 8), 358),
                (round(price_of(self.OFFICIAL, 85.0), 8), 97),
                (round(price_of(self.OFFICIAL, 70.0), 8), 1000))
        row = {"officialInputPerMtok": str(self.OFFICIAL), "pctOff": "85.1",
               "askInputPerMtok": str(round(price_of(self.OFFICIAL, 85.1), 8)),
               "enabled": True}
        facts = sensing.build(
            row, {"pricePointsIn": [list(x) for x in book]}, {}, "cbcn/glm-5.3",
            my_live=359, my_total=573, mine_age=5.0, sales={},
            prev_tier=358, prev_tier_pct=85.1, ref_min_units=30)
        self.assertIsNotNone(facts)
        self.assertEqual(facts.removed, 358, "358 家 ≈ 在售 359，必须当成我的块扣掉")
        self.assertAlmostEqual(pct_of(self.OFFICIAL, facts.ref_price), 85.0, places=1)
        self.assertEqual(facts.ref_units, 97)


if __name__ == "__main__":
    unittest.main()
