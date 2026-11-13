# -*- coding: utf-8 -*-
"""感知层：把平台给的原始数据整理成"事实"。

这一层只做**读**和**算事实**，不做任何判断、不碰钱：

    ModelFacts   一个模型此刻的全部事实（供给、对手、市场、产能、我的成交）
    Supply       我到底挂出了几家（双向差分实测，全项目唯一可信的按模型供给口径）
    build()      平台行 -> ModelFacts

为什么单独成层：之前的 engine.build_context 把"读事实"和"做判断"揉在一起，
导致每加一条策略就要改好几处。现在判断全部在 control.py（纯函数），
这里只负责"把平台说的事情翻译成人话"。
"""
from __future__ import annotations

import math
import time
from dataclasses import dataclass, field
from typing import Optional, Tuple

from .ladder import build_ladder, parse_price_points
from .price import close_price, price_of

# ---- 供给实测的常数（不是用户参数，是物理事实）----------------------------
SWAP_MIN_AGE = 90             # 改价后至少等这么久再看簿（公开簿 40~60 秒才刷新）
SWAP_TTL = 8 * 60             # 一次改价的观测最多留这么久（超时视为作废）
SLOT_TTL = 45 * 60            # 实测值多久内算"新鲜"（超过只标记陈旧，继续用）
SLOT_MAX_TTL = 6 * 3600       # 超过这么久直接丢弃（额度会变）
SLOT_ZERO_STRIKES = 3         # k=0 与"簿没刷新"表现相同 -> 连续这么多次才敢认 0

# ---- 「市场主力价」的判据（内部常数，不是用户设置）------------------------
# 一个价位要算"有分量"，得同时满足：至少 THIN_MIN_UNITS 家，且不少于对手总数的 THIN_SHARE
# 低于这个量的档位视为零星挂单（跟价机器人、僵尸挂单），不作为定价参照。
THIN_MIN_UNITS = 3
THIN_SHARE = 0.01


def f(value) -> Optional[float]:
    if value in (None, ""):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def i(value) -> Optional[int]:
    if value in (None, ""):
        return None
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return None


def count_at(book, price) -> int:
    """撮合簿里某个价位有几家卖家（簿里没有这个价位 = 0 家）。"""
    if not price:
        return 0
    for p, c in book or ():
        if close_price(p, price):
            return int(c or 0)
    return 0


# ---------------------------------------------------------------------------
# 供给实测：双向差分
# ---------------------------------------------------------------------------
def measure_supply(swap: Optional[dict], book) -> Tuple[Optional[int], bool, bool]:
    """用「一次改价的改前簿 vs 改后簿」算出我到底有几家号在卖。

    pctOff 是按模型统一下发的，所以我改一次价，我的 k 个账号会**整批**一起走。
    同一次改价因此给出两条**互相独立**的等式：

        ① k = c(P0)_前 − c(P0)_后     我离开后，原来那一档少了几家
        ② k = c(P1)_后 − c(P1)_前     我到达后，新的一档多了几家

    两条必须相等才采信（对手同期也在动价时会对不上，样本作废）。
    实测 19/19 模型三条等式全部对上（含 glm-5.3：那一档 657 家里只有 11 家是我）。

    返回 (k, zero_strike, evaluated)：
        k           可信实测值（正数）；None = 本轮没有可信样本
        zero_strike 两条都在 0 上对上 —— 但"真 0"和"簿还没刷新"表现一样，
                    调用方要连续攒够 SLOT_ZERO_STRIKES 次才敢认 0
        evaluated   这次样本是否已经评估过（无论结果）
    """
    if not swap:
        return None, False, False
    ts = f(swap.get("ts")) or 0.0
    if time.time() - ts < SWAP_MIN_AGE:
        return None, False, False
    p0, p1 = f(swap.get("p0")), f(swap.get("p1"))
    c00, c10 = i(swap.get("c00")), i(swap.get("c10"))
    if not p0 or not p1 or c00 is None:
        return None, False, True
    c01, c11 = count_at(book, p0), count_at(book, p1)
    k_old, k_new = int(c00) - int(c01), int(c11) - int(c10 or 0)
    if c00 == 0 and c01 == 0 and k_new > 0:
        return k_new, False, True        # 改价前我压根不在簿里 -> 只能靠"新档多出来的"
    if k_old != k_new or k_old < 0:
        return None, False, True
    if k_old == 0:
        return None, True, True
    return k_old, False, True


