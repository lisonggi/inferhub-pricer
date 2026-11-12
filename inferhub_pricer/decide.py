# -*- coding: utf-8 -*-
"""决策：纯函数。给定"市场上下文 + 参数"，算出这一轮该把 pctOff 调到哪里。

不做任何 IO，不依赖时间，便于自检 / 回测 / 闭环仿真。
所有输出都落在平台 0.1pp 的网格上。

核心规则只有一条 —— **按「对手 vs 我」的供给占比决定让不让价**：

    对手供给(最低价档的家数，已剔除我) ÷ 我的有效供给(该模型上我能卖的账号数)
        ≤ 1 + rival_over_pct%   -> 数量差不多，跟对手同价（一分不让）
        >  1 + rival_over_pct%   -> 对手明显更多，才让最小一格

然后套上利润最大化的护栏：

    0. 没有竞品                -> 默认不动（平台的"默认折扣"是 100%，等于白送）
    1. 最低价低得离谱          -> 不跟（恶意砸价 / 僵尸挂单），只告警
    2. 我还没上架              -> 跳过（或按配置上架跟价）
    3. 我已明显最便宜          -> 涨到"刚好还最便宜"（利润最大化）
    4. 各种护栏：额度不足不让价、单轮限幅、0.1 步进、防抖死区
"""
from __future__ import annotations

from dataclasses import dataclass, replace
from enum import Enum
from typing import Optional, Tuple
from .price import (PCT_MAX, PCT_MIN, clamp_step, close_price, finalize_pct,
                    fmt, pct_of, pct_tick, price_of, snap_down, snap_up)


class Reason(str, Enum):
    # 正常决策
    NO_COMPETITION_RAISE = "no_competition_raise"            # 无竞品 -> 用指定折扣上架/定价
    NO_COMPETITION_ENTER = "no_competition_enter"            # 无竞品且我还没挂 -> 按指定折扣上架
    HOLD_NO_COMPETITION = "hold_no_competition"              # 无竞品且没指定目标 -> 保持不动
    ALREADY_CHEAPEST_RAISE = "already_cheapest_raise"        # 我已最便宜 -> 涨到刚好还最便宜
    MATCH_RIVAL_BALANCED = "match_rival_balanced"             # 对手数量跟我差不多 -> 同价
    UNDERCUT_RIVAL_HEAVY = "undercut_rival_heavy"            # 对手数量明显比我多 -> 让一格
    ENTER_MARKET_MATCH_FLOOR = "enter_market_match_floor"     # 未上架但配置允许 -> 跟价上架
    # 保持不动
    HOLD_SUSPICIOUS_FLOOR = "hold_suspicious_floor"          # 最低价离谱低 -> 不跟
    HOLD_LOW_QUOTA_NO_UNDERCUT = "hold_low_quota_no_undercut"  # 快没额度了 -> 不让价
    HOLD_NO_MODEL_CAPACITY = "hold_no_model_capacity"        # 我这个模型没有能卖的账号 -> 不让价
    PARK_NO_SUPPLY = "park_no_supply"                        # 平台没挂我的单 -> 停到最低价下方一格（继续判定）
    PROBE_SLOT = "probe_slot"                                # 还没校准我有几家 -> 下探一格做校准探测
    HOLD_WITHIN_DEADBAND = "hold_within_deadband"            # 价差太小 -> 不动（防抖）
    HOLD_AT_THRESHOLD = "hold_at_threshold"                  # 自己的折扣上限挡住了 -> 不能再便宜
    HOLD_COOLDOWN = "hold_cooldown"                          # 单模型冷却中（有目标价待下发）
    HOLD_WRITE_CAP = "hold_write_cap"                        # 本轮改价额度用完，顺延下一轮
    HOLD_NO_CHANGE = "hold_no_change"                        # 算出来和现在一样
    HOLD_STEP_TOO_SMALL = "hold_step_too_small"              # 单轮限幅下走不动一格
    # 跳过
    SKIP_NOT_LISTED = "skip_not_listed"                      # 我没在卖这个模型
    SKIP_NO_OFFICIAL_PRICE = "skip_no_official_price"         # 拿不到官方参考价

    def __str__(self) -> str:      # 日志/JSON 里永远是稳定的小写码
        return self.value


