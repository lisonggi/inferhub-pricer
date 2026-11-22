# -*- coding: utf-8 -*-
"""测试共用：造 ModelFacts / ModelEstimate 的小工具。

故意**不**直接构造 dataclass，而是走 sensing.build —— 这样测控制层时，
"对手几家"就是感知层真实算出来的，跟线上一条路径。
"""
from __future__ import annotations

from inferhub_pricer import sensing
from inferhub_pricer.estimate import ModelEstimate
from inferhub_pricer.price import price_of


def make_facts(official: float = 10.0, my_pct=80.0, book=((2.0, 30),),
               my_live=None, not_priced: bool = False,
               sales=None, model: str = "cc/m1", max_ask=None, listed: int = 10,
               also_mine=(), sus_pct: float = 0.0, active_pct=None,
               my_total=None):
    """book = [(价位, 该档卖家数)]（含我自己）；my_live = 我在架账号数（只做减法）。

    "扣掉我"用的是 `market.minus_me`：从簿里扣掉 my_live 家（读不到就按 1 家）。
    测"没对手/整档都是我"这类场景时，把 my_live 传成和整档家数一样大即可。
    """
    ask = None if not_priced else (price_of(official, my_pct) if my_pct is not None else None)
    row = {
        "officialInputPerMtok": str(official),
        "pctOff": None if my_pct is None else str(my_pct),
        "askInputPerMtok": "0" if not_priced else (str(ask) if ask else "0"),
        "enabled": True,
        "enabledProviderCount": listed,
        "planBlockedProviderCount": 0,
        "maxAskIn": None if max_ask is None else str(max_ask),
        "cheapestActivePct": active_pct,
    }
    card = {"pricePointsIn": [[p, c] for p, c in book]}
    return sensing.build(row, card, {}, model, my_live=my_live, also_mine=also_mine,
                         sus_pct=sus_pct, sales=sales, my_total=my_total)


def make_est(model: str = "cc/m1", **kw) -> ModelEstimate:
    est = ModelEstimate(model=model)
    for key, value in kw.items():
        setattr(est, key, value)
    return est