def resolve_supply(slot_rec, swap, book, routable: Optional[int]) -> dict:
    """综合跨轮记忆 + 本轮差分，得出"我这个模型有几家号"。

    返回 dict：k / ts / method / new / zero_strike / evaluated / stale / age
    """
    rec = slot_rec if isinstance(slot_rec, dict) else ({} if slot_rec is None else {})
    k, ts, method = i(rec.get("k")), f(rec.get("ts")), str(rec.get("method") or "")
    if k is None or not ts or time.time() - ts > SLOT_MAX_TTL:
        k, ts, method = None, None, ""       # 没时间戳/太旧的数一律不采信

    if routable is not None and routable <= 0 and k != 0:
        k, ts, method = 0, time.time(), "routable0"   # 平台说一个号都路由不了

    new, zero_strike, evaluated = measure_supply(swap, book)
    if new is not None:
        k, ts, method = new, time.time(), "swap"

    return {
        "k": k, "ts": ts, "method": method, "new": new,
        "zero_strike": zero_strike, "evaluated": evaluated,
        "stale": bool(ts and time.time() - ts > SLOT_TTL),
        "age": None if not ts else time.time() - ts,
    }


def market_reference(units, min_units: int = THIN_MIN_UNITS,
                     share: float = THIN_SHARE):
    """从「对手阶梯」里找出**市场主力价**：跳过零星小档，取第一个够分量的价位。

    返回 (ref_price, ref_units, thin_units)：
        ref_price   主力价（价低者在前；全都很零星时退回最便宜那一档）
        ref_units   主力那一档的家数
        thin_units  比主力价更便宜、但只是零星几家的卖家总数（给用户解释用）
    """
    tiers = [(float(p), int(c)) for p, c in (units or ()) if p and (c or 0) > 0]
    if not tiers:
        return None, 0, 0
    total = sum(c for _, c in tiers)
    need = max(int(min_units), int(math.ceil(total * float(share))))
    thin = 0
    for price, cnt in tiers:
        if cnt >= need:
            return price, cnt, thin
        thin += cnt
    return tiers[0][0], tiers[0][1], 0          # 全都零星：退回最便宜那一档


