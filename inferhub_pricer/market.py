# -*- coding: utf-8 -*-
"""市场（撮合簿）：把「一堆挂单价」变成「市场到底什么价」。全系统只有这一份算法。

为什么要有这个模块：同一个问题以前有三套答案 ——

    sensing.market_reference()    算「市场主力价」（跳过零星小档）
    webapp.PublicMarket._build()  自己又来一遍：自带 0.5 格同价容差、手抄了一个 4.0
    engine._market_snapshot()     再包一层，转成折扣百分比

于是「我的模型」页签和「全市场行情」页签可能互相矛盾，而且改了其中一处另一处不会跟。
「是不是恶意价」也有三份（`view.flag` / `control._suspicion` / `control._zombie_tail`），
同一份簿能得出三种结论。

现在只有这里一份：

    tick_of(official)                              # 一格（0.1pp）在价格上是多少钱
    collapse(prices, official) -> tiers            # 原始挂单价 -> ((价位, 家数), ...)
    minus_me(tiers, my_prices, live) -> tiers      # 把我自己从簿里扣掉（唯一的"剔自己"）
    legit(tiers, official, sus_pct) -> tiers/flag  # 剔掉恶意竞价（唯一的"防砸价"）
    view(tiers, official, sus_pct) -> MarketView   # 最低价 / 主力价 / 次低 / 卖家数

两个入口喂的是同一种东西（阶梯），所以撮合簿（平台已经聚合好的 pricePointsIn）
和公开挂单列表（一个一个卖家）走的是同一套判据。

## 关于"把我扣掉"（重要，别改回去）

平台把**我的每一个在架账号**都算一个卖家，所以 `pricePointsIn` 里我那一档的家数
就是"我在架账号数 k"（实测：`routable=44` 时那一档正好 44 家）。不扣掉我，
主力价就是我自己 —— 策略会永远"已对齐"，或者追着自己的影子一路往下让。

    k = /publisher/pool 的 routable（只做减法，绝不参与定价意图、不显示、不进契约）

`removed = 1`（"我在簿里算一个卖家"）**试过，是错的**：当我的价就是最便宜的有分量档时，
市场主力价会落在我自己的价上，于是永远不动。`removed = 整档` 也是错的：与别人同价时整档
消失，市场主力价每轮跳一格（85.3 ↔ 85.2 来回）。

扣的时候要同时覆盖"我的现价"和"我上一次写入的价"：撮合簿 40~60 秒才刷新，补跑时
簿里还留着我旧价那一档的 k 家，只按现价扣会漏掉，于是又变成"追自己的影子"。
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Iterable, Optional, Sequence, Tuple

from .price import TICK_PP, close_price, pct_of

# ---- 判据常数（内部常数，不是用户设置）------------------------------------
TICK_SHARE = 0.5          # 同价带：半格以内算同一个价（平台改价后尾数会飘）
THIN_MIN_UNITS = 3        # 一档至少这么多家才算"有分量"
# 一档还要占到卖家总数的这个比例才算"市场"（大市场里 3 家也只是零星）
THIN_SHARE = 0.01
# 比平台自己报的「最便宜的活跃价」还便宜 1pp 以上的档，是额度抽干的陈旧挂单
# （platform 的 `cheapestActivePct`，实测 2026-11-22：簿里有人挂在 95.1%，
#   但平台说最便宜的活跃价是 93% —— 那 2pp 的差距全是接不了单的死挂单，包括我自己）
STALE_TOLERANCE_PP = 1.0
DUMP_OUTLIER_RATIO = 4.0  # 最低价比次低便宜超过这么多倍 -> 僵尸挂单/恶意砸价
MAD_SIGMA = 5.0           # 中位数 ± 这个倍数的稳健标准差以外 -> 离群

Tiers = Tuple[Tuple[float, int], ...]

FLAG_DUMP = "dump"        # 整档低于绝对砸价线
FLAG_OUTLIER = "outlier"  # 最低价是 4 倍 / MAD 离群（僵尸单）


def tick_of(official) -> float:
    """0.1pp 在价格上的绝对值。没有官方价就没有容差可用。"""
    try:
        value = float(official or 0.0)
    except (TypeError, ValueError):
        return 0.0
    return max(0.0, value) * TICK_PP / 100.0


def collapse(prices: Iterable[float], official) -> Tiers:
    """原始挂单价列表 -> 阶梯（同一价的卖家合成一档，半格以内算同价）。"""
    tol = TICK_SHARE * tick_of(official)
    out: list = []
    for raw in prices or ():
        try:
            price = float(raw)
        except (TypeError, ValueError):
            continue
        if price <= 0:
            continue
        if out and price - out[-1][0] <= tol:
            unit_price, count = out[-1]
            out[-1] = (unit_price, count + 1)       # 归到先出现的那个价位
        else:
            out.append((price, 1))
    out.sort(key=lambda x: x[0])
    return tuple(out)


# ---------------------------------------------------------------------------
# 把我自己扣掉（唯一的"剔自己"）
# ---------------------------------------------------------------------------
def minus_me(tiers: Sequence[Tuple[float, int]],
             my_prices: Iterable[Optional[float]],
             live: Optional[int],
             my_total: Optional[int] = None,
             settle: bool = False) -> Tuple[Tiers, int]:
    """把我在撮合簿里占的 `live` 家扣掉。返回 (对手簿, 实际扣掉几家)。

    参数
        tiers      撮合簿（含我），升序 ((价位, 家数), ...)
        my_prices  我的价位：现价在前，最近写过的价在后（簿刷新滞后时旧价那一档也是我）
        live       我在架账号数（= /publisher/pool 的 routable）
        my_total   我的账号总数（= /publisher/pool 的 total）。只在 `live <= 0` 时用到：
                   平台"0 个能接单"不等于"我的挂单不在簿里"，那时按账号总数扣
        settle     刚改完价（≤ BOOK_SETTLE_SECONDS）。平台上会同时保留旧价和现价两份
                   我的整块挂单；此时旧价优先扣，并给现价那一档补扣一份（仅当该档家数
                   至少等于我的在架数，说明它确实容得下我的整块挂单）。

    最少扣 1 家：`live` 读不到、或者平台此刻报 0（额度抽干 / 冷却）都只说明
    "现在能接单的是 0 个"，**不代表我的挂单不在簿里**。真扣 0 家的话，我那一档
    就会被当成市场主力价 —— 策略就会"跟主力保持同价"甚至跟着自己往下让。
    宁可多扣 1 家（方向是让市场主力价往上移 = 抬价，不亏钱），也不能把自己的挂单
    当成对手。

    为什么总额度跨价位共用：不管是现价还是旧价，我的账号总数就是 `live`；
    按价位分别扣 `live` 会把对手一起扣掉，市场主力价被推到更贵的地方。

    `settle` 是唯一的例外：实测平台在刚改完价的几秒里会把**同一批**账号同时挂在
    旧价和现价两档（两档都各有一整份 `live`）。这时只扣一档会留下一整份自己，
    主力价就在两档之间来回跳（2026-11-29 线上：80% ↔ 84.1%）。所以旧价先扣，
    现价只在"这一档至少有 `live` 家"时再补扣一份；小于 `live` 的现价档说明我的新价
    还没发布，那些是对手，不能扣。
    """
    units = [(float(p), int(c)) for p, c in (tiers or ()) if p and int(c or 0) > 0]
    if not units:
        return (), 0
    # 平台报 0 个能接单（额度抽干 / 冷却）时，我的挂单往往还挂在簿里 —— 这时按
    # **账号总数**扣（实测：簿里 81.4% × 82 家 = 我全部的 82 个号，主力价就成了我自己）。
    # 认不出来时退回"至少扣 1 家"，方向同样是"宁可多扣"（主力价往上移 = 抬价）。
    if live is None:
        budget = 1
    elif int(live) > 0:
        budget = int(live)
    else:
        budget = max(1, int(my_total or 0))

    current = None
    prices: list = []
    for price in my_prices or ():
        if price is None:
            continue
        try:
            target = float(price)
        except (TypeError, ValueError):
            continue
        if current is None:
            current = target
        if any(close_price(target, seen) for seen in prices):
            continue
        prices.append(target)

    order = prices
    if settle and len(prices) > 1:
        # 旧价优先：平台还没把我的新价挂上去时，旧价那档才是我。
        order = prices[1:] + prices[:1]

    original_current = next((c for p, c in units if current is not None
                             and close_price(p, current)), 0)
    removed = 0
    left = budget
    for target in order:
        if left <= 0:
            break
        for i, (p, count) in enumerate(units):
            if not close_price(p, target):
                continue
            take = min(count, left)
            removed += take
            left -= take
            if count - take > 0:
                units[i] = (p, count - take)
            else:
                units.pop(i)
            break

    # 刚改完价时平台会保留旧价 + 现价两份我的整块挂单。上面的共享额度已经被旧价
    # 吃掉，这里把现价那一档补扣到"只剩对手"（只在该档至少容得下我一整份时）。
    if settle and current is not None and original_current >= budget:
        desired = max(0, original_current - budget)
        for i, (p, count) in enumerate(units):
            if not close_price(p, current):
                continue
            if count > desired:
                take = count - desired
                removed += take
                if count - take > 0:
                    units[i] = (p, count - take)
                else:
                    units.pop(i)
            break

    return tuple(units), removed


# ---------------------------------------------------------------------------
# 剔掉恶意竞价（唯一的"防砸价"）
# ---------------------------------------------------------------------------
def legit(tiers: Sequence[Tuple[float, int]], official=None, sus_pct: float = 0.0,
          ratio: float = DUMP_OUTLIER_RATIO) -> Tuple[Tiers, str, str]:
    """剔掉恶意竞价。返回 (剩下的簿, flag, 一句人话说明)。

    三条判据，都是"两个实测数比大小"，没有拍脑袋的阈值：

        ① 绝对线：价位 < 官方价 × suspicious_price_pct_of_official%  -> 整档不看
        ② 相对离群：最低价 × 4 < 次低价                              -> 最便宜那档当僵尸单
        ③ 稳健离群：最低价 < 中位数 − 5×MAD 稳健σ                     -> 同上

    判出僵尸只丢**那一档**，不整轮卡住：一串零星僵尸挂单根本当不上主力价，
    没必要因为它让自己一天不动。只有"整本书都低于绝对线"才是不跟（flag=dump）。
    """
    clean = [(float(p), int(c)) for p, c in (tiers or ()) if p and int(c or 0) > 0]
    if not clean:
        return (), "", ""

    flag, note = "", ""
    try:
        sus = float(official or 0.0) * float(sus_pct or 0.0) / 100.0
    except (TypeError, ValueError):
        sus = 0.0
    if sus > 0:
        kept = [pc for pc in clean if pc[0] >= sus]
        if not kept:
            return (), FLAG_DUMP, (f"所有挂单价都低于恶意砸价线 {sus:.6g}"
                                   f"（官方价 × {float(sus_pct):.2f}%）：整本簿不可信，不跟")
        if len(kept) != len(clean):
            flag = FLAG_DUMP
            note = f"有 {len(clean) - len(kept)} 档低于恶意砸价线 {sus:.6g}，已忽略"
        clean = kept

    # 离群判定只对"自身家数不够有分量"的最便宜档做：最便宜那档自己就有几十家时，
    # 它就是市场（不能一边把它当主力价、一边说它是僵尸）。
    need = max(int(THIN_MIN_UNITS), int(math.ceil(sum(c for _, c in clean) * THIN_SHARE)))
    if len(clean) >= 2 and clean[0][1] < need:
        if float(ratio or 0) and clean[0][0] * float(ratio) < clean[1][0]:
            note = _join(note, f"最低价 {clean[0][0]:.6g} 比次低 {clean[1][0]:.6g} 便宜 "
                               f"{clean[1][0] / clean[0][0]:.1f} 倍（> {float(ratio):.1f} 倍）："
                               f"像僵尸挂单，不算市场")
            return tuple(clean[1:]), FLAG_OUTLIER, note
        mad = _mad_outlier(clean, clean[0][0]) if len(clean) >= 3 else ""
        if mad:
            note = _join(note, mad)
            return tuple(clean[1:]), FLAG_OUTLIER, note
    return tuple(clean), flag, note


def _mad_outlier(tiers: Tiers, floor: float) -> str:
    """最低价是不是中位数 ± MAD 之外的离群值（稳健统计，样本要够）。"""
    prices = sorted(float(p) for p, c in tiers if (c or 0) > 0 and p)
    if len(prices) < 3:
        return ""
    med = _median(prices)
    mad = _median(sorted(abs(x - med) for x in prices))
    sigma = 1.4826 * mad                                   # 换算成正态一致的稳健标准差
    if sigma <= 0:
        return ""
    if floor < med - MAD_SIGMA * sigma:
        return (f"最低价 {floor:.6g} 低于稳健区间（中位 {med:.6g}，稳健σ {sigma:.6g}）"
                f" 超过 {MAD_SIGMA:.0f}σ：判定为离群僵尸单，不算市场")
    return ""


def drop_my_stale(tiers: Sequence[Tuple[float, int]], current=None,
                  recent: Iterable[Optional[float]] = (),
                  my_total=None) -> Tuple[Tiers, int]:
    """我的写入还没生效时，簿里某一档其实是我自己。返回 (剩下的簿, 丢了几个价位)。

    什么时候会发生（2026-11-22 实测）：额度抽干 / 冷却中，平台**不发布**我的新价 ——
    `asks` 返回我刚写的 81.1%，撮合簿里却还是**上一轮**的 81.4%（82 家，正好是我全部账号）。
    只按价格"扣自己"永远对不上，于是那一档就成了市场主力价，策略跟自己的影子同价。

    认出"那一档是我"的两个条件（都要满足）：

        1. 我的**现价不在簿里**（现价在簿里 = 正常情况，交给 `minus_me` 按家数扣）
        2. 某一档的价 = 我最近写过的价，且**家数不超过我的账号总数**
           （家数比我还多 -> 那档里肯定有别人，不能整档当自己）

    方向是保守的：只可能把主力价往贵的一侧推，绝不会让我们更便宜。
    """
    units = [(float(p), int(c)) for p, c in (tiers or ()) if p and int(c or 0) > 0]
    if not units:
        return (), 0
    try:
        cap = int(my_total or 0)
    except (TypeError, ValueError):
        cap = 0
    if cap <= 0:
        return tuple(units), 0
    if current is not None and any(close_price(p, current) for p, _ in units):
        return tuple(units), 0        # 现价在簿里：正常路径，不猜
    dropped = 0
    for price in recent or ():
        if price is None:
            continue
        for i, (p, count) in enumerate(units):
            if close_price(p, price) and count <= cap:
                units.pop(i)
                dropped += 1
                break
    return tuple(units), dropped


def _median(values: Sequence[float]) -> float:
    n = len(values)
    if not n:
        return 0.0
    mid = n // 2
    return values[mid] if n % 2 else (values[mid - 1] + values[mid]) / 2.0


# ---------------------------------------------------------------------------
# 剔掉"接不了单"的陈旧挂单
# ---------------------------------------------------------------------------
def drop_stale(tiers: Sequence[Tuple[float, int]], official=None,
               active_pct=None, tolerance: float = STALE_TOLERANCE_PP) -> Tuple[Tiers, int]:
    """剔掉额度抽干 / 冷却中的陈旧挂单。返回 (剩下的簿, 丢了几个价位)。

    平台在同一个 asks 行里给了 `cheapestActivePct`（**最便宜的、还在接单的**挂单价，
    换算成"官方价的百分之几"）。撮合簿 `pricePointsIn` 却**不区分**能不能接单 ——
    它的最便宜那档经常是**死挂单**：

        2026-11-22 12:00 实测 `deepseek-v4-flash`：簿里 95.1%（18 家），
        平台说最便宜的活跃价是 7%（= 93%）→ 那 2pp 里全是接不了单的挂单。

    我自己的挂单在额度抽干时也是这种死挂单（`asks` 还返回我最后写的价，簿里却是旧价），
    于是"扣自己"按价对不上 → 我那一档就成了市场主力价 → 策略跟自己的影子同价。
    所以：**比平台报的活跃价还便宜 `tolerance` pp 以上的档，一律不算市场**。

    方向是保守的（只可能把主力价往贵的一侧推），读不到这个字段就什么都不做。
    """
    units = [(float(p), int(c)) for p, c in (tiers or ()) if p and int(c or 0) > 0]
    if not units:
        return (), 0
    try:
        pct_value = float(active_pct or 0.0)
        off = float(official or 0.0)
    except (TypeError, ValueError):
        return tuple(units), 0
    if pct_value <= 0 or off <= 0:
        return tuple(units), 0
    limit = (100.0 - pct_value) + abs(float(tolerance or 0.0))
    kept = [(p, c) for p, c in units if pct_of(off, p) <= limit]
    if not kept:                     # 全被剔掉说明这个字段不可信：宁可不剔
        return tuple(units), 0
    return tuple(kept), len(units) - len(kept)


def _join(*parts) -> str:
    return "；".join([p for p in parts if p])


# ---------------------------------------------------------------------------
# 市场视图
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class MarketView:
    """市场此刻的样子。价格都是绝对价，折扣由调用方换算（官方价只有调用方知道）。"""

    floor: Optional[float] = None        # 最低合法价（已剔恶意；可能只是零星散单）
    floor_units: int = 0                 # 最低价那一档几家
    ref_price: Optional[float] = None    # 市场主力价（跳过零星小档）
    ref_units: int = 0                   # 主力价那一档几家
    thin_units: int = 0                  # 比主力价更便宜、但只是零星的卖家总数
    second: Optional[float] = None       # 次低（不同价的第一档）
    second_units: int = 0
    sellers: int = 0                     # 剩下的卖家总数（已扣我、已剔恶意）
    max_price: Optional[float] = None    # 最贵的挂单
    flag: str = ""                       # "" / dump / outlier
    note: str = ""                       # 判出恶意竞价时的一句人话（没有就是空）


def view(tiers: Sequence[Tuple[float, int]], official=None, sus_pct: float = 0.0,
         ratio: float = DUMP_OUTLIER_RATIO) -> MarketView:
    """阶梯 -> 市场视图。tiers 必须是升序的 ((价位, 家数), ...)，含我。

    这里**不扣自己**（那是 `minus_me` 的事，需要知道"我在哪一档、几家"）。
    调用顺序：`view(minus_me(簿, 我的价位, k)[0], official, sus_pct)`。
    """
    kept, flag, note = legit(tiers, official, sus_pct, ratio)
    if not kept:
        return MarketView(flag=flag, note=note)

    floor, floor_units = kept[0]
    sellers = sum(c for _, c in kept)
    second, second_units = (kept[1] if len(kept) > 1 else (None, 0))
    ref_price, ref_units, thin_units = _reference(kept, sellers)

    return MarketView(floor=floor, floor_units=floor_units,
                      ref_price=ref_price, ref_units=ref_units, thin_units=thin_units,
                      second=second, second_units=second_units, sellers=sellers,
                      max_price=kept[-1][0], flag=flag, note=note)


def _reference(tiers: Tiers, sellers: int) -> Tuple[Optional[float], int, int]:
    """跳过零星小档，取第一个有分量的价位（全都很零星时退回最便宜那一档）。"""
    need = max(int(THIN_MIN_UNITS), int(math.ceil(sellers * THIN_SHARE)))
    thin = 0
    for price, count in tiers:
        if count >= need:
            return price, count, thin
        thin += count
    return tiers[0][0], tiers[0][1], 0