SET = "set"
HOLD = "hold"
SKIP = "skip"

UNDERCUT_REASONS = frozenset({Reason.UNDERCUT_RIVAL_HEAVY})
MATCH_REASONS = frozenset({Reason.MATCH_RIVAL_BALANCED})


@dataclass(frozen=True)
class Context:
    """一个模型的决策输入（由 engine 从三份 API 数据拼出来）。"""
    model: str
    official: float                              # 决策依据的官方价（$/Mtok）
    my_pct_off: Optional[float] = None           # 当前 pctOff（None = 我没上架）
    my_price: Optional[float] = None             # 当前挂单价
    comp_prices: Tuple[float, ...] = ()          # 竞品挂单价（升序、已剔除我）
    rival_units: Optional[int] = None            # 最低价档上还有几个「对手」（已剔除我）
    my_units: Optional[int] = None               # 我这个模型的有效供给（有实证的能卖账号数）
    my_model_enabled: Optional[int] = None       # 该模型上我启用的账号数（upstream 级口径，仅供参考）
    my_capacity: Optional[int] = None            # 该 upstream 当前能接单的账号数（额度折算用）
    my_units_source: str = "estimate"            # sold / no-book / estimate
    last_sale_ago: Optional[int] = None          # 这个模型上一次成交在多少秒前（None = 最近没成交）
    farm_sales: int = 0                          # 我最近窗口内一共成交了多少笔
    unlisted: bool = False                       # 我比公开最低价还便宜、撮合簿里却没有我这一档
    unlisted_rounds: int = 0                     # 连续多少轮处于上面这个状态
    slot: Optional[int] = None                   # 我在这档的家数（实测槽位；None = 还没校准）
    slot_measured: Optional[int] = None          # 本轮刚测到的槽位（需要写回 state）
    slot_count: int = 0                          # 撮合簿里我这一档的家数原始值
    upstream_listed: int = 0                     # upstream 级账号数（仅展示，不能按模型用）
    supply_units: Optional[int] = None           # 这个模型一共有几个对手卖家（已剔除我）
    market_min: Optional[float] = None           # /api/market 的最低价（可含我，用于交叉校验）
    max_ask_price: Optional[float] = None        # 平台允许的最高挂单价
    default_pct_off: Optional[float] = None      # 平台默认折扣（实测 100 = 白送，别拿来当目标）
    quota_remaining: Optional[float] = None      # 我方 upstream 平均剩余额度 %
    manage_unlisted: bool = False                # 允许给未上架模型预设价格


@dataclass
class Decision:
    model: str
    action: str = HOLD
    reason: Reason = Reason.HOLD_NO_CHANGE
    official: float = 0.0
    my_pct_off: Optional[float] = None
    my_price: Optional[float] = None
    floor: Optional[float] = None
    rival_units: Optional[int] = None     # 最低价档的对手家数（已剔除我）
    my_units: Optional[int] = None        # 我这个模型的有效供给
    second: Optional[float] = None
    depth: int = 0
    supply: Optional[int] = None
    rival_heavy: bool = False             # 对手数量是否明显比我多（决定让价 or 同价）
    market_min: Optional[float] = None
    target_pct_off: Optional[float] = None
    target_price: Optional[float] = None
    delta_pp: Optional[float] = None
    capped: bool = False          # 想跟价/让价，但被自己的阈值/底价挡住了
    note: str = ""

    @property
    def will_write(self) -> bool:
        return self.action == SET and self.target_pct_off is not None


