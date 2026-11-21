# -*- coding: utf-8 -*-
"""感知层：把平台给的原始数据整理成"事实"。

这一层只做**读**和**算事实**，不做任何判断、不碰钱：

    ModelFacts   一个模型此刻的全部事实（对手、市场、产能、我的成交）
    build()      平台行 -> ModelFacts

为什么单独成层：之前的 engine.build_context 把"读事实"和"做判断"揉在一起，
导致每加一条策略就要改好几处。现在判断全部在 control.py（纯函数），
这里只负责"把平台说的事情翻译成人话"。

## 关于「撮合簿里哪几家是我」

`pricePointsIn` 是「价位 -> 卖家数」，而平台**没有**任何按模型的账号数字段
（`enabledProviderCount` 是 upstream 级的，21 个模型都返回同一个数）。

不需要去测「我到底挂出了几家」：定价意图已经由用户选的档位决定，我几家只影响
"算市场主力价时要把自己从簿里剔掉多少"。剔自己的规则见 `_remove_self`：
用平台给的 `/publisher/pool.routable`（这个 upstream 现在能接单的账号数）当上界。
"""
from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Optional, Tuple

from . import market as market_mod
from .ladder import build_ladder, parse_price_points
from .price import close_price, price_of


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


def _remove_self(tier: int, routable: Optional[int]) -> int:
    """这条价位上要剔掉几家「我自己」。

    平台把**每一个账号**都算成一个卖家，所以我的 k 个账号会让我这一档多出 k 家。
    我在这条价位上的家数 ≤ 这个 upstream 能接单的账号数（routable，平台给的）。

        档里家数 >  routable  -> 剔掉 routable，剩下的必定是对手（这一档有别人）
        档里家数 <= routable  -> 可能全是我，整档剔掉，去看真实的市场主力

    两个方向都不是免费的，故意选「多剔」：

    * 少剔（只剔 1 家）：我这 54 个号会把"我自己"变成市场主力价 -> 永远已对齐、
      永远不动；更糟的是"抢单"档会一直追着自己的影子往下让（每轮 0.1pp 滑到底）。
    * 多剔：最多是把"对手和我同价"的那几家也当成我 -> 主力价上移到真实市场 ->
      按档位抬价。抬价不亏钱，而且成交掉了会由「不领跌」这条护栏挡住下一次让价。

    读不到 routable 时只剔 1 家（最少假设），这时市场主力可能仍是自己 —— 由控制层
    的「不领跌」护栏兜底（见 docs/core-logic.md）。
    """
    if tier <= 0:
        return 0
    if routable is None or int(routable) <= 0:
        return min(int(tier), 1)
    return min(int(tier), int(routable))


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
    # 撮合簿（已剔除我自己）
    tier_units: int = 0                    # 我这个价位一共几家（含我，展示用）
    removed: int = 0                       # 从这一档剔掉了几家（我自己）
    depth_below: int = 0                   # 比我更便宜的档位数（已剔除我）
    floor: Optional[float] = None          # 最便宜的**对手**挂单价
    ref_price: Optional[float] = None      # 市场主力价（跳过零星小档）
    ref_units: int = 0                     # 主力那一档有几家
    thin_units: int = 0                    # 比主力价更便宜、但只有零星几家的卖家数
    second: Optional[float] = None         # 次低（对手）价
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
    # 手动锁（用户在界面上亲手定的价；引擎从 store 读出来塞进来，sensing 不管）
    manual_pct: Optional[float] = None
    manual_until: float = 0.0
    # 原始簿（含我，只用于展示/排错；判定一律用剔除我之后的对手价）
    book_raw: Tuple[Tuple[float, int], ...] = ()
    rival_book: Tuple[Tuple[float, int], ...] = ()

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
    def rival_floor_pct(self) -> Optional[float]:
        """最低价那一档（已剔除我）对应的折扣 %。"""
        if not self.floor or not self.official:
            return None
        return 100.0 * (1.0 - float(self.floor) / float(self.official))


# ---------------------------------------------------------------------------
# 构造事实
# ---------------------------------------------------------------------------
def build(row: dict, card_model: Optional[dict], market_row: Optional[dict],
          model_key: str, routable: Optional[int] = None,
          drained_ratio: Optional[float] = None,
          remaining_pct: Optional[float] = None,
          sales: Optional[dict] = None) -> Optional[ModelFacts]:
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
    tier = count_at(book, my_ask)

    # 把我自己从簿里剔掉：剩下的才是真对手（规则见 _remove_self）
    removed = _remove_self(tier, routable)
    ladder = build_ladder(card_model, my_ask, removed, side="in")
    view = market_mod.view(ladder.units, official)     # 「市场价」的唯一算法
    depth_below = 0
    if my_ask:
        depth_below = sum(1 for p, c in ladder.units
                          if (c or 0) > 0 and p < float(my_ask)
                          and not close_price(p, float(my_ask)))

    # 我的成交 / 额度
    window = float((sales or {}).get("window") or 1800.0)
    now = float((sales or {}).get("now") or time.time())
    last_ts = (sales or {}).get("by_model", {}).get(model_key)
    last_ago = None if not last_ts else int(max(0.0, now - float(last_ts)))
    my_sales = int(((sales or {}).get("window_by_model")
                    or (sales or {}).get("count_by_model") or {}).get(model_key) or 0)

    return ModelFacts(
        model=model_key,
        official=official,
        my_pct=None if not_priced else my_pct,
        my_price=None if not_priced else (
            my_ask if my_ask is not None else
            (price_of(official, my_pct) if my_pct is not None else None)),
        not_priced=not_priced,
        tier_units=tier,
        removed=removed,
        depth_below=depth_below,
        floor=ladder.floor,
        ref_price=view.ref_price, ref_units=view.ref_units, thin_units=view.thin_units,
        second=(ladder.units[1][0] if len(ladder.units) > 1 else None),
        rival_units=ladder.floor_units,
        deeper_supply=ladder.supply_units,
        market_min=f((market_row or {}).get("minAskIn")),
        max_ask_price=f(row.get("maxAskIn")),
        market_volume=i(row.get("avgPriceRequests")),
        market_avg_price=f(row.get("avgPriceIn")),
        market_tokens_today=i(row.get("marketPromptTokensToday")),
        my_sales=my_sales,
        last_sale_ago=last_ago,
        routable=routable,
        drained_ratio=drained_ratio,
        remaining_pct=remaining_pct,
        book_raw=tuple(book),
        rival_book=tuple(ladder.units),
    )
