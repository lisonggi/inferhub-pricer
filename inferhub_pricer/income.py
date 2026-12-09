# -*- coding: utf-8 -*-
"""收入速率：**最近一段时间**读到的余额差值 ÷ 时间（唯一实现）。

为什么要单独一个模块：这个数有好几个来源在推进它 ——
    · 引擎每跑一轮读一次 `/publisher/pool`
    · 控制台后台每 6 秒读一次（余额要"尽可能实时"）
    · 用户点「刷新收入」
几处各写一份公式就会得出几个不一样的数。所以算法只在这里，几边都调它。

口径
    收入   = `/publisher/pool` 的 `balances.publisherEarningsUsdc`（平台累计，权威）
    窗口   = 最近 `WINDOW` 秒内的读数（滑动窗口，默认 5 分钟）
    速率   = (窗口里最新的累计 − 窗口起点的累计) ÷ 窗口两端相隔的秒数

为什么用**滑动窗口**而不是"上一次读数到现在"：
    读数是每 6 秒一次，如果只在间隔 ≥ 30 秒时才重算，那么用户点「刷新收入」时
    十有八九落在窗口中间 —— 钱包变了、速率却纹丝不动，看起来像没刷新
    （v5.8.0 之前就是这样）。滑动窗口让**每一次读数都重算**，同时把 6 秒级别的
    抖动摊平成一条平滑的线。

窗口太短（刚启动 / 刚换口径）时不算速率，沿用上一次算出来的值 —— 否则会拿几秒钟
去除，得出一个离谱的数。
"""
from __future__ import annotations

from typing import Dict, Iterable, List, Optional, Tuple

MIN_SPAN = 30.0          # 窗口至少这么长才算得出速率（秒）
WINDOW = 300.0           # 用最近这几秒的读数算平均（5 分钟）
KEEP = 80                # 最多记住这么多个读数（6 秒一个 ≈ 8 分钟）


def _f(value) -> Optional[float]:
    if value in (None, ""):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _samples(mark: Optional[dict]) -> List[Tuple[float, float]]:
    """从 mark 里取回读数序列 `[(时刻, 累计), ...]`（升序）。

    老版本只存了 `at` / `usd`（上一次的起点），没有序列 —— 用它重建两个点即可，
    这样升级时不会把已经在跑的收入速率清零。
    """
    base = dict(mark or {})
    out: List[Tuple[float, float]] = []
    for item in base.get("samples") or ():
        try:
            at, total = float(item[0]), float(item[1])
        except (TypeError, ValueError, IndexError):
            continue
        out.append((at, total))
    if not out:
        at, total = _f(base.get("at")), _f(base.get("usd"))
        if at is not None and total is not None:
            out = [(at, total)]
    out.sort(key=lambda s: s[0])
    return out


