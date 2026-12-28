# -*- coding: utf-8 -*-
"""控制层：给定「事实」+「在线估计」，输出这一轮该干什么。

这是整个系统唯一会动钱的地方，所以规则写死、顺序写死、纯函数、无 IO。

## 一条决策链，顺序不能改（完整状态表见 docs/core-logic.md）

    1  没官方价     算不出折扣                              -> skip
    2  没上架       ask=0（我没定价）                        -> skip，永不主动上架
    3  防砸价       整本簿低于砸价线（或主力档离谱）          -> 不跟
    4  没对手       对手簿里一个别的卖家都没有                -> 设到最低折扣（允许的最贵一端）
    5  手动价       用户手动定过价，且还在有效期内            -> 不动（手动 > 范围 > 策略）
    6  策略锚点     把挂价对齐到「目标 × 策略 × 幅度」算出的那一格 -> 改价 or 已对齐不动

## 为什么是这个顺序

**先护栏，后赚钱**：前 4 条都是"这一轮不该动价"的理由（不参与 / 危险 /
用户锁定）；没对手时不是不动，而是收进最低折扣（允许的最贵一端）—— 仍然先过手动锁与护栏。
这些都在"对齐策略锚点"之前 —— 否则一次砸价就能把价格推到一个错误的位置。

## 价格只有一个意图来源：策略组合

`strategy_target`（最贵档 / 主力档 / 最便宜档）× `strategy_action`（抬价 / 同价 / 压价）
× `strategy_unit`（折扣 / 档位）是唯一的定价意图。系统的职责是"把挂价对齐到这个组合
该在的那一格"，不再自己发明"该不该压价"。用户拍板：**抬价 = 更贵**（折扣 −0.1 或更贵的
真实档），压价 = 更便宜。

## 锚点落在市场真实存在的价位上

锚点不再硬造 `主力 ± 0.1/0.3pp` 的孤立价，而是**就近取一个真实档位**
（`anchor_pct(..., ladder)`，ladder = 对手簿里剔掉僵尸单之后的真实价位，
用户的折扣范围只做最后一道夹子，不提前删市场档位）：

    最贵档 = 最贵的真实档；没有真实档时 = 主力 − 0.3pp
    主力档 = sensing 算出的主力档那一档
    最便宜档 = 最便宜的真实档；没有真实档时 = 全场最便宜档
    抬价   = 基准价更贵（pct 减 0.1；tier 取更贵的相邻真实档）
    压价   = 基准价更便宜（pct 加 0.1；tier 取更便宜的相邻真实档）

书里没有可贴的邻居档（单档市场）时，pct 幅度照样走 0.1pp。

## 锚点只能来自别人的价位

`facts.ref_price` 已经是**扣掉我之后**的主力档（`sensing` 用 `market.minus_me`
把我的 k 家从簿里扣掉了）。所以：

- 我的价**永远不会**因为"我自己这一档家数多"而变成市场主力档 —— 这是整个策略的地基。
- 如果扣完之后市场主力档**仍然**等于我的价，那说明**别人也在我这个价上**（不是我自己），
  "市场主力档就在我这里"是事实而不是自指。这时：主力·同价 = 已对齐；压价
  按设置便宜一格（用户明确选了压价）；抬价可以往上抬一格。

## 不领跌（已移除，不再拦压价）

以前：对手簿最便宜档就在我这个价上时，压价会被`hold_leading`挡下。
用户 2026-12-14 拍板：**设置了「压价」就要真的压**，不再用"不领跌"拦着。
"别拿自己当参照"仍然由 `market.minus_me`（扣掉我在簿里的那一块）保证；
恶意砸价由 `market.legit` 负责。也就是说：策略说什么就执行什么。

## 成熟方法出处

    - 主导厂商模型 / 价格领导：产业组织标准模型（Tirole, The Theory of Industrial
      Organization, 1988, ch.5）
    - 算法定价的默契高价与"以牙还牙"式惩罚：Calvano, Calzolari, Denicolò & Pastorello,
      "Artificial Intelligence, Algorithmic Pricing and Collusion", AER 110(10), 2020；
      Axelrod, The Evolution of Cooperation, 1984
    - 稳健的市场主力档（剔除砸价/僵尸挂单）：Huber 1964；Rousseeuw & Croux 1993（MAD）
    - 变化率限幅 / 滞回（防震荡）：控制理论常识 + MPC 综述 Mayne et al. 2000
"""
from __future__ import annotations

import math
import time
from dataclasses import dataclass, replace
from enum import Enum
from typing import List, Optional, Sequence, Tuple

from . import bounds as bounds_mod
from . import strategy_rules as rules_mod
from .bounds import Bounds
from .price import finalize_pct, fmt, pct_of, price_of