def decide(ctx: Context, p: dict) -> Decision:
    """核心决策。p 是 params.resolve() 的结果。"""
    official = float(ctx.official or 0.0)
    if official <= 0:
        return Decision(model=ctx.model, action=SKIP, reason=Reason.SKIP_NO_OFFICIAL_PRICE)

    my_pct = None if ctx.my_pct_off is None else float(ctx.my_pct_off)
    my_price = ctx.my_price
    if my_price is None and my_pct is not None:
        my_price = price_of(official, my_pct)

    # ---- 价格硬边界 ------------------------------------------------------
    lo_pct = max(PCT_MIN, float(p["min_pct_off"]))
    hard_min_price = max(official * float(p["min_price_pct_of_official"]) / 100.0,
                         float(p.get("min_price_abs") or 0.0))
    hi_pct = min(float(p["max_pct_off"]), PCT_MAX)
    if hard_min_price > 0:
        hp = pct_of(official, hard_min_price)
        if hp is not None:
            hi_pct = min(hi_pct, hp)
    hi_pct = max(hi_pct, lo_pct)          # 阈值比平台下限还严时以平台为准，否则无法下单

    max_price_cap = official * (1.0 - lo_pct / 100.0)
    if ctx.max_ask_price:
        max_price_cap = min(max_price_cap, float(ctx.max_ask_price))

    # ---- 竞品阶梯 --------------------------------------------------------
    comps = sorted(round(float(x), 12) for x in (ctx.comp_prices or ()) if x and x > 0)
    mmin = ctx.market_min
    if mmin and mmin > 0 and (my_price is None or mmin < my_price * (1 - float(p["tie_band_pct"]) / 100.0)):
        # /api/market 说还有比目录卡更便宜的挂单 -> 补进阶梯（宁可少赚也别卖不掉）
        if not any(close_price(mmin, c) for c in comps):
            comps = sorted(comps + [round(float(mmin), 12)])

    my_units_val = None if ctx.my_units is None else max(0, int(ctx.my_units))
    base = Decision(model=ctx.model, official=official, my_pct_off=my_pct, my_price=my_price,
                    market_min=mmin, floor=comps[0] if comps else None,
                    rival_units=0, my_units=my_units_val)

    # ---- 情况 0：没有任何竞品 -------------------------------------------
    # 平台给的 defaultDiscountPct 实测是 100（等于白送），拿它当目标是在烧钱。
    # 所以默认保持不动；想主动定价请显式设 no_competitor_pct_off。
    if not comps:
        pct = p.get("no_competitor_pct_off")
        if pct is None:
            if my_pct is None:
                return replace(base, action=SKIP, reason=Reason.HOLD_NO_COMPETITION,
                               note="该模型没有其他卖家，且未设置 no_competitor_pct_off（不主动上架定价）")
            return replace(base, action=HOLD, reason=Reason.HOLD_NO_COMPETITION,
                           note="该模型没有其他卖家；未设 no_competitor_pct_off -> 保持现价不动")
        target = finalize_pct(float(pct), lo_pct, hi_pct, up=False)
        if my_pct is None:
            return replace(base, action=SET, reason=Reason.NO_COMPETITION_ENTER,
                           target_pct_off=target, target_price=price_of(official, target))
        return _finish(base, p, target, Reason.NO_COMPETITION_RAISE, capped=False,
                       lo_pct=lo_pct, hi_pct=hi_pct)

    floor = comps[0]
    # 0.1pp 是平台的最小格：先把"同价带"换算成绝对价差，且不小于 1.5 格，
    # 否则在低价模型上 0.1pp 的格子比 0.5% 还小，"并列让价 / 最便宜涨价"会互相触发形成抖动。
    tick = pct_tick(official)
    band_abs = max(floor * float(p["tie_band_pct"]) / 100.0, 1.5 * tick)
    same_tier = floor + 0.5 * tick          # 同一个 0.1pp 格
    tied = [x for x in comps if x <= same_tier]
    higher = [x for x in comps if x > same_tier]
    second = higher[0] if higher else None

    supply = int(ctx.supply_units if ctx.supply_units is not None else len(comps))
    rival_units = int(ctx.rival_units if ctx.rival_units is not None else len(tied))
    my_units = None if ctx.my_units is None else max(0, int(ctx.my_units))
    over_pct = float(p.get("rival_over_pct") or 0.0)
    # 我的有效供给未知时保守处理：不让价（同价最省钱），不拿"未知"去赌
    heavy = False if my_units is None else rival_heavier(rival_units, my_units, over_pct)
    base = replace(base, floor=floor, second=second, depth=len(tied), supply=supply,
                   rival_units=rival_units, my_units=my_units, rival_heavy=heavy)
    supply_note = _supply_note(rival_units, my_units, over_pct, heavy,
                               source=ctx.my_units_source, last_sale_ago=ctx.last_sale_ago,
                               farm_sales=ctx.farm_sales, rounds=ctx.unlisted_rounds,
                               enabled=ctx.my_model_enabled, capacity=ctx.my_capacity)

    # ---- 情况 1：最低价低得离谱（恶意砸价 / 亏本甩卖 / 僵尸挂单）----------
    sus = official * float(p["suspicious_price_pct_of_official"]) / 100.0
    if sus > 0 and floor < sus:
        return replace(base, action=HOLD, reason=Reason.HOLD_SUSPICIOUS_FLOOR,
                       note=f"最低价 {fmt(floor)} < 恶意线 {fmt(sus)}（官方价 {fmt(official)} 的 "
                            f"{fmt(float(p['suspicious_price_pct_of_official']))}%），不跟价")
    ratio = float(p.get("dump_outlier_ratio") or 0)
    if ratio > 0 and second is not None and floor * ratio < second:
        return replace(base, action=HOLD, reason=Reason.HOLD_SUSPICIOUS_FLOOR,
                       note=f"最低价 {fmt(floor)} 比次低 {fmt(second)} 便宜 {fmt(second / floor, 1)} 倍"
                            f"（> {fmt(ratio, 1)} 倍），疑似砸价/僵尸挂单，不跟")

    # ---- 情况 1.5：平台没挂我的单（这个模型我没有能接单的账号）----------
    # 关键三点（不自相矛盾、不一刀切）：
    #   * 不追价 —— 让价是为了抢单，没货时让了也抢不到，纯白送利润；
    #   * 也不能"收到同价" —— 同价那一档是别人占着的，簿里有没有这一档就不再能证明是我，
    #     判定会被自己弄瞎。所以停在**最低价下方一格**：那一档保证只有我可能占，
    #     于是每轮都能继续判"到底挂出去了没有"；
    #   * 已经在最低价下方就完全不动（不写、不改），额度/账号一恢复，簿里立刻又出现
    #     我这一档，下一轮自动恢复比价。
    if ctx.my_units_source == "no-book" and my_units is not None and my_units <= 0:
        floor_pct = pct_of(official, floor)
        probe = None if floor_pct is None else _just_cheaper(floor_pct)   # 严格低于最低价的最小 0.1 格
        if my_pct is None or probe is None or probe > hi_pct or my_pct < probe - 1e-9:
            return replace(base, action=HOLD, reason=Reason.HOLD_NO_MODEL_CAPACITY,
                           note=_join(supply_note, "→ 已在最低价下方，不动价，继续每轮判定"))
        done = _finish(base, p, probe, Reason.PARK_NO_SUPPLY, capped=False,
                       lo_pct=lo_pct, hi_pct=hi_pct,
                       cap_note=_join(supply_note,
                                      "→ 只挪到最低价下方一格，好让下一轮还能判定"))
        if done.action == HOLD and done.reason is Reason.HOLD_NO_CHANGE:
            done = replace(done, reason=Reason.HOLD_NO_MODEL_CAPACITY)
        return done

    # ---- 情况 2：我没上架 -------------------------------------------------
    if my_price is None:
        suggest = finalize_pct(pct_of(official, floor), lo_pct, hi_pct, up=False)
        if not ctx.manage_unlisted:
            return replace(base, action=SKIP, reason=Reason.SKIP_NOT_LISTED,
                           target_pct_off=suggest, target_price=price_of(official, suggest))
        return replace(base, action=SET, reason=Reason.ENTER_MARKET_MATCH_FLOOR,
                       target_pct_off=suggest, target_price=price_of(official, suggest))

    # ---- 情况 3：定价 ----------------------------------------------------
    # 利润最大化原则：数量差不多就同价（一分不让），对手明显更多才让最小一格。
    uc = float(p["undercut_pct"]) / 100.0
    gap = band_abs                        # 涨价时必须离开同价带的距离
    if my_price < floor - band_abs:
        # 我严格最便宜 -> 涨到"仍然严格最便宜"的**最高**价（一分钱都不多让）
        target_price = floor - gap - tick
        reason = Reason.ALREADY_CHEAPEST_RAISE
    elif heavy:
        if my_units <= 0:
            # 让价是为了抢单；平台根本没挂我的单，抢来也接不住
            return replace(base, action=HOLD, reason=Reason.HOLD_NO_MODEL_CAPACITY,
                           note=_join(supply_note, "→ 让价没意义，保持现价"))
        target_price, reason = floor * (1.0 - uc), Reason.UNDERCUT_RIVAL_HEAVY
    else:
        target_price, reason = floor, Reason.MATCH_RIVAL_BALANCED
        # 同价时顺手做一次"槽位校准"：我还不知道我这一档有几家，而下一档有涨价空间 ——
        # 不下探一次就永远量不出来（数多了会涨到同价对手头上，数少了永远不敢涨）。
        # 代价只有一格 0.1pp 的一轮，换来之后每次都能算准能不能涨价。
        if (ctx.slot is None and my_price <= floor + 0.5 * tick
                and second is not None and second > floor + 2 * tick):
            probe_pct = _just_cheaper(pct_of(official, floor))
            if (probe_pct is not None and probe_pct <= hi_pct
                    and my_pct is not None and my_pct < probe_pct - 1e-9):
                target_price = price_of(official, probe_pct)
                reason = Reason.PROBE_SLOT

    # ---- 我方额度保护：快没货了就别再让价 --------------------------------
    q = ctx.quota_remaining
    if (q is not None and float(q) < float(p["low_quota_pct"])
            and target_price < my_price * (1 - float(p["deadband_pct"]) / 100.0)):
        return replace(base, action=HOLD, reason=Reason.HOLD_LOW_QUOTA_NO_UNDERCUT,
                       note=f"剩余额度 {fmt(q, 1)}% < {fmt(float(p['low_quota_pct']), 1)}%，"
                            f"拒绝从 {fmt(my_price)} 让价到 {fmt(target_price)}")
    # ---- 夹到硬边界 ------------------------------------------------------
    target_price = min(max(target_price, hard_min_price), max_price_cap)
    target = finalize_pct(pct_of(official, target_price), lo_pct, hi_pct, up=reason in UNDERCUT_REASONS)

    capped = False
    cap_note = ""
    if reason in UNDERCUT_REASONS:
        # 让价：只比最低价便宜"一格"（0.1pp），多一分都不让 —— 利润最大化
        need = _just_cheaper(pct_of(official, floor))
        if need > hi_pct:
            target = snap_down(hi_pct)
            capped = True
            cap_note = (f"已达折扣上限 max_pct_off={fmt(float(p['max_pct_off']), 1)}%，"
                        f"不能再比最低价便宜（想抢这一单就把上限调大）")
        else:
            target = max(target, need)
    elif reason in MATCH_REASONS:
        # 跟价：不要因为四舍五入变成"比人家还便宜"，否则下一轮又要涨价（来回抖）
        want = pct_of(official, floor)
        if want is not None and want > hi_pct:
            target = snap_down(hi_pct)
            capped = True
            cap_note = (f"已达折扣上限 max_pct_off={fmt(float(p['max_pct_off']), 1)}%，"
                        f"跟不到最低价")
        else:
            target = finalize_pct(want, lo_pct, hi_pct, up=False)
    elif reason is Reason.ALREADY_CHEAPEST_RAISE:
        # 涨价（减少折扣）必须仍然严格比最低价便宜：否则 0.1pp 取整会让我正好落在
        # floor 上，下一轮"并列 -> 让价"再把价格打下去，形成 96.0 <-> 96.1 的无限抖动。
        need = _just_cheaper(pct_of(official, floor - gap))
        if need <= hi_pct:
            target = max(target, need)
        else:
            target = snap_down(hi_pct) if hi_pct >= lo_pct else lo_pct
            capped = True                      # 自己的阈值不允许更便宜 -> 停在允许的最低点
            cap_note = (f"已达折扣上限 max_pct_off={fmt(float(p['max_pct_off']), 1)}%，"
                        f"再想涨价就比最低价贵了")
        if my_pct is not None and target >= my_pct - 1e-9:
            return replace(base, action=HOLD, reason=Reason.HOLD_NO_CHANGE,
                           note="0.1 步进下没有可涨空间（再涨就比最低价贵），保持现状")

    # 自己的底价/阈值把价格挡住了 -> 标记出来（想跟价但跟不起）
    final_price = price_of(official, target)
    if reason in UNDERCUT_REASONS and final_price >= floor - 1e-12:
        capped = True
    elif reason in MATCH_REASONS and final_price > floor + band_abs + 1e-12:
        capped = True

    return _finish(base, p, target, reason, capped=capped, lo_pct=lo_pct, hi_pct=hi_pct,
                   cap_note=_join(supply_note, cap_note))


