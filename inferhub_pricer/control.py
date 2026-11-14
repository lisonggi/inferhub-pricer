# -*- coding: utf-8 -*-
"""控制层：给定「事实」+「在线估计」，输出这一轮该干什么。

这是整个系统唯一会动钱的地方，所以规则写死、顺序写死、纯函数、无 IO。

## 规则顺序（先护栏，后赚钱）

    0  硬边界       平台 0.1 格 / 50–99.9 / 绝对底价 / 单模型最高折扣   -> 不满足就夹住或不动
    1  没上架       ask=0（我没定价）                                   -> 跳过，不主动上架
    2  恶意砸价     最低价低于砸价线，或比次低便宜 4 倍以上（僵尸挂单） -> 不跟
    3  没货         k = 0（一个号都接不了单）                           -> 停到最低价下方一格
    4  回撤         上次降价没换来量                                    -> 涨回一格 + 锁定
    5  产能吃满     drained / 额度见底                                   -> 涨价（供不应求）
    6  我比市场贵   我 > 最低价                                          -> 跟到最低价（或压一格）
    7  我在最低价   我 = 最低价                                          -> 我是主导供给就同价不动（不打价格战）
    8  我最便宜     我 < 最低价                                          -> 涨到"仍然最便宜"的最高价

## 为什么是这个顺序

**降价是唯一有成本的动作**，所以它要穿过五道门（硬边界 / 砸价 / 没货 / 回撤 / 非主导供给）；
**涨价几乎无风险**，所以默认放行，只受"必须仍然最便宜"约束（涨价不可能涨到对手头上）。

体量不对称下这是最优的：每让 0.1pp，我损失 my_units 份利润率，对手只损失 rival 份。
主导厂商模型（dominant firm + competitive fringe）说得很清楚：大供给方是价格制定者，
小供给方是价格接受者 —— 我跟着小供给方降价，是把利润白送。

## 成熟方法出处

    - 主导厂商模型 / 价格领导：产业组织标准模型（Tirole, The Theory of Industrial
      Organization, 1988, ch.5）
    - 算法定价的默契高价与"以牙还牙"式惩罚：Calvano, Calzolari, Denicolò & Pastorello,
      "Artificial Intelligence, Algorithmic Pricing and Collusion", AER 110(10), 2020；
      Axelrod, The Evolution of Cooperation, 1984
    - 产能受限时的最优定价（先卖高价，产能紧就涨价）：Littlewood 规则 1972 / EMSR-b
      Belobaba 1989 / Talluri & van Ryzin, The Theory and Practice of Revenue Management, 2004
    - 带容量约束的探索与"降价无效就收手"：Bandits with Knapsacks, Badanidiyuru,
      Kleinberg & Slivkins, FOCS 2013 / JACM 65(4) 2018
    - 稳健的市场主力价（剔除砸价/僵尸挂单）：Huber 1964；Rousseeuw & Croux 1993（MAD）
    - 变化率限幅 / 滞回（防震荡）：控制理论常识 + MPC 综述 Mayne et al. 2000
"""
from __future__ import annotations

from dataclasses import dataclass, field, replace
from enum import Enum
from typing import List, Optional, Tuple

from . import bounds as bounds_mod
from . import market as market_mod
from .bounds import Bounds
from .price import (PCT_MAX, PCT_MIN, close_price, finalize_pct, fmt,
                    next_cheaper_pct, pct_of, price_of)

TICK = 0.1                       # 平台价格网格（百分点）
FOLLOW_TIGHT = 0.5               # 对手跟价倾向 >= 这个值 -> 破价没用（我降一格它跟一格）
DUMP_OUTLIER_RATIO = market_mod.DUMP_OUTLIER_RATIO   # 唯一来源在 market.py
MAD_SIGMA = 5.0                  # 中位数 ± 这个倍数的稳健标准差以外 -> 离群


