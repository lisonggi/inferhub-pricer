# -*- coding: utf-8 -*-
"""感知层：把平台给的原始数据整理成"事实"。

这一层只做**读**和**算事实**，不做任何判断、不碰钱：

    ModelFacts   一个模型此刻的全部事实（对手、市场、我的成交）
    build()      平台行 -> ModelFacts

为什么单独成层：之前的 engine.build_context 把"读事实"和"做判断"揉在一起，
导致每加一条策略就要改好几处。现在判断全部在 control.py（纯函数），
这里只负责"把平台说的事情翻译成人话"。

## 关于「撮合簿里哪几家是我」

`pricePointsIn` 是「价位 -> 卖家数」，而平台**没有**任何按模型的账号数字段
（`enabledProviderCount` 是 upstream 级的，21 个模型都返回同一个数）。

"我在这一档有几家"可以量出来，但**不是** `routable`（在售账号数）：

| 量法 | 结果 |
|---|---|
| 把价搬到一个空价位，看簿里出现几家 | 这个模型真挂出去的家数（精确） |
| 2026-12-02 实测（cbcn，在售 305） | `deepseek-v4.1-flash` 305 家 / `kimi-k3.1-pro` 214 家 |

在售数是"这个号在任何模型上还能接单"，每个模型能挂出去多少号**是平台按模型算的**
（额度用完的号整号出簿，某些号在某个模型上就是没挂）。所以：

- 量到过就记在 `store.ModelRecord.listed` 里，之后每拍都用它当 k；
- 写价搬家时用"写之前那一档的家数"和现在一比，涨了多少 = 搬过去几家（自动量，不打扰用户）；
- 都没量到就只给**上限**（min(在售, 现价那一档家数)），扣自己绝不越过它 ——
  宁可多扣（方向是主力价往上移 = 抬价），也不能把同价对手当成自己。
"""
from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Optional, Sequence, Tuple

from . import market as market_mod
from .ladder import parse_price_points
from .price import price_of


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
    """撮合簿里某个价位有几家卖家（簿里没有这个价位 = 0 家）。

    判据只此一份：`market.count_at`。
    """
    return market_mod.count_at(book, price)


def _ref_shift_pp(before, after, official) -> float:
    """两个价位（具体价格）换成折扣之后的差（pp）。算不出来就当 0（不拦）。"""
    try:
        off = float(official or 0.0)
        if off <= 0 or not before or not after:
            return 0.0
        return abs(100.0 * (float(before) - float(after)) / off)
    except (TypeError, ValueError):
        return 0.0


# ---------------------------------------------------------------------------
# 事实
# ---------------------------------------------------------------------------
@dataclass
class ModelFacts:
    """一个模型此刻的事实。控制层只读这个对象，不再碰原始 JSON。"""
    model: str
    official: float
    # 我的价格（一条报价管全部账号）
    my_pct: Optional[float] = None
    my_price: Optional[float] = None
    not_priced: bool = False
    # 对手簿（已扣掉我，已剔恶意竞价）
    floor: Optional[float] = None          # 最低合法价
    floor_units: int = 0                   # 最低价那一档几家
    ref_price: Optional[float] = None       # 市场主力价（跳过零星小档）
    ref_units: int = 0                      # 主力那一档有几家
    thin_units: int = 0                     # 比主力价更便宜、但只有零星几家的卖家数
    second: Optional[float] = None          # 次低（对手）价
    sellers: int = 0                        # 剩下的卖家总数
    depth_below: int = 0                    # 比我更便宜的档位数（已扣我）
    market_flag: str = ""                   # "" / dump / outlier（恶意竞价判定）
    market_note: str = ""                   # 判定说明（人话）
    removed: int = 0                        # 从簿里扣掉了几家（我自己；只用于日志）
    my_block: int = 0                       # 我这一整块挂单有几家（= 在售账号数，扣自己用的口径）
    stale: int = 0                          # 剔掉几个"接不了单"的陈旧价位（只用于日志）
    # 我在簿里那一档的"同价对手"有几家（= 那一档家数 − 我真正挂出去的家数）。
    # None = 不知道（簿还没挂上我这次的价格 / 这一档里有多少是我的量不准）。
    rivals_at_mine: Optional[int] = None
    book_synced: Optional[bool] = None      # 簿里现价那一档确实是我的块
    # 这个模型**真被平台挂出去**多少个号（每个模型都不一样，见 store.ModelRecord.listed）。
    # None = 还没量到过；`listed_exact` = False 时这只是上限（簿里这一档的家数）。
    listed: Optional[int] = None
    listed_exact: bool = False
    listed_how: str = ""                    # 这个数是怎么来的（人话，进界面/日志）
    # 市场侧（平台给的公开数据，不参与定价）
    market_min: Optional[float] = None      # 全市场最低成交价
    max_ask_price: Optional[float] = None   # 平台允许的最贵挂单价
    # 我的成交
    my_sales: int = 0                       # 最近窗口我成交了多少笔
    my_window: float = 1800.0               # 那个窗口有多长（秒）：折算"单/小时"用
    last_sale_ago: Optional[int] = None
    # 手动锁（用户在界面上亲手定的价；引擎从 store 读出来塞进来，sensing 不管）
    manual_pct: Optional[float] = None
    manual_until: float = 0.0
    # 原始簿（含我，只用于展示/排错）
    book_raw: Tuple[Tuple[float, int], ...] = ()
    rival_book: Tuple[Tuple[float, int], ...] = ()
    clean_book: Tuple[Tuple[float, int], ...] = ()   # 剔掉恶意竞价之后真正算数的档

    @property
    def rival_floor_pct(self) -> Optional[float]:
        """最低合法价那一档对应的折扣 %。"""
        if not self.floor or not self.official:
            return None
        return 100.0 * (1.0 - float(self.floor) / float(self.official))


