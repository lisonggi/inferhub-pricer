# -*- coding: utf-8 -*-
"""核心决策：只有三条规则，全部落在 pctOff 的 0.1 格上。

    对手比我多      -> 比最低价再便宜一格（0.1pp），就一格，绝不多让
    对手不比我多    -> 和最低价同价（一分不让）
    我已经最便宜    -> 涨到"仍然最便宜"的最高价；哪怕只能涨 0.1pp 也必须涨

外加两类保护（用户明确要求"排除恶意压价等情况"）：

    恶意砸价 / 僵尸挂单  最低价低得离谱 -> 只报警、不跟
    我没有能接单的账号   让价也抢不到单 -> 不追价，停在最低价下方一格（每轮还能判定）

怎么数「对手」和「我」
----------------------
    my_units      我在这个模型上实测能接单的账号数（engine 用撮合簿双向差分测的，
                  平台没有任何按模型字段能给出这个数）
    rival_units   最低价那一档还有几个卖家 = 该档家数 − 我的家数
    两者都是逐模型、逐轮从平台数据重新推导，绝不写死。

这个文件是**纯函数**：没有网络、没有磁盘、没有时间依赖（除了读 ctx 里的字段）。
所以任何规则都能用 decide() 单测直接钉死。
"""
from __future__ import annotations

from dataclasses import dataclass, field, replace
from enum import Enum
from typing import Optional, Tuple

from .price import (PCT_MAX, PCT_MIN, close_price, fmt, next_cheaper_pct, pct_of,
                    pct_tick, price_of, snap_up)

# 最低价比次低便宜这么多倍 -> 疑似僵尸挂单/恶意砸价，不跟。
# 实测遇到过：市场最低 0.00014 而正常价 0.0028（20 倍），跟进去等于白送。
DUMP_OUTLIER_RATIO = 4.0


class Reason(str, Enum):
    # 不参与
    SKIP_NOT_LISTED = "skip_not_listed"                # ask=0/未定价（我没上架）
    SKIP_NO_OFFICIAL_PRICE = "skip_no_official_price"   # 官方价缺失，没法算折扣
    HOLD_NO_COMPETITION = "hold_no_competition"         # 这个模型没有别的卖家
    # 保护
    HOLD_SUSPICIOUS_FLOOR = "hold_suspicious_floor"     # 恶意砸价 / 僵尸挂单，不跟
    HOLD_NO_SUPPLY = "hold_no_supply"                   # 我没有能接单的账号，不追价
    PARK_NO_SUPPLY = "park_no_supply"                   # 没货：停到最低价下方一格
    HOLD_LOW_QUOTA = "hold_low_quota"                   # 额度见底，只许涨不许让
    HOLD_NO_CALIBRATION = "hold_no_calibration"         # 还没量出我几家，先不涨价
    # 结果
    UNDERCUT = "undercut"                               # 对手更多 -> 压一格
    MATCH = "match"                                     # 对手不多 -> 同价
    RAISE = "raise"                                     # 我已最便宜 -> 涨价
    # 不动
    HOLD_NO_CHANGE = "hold_no_change"
    HOLD_AT_THRESHOLD = "hold_at_threshold"             # 自己的护城河挡住了
    HOLD_COOLDOWN = "hold_cooldown"                     # 单模型冷却中（engine 决定）
    HOLD_WRITE_CAP = "hold_write_cap"                   # 本轮写入预算已满（engine 决定）


SET = "set"
HOLD = "hold"
SKIP = "skip"

RAISE_REASONS = (Reason.RAISE,)