class Reason(str, Enum):
    # 不参与
    SKIP_NOT_LISTED = "skip_not_listed"
    SKIP_NO_OFFICIAL_PRICE = "skip_no_official_price"
    HOLD_NO_COMPETITION = "hold_no_competition"
    HOLD_PAUSED = "hold_paused"        # 用户手动停售了这个模型
    # 保护
    HOLD_SUSPICIOUS_FLOOR = "hold_suspicious_floor"
    HOLD_NO_SUPPLY = "hold_no_supply"
    PARK_NO_SUPPLY = "park_no_supply"
    ROLLBACK_INEFFECTIVE = "rollback_ineffective"
    RECOVER_PRICE = "recover_price"     # 抢单无效 -> 恢复到合理价格
    HOLD_LEARNING = "hold_learning"
    # 主动动作
    RAISE_SUPPLY_TIGHT = "raise_supply_tight"
    RAISE_MARKET = "raise_market"                     # 比市场主力价便宜 -> 抬上去
    REVERT_RAISE = "revert_raise"                     # 抬价后成交掉了 -> 撤回
    HOLD_PRICE_WAR = "hold_price_war"
    UNDERCUT = "undercut"
    MATCH = "match"
    RAISE = "raise"
    # 不动
    HOLD_NO_CHANGE = "hold_no_change"
    HOLD_AT_THRESHOLD = "hold_at_threshold"
    HOLD_COOLDOWN = "hold_cooldown"
    HOLD_TIER_TIE = "hold_tier_tie"    # 和主力价同价：守价，不主动破价
    CUT_TRIAL = "cut_trial"            # 真的卖不动：往下一格试一次（带验证）
    # 安全层熔断：三种情况分开，用户一看就懂
    HOLD_HALTED = "hold_halted"        # 连续同方向改价太多次 -> 熔断休息
    HOLD_BUDGET = "hold_budget"        # 今天的让价额度用完了
    HOLD_ABSURD = "hold_absurd"        # 算出来的价格不合理，已拒绝
    HOLD_STALE_DATA = "hold_stale_data"  # 这一行的数据已经旧了：宁可不动
    HOLD_NO_QUOTA = "hold_no_quota"      # 号池没有可接单的账号：先不动价

    @property
    def kind(self) -> str:
        """这个原因码属于哪一类（action / safety / paused / capped / info）。"""
        return kind_for(self)


# 每个原因码对应的一句中文明白话（Web 直接显示这句，不再显示代码名）
REASON_TEXT = {
    # 不参与
    Reason.SKIP_NOT_LISTED: "我还没上架这个模型",
    Reason.SKIP_NO_OFFICIAL_PRICE: "缺官方价，算不出折扣",
    Reason.HOLD_NO_COMPETITION: "市场上没有对手，先不动",
    Reason.HOLD_PAUSED: "你手动停售了这个模型：不参与比价，点「恢复」才重新开卖",
    # 保护
    Reason.HOLD_SUSPICIOUS_FLOOR: "有人挂出离谱低价，判断是砸价，不跟",
    Reason.HOLD_NO_SUPPLY: "我这个模型没有可卖的号，先不动",
    Reason.PARK_NO_SUPPLY: "没挂出去，先把价格停到最低价下面一格",
    Reason.ROLLBACK_INEFFECTIVE: "上次降价没换来成交，撤回一格",
    Reason.RECOVER_PRICE: "前几轮抢单没用、对手还在跟：恢复到之前能卖动的价格",
    Reason.HOLD_LEARNING: "上次动价没有效果，先观察一会儿",
    # 主动动作
    Reason.RAISE_SUPPLY_TIGHT: "货快卖光了，往贵里调",
    Reason.RAISE_MARKET: "我比市场主力价便宜，抬到主力价下面",
    Reason.REVERT_RAISE: "涨价后成交掉太多，撤回原价",
    Reason.HOLD_PRICE_WAR: "和对手同价，但我的号不比对手少，不动",
    Reason.UNDERCUT: "按档位让价，对齐到锚点",
    Reason.HOLD_TIER_TIE: "我和市场主力同价：守价，不主动往下破（破了对手立刻跟）",
    Reason.CUT_TRIAL: "市场有成交而我没卖动：往下一格试一次，没量就退回",
    Reason.MATCH: "对齐到市场主力价",
    Reason.RAISE: "按档位抬价，对齐到锚点",
    # 不动
    Reason.HOLD_NO_CHANGE: "价格合适，不用动",
    Reason.HOLD_AT_THRESHOLD: "已经到最高折扣，不能再让",
    Reason.HOLD_COOLDOWN: "刚改过价，冷却完再下发",
    # 安全层熔断
    Reason.HOLD_HALTED: "系统自己熔断了：连续多轮往同一个方向改价，休息一下",
    Reason.HOLD_BUDGET: "系统自己熔断了：今天的让价额度用完，明天恢复",
    Reason.HOLD_ABSURD: "系统自己熔断了：算出来的价格不合理，已拒绝",
    # 数据新鲜度
    Reason.HOLD_STALE_DATA: "这一轮读到的数据已经旧了（算得太慢），先不改价：下一轮重新读一遍再决定",
    # 额度
    Reason.HOLD_NO_QUOTA: "号池现在没有能接单的账号（额度问题，不是价格问题）：先不动价，额度回来再按档位对齐",
}