# ---------------------------------------------------------------------------
# 事实
# ---------------------------------------------------------------------------
@dataclass
class ModelFacts:
    """一个模型此刻的事实。控制层只读这个对象，不再碰原始 JSON。"""
    model: str
    official: float
    # 我的价格
    my_pct: Optional[float] = None
    my_price: Optional[float] = None
    not_priced: bool = False
    # 供给（逐模型实测）
    my_units: Optional[int] = None
    my_units_source: str = "estimate"      # measured / sold / no-book / estimate
    tier_units: int = 0                    # 我这个价位一共几家（含对手）
    rivals_same_price: int = 0             # 和我同价的对手 = tier_units − my_units
    # 竞品阶梯（已剔除我，升序）
    floor: Optional[float] = None          # 最便宜的挂单价（可能是零星散单）
    ref_price: Optional[float] = None      # 市场主力价（跳过零星小档后的参照价）
    ref_units: int = 0                     # 主力那一档有几家
    thin_units: int = 0                    # 比主力价更便宜、但只有零星几家的卖家数
    second: Optional[float] = None
    rival_units: int = 0                   # 最低价那一档的对手数
    deeper_supply: int = 0                 # 全部档位的对手总数
    market_min: Optional[float] = None
    max_ask_price: Optional[float] = None
    # 市场侧（平台给的）
    market_volume: Optional[int] = None    # 该模型近期成交笔数
    market_avg_price: Optional[float] = None
    market_tokens_today: Optional[int] = None
    # 我的成交
    my_sales: int = 0                      # 最近窗口我成交了多少笔
    last_sale_ago: Optional[int] = None
    # 产能
    routable: Optional[int] = None
    drained_ratio: Optional[float] = None  # 被抽干的账号占比（1.0 = 全卖光）
    remaining_pct: Optional[float] = None  # 额度平均剩余 %
    # 跨轮记忆
    unlisted: bool = False
    unlisted_rounds: int = 0
    supply: dict = field(default_factory=dict)   # resolve_supply() 的输出
    book_raw: Tuple[Tuple[float, int], ...] = ()

    # -- 便捷判断（都是"两个数比大小"，没有阈值参数）----------------------
    @property
    def supply_known(self) -> bool:
        return self.my_units is not None and self.supply.get("k") is not None

    @property
    def capacity_full(self) -> bool:
        """产能吃满了吗？平台自己给的两个信号，任一成立即算。

        1) 所有账号都被抽干（drained_ratio >= 1）
        2) 额度平均剩余不足一格（remaining_pct <= 5）
        这两个都是平台算的，不需要我定阈值。
        """
        if self.drained_ratio is not None and self.drained_ratio >= 0.999:
            return True
        if self.remaining_pct is not None and self.remaining_pct <= 5.0:
            return True
        return False

    @property
    def dominant(self) -> bool:
        """我是不是这一档的主导供给（我的号不少于同价对手）。"""
        return (self.my_units or 0) > 0 and (self.my_units or 0) >= self.rivals_same_price