@dataclass
class Context:
    """一个模型的一次决策输入。字段全部来自平台数据 + 跨轮记忆。"""
    model: str
    official: float                                   # 官方价（$/Mtok input）
    my_pct_off: Optional[float] = None                # 当前 pctOff（None = 未定价/未上架）
    my_price: Optional[float] = None                  # 当前挂单价
    comp_prices: Tuple[float, ...] = ()                # 竞品价（升序，**已剔除我**）
    rival_units: Optional[int] = None                  # 最低价那一档还有几个对手（已剔除我）
    my_units: Optional[int] = None                     # 我实测能接单的账号数
    my_units_source: str = "estimate"                  # measured / sold / no-book / estimate
    my_units_note: str = ""                            # 这个数是怎么来的（给人看的）
    # 供给实测（跨轮记忆的原料，engine 用）
    slot: Optional[int] = None                         # 已校准的实测值
    slot_new: Optional[int] = None                     # 本轮刚算出的实测值（要写回 state）
    slot_zero_strike: bool = False                     # 本轮两条差分等式都落在 0
    swap_evaluated: bool = False                       # 本轮是否真的评估过"改前/改后"那对簿
    slot_count: int = 0                                # 撮合簿里我这一档一共几家（含对手）
    slot_stale: bool = False                           # 实测值已经放久了，该复核
    slot_age: Optional[int] = None                     # 距今多少秒
    slot_method: str = ""                              # swap / swap-zero / routable0 / probe
    book_raw: Tuple[Tuple[float, int], ...] = ()        # 原始撮合簿（未剔除任何人）
    unlisted: bool = False                             # 我比最低价便宜，簿里却没有我这一档
    unlisted_rounds: int = 0
    last_sale_ago: Optional[int] = None                # 这个模型上一次成交在多少秒前
    farm_sales: int = 0                                # 最近窗口内我共成交多少笔
    # 其他
    supply_units: Optional[int] = None                 # 这个模型全部档位的对手总数
    market_min: Optional[float] = None                 # /market 的最低价（可含我，用于交叉校验）
    max_ask_price: Optional[float] = None              # 平台允许的最高挂单价
    my_capacity: Optional[int] = None                  # 该 upstream 当前能接单的账号数
    upstream_listed: int = 0                           # upstream 级账号数（仅展示）


@dataclass
class Decision:
    model: str
    action: str = HOLD
    reason: Reason = Reason.HOLD_NO_CHANGE
    official: float = 0.0
    my_pct_off: Optional[float] = None
    my_price: Optional[float] = None
    floor: Optional[float] = None                     # 市场最低价（已剔除我）
    second: Optional[float] = None                    # 次低价
    depth: int = 0                                    # 最低价那一档有几个对手价位
    rival_units: Optional[int] = None
    my_units: Optional[int] = None
    supply: Optional[int] = None
    rival_heavy: bool = False
    market_min: Optional[float] = None
    target_pct_off: Optional[float] = None
    target_price: Optional[float] = None
    delta_pp: Optional[float] = None
    capped: bool = False
    note: str = ""

    @property
    def will_write(self) -> bool:
        return self.action == SET and self.target_pct_off is not None

    @property
    def rival_over(self) -> Optional[float]:
        if self.rival_units is None or not self.my_units:
            return None
        return round(self.rival_units / self.my_units, 2)