def rival_heavier(rival_units: int, my_units: int, over_pct: float) -> bool:
    """对手是不是「明显」比我多 —— 多出 over_pct% 以上才算，否则算数量差不多。

    数量差不多就没必要让价：跟他同价就行（让价纯属白送利润）。
    例（阈值 50%）：对手 50 / 我 50 → 1.00× ≤ 1.50× → 同价；
                    对手 50 / 我 40 → 1.25× ≤ 1.50× → 同价；
                    对手 100 / 我 40 → 2.50× > 1.50× → 让价。
    """
    if rival_units <= 0:
        return False
    if my_units <= 0:
        return True                       # 我一条能卖的都没有，谈不上"差不多"
    return float(rival_units) > float(my_units) * (1.0 + max(0.0, float(over_pct)) / 100.0)


def _supply_note(rival_units: int, my_units: Optional[int], over_pct: float, heavy: bool,
                 source: str = "estimate", last_sale_ago: Optional[int] = None,
                 farm_sales: int = 0, rounds: int = 0,
                 enabled: Optional[int] = None, capacity: Optional[int] = None) -> str:
    """一句话说清楚这次为什么让价 / 同价，以及「我的供给」是按什么判出来的。"""
    threshold = 1.0 + max(0.0, float(over_pct)) / 100.0
    if my_units is None:
        return f"对手 {rival_units} 家 / 我的有效供给未知，保守同价"

    if source == "no-book":
        return (f"对手 {rival_units} 家 / 我 0 家 —— 我的价已经比公开最低价还便宜，"
                f"但撮合簿里连我这一档都没有（连续 {rounds} 轮），平台没把我的卖单挂出去 "
                f"=> 这个模型我没有能接单的账号，不是价格问题。"
                f"（不追价，价格停在最低价下方一格，好让每轮都还能判定；"
                f"额度/账号一恢复，下一轮就自动恢复比价）")

    if source == "sold":
        ago = "" if last_sale_ago is None else f"{max(1, last_sale_ago // 60)} 分钟前还成交过"
        if my_units <= 0:
            detail = (f"（{ago or '刚刚还在成交'}，但撮合簿里已经没有我这一档了 "
                      f"→ 刚刚被抽干/额度用尽）")
        else:
            detail = f"（{ago or '最近有成交'}，最近共 {farm_sales} 笔）"
    else:  # estimate：簿里有我，只是最近没成交（不归因额度）
        detail = (f"（这个数来自撮合簿：平台把我这一档记成 {my_units} 家；最近没成交，"
                  f"最近我共成交 {farm_sales} 笔 —— 还在比价阶段，不能断定是额度问题）")
        if enabled is not None and capacity is not None and enabled > capacity:
            detail = detail[:-1] + f"；本模型启用 {enabled} / 当前能接单 {capacity}）"

    if my_units > 0:
        ratio = rival_units / my_units
        head = f"对手 {rival_units} 家 / 我 {my_units} 家{detail} = {ratio:.2f}×（阈值 {threshold:.2f}×）"
    else:
        head = f"对手 {rival_units} 家 / 我 0 家{detail}"
    return head + ("，对手明显更多 → 让一格" if heavy else "，数量差不多 → 同价")


