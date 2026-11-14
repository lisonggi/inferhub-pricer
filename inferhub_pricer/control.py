# -*- coding: utf-8 -*-
"""控制层：给定「事实」+「在线估计」，输出这一轮该干什么。

这是整个系统唯一会动钱的地方，所以规则写死、顺序写死、纯函数、无 IO。

## 一条决策链，顺序不能改（完整状态表见 docs/core-logic.md）

    1  没官方价     算不出折扣                              -> skip
    2  没上架       ask=0（我没定价）                        -> skip，永不主动上架
    3  没对手       簿里一个别的卖家都没有                    -> 不动
    4  号池没货     routable<=0（动价也没人接单）             -> 不动（额度问题，不是价格问题）
    5  防砸价       最低价 < 砸价线 / 比次低便宜 4 倍 / MAD 离群 -> 不跟
    6  手动锁       用户刚手动定了价                          -> 不动（锁定期内不覆盖）
    7  我没货       k<=0（这个模型一个号都接不了单）          -> 停到最低价下方一格
    8  一次性待办   回撤 / 恢复合理价 / 撤回抬价（学习层留下的）-> 执行完就销账
    9  试价观察窗   刚改过价、观察窗还没结束                  -> 不往同一个方向追
   10  档位锚点     把挂价对齐到「市场主力价 ± 档位偏移」     -> 改价 or 已对齐不动

## 为什么是这个顺序

**先护栏，后赚钱**：前 7 条都是"这一轮不该动价"的理由（不参与 / 没货 / 危险 / 用户锁定），
它们必须在"对齐档位"之前 —— 否则一次砸价、一次额度归零就能把价格推到一个错误的位置。

**第 8 条（一次性待办）必须在第 10 条之前**，但它是一次性的：做到了销账，没做到（已经在了）
也销账。以前它不销账，于是一条"抬上去卖不动 -> 同步到市场价"的待办会一轮一轮压住档位 ——
线上真的卡死过 8 行：档位是抢单，界面却永远显示"先不再抬"。

**第 9 条（试价观察窗）只挡"同一个方向"**：刚让完价就再让，等于每轮都在重启观察窗，
永远测不出"降价到底有没有用"。往反方向走（抬价）不受限 —— 涨价永远安全。

体量不对称下这个顺序也是最优的：每让 0.1pp，我损失 my_units 份利润率，对手只损失 rival 份
（主导厂商模型：大供给方是价格制定者，小供给方是价格接受者）。

## 成熟方法出处

    - 主导厂商模型 / 价格领导：产业组织标准模型（Tirole, The Theory of Industrial
      Organization, 1988, ch.5）
    - 算法定价的默契高价与"以牙还牙"式惩罚：Calvano, Calzolari, Denicolò & Pastorello,
      "Artificial Intelligence, Algorithmic Pricing and Collusion", AER 110(10), 2020；
      Axelrod, The Evolution of Cooperation, 1984
    - 带容量约束的探索与"降价无效就收手"：Bandits with Knapsacks, Badanidiyuru,
      Kleinberg & Slivkins, FOCS 2013 / JACM 65(4) 2018
    - 稳健的市场主力价（剔除砸价/僵尸挂单）：Huber 1964；Rousseeuw & Croux 1993（MAD）
    - 变化率限幅 / 滞回（防震荡）：控制理论常识 + MPC 综述 Mayne et al. 2000
"""
from __future__ import annotations

import math
import time
from dataclasses import dataclass, field, replace
from enum import Enum
from typing import List, Optional, Tuple

from . import bounds as bounds_mod
from . import market as market_mod
from .bounds import Bounds
from .price import (finalize_pct, fmt, next_cheaper_pct, pct_of, price_of)

TICK = 0.1                       # 平台价格网格（百分点）
DUMP_OUTLIER_RATIO = market_mod.DUMP_OUTLIER_RATIO   # 唯一来源在 market.py
MAD_SIGMA = 5.0                  # 中位数 ± 这个倍数的稳健标准差以外 -> 离群


