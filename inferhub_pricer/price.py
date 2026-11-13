# -*- coding: utf-8 -*-
"""价格 / 折扣百分比的换算，以及平台 0.1pp 网格上的取整规则。

平台唯一旋钮是 pctOff（相对官方价的折扣百分比，0.1 步进，50.0 ~ 99.9）：

    挂单价 = 官方价 × (1 - pctOff/100)

pctOff 越大 = 卖得越便宜。所有决策最终都要落回这个网格。
"""
from __future__ import annotations

import math

PCT_MIN = 50.0          # 平台下限（ask ≤ 官方价 50%）
PCT_MAX = 99.9          # 平台上限
TICK_PP = 0.1           # 平台最小步进


def price_of(official: float, pct_off: float) -> float:
    """官方价 + 折扣百分比 -> 挂单价。"""
    return official * (1.0 - pct_off / 100.0)


def pct_of(official: float, price: float):
    """挂单价 -> 折扣百分比（price 高于官方价时返回负数）；官方价非法返回 None。"""
    if not official or official <= 0:
        return None
    return 100.0 * (1.0 - price / official)


def pct_tick(official: float) -> float:
    """0.1pp 在价格上对应的绝对价差。"""
    return max(0.0, float(official or 0.0)) * TICK_PP / 100.0


def snap_up(x: float) -> float:
    """向上取到 0.1 格（= 卖得更便宜一点）。"""
    return math.ceil(round(x * 10.0, 6)) / 10.0


def snap_down(x: float) -> float:
    """向下取到 0.1 格（= 卖得更贵一点）。"""
    return math.floor(round(x * 10.0, 6)) / 10.0


def next_cheaper_pct(x) -> float:
    """严格大于 x 的最小 0.1 格 —— 即"价格严格低于 x 对应的折扣"。

    这是「压一格」和「涨到仍然最便宜的最高价」共用的唯一落点：
    它就是"刚好比对方便宜一格"的那个 pctOff。
    """
    if x is None:
        return PCT_MAX
    return round(snap_up(float(x) + 1e-6), 1)


def finalize_pct(pct: float, lo: float, hi: float, up: bool) -> float:
    """把 pctOff 收进 [lo, hi] 并吸附到 0.1。up=True 时宁可更便宜，False 时宁可更贵。"""
    if hi < lo:
        hi = lo
    pct = snap_up(pct) if up else snap_down(pct)
    if pct > hi:
        pct = snap_down(hi)
    if pct < lo:
        pct = snap_up(lo)
    return round(min(max(pct, lo), hi), 1)


def clamp_step(my_pct: float, target: float, limit: float, lo: float, hi: float):
    """把 target 收敛成"0.1 网格上、距 my_pct 不超过 limit、且在 [lo,hi] 内"的点。

    返回 None 表示一格都动不了（限幅比一格还小 / 被边界卡住），调用方应保持不动。
    修掉两类真实 bug：① 吸附到 0.1 后实际走了 1.04pp（超过 1.0pp 限幅）；
                     ② 吸附后跑出 0.1 网格。
    """
    if target is None:
        return None
    delta = target - my_pct
    if abs(delta) <= 1e-9:
        return round(my_pct, 1)
    if abs(delta) <= limit + 1e-9:
        cand = round(target, 1)
        if abs(cand - my_pct) > limit + 1e-9:              # 吸附刚好越过限幅
            cand = round(cand - math.copysign(TICK_PP, delta), 1)
    else:
        sign = 1.0 if delta > 0 else -1.0
        cand = round(my_pct + sign * limit, 1)             # 先按限幅走
        if abs(cand - my_pct) > limit + 1e-9:              # 吸附后超了，往回收一格
            cand = round(cand - sign * TICK_PP, 1)
    if cand < lo - 1e-9 or cand > hi + 1e-9:
        cand = round(min(max(cand, lo), hi), 1)
        if abs(cand - my_pct) > limit + 1e-9:
            return None
    if abs(cand - my_pct) <= 1e-9:
        return None
    return cand


def close_price(a, b, rel: float = 0.0005) -> bool:
    """两个价格是否"同一个价"（容忍浮点与尾数误差）。"""
    if a is None or b is None:
        return False
    return abs(a - b) <= max(1e-9, abs(float(b)) * rel)


def fmt(x, nd: int = 6) -> str:
    if x is None:
        return "-"
    if isinstance(x, float):
        s = f"{x:.{nd}f}".rstrip("0").rstrip(".")
        return s or "0"
    return str(x)
