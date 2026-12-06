# -*- coding: utf-8 -*-
"""控制层：给定「事实」+「在线估计」，输出这一轮该干什么。

这是整个系统唯一会动钱的地方，所以规则写死、顺序写死、纯函数、无 IO。

## 一条决策链，顺序不能改（完整状态表见 docs/core-logic.md）

    1  没官方价     算不出折扣                              -> skip
    2  没上架       ask=0（我没定价）                        -> skip，永不主动上架
    3  没对手       对手簿里一个别的卖家都没有                -> 不动
    4  防砸价       整本簿低于砸价线（或主力价离谱）          -> 不跟
    5  手动锁       用户刚手动定了价                          -> 不动（锁定期内不覆盖）
    6  档位锚点     把挂价对齐到「市场真实价位里的那一档」     -> 改价 or 已对齐不动

## 为什么是这个顺序

**先护栏，后赚钱**：前 5 条都是"这一轮不该动价"的理由（不参与 / 没对手 / 危险 /
用户锁定），它们必须在"对齐档位"之前 —— 否则一次砸价就能把价格推到一个错误的位置。

## 价格只有一个意图来源：用户选的档位

卖法五档（惜售 / 稳价 / 抢单 / 压价 / 清仓）是唯一的定价意图。系统的职责是
"把挂价对齐到这个档位该在的那一格"，不再自己发明"该不该让价"。

## 档位落在市场真实存在的价位上（6.3.0）

锚点不再硬造 `主力 ± 0.1/0.3pp` 的孤立价，而是**就近取一个真实档位**
（`anchor_pct(..., ladder)`，ladder = 对手簿里剔掉僵尸单之后的真实价位，
并已按用户的「折扣范围」过滤）：

    稳价 = 主力价那一档         惜售 = 比主力贵的第一个真实档
    抢单 = 比主力便宜的第一个    压价 = 比主力便宜的第二个
    清仓 = 范围里最便宜的那一档 + 一格

书里没有可贴的邻居档（单档市场）时，才退回原来的 ±0.1/0.3pp 兜底。

## 锚点只能来自别人的价位

`facts.ref_price` 已经是**扣掉我之后**的主力价（`sensing` 用 `market.minus_me`
把我的 k 家从簿里扣掉了）。所以：

- 我的价**永远不会**因为"我自己这一档家数多"而变成市场主力价 —— 这是整个策略的地基。
- 如果扣完之后市场主力价**仍然**等于我的价，那说明**别人也在我这个价上**（不是我自己），
  "市场主力价就在我这里"是事实而不是自指。这时：稳价档 = 已对齐；抢单/压价/清仓
  想再往下让会被「不领跌」挡下；惜售档可以往上抬一格。

## 不领跌

如果对手簿的最低价**就在我这个价上**，说明我已经是最低价档 —— 再往下让
就是领着整市场往下滑。边际成本≈0，体量不对称（大体量卖家每让 0.1pp 亏得比对手多），
跟着小体量对手降价是把利润白送。所以：**只跟跌，不领跌**。

## 成熟方法出处

    - 主导厂商模型 / 价格领导：产业组织标准模型（Tirole, The Theory of Industrial
      Organization, 1988, ch.5）
    - 算法定价的默契高价与"以牙还牙"式惩罚：Calvano, Calzolari, Denicolò & Pastorello,
      "Artificial Intelligence, Algorithmic Pricing and Collusion", AER 110(10), 2020；
      Axelrod, The Evolution of Cooperation, 1984
    - 稳健的市场主力价（剔除砸价/僵尸挂单）：Huber 1964；Rousseeuw & Croux 1993（MAD）
    - 变化率限幅 / 滞回（防震荡）：控制理论常识 + MPC 综述 Mayne et al. 2000
"""
from __future__ import annotations

import math
import time
from dataclasses import dataclass, replace
from enum import Enum
from typing import List, Optional, Sequence, Tuple

from . import bounds as bounds_mod
from .bounds import Bounds
from .price import finalize_pct, fmt, pct_of, price_of