class Reason(str, Enum):
    """一个原因码 = 决策链上的一格状态。名字就是界面上的状态词（见 STATE_LABEL）。

    ⚠ 别再加"同义码"：同一个状态只有一个词。旧日志里的码（raise_supply_tight /
    hold_price_war / hold_tier_tie / cut_trial / raise）已经删掉，`kind_for()` 认不出来
    会退回 info，不会把界面搞崩。
    """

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
    HOLD_LEARNING = "hold_learning"     # 学习层暂时锁住某个方向（不是熔断）
    # 主动动作
    RAISE_MARKET = "raise_market"                     # 比档位锚点便宜 -> 抬上去
    REVERT_RAISE = "revert_raise"                     # 抬价后成交掉了 -> 同步市场价
    UNDERCUT = "undercut"
    MATCH = "match"
    # 不动
    HOLD_AT_TARGET = "hold_at_target"       # 已经停在档位锚点上（这就是你要的卖法）
    HOLD_MANUAL = "hold_manual"             # 这个价是用户手动定的，锁定期内不覆盖
    HOLD_TRIAL = "hold_trial"               # 刚改过价，观察窗内不往同一个方向追
    HOLD_NO_CHANGE = "hold_no_change"       # 兜底：不需要动（不再用于"已对齐"）
    HOLD_AT_THRESHOLD = "hold_at_threshold"
    HOLD_COOLDOWN = "hold_cooldown"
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


# 每个原因码对应的一句中文明白话（Web 直接显示这句，不再显示代码名）。
# 需要带数字的（"已经停在 93.8%"）由决策现场传 text=...，这里只是兜底。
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
    Reason.RAISE_MARKET: "按档位抬价，对齐到锚点",
    Reason.REVERT_RAISE: "涨价后成交掉太多，撤回原价",
    Reason.UNDERCUT: "按档位让价，对齐到锚点",
    Reason.MATCH: "对齐到市场主力价",
    # 不动
    Reason.HOLD_AT_TARGET: "已经停在这个档位的锚点上，不用动",
    Reason.HOLD_MANUAL: "这个价是你手动定的：锁定期内引擎不覆盖",
    Reason.HOLD_TRIAL: "刚改过价，观察窗内不再往同一个方向追",
    Reason.HOLD_NO_CHANGE: "不需要动",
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
    Reason.RAISE_MARKET: "action",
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
    Reason.HOLD_AT_TARGET: "info",
    Reason.HOLD_MANUAL: "info",
    Reason.HOLD_TRIAL: "info",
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
    Reason.HOLD_AT_TARGET: "已对齐",          # 这就是你要的卖法，不动
    Reason.HOLD_MANUAL: "手动锁",             # 你定的价，锁定期内不覆盖
    Reason.HOLD_TRIAL: "试价中",              # 观察窗内不追价
    Reason.HOLD_LEARNING: "观察中",           # 学习层暂时锁住一个方向
    Reason.HOLD_COOLDOWN: "冷却",
}

