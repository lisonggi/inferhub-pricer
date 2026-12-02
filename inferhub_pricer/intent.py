# -*- coding: utf-8 -*-
"""一条待下发的改价。

决策算完了、价还没发出去。它只描述"要改成什么"，不碰网络、不碰状态 ——
真正下发与记账在 `writer.py`，那里是唯一的写入口。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Optional, Tuple

if TYPE_CHECKING:                      # pragma: no cover
    from .pricing import ModelResult


@dataclass
class WriteIntent:
    slug: str
    uuid: str
    model_key: str
    target: float                  # 目标 pctOff
    target_price: Optional[float]
    result: "ModelResult"
    line: str                      # 下发成功后写日志的那一行
    prev_pcts: Tuple[float, ...]   # 我最近写过的价（给 market.drop_my_stale 认自己）
    reason: str
    at: float                      # 这个决策是拿哪一刻的数据算的
    seq: int = 0                   # 同一模型的先后序号：小的过期作废
    # 写之前，簿里**目标那个价位**已经有几家（不含我）。下一拍拿它和簿里的人数一比，
    # 就知道平台到底把不把我这一块挂到新价上（涨了 ≈ 我这一整块 = 已经挂上）。
    tier: Optional[int] = None
