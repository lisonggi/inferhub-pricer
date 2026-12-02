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

    修法：只扣**一份**（挑"家数最像我一整份挂单"的那档），绝不每档都扣 ——
    2026-11-30 线上事故就是"每档都扣"把一个 364 家的对手档抹掉了 199 家，
    主力价从 86.3% 跳到 50.0%，两分钟一个 36pp 的来回。
    """

    # 80% / 84.1%，再放一个更远的档位，保证卖家总数不被测试簿缩水
    BOOK = ((price_of(OFFICIAL, 84.1), 19), (price_of(OFFICIAL, 80.0), 93), (0.11, 600))

    def test_reference_is_stable_on_both_sides_of_the_move(self):
        for my_pct, old_pct in ((80.0, 84.1), (84.1, 80.0)):
            with self.subTest(my=my_pct):
                row = {"officialInputPerMtok": str(OFFICIAL), "pctOff": str(my_pct),
                       "askInputPerMtok": str(price_of(OFFICIAL, my_pct)), "enabled": True}
                f = sensing.build(
                    row, {"pricePointsIn": [list(x) for x in self.BOOK]}, {}, "cc/m1",
                    my_live=13, also_mine=(old_pct,), mine_age=8.0, sales={})
                self.assertAlmostEqual(pct_of(OFFICIAL, f.ref_price), 80.0, places=1,
                                       msg=f"my={my_pct} ref={f.ref_price} note={f.market_note}")
                self.assertEqual(f.floor_units, 6, "84.1% 档里只剩 6 个对手")
                # 每家只扣自己一次：同价对手数 = 那一档家数 − 我在售数
                self.assertEqual(f.rivals_at_mine, 80 if my_pct == 80.0 else 6,
                                 f"my={my_pct} 同价对手数不对")

    def test_a_fat_opponent_cluster_is_never_deducted(self):
        """线上 2026-11-30：我在 86.3%（199 个号），旧价 50.0% 那档 364 家**全是对手**。

        旧逻辑按"每档都扣"抹掉了 199 家对手 -> 主力价跳到 50.0% -> 引擎抬价到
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
        # 扣完只剩 16 家（不到我 199 家的一半）-> 这一档不参与选主力价，
        # 主力价落到下一个有分量的真对手档（见 market._reference / 2026-11-30）
        self.assertAlmostEqual(pct_of(OFFICIAL, f.ref_price), 67.8, places=1)
        self.assertEqual(f.sellers, 16 + 136 + 364, "对手的聚集档一家都不能少")