# 每个原因码归一类（界面靠它上色、决定给什么操作，不再按原因码字面量分支）
REASON_KIND = {
    # 改了价
    Reason.MATCH: "action",
    Reason.RAISE: "action",
    Reason.RAISE_MARKET: "action",
    Reason.RAISE_SUPPLY_TIGHT: "action",
    Reason.CUT_TRIAL: "action",
    Reason.UNDERCUT: "action",
    Reason.PARK_NO_SUPPLY: "action",
    Reason.ROLLBACK_INEFFECTIVE: "action",
    Reason.RECOVER_PRICE: "action",
    Reason.REVERT_RAISE: "action",
    # 保护：砸价不跟 / 系统自己熔断（用户可能想手动解除）
    Reason.HOLD_SUSPICIOUS_FLOOR: "safety",
    Reason.HOLD_HALTED: "safety",
    Reason.HOLD_BUDGET: "safety",
    Reason.HOLD_ABSURD: "safety",
    # 用户自己停售的
    Reason.HOLD_PAUSED: "paused",
    # 想动但被最高折扣挡住
    Reason.HOLD_AT_THRESHOLD: "capped",
    # 其余：没参与 / 不需要动
    Reason.SKIP_NOT_LISTED: "info",
    Reason.SKIP_NO_OFFICIAL_PRICE: "info",
    Reason.HOLD_NO_COMPETITION: "info",
    Reason.HOLD_NO_SUPPLY: "info",
    Reason.HOLD_LEARNING: "info",
    Reason.HOLD_PRICE_WAR: "info",
    Reason.HOLD_TIER_TIE: "info",
    Reason.HOLD_NO_CHANGE: "info",
    Reason.HOLD_COOLDOWN: "info",
    Reason.HOLD_STALE_DATA: "info",
    Reason.HOLD_NO_QUOTA: "info",
}

# 「动作」列那一格短词：一个状态一个词。前端只显示这个，不再自己按原因码映射
# （以前前端拿 reasonKind === "safety" 一律显示"熔断"，把防砸价/额度用完/价格异常
#   全叫成熔断 —— 于是「解除熔断 14」点了没用，因为一个都不是熔断）。
SHORT_LABEL = {
    Reason.HOLD_HALTED: "熔断",              # 持续状态：可以解除
    Reason.HOLD_SUSPICIOUS_FLOOR: "防砸价",   # 当轮判断：下一轮重判
    Reason.HOLD_BUDGET: "额度用完",           # 当轮判断：明天恢复
    Reason.HOLD_ABSURD: "价格异常",           # 当轮判断：算错了，拒绝执行
    Reason.HOLD_STALE_DATA: "数据过期",       # 当轮判断：这一轮不动
    Reason.HOLD_NO_QUOTA: "号池没货",         # 额度问题，不是价格问题
    Reason.HOLD_PAUSED: "停售",
    Reason.HOLD_AT_THRESHOLD: "封顶",
}


