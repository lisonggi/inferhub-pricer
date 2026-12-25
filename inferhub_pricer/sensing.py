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

我用的是**在售账号数**（`/publisher/pool` 的 `routable`，也就是界面上的「在售」）：
它是平台自己算的"这个号此刻能接单"，实时刷新（实时模式每拍都读）。

    这一档家数 >= 在售数  ->  这一档装得下我全部在售号，多出来的是同价对手
    这一档家数 <  在售数  ->  簿还没刷新（40~60 秒）/ 这个模型上只挂出去一部分
                              —— 说不准，就不编对手数（整档都当我的扣，方向是抬价）

> 2026-12-02 曾经试过"按模型实测挂出去几家"（搬到空价位数一遍）：每个模型确实不一样
> （22 个模型 = 在售数，`kimi-k3.1-pro` 只有 248/297），但那个测量**不可靠也不实时**
> （搬家分批上簿、账号天天变、还要真的改价两次）。用户拍板：**去掉它，用在售数**。
> 宁可少算几家对手，也不用一个会漂的数。
"""
from __future__ import annotations

import math
import time
from dataclasses import dataclass
from typing import Optional, Sequence, Tuple

from . import market as market_mod
from .ladder import parse_price_points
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
    floor_units: int = 0                   # 最便宜档几家
    ref_price: Optional[float] = None       # 市场主力档（跳过零星小档）
    ref_units: int = 0                      # 主力那一档有几家
    thin_units: int = 0                     # 比主力档更便宜、但只有零星几家的卖家数
    second: Optional[float] = None          # 次低（对手）价
    sellers: int = 0                        # 剩下的卖家总数
    depth_below: int = 0                    # 比我更便宜的档位数（已扣我）
    market_flag: str = ""                   # "" / dump / outlier（恶意竞价判定）
    market_note: str = ""                   # 判定说明（人话）
    removed: int = 0                        # 从簿里扣掉了几家（我自己；只用于日志）
    my_block: int = 0                       # 我这一整块挂单有几家（= 在售账号数，扣自己用的口径）
    effective_units: Optional[int] = None   # 这个模型上我实际挂出去几个号（观察值）
    effective_pct: Optional[float] = None   # 在哪个折扣价上观察到的（部分块才有值）
    self_uncertain: bool = False            # 扣掉的我比在售数少：可能需要账号级核对
    stale: int = 0                          # 剔掉几个"接不了单"的陈旧价位（只用于日志）
    rivals_at_mine: Optional[int] = None
    book_synced: Optional[bool] = None      # 簿里现价那一档确实是我的块（= 在售数装得下）
    # 市场侧（平台给的公开数据，不参与定价）
    market_min: Optional[float] = None      # 全市场最低成交价
    max_ask_price: Optional[float] = None   # 平台允许的最贵挂单价
    # 我的成交
    my_sales: int = 0                       # 最近窗口我成交了多少笔
    my_window: float = 1800.0               # 那个窗口有多长（秒）：折算"单/小时"用
    last_sale_ago: Optional[int] = None
    # 手动价（用户在界面上亲手定的价；引擎从 store 读出来塞进来，sensing 不管）
    manual_pct: Optional[float] = None
    manual_until: float = 0.0
    manual_active: bool = False          # 有效期内（含永久）
    manual_permanent: bool = False       # 永久有效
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

# 「剔除死挂单」最多允许把市场主力档挪动这么多 pp。平台那个字段（cheapestActivePct）
# 偶尔会抽风（2026-11-30：14 -> 50），照它剔会把真实对手整片抹掉，主力档一次挪 18pp，
# 价格就被顶到平台的极端价位。字段只该用来清掉"便宜一点的零星僵尸单"，挪不动这么多。
STALE_MAX_REF_SHIFT_PP = 2.5


# 平台簿里"我这一块所在档"的家数允许比在售数少这么多：账号池 10 秒一刷、撮合簿 40~60 秒一刷，
# 中间差 1~几家常事。差这一点点不缩小整块，就会把**自己的挂单**当成对手留成主力档
# （2026-12-15 线上：在售 359、簿里 358 -> minus_me 认不出我，主力档=我的价，压价档每拍 -0.1）。
MY_BLOCK_TOLERANCE_PCT = 0.02


def build(row: dict, card_model: Optional[dict], market_row: Optional[dict],
          model_key: str, my_live: Optional[int] = None,
          also_mine: Sequence[Optional[float]] = (),
          mine_age: Optional[float] = None,
          sus_pct: float = 0.0,
          sales: Optional[dict] = None,
          my_total: Optional[int] = None,
          prev_tier: Optional[int] = None,
          prev_tier_pct: Optional[float] = None,
          ref_min_pct_of_mine: Optional[float] = None,
          ref_min_units: Optional[int] = None,
          effective_units: Optional[int] = None,
          effective_pct: Optional[float] = None,
          my_tiers: Optional[dict] = None) -> Optional[ModelFacts]:
    """平台行 -> ModelFacts。返回 None 表示这个模型没法定价（官方价缺失）。

    参数
        my_live    我在架账号数（= pool.routable，界面上的「在售」）：扣自己用的就是它
        also_mine  我最近写入过的价（簿刷新滞后 / 额度抽干时，旧价那一档里还是我）
        mine_age   上次写入到现在多少秒：≤90 秒按"簿里还是旧价"扣，否则按"现价那一档是我"扣
        sus_pct    绝对砸价线（官方价的百分之几），用于剔恶意竞价
        my_total   我这个 upstream 的账号总数（在售读不到时按它扣）
        prev_tier  写这次价之前，簿里"这个价"那一档有几家（不含我）。和现在的人数一比，
                   就知道平台有没有把我这一整块挂到新价上（涨了 = 挂上了）。
        effective_units / effective_pct
                   上一拍观察到的"这个模型实际挂出去几个号"（按模型，不是全局在售数）
        my_tiers   账号级核对：{折扣%: 我的账号数}（在售账号 × /publisher/providers/{id}/asks）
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
    # k = **在售账号数**（`/publisher/pool` 的 `routable`，界面上的「在售」）。
    # 平台把我在架上的每一个账号都算一个卖家，所以我在簿里那一块就是它。
    # `routable` 是平台自己算的、实时刷新（实时模式每拍都读一份），不靠猜、不靠量。
    #
    # 扣哪一档：簿里家数装得下这一整块的才算我的（`published` 再补一刀：
    # 写价那一刻这一档涨了没有）。
    live_block = market_mod.my_units(my_live, my_total)   # 在售账号数（= k）
    at_mine = market_mod.count_at(book, my_ask)           # 现价那一档几家（含我）
    if my_live is not None and int(my_live) <= 0 and my_ask and at_mine > 0:
        # 在售是 0（全抽干）而簿里却有"我现价"那一档：那不可能是我（一个号都接不了单），
        # 全是同价对手。这时拿账号总数当 k 会把整档对手当成自己 —— 主力档被抬到最贵、
        # 价格还跟着跳（2026-12-04 线上：全抽干时把 50.1% 的 135 家对手扣掉，
        # 主力档从 88% 跳到 50%）。只按 1 家扣（抬价方向），其余交给 drop_my_stale。
        live_block = 1
    settle = mine_age is not None and float(mine_age) <= BOOK_SETTLE_SECONDS
    # 平台把我这次的价格挂上去了没有？拿"写之前那个价位的家数"和现在比：
    # 涨了 = 我这一块挂上去了；一点没涨 = 那还是原来那批同价对手。
    #
    # 只在**刚写完的 settle 窗口**里判：隔久了，这一档的家数早就被对手进出磨平了，
    # "没涨"再也不能说明"还没挂上"。而 `mine_published=False` 会让 `minus_me` 优先去扣
    # 旧价那一档 —— 在售只有 1~2 个号时任何档都"装得下我"，那就会去扣对手的聚集档、
    # 把自己留在现价那一档，主力档又变成自己的价（2026-12-04 线上）。
    published: Optional[bool] = None
    moved = 0
    if (settle and prev_tier is not None and my_ask and my_pct is not None
            and prev_tier_pct is not None):
        try:
            same_price = abs(float(prev_tier_pct) - float(my_pct)) < 0.05
        except (TypeError, ValueError):
            same_price = False
        if same_price:
            moved = at_mine - int(prev_tier)
            published = moved >= max(1, min(live_block // 4, 20))

    prev_prices = tuple(price_of(official, p) for p in also_mine if p is not None)
    mine = (my_ask, *prev_prices)          # 现价在前，最近写过的价在后

    # ---- 这个模型上"我实际挂出去几个号" ---------------------------------
    # 账号池的 routable 是账号级口径；一个模型可能只有一部分号实际挂出（额度按模型
    # 消耗）。平台没有每模型有效数，只能用两样东西推：
    #   1) 账号级核对（my_tiers：在售账号 × 每个模型的 pctOff -> 每档我有几个号）；
    #   2) 上一拍观察到的这个模型的有效块（effective_units / effective_pct）。
    tier_cfg: dict = {}
    for raw_pct, raw_count in (my_tiers or {}).items():
        try:
            pct = round(float(raw_pct), 1)
            cnt = int(raw_count)
        except (TypeError, ValueError):
            continue
        if pct > 0 and cnt > 0:
            tier_cfg[pct] = tier_cfg.get(pct, 0) + cnt
    configured = [(price_of(official, p), c) for p, c in sorted(tier_cfg.items())]
    configured_total = sum(tier_cfg.values())
    configured_at_current = bool(my_ask and any(
        close_price(pr, my_ask) for pr, _ in configured))

    eff_prev = None
    if effective_units is not None:
        try:
            eff_prev = int(effective_units)
        except (TypeError, ValueError):
            eff_prev = None
    if eff_prev is not None and (eff_prev <= 0 or eff_prev > live_block):
        eff_prev = None
    known_current_prev = bool(
        eff_prev is not None and effective_pct is not None and my_pct is not None
        and abs(float(effective_pct) - float(my_pct)) < 0.05)

    candidate_prices = [p for p in (my_ask, *prev_prices) if p]
    if configured:
        candidate_prices.extend(pr for pr, _ in configured)
    full_holder_live = any(
        market_mod.count_at(book, p) >= live_block for p in candidate_prices)

    eff_obs: Optional[int] = None
    if my_live is not None and int(my_live) > 0 and my_ask:
        if configured_total > 0:
            # 账号级核对：逐档看"配置了几个、簿里这一档有几家"。
            listed = sum(min(c, market_mod.count_at(book, pr))
                         for pr, c in configured)
            if listed > 0:
                eff_obs = min(live_block, configured_total, listed)
        elif at_mine >= live_block:
            eff_obs = live_block
        elif at_mine > 0:
            tolerance = max(1, int(math.ceil(live_block * MY_BLOCK_TOLERANCE_PCT)))
            nearly_mine = at_mine >= live_block - tolerance
            if nearly_mine or (not full_holder_live
                               and (published is not False or known_current_prev)):
                eff_obs = at_mine

    if eff_obs is not None:
        effective = eff_obs
    elif configured_total > 0:
        # 有账号级核对：以"这个模型上配置了我的几个在售号"为上限（比上一拍观察值新）。
        effective = min(live_block, configured_total)
    elif eff_prev is not None:
        effective = eff_prev
    else:
        effective = live_block
    if configured_total > 0:
        effective = min(effective, configured_total)
    block = max(1, min(live_block, effective)) if effective and effective > 0 else live_block

    # 有效块在哪个价位观察到的：只有"小于在售数"的部分块才记价位 —— 整块挂上去时
    # 记了价位会让下一拍的 published=False（簿慢一拍）被误判成"现价这一档就是我的"。
    if eff_obs is not None and eff_obs < live_block:
        eff_pct_out: Optional[float] = my_pct
    elif eff_prev is not None and effective == eff_prev and eff_prev < live_block:
        eff_pct_out = effective_pct
    else:
        eff_pct_out = None
    known_current = bool(
        configured_at_current
        or (eff_pct_out is not None and my_pct is not None
            and abs(float(eff_pct_out) - float(my_pct)) < 0.05)
        or (block < live_block and at_mine > 0 and at_mine == block))

    if not my_ask:
        book_synced, rivals_at_mine = None, None
    elif published is False and not known_current:
        # 写价那一刻这一档没涨 = 那还是原来那批同价对手，我的块还在旧价上（簿慢一拍）。
        # 只报"不知道"，**绝不报"簿里没我"** —— 那是正常的 40~60 秒延迟。
        book_synced, rivals_at_mine = None, None
    elif at_mine > block:
        book_synced = True
        rivals_at_mine = at_mine - block
    elif at_mine == block and block >= live_block:
        book_synced = True                     # 这一档装得下我全部在售号
        rivals_at_mine = 0
    elif settle:
        # 刚写完（≤90 秒）：簿 40~60 秒才刷新，这段时间里现价那一档本来就可能还没我 ——
        # 只报"不知道"，**绝不报"簿里没我"**。
        # （2026-12-02 用户："一会儿簿里没找到、一会儿额度用完，整个项目全是 bug" ——
        #   每改一次价就闪一次红字，看着像整个程序坏了。）
        book_synced, rivals_at_mine = None, None
    else:
        # 簿里这一档装不下全部在售号：这个模型上可能只挂出去一部分。
        # 这一档里有多少是我的说不准，别编一个对手数（可能全是我的）。
        # 只有"这个价位上一个人都没有"才算真的没挂上。
        book_synced = False if at_mine == 0 else None
        rivals_at_mine = None

    if configured or known_current:
        # 有账号级核对 / 已知现价档是部分自块：逐档有界扣自己。
        my_tier_prices = list(configured)
        if my_ask and not configured_at_current and known_current and block < live_block:
            my_tier_prices.append((my_ask, block))
        rival, removed = market_mod.minus_me_tiers(
            book, my_tier_prices, block=block,
            recent=(my_ask, *prev_prices), settle=settle)
    else:
        # 没核对：还是只认一个"装得下整块"的档；已知现价档是部分自块时，
        # 不要被 published=False 拉去扣旧价档的对手聚集档。
        mine_published = True if known_current else published
        rival, removed = market_mod.minus_me(
            book, mine, block, my_total=None, settle=settle,
            mine_published=mine_published)
    # 我的写入还没生效时（额度抽干 / 冷却），簿里某一档其实是我自己 —— 按
    # "最近写过的价 + 家数不超过我的账号总数 + 家数够我整块一半 + 最多只丢一档"认出来剔掉，
    # 否则它会变成主力档；但只按"<=账号总数"删会把对手在我的历史价上的聚集档也误删
    # （2026-12-15 线上：85% 的 97 家对手被删，71.3% 成了主力档）。
    #
    # 只在**一档都没认出来**时猜：`minus_me` 已经把我这一块扣掉了（removed > 0），
    # 剩下的档就是对手。否则对手里只要有人站在我上一轮的价上（跟价机器人很常见），
    # 就会连着被当成"我的陈旧挂单"整档抹掉 —— 2026-12-10 线上 `cbcn/glm-5.2`：
    # 我在 50%（0.7）扣掉 85 家之后，80%（0.28）那 50 家正好等于我上一轮写过的价，
    # 也被剔掉，界面显示"对手 0 家 / 没对手"。
    stale_mine = 0
    if not removed:
        rival, stale_mine = market_mod.drop_my_stale(
            rival, current=my_ask,
            recent=(price_of(official, p) for p in also_mine if p is not None),
            my_total=my_total,
            my_block=block)
    self_uncertain = bool(
        my_live is not None and int(my_live) > 0 and my_ask
        and removed < live_block)
    # 剔掉接不了单的死挂单（额度抽干 / 冷却）。平台自己报了"最便宜的活跃价"，
    # 簿里比它便宜 1pp 以上的档是死挂单 —— 但只允许它剔"零星的一小撮"：
    # 剔之前后主力档如果挪了 2.5pp 以上，说明这个字段说的不是这本簿（抽风），整体不剔。
    stale_tiers, stale = market_mod.drop_stale(rival, official, row.get("cheapestActivePct"))
    if stale_tiers != rival:
        before = market_mod.view(rival, official, sus_pct=sus_pct, my_block=block,
                                 min_pct_of_mine=ref_min_pct_of_mine,
                                 min_units=ref_min_units).ref_price
        after = market_mod.view(stale_tiers, official, sus_pct=sus_pct, my_block=block,
                                min_pct_of_mine=ref_min_pct_of_mine,
                                min_units=ref_min_units).ref_price
        shift = _ref_shift_pp(before, after, official)
        if shift > STALE_MAX_REF_SHIFT_PP:
            stale_tiers, stale = rival, 0
    rival = stale_tiers
    stale += stale_mine
    # 「市场价」的唯一算法。`my_block` 让"我占多数的档"不参与选主力档 ——
    # 否则主力档就是我自己，价格被自己钉死（见 market._reference）。
    view = market_mod.view(rival, official, sus_pct=sus_pct, my_block=block,
                           min_pct_of_mine=ref_min_pct_of_mine,
                           min_units=ref_min_units)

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
        effective_units=effective,
        effective_pct=eff_pct_out,
        self_uncertain=self_uncertain,
        rivals_at_mine=rivals_at_mine, book_synced=book_synced,
        market_min=f((market_row or {}).get("minAskIn")),
        max_ask_price=f(row.get("maxAskIn")),
        my_sales=my_sales,
        my_window=window,
        last_sale_ago=last_ago,
        book_raw=tuple(book),
        rival_book=tuple(rival),
        clean_book=tuple(view.tiers),
    )