TICK = 0.1                       # 平台价格网格（百分点）
# 「动作」列短词 / 状态词见下（SHORT_LABEL / STATE_LABEL）。


class Reason(str, Enum):
    """一个原因码 = 决策链上的一格状态。名字就是界面上的状态词（见 STATE_LABEL）。

    ⚠ 别再加"同义码"：同一个状态只有一个词。旧日志里的码（park_no_supply /
    hold_no_supply / hold_no_quota / rollback_ineffective / recover_price /
    revert_raise / hold_trial / hold_learning）已经随"供给口径 + 学习层覆盖"一起删掉，
    `kind_for()` 认不出来会退回 info，不会把界面搞崩。
    """

    # 不参与
    SKIP_NOT_LISTED = "skip_not_listed"
    SKIP_NO_OFFICIAL_PRICE = "skip_no_official_price"
    HOLD_NO_COMPETITION = "hold_no_competition"
    HOLD_PAUSED = "hold_paused"        # 用户手动停售了这个模型
    # 保护
    HOLD_SUSPICIOUS_FLOOR = "hold_suspicious_floor"
    # 主动动作
    SET_LOWEST = "set_lowest"                         # 没对手：设到最低折扣（允许的最贵一端）
    RAISE_MARKET = "raise_market"                     # 比档位锚点便宜 -> 抬上去
    UNDERCUT = "undercut"
    MATCH = "match"
    # 不动
    HOLD_AT_TARGET = "hold_at_target"       # 已经停在档位锚点上（这就是你要的卖法）
    HOLD_MANUAL = "hold_manual"             # 这个价是用户手动定的，锁定期内不覆盖
    HOLD_NO_CHANGE = "hold_no_change"       # 兜底：不需要动（不再用于"已对齐"）
    HOLD_AT_THRESHOLD = "hold_at_threshold"
    HOLD_AT_CEILING = "hold_at_ceiling"      # 顶到最低折扣 / 平台允许的最贵价（不是「封顶」）
    # 安全层熔断：三种情况分开，用户一看就懂
    HOLD_HALTED = "hold_halted"        # 连续同方向改价太多次 -> 熔断休息
    HOLD_BUDGET = "hold_budget"        # 今天的压价额度用完了
    HOLD_ABSURD = "hold_absurd"        # 算出来的价格不合理，已拒绝
    HOLD_STALE_DATA = "hold_stale_data"  # 这一行的数据已经旧了：宁可不动
    HOLD_WRITE_REJECTED = "hold_write_rejected"  # 平台没收下上一次的价（回读对不上）：先不重发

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
    Reason.HOLD_NO_COMPETITION: "市场上没有别的卖家，先不动",
    Reason.HOLD_PAUSED: "你手动停售了这个模型：不参与比价，点「恢复」才重新开卖",
    # 保护
    Reason.HOLD_SUSPICIOUS_FLOOR: "有人挂出离谱低价，判断是砸价，不跟",
    # 主动动作
    Reason.SET_LOWEST: "没有别的卖家：按允许的最低折扣挂出（最贵一端）",
    Reason.RAISE_MARKET: "按策略抬价，对齐到锚点",
    Reason.UNDERCUT: "按策略压价，对齐到锚点",
    Reason.MATCH: "对齐到策略锚点",
    # 不动
    Reason.HOLD_AT_TARGET: "已经停在这个策略锚点上，不用动",
    Reason.HOLD_MANUAL: "这个价是你手动定的：锁定期内引擎不覆盖",
    Reason.HOLD_NO_CHANGE: "不需要动",
    Reason.HOLD_AT_THRESHOLD: "已经到最高折扣，不能再让",
    Reason.HOLD_AT_CEILING: "已经是你允许的最贵价（最低折扣 / 平台最贵价）：想更贵就得先把它调低",
    Reason.HOLD_WRITE_REJECTED: "平台没接受上一次的价（回读对不上）：先停一会儿不重复下发",
    # 安全层熔断
    Reason.HOLD_HALTED: "系统自己熔断了：连续多轮往同一个方向改价，休息一下",
    # 下面两条**不是熔断**（没有需要"解除"的东西，下一轮/明天自己重判）：
    # 界面上的「解除熔断」只对 HOLD_HALTED 有效，文案不能把它们叫成熔断。
    Reason.HOLD_BUDGET: "今天的压价额度用完了（不是账号额度）：这一轮不再往便宜里走，明天自动恢复",
    Reason.HOLD_ABSURD: "算出来的价格不合理（像是算错了），这一轮已拒绝，下一轮重算",
    # 数据新鲜度
    Reason.HOLD_STALE_DATA: "这一轮读到的数据已经旧了（算得太慢），先不改价：下一轮重新读一遍再决定",
}