def short_label(reason, capped: bool = False) -> str:
    """这一行「动作」列显示什么：改了价就说改价，其余按状态说清是什么。"""
    if capped:
        return "封顶"
    if isinstance(reason, str):
        try:
            reason = Reason(reason)
        except ValueError:
            return "不动"
    label = SHORT_LABEL.get(reason)
    if label:
        return label
    return "改价" if getattr(reason, "kind", "") == "action" else "不动"


REASON_KINDS = ("action", "safety", "paused", "capped", "info")


def kind_for(reason) -> str:
    """原因码 -> 分类。认不出来的码一律当 info（不能让一个码把界面搞崩）。"""
    try:
        return REASON_KIND.get(Reason(reason) if not isinstance(reason, Reason) else reason,
                               "info")
    except ValueError:
        return "info"


def text_for(reason) -> str:
    """原因码 -> 一句中文人话。"""
    try:
        return REASON_TEXT.get(Reason(reason) if not isinstance(reason, Reason) else reason, "")
    except ValueError:
        return ""


SET = "set"
HOLD = "hold"
SKIP = "skip"

# ---------------------------------------------------------------------------
# 档位（卖法）：定价策略的唯一"意图"来源
# ---------------------------------------------------------------------------
# 锚点 = 我的挂价相对**市场主力价**落在哪一格（清仓档相对**全场最低价**）。
# 差一格就是 0.1pp，深折扣下 0.1pp 也是几个点的价格，所以档位之间的差别一点都不小。
STRATEGY_LABEL = {
    "shy": "惜售",
    "steady": "稳价",
    "fast": "抢单",
    "push": "压价",
    "clear": "清仓",
}
# 相对市场主力价的 pp 偏移：正数 = 比主力便宜，负数 = 比主力贵
STRATEGY_OFFSET_PP = {
    "shy": -0.3,      # 惜售：比主力贵 0.3pp（宁可不出单，也不贱卖）
    "steady": 0.0,    # 稳价：与主力并列（一定能卖，但不抢量）
    "fast": 0.1,      # 抢单：比主力便宜一格
    "push": 0.3,      # 压价：比主力便宜三格
}
STRATEGIES = ("shy", "steady", "fast", "push", "clear")
DEFAULT_STRATEGY = "steady"


def strategy_of(p: dict) -> str:
    """配置里的档位（认不出来就按稳价 —— 绝不能因为一个坏值把定价打飞）。"""
    v = str((p or {}).get("strategy") or DEFAULT_STRATEGY).strip().lower()
    return v if v in STRATEGIES else DEFAULT_STRATEGY


def anchor_pct(mode: str, ref_pct: Optional[float], floor_pct: Optional[float]) -> Optional[float]:
    """这个档位的落点（折扣 %）。

    · 清仓：压过全场最低一格（floor + 0.1）—— "永远比排名第一的卖家便宜"
    · 其余：市场主力价 + 该档的偏移
    """
    if ref_pct is None and floor_pct is None:
        return None
    if mode == "clear":
        base = floor_pct if floor_pct is not None else ref_pct
        return round(float(base) + 0.1, 1)
    ref = ref_pct if ref_pct is not None else floor_pct
    return round(float(ref) + STRATEGY_OFFSET_PP.get(mode, 0.0), 1)


@dataclass
class Decision:
    """一个模型这一轮的结论。字段与 engine.ModelResult 一一对应。"""

    model: str
    action: str = HOLD
    reason: Reason = Reason.HOLD_NO_CHANGE
    official: float = 0.0
    my_pct_off: Optional[float] = None
    my_price: Optional[float] = None
    floor: Optional[float] = None
    second: Optional[float] = None
    depth: int = 0
    rival_units: Optional[int] = None
    my_units: Optional[int] = None
    supply: Optional[int] = None
    rival_heavy: bool = False
    market_min: Optional[float] = None
    target_pct_off: Optional[float] = None
    target_price: Optional[float] = None
    anchor_pct_off: Optional[float] = None   # 这个档位的落点（折扣 %）
    strategy: str = ""                       # 这一行用的是哪个档位
    delta_pp: Optional[float] = None
    capped: bool = False
    model_enabled: bool = True
    reason_text: str = ""     # 决策原因的中文整句（Web 只显示这个）
    note: str = ""

    @property
    def will_write(self) -> bool:
        return self.action == SET and self.target_pct_off is not None