# ---------------------------------------------------------------------------
# 主函数
# ---------------------------------------------------------------------------
def decide(ctx: Context, p: dict) -> Decision:
    """一条模型的定价决策。p 是 params.resolve() 的结果。"""
    official = float(ctx.official or 0.0)
    if official <= 0:
        return Decision(model=ctx.model, action=SKIP, reason=Reason.SKIP_NO_OFFICIAL_PRICE)

    my_pct = None if ctx.my_pct_off is None else float(ctx.my_pct_off)
    my_price = ctx.my_price if ctx.my_price is not None else (
        price_of(official, my_pct) if my_pct is not None else None)

    # ---- 价格硬边界（钱的部分，来自配置 + 平台规则）------------------------
    # 平台固定：ask ≤ 官方价 × 50%，所以 pctOff ≥ 50
    hard_min_price = official * float(p["min_price_pct_of_official"]) / 100.0
    pct_cheapest_ok = min(float(p["max_pct_off"]), PCT_MAX)         # 最便宜能到哪
    if hard_min_price > 0:
        pct_cheapest_ok = min(pct_cheapest_ok, pct_of(official, hard_min_price) or PCT_MAX)
    pct_cheapest_ok = max(pct_cheapest_ok, PCT_MIN)
    most_expensive = official * (1.0 - PCT_MIN / 100.0)             # pctOff 50 对应的价
    if ctx.max_ask_price:
        most_expensive = min(most_expensive, float(ctx.max_ask_price))
    pct_most_expensive = max(PCT_MIN, pct_of(official, most_expensive) or PCT_MIN)

    # ---- 竞品阶梯 --------------------------------------------------------
    comps = sorted(round(float(x), 12) for x in (ctx.comp_prices or ()) if x and x > 0)
    mmin = ctx.market_min
    if mmin and mmin > 0 and (my_price is None or mmin < my_price * (1 - 1e-9)):
        # /market 说还有更便宜的挂单（目录卡可能还没刷新）-> 补进阶梯
        if not any(close_price(mmin, c) for c in comps):
            comps = sorted(comps + [round(float(mmin), 12)])

    base = Decision(model=ctx.model, official=official, my_pct_off=my_pct, my_price=my_price,
                    market_min=mmin, floor=comps[0] if comps else None,
                    my_units=ctx.my_units)

    # ---- 没有任何竞品：保持不动（平台默认折扣 100 = 白送，绝不能拿来当目标）----
    if not comps:
        return replace(base, action=SKIP if my_price is None else HOLD,
                       reason=Reason.HOLD_NO_COMPETITION,
                       note="这个模型没有别的卖家；不主动上架、也不改价")

    floor = comps[0]
    tick = pct_tick(official)                    # 0.1pp 对应的绝对价差
    same_tier = floor + 0.5 * tick               # 同一个 0.1 格
    tied = [x for x in comps if x <= same_tier]
    higher = [x for x in comps if x > same_tier]
    second = higher[0] if higher else None

    my_units = None if ctx.my_units is None else max(0, int(ctx.my_units))
    rival_units = int(ctx.rival_units if ctx.rival_units is not None else len(tied))
    heavy = my_units is not None and rival_units > my_units
    base = replace(base, floor=floor, second=second, depth=len(tied),
                   rival_units=rival_units, supply=ctx.supply_units,
                   rival_heavy=heavy)
    note_head = _supply_note(rival_units, my_units, ctx)

    # ---- 保护 1：恶意砸价 / 僵尸挂单 -------------------------------------
    sus = official * float(p["suspicious_price_pct_of_official"]) / 100.0
    if sus > 0 and floor < sus:
        return replace(base, action=HOLD, reason=Reason.HOLD_SUSPICIOUS_FLOOR,
                       note=_join(note_head,
                                  f"最低价 {fmt(floor)} 低于恶意砸价线 {fmt(sus)}"
                                  f"（官方价 {fmt(official)} × "
                                  f"{fmt(float(p['suspicious_price_pct_of_official']), 1)}%），不跟"))
    if second is not None and floor * DUMP_OUTLIER_RATIO < second:
        return replace(base, action=HOLD, reason=Reason.HOLD_SUSPICIOUS_FLOOR,
                       note=_join(note_head,
                                  f"最低价 {fmt(floor)} 比次低 {fmt(second)} 便宜 "
                                  f"{fmt(second / floor, 1)} 倍（> {fmt(DUMP_OUTLIER_RATIO, 1)} 倍），"
                                  f"疑似僵尸挂单/恶意砸价，不跟"))

    # ---- 我没上架（ask=0 或未定价）：不参与，绝不拿默认折扣去主动上架 -----
    if my_price is None:
        suggest = _clamp(snap_up(pct_of(official, floor) or PCT_MIN),
                         pct_most_expensive, pct_cheapest_ok)
        return replace(base, action=SKIP, reason=Reason.SKIP_NOT_LISTED,
                       target_pct_off=suggest, target_price=price_of(official, suggest),
                       note="还没定价（ask=0）；不主动上架")

    # ---- 保护 2：我这个模型一家都接不了单 -> 不追价，但每一轮都还要能判定 --
    # 为什么停在"最低价下方一格"而不是收到同价：同价那一档是别人占着的，
    # 再看簿里有没有这一档就分不清是谁了，判定会被自己弄瞎。
    if my_units is not None and my_units <= 0:
        park = next_cheaper_pct(pct_of(official, floor))
        if my_pct is not None and my_pct >= park - 1e-9:
            return replace(base, action=HOLD, reason=Reason.HOLD_NO_SUPPLY,
                           note=f"{note_head}；已在最低价下方，不动价，继续每轮判定")
        target = _clamp(park, pct_most_expensive, pct_cheapest_ok)
        if my_pct is not None and abs(target - my_pct) < 1e-9:
            return replace(base, action=HOLD, reason=Reason.HOLD_NO_SUPPLY,
                           note=f"{note_head}；护城河挡住了，停在现价")
        return replace(base, action=SET, reason=Reason.PARK_NO_SUPPLY,
                       target_pct_off=target, target_price=price_of(official, target),
                       delta_pp=_delta(my_pct, target),
                       note=f"{note_head}；→ 挪到最低价下方一格，让下一轮还能判定")

    # ---- 三条规则 --------------------------------------------------------
    if my_price < floor - 0.5 * tick:
        # 我已经是全场最便宜 -> 必须涨：涨到"仍然严格最便宜"的最高价
        # 但如果这一档里明显不止我一家、而我又还没量出我自己到底几家，
        # 就不知道档里有没有别人跟我同价 —— 那就不许涨，否则直接涨到对手头上。
        if ctx.slot is None and int(ctx.slot_count or 0) > 1:
            return replace(base, action=HOLD, reason=Reason.HOLD_NO_CALIBRATION,
                           note=f"{note_head}；这一档有几家还没量出来，先不涨价"
                                f"（怕涨到同价对手头上），下一次改价后会自动校准")
        target = next_cheaper_pct(pct_of(official, floor))
        reason = Reason.RAISE
        why = "我比最低价还便宜 → 必须涨到仍然最便宜的最高价"
    elif heavy:
        target = next_cheaper_pct(pct_of(official, floor))
        reason = Reason.UNDERCUT
        why = "对手比我多 → 压他一格（就一格）"
    else:
        target = snap_up(pct_of(official, floor))
        reason = Reason.MATCH
        why = "对手不比我多 → 同价，一分不让"

    # ---- 夹到边界 --------------------------------------------------------
    clamped = _clamp(target, pct_most_expensive, pct_cheapest_ok)
    capped = False
    cap_note = ""
    if clamped != target:
        capped = True
        if clamped > target:      # 被"最便宜能到哪"挡住 -> 让不下去
            cap_note = (f"已达折扣上限 max_pct_off={fmt(float(p['max_pct_off']), 1)}% / "
                        f"绝对底价 {fmt(float(p['min_price_pct_of_official']), 2)}%，不能再便宜")
        else:                     # 被"最贵能到哪"挡住 -> 涨不上去
            cap_note = "已达平台允许的最贵价（官方价 50%），涨不上去"
        target = clamped

    final_price = price_of(official, target)
    if my_pct is not None and abs(target - my_pct) < 1e-9:
        return replace(base, action=HOLD, capped=capped,
                       reason=Reason.HOLD_AT_THRESHOLD if capped else Reason.HOLD_NO_CHANGE,
                       note=_join(note_head, why, cap_note))

    # 让价必须真的比最低价便宜；涨价必须仍然比最低价便宜。否则就是白动。
    if reason is Reason.UNDERCUT and final_price >= floor - 1e-12:
        return replace(base, action=HOLD, reason=Reason.HOLD_AT_THRESHOLD,
                       note=_join(note_head, why, cap_note or "让不到最低价以下，不动"))
    if reason is Reason.RAISE and final_price >= floor - 1e-12:
        return replace(base, action=HOLD, reason=Reason.HOLD_NO_CHANGE,
                       note=_join(note_head, why, "0.1 格下没有可涨空间（再涨就比最低价贵）"))

    return replace(base, action=SET, reason=reason, capped=capped,
                   target_pct_off=target, target_price=final_price,
                   delta_pp=_delta(my_pct, target),
                   note=_join(note_head, why, cap_note))