class TestPlatformFieldGlitch(unittest.TestCase):
    """线上 2026-11-30：`cheapestActivePct` 抽风，主力价变成平台最贵价，价格被顶到 50%。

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
                # 我 199 家占着 86.3% 那一档（扣完只剩 16 家）-> 它不算主力价；
                # 主力价是下一个有分量的真对手档 67.8%
                self.assertAlmostEqual(pct_of(self.OFFICIAL, f.ref_price), 67.8, places=1)
                d = control.decide(f, None, p)
                self.assertNotEqual(d.target_pct_off, 50.0,
                                    f"主力价被字段带偏了：{d.note}")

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
        # 先按稳价收敛到对手的主力价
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

    原因不是扣自己扣错了，而是**扣完还剩 55 家跟我同价** —— 主力价落在"我这一档"上，
    `稳价` 永远"已对齐"。规则：我加进去会占 ≥ 2/3 的档不算主力价（market._reference）。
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
        """opencode-go 只有 1 个号：我占不到多数，主力价照旧是最便宜的有分量档。"""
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


class TestBookNotUpdated(unittest.TestCase):
    """我挂出去的号可能比在售账号数少 —— 扣自己只能扣"真挂出去的家数"。

    2026-12-02 实测（cbcn，账号 573 / 在售 305，平台没有任何按模型的账号数字段）：

        把 deepseek-v4.1-flash 挪到一个空价位 -> 簿里出现 305 家（在售号全在）
        把 kimi-k3.1-pro        挪到一个空价位 -> 簿里出现 214 家（不是 305！）

    所以"簿里那一档 >= 在售数"只是个**上限判据**。两条边界：

        现价那一档 >= 在售数  ->  装得下我全部在售号，多出来的是同价对手（精确）
        现价那一档 <  在售数  ->  只有一部分号挂出去了；这一档的家数无从拆分。
                                  给上限（整档都算我的）：方向是主力价往上移 = 抬价，不亏钱；
                                  反过来把自己的价当市场价，就会跟着自己往下让（11-30 事故）。

    真正量到"这个模型挂出去几家"（写价搬家时的家数增量 / 用户点「实测挂出数」）之后，
    用精确值，连同价对手都能算准。
    """

    def _facts(self, book, my_pct, live=527, total=573, also_mine=(), age=None,
               prev_tier=None, prev_listed=None):
        row = {"officialInputPerMtok": str(OFFICIAL), "pctOff": str(my_pct),
               "askInputPerMtok": str(price_of(OFFICIAL, my_pct)), "enabled": True}
        return sensing.build(row, {"pricePointsIn": [list(x) for x in book]}, {},
                             "cc/m1", my_live=live, my_total=total,
                             also_mine=also_mine, mine_age=age, sales={},
                             prev_tier=prev_tier, prev_tier_pct=my_pct,
                             prev_listed=prev_listed)

    def test_a_partial_book_is_treated_as_mine_not_as_rivals(self):
        """簿里这一档 203 家、在售 527：不知道拆几成，就整档当成我的。

        方向是"主力价往上移"（抬价），而不是"把我自己的挂单算进市场"（跟跌）。
        界面同时不给同价对手数（`rivals_at_mine` 空）—— 说不准就不编。
        """
        book = [[price_of(OFFICIAL, 95.0), 203],      # 远小于在售 527
                [price_of(OFFICIAL, 80.0), 539]]
        f = self._facts(book, 95.0)
        self.assertEqual(f.removed, 203, "整档都当成我的扣掉（上限口径）")
        self.assertIsNone(f.book_synced)
        self.assertIsNone(f.rivals_at_mine, "拆不开就不编对手数")
        self.assertEqual(f.listed, 203, "上限：这一档最多 203 家是我的")
        self.assertFalse(f.listed_exact)
        kept = {round(pct_of(OFFICIAL, p), 1): c for p, c in f.rival_book}
        self.assertEqual(kept.get(95.0, 0), 0)
        self.assertEqual(kept.get(80.0), 539, "别动别人的档")

    def test_measured_listed_gives_the_exact_rival_count(self):
        """量到过"这个模型只挂出去 214 家"：233 家那一档 -> 同价对手 19 家（精确）。"""
        book = [[price_of(OFFICIAL, 95.0), 233]]
        f = self._facts(book, 95.0, prev_listed=214)
        self.assertEqual(f.removed, 214, "扣的是量到的 214 家，不是在售 527")
        self.assertTrue(f.book_synced)
        self.assertEqual(f.rivals_at_mine, 19)
        kept = {round(pct_of(OFFICIAL, p), 1): c for p, c in f.rival_book}
        self.assertEqual(kept.get(95.0), 19, "同一档里的 19 个对手要留下")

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


class TestBookLagOneStep(unittest.TestCase):
    """簿永远慢一拍：刚写完新价，簿里我的整块还在**旧价**那一档。

    2026-12-02 线上（cbcn/hy4-preview，真实簿）：

        81.4% × 3   80.0% × 11   68.0% × 14
        67.8% × 301   ← 全是同价对手（我还在 50.1% 时它就已经是 301）
        50.1% × 444   ← 我 299 + 对手 145
        50.0% × 682

    我把价从 50.1% 写到 67.8% 之后，簿还没刷新：67.8% 那一档"装得下我"（301 ≥ 299），
    于是那 301 个对手被当成我的号扣掉 299 家 -> 剩下的 2 家让主力价跳到 50.1%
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