# 「这一行现在处于什么状态」—— 和"这一轮做了什么"分开。
# 状态是持续的（停售 / 熔断 / 试价 / 手动锁），动作是当轮的（改价 / 不动）。
# 界面用 stateLabel 上状态徽标，用 actionLabel 上"动作"那一格。
STATE_LABEL = {
    Reason.SKIP_NOT_LISTED: "未上架",
    Reason.SKIP_NO_OFFICIAL_PRICE: "缺官方价",
    Reason.HOLD_NO_COMPETITION: "没对手",
    Reason.HOLD_PAUSED: "停售",
    Reason.HOLD_SUSPICIOUS_FLOOR: "防砸价",
    Reason.HOLD_NO_SUPPLY: "没货",
    Reason.PARK_NO_SUPPLY: "没货",
    Reason.HOLD_NO_QUOTA: "号池没货",
    Reason.HOLD_MANUAL: "手动锁",
    Reason.HOLD_TRIAL: "试价中",
    Reason.HOLD_LEARNING: "观察中",
    Reason.HOLD_AT_TARGET: "已对齐",
    Reason.HOLD_AT_THRESHOLD: "封顶",
    Reason.HOLD_COOLDOWN: "冷却",
    Reason.HOLD_HALTED: "熔断",
    Reason.HOLD_BUDGET: "额度用完",
    Reason.HOLD_ABSURD: "价格异常",
    Reason.HOLD_STALE_DATA: "数据过期",
    Reason.ROLLBACK_INEFFECTIVE: "回撤中",
    Reason.RECOVER_PRICE: "恢复中",
    Reason.REVERT_RAISE: "撤回中",
    Reason.MATCH: "改价",
    Reason.UNDERCUT: "改价",
    Reason.RAISE_MARKET: "改价",
    Reason.HOLD_NO_CHANGE: "不动",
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


def state_label(reason) -> str:
    """这一行现在处于什么状态（持续的东西）。认不出来就说"不动"，别崩。"""
    if isinstance(reason, str):
        try:
            reason = Reason(reason)
        except ValueError:
            return "不动"
    label = STATE_LABEL.get(reason)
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
    # ---- 一次性待办的销账（学习层留下的"该回撤 / 该恢复 / 该撤回"）----------
    # consumed：这一轮确认"已经做到了"的待办（不用动作，直接销账）
    # applied ：这一轮的动作就是在执行这些待办（**写成功之后**才销账）
    # 两条都必须销账，否则待办会一轮一轮压住档位（线上真的卡死过）。
    consumed: Tuple[str, ...] = ()
    applied: Tuple[str, ...] = ()

    @property
    def will_write(self) -> bool:
        return self.action == SET and self.target_pct_off is not None


# ---------------------------------------------------------------------------
# 主函数：一条决策链（模块开头那张表的 1~10），顺序不能改
# ---------------------------------------------------------------------------
def decide(facts, est, p: dict) -> Decision:
    """一个模型的定价决策：纯函数，无 IO。

    facts = sensing.ModelFacts（这一轮从平台读到的价与簿）
    est   = estimate.ModelEstimate（跨轮学习到的在线统计量，可能为 None）
    p     = 这个模型生效的参数（含卖法档位 strategy）
    """
    # ---- 1) 缺官方价 -----------------------------------------------------
    official = float(facts.official or 0.0)
    if official <= 0:
        return _skip(Decision(model=facts.model), Reason.SKIP_NO_OFFICIAL_PRICE)

    bounds = _bounds(facts, p)
    mode = strategy_of(p)
    label = STRATEGY_LABEL[mode]
    note_head = _supply_note(facts, est)

    base = Decision(
        model=facts.model, official=official, strategy=mode,
        my_pct_off=facts.my_pct, my_price=facts.my_price, floor=facts.floor,
        second=facts.second, rival_units=facts.rival_units, my_units=facts.my_units,
        supply=facts.deeper_supply, market_min=facts.market_min,
        rival_heavy=bool((facts.rival_units or 0) > (facts.my_units or 0)),
    )

    # ---- 2) 没上架 -------------------------------------------------------
    if facts.not_priced or facts.my_price is None:
        return _skip(base, Reason.SKIP_NOT_LISTED,
                     "这个模型我还没定价（ask=0）；不主动上架，等你手动设一次")

    my_pct = float(facts.my_pct) if facts.my_pct is not None else None
    my_price = float(facts.my_price)
    floor = facts.floor

    # ---- 3) 没有别的卖家 -------------------------------------------------
    if floor is None:
        return _hold(base, Reason.HOLD_NO_COMPETITION,
                     note_head, "这个模型没有别的卖家；不主动降价，也不乱涨价")

    # 市场主力价（跳过零星小档）；没有主力档时才退回最便宜那一档。
    # 为什么要这样：实测 cbcn/deepseek-v4-pro 上只有 3 个散户跟我同价，而市场主力在
    # 94.3%（178 家）/93.5%（1179 家）。拿"最便宜那一档"当参照，会被这几个散户牵着
    # 鼻子走，把自己钉在一个只有市场价 43% 的位置上（白送上倍利润）。
    ref = facts.ref_price or floor
    ref_pct = _pct_of_price(official, ref) or _pct_of_price(official, floor)
    cheapest_pct = next_cheaper_pct(ref_pct)          # 严格低于主力价的最高折扣（没货停车用）
    # 锚点一次算好并挂到 base 上：后面任何一条早退分支（砸价 / 没货 / 手动锁 / 待办）
    # 界面上都能看到"这个档位本来该落在哪一格"。
    anchor = anchor_pct(mode, ref_pct, _pct_of_price(official, floor))
    base = replace(base, anchor_pct_off=anchor)
    if facts.ref_units:
        base = replace(base, rival_units=int(facts.ref_units),
                       rival_heavy=bool(int(facts.ref_units) > (facts.my_units or 0)))

    # ---- 4) 号池一个能接单的账号都没有 -----------------------------------
    # 动了也是白动（没人接单），还会把价格推到一个"额度回来时已经不对"的位置上。
    if facts.routable is not None and int(facts.routable) <= 0:
        return _hold(base, Reason.HOLD_NO_QUOTA, note_head,
                     f"号池现在没有能接单的账号（额度问题，不是价格问题）：先不动价，"
                     f"额度回来再按「{label}」对齐到 {fmt(anchor, 1)}%",
                     text=f"号池没有能接单的账号，先不动价（「{label}」档要挂在 {fmt(anchor, 1)}%）")

    # ---- 5) 恶意砸价 / 僵尸挂单 -----------------------------------------
    suspicion = _suspicion(facts, p, ref)
    if suspicion:
        return _hold(base, Reason.HOLD_SUSPICIOUS_FLOOR, note_head, suspicion)

    # ---- 6) 手动锁：你亲手定的价，锁定期内不覆盖 -------------------------
    # 手动改一次价，说明你有判断（或者想试一下）；下一轮立刻被档位覆盖掉，
    # 是最让人火大的一种"自动化"。锁定期过了自动回到档位，换档位立刻解锁。
    lock_left = 0.0 if not facts.manual_until else float(facts.manual_until) - time.time()
    if lock_left > 0:
        mins = max(1, int(math.ceil(lock_left / 60.0)))
        return _hold(base, Reason.HOLD_MANUAL, note_head,
                     f"这个价是你手动定的（{fmt(my_pct, 1)}%）：{mins} 分钟内引擎不覆盖它；"
                     f"「{label}」档的锚点是 {fmt(anchor, 1)}%，换档位会立刻解锁并重新对齐",
                     text=f"手动价 {fmt(my_pct, 1)}%，锁定 {mins} 分钟内不覆盖")

    # ---- 7) 这个模型一个号都接不了单 -> 停车 ------------------------------
    if (facts.my_units or 0) <= 0:
        park = finalize_pct(cheapest_pct, bounds.lo, bounds.hi, up=True)
        if my_pct is not None and my_pct >= park - 1e-9:
            return _hold(base, Reason.HOLD_NO_SUPPLY, note_head, _no_supply_note(facts, parked=True))
        return _emit(base, cheapest_pct, bounds, Reason.PARK_NO_SUPPLY,
                     _join(note_head,
                           "我这个模型一个号都接不了单：让价也抢不到单，"
                           "先把挂单停到最低价下方一格等着",
                           _no_supply_note(facts, parked=False)))

    # ---- 8) 一次性待办：学习层留下的指令，**做到就销账** -------------------
    # 三条都来自"上一次动价没有换来成交"：撤回抬价 / 恢复到战前价 / 回撤一格。
    # 它们的共同点是**一次性**：这一轮要么执行（applied），要么发现已经做到了
    # （consumed）。以前不销账 —— 一条"同步到市场价 95.1%"的待办会一轮一轮压住档位，
    # 线上真的卡死过 8 行：档位是抢单，界面却永远写着"先不再抬"。
    done: List[str] = []

    def _at(target) -> bool:
        return my_pct is not None and abs(float(target) - float(my_pct)) < 0.05

    if est is not None and est.revert_to is not None:
        if _at(est.revert_to):
            done.append("revert_to")          # 已经在这个价上了：销账
        else:
            return _one_shot(base, "revert_to", est.revert_to, bounds, done,
                             Reason.REVERT_RAISE,
                             _join(note_head,
                                   f"抬上去卖不动（对手没跟着涨上来）-> "
                                   f"同步到市场价 {fmt(est.revert_to, 1)}%"),
                             text=f"抬上去没卖动，退回市场价 {fmt(est.revert_to, 1)}%",
                             up=False)

    if est is not None and est.recover_to is not None:
        if my_pct is not None and my_pct <= float(est.recover_to) + 1e-9:
            done.append("recover_to")         # 已经不比它便宜了：销账
        else:
            return _one_shot(base, "recover_to", est.recover_to, bounds, done,
                             Reason.RECOVER_PRICE,
                             _join(note_head,
                                   f"前几轮往下抢单没换来量（对手跟着降）-> "
                                   f"恢复到之前能卖动的 {fmt(est.recover_to, 1)}%"),
                             text=f"抢单无效，恢复到之前能卖动的 {fmt(est.recover_to, 1)}%",
                             up=False)

    if est is not None and est.rollback:
        if my_pct is not None and my_price < ref * (1 - 1e-9) and my_price < floor * (1 - 1e-9):
            back = finalize_pct(my_pct - TICK, bounds.lo, bounds.hi, up=False)
            if abs(back - my_pct) < 1e-9:
                done.append("rollback")       # 已经顶到最高折扣，退不动了：销账
            else:
                return _one_shot(base, "rollback", back, bounds, done,
                                 Reason.ROLLBACK_INEFFECTIVE,
                                 _join(note_head, "上次降价后成交没变多 -> 回撤一格，"
                                                  "这个额度周期内不再主动降价"),
                                 text="上次降价没换来成交，回撤一格", up=False)
        else:
            done.append("rollback")           # 条件不成立了（对手也降了 / 我已经不便宜了）

    # ---- 9) 试价观察窗：刚让过价，观察窗内不再往便宜里追 ---------------------
    # 每轮都追一格 = 每轮都在重启观察窗，"降价到底有没有用"永远测不出来。
    # **只挡让价**：让价是唯一花钱的动作；抬价永远放行（市场涨上去还不跟 = 白丢利润）。
    if (est is not None and est.trial_pending()
            and str((est.trial or {}).get("dir") or "cut") == "cut"):
        if my_pct is not None and anchor is not None and float(anchor) > my_pct + 0.05:
            trial = est.trial or {}
            left = max(1, int(math.ceil(float(est.trial_left()) / 60.0)))
            return _done(_hold(
                base, Reason.HOLD_TRIAL, note_head,
                f"刚把价从 {fmt(trial.get('p0'), 1)}% 让到 {fmt(trial.get('p1'), 1)}%，"
                f"观察窗还有 {left} 分钟：这期间不再往下追，等成交说话"
                f"（「{label}」档的锚点是 {fmt(anchor, 1)}%）",
                text=f"试价观察中，还有 {left} 分钟（等成交说话）"), done)

    # ---- 10) 档位锚点：把挂价对齐到"这一档该在的那一格" --------------------
    # 这是整个定价策略唯一的"意图"来源：用户选一个档位，锚点就定了，剩下的全是护栏
    # （最高折扣 / 绝对底价 / 让价额度 / 熔断 / 试价观察窗）。
    if anchor is None:
        return _done(_hold(base, Reason.HOLD_NO_COMPETITION, note_head,
                           "读不到市场主力价（簿是空的）：先不动"), done)

    if my_pct is None:
        # 平台给了挂单价却没给 pctOff（极少数行）：直接挂到锚点，不猜方向
        return _done(_emit(base, anchor, bounds, Reason.MATCH,
                           _join(note_head, f"「{label}」档：直接挂到锚点 {fmt(anchor, 1)}%"),
                           up=(mode != "shy")), done)

    drift = round(float(anchor) - my_pct, 1)
    if abs(drift) < 0.05:
        return _done(_hold(
            base, Reason.HOLD_AT_TARGET, note_head,
            f"「{label}」档：已经停在 {fmt(my_pct, 1)}%"
            f"（锚点 {fmt(anchor, 1)}%，主力价 {fmt(ref_pct, 1)}%），不动",
            text=f"「{label}」档已对齐：{fmt(my_pct, 1)}% 就是锚点（主力 {fmt(ref_pct, 1)}%）"), done)

    cut = drift > 0                        # 锚点比现在更便宜 -> 让价
    if cut and est is not None and est.banned():
        left = max(1, int(math.ceil((float(est.ban_until) - time.time()) / 60.0)))
        return _done(_hold(base, Reason.HOLD_LEARNING, note_head,
                           f"上一轮往下让价没换来成交：{left} 分钟内不再往下让"
                           f"（「{label}」档的锚点在 {fmt(anchor, 1)}%）",
                           text=f"上次让价没换来成交，{left} 分钟后再试"), done)
    if (not cut) and est is not None and est.raise_banned():
        left = max(1, int(math.ceil((float(est.raise_ban_until) - time.time()) / 60.0)))
        return _done(_hold(base, Reason.HOLD_LEARNING, note_head,
                           f"上一轮抬价后成交掉了：{left} 分钟内不再往上抬"
                           f"（「{label}」档的锚点在 {fmt(anchor, 1)}%）",
                           text=f"上次抬价后成交掉了，{left} 分钟后再试"), done)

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
    return _done(_emit(base, want, bounds, reason,
                       _join(note_head,
                             f"「{label}」档：主力价 {fmt(ref_pct, 1)}%，"
                             f"从 {fmt(my_pct, 1)}% {verb}到 {fmt(want, 1)}%{tail}"),
                       up=actual_cut, capped=clamped), done)


# ---------------------------------------------------------------------------
# 输出：三种结论各走一个口，保证 reasonText 一定有话说
# ---------------------------------------------------------------------------
def _hold(base: Decision, reason: Reason, *note, text: str = "") -> Decision:
    """这一轮不动，并说清是哪种"不动"（原因文案默认按原因码取）。"""
    return replace(base, action=HOLD, reason=reason,
                   reason_text=text or text_for(reason), note=_join(*note))


def _skip(base: Decision, reason: Reason, *note) -> Decision:
    """不参与（没上架 / 缺官方价）。"""
    return replace(base, action=SKIP, reason=reason,
                   reason_text=text_for(reason), note=_join(*note))


def _done(decision: Decision, names: List[str]) -> Decision:
    """把"已经做到的一次性待办"挂到结论上（引擎据此销账）。"""
    if not names:
        return decision
    return replace(decision, consumed=tuple(names))


def _one_shot(base: Decision, name: str, target: float, bounds: Bounds,
              done: List[str], reason: Reason, note: str,
              text: str = "", up: bool = True) -> Decision:
    """执行一条一次性待办：能下发就 applied，已经到位 / 被夹住就 consumed。

    两种都要销账，否则待办会一轮一轮压住档位。
    """
    d = _emit(base, target, bounds, reason, note, up=up, text=text)
    if d.action == SET:
        return replace(d, consumed=tuple(done), applied=(name,))
    return replace(d, consumed=tuple(done) + (name,))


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
          capped: Optional[bool] = None, text: str = "") -> Decision:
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
        # 想去的落点就是现在这个价：这是"已经到了"，不是"价格合适"那句糊话。
        # 被最高折扣/底价夹成这样 -> 那是"封顶"（用户该去放宽上限），不是"已对齐"。
        return replace(_hold(base, Reason.HOLD_AT_THRESHOLD if capped else Reason.HOLD_AT_TARGET, note,
                             f"（已经在 {fmt(my_pct, 1)}%，这一档没有可动的空间"
                             f"：最高折扣 {fmt(bounds.hi, 1)}%）" if capped else "",
                             text=(f"已经到最高折扣 {fmt(bounds.hi, 1)}%，再让就得先放宽它" if capped
                                   else f"已经在这个价上了（{fmt(my_pct, 1)}%），不用动")),
                       capped=capped)
    price = price_of(official, want)
    # delta = 我的折扣 − 目标折扣：抬价（折扣变小）是正数，让价是负数。界面按这个上色。
    delta = None if my_pct is None else round(my_pct - want, 2)
    return replace(base, action=SET, reason=reason, target_pct_off=want,
                   target_price=price, delta_pp=delta, capped=capped,
                   reason_text=text or text_for(reason), note=note)


# ---------------------------------------------------------------------------
# 判定辅助
# ---------------------------------------------------------------------------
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


def _no_supply_note(facts, parked: bool) -> str:
    """我这个模型一个号都接不了单 —— 说清是哪种没货，别一律怪"额度"。

    实测有两种完全不同的情况，界面上却写着同一句"额度一恢复就自动回到比价"：
      · 号池 routable=0      -> 真的是号池没额度了（那条在第 3 步就拦了）
      · routable 还有 5~8 个 -> 号池有号，但没有一个落到这个模型上（这个模型的额度用完 /
                                平台没挂我的单）。这时候说"额度问题"是在骗人。
    """
    if facts.routable:
        why = (f"号池里还有 {int(facts.routable)} 个能接单的账号，但没有一个落到这个模型上"
               f"（这个模型的额度用完了，或者平台没挂我的单）")
    elif facts.routable == 0:
        why = "号池里一个能接单的账号都没有"
    else:
        why = "读不到号池的账号情况"
    head = "我已经停在最低价下方，但撮合簿里仍然没有我的卖单" if parked else ""
    return _join(head, f"{why}：这是供给问题，不是价格问题 —— 有货了下一轮就自动回到档位比价")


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
