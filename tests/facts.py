# -*- coding: utf-8 -*-
"""测试共用：造 ModelFacts / ModelEstimate 的小工具。

故意**不**直接构造 dataclass，而是走 sensing.build —— 这样测控制层时，
"我几家 / 对手几家"就是感知层真实算出来的，跟线上一条路径。
"""
from __future__ import annotations

import time

from inferhub_pricer import sensing
from inferhub_pricer.estimate import ModelEstimate
from inferhub_pricer.price import price_of


def make_facts(official: float = 10.0, my_pct=80.0, book=((2.0, 30),), slot=None,
               routable=None, not_priced: bool = False, drained=None, remaining=None,
               sales=None, swap=None, prev_nobook: bool = False, streak: int = 0,
               model: str = "cc/m1", max_ask=None, listed: int = 10,
               market_volume=None, market_tokens=None, market_avg=None):
    """book = [(价位, 该档卖家数)]；slot = 实测我几家（None = 还没量出来）。"""
    ask = None if not_priced else (price_of(official, my_pct) if my_pct is not None else None)
    row = {
        "officialInputPerMtok": str(official),
        "pctOff": None if my_pct is None else str(my_pct),
        "askInputPerMtok": "0" if not_priced else (str(ask) if ask else "0"),
        "enabled": True,
        "enabledProviderCount": listed,
        "planBlockedProviderCount": 0,
        "maxAskIn": None if max_ask is None else str(max_ask),
        "avgPriceRequests": market_volume,
        "marketPromptTokensToday": market_tokens,
        "avgPriceIn": None if market_avg is None else str(market_avg),
    }
    card = {"pricePointsIn": [[p, c] for p, c in book]}
    slot_rec = None if slot is None else {"k": slot, "ts": time.time(), "method": "probe"}
    return sensing.build(row, card, {}, model, routable=routable, drained_ratio=drained,
                         remaining_pct=remaining, sales=sales, slot_rec=slot_rec,
                         swap=swap, prev_nobook=prev_nobook, streak=streak)


def make_est(model: str = "cc/m1", **kw) -> ModelEstimate:
    est = ModelEstimate(model=model)
    for key, value in kw.items():
        setattr(est, key, value)
    return est