# ---------------------------------------------------------------------------
# 构造事实
# ---------------------------------------------------------------------------
# 撮合簿 40~60 秒才刷新；这段时间里簿里还是我上一档的价（决定先扣哪一档）。
BOOK_SETTLE_SECONDS = 90.0

# 「剔除死挂单」最多允许把市场主力价挪动这么多 pp。平台那个字段（cheapestActivePct）
# 偶尔会抽风（2026-11-30：14 -> 50），照它剔会把真实对手整片抹掉，主力价一次挪 18pp，
# 价格就被顶到平台的极端价位。字段只该用来清掉"便宜一点的零星僵尸单"，挪不动这么多。
STALE_MAX_REF_SHIFT_PP = 2.5


def build(row: dict, card_model: Optional[dict], market_row: Optional[dict],
          model_key: str, my_live: Optional[int] = None,
          also_mine: Sequence[Optional[float]] = (),
          mine_age: Optional[float] = None,
          sus_pct: float = 0.0,
          sales: Optional[dict] = None,
          my_total: Optional[int] = None,
          prev_tier: Optional[int] = None,
          prev_tier_pct: Optional[float] = None,
          prev_listed: Optional[int] = None,
          prev_listed_live: Optional[int] = None) -> Optional[ModelFacts]:
    """平台行 -> ModelFacts。返回 None 表示这个模型没法定价（官方价缺失）。

    参数
        my_live    我在架账号数（= pool.routable）：它是**上限**，不是每个模型的挂单数
        also_mine  我最近写入过的价（簿刷新滞后 / 额度抽干时，旧价那一档里还是我）
        mine_age   上次写入到现在多少秒：≤90 秒按"簿里还是旧价"扣，否则按"现价那一档是我"扣
        sus_pct    绝对砸价线（官方价的百分之几），用于剔恶意竞价
        my_total   我这个 upstream 的账号总数（在售读不到时按它扣）
        prev_tier  写这次价之前，簿里"这个价"那一档有几家（不含我）。和现在的人数一比，
                   就知道平台有没有把我这一整块挂到新价上 —— 涨了多少 = 搬过去几家（精确）。
        prev_listed 上次量到"这个模型真被平台挂出去几个号"（store.ModelRecord.listed）。
                   每个模型都不一样（2026-12-02 实测：同一个上游 305 在售，一个模型挂 305 家、
                   另一个只挂 214 家），只能量、不能从账号数推。
        prev_listed_live  量到那个数的时候在售账号数（`ModelRecord.listed_live`）：
                   账号增减以后按增减量平移这个测量值。
    """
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

    # 把我自己从簿里扣掉（规则只有一份：market.minus_me）。
    #
    # 扣几家和扣哪一档是**两个**问题：
    #   扣几家 = 这个模型真被平台挂出去几个号（`listed`，每个模型都不一样）
    #   扣哪档 = 平台把我这一块挂到哪个价位上了（`published` / `mine_published`）
    #
    # 为什么"扣几家"不能用在售账号数（2026-12-02 实测 cbcn，在售 305）：
    # 把 deepseek-v4.1-flash 挪到一个空价位 -> 簿里出现 305 家（我全部在售号都在）；
    # 同样操作 kimi-k3.1-pro 只出现 214 家。在售数是"这个号在任何模型上还能接单"，
    # 不等于"这个号在这个模型上挂着"。拿 305 去扣只有 233 家（我 214 + 对手 19）的那一档，
    # 会把 19 个同价对手一起扣掉 —— 主力价就不是市场价了。
    live_block = market_mod.my_units(my_live, my_total)   # 在售账号数（上限口径）
    at_mine = market_mod.count_at(book, my_ask)           # 现价那一档几家（含我）
    # 平台把我这次的价格挂上去了没有？拿"写之前那个价位的家数"和现在比：
    # 涨了 = 我这一块挂上去了；一点没涨 = 那还是原来那批同价对手。
    # 阈值取"整块的四分之一、最多 20 家"：按在售数的一半当阈值时，真挂出去的号
    # 比在售数少很多（214 / 305）就会把"确实挂上了"误判成"没挂上"。
    published: Optional[bool] = None
    moved = 0
    if prev_tier is not None and my_ask and my_pct is not None and prev_tier_pct is not None:
        try:
            same_price = abs(float(prev_tier_pct) - float(my_pct)) < 0.05
        except (TypeError, ValueError):
            same_price = False
        if same_price:
            moved = at_mine - int(prev_tier)
            published = moved >= max(1, min(live_block // 4, 20))

    prev_prices = tuple(price_of(official, p) for p in also_mine if p is not None)
    settle = mine_age is not None and float(mine_age) <= BOOK_SETTLE_SECONDS
    mine = (my_ask, *prev_prices)          # 现价在前，最近写过的价在后

    listed: Optional[int] = None
    listed_exact = False
    listed_src = ""
    listed_how = ""
    # "涨了多少"只有在**刚写完那一会儿**才等于"我搬过去几家"：隔久了同价对手也会进出，
    # 线上实测（8 小时后读）某一档涨了 374 家，比在售数还多 —— 那是"我 302 + 对手进出 72"。
    # 而且搬家是**分批**上簿的：写完 40 秒读到"涨了 74 家"不等于"我只挂出去 74 家"
    # （2026-12-02 线上就是这样，一存下去就变成"扣 74 家"→ 228 个自己的号被当成对手）。
    moved_fresh = mine_age is not None and float(mine_age) <= BOOK_SETTLE_SECONDS * 3
    base = int(prev_listed) if (prev_listed is not None and int(prev_listed) > 0) else 0
    if published and moved > 0:
        complete = (moved_fresh and moved <= live_block + max(2, live_block // 20)
                    and moved >= base and (base > 0 or moved >= live_block))
        if complete:
            listed, listed_exact, listed_src = max(int(moved), base), True, "moved"
            listed_how = "写价搬过去 %d 家" % moved
        elif base > 0:
            # 只读到一部分（还在搬）：用上次量到的，别把下限当成测量值。
            listed, listed_src = base, "remembered"
            listed_how = "搬家中（这一拍只读到 %d 家），先用上次量到的 %d 家" % (moved, base)
        else:
            listed, listed_src = min(live_block, at_mine), "bound"
            listed_how = "正在搬（这一拍只读到 %d 家），先按上限 %d 家算" % (listed, moved)
    elif prev_listed is not None and int(prev_listed) > 0:
        # 量到过：<= 在售数就是真量到的值（精确）；比在售数还大说明那是"涨幅里混着对手进出"
        # 的旧记录，只能按在售数封顶当上限用。
        listed = min(int(prev_listed), live_block)
        listed_src = "remembered"
        listed_exact = int(prev_listed) <= live_block
        listed_how = "上次量到 %d 家" % int(prev_listed)
        if not listed_exact:
            listed_how = "最多 %d 家（旧记录 %d 家比在售数还大，不当精确值）" % (
                listed, int(prev_listed))
        elif prev_listed_live and int(prev_listed_live) != live_block:
            # 账号增减了：新号也会挂上去，老号抽干了也会掉出来 —— 按增减量平移，
            # 但只当**估计**（新号未必在这个模型上还有额度）。
            shift = live_block - int(prev_listed_live)
            listed = max(1, min(live_block, int(prev_listed) + shift))
            listed_exact = False
            listed_how = "上次量到 %d 家（当时在售 %d，现在 %d，按增减平移）" % (
                int(prev_listed), int(prev_listed_live), live_block)
        if published is not False and at_mine and at_mine < listed:
            listed, listed_exact = int(at_mine), False
            listed_how = "簿里只剩 %d 家（号少了）" % at_mine
    elif published is False:
        listed_how = "刚写完、簿还没刷新"
    elif at_mine > 0 and not settle:
        # 稳定状态（不是刚写完）而现价那一档装不下我全部在售号：多半是"这个模型只挂出去
        # 一部分号"。这时只敢给上限 —— 那一档的家数（再多的部分无法确认是不是我的）。
        listed, listed_src = min(live_block, at_mine), "bound"
        listed_how = "最多 %d 家（簿里这一档只有 %d 家）" % (listed, at_mine)

    block = live_block if not listed else min(live_block, int(listed))

    if not my_ask:
        book_synced, rivals_at_mine = None, None
    elif published is False:
        # 写价那一刻这一档没涨 = 那还是原来那批同价对手，我的块还在旧价上（簿慢一拍）。
        # 只报"不知道"，**绝不报"簿里没我"** —— 那是正常的 40~60 秒延迟。
        book_synced, rivals_at_mine = None, None
    elif listed_src in ("moved", "remembered") or at_mine >= live_block:
        # 有测量值就按测量值算；没量过时"装得下我这一整块"也算已知（老口径）。
        budget_k = int(listed) if listed_src in ("moved", "remembered") else live_block
        book_synced = at_mine >= budget_k
        rivals_at_mine = max(0, at_mine - budget_k) if book_synced else None
    elif settle:
        # 刚写完（≤90 秒）：簿 40~60 秒才刷新，这段时间里现价那一档本来就可能还没我 ——
        # 只报"不知道"，**绝不报"簿里没我"**。
        # （2026-12-02 用户："一会儿簿里没找到、一会儿额度用完，整个项目全是 bug" ——
        #   每改一次价就闪一次红字，看着像整个程序坏了。）
        book_synced, rivals_at_mine = None, None
    else:
        # 簿里这一档装不下我全部在售号，又没量过"这个模型挂出去几个" ——
        # 这一档里有多少是我的说不准，别编一个对手数（可能全是我的）。
        # 只有"这个价位上一个人都没有"才算真的没挂上。
        book_synced = False if at_mine == 0 else None
        rivals_at_mine = None

    rival, removed = market_mod.minus_me(
        book, mine, block, my_total=None, settle=settle,
        mine_published=published)
    # 我的写入还没生效时（额度抽干 / 冷却），簿里某一档其实是我自己 —— 按
    # "最近写过的价 + 家数不超过我的账号总数"认出来并剔掉，否则它会变成主力价。
    rival, stale_mine = market_mod.drop_my_stale(
        rival, current=my_ask,
        recent=(price_of(official, p) for p in also_mine if p is not None),
        my_total=my_total)
    # 剔掉接不了单的死挂单（额度抽干 / 冷却）。平台自己报了"最便宜的活跃价"，
    # 簿里比它便宜 1pp 以上的档是死挂单 —— 但只允许它剔"零星的一小撮"：
    # 剔之前后主力价如果挪了 2.5pp 以上，说明这个字段说的不是这本簿（抽风），整体不剔。
    stale_tiers, stale = market_mod.drop_stale(rival, official, row.get("cheapestActivePct"))
    if stale_tiers != rival:
        before = market_mod.view(rival, official, sus_pct=sus_pct, my_block=block).ref_price
        after = market_mod.view(stale_tiers, official, sus_pct=sus_pct, my_block=block).ref_price
        shift = _ref_shift_pp(before, after, official)
        if shift > STALE_MAX_REF_SHIFT_PP:
            stale_tiers, stale = rival, 0
    rival = stale_tiers
    stale += stale_mine
    # 「市场价」的唯一算法。`my_block` 让"我占多数的档"不参与选主力价 ——
    # 否则主力价就是我自己，价格被自己钉死（见 market._reference）。
    view = market_mod.view(rival, official, sus_pct=sus_pct, my_block=block)

    depth_below = 0
    if my_ask:
        depth_below = sum(1 for p, c in rival
                          if (c or 0) > 0 and p < float(my_ask)
                          and abs(p - float(my_ask)) > 1e-12)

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
        floor=view.floor, floor_units=view.floor_units,
        ref_price=view.ref_price, ref_units=view.ref_units, thin_units=view.thin_units,
        second=view.second, sellers=view.sellers, depth_below=depth_below,
        market_flag=view.flag, market_note=view.note,
        removed=removed, stale=stale,
        my_block=block,
        rivals_at_mine=rivals_at_mine, book_synced=book_synced,
        listed=listed, listed_exact=listed_exact, listed_how=listed_how,
        market_min=f((market_row or {}).get("minAskIn")),
        max_ask_price=f(row.get("maxAskIn")),
        my_sales=my_sales,
        my_window=window,
        last_sale_ago=last_ago,
        book_raw=tuple(book),
        rival_book=tuple(rival),
        clean_book=tuple(view.tiers),
    )
