# -*- coding: utf-8 -*-
"""市场（撮合簿）：把「一堆挂单价」变成「市场到底什么价」。全系统只有这一份算法。

为什么要有这个模块：同一个问题以前有三套答案 ——

    sensing.market_reference()    算「市场主力档」（跳过零星小档）
    webapp.PublicMarket._build()  自己又来一遍：自带 0.5 格同价容差、手抄了一个 4.0
    engine._market_snapshot()     再包一层，转成折扣百分比

于是「我的模型」页签和「全市场行情」页签可能互相矛盾，而且改了其中一处另一处不会跟。
「是不是恶意价」也有三份（`view.flag` / `control._suspicion` / `control._zombie_tail`），
同一份簿能得出三种结论。

现在只有这里一份：

    tick_of(official)                              # 一格（0.1pp）在价格上是多少钱
    collapse(prices, official) -> tiers            # 原始挂单价 -> ((价位, 家数), ...)
    minus_me(tiers, my_prices, live) -> tiers      # 把我自己从簿里扣掉（唯一的"剔自己"）
    legit(tiers, official, sus_pct) -> tiers/flag  # 剔掉恶意竞价（唯一的"防砸价"）
    view(tiers, official, sus_pct) -> MarketView   # 最便宜档 / 主力档 / 次低 / 卖家数

两个入口喂的是同一种东西（阶梯），所以撮合簿（平台已经聚合好的 pricePointsIn）
和公开挂单列表（一个一个卖家）走的是同一套判据。

## 关于"把我扣掉"（重要，别改回去）

平台把**我的每一个在架账号**都算一个卖家，所以 `pricePointsIn` 里我那一档的家数
就是"我在架账号数 k"（实测：`routable=44` 时那一档正好 44 家）。不扣掉我，
主力档就是我自己 —— 策略会永远"已对齐"，或者追着自己的影子一路往下让。

    k = /publisher/pool 的 routable（只做减法，绝不参与定价意图、不显示、不进契约）

`removed = 1`（"我在簿里算一个卖家"）**试过，是错的**：当我的价就是最便宜的有分量档时，
市场主力档会落在我自己的价上，于是永远不动。`removed = 整档` 也是错的：与别人同价时整档
消失，市场主力档每轮跳一格（85.3 ↔ 85.2 来回）。

扣的时候要同时覆盖"我的现价"和"我上一次写入的价"：撮合簿 40~60 秒才刷新，补跑时
簿里还留着我旧价那一档的 k 家，只按现价扣会漏掉，于是又变成"追自己的影子"。

## 怎么确认"平台已经把这次的价格挂上去了"（2026-12-02）

`/publisher/upstreams/{slug}/asks` 是权威：它给出的 `askInputPerMtok` / `pctOff` 就是
平台已经接受的我的价，`activeProviderCount` 是这本簿的卖家总数。实测 25 个模型
`sum(pricePointsIn) == activeProviderCount`（差 -1~+1）—— **簿里算的只有"在售"的账号**，
所以我在簿里那一块的家数就是 `pool.routable`（在售数），不是账号总数（573 vs 527）。

于是"平台更新了没有"可以自然判定，不用猜：

    我在现价那一档的家数 >= 在售账号数  ->  平台已经把我的整块挂上去了，
    这一档剩下的（家数 - 在售数）才是同价对手。

反过来说，现价那一档**装不下我这一整块**（簿还没刷新，或只挂上去一部分）时，
那一档里的几家人是跟我同价的对手 —— 一家都不能扣（旧逻辑会把他们当我的号抹掉）。
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Iterable, Optional, Sequence, Tuple

from .price import TICK_PP, close_price, pct_of

# ---- 判据常数（内部常数，不是用户设置）------------------------------------
TICK_SHARE = 0.5          # 同价带：半格以内算同一个价（平台改价后尾数会飘）
THIN_MIN_UNITS = 3        # 一档至少这么多家才算"有分量"
# 一档还要占到卖家总数的这个比例才算"市场"（大市场里 3 家也只是零星）
THIN_SHARE = 0.01
# 比平台自己报的「最便宜的活跃价」还便宜 1pp 以上的档，是额度抽干的陈旧挂单
# （platform 的 `cheapestActivePct`，实测 2026-11-22：簿里有人挂在 95.1%，
#   但平台说最便宜的活跃价是 93% —— 那 2pp 的差距全是接不了单的死挂单，包括我自己）
STALE_TOLERANCE_PP = 1.0
# 平台"最便宜的活跃价"最多能剔掉全簿的这么多家（超过就说明字段不可信，见 drop_stale）
STALE_MAX_SHARE = 0.05
# 一个价位要算"市场主力档"，同一价上的**对手**至少要够这两个门槛之一：
#   · 占到我这块挂单的 `MY_TIER_RIVALS_PCT`（默认 33.3% ≈ 1/3；可调，0 = 关闭这一条）
#   · 或者绝对家数达到 `REF_MIN_UNITS`（默认 0 = 关闭这一条）
# 两条都关（都为 0）时不做"我占多数"过滤。
# 再少就只是跟价的零星卖家（或者平台还没摘掉的我的其他号），拿它当主力档等于拿我自己的价。
# 线上实测（2026-11-30，cbcn k=199）：55 家跟价 -> 跳过；73 家（81.4% 那一档）-> 算市场。
MY_TIER_RIVALS_PCT = 33.3
REF_MIN_UNITS = 0
DUMP_OUTLIER_RATIO = 4.0  # 最便宜档比次低便宜超过这么多倍 -> 僵尸挂单/恶意砸价
MAD_SIGMA = 5.0           # 中位数 ± 这个倍数的稳健标准差以外 -> 离群

Tiers = Tuple[Tuple[float, int], ...]

FLAG_DUMP = "dump"        # 整档低于绝对砸价线
FLAG_OUTLIER = "outlier"  # 最便宜档是 4 倍 / MAD 离群（僵尸单）


def tick_of(official) -> float:
    """0.1pp 在价格上的绝对值。没有官方价就没有容差可用。"""
    try:
        value = float(official or 0.0)
    except (TypeError, ValueError):
        return 0.0
    return max(0.0, value) * TICK_PP / 100.0


def my_units(live: Optional[int], my_total: Optional[int] = None) -> int:
    """我这一整块挂单有几家（扣自己 / 判"我占多数"共用这一份口径）。

    `routable` 读不到或平台报 0（额度抽干 / 冷却）都只说明"现在能接单的是 0 个"，
    不代表我的挂单不在簿里 —— 那时按账号总数算；两个都不知道就按 1 家。
    """
    try:
        value = int(live) if live is not None else 0
    except (TypeError, ValueError):
        value = 0
    if value > 0:
        return value
    try:
        total = int(my_total or 0)
    except (TypeError, ValueError):
        total = 0
    return max(1, total) if total > 0 else 1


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


# ---------------------------------------------------------------------------
# 把我自己扣掉（唯一的"剔自己"）
# ---------------------------------------------------------------------------
def count_at(tiers: Sequence[Tuple[float, int]], price) -> int:
    """簿里这个价位有几家卖家（半格以内算同一档；这个价不在簿里 = 0 家）。"""
    if price is None:
        return 0
    try:
        target = float(price)
    except (TypeError, ValueError):
        return 0
    for p, c in tiers or ():
        if close_price(p, target):
            return int(c or 0)
    return 0


def minus_me(tiers: Sequence[Tuple[float, int]],
             my_prices: Iterable[Optional[float]],
             live: Optional[int],
             my_total: Optional[int] = None,
             settle: bool = False,
             mine_published: Optional[bool] = None) -> Tuple[Tiers, int]:
    """把我在撮合簿里占的那**一整份**挂单扣掉。返回 (对手簿, 实际扣掉几家)。

    参数
        tiers      撮合簿（含我），升序 ((价位, 家数), ...)
        my_prices  我的价位：现价在前，最近写过的价在后（簿刷新滞后时旧价那一档也是我）
        live       我在架账号数（= /publisher/pool 的 routable）
        my_total   我的账号总数（= /publisher/pool 的 total）。只在 `live <= 0` 时用到：
                   平台"0 个能接单"不等于"我的挂单不在簿里"，那时按账号总数扣
        settle     刚改完价（≤ BOOK_SETTLE_SECONDS）。保留这个入参只是为了兼容调用方：
                   **扣哪一档现在只由"家数"决定**，见下。
        mine_published  "平台把我这次的价格挂上去了没有"：True / False / None（不知道）。
                   调用方拿"写之前那个价位的家数"和现在一比就知道（见 sensing.build）。

    ## 只扣一档，而且只在"平台已经把这一块挂上去"时扣

    我的账号是一整块，在簿里占一个价位；我的价（现价 / 最近写过的价）可能有好几个，
    但**只有一个价位真的端着我这份挂单**。所以：

        候选 = 我的价位里、家数 >= 我这份挂单（budget = 在售账号数）的那些档
        选现价那一档（顺序优先），再取家数最少的（= 我的整块 + 最少的对手）
        一档都装不下我 -> 一家都不扣

    "家数 >= 在售账号数"就是**平台更新了没有**的判据（见模块开头）：簿里只有在售账号，
    所以我的整块一定 >= 在售数。装不下就说明簿还没刷新 / 只挂上去一部分 —— 这时
    那一档里的人是跟我同价的对手，扣掉等于帮他们减供。

    为什么不是"每档都扣"（旧版的 settle 就是这么干的，线上出了两次事故）：

        · 2026-11-29 16:05 UTC：我 199 个号在 86.3%，旧价 50.0% 那一档其实全是
          对手（364 家）。旧逻辑先扣旧价 → 把 199 个对手抹掉，主力档从 86.3% 跳到
          50.0%，于是"抬价"到 50.0%（平台允许的最贵价），下一拍再让回来。
        · 刚改完价时也是一样：平台要 ~30 秒才把我的新价挂上去，这段时间旧价那档
          是**对手**，扣它等于帮对手减供。

    `settle` 期间仍然要防"同一块挂单被平台暂时挂两份"（旧价 + 现价各一份）：
    这时两个候选档的家数都接近 budget（多出来的只是零星对手），两个都扣是安全的。
    所以第二个候选只在**家数 <= budget × 1.5** 时才补扣 —— 一个真对手的聚集档
    不会恰好只比我这份挂单多 50% 以内。而且只在**现价那一档装得下我**时才补扣
    （现价装不下 = 平台还没更新，旧价那一档才是我唯一的一份，本来就只扣一次）。

    最少扣 1 家：`live` 读不到、或者平台此刻报 0（额度抽干 / 冷却）都只说明
    "现在能接单的是 0 个"，**不代表我的挂单不在簿里**。真扣 0 家的话，我那一档
    就会被当成市场主力档 —— 策略就会"跟主力保持同价"甚至跟着自己往下让。
    宁可多扣 1 家（方向是让市场主力档往上移 = 抬价，不亏钱），也不能把自己的挂单
    当成对手。
    """
    units = [(float(p), int(c)) for p, c in (tiers or ()) if p and int(c or 0) > 0]
    if not units:
        return (), 0
    # 平台报 0 个能接单（额度抽干 / 冷却）时，我的挂单往往还挂在簿里 —— 这时按
    # **账号总数**扣（实测：簿里 81.4% × 82 家 = 我全部的 82 个号，主力档就成了我自己）。
    # 认不出来时退回"至少扣 1 家"，方向同样是"宁可多扣"（主力档往上移 = 抬价）。
    budget = my_units(live, my_total)

    prices: list = []
    for price in my_prices or ():
        if price is None:
            continue
        try:
            target = float(price)
        except (TypeError, ValueError):
            continue
        if any(close_price(target, seen) for seen in prices):
            continue
        prices.append(target)
    if not prices:
        return tuple(units), 0

    # 我的每个价位在簿里对应哪一档：[(顺序, 家数, 下标, 价位)]，顺序 0 = 现价
    candidates: list = []
    for order_index, target in enumerate(prices):
        for i, (p, count) in enumerate(units):
            if close_price(p, target):
                candidates.append((order_index, count, i, p))
                break
    if not candidates:
        return tuple(units), 0

    # 只认"家数装得下我这一整块"的那一档：簿里那一档 >= 我的在售账号数，
    # 说明平台已经把我的整份挂单挂上去了，多出来的才是同价对手。
    #
    # 但"装得下"不等于"就是我"：现价那一档本来就可能有一批同价对手，人数正好比
    # 我的号数多一点（2026-12-02 线上：我在 50.1%，67.8% 那档有 301 个对手、
    # 我的号 299 个 —— 现价一换过去，簿还没刷新，那 301 家被当成我的扣掉 299 家，
    # 剩下的 2 家让主力档跳到 50.1%，于是 16 秒一个来回）。
    # 所以调用方可以用 `mine_published` 直接告诉这里"平台更新了没有"：
    #   True  = 现价那一档确实涨了我这一整块 -> 现价优先
    #   False = 没涨（还是那批对手）-> 先看旧价，现价那一档一家都不动
    #   None  = 不知道 -> 维持老办法（现价优先、其次家数最少）
    def _rank(item):
        order_index, count = item[0], item[1]
        if mine_published is False:
            return (1 if order_index == 0 else 0, order_index, count)
        return (order_index, count)

    holders = [c for c in candidates if c[1] >= budget]
    if not holders:
        # 一档都装不下我：平台还没把这次的价格挂上去（簿 40~60 秒刷新），
        # 或者只挂上去一小部分。这时**一家都不扣** —— 那几档里的人是跟我同价的
        # 对手，扣掉等于帮他们减供（2026-12-02 实测：glm-5.3-flash 现价那档只有
        # 203 家，远小于在售 527；旧逻辑会把 203 个对手当我的号全抹掉）。
        # 我真正的那一块这时还在更早的价位上：本函数的 `my_prices` 里带着最近写过的
        # 价，`drop_my_stale` 兜更早的；都没有就等簿刷新，下一拍自然正常。
        return tuple(units), 0

    order_index, count, index, primary_price = min(holders, key=_rank)
    take = min(count, budget)
    removed = take
    if count - take > 0:
        units[index] = (primary_price, count - take)
    else:
        units.pop(index)

    # 刚改完价、而且现价那一档已经装得下我：同一块挂单可能被平台暂时挂在旧价
    # 和现价两份。只补扣那些"家数 ≈ 我这一份"的档（多出来的零星对手不影响判断），
    # 绝不碰对手的聚集档。
    if settle and removed and order_index == 0:
        limit = budget + max(1, budget // 2)          # 1.5 × budget
        for order, cnt, _index, price in sorted(candidates, key=lambda c: c[1]):
            if order == 0:
                continue                               # 现价那一档刚扣过
            if not (budget <= cnt <= limit):
                continue
            for i, (p, current_count) in enumerate(units):
                if not close_price(p, price):
                    continue
                extra = min(current_count, budget)
                removed += extra
                if current_count - extra > 0:
                    units[i] = (p, current_count - extra)
                else:
                    units.pop(i)
                break

    return tuple(units), removed


def minus_me_tiers(tiers: Sequence[Tuple[float, int]],
                   my_tiers: Sequence[Tuple[float, int]],
                   block: int = 0,
                   recent: Iterable[Optional[float]] = (),
                   settle: bool = False) -> Tuple[Tiers, int]:
    """按"我在每个价位配置了几个号"精确扣自己（平台账号级核对之后的扣法）。

    平台按账号分批生效新价 / 每个模型只有一部分号实际挂出时，`minus_me` 那种
    "只认一个装得下整块的档"会一档都认不出来。这里换成逐档有界扣：

        `my_tiers`  = [(我的价位, 这个价位上配置了我的几个账号), ...]
        每档最多扣 `min(配置数, 簿里这一档家数)`：
          · 簿里家数 <= 配置数  -> 整档当成我的（可能只挂出去一部分号）
          · 簿里家数 >  配置数  -> 只扣我的配置数，剩下的是同价对手

    刚写完价簿还没刷新时（`recent` = 我最近写过的旧价）：在预算 `block` 内补扣
    旧价那一档，但旧档家数必须 <= 1.5×block（对手的聚集档不会恰好只比我多一半）；
    `settle` 时如果现价档已经扣满一整块、旧价档也正好是一整块的量级，再补扣一份
    （同一块挂单被平台在旧价 + 现价各挂一份的中间态）。
    """
    units = [(float(p), int(c)) for p, c in (tiers or ()) if p and int(c or 0) > 0]
    if not units:
        return (), 0
    budget = max(0, int(block or 0))

    conf: list = []
    for price, count in my_tiers or ():
        try:
            p, c = float(price), int(count)
        except (TypeError, ValueError):
            continue
        if p <= 0 or c <= 0:
            continue
        for i, (ep, ec) in enumerate(conf):
            if close_price(p, ep):
                conf[i] = (ep, ec + c)
                break
        else:
            conf.append((p, c))

    removed = 0

    def _take(price: float, want: int) -> int:
        nonlocal removed
        for i, (p, c) in enumerate(units):
            if close_price(p, price):
                take = min(int(want), c)
                if take <= 0:
                    return 0
                removed += take
                if c - take > 0:
                    units[i] = (p, c - take)
                else:
                    units.pop(i)
                return take
        return 0

    for price, count in conf:
        n = count_at(units, price)
        if n <= 0:
            continue
        _take(price, min(n, count))

    if budget > 0 and recent:
        limit = budget + max(1, budget // 2)
        remaining = max(0, budget - min(budget, removed))
        seen = [p for p, _ in conf]
        for price in recent:
            if price is None:
                continue
            try:
                p = float(price)
            except (TypeError, ValueError):
                continue
            if any(close_price(p, s) for s in seen):
                continue
            seen.append(p)
            n = count_at(units, p)
            if n <= 0 or n > limit:
                continue
            if remaining > 0:
                take = min(remaining, n)
            elif settle and n >= budget:
                take = budget
            else:
                continue
            got = _take(p, take)
            remaining = max(0, remaining - got)
            if removed >= 2 * budget:
                break
            if remaining <= 0 and not (settle and n >= budget):
                break

    return tuple(units), removed


# ---------------------------------------------------------------------------
# 剔掉恶意竞价（唯一的"防砸价"）
# ---------------------------------------------------------------------------
def legit(tiers: Sequence[Tuple[float, int]], official=None, sus_pct: float = 0.0,
          ratio: float = DUMP_OUTLIER_RATIO) -> Tuple[Tiers, str, str]:
    """剔掉恶意竞价。返回 (剩下的簿, flag, 一句人话说明)。

    三条判据，都是"两个实测数比大小"，没有拍脑袋的阈值：

        ① 绝对线：价位 < 官方价 × suspicious_price_pct_of_official%  -> 整档不看
        ② 相对离群：最便宜档 × 4 < 次低价                              -> 最便宜那档当僵尸单
        ③ 稳健离群：最便宜档 < 中位数 − 5×MAD 稳健σ                     -> 同上

    判出僵尸只丢**那一档**，不整轮卡住：一串零星僵尸挂单根本当不上主力档，
    没必要因为它让自己一天不动。只有"整本书都低于绝对线"才是不跟（flag=dump）。
    """
    clean = [(float(p), int(c)) for p, c in (tiers or ()) if p and int(c or 0) > 0]
    if not clean:
        return (), "", ""

    flag, note = "", ""
    try:
        sus = float(official or 0.0) * float(sus_pct or 0.0) / 100.0
    except (TypeError, ValueError):
        sus = 0.0
    if sus > 0:
        kept = [pc for pc in clean if pc[0] >= sus]
        if not kept:
            return (), FLAG_DUMP, (f"所有挂单价都低于恶意砸价线 {sus:.6g}"
                                   f"（官方价 × {float(sus_pct):.2f}%）：整本簿不可信，不跟")
        if len(kept) != len(clean):
            flag = FLAG_DUMP
            note = f"有 {len(clean) - len(kept)} 档低于恶意砸价线 {sus:.6g}，已忽略"
        clean = kept

    # 离群判定只对"自身家数不够有分量"的最便宜档做：最便宜那档自己就有几十家时，
    # 它就是市场（不能一边把它当主力档、一边说它是僵尸）。
    need = max(int(THIN_MIN_UNITS), int(math.ceil(sum(c for _, c in clean) * THIN_SHARE)))
    if len(clean) >= 2 and clean[0][1] < need:
        if float(ratio or 0) and clean[0][0] * float(ratio) < clean[1][0]:
            note = _join(note, f"最便宜档 {clean[0][0]:.6g} 比次低 {clean[1][0]:.6g} 便宜 "
                               f"{clean[1][0] / clean[0][0]:.1f} 倍（> {float(ratio):.1f} 倍）："
                               f"像僵尸挂单，不算市场")
            return tuple(clean[1:]), FLAG_OUTLIER, note
        mad = _mad_outlier(clean, clean[0][0]) if len(clean) >= 3 else ""
        if mad:
            note = _join(note, mad)
            return tuple(clean[1:]), FLAG_OUTLIER, note
    return tuple(clean), flag, note


def _mad_outlier(tiers: Tiers, floor: float) -> str:
    """最便宜档是不是中位数 ± MAD 之外的离群值（稳健统计，样本要够）。"""
    prices = sorted(float(p) for p, c in tiers if (c or 0) > 0 and p)
    if len(prices) < 3:
        return ""
    med = _median(prices)
    mad = _median(sorted(abs(x - med) for x in prices))
    sigma = 1.4826 * mad                                   # 换算成正态一致的稳健标准差
    if sigma <= 0:
        return ""
    if floor < med - MAD_SIGMA * sigma:
        return (f"最便宜档 {floor:.6g} 低于稳健区间（中位 {med:.6g}，稳健σ {sigma:.6g}）"
                f" 超过 {MAD_SIGMA:.0f}σ：判定为离群僵尸单，不算市场")
    return ""


def drop_my_stale(tiers: Sequence[Tuple[float, int]], current=None,
                  recent: Iterable[Optional[float]] = (),
                  my_total=None, my_block: Optional[int] = None
                  ) -> Tuple[Tiers, int]:
    """我的写入还没生效时，簿里某一档其实是我自己。返回 (剩下的簿, 丢了几个价位)。

    什么时候会发生（2026-11-22 实测）：额度抽干 / 冷却中，平台**不发布**我的新价 ——
    `asks` 返回我刚写的 81.1%，撮合簿里却还是**上一轮**的 81.4%（82 家，正好是我全部账号）。
    只按价格"扣自己"永远对不上，于是那一档就成了市场主力档，策略跟自己的影子同价。

    认出"那一档是我"的条件（都要满足）：
        1. **我的这一块没被 `minus_me` 认出来**（`removed == 0`）；现价那一档即使在簿里，
           只要没装下我这一块，也可能只是同价对手 —— 继续找我的旧块，但**现价那一档不删**
        2. 某一档的价 = 我最近写过的价，且家数不超过我的账号总数
        3. 给了 `my_block`（我在售账号数）时，那一档的家数至少要有我这份挂单的一半 ——
           「家数 <= 我的账号总数」太宽了：对手在 85% 的聚集档只有 97 家（我 359 个号）
           也会被当成我的旧挂单整档抹掉，主力档就掉到下一个零星档（2026-12-15 线上
           `deepseek-v4.1-flash`：85%（97 家）被误删 → 71.3%（68 家）成了主力）
    4. **最多只丢一档**，挑家数最接近我这份挂单的那一档（我的挂单只占一个价位）

    方向是保守的：只可能把主力档往贵的一侧推，绝不会让我们更便宜。
    """
    units = [(float(p), int(c)) for p, c in (tiers or ()) if p and int(c or 0) > 0]
    if not units:
        return (), 0
    try:
        cap = int(my_total or 0)
    except (TypeError, ValueError):
        cap = 0
    if cap <= 0:
        return tuple(units), 0
    try:
        block = int(my_block or 0)
    except (TypeError, ValueError):
        block = 0
    floor_units = max(1, int(math.ceil(block * 0.5))) if block > 0 else 0
    reference = block if block > 0 else cap

    best = None      # (距离, 顺序, 下标)
    seen: list = []
    for order, price in enumerate(recent or ()):
        if price is None:
            continue
        try:
            target = float(price)
        except (TypeError, ValueError):
            continue
        if current is not None and close_price(target, current):
            continue               # 现价那一档不动（它可能是对手，也可能是我现在的价）
        if any(close_price(target, s) for s in seen):
            continue
        seen.append(target)
        for i, (p, count) in enumerate(units):
            if not close_price(p, target):
                continue
            if count > cap:
                break                # 比我的账号总数还多 -> 里面肯定有别人
            if floor_units and count < floor_units:
                break                # 远小于我这一整块 -> 是对手，不是我的旧挂单
            key = (abs(count - reference), order, i)
            if best is None or key < best:
                best = key
            break
    if best is None:
        return tuple(units), 0
    units.pop(best[2])
    return tuple(units), 1


def _median(values: Sequence[float]) -> float:
    n = len(values)
    if not n:
        return 0.0
    mid = n // 2
    return values[mid] if n % 2 else (values[mid - 1] + values[mid]) / 2.0


# ---------------------------------------------------------------------------
# 剔掉"接不了单"的陈旧挂单
# ---------------------------------------------------------------------------
def drop_stale(tiers: Sequence[Tuple[float, int]], official=None,
               active_pct=None, tolerance: float = STALE_TOLERANCE_PP) -> Tuple[Tiers, int]:
    """剔掉"接不了单"的陈旧挂单。返回 (剩下的簿, 丢了几个价位)。

    平台在同一个 asks 行里给了 `cheapestActivePct`（**最便宜的、还在接单的挂单价，
    单位是"官方价的百分之几"**，例如 13.7 表示 86.3% 折扣）。撮合簿 `pricePointsIn`
    却不区分能不能接单 —— 它的最便宜那档经常是**死挂单**（额度抽干的账号，包括我自己）。

    只剔"最便宜的那几档、而且很薄"（累计不超过全簿的 5%）：

        2026-11-30 线上事故：这个字段偶尔会从 14 跳到 50（平台在重算 / 我的号临时
        全部不可路由）。旧实现按"比它便宜的全剔"处理，于是 86.3%（215 家）/
        67.8%（136 家）/ 50.1%（145 家）三档**真实对手**被一起抹掉，整本簿只剩
        50.0% 那一档 —— 主力档变成 50.0%（平台允许的最贵价），引擎"抬价"到 50.0%，
        下一拍再让回 86.3%。两分钟一个来回，跳 36pp。

    所以：字段只用来解释"便宜的零星死挂单"，永远不能把一本有分量的簿剔空。
    方向也是保守的（只可能把主力档往贵的一侧推一点点）。

    我自己的死挂单走 `drop_my_stale`（判据是"价 = 我最近写过的价，家数 ≤ 我的账号数 且 ≥ 我整块的一半，最多一档"），
    比这个字段可靠得多。
    """
    units = [(float(p), int(c)) for p, c in (tiers or ()) if p and int(c or 0) > 0]
    if not units:
        return (), 0
    try:
        pct_value = float(active_pct or 0.0)
        off = float(official or 0.0)
    except (TypeError, ValueError):
        return tuple(units), 0
    if pct_value <= 0 or off <= 0:
        return tuple(units), 0

    limit = (100.0 - pct_value) + abs(float(tolerance or 0.0))
    sellers = sum(c for _, c in units)
    budget = max(int(THIN_MIN_UNITS), int(math.ceil(sellers * STALE_MAX_SHARE)))

    kept = list(units)
    dropped_tiers = 0
    dropped_units = 0
    while len(kept) > 1:
        price, count = kept[0]
        if pct_of(off, price) <= limit:
            break                                    # 不比活跃价便宜：这是活单
        if dropped_units + count > budget:
            break                                    # 这一档有分量：字段不可信，全体保留
        kept.pop(0)
        dropped_tiers += 1
        dropped_units += count
    if not kept:                                     # 全被剔掉说明这个字段不可信
        return tuple(units), 0
    return tuple(kept), dropped_tiers


def _join(*parts) -> str:
    return "；".join([p for p in parts if p])


# ---------------------------------------------------------------------------
# 市场视图
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class MarketView:
    """市场此刻的样子。价格都是绝对价，折扣由调用方换算（官方价只有调用方知道）。"""

    floor: Optional[float] = None        # 最低合法价（已剔恶意；可能只是零星散单）
    floor_units: int = 0                 # 最便宜档几家
    ref_price: Optional[float] = None    # 市场主力档（跳过零星小档）
    ref_units: int = 0                   # 主力档那一档几家
    thin_units: int = 0                  # 比主力档更便宜、但只是零星的卖家总数
    second: Optional[float] = None       # 次低（不同价的第一档）
    second_units: int = 0
    sellers: int = 0                     # 剩下的卖家总数（已扣我、已剔恶意）
    max_price: Optional[float] = None    # 最贵的挂单
    flag: str = ""                       # "" / dump / outlier
    note: str = ""                       # 判出恶意竞价时的一句人话（没有就是空）
    tiers: Tiers = ()                    # 剔掉恶意竞价之后真正算数的档（升序）


def view(tiers: Sequence[Tuple[float, int]], official=None, sus_pct: float = 0.0,
         ratio: float = DUMP_OUTLIER_RATIO, my_block: int = 0,
         min_pct_of_mine: Optional[float] = None,
         min_units: Optional[int] = None) -> MarketView:
    """阶梯 -> 市场视图。tiers 必须是升序的 ((价位, 家数), ...)，已扣掉我。

    这里**不再扣自己**（那是 `minus_me` 的事，需要知道"我在哪一档、几家"）。
    调用顺序：`view(minus_me(簿, 我的价位, k)[0], official, sus_pct)`。

    `my_block` = 我这一整块挂单有几家（`my_units()`）。给了它，**我占多数的档就不当
    主力档**（见 `_reference`）—— 否则主力档永远等于我自己的价，价格被自己钉死。
    `min_pct_of_mine` / `min_units` = 用户设置的两个门槛（占我的百分比 / 绝对家数，满足其一）。
    """
    kept, flag, note = legit(tiers, official, sus_pct, ratio)
    if not kept:
        return MarketView(flag=flag, note=note)

    floor, floor_units = kept[0]
    sellers = sum(c for _, c in kept)
    second, second_units = (kept[1] if len(kept) > 1 else (None, 0))
    ref_price, ref_units, thin_units = _reference(
        kept, sellers, my_block, min_pct_of_mine=min_pct_of_mine, min_units=min_units)

    return MarketView(floor=floor, floor_units=floor_units,
                      ref_price=ref_price, ref_units=ref_units, thin_units=thin_units,
                      second=second, second_units=second_units, sellers=sellers,
                      max_price=kept[-1][0], flag=flag, note=note, tiers=tuple(kept))


def _reference(tiers: Tiers, sellers: int, my_block: int = 0,
               min_pct_of_mine: Optional[float] = None,
               min_units: Optional[int] = None) -> Tuple[Optional[float], int, int]:
    """跳过零星小档，取第一个有分量的价位（全都很零星时退回最便宜那一档）。

    `my_block` > 0 时再加一条：**我占多数的档不算市场主力档**。
    因为扣自己只扣 k 家，那一档剩下的都是"跟我同价的零星卖家"（很多时候是跟价机器人，
    或者平台还没摘掉的我的其他号），拿它当主力档 = 拿我自己的价当市场价，于是
    「稳价」永远"已对齐"，价格被自己钉在最便宜的位置（2026-11-30 线上：cbcn 停在
    93.1%，比下一个卖家便宜 11.7pp）。

    判据是"这一档的对手够不够分量"（用户可调，满足其一即可）：
        · 对手 ≥ 我的挂单 × `min_pct_of_mine%`（默认 33.3% ≈ 1/3）
        · 或 对手 ≥ `min_units` 家（默认 0 = 关闭）
    用户设了门槛（任意一条 > 0）时，**以用户门槛为准**：只要满足其一且至少有
    `THIN_MIN_UNITS` 家，就不再被"全市场 1%"的零星门槛挡掉。否则大市场里
    （2400 家卖家 → 1% = 24 家）21 个号设 20%（门槛 4.2 家）时，7 家的那一档
    会被当成零星跳过，主力档反而落到 2300 多家的大档上（2026-12-24 线上）。
    两条都为 0 时才用默认的 `max(3, 总数 × 1%)` 零星门槛。
    这样选出来的价位是**稳定的**（落上去之后我不再占
    那么多 → 下一拍不会继续往上跳），不会变成"每次跳一档、一路跳到最贵"的棘轮。
    """
    need = max(int(THIN_MIN_UNITS), int(math.ceil(sellers * THIN_SHARE)))
    block = max(0, int(my_block or 0))
    pct = MY_TIER_RIVALS_PCT if min_pct_of_mine is None else max(0.0, float(min_pct_of_mine))
    units_need = REF_MIN_UNITS if min_units is None else max(0, int(min_units))
    filter_self = block > 0 and (pct > 0 or units_need > 0)
    thin = 0
    for price, count in tiers:
        if filter_self:
            rel_ok = pct > 0 and count * 100.0 >= block * pct
            abs_ok = units_need > 0 and count >= units_need
            if count < THIN_MIN_UNITS or not (rel_ok or abs_ok):
                thin += count
                continue
        elif count < need:
            thin += count
            continue
        return price, count, thin
    return tiers[0][0], tiers[0][1], 0