class TestMeasureListed(unittest.TestCase):
    """怎么量出"这个模型真被平台挂出去几个号"（平台没有这个字段，只能量）。"""

    OFFICIAL = 0.22

    def test_a_write_move_measures_it_exactly(self):
        """写价搬家：新价位那一档从 226 涨到 531 -> 搬过去 305 家 = 真挂出去 305 家。

        线上 2026-12-02（cbcn/deepseek-v4.1-flash）：用空价位实测也是 305 家，两头对得上。
        """
        row = {"officialInputPerMtok": str(self.OFFICIAL), "pctOff": "67.8",
               "askInputPerMtok": str(price_of(self.OFFICIAL, 67.8)), "enabled": True}
        book = [[price_of(self.OFFICIAL, 67.8), 531],
                [price_of(self.OFFICIAL, 50.1), 444]]
        f = sensing.build(row, {"pricePointsIn": book}, {}, "cc/m1",
                          my_live=305, my_total=573, also_mine=(50.1,), mine_age=120.0,
                          sales={}, prev_tier=226, prev_tier_pct=67.8)
        self.assertTrue(f.listed_exact)
        self.assertEqual(f.listed, 305, "涨了多少 = 搬过去几家（精确值）")
        self.assertEqual(f.removed, 305)
        self.assertTrue(f.book_synced)
        self.assertEqual(f.rivals_at_mine, 226, "531 家 = 我 305 + 对手 226")

    def test_the_measured_number_wins_over_the_book_size(self):
        """同一个上游、同一个在售数：一个模型挂 305 家、另一个只挂 214 家。

        拿在售数 305 去扣只有 233 家（我 214 + 对手 19）的那一档，会把 19 个对手一起抹掉。
        """
        row = {"officialInputPerMtok": str(self.OFFICIAL), "pctOff": "83.0",
               "askInputPerMtok": str(price_of(self.OFFICIAL, 83.0)), "enabled": True}
        book = [[price_of(self.OFFICIAL, 83.0), 233]]
        f = sensing.build(row, {"pricePointsIn": book}, {}, "cc/m2",
                          my_live=305, my_total=573, sales={}, prev_listed=214)
        self.assertEqual(f.removed, 214)
        self.assertEqual(f.rivals_at_mine, 19)

    def test_probe_target_is_always_more_expensive_and_empty(self):
        """实测要挑"本来没人 + 比现价更贵（折扣更小）"的价位：搬过去那两分钟不会抢到单。"""
        from inferhub_pricer import market as market_mod
        from inferhub_pricer.webapp import Console
        book = [(price_of(self.OFFICIAL, 85.0), 200),
                (price_of(self.OFFICIAL, 80.0), 5)]
        pct = Console._probe_target(None, self.OFFICIAL, book, 85.0)
        self.assertLess(pct, 85.0, "只能往更贵的方向搬（折扣变小）")
        self.assertEqual(market_mod.count_at(book, price_of(self.OFFICIAL, pct)), 0,
                         "挑的必须是空价位，否则数出来的家数里混着对手")

    def test_probe_ignores_your_own_discount_range(self):
        """**实测是测量，不是定价**：你自己的折扣区间不该卡住它。

        线上 2026-12-02：范围设成 90~95，90 以上的价位全被占着，90 以下又"超出最低折扣"
        —— 旧代码于是每次实测都报"找不到可用的空价位"。用户原话：
        "测挂出数量时可以越过护栏啊"。
        """
        from inferhub_pricer import market as market_mod
        from inferhub_pricer.webapp import Console
        book = [(price_of(self.OFFICIAL, 90.0), 500)]     # 现价那一档挤满了人
        # 用户把区间设成 90~95（最低折扣 90 = 最贵只允许到 90%），候选 89% 在区间之外
        pct = Console._probe_target(None, self.OFFICIAL, book, 90.0)
        self.assertEqual(pct, 89.0, "应该挑 89%（更贵、没人），而不是放弃")
        self.assertEqual(market_mod.count_at(book, price_of(self.OFFICIAL, pct)), 0)

    def test_probe_still_respects_the_platform_and_the_absolute_floor(self):
        """越过你的区间可以，越过**平台硬限制 / 绝对底价**不行：那是钱。"""
        from inferhub_pricer.webapp import Console
        # 平台允许的最贵 = 官方价的 50%（折扣 >= 50）
        pct = Console._probe_target(None, self.OFFICIAL, [(price_of(self.OFFICIAL, 90.0), 9)],
                                    90.0, max_ask_price=self.OFFICIAL * 0.5)
        self.assertGreaterEqual(pct, 50.0, "不能贵过平台允许的最贵价")


    def test_a_stale_move_delta_is_only_an_upper_bound(self):
        """隔久了再读，"那一档涨了多少"里混着同价对手的进出 —— 不能当成我搬过去的家数。

        线上 2026-12-02：写价 8 小时后读，某一档涨了 374 家，比在售 302 还多（多出来的是
        这段时间挤到同一价的对手）。这时只能给上限，而且不许超过在售数。
        """
        row = {"officialInputPerMtok": str(self.OFFICIAL), "pctOff": "67.8",
               "askInputPerMtok": str(price_of(self.OFFICIAL, 67.8)), "enabled": True}
        book = [[price_of(self.OFFICIAL, 67.8), 600]]
        f = sensing.build(row, {"pricePointsIn": book}, {}, "cc/m1",
                          my_live=302, my_total=573, mine_age=8 * 3600.0, sales={},
                          prev_tier=226, prev_tier_pct=67.8)
        self.assertFalse(f.listed_exact, "隔这么久不能算精确")
        self.assertEqual(f.listed, 302, "最多就是我在售的家数")
        self.assertEqual(f.removed, 302)
        self.assertEqual(f.rivals_at_mine, 298, "600 = 我 302 + 对手 298")


    def test_a_listed_measurement_follows_the_fleet_size(self):
        """在售数变了就按增减平移：账号加了一批、测量值不跟，多出来的号会被当成对手。"""
        row = {"officialInputPerMtok": str(self.OFFICIAL), "pctOff": "83.0",
               "askInputPerMtok": str(price_of(self.OFFICIAL, 83.0)), "enabled": True}
        book = [[price_of(self.OFFICIAL, 83.0), 300]]
        # 量的时候在售 302、挂出去 248；现在在售 330（加了 28 个号）
        f = sensing.build(row, {"pricePointsIn": book}, {}, "cc/m2",
                          my_live=330, my_total=573, sales={},
                          prev_listed=248, prev_listed_live=302)
        self.assertEqual(f.listed, 276, "248 + 28")
        self.assertFalse(f.listed_exact, "平移只是估计，不能当精确值")
        self.assertEqual(f.removed, 276)

    def test_the_same_fleet_size_keeps_it_exact(self):
        row = {"officialInputPerMtok": str(self.OFFICIAL), "pctOff": "83.0",
               "askInputPerMtok": str(price_of(self.OFFICIAL, 83.0)), "enabled": True}
        book = [[price_of(self.OFFICIAL, 83.0), 252]]
        f = sensing.build(row, {"pricePointsIn": book}, {}, "cc/m2",
                          my_live=302, my_total=573, sales={},
                          prev_listed=248, prev_listed_live=302)
        self.assertTrue(f.listed_exact)
        self.assertEqual(f.listed, 248)
        self.assertEqual(f.rivals_at_mine, 4)


    def test_a_partial_move_is_not_taken_as_the_measurement(self):
        """搬家是分批上簿的：写完 40 秒读到"涨了 74 家"，不等于我只挂出去 74 家。

        线下实测（2026-12-02，在售 302）：一存成 74，扣自己就只扣 74 家，
        剩下 228 个自己的号被当成同价对手 —— 主力价又变成自己的价。
        """
        row = {"officialInputPerMtok": str(self.OFFICIAL), "pctOff": "83.6",
               "askInputPerMtok": str(price_of(self.OFFICIAL, 83.6)), "enabled": True}
        book = [[price_of(self.OFFICIAL, 83.6), 345]]
        f = sensing.build(row, {"pricePointsIn": book}, {}, "cc/m1",
                          my_live=302, my_total=573, mine_age=40.0, sales={},
                          prev_tier=271, prev_tier_pct=83.6, prev_listed=248)
        self.assertFalse(f.listed_exact)
        self.assertEqual(f.listed, 248, "先用手上量到的 248，别信这个 74")
        self.assertEqual(f.removed, 248)


if __name__ == "__main__":
    unittest.main()
