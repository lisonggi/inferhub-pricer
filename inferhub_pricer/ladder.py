# -*- coding: utf-8 -*-
"""竞品阶梯：把平台给的挂单数据整理成 [(价位, 卖家数)] 并剔除我自己。

平台真实字段（2026-11 实测）：

    pricePointsIn  = [[0.01056, 675], [0.01078, 107], ...]
                      ↑价位     ↑这个价位上到底有几个卖家

老版本的 `asksIn`（纯价格数组）仍兼容：每个元素算 1 家，同价自动合并。

关键点：**不能去重**。"最低价上有几个卖家"才是"他货多不多"的唯一依据；
去重以后就只剩"有几个价位"，会把 675 家挤在一起的市场看成 1 家。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable, Optional, Sequence, Tuple

from .price import close_price

Unit = Tuple[float, int]


@dataclass(frozen=True)
class Ladder:
    units: Tuple[Unit, ...] = ()      # 升序
    removed: int = 0                  # 从阶梯里扣掉的"我自己"家数

    def __bool__(self) -> bool:
        return bool(self.units)

    @property
    def floor(self) -> Optional[float]:
        return self.units[0][0] if self.units else None

    @property
    def floor_units(self) -> int:
        """最低价上还有几个卖家（已扣掉我）。"""
        return self.units[0][1] if self.units else 0

    @property
    def supply_units(self) -> int:
        """这个模型一共有几个卖家（已扣掉我）。"""
        return sum(cnt for _, cnt in self.units)

    @property
    def prices(self) -> Tuple[float, ...]:
        return tuple(price for price, _ in self.units)

    def scaled(self, factor: float) -> "Ladder":
        """按官方 in/out 比例换到另一维度（平台 pctOff 对 in/out 等比例，数学等价）。"""
        if factor == 1.0:
            return self
        return Ladder(tuple((round(p * factor, 12), c) for p, c in self.units), self.removed)


EMPTY = Ladder()


def parse_price_points(card_model: Optional[dict], side: str = "in") -> Tuple[Unit, ...]:
    """目录卡 -> 升序 [(价位, 卖家数)]（未剔除自己，同价已合并）。"""
    if not card_model:
        return ()
    key = "pricePointsOut" if side == "out" else "pricePointsIn"
    raw = card_model.get(key)
    units = []
    if isinstance(raw, list) and raw and isinstance(raw[0], (list, tuple)):
        for item in raw:
            try:
                price = float(item[0])
                cnt = int(item[1]) if len(item) > 1 else 1
            except (TypeError, ValueError, IndexError):
                continue
            if price > 0:
                units.append((price, max(1, cnt)))
    if not units:                                   # 兼容老字段 asksIn / asksOut
        for a in card_model.get("asksOut" if side == "out" else "asksIn") or []:
            try:
                price = float(a)
            except (TypeError, ValueError):
                continue
            if price > 0:
                units.append((price, 1))
    return _merge(units)


def _merge(units: Iterable[Unit]) -> Tuple[Unit, ...]:
    merged: dict = {}
    for price, cnt in units:
        k = round(price, 10)
        merged[k] = merged.get(k, 0) + cnt
    return tuple(sorted(merged.items()))


def build_ladder(card_model: Optional[dict], my_ask: Optional[float] = None,
                 my_providers: int = 0, side: str = "in") -> Ladder:
    """解析阶梯并把我自己（我在这条价位上的所有账号）扣掉。"""
    units = list(parse_price_points(card_model, side))
    if not units:
        return EMPTY
    removed = 0
    if my_ask is not None and my_providers > 0:
        for i, (price, cnt) in enumerate(units):
            if close_price(price, my_ask):
                take = min(int(my_providers), cnt)
                left = cnt - take
                removed = take
                if left > 0:
                    units[i] = (price, left)
                else:
                    units.pop(i)
                break
    return Ladder(tuple(units), removed)


def from_prices(prices: Sequence[float]) -> Ladder:
    """纯价格列表 -> 阶梯（测试/仿真用：重复价 = 多个卖家）。"""
    return Ladder(_merge((float(p), 1) for p in prices if p and float(p) > 0))