TICK = 0.1                       # 平台价格网格（百分点）
LEAD_TOLERANCE = 0.05            # 半格：市场最低价落在这个范围里就算"就在我这个价上"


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
    HOLD_LEADING = "hold_leading"      # 市场就在我这个价上：再让就是领跌
    # 主动动作
    RAISE_MARKET = "raise_market"                     # 比档位锚点便宜 -> 抬上去
    UNDERCUT = "undercut"
    MATCH = "match"
    # 不动
    HOLD_AT_TARGET = "hold_at_target"       # 已经停在档位锚点上（这就是你要的卖法）
    HOLD_MANUAL = "hold_manual"             # 这个价是用户手动定的，锁定期内不覆盖
    HOLD_NO_CHANGE = "hold_no_change"       # 兜底：不需要动（不再用于"已对齐"）
    HOLD_AT_THRESHOLD = "hold_at_threshold"
    HOLD_COOLDOWN = "hold_cooldown"
    # 安全层熔断：三种情况分开，用户一看就懂
    HOLD_HALTED = "hold_halted"        # 连续同方向改价太多次 -> 熔断休息
    HOLD_BUDGET = "hold_budget"        # 今天的让价额度用完了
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
    Reason.HOLD_LEADING: "市场最低价就在我这个价上：再往下让就是领跌，先不动",
    # 主动动作
    Reason.RAISE_MARKET: "按档位抬价，对齐到锚点",
    Reason.UNDERCUT: "按档位让价，对齐到锚点",
    Reason.MATCH: "对齐到市场主力价",
    # 不动
    Reason.HOLD_AT_TARGET: "已经停在这个档位的锚点上，不用动",
    Reason.HOLD_MANUAL: "这个价是你手动定的：锁定期内引擎不覆盖",
    Reason.HOLD_NO_CHANGE: "不需要动",
    Reason.HOLD_AT_THRESHOLD: "已经到最高折扣，不能再让",
    Reason.HOLD_COOLDOWN: "刚改过价，冷却完再下发",
    Reason.HOLD_WRITE_REJECTED: "平台没接受上一次的价（回读对不上）：先停一会儿不重复下发",
    # 安全层熔断
    Reason.HOLD_HALTED: "系统自己熔断了：连续多轮往同一个方向改价，休息一下",
    # 下面两条**不是熔断**（没有需要"解除"的东西，下一轮/明天自己重判）：
    # 界面上的「解除熔断」只对 HOLD_HALTED 有效，文案不能把它们叫成熔断。
    Reason.HOLD_BUDGET: "今天的让价额度用完了（不是账号额度）：这一轮不再往便宜里走，明天自动恢复",
    Reason.HOLD_ABSURD: "算出来的价格不合理（像是算错了），这一轮已拒绝，下一轮重算",
    # 数据新鲜度
    Reason.HOLD_STALE_DATA: "这一轮读到的数据已经旧了（算得太慢），先不改价：下一轮重新读一遍再决定",
}


