# -*- coding: utf-8 -*-
"""价格合规区间的唯一真源：这个 pctOff 允不允许。

以前「你不能低于这里」被推导了三遍：
    control._bounds()      决策路径（夹住目标价）
    webapp.manual_ask()    手动改价路径（另一套错误文案）
    PriceDialog.tsx        前端硬编码 50 / 99.9
改一次底价策略要改三处，而这里正是「手输一个价就能把利润漏掉」的地方。

现在只有这里一份：

    b = bounds(official, max_pct_off=…, max_ask_price=…, min_price_pct_of_official=…)
    b.lo / b.hi            允许的最贵 / 最便宜（折扣 %）
    b.clamp(pct)           收进区间并吸附到 0.1 格
    b.fits(pct)            在区间内吗
    b.explain(pct)         不在的话，为什么（一句人话，界面直接显示）
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Optional

from .price import PCT_MAX, PCT_MIN, finalize_pct, fmt, pct_of


@dataclass(frozen=True)
class Bounds:
    """pctOff 的可行区间。lo = 最贵能贵到哪，hi = 最便宜能便宜到哪。"""

    lo: float                                    # 允许的最小折扣（最贵）
    hi: float                                    # 允许的最大折扣（最便宜）
    abs_floor_pct: Optional[float] = None        # 绝对底价对应的折扣（价格不能低于它）

    # -- 用 --------------------------------------------------------------
    def clamp(self, pct: float) -> float:
        """收进区间并吸附到 0.1 格（宁可更便宜那一侧）。"""
        return finalize_pct(float(pct), self.lo, self.hi, up=True)

    def fits(self, pct: float) -> bool:
        return self.lo - 1e-9 <= float(pct) <= self.hi + 1e-9

    def explain(self, pct: float) -> str:
        """不在区间内 -> 一句人话；在区间内 -> 空串。"""
        pct = float(pct)
        if self.fits(pct):
            return ""
        if pct > self.hi:
            tail = (f"（绝对底价：官方价的 "
                    f"{fmt(self.abs_floor_pct, 1)}% 折扣）"
                    if self.abs_floor_pct is not None and
                    abs(self.hi - self.abs_floor_pct) < 1e-9 else "")
            return (f"折扣 {fmt(pct, 1)}% 比允许的最便宜位置 {fmt(self.hi, 1)}% 还便宜"
                    f"{tail}：这是你的最高折扣，不能再让")
        return (f"折扣 {fmt(pct, 1)}% 比允许的最贵位置 {fmt(self.lo, 1)}% 还贵："
                f"超过了最低折扣（或平台的限制），不能再贵")


def bounds(official, max_pct_off=None, max_ask_price=None,
           min_price_pct_of_official=None, min_pct_off=None) -> Bounds:
    """算出一个模型此刻的可行区间。

    official                    官方价（缺了就只剩平台区间）
    max_pct_off                 最高折扣（护城河：全局值或单模型覆盖后的结果）
    max_ask_price               平台允许的最贵挂单价（决定了 lo）
    min_price_pct_of_official   绝对底价（占官方价的百分比，决定最高折扣的天花板）
    min_pct_off                 最低折扣（用户自己设的"最贵那一端"，决定 lo）
    """
    try:
        price = float(official or 0.0)
    except (TypeError, ValueError):
        price = 0.0

    hi = PCT_MAX
    if max_pct_off is not None:
        try:
            hi = min(float(max_pct_off), PCT_MAX)
        except (TypeError, ValueError):
            hi = PCT_MAX

    abs_floor_pct: Optional[float] = None
    try:
        pct_of_official = float(min_price_pct_of_official or 0.0)
    except (TypeError, ValueError):
        pct_of_official = 0.0
    if price > 0 and pct_of_official > 0:
        abs_floor = price * pct_of_official / 100.0
        abs_floor_pct = pct_of(price, abs_floor)
        if abs_floor_pct is not None:
            hi = min(hi, float(abs_floor_pct))
    hi = max(hi, PCT_MIN)

    lo = PCT_MIN
    if price > 0 and max_ask_price:
        try:
            pct = pct_of(price, float(max_ask_price))
        except (TypeError, ValueError):
            pct = None
        if pct is not None:
            lo = max(lo, float(pct))          # 平台允许的最贵价
    if min_pct_off is not None:
        try:
            lo = max(lo, float(min_pct_off))  # 用户设的最低折扣（最贵那一端）
        except (TypeError, ValueError):
            pass

    return Bounds(lo=min(lo, hi), hi=hi, abs_floor_pct=abs_floor_pct)