# ---------------------------------------------------------------------------
# 小工具
# ---------------------------------------------------------------------------
def _clamp(pct: float, low: float, high: float) -> float:
    """把 pctOff 夹进 [low, high]（low = 最贵，high = 最便宜），并落回 0.1 格。"""
    lo, hi = min(low, high), max(low, high)
    v = min(max(float(pct), lo), hi)
    return round(v, 1)


def _delta(before: Optional[float], after: float) -> Optional[float]:
    return None if before is None else round(float(after) - float(before), 1)


def _join(*parts) -> str:
    return "；".join(str(x) for x in parts if x)


def _supply_note(rival_units: int, my_units: Optional[int], ctx: Context) -> str:
    """一句话说清「我几家 / 对手几家」以及这个数是**怎么测出来的**。"""
    if my_units is None:
        return f"对手 {rival_units} 家 / 我的有效供给还没量出来（先按保守处理）"
    if ctx.my_units_source == "no-book":
        return (f"对手 {rival_units} 家 / 我 0 家 —— 我的价已经比最低价便宜，"
                f"但撮合簿里连我这一档都没有（连续 {ctx.unlisted_rounds} 轮），"
                f"平台没把我的卖单挂出去 → 这个模型我没有能接单的账号（不是价格问题）")
    how = {"swap": "改价前后差分实测", "swap-zero": "多次差分实测为 0",
           "probe": "探针实测", "routable0": "平台明确说没有可路由账号",
           "sold": "最近有成交"}.get(ctx.slot_method or ctx.my_units_source, "实测")
    detail = f"（{how}"
    if ctx.slot_age is not None:
        detail += f"，{max(1, int(ctx.slot_age) // 60)} 分钟前" if ctx.slot_age >= 60 else "，刚刚"
    if ctx.slot_stale:
        detail += "，建议重新校准"
    detail += "）"
    return f"对手 {rival_units} 家 / 我 {my_units} 家{detail}"