# 每个原因码归一类（界面靠它上色、决定给什么操作，不再按原因码字面量分支）
REASON_KIND = {
    # 改了价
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
    # 其余：没参与 / 不需要动
    Reason.SKIP_NOT_LISTED: "info",
    Reason.SKIP_NO_OFFICIAL_PRICE: "info",
    Reason.HOLD_NO_COMPETITION: "info",
    Reason.HOLD_LEADING: "info",
    Reason.HOLD_AT_TARGET: "info",
    Reason.HOLD_MANUAL: "info",
    Reason.HOLD_NO_CHANGE: "info",
    Reason.HOLD_COOLDOWN: "info",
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
    Reason.HOLD_AT_TARGET: "已对齐",          # 这就是你要的卖法，不动
    Reason.HOLD_MANUAL: "手动锁",             # 你定的价，锁定期内不覆盖
    Reason.HOLD_LEADING: "不领跌",            # 市场就在我这个价上，再让就是领跌
    Reason.HOLD_COOLDOWN: "冷却",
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
    Reason.HOLD_LEADING: "不领跌",
    Reason.HOLD_AT_TARGET: "已对齐",
    Reason.HOLD_AT_THRESHOLD: "封顶",
    Reason.HOLD_COOLDOWN: "冷却",
    Reason.HOLD_HALTED: "熔断",
    Reason.HOLD_BUDGET: "今日不再让",
    Reason.HOLD_ABSURD: "价格异常",
    Reason.HOLD_STALE_DATA: "数据过期",
    Reason.HOLD_WRITE_REJECTED: "改价未生效",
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
# 锚点 = 我的挂价相对**市场主力价**落在哪一格（清仓档相对**全场最低合法价**）。
# 差一格就是 0.1pp，深折扣下 0.1pp 也是几个点的价格，所以档位之间的差别一点都不小。
STRATEGY_LABEL = {
    "shy": "惜售",
    "steady": "稳价",
    "fast": "抢单",
    "push": "压价",
    "clear": "清仓",
}
# 相对市场主力价的 pp 偏移：正数 = 比主力便宜，负数 = 比主力贵。
# ⚠ 这是**兜底**：正常情况下档位落在"簿里真实存在的价位"上（见 anchor_pct 的 ladder）。
# 只有书里没有可落的邻居档（单档市场 / 邻居都在折扣范围外）时才退回这几个小偏移。
# ⚠ 正偏移（抢单/压价/清仓）只在"市场最低价已经比我便宜"时才落地 —— 否则会被
# `hold_leading`（不领跌）挡下。档位决定"跟到多深"，不决定"要不要带头降"。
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


def anchor_pct(mode: str, ref_pct: Optional[float], floor_pct: Optional[float],
               ladder: Sequence[float] = ()) -> Optional[float]:
    """这个档位的落点（折扣 %）。

    `ladder` = 市场里**真实存在**的价位（折扣 %，升序 = 从贵到便宜，已按折扣范围过滤）。
    档位就落在这些价位上，"就近取一个挡位"：

        稳价  主力价那一档
        惜售  比主力贵一点的第一个真实档（没有就退回 主力 − 0.3）
        抢单  比主力便宜的第一个真实档（没有就退回 主力 + 0.1）
        压价  比主力便宜的第二个真实档（不够就第一个 / 主力 + 0.3）
        清仓  折扣范围里最便宜的那一档（没有就退回 全场最低 + 0.1）

    为什么不再只用固定偏移（2026-12-01 用户要求）：市场和市场之间的档距差很多，
    固定 ±0.1/0.3pp 会让我们孤零零站在两个真实档中间，既不跟别人同档、也不见得便宜。
    现在优先贴着真实档位站；没有真实档位可贴时才用偏移兜底。
    """
    ref = ref_pct if ref_pct is not None else floor_pct
    if ref is None:
        return None
    steps = sorted({round(float(p), 1) for p in (ladder or ()) if p is not None})
    cheaper = [p for p in steps if p > ref + 1e-9]      # 折扣更大 = 价格更便宜
    dearer = [p for p in steps if p < ref - 1e-9]       # 折扣更小 = 价格更贵
    if mode == "clear":
        if steps:
            return round(steps[-1] + 0.1, 1)            # 压过范围里最便宜的真实档一格
        base = floor_pct if floor_pct is not None else ref
        return round(float(base) + 0.1, 1)
    if mode == "shy":
        if dearer:
            return round(dearer[-1], 1)                 # 离主力最近的那个更贵的档
    elif mode == "fast":
        if cheaper:
            return round(cheaper[0], 1)
    elif mode == "push":
        if len(cheaper) >= 2:
            return round(cheaper[1], 1)
        if cheaper:
            return round(cheaper[0], 1)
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
    ai_pct_off: Optional[float] = None   # 大模型给的目标折扣（None = 没用 AI）
    ai_note: str = ""                    # 大模型给的一句话理由

    @property
    def will_write(self) -> bool:
        return self.action == SET and self.target_pct_off is not None


# ---------------------------------------------------------------------------
# 主函数：一条决策链（模块开头那张表的 1~6），顺序不能改
# ---------------------------------------------------------------------------
def decide(facts, est, p: dict, ai: Optional[Tuple[float, str]] = None) -> Decision:
    """一个模型的定价决策：纯函数，无 IO。

    facts = sensing.ModelFacts（这一轮从平台读到的价，以及**扣掉我之后**的对手簿）
    est   = estimate.ModelEstimate（跨轮统计量，可能为 None；只用于说明文字）
    p     = 这个模型生效的参数（含卖法档位 strategy）
    ai    = 大模型给的目标折扣 (pctOff, 一句话理由)；None = 这次不用 AI

    AI 只替换**锚点**（档位算出来的落点），六道门和所有护栏照旧：
    手动锁 / 没对手 / 防砸价 / 折扣范围 / 绝对底价 / 不领跌 一条都不让。
    """
    # ---- 1) 缺官方价 -----------------------------------------------------
    official = float(facts.official or 0.0)
    if official <= 0:
        return _skip(Decision(model=facts.model), Reason.SKIP_NO_OFFICIAL_PRICE)

    bounds = _bounds(facts, p)
    mode = strategy_of(p)
    label = STRATEGY_LABEL[mode]
    note_head = _market_note(facts, est)

    base = Decision(
        model=facts.model, official=official, strategy=mode, depth=int(facts.depth_below or 0),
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

    # ---- 4) 没有别的卖家 -------------------------------------------------
    if floor is None:
        return _hold(base, Reason.HOLD_NO_COMPETITION,
                     _join(note_head, facts.market_note),
                     "这个模型没有别的卖家；不主动降价，也不乱涨价")

    # 市场主力价（跳过零星小档）；没有主力档时才退回最便宜那一档。
    # 为什么要这样：实测 cbcn/deepseek-v4-pro 上只有 3 个散户跟我同价，而市场主力在
    # 94.3%（178 家）/93.5%（1180 家）。拿"最便宜那一档"当参照，会被这几个散户牵着
    # 鼻子走，把自己钉在一个只有市场价 43% 的位置上（白送上倍利润）。
    ref = facts.ref_price or floor
    ref_pct = _pct_of_price(official, ref) or _pct_of_price(official, floor)
    floor_pct = _pct_of_price(official, floor)

    # ---- 4) 恶意砸价 / 僵尸挂单（只解释，不另开门）-------------------------
    # 判据在 market.legit()（唯一实现）：整本簿都低于绝对砸价线 -> 不跟（上面第 3 道）；
    # 只有最便宜那档是僵尸 -> 已经剔掉、改用下一档，这里只补一句说明。
    note_head = _join(note_head, facts.market_note)

    # 锚点一次算好并挂到 base 上：后面任何一条早退分支（手动锁）界面上都能看到
    # "这个档位本来该落在哪一格"。
    anchor = anchor_pct(mode, ref_pct, floor_pct, _ladder(facts, bounds))
    ai_note = ""
    ai_pct: Optional[float] = None
    ai_clamped = False
    if ai is not None:
        # 大模型给的价只当"锚点"用：先按 0.1 格吸附、收进折扣范围，
        # 剩下的（不领跌 / 熔断 / 冷却 / 绝对底价）全走原来的门。
        try:
            want = float(ai[0])
        except (TypeError, ValueError, IndexError):
            want = None
        if want is not None and math.isfinite(want):
            ai_pct = finalize_pct(want, bounds.lo, bounds.hi,
                                  up=(my_pct is None or want > float(my_pct)))
            # 大模型想出的价在你设的折扣范围之外 -> 真正的落点是你自己的配置，
            # 不是"算错了"。安全层靠这个标记把「价格异常」让开（2026-12-01 用户报：
            # 范围设成 90~99、市场在 83.3，AI 要 92，落点 92，比最低价深 9pp）。
            ai_clamped = (want < bounds.lo - 1e-9 or want > bounds.hi + 1e-9)
            ai_note = str(ai[1] or "")[:40] if len(ai) > 1 else ""
            anchor = ai_pct
    base = replace(base, anchor_pct_off=anchor, ai_pct_off=ai_pct, ai_note=ai_note,
                   range_clamped=ai_clamped)

    # 这一行的锚点是谁给的：AI 给了目标就是 AI，否则才是卖法档位。
    # 原因文案必须跟着它走 —— 否则界面上会出现「「稳价」档已对齐（AI：有成交）」
    # 这种自相矛盾的话（用户 2026-12-01 报："到底谁的决策说了算，乱七八糟的"）。
    who = f"AI 目标 {fmt(anchor, 1)}%" if ai_pct is not None else f"「{label}」档"

    # ---- 5) 手动锁：你亲手定的价，锁定期内不覆盖 -------------------------
    # 手动改一次价，说明你有判断（或者想试一下）；下一轮立刻被档位覆盖掉，
    # 是最让人火大的一种"自动化"。锁定期过了自动回到档位，换档位立刻解锁。
    lock_left = 0.0 if not facts.manual_until else float(facts.manual_until) - time.time()
    if lock_left > 0:
        mins = max(1, int(math.ceil(lock_left / 60.0)))
        return _hold(base, Reason.HOLD_MANUAL,
                     _join(note_head, f"{who}，解锁后才会往它对齐（换档位会立刻解锁）"),
                     text=f"手动价 {fmt(my_pct, 1)}%，锁定 {mins} 分钟内不覆盖")

    # ---- 6) 档位锚点：把挂价对齐到"这一档该在的那一格" --------------------
    # 这是整个定价策略唯一的"意图"来源：用户选一个档位，锚点就定了，剩下的全是护栏
    # （最高折扣 / 绝对底价 / 防砸价 / 熔断 / 冷却 / 不领跌）。
    if anchor is None:
        return _hold(base, Reason.HOLD_NO_COMPETITION, note_head,
                     "读不到市场主力价（簿是空的）：先不动")

    if my_pct is None:
        # 平台给了挂单价却没给 pctOff（极少数行）：直接挂到锚点，不猜方向
        return _emit(base, anchor, bounds, Reason.MATCH, note_head,
                     up=(mode != "shy"),
                     text=f"{who}：直接挂到 {fmt(anchor, 1)}%")

    drift = round(float(anchor) - my_pct, 1)
    if abs(drift) < 0.05:
        # 已经在锚点上 —— 但**护栏可能刚被收紧**（用户把最高折扣调小了、或绝对底价改了），
        # 这时现在的价本身是违规的。以前这里直接 hold：于是一收紧最高折扣，价格一动不动
        # 直到市场变了才突然跳一格 —— 用户看到的就是"最高折扣设了没用、取消也没用"
        # （2026-11-30 报的）。锚点等于我的价不等于护栏可以失效。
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
        if ai_pct is not None:
            text = (f"{who} 已经挂上了：停在 {fmt(my_pct, 1)}%，不动"
                    f"（主力价（系统估）{fmt(ref_pct, 1)}%）")
        else:
            text = f"「{label}」档已对齐：{fmt(my_pct, 1)}% 就是锚点（主力 {fmt(ref_pct, 1)}%）"
        return _hold(
            base, Reason.HOLD_AT_TARGET, note_head,
            f"{who}：已经停在 {fmt(my_pct, 1)}%（主力价 {fmt(ref_pct, 1)}%），不动",
            text=text)

    cut = drift > 0                        # 锚点比现在更便宜 -> 让价
    # 真正落点（可能被最高折扣 / 绝对底价 / 平台最贵价夹住）。
    # **方向按落点判，不按锚点判** —— 夹回来之后实际是在抬价，就不能还说自己在让价。
    want = finalize_pct(anchor, bounds.lo, bounds.hi, up=cut)
    actual_cut = want > float(my_pct) + 1e-9

    # 不领跌：对手簿的最低价就在我现在的价上 —— 再往下让就是领着全市场往便宜里滑。
    # 让价只在"市场已经比我先动了"时跟。
    if actual_cut:
        rival_floor = facts.rival_floor_pct
        if rival_floor is None or float(rival_floor) <= my_pct + LEAD_TOLERANCE:
            head = (f"AI 想降到 {fmt(anchor, 1)}%" if ai_pct is not None
                    else f"「{label}」档的锚点是 {fmt(anchor, 1)}%")
            tail = (f"但市场最低价 {fmt(rival_floor, 1)}% 就在我这个价上"
                    if rival_floor is not None else "但簿里没有比我更便宜的对手")
            return _hold(base, Reason.HOLD_LEADING, _join(note_head, f"{head}，{tail}"),
                         text=f"{head}：不领跌，先不动")

    if actual_cut:
        # 稳价档的让价就是"跟到主力价本身"；抢单/压价/清仓才是真的比主力便宜
        reason = (Reason.MATCH if (mode == "steady" and abs(want - ref_pct) < 1e-9)
                  else Reason.UNDERCUT)
    else:
        reason = Reason.RAISE_MARKET
    verb = "让" if actual_cut else "抬"
    clamped = abs(want - anchor) > 1e-9
    if ai_pct is not None:
        # AI 接管时：文案的主角是 AI 的目标，主力价只作为参考数字出现。
        head = f"AI 目标 {fmt(anchor, 1)}%"
        tail = f"（被护栏夹到 {fmt(want, 1)}%）" if clamped else ""
        note = _join(note_head, f"{head}（主力价（系统估）{fmt(ref_pct, 1)}%）")
    else:
        head = f"「{label}」档：主力价 {fmt(ref_pct, 1)}%"
        tail = (f"（锚点 {fmt(anchor, 1)}%，被护栏夹到 {fmt(want, 1)}%）" if clamped
                else f"（锚点 {fmt(anchor, 1)}%）")
        note = _join(note_head, f"「{label}」档（锚点 {fmt(anchor, 1)}%）")
    return _emit(base, want, bounds, reason, note,
                 up=actual_cut, capped=clamped,
                 text=f"{head}，从 {fmt(my_pct, 1)}% {verb}到 {fmt(want, 1)}%{tail}")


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


def _ladder(facts, bounds: Bounds) -> tuple:
    """对手簿里**真实存在**的价位（折扣 %），只保留在折扣范围内的那些。

    档位"就近取一个挡位"就落在这上面（`anchor_pct`）。用的是 `clean_book`
    （已经剔掉恶意竞价/僵尸挂单），否则档位会落到一条没人真在卖的僵尸价上。
    """
    out = []
    for price, count in facts.clean_book or ():
        if not price or not count:
            continue
        pct = pct_of(facts.official, price)
        if pct is None or not bounds.fits(pct):
            continue
        out.append(round(float(pct), 1))
    return tuple(sorted(set(out)))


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
        return replace(_hold(base, Reason.HOLD_AT_THRESHOLD if (capped or at_lo)
                             else Reason.HOLD_AT_TARGET,
                             note, why_, text=text_),
                       capped=(capped and not at_lo),
                       range_clamped=capped or at_lo or base.range_clamped)
    price = price_of(official, want)
    # delta = 我的折扣 − 目标折扣：抬价（折扣变小）是正数，让价是负数。界面按这个上色。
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
    """给用户看的"依据"：市场主力价在哪、有几家、对手一共几家。"""
    parts: List[str] = []
    ref_pct = _pct_of_price(facts.official, facts.ref_price) if facts.ref_price else None
    if ref_pct is not None:
        parts.append(f"主力价 {fmt(ref_pct, 1)}%（{int(facts.ref_units or 0)} 家）")
    if facts.sellers:
        parts.append(f"对手共 {int(facts.sellers)} 家")
    return "｜".join(parts)


def _join(*parts) -> str:
    return "；".join([p for p in parts if p])