# 每个原因码归一类（界面靠它上色、决定给什么操作，不再按原因码字面量分支）
REASON_KIND = {
    # 改了价
    Reason.SET_LOWEST: "action",
    Reason.MATCH: "action",
    Reason.RAISE_MARKET: "action",
    Reason.UNDERCUT: "action",
    # 保护：砸价不跟 / 系统自己熔断（用户可能想手动解除）
    Reason.HOLD_SUSPICIOUS_FLOOR: "safety",
    Reason.HOLD_HALTED: "safety",
    Reason.HOLD_BUDGET: "safety",
    Reason.HOLD_ABSURD: "safety",
    # 用户自己停售的
    Reason.HOLD_PAUSED: "paused",
    # 想动但被最高折扣挡住
    Reason.HOLD_AT_THRESHOLD: "capped",
    Reason.HOLD_AT_CEILING: "capped",
    # 其余：没参与 / 不需要动
    Reason.SKIP_NOT_LISTED: "info",
    Reason.SKIP_NO_OFFICIAL_PRICE: "info",
    Reason.HOLD_NO_COMPETITION: "info",
    Reason.HOLD_AT_TARGET: "info",
    Reason.HOLD_MANUAL: "info",
    Reason.HOLD_NO_CHANGE: "info",
    Reason.HOLD_STALE_DATA: "info",
    Reason.HOLD_WRITE_REJECTED: "info",
}

# 「动作」列那一格短词：一个状态一个词。前端只显示这个，不再自己按原因码映射
# （以前前端拿 reasonKind === "safety" 一律显示"熔断"，把防砸价/额度用完/价格异常
#   全叫成熔断 —— 于是「解除熔断 14」点了没用，因为一个都不是熔断）。
SHORT_LABEL = {
    Reason.HOLD_HALTED: "熔断",              # 持续状态：可以解除
    Reason.HOLD_SUSPICIOUS_FLOOR: "防砸价",   # 当轮判断：下一轮重判
    Reason.HOLD_BUDGET: "今日不再让",        # 当轮判断：明天恢复（不是账号额度！）
    Reason.HOLD_ABSURD: "价格异常",           # 当轮判断：算错了，拒绝执行
    Reason.HOLD_STALE_DATA: "数据过期",       # 当轮判断：这一轮不动
    Reason.HOLD_PAUSED: "停售",
    Reason.HOLD_AT_THRESHOLD: "封顶",
    Reason.HOLD_AT_CEILING: "最贵价",
    Reason.HOLD_AT_TARGET: "已对齐",          # 这就是你要的卖法，不动
    Reason.HOLD_MANUAL: "手动锁",             # 你定的价，锁定期内不覆盖
    Reason.HOLD_WRITE_REJECTED: "没生效",
}