# ---------------------------------------------------------------------------
# 主函数
# ---------------------------------------------------------------------------
def decide(facts, est, p: dict) -> Decision:
    """一个模型的定价决策。facts = sensing.ModelFacts；est = estimate.ModelEstimate。"""
    official = float(facts.official or 0.0)
    if official <= 0:
        return Decision(model=facts.model, action=SKIP, reason=Reason.SKIP_NO_OFFICIAL_PRICE)

    bounds = _bounds(facts, p)
    note_head = _supply_note(facts, est)
    mode = strategy_of(p)
    label = STRATEGY_LABEL[mode]

    base = Decision(
        model=facts.model, official=official, strategy=mode,
        my_pct_off=facts.my_pct, my_price=facts.my_price, floor=facts.floor,
        second=facts.second, rival_units=facts.rival_units, my_units=facts.my_units,
        supply=facts.deeper_supply, market_min=facts.market_min,
        rival_heavy=bool((facts.rival_units or 0) > (facts.my_units or 0)),
    )

    # ---- 1) 没上架 -------------------------------------------------------
    if facts.not_priced or facts.my_price is None:
        return replace(base, action=SKIP, reason=Reason.SKIP_NOT_LISTED,
                       note="这个模型我还没定价（ask=0）；不主动上架，等你手动设一次")

    my_pct = float(facts.my_pct) if facts.my_pct is not None else None
    my_price = float(facts.my_price)
    floor = facts.floor

    # ---- 2) 没有别的卖家 ------------------------------------------------
    if floor is None:
        return replace(base, action=HOLD, reason=Reason.HOLD_NO_COMPETITION, rival_units=None,
                       note=_join(note_head, "这个模型没有别的卖家；不主动降价，也不乱涨价"))

    # 市场主力价（跳过零星小档）；没有主力档时才退回最便宜那一档。
    # 为什么要这样：实测 cbcn/deepseek-v4-pro 上只有 3 个散户跟我同价，而市场主力在
    # 94.3%（178 家）/93.5%（1179 家）。拿"最便宜那一档"当参照，会被这几个散户牵着
    # 鼻子走，把自己钉在一个只有市场价 43% 的位置上（白送上倍利润）。
    ref = facts.ref_price or floor
    ref_pct = _pct_of_price(official, ref) or _pct_of_price(official, floor)
    cheapest_pct = next_cheaper_pct(ref_pct)          # 严格低于市场主力价的最高折扣
    if facts.ref_units:
        base = replace(base, rival_units=int(facts.ref_units),
                       rival_heavy=bool(int(facts.ref_units) > (facts.my_units or 0)))

    # ---- 2.5) 号池一个能接单的账号都没有 -> 这一轮不动价 ------------------
    # 动了也是白动（没人接单），还会把价格推到一个"额度回来时已经不对"的位置上。
    # 这是额度问题，不是价格问题 —— 所以连"没货就停车"也不做，直接保持原价。
    if facts.routable is not None and int(facts.routable) <= 0:
        want = anchor_pct(mode, ref_pct, _pct_of_price(official, floor))
        return replace(base, action=HOLD, reason=Reason.HOLD_NO_QUOTA, anchor_pct_off=want,
                       note=_join(note_head,
                                  f"号池现在没有可接单的账号（额度问题，不是价格问题）：先不动价，"
                                  f"额度回来再按「{label}」对齐到 {fmt(want, 1)}%"))

    # ---- 3) 恶意砸价 / 僵尸挂单 -----------------------------------------
    suspicion = _suspicion(facts, p, ref)
    if suspicion:
        return replace(base, action=HOLD, reason=Reason.HOLD_SUSPICIOUS_FLOOR,
                       note=_join(note_head, suspicion))

    # ---- 4) 我这个模型一个号都接不了单 ----------------------------------
    if (facts.my_units or 0) <= 0:
        park = finalize_pct(cheapest_pct, bounds.lo, bounds.hi, up=True)
        if my_pct is not None and my_pct >= park - 1e-9:
            return replace(base, action=HOLD, reason=Reason.HOLD_NO_SUPPLY,
                           note=_join(note_head, "我已经停在最低价下方，但撮合簿里仍然没有我的卖单；"
                                                "这是额度问题，不是价格问题 —— 额度一恢复就自动回到比价"))
        return _emit(base, cheapest_pct, bounds, Reason.PARK_NO_SUPPLY,
                     _join(note_head, "我没货（0 个号能接单，撮合簿里也没有我的卖单）："
                                      "让价也抢不到单，只把挂单挪到最低价下方一格等着"))

    # ---- 5) 抬价后成交掉了 -> 撤回（lose-reverse）-----------------------
    if est is not None and est.revert_to is not None and my_pct is not None:
        return _emit(base, est.revert_to, bounds, Reason.REVERT_RAISE,
                     _join(note_head, f"抬上去卖不动（对手没跟着涨上来）-> "
                                      f"同步到市场价 {fmt(est.revert_to, 1)}%，先不再抬"))

    # ---- 4.5) 抢单无效 -> 恢复合理价格 ---------------------------------
    # 用户："前几轮抢单无效，对手持续跟价，恢复合理价格"。
    # 只回撤一格等于永远卡在被对手打下来的价位上；这里直接回到"战前能卖动的价"。
    if (est is not None and est.recover_to is not None and my_pct is not None
            and my_pct > est.recover_to + 1e-9):
        return _emit(base, est.recover_to, bounds, Reason.RECOVER_PRICE,
                     _join(note_head, f"前几轮往下抢单没换来量（对手跟着降）-> "
                                      f"恢复到之前能卖动的 {fmt(est.recover_to, 1)}%"))

    # ---- 6) 回撤：上次降价没换来量 --------------------------------------
    if est is not None and est.rollback and my_price < ref * (1 - 1e-9) \
            and my_price < floor * (1 - 1e-9):
        if my_pct is not None:
            back = finalize_pct(my_pct - TICK, bounds.lo, bounds.hi, up=True)
            return _emit(base, back, bounds, Reason.ROLLBACK_INEFFECTIVE,
                         _join(note_head, "上次降价后成交没变多 -> 回撤一格，"
                                          "本额度周期内不再主动降价"))
    if est is not None and est.banned():
        base = replace(base, note=_join(note_head, "本额度周期内不再主动降价（上次降价无效）"))

    # ---- 7) 档位锚点：我的挂价该落在哪一格 --------------------------------
    # 这是整个定价策略唯一的"意图"来源：用户选一个档位，锚点就定了，剩下的全是护栏
    # （最高折扣 / 绝对底价 / 让价额度 / 熔断 / 试价观察窗）。
    #
    # 为什么不再"产能吃满就自动涨价"：产能吃满只说明现在没货，不代表市场肯出更高价。
    # 以前那条分支每轮把价往上推一格，深折扣下每格就是几个点的价格，推着推着就没人买了
    # （用户原话："货快卖光了，往贵里调，搞的都他妈卖不出去了"）。
    # 想卖贵一点选「惜售」，想卖快一点选「抢单 / 压价 / 清仓」—— 价由档位说话。
    anchor = anchor_pct(mode, ref_pct, _pct_of_price(official, floor))
    base = replace(base, anchor_pct_off=anchor)

    if my_pct is None:
        return _emit(base, anchor, bounds, Reason.MATCH,
                     _join(note_head, f"「{label}」档：直接挂到锚点 {fmt(anchor, 1)}%"),
                     up=(mode != "shy"))

    drift = round(float(anchor) - float(my_pct), 1)
    if abs(drift) < 0.05:
        return replace(base, action=HOLD, reason=Reason.HOLD_NO_CHANGE,
                       note=_join(note_head,
                                  f"「{label}」档：已经停在 {fmt(my_pct, 1)}%"
                                  f"（锚点 {fmt(anchor, 1)}%），不动"))

    cut = drift > 0                    # 锚点比我现在更便宜 -> 让价
    if cut and est is not None and est.banned():
        return replace(base, action=HOLD, reason=Reason.HOLD_LEARNING,
                       note=_join(note_head,
                                  f"上次往下试没换来量，这个额度周期内不再往下让"
                                  f"（锚点在 {fmt(anchor, 1)}%）"))
    if (not cut) and est is not None and est.raise_banned():
        return replace(base, action=HOLD, reason=Reason.HOLD_LEARNING,
                       note=_join(note_head,
                                  f"上次抬价后成交掉了，这一档先不抬（锚点在 {fmt(anchor, 1)}%）"))

    # 真正落点（可能被最高折扣 / 绝对底价 / 平台最贵价夹住）。
    # **方向按落点判，不按锚点判** —— 夹回来之后实际是在抬价，就不能还说自己在让价。
    want = finalize_pct(anchor, bounds.lo, bounds.hi, up=cut)
    actual_cut = want > float(my_pct) + 1e-9
    if actual_cut:
        # 稳价档的让价就是"跟到主力价本身"；抢单/压价/清仓才是真的比主力便宜
        reason = (Reason.MATCH if (mode == "steady" and abs(want - ref_pct) < 1e-9)
                  else Reason.UNDERCUT)
    else:
        reason = Reason.RAISE_MARKET
    verb = "让" if actual_cut else "抬"
    clamped = abs(want - anchor) > 1e-9
    tail = (f"（锚点 {fmt(anchor, 1)}%，被护栏夹到 {fmt(want, 1)}%）" if clamped
            else f"（锚点 {fmt(anchor, 1)}%）")
    return _emit(base, want, bounds, reason,
                 _join(note_head,
                       f"「{label}」档：主力价 {fmt(ref_pct, 1)}%，"
                       f"从 {fmt(my_pct, 1)}% {verb}到 {fmt(want, 1)}%{tail}"),
                 up=actual_cut, capped=clamped)