def advance(mark: Optional[dict], total: Optional[float], now: float,
            source: str = "balance", window: float = WINDOW,
            min_span: float = MIN_SPAN, sig: Optional[str] = None) -> Dict:
    """推进一次读数，返回新的观测（可以直接当下一次的 mark）。

    返回字段：
        total      平台累计（这次读到的）
        usd        窗口起点那次读到的累计
        at         窗口起点时刻
        span       窗口有多长（秒）
        perSecond  窗口内的平均每秒收入（None = 还没到能算的长度）
        delta      窗口内赚了多少（None = 这次没测）
        samples    窗口内的读数序列 [[时刻, 累计], ...]（下一次接着用）
        source     "balance"（平台余额）/ "ledger"（流水累加，读不到余额时兜底）
    """
    base = dict(mark or {})
    if total is None:
        return base
    total = round(float(total), 6)
    if base and str(base.get("source") or "") != source:
        base = {}                                  # 换了口径就别相减
    # 账号集合变了（加 / 删 / 换 key）：累计余额是**几个账号加起来**的，
    # 多了一个账号余额会突然变多 —— 那不是"赚了一笔"，是口径变了，窗口重开。
    # （单账号也一样：换 key = 换了账户，余额没有可比性）
    if sig is not None and base and base.get("sig") not in (None, sig):
        base = {}
    now = float(now)

    samples = [s for s in _samples(base) if s[0] < now]

    # 提现 / 平台扣款：累计余额变小了。那不是"赚了负数"，是另一件事。
    # 以前直接相减，于是提现之后界面上出现「收入 -$0.78/秒」「这一段赚了 $-229.71」
    # （2026-12-01 用户报的）。这里把窗口从这一笔重开：不沿用那个负速率，
    # 等重新攒够 30 秒再按提现后的余额算 —— 提现既不算收入，也不会把速率清零。
    # 旧的 state 里可能已经存着"提现前 → 提现后"的窗口，所以整段查一遍有没有下降。
    dropped = bool(samples and total < float(samples[-1][1]) - 1e-6) or any(
        b[1] < a[1] - 1e-6 for a, b in zip(samples, samples[1:]))
    if dropped:
        samples = []
        base = {}                     # 别把上面那个（可能已是负的）速率再沿用过来
    samples.append((now, total))

    # 只留窗口内的读数；至少留两个点（不然没有"差"可算）
    cutoff = now - float(window)
    keep = [s for s in samples if s[0] >= cutoff]
    if len(keep) < 2:
        keep = samples[-2:]
    if len(keep) > KEEP:
        keep = keep[-KEEP:]

    start_at, start_total = keep[0]
    span = now - start_at
    out = {"total": total, "usd": start_total, "at": start_at, "source": source,
           "span": span, "perSecond": None, "delta": None,
           "samples": [[at, value] for at, value in keep]}
    if sig is not None:
        out["sig"] = sig
    if span >= float(min_span):
        delta = total - start_total
        out.update(delta=round(delta, 6),
                   perSecond=(delta / span) if span > 0 else None)
    else:
        # 窗口还太短（刚启动 / 刚换口径）：沿用上一次算出来的数，
        # 连同它的 delta/span 一起（两个数必须配对，否则会出现"赚了 $0，历时 10 分钟"）
        out["perSecond"] = _f(base.get("perSecond"))
        out["delta"] = _f(base.get("delta"))
        out["span"] = float(_f(base.get("span")) or span)
        out["at"] = _f(base.get("at")) or start_at
    return out


def combine(marks: Iterable[Optional[dict]]) -> Dict:
    """把**每个账号**的读数合成"全部账号"的那一份（总余额 / 总速率 = 各账号之和）。

    多账号时余额是几个账号加起来的，所以：
      · 总量 = 各账号累计之和（加 / 删 key 时不会凭空多出"收入"）；
      · 速率 / 窗口赚了多少 = 各账号之和；只要有一个账号还攒不够窗口，就是 None
        （宁可显示 `—`，也不拿一半的账号冒充全部）。
    """
    items = [dict(m) for m in (marks or ()) if isinstance(m, dict) and m.get("total") is not None]
    if not items:
        return {}
    total = round(sum(float(m["total"]) for m in items), 6)
    rates = [m.get("perSecond") for m in items]
    deltas = [m.get("delta") for m in items]
    if any(r is None for r in rates) or any(d is None for d in deltas):
        per: Optional[float] = None
        delta: Optional[float] = None
    else:
        per = sum(float(r) for r in rates)
        delta = round(sum(float(d) for d in deltas), 6)
    spans = [float(m.get("span") or 0.0) for m in items]
    ats = [float(m.get("at") or 0.0) for m in items]
    return {"total": total, "perSecond": per, "delta": delta,
            "span": min(spans) if spans else 0.0,
            "at": min((a for a in ats if a), default=0.0) or None,
            "source": "balance", "samples": []}


def fields(mark: Optional[dict]) -> Dict:
    """给界面的那一份（状态条直接显示这几个数）。"""
    m = dict(mark or {})
    return {
        "perSecond": m.get("perSecond"),
        "usd": m.get("delta"),
        "total": m.get("total"),
        "span": float(m.get("span") or 0.0),
        "at": m.get("at"),
        "source": m.get("source"),
    }