# 「这一行现在处于什么状态」—— 和"这一轮做了什么"分开。
# 状态是持续的（停售 / 熔断 / 手动锁），动作是当轮的（改价 / 不动）。
# 界面用 stateLabel 上状态徽标，用 actionLabel 上"动作"那一格。
STATE_LABEL = {
    Reason.SKIP_NOT_LISTED: "未上架",
    Reason.SKIP_NO_OFFICIAL_PRICE: "缺官方价",
    Reason.HOLD_NO_COMPETITION: "没对手",
    Reason.HOLD_PAUSED: "停售",
    Reason.HOLD_SUSPICIOUS_FLOOR: "防砸价",
    Reason.HOLD_MANUAL: "手动锁",
    Reason.HOLD_AT_TARGET: "已对齐",
    Reason.HOLD_AT_THRESHOLD: "封顶",
    Reason.HOLD_AT_CEILING: "最贵价",
    Reason.HOLD_HALTED: "熔断",
    Reason.HOLD_BUDGET: "今日不再让",
    Reason.HOLD_ABSURD: "价格异常",
    Reason.HOLD_STALE_DATA: "数据过期",
    Reason.HOLD_WRITE_REJECTED: "改价未生效",
    Reason.MATCH: "改价",
    Reason.UNDERCUT: "改价",
    Reason.RAISE_MARKET: "改价",
    Reason.HOLD_NO_CHANGE: "不动",
    Reason.SET_LOWEST: "改价",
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
# 策略 = 目标 × 策略 × 幅度（三选一组合，唯一的价格意图来源）
# ---------------------------------------------------------------------------
# 目标：从市场里挑一个基准价位
#   最高 high = 最贵的真实档（折扣最小，价格最高）
#   主力 ref  = 市场主力档（跳过零星小档）
#   最低 low  = 最便宜的真实档（折扣最大，价格最低）
# 策略：相对市场主力档往哪个方向挪
#   抬价 raise = 更贵（折扣 −0.1 或更贵的真实档）
#   同价 match = 不动
#   压价 cut   = 更便宜（折扣 +0.1 或更便宜的真实档）
# 幅度：挪多少
#   折扣 pct  = 固定一个 0.1pp
#   档位 tier = 市场里相邻的真实档位
#
# ⚠ 抬价 = 更贵（折扣 −0.1）；压价 = 更便宜（折扣 +0.1）。
TARGETS = rules_mod.TARGETS
ACTIONS = rules_mod.ACTIONS
UNITS = rules_mod.UNITS
TARGET_LABEL = dict(rules_mod.TARGET_LABEL)
ACTION_LABEL = dict(rules_mod.ACTION_LABEL)
UNIT_LABEL = dict(rules_mod.UNIT_LABEL)
DEFAULT_COMBO = ("ref", "match", "pct")
STEP_PCT = 0.1
# 「档位」只跳到**相邻**的真实档：最近的档位隔着超过这么久（pp）就不算邻居，
# 退回 0.1pp 的「折扣」步进。否则市场里隔着几十 pp 的另一簇会把价格一把拽过去
# （2026-12-14 线上：主力 82.8%，"抬价·相邻档"直接跳到 50% 那一簇，32.8pp）。
TIER_MAX_GAP_PP = 5.0


def combo_of(p: dict) -> Tuple[str, str, str]:
    """配置里的「目标 × 策略 × 幅度」（认不出来就按主力/同价/折扣 —— 绝不能把定价打飞）。"""
    p = p or {}
    target = str(p.get("strategy_target") or "ref").strip().lower()
    action = str(p.get("strategy_action") or "match").strip().lower()
    unit = str(p.get("strategy_unit") or "pct").strip().lower()
    return (target if target in TARGETS else "ref",
            action if action in ACTIONS else "match",
            unit if unit in UNITS else "pct")


def strategy_label(p: dict) -> str:
    """界面上一句话：主力档·同价·0.1pp。"""
    target, action, unit = combo_of(p)
    return f"{TARGET_LABEL[target]}·{ACTION_LABEL[action]}·{UNIT_LABEL[unit]}"


def parse_combo(text: str) -> Tuple[str, str, str]:
    """把 "ref:cut:pct" 解析成三元组；不合法抛 ValueError（给配置校验用）。"""
    parts = [x.strip().lower() for x in str(text or "").split(":")]
    if len(parts) != 3:
        raise ValueError("策略组合要写成 目标:策略:幅度，例如 ref:cut:pct")
    target, action, unit = parts
    if target not in TARGETS or action not in ACTIONS or unit not in UNITS:
        raise ValueError("策略组合只能是 "
                         f"{'/'.join(TARGETS)} : {'/'.join(ACTIONS)} : {'/'.join(UNITS)}")
    return target, action, unit


def market_pcts(facts) -> dict:
    """三个对手档位的折扣 % 与各档对手数量（都是剔掉我自己之后的口径）。

    low / ref / high = 最便宜档 / 主力档 / 最贵档的折扣 %（数值越大越便宜）；
    low_count / ref_count / high_count = 该档位上有多少个对手号
    （按这个模型自己的对手簿算，已扣我、已剔恶意/陈旧；每个模型分别算）。
    缺读数时对应值是 None（条件不会命中）；没有对手时人数为 0。
    """
    official = float(getattr(facts, "official", 0.0) or 0.0)
    floor = getattr(facts, "floor", None)
    low = pct_of(official, floor) if floor else None
    ref_price = getattr(facts, "ref_price", None) or floor
    ref = pct_of(official, ref_price) if ref_price else None
    if ref is None:
        ref = low
    high = None
    high_count = 0
    for price, count in (getattr(facts, "clean_book", None) or ()):
        if not price or not count:
            continue
        pct = pct_of(official, price)
        if pct is None:
            continue
        if high is None or pct < high:
            high = pct
            high_count = int(count)
    if high is None:
        high = low
        high_count = int(getattr(facts, "floor_units", 0) or 0) if low is not None else 0
    try:
        low_count = int(getattr(facts, "floor_units", 0) or 0) if low is not None else 0
        ref_count = int(getattr(facts, "ref_units", 0) or 0) if ref is not None else 0
    except (TypeError, ValueError):
        low_count = ref_count = 0
    return {"low": low, "ref": ref, "high": high,
            "low_count": low_count, "ref_count": ref_count,
            "high_count": high_count}


def anchor_pct(target: str, action: str, unit: str,
               ref_pct: Optional[float], floor_pct: Optional[float],
               ladder: Sequence[float] = (),
               lo: Optional[float] = None, hi: Optional[float] = None) -> Optional[float]:
    """组合算出来的落点（折扣 %）。

    `ladder` = 市场里**真实存在**的价位（折扣 %，升序 = 从贵到便宜）。
    `lo` / `hi` = 这个模型允许的折扣区间（最高折扣 / 最低折扣），只在书里没有真实档时兜底。

    目标先选一个 base，再按策略/幅度挪一格：

        最高 high = 最贵的真实档（没有就用 lo，即"你允许的最贵价"）
        主力 ref  = 主力档（没有就用最便宜档 / lo）
        最低 low  = 最便宜的真实档（没有就用 hi，即"你允许的最便宜价"）
        抬价 raise = base 更贵（折扣更小）
        压价 cut   = base 更便宜（折扣更大）
        幅度 0.1pp = 固定 0.1pp；幅度 相邻档 = 相邻的真实档位（没有相邻档、或最近的档
                    隔着超过 TIER_MAX_GAP_PP(5pp) 时，退回 0.1pp）
    """
    steps = sorted({round(float(p), 1) for p in (ladder or ()) if p is not None})
    if target == "high":
        if steps:
            base = steps[0]
        elif ref_pct is not None:
            base = float(ref_pct) - 0.3      # 没有真实档：比主力贵 0.3pp 兜底
        else:
            base = float(lo) if lo is not None else floor_pct
    elif target == "low":
        if steps:
            base = steps[-1]
        elif floor_pct is not None:
            base = float(floor_pct)
        else:
            base = float(hi) if hi is not None else ref_pct
    else:
        base = ref_pct if ref_pct is not None else floor_pct
        if base is None:
            base = float(lo) if lo is not None else None
    if base is None:
        return None

    if action == "match":
        return round(float(base), 1)

    cheaper = [p for p in steps if p > base + 1e-9]      # 折扣更大 = 价格更便宜
    dearer = [p for p in steps if p < base - 1e-9]       # 折扣更小 = 价格更贵
    if unit == "tier":
        # 只认"相邻"的真实档：最近的档位离得太远（> TIER_MAX_GAP_PP）说明那是
        # 市场的另一簇，不是这一档的邻居 —— 退回 0.1pp，别一次跳几十 pp。
        if action == "cut" and cheaper and (cheaper[0] - base) <= TIER_MAX_GAP_PP:
            return round(cheaper[0], 1)
        if action == "raise" and dearer and (base - dearer[-1]) <= TIER_MAX_GAP_PP:
            return round(dearer[-1], 1)
    delta = STEP_PCT if action == "cut" else -STEP_PCT
    return round(float(base) + delta, 1)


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
    floor_units: Optional[int] = None
    second: Optional[float] = None
    depth: int = 0
    sellers: Optional[int] = None
    market_min: Optional[float] = None
    target_pct_off: Optional[float] = None
    target_price: Optional[float] = None
    anchor_pct_off: Optional[float] = None   # 这个档位的落点（折扣 %）
    strategy: str = ""                       # 这一行用的是哪个档位
    delta_pp: Optional[float] = None
    capped: bool = False
    # 这个目标是被**你设的折扣范围**改过的（夹到边界 / 从区间外收进来）。
    # `capped` 只表示"被最高折扣挡住"，这个标记更宽：它告诉安全层"落点是人的配置，
    # 不是代码算错"，所以「价格异常」不该拦它（见 safety.screen）。
    range_clamped: bool = False
    model_enabled: bool = True
    reason_text: str = ""     # 决策原因的中文整句（Web 只显示这个）
    note: str = ""

    @property
    def will_write(self) -> bool:
        return self.action == SET and self.target_pct_off is not None


# ---------------------------------------------------------------------------
# 主函数：一条决策链（模块开头那张表的 1~6），顺序不能改
# ---------------------------------------------------------------------------
def decide(facts, est, p: dict) -> Decision:
    """一个模型的定价决策：纯函数，无 IO。

    facts = sensing.ModelFacts（这一轮从平台读到的价，以及**扣掉我之后**的对手簿）
    est   = estimate.ModelEstimate（跨轮统计量，可能为 None；只用于说明文字）
    p     = 这个模型生效的参数（含「目标 × 策略 × 幅度」组合）

    优先级（用户定死）：**手动 > 范围 > 策略**。
    手动价在有效期内覆盖一切；范围（最低/最高折扣、绝对底价）夹住策略算出来的落点；
    策略只负责"该往哪个真实档位对齐"，不负责绕过护栏。
    """
    # ---- 1) 缺官方价 -----------------------------------------------------
    official = float(facts.official or 0.0)
    if official <= 0:
        return _skip(Decision(model=facts.model), Reason.SKIP_NO_OFFICIAL_PRICE)

    bounds = _bounds(facts, p)
    target, action, unit = combo_of(p)
    label = strategy_label(p)
    note_head = _market_note(facts, est)

    base = Decision(
        model=facts.model, official=official, strategy=label,
        depth=int(facts.depth_below or 0),
        my_pct_off=facts.my_pct, my_price=facts.my_price, floor=facts.floor,
        second=facts.second, floor_units=facts.floor_units,
        sellers=facts.sellers, market_min=facts.market_min,
    )

    # ---- 2) 没上架 -------------------------------------------------------
    if facts.not_priced or facts.my_price is None:
        return _skip(base, Reason.SKIP_NOT_LISTED,
                     "这个模型我还没定价（ask=0）；不主动上架，等你手动设一次")

    my_pct = float(facts.my_pct) if facts.my_pct is not None else None
    floor = facts.floor

    # ---- 3) 恶意砸价：整本簿都低于绝对砸价线 -------------------------------
    # 判据在 market.legit()（唯一实现）。整本簿不可信时先说"不跟"，不能说"没对手" ——
    # 那是把"有人砸价"说成了"没人卖"。只砸掉一两档的情况在 view 里已经剔掉了。
    if facts.floor is None and facts.market_flag == "dump":
        return _hold(base, Reason.HOLD_SUSPICIOUS_FLOOR,
                     facts.market_note or "整本簿低于恶意砸价线：不跟")

    # ---- 4) 没有别的卖家：设到最低折扣（允许的最贵一端，min_pct_off） --------
    # 对手簿空了不再"先不动"：直接收进 [最低折扣, 最高折扣/绝对底价] 的最贵一端。
    # 手动价仍然最高优先（手动 > 范围 > 策略）：有手动锁就保持手动价不动。
    who = f"「{label}」"
    locked = bool(getattr(facts, "manual_active", False))
    if not locked and facts.manual_until:
        locked = float(facts.manual_until) > time.time()
    if floor is None:
        note0 = _join(note_head, facts.market_note)
        if locked:
            return _hold(base, Reason.HOLD_MANUAL,
                         _join(note0, f"{who} 的手动价到期/解锁后才会重新按策略对齐"),
                         text=_manual_hold_text(facts, my_pct))
        want = round(float(bounds.lo), 1)
        return _emit(base, want, bounds, Reason.SET_LOWEST, note0,
                     up=False, capped=False,
                     text=(f"没有别的卖家：按最低折扣挂到 {fmt(want, 1)}%"
                           f"（最低折扣 {fmt(bounds.lo, 1)}%）"))

    # 市场主力档（跳过零星小档）；没有主力档时才退回最便宜那一档。
    # 为什么要这样：实测 cbcn/deepseek-v4-pro 上只有 3 个散户跟我同价，而市场主力在
    # 94.3%（178 家）/93.5%（1180 家）。拿"最便宜那一档"当参照，会被这几个散户牵着
    # 鼻子走，把自己钉在一个只有市场价 43% 的位置上（白送上倍利润）。
    mp = market_pcts(facts)
    ref_pct = mp["ref"]
    floor_pct = mp["low"]

    # ---- 4) 恶意砸价 / 僵尸挂单（只解释，不另开门）-------------------------
    note_head = _join(note_head, facts.market_note)

    # 锚点一次算好并挂到 base 上：后面任何一条早退分支（手动锁）界面上都能看到
    # "这个组合本来该落在哪一格"。
    anchor = anchor_pct(target, action, unit, ref_pct, floor_pct,
                        _ladder(facts), bounds.lo, bounds.hi)
    base = replace(base, anchor_pct_off=anchor)

    # ---- 5) 手动价：有效期内覆盖一切（手动 > 范围 > 策略）-------------------
    # 手动价是用户亲手定的，连折扣范围都不夹它（否则"手动"就不算最高优先级）；
    # 它只按自己的有效期结束：倒计时 / 到某个时刻 / 永久，或者用户点「解锁」。
    if locked:
        return _hold(base, Reason.HOLD_MANUAL,
                     _join(note_head, f"{who} 的手动价到期/解锁后才会重新按策略对齐"),
                     text=_manual_hold_text(facts, my_pct))

    # ---- 6) 策略锚点：把挂价对齐到"目标 × 策略 × 幅度"该在的那一格 ---------
    if anchor is None:
        return _hold(base, Reason.HOLD_NO_COMPETITION, note_head,
                     "读不到市场主力档（簿是空的）：先不动")

    if my_pct is None:
        # 平台给了挂单价却没给 pctOff（极少数行）：直接挂到锚点，不猜方向
        return _emit(base, anchor, bounds, Reason.MATCH, note_head,
                     up=(action != "raise"),
                     text=f"{who}：直接挂到 {fmt(anchor, 1)}%")

    drift = round(float(anchor) - my_pct, 1)
    if abs(drift) < 0.05:
        # 已经在锚点上 —— 但**护栏可能刚被收紧**（用户把最高折扣调小了、或绝对底价改了），
        # 这时现在的价本身是违规的。锚点等于我的价不等于护栏可以失效。
        raising = my_pct > bounds.hi + 1e-9
        fixed = finalize_pct(my_pct, bounds.lo, bounds.hi, up=not raising)
        if abs(fixed - my_pct) > 1e-9:
            cut = fixed > my_pct
            why = ("超出最高折扣" if raising else "超出平台允许的最贵价")
            line = (f"{who} 就是 {fmt(my_pct, 1)}%，"
                    f"但它是违规价（{why}：允许 {fmt(bounds.lo, 1)}% ~ "
                    f"{fmt(bounds.hi, 1)}%）：先收进区间 -> {fmt(fixed, 1)}%")
            return _emit(base, fixed, bounds,
                         Reason.UNDERCUT if cut else Reason.RAISE_MARKET,
                         note_head, up=cut, capped=True, text=line)
        return _hold(
            base, Reason.HOLD_AT_TARGET, note_head,
            f"{who}：已经停在 {fmt(my_pct, 1)}%（主力档 {fmt(ref_pct, 1)}%），不动",
            text=f"{who} 已对齐：{fmt(my_pct, 1)}% 就是锚点"
                 f"（主力 {fmt(ref_pct, 1)}%）")

    cut = drift > 0                        # 锚点比现在更便宜 -> 压价
    # 真正落点（可能被最高折扣 / 绝对底价 / 平台最贵价夹住）。
    # **方向按落点判，不按锚点判** —— 夹回来之后实际是在抬价，就不能还说自己在压价。
    want = finalize_pct(anchor, bounds.lo, bounds.hi, up=cut)
    actual_cut = want > float(my_pct) + 1e-9

    if actual_cut:
        # 「同价」落到更便宜的位置（比如目标=最便宜档）也只是一次对齐，不算发起价格战
        reason = Reason.MATCH if action == "match" else Reason.UNDERCUT
    else:
        reason = Reason.RAISE_MARKET
    verb = "让" if actual_cut else "抬"
    clamped = abs(want - anchor) > 1e-9
    head = f"{who}：锚点 {fmt(anchor, 1)}%"
    tail = (f"（被折扣范围夹到 {fmt(want, 1)}%）" if clamped
            else f"（主力档 {fmt(ref_pct, 1)}%）")
    note = _join(note_head, f"{who}（锚点 {fmt(anchor, 1)}%）")
    return _emit(base, want, bounds, reason, note,
                 up=actual_cut, capped=clamped,
                 text=f"{head}，从 {fmt(my_pct, 1)}% {verb}到 {fmt(want, 1)}%{tail}")


def _manual_hold_text(facts, my_pct: Optional[float]) -> str:
    """手动锁的说明句（没对手分支与第 5 道门共用同一份文案）。"""
    if getattr(facts, "manual_permanent", False):
        return f"手动价 {fmt(my_pct, 1)}%，永久锁定（点「解锁」才恢复策略）"
    left = max(0.0, float(facts.manual_until or 0.0) - time.time())
    mins = max(1, int(math.ceil(left / 60.0)))
    return f"手动价 {fmt(my_pct, 1)}%，锁定 {mins} 分钟内不覆盖"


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


# ---------------------------------------------------------------------------
# 边界 / 输出
# ---------------------------------------------------------------------------
def _bounds(facts, p: dict) -> Bounds:
    """pctOff 的可行区间 —— 定义在 bounds 模块（决策与手动改价共用同一份）。"""
    return bounds_mod.bounds(facts.official,
                             max_pct_off=p.get("max_pct_off"),
                             max_ask_price=facts.max_ask_price,
                             min_price_pct_of_official=p.get("min_price_pct_of_official"),
                             min_pct_off=p.get("min_pct_off"))


def _ladder(facts) -> tuple:
    """对手簿里**真实存在**的价位（折扣 %，升序）。

    档位"就近取一个档位"就落在这上面（`anchor_pct`）。用的是 `clean_book`
    （已经剔掉恶意竞价/僵尸挂单），否则档位会落到一条没人真在卖的僵尸价上。

    ⚠ **不按用户的折扣范围过滤**（2026-12-15 线上教训）：范围是护栏（最后夹住落点），
    不是"把范围外的市场档位从市场里删掉"。以前在选基准档前就把范围外的档过滤掉：
    市场最便宜档 90%、用户最高折扣 89.9% 时，90% 那档被删掉 → "最便宜档"落到下一档
    85.1% -> 压价兜底 85.2%，把价**抬高**到 85.2%（用户要的是夹在 89.9%）。
    现在先按真实市场算锚点（最便宜档 90% -> 压价 90.1%），再由 bounds 夹到 89.9%。
    """
    out = []
    for price, count in facts.clean_book or ():
        if not price or not count:
            continue
        pct = pct_of(facts.official, price)
        if pct is None:
            continue
        out.append(round(float(pct), 1))
    return tuple(sorted(set(out)))


def _emit(base: Decision, target_pct: float, bounds: Bounds,
          reason: Reason, note: str, up: bool = True,
          capped: Optional[bool] = None, text: str = "") -> Decision:
    """把"想去哪"变成合法、落 0.1 网格、且在边界内的目标价。

    up=True 时吸附到"更便宜"那一格（压价），False 时吸附到"更贵"那一格（抬价）——
    锚点可能是从真实价格算出来的非整数折扣，吸附方向不能搞反。
    """
    want = finalize_pct(target_pct, bounds.lo, bounds.hi, up=up)
    official = float(base.official or 0.0)
    my_pct = base.my_pct_off
    if capped is None:
        capped = abs(want - round(float(target_pct), 1)) > 1e-9
    # 夹住的是哪一端：hi（最高折扣 / 绝对底价）才叫「封顶」；
    # lo（最低折扣 / 平台允许的最贵价）是**另一端**，文案不能说成"最高折扣"
    # （2026-12-01 用户把范围设成 90~99、市场在 83.3：价格被 lo 钉在 90，
    #   旧文案却说"已经到最高折扣 99%，再让就得先放宽它" —— 完全指错了旋钮）。
    at_lo = (abs(want - float(bounds.lo)) < 1e-9
             and abs(float(bounds.lo) - float(bounds.hi)) > 1e-9)
    if my_pct is not None and abs(want - float(my_pct)) < 1e-9:
        # 想去的落点就是现在这个价：这是"已经到了"，不是"价格合适"那句糊话。
        # 夹住的是哪一端必须先判清楚：`at_lo`（最低折扣 / 平台允许的最贵价）和
        # `capped`（最高折扣 / 绝对底价）是两个**不同**的旋钮，指错了用户就去调错地方。
        # （2026-12-02 用户把范围设成 90~95、市场在 83.8：价被 lo=90 钉住，
        #   文案却说"已经到最高折扣 95%" —— 用户的原话是"到底什么东西"。）
        if at_lo:
            text_, why_ = (f"已经是你允许的最贵价（最低折扣 {fmt(bounds.lo, 1)}%）："
                           f"想更贵就得先把它调低",
                           f"（已经在 {fmt(my_pct, 1)}%，这一档没有可动的空间"
                           f"：最低折扣 {fmt(bounds.lo, 1)}%）")
        elif capped:
            text_, why_ = (f"已经到最高折扣 {fmt(bounds.hi, 1)}%，再让就得先放宽它",
                           f"（已经在 {fmt(my_pct, 1)}%，这一档没有可动的空间"
                           f"：最高折扣 {fmt(bounds.hi, 1)}%）")
        else:
            text_, why_ = (f"已经在这个价上了（{fmt(my_pct, 1)}%），不用动", "")
        return replace(_hold(base, Reason.HOLD_AT_CEILING if at_lo else
                             (Reason.HOLD_AT_THRESHOLD if capped else Reason.HOLD_AT_TARGET),
                             note, why_, text=text_),
                       capped=(capped and not at_lo),
                       range_clamped=capped or at_lo or base.range_clamped)
    price = price_of(official, want)
    # delta = 我的折扣 − 目标折扣：抬价（折扣变小）是正数，压价是负数。界面按这个上色。
    delta = None if my_pct is None else round(my_pct - want, 2)
    # 顶到 lo 那一端不是「封顶」（那是最低折扣 / 平台允许的最贵价）。
    capped = bool(capped) and not at_lo
    return replace(base, action=SET, reason=reason, target_pct_off=want,
                   target_price=price, delta_pp=delta, capped=capped,
                   range_clamped=capped or at_lo or base.range_clamped,
                   reason_text=text or text_for(reason), note=note)


# ---------------------------------------------------------------------------
# 说明文字
# ---------------------------------------------------------------------------
def _pct_of_price(official: float, price: float) -> Optional[float]:
    return pct_of(official, price)


def _market_note(facts, est=None) -> str:
    """给用户看的"依据"：市场主力档在哪、有几家、对手一共几家。"""
    parts: List[str] = []
    ref_pct = _pct_of_price(facts.official, facts.ref_price) if facts.ref_price else None
    if ref_pct is not None:
        parts.append(f"主力档 {fmt(ref_pct, 1)}%（{int(facts.ref_units or 0)} 家）")
    if facts.sellers:
        parts.append(f"对手共 {int(facts.sellers)} 家")
    return "｜".join(parts)


def _join(*parts) -> str:
    return "；".join([p for p in parts if p])