# ---------------------------------------------------------------------------
# 边界 / 输出
# ---------------------------------------------------------------------------
def _bounds(facts, p: dict) -> Bounds:
    """pctOff 的可行区间 —— 定义在 bounds 模块（决策与手动改价共用同一份）。"""
    return bounds_mod.bounds(facts.official,
                             max_pct_off=p.get("max_pct_off"),
                             max_ask_price=facts.max_ask_price,
                             min_price_pct_of_official=p.get("min_price_pct_of_official"))


def _emit(base: Decision, target_pct: float, bounds: Bounds,
          reason: Reason, note: str, up: bool = True,
          capped: Optional[bool] = None) -> Decision:
    """把"想去哪"变成合法、落 0.1 网格、且在边界内的目标价。

    up=True 时吸附到"更便宜"那一格（让价），False 时吸附到"更贵"那一格（抬价）——
    锚点可能是从真实价格算出来的非整数折扣，吸附方向不能搞反。
    """
    want = finalize_pct(target_pct, bounds.lo, bounds.hi, up=up)
    official = float(base.official or 0.0)
    my_pct = base.my_pct_off
    if capped is None:
        capped = abs(want - round(float(target_pct), 1)) > 1e-9
    if my_pct is not None and abs(want - float(my_pct)) < 1e-9:
        return replace(base, action=HOLD,
                       reason=Reason.HOLD_AT_THRESHOLD if capped else Reason.HOLD_NO_CHANGE,
                       capped=capped,
                       note=_join(note, f"（已在 {fmt(my_pct, 1)}%，动不了"
                                        f"：最高折扣 {fmt(bounds.hi, 1)}%）") if capped else note)
    price = price_of(official, want)
    # delta = 我的折扣 − 目标折扣：抬价（折扣变小）是正数，让价是负数。界面按这个上色。
    delta = None if my_pct is None else round(my_pct - want, 2)
    return replace(base, action=SET, reason=reason, target_pct_off=want,
                   target_price=price, delta_pp=delta, capped=capped, note=note)


