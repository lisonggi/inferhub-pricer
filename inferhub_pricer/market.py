# -*- coding: utf-8 -*-
"""市场视图：给一堆挂单价，说清楚「市场到底什么价」。全系统只有这一份算法。

为什么要有这个模块：同一个问题以前有三套答案 ——

    sensing.market_reference()    算「市场主力价」（跳过零星小档）
    webapp.PublicMarket._build()  自己又来一遍：自带 0.5 格同价容差、手抄了一个 4.0
    engine._market_snapshot()     再包一层，转成折扣百分比

于是「我的模型」页签和「全市场行情」页签可能互相矛盾，而且改了其中一处另一处不会跟。

现在只有这里一份：

    tick_of(official)                        # 一格（0.1pp）在价格上是多少钱
    collapse(prices, official) -> tiers      # 原始挂单价 -> ((价位, 家数), ...)
    view(tiers, official, ...) -> MarketView # 最低价 / 主力价 / 次低 / 供给 / 砸价判定

两个入口喂的是同一种东西（阶梯），所以撮合簿（平台已经聚合好的 pricePointsIn）
和公开挂单列表（一个一个卖家）走的是同一套判据。
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Iterable, Optional, Sequence, Tuple

from .price import TICK_PP

# ---- 判据常数（内部常数，不是用户设置）------------------------------------
TICK_SHARE = 0.5          # 同价带：半格以内算同一个价（平台改价后尾数会飘）
THIN_MIN_UNITS = 3        # 一档至少这么多家才算"有分量"
THIN_SHARE = 0.01         # 且不少于对手总数的这个比例（大市场里 3 家也只是零星）
DUMP_OUTLIER_RATIO = 4.0  # 最低价比次低便宜超过这么多倍 -> 僵尸挂单/恶意砸价

Tiers = Tuple[Tuple[float, int], ...]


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


@dataclass(frozen=True)
class MarketView:
    """市场此刻的样子。价格都是绝对价，折扣由调用方换算（官方价只有调用方知道）。"""

    floor: Optional[float] = None        # 最低价（可能只是零星散单）
    floor_units: int = 0                 # 最低价那一档几家
    ref_price: Optional[float] = None    # 市场主力价（跳过零星小档）
    ref_units: int = 0                   # 主力价那一档几家
    thin_units: int = 0                  # 比主力价更便宜、但只是零星的卖家总数
    second: Optional[float] = None       # 次低（不同价的第一档）
    second_units: int = 0
    supply: int = 0                      # 对手总家数
    max_price: Optional[float] = None    # 最贵的挂单
    flag: str = ""                       # "" / dump / outlier


def view(tiers: Sequence[Tuple[float, int]], official=None, sus_pct: float = 0.0,
         ratio: float = DUMP_OUTLIER_RATIO) -> MarketView:
    """阶梯 -> 市场视图。tiers 必须是升序的 ((价位, 家数), ...)。

    sus_pct：绝对砸价线（最低价 < 官方价 × sus_pct% 就判 dump）；0 = 不看这条。
    """
    clean = tuple((float(p), int(c)) for p, c in (tiers or ()) if p and int(c or 0) > 0)
    if not clean:
        return MarketView()

    floor, floor_units = clean[0]
    supply = sum(c for _, c in clean)
    second, second_units = (clean[1] if len(clean) > 1 else (None, 0))

    ref_price, ref_units, thin_units = _reference(clean, supply)

    flag = ""
    try:
        sus = float(official or 0.0) * float(sus_pct or 0.0) / 100.0
    except (TypeError, ValueError):
        sus = 0.0
    if sus > 0 and floor < sus:
        flag = "dump"
    elif ratio and second and floor * ratio < second:
        flag = "outlier"

    return MarketView(floor=floor, floor_units=floor_units,
                      ref_price=ref_price, ref_units=ref_units, thin_units=thin_units,
                      second=second, second_units=second_units, supply=supply,
                      max_price=clean[-1][0], flag=flag)


def _reference(tiers: Tiers, supply: int) -> Tuple[Optional[float], int, int]:
    """跳过零星小档，取第一个有分量的价位（全都很零星时退回最便宜那一档）。"""
    need = max(int(THIN_MIN_UNITS), int(math.ceil(supply * THIN_SHARE)))
    thin = 0
    for price, count in tiers:
        if count >= need:
            return price, count, thin
        thin += count
    return tiers[0][0], tiers[0][1], 0