# ---------------------------------------------------------------------------
# 构造事实
# ---------------------------------------------------------------------------
def build(row: dict, card_model: Optional[dict], market_row: Optional[dict],
          model_key: str, routable: Optional[int] = None,
          drained_ratio: Optional[float] = None,
          remaining_pct: Optional[float] = None,
          sales: Optional[dict] = None,
          slot_rec=None, swap=None,
          prev_nobook: bool = False, streak: int = 0) -> Optional[ModelFacts]:
    """平台行 -> ModelFacts。返回 None 表示这个模型没法定价（官方价缺失）。"""
    official = f(row.get("officialInputPerMtok"))
    if official is None or official <= 0:
        return None

    my_pct = f(row.get("pctOff"))
    my_ask = f(row.get("askInputPerMtok"))
    not_priced = my_ask is not None and my_ask <= 0     # ask=0 = 还没定价 = 我没上架
    if not_priced:
        my_ask = None
    elif my_ask is None and my_pct is not None:
        my_ask = price_of(official, my_pct)

    book = parse_price_points(card_model, side="in")
    book_min = book[0][0] if book else None
    tier = count_at(book, my_ask)

    sup = resolve_supply(slot_rec, swap, book, routable)
    k = sup["k"]
    if k is not None and tier and tier < k:
        k = tier                      # 平台说我的号变少了（额度流失）-> 立刻跟随
        sup["k"] = k

    # 剔除自己：删掉"我这么多"家，剩下的才是真对手。
    # 已经实测出 k 就精确剔除；还没量出来时用「能接单账号数」当上界：
    #   少剔 -> 我自己那一档看起来"很有分量" -> 参照价=我自己的价 -> 永远不动（不会自我纠正）
    #   多剔 -> 参照价上移到真实市场 -> 抬价 -> 抬完用成交验证，掉了自动撤回（可自愈）
    # 所以不确定时选"多剔"这个方向。
    if k is not None:
        remove = min(tier, max(0, int(k)))
    elif routable:
        remove = min(tier, max(1, int(routable)))
    else:
        remove = min(tier, 1)
    ladder = build_ladder(card_model, my_ask, remove, side="in")
    ref_price, ref_units, thin_units = market_reference(ladder.units)

    # 我的成交 / 额度
    window = float((sales or {}).get("window") or 1800.0)
    now = float((sales or {}).get("now") or time.time())
    last_ts = (sales or {}).get("by_model", {}).get(model_key)
    last_ago = None if not last_ts else int(max(0.0, now - float(last_ts)))
    my_sales = int(((sales or {}).get("window_by_model")
                    or (sales or {}).get("count_by_model") or {}).get(model_key) or 0)

    market_min = f((market_row or {}).get("minAskIn"))
    laggy = bool(market_min and book_min
                 and abs(float(market_min) - float(book_min)) > float(book_min) * 1e-6)
    unlisted, streak = book_state(my_ask, book_min, laggy, prev_nobook, streak)

    units, source = supply_units(k, tier=tier, history=my_sales,
                                 last_ago=last_ago, window=window,
                                 no_book=unlisted, routable=routable,
                                 listed=i(row.get("enabledProviderCount")) or 0)

    return ModelFacts(
        model=model_key,
        official=official,
        my_pct=None if not_priced else my_pct,
        my_price=None if not_priced else (
            my_ask if my_ask is not None else
            (price_of(official, my_pct) if my_pct is not None else None)),
        not_priced=not_priced,
        my_units=units,
        my_units_source=source,
        tier_units=tier,
        rivals_same_price=max(0, tier - (units or 0)),
        floor=ladder.floor,
        ref_price=ref_price, ref_units=ref_units, thin_units=thin_units,
        second=(ladder.units[1][0] if len(ladder.units) > 1 else None),
        rival_units=ladder.floor_units,
        deeper_supply=ladder.supply_units,
        market_min=market_min,
        max_ask_price=f(row.get("maxAskIn")),
        market_volume=i(row.get("avgPriceRequests")),
        market_avg_price=f(row.get("avgPriceIn")),
        market_tokens_today=i(row.get("marketPromptTokensToday")),
        my_sales=my_sales,
        last_sale_ago=last_ago,
        routable=routable,
        drained_ratio=drained_ratio,
        remaining_pct=remaining_pct,
        unlisted=unlisted,
        unlisted_rounds=streak,
        supply=sup,
        book_raw=tuple(book),
    )


def supply_units(k: Optional[int], tier: int, history: int, last_ago: Optional[int],
                 window: float, no_book: bool, routable: Optional[int],
                 listed: int) -> Tuple[int, str]:
    """「我这个模型的有效供给」= 数字 + 来源。

    优先级：实测 k > 最近成交（证明有货）> 平台没挂我（0）> 估算
    估算时**绝不用整档家数**（那一档里绝大多数是别人）。
    """
    # 实测 0 与"最近真的成交过"矛盾时，成交是更硬的证据（成交不可能凭空发生）
    if k is not None and not (k == 0 and history > 0
                              and (last_ago is None or last_ago <= window)):
        return max(0, int(k)), "measured"
    est = min(tier, routable) if routable is not None else tier
    if history > 0 and (last_ago is None or last_ago <= window):
        return max(1, est), "sold"
    if no_book:
        return 0, "no-book"
    if tier > 0:
        return est, "estimate"
    return (min(listed, routable) if routable is not None else listed), "estimate"


def book_state(my_ask: Optional[float], book_min: Optional[float], laggy: bool,
               prev: bool, streak: int) -> Tuple[bool, int]:
    """撮合簿状态机：返回 (是否"平台没挂我的单", 连续轮数)。

    需要记忆：我的价一旦挪到别人也占着的价位上，"簿里有没有这一档"就不再能证明是我。
    """
    if laggy or book_min is None or my_ask is None:
        return prev, streak
    if my_ask < book_min * (1 - 1e-9):
        n = streak + 1
        return (prev or n >= 2), n
    if prev and my_ask <= book_min * (1 + 1e-9):
        return False, 0
    return prev, streak