# ---------------------------------------------------------------------------
# 判定辅助
# ---------------------------------------------------------------------------
def _starving(facts) -> bool:
    """真的卖不动吗？= 市场这一窗口有成交，而我一笔都没有。

    两个数都是平台给的（`avgPriceRequests` / 我的成交流水），不需要新参数：
      · 我自己有成交     -> 不算卖不动（卖得动就别降价）
      · 市场本来也没成交 -> 不算卖不动（是没人买，不是没轮到我）
    """
    if (facts.my_sales or 0) > 0:
        return False
    if facts.market_volume is None or int(facts.market_volume) <= 0:
        return False
    return True


def _suspicion(facts, p: dict, floor: float) -> str:
    """最低价是不是砸价/离群？是就返回人话说明，否返回空串。

    两道互相独立的判据（都只用"两个数比大小"）：
        ① 绝对线：最低价 < 官方价 × suspicious_price_pct_of_official%
        ② 相对线：最低价比次低便宜 > 4 倍（僵尸挂单的典型形态）
    另外用中位数 ± MAD 做一次稳健复核（样本 ≥ 3 个价位时才用）。
    """
    official = float(facts.official or 0.0)
    sus_pct = float(p.get("suspicious_price_pct_of_official") or 0.0)
    sus = official * sus_pct / 100.0
    if sus > 0 and floor < sus:
        return (f"最低价 {fmt(floor)} 低于恶意砸价线 {fmt(sus)}"
                f"（官方价 {fmt(official)} × {fmt(sus_pct, 2)}%）：不跟")
    second = facts.second
    if second and floor * DUMP_OUTLIER_RATIO < second:
        return (f"最低价 {fmt(floor)} 比次低 {fmt(second)} 便宜 "
                f"{fmt(second / floor, 1)} 倍（> {fmt(DUMP_OUTLIER_RATIO, 1)} 倍）："
                f"疑似僵尸挂单/恶意砸价，不跟")
    out = _mad_outlier(facts.book_raw, floor)
    if out:
        return out
    return ""