def _just_cheaper(pct: Optional[float]) -> float:
    """严格大于 pct 的最小 0.1 格 —— 即"价格严格低于 pct 对应价格"的最小折扣。

    比"pct + 0.05 再向上取整"更精确：那招在 pct 已经偏在网格右侧时会多让一格（少赚钱）。
    """
    if pct is None:
        return 0.0
    return snap_up(pct + 1e-6)


def _finish(base: Decision, p: dict, target: float, reason: Reason, capped: bool,
            lo_pct: float, hi_pct: float, cap_note: str = "") -> Decision:
    """单轮步进限制 + 防抖 + 输出。"""
    official = base.official
    my_pct = base.my_pct_off
    my_price = base.my_price
    note = cap_note
    if my_pct is not None:
        limit = float(p["max_step_pp"])
        if abs(target - my_pct) > limit + 1e-9:
            clamped = clamp_step(my_pct, target, limit, lo_pct, hi_pct)
            if clamped is None:
                return replace(base, action=HOLD, reason=Reason.HOLD_STEP_TOO_SMALL, capped=capped,
                               note=f"单轮限幅 {fmt(limit, 1)}pp 下走不动一格（0.1），本轮不动")
            target = clamped
            note = _join(f"单轮限幅 {fmt(limit, 1)}pp", cap_note)
        if abs(target - my_pct) < 1e-9:
            # 目标就是现价：如果是被自己的折扣上限挡住的，必须说清楚（否则看起来像"一切正常"）
            return replace(base, action=HOLD, capped=capped,
                           reason=Reason.HOLD_AT_THRESHOLD if capped else Reason.HOLD_NO_CHANGE,
                           note=note or "")
        new_price = price_of(official, target)
        if my_price:
            change = abs(new_price - my_price) / my_price * 100.0
            if change < float(p["deadband_pct"]):
                return replace(base, action=HOLD, capped=capped,
                               reason=Reason.HOLD_WITHIN_DEADBAND,
                               note=_join(f"价差 {change:.2f}% < deadband "
                                          f"{fmt(float(p['deadband_pct']), 2)}%"
                                          f"（目标 pctOff {fmt(target, 1)}），不动", cap_note))
    new_price = price_of(official, target)
    return replace(base, action=SET, reason=reason, note=note, capped=capped,
                   target_pct_off=target, target_price=new_price,
                   delta_pp=None if my_pct is None else round(target - my_pct, 1))


def _join(*parts: Optional[str]) -> str:
    return "；".join(p for p in parts if p)