def _mad_outlier(book, floor: float) -> str:
    """中位数 ± MAD 判定（稳健统计）：样本够且有明显离群时给出说明。"""
    prices: List[float] = sorted(float(p) for p, c in (book or ()) if (c or 0) > 0 and p)
    if len(prices) < 3:
        return ""
    med = _median(prices)
    dev = sorted(abs(x - med) for x in prices)
    mad = _median(dev)
    sigma = 1.4826 * mad                                   # 换算成正态一致的稳健标准差
    if sigma <= 0:
        return ""
    if floor < med - MAD_SIGMA * sigma:
        return (f"最低价 {fmt(floor)} 低于稳健区间（中位 {fmt(med)}，稳健σ {fmt(sigma)}）"
                f" 超过 {fmt(MAD_SIGMA, 0)}σ：判定为离群挂单，不跟")
    return ""


def _median(values: List[float]) -> float:
    n = len(values)
    if not n:
        return 0.0
    mid = n // 2
    return values[mid] if n % 2 else (values[mid - 1] + values[mid]) / 2.0


def _pct_of_price(official: float, price: float) -> Optional[float]:
    return pct_of(official, price)


def _supply_note(facts, est) -> str:
    """给用户看的"依据"：我几家 / 对手几家 / 这个数怎么来的 / 关键信号。"""
    parts: List[str] = []
    if facts.my_units is None:
        parts.append("我的有效挂出还没量出来")
    else:
        src = {"measured": "差分实测", "sold": "最近有成交", "no-book": "平台没挂我的单",
               "estimate": "按能接单账号估算", "routable0": "平台说没有可路由账号"}
        parts.append(f"我 {facts.my_units} 家（{src.get(facts.my_units_source, facts.my_units_source)}）")
    if facts.ref_units:
        parts.append(f"主力档对手 {facts.ref_units} 家")
    elif facts.rival_units:
        parts.append(f"对手 {facts.rival_units} 家（最低价那一档）")
    if facts.capacity_full:
        parts.append("产能吃满")
    if est is not None:
        if est.share is not None:
            parts.append(f"份额 {est.share * 100:.0f}%")
        if est.follow is not None and est.follow >= 0.5:
            parts.append(f"对手跟降倾向 {est.follow * 100:.0f}%")
    return "｜".join(parts)


def _join(*parts) -> str:
    return "；".join([p for p in parts if p])
