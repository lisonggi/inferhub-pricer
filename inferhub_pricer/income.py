# -*- coding: utf-8 -*-
"""收入速率：**两次读到余额**之间的平均每秒收入（唯一实现）。

为什么要单独一个模块：这个数现在有两个来源在推进它 ——
    · 引擎每跑一轮读一次 `/publisher/pool`
    · 控制台的后台每 5 秒读一次（余额要"尽可能实时"）
两处各写一份公式就会得出两个不一样的数（用户会在状态条上同时看到"收入速率"
和"刷新后的收入速率"对不上）。所以算法只在这里，两边都调它。

口径
    收入   = `/publisher/pool` 的 `balances.publisherEarningsUsdc`（平台累计，权威）
    这一段 = 上一次读数 -> 这一次读数
    速率   = (这一次累计 − 上一次累计) ÷ 两次之间隔的秒数
    间隔 < MIN_SPAN（连点刷新 / 页面狂刷）时不推进起点，沿用上一次的速率 ——
    否则会拿几秒钟去除，得出一个离谱的数。
"""
from __future__ import annotations

from typing import Dict, Optional

MIN_SPAN = 30.0          # 两次读数至少隔这么久才算一次速率（秒）


def _f(value) -> Optional[float]:
    if value in (None, ""):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def advance(mark: Optional[dict], total: Optional[float], now: float,
            source: str = "balance", min_span: float = MIN_SPAN) -> Dict:
    """推进一次读数，返回新的观测（可以直接当下一次的 mark）。

    返回字段：
        total      平台累计（这次读到的）
        usd        起点那次读到的累计（下一次相减用）
        at         起点时刻
        span       上一次有效区间有多长（秒）
        perSecond  那一段的平均每秒收入（None = 还没有可比区间）
        delta      这一段赚了多少（None = 这次没测）
        source     "balance"（平台余额）/ "ledger"（流水累加，读不到余额时兜底）
    """
    if total is None:
        return dict(mark or {})
    total = round(float(total), 6)
    base = dict(mark or {})
    if base and str(base.get("source") or "") != source:
        base = {}                                  # 换了口径就别相减
    prev_usd, prev_at = _f(base.get("usd")), _f(base.get("at"))
    out = {"total": total, "usd": prev_usd, "at": prev_at, "source": source,
           "span": float(_f(base.get("span")) or 0.0),
           "perSecond": _f(base.get("perSecond")),
           # 没到最小间隔时沿用上一次测到的"这一段赚了多少"：它和 span 是同一段，
           # 一起显示才不会出现"赚了 $0，历时 10 分钟"这种自相矛盾的提示。
           "delta": _f(base.get("delta"))}
    if prev_usd is None or prev_at is None:
        out.update(usd=total, at=now, span=0.0, perSecond=None)     # 第一次：只记起点
        return out
    span = float(now) - float(prev_at)
    if span >= float(min_span):
        delta = total - prev_usd
        out.update(usd=total, at=now, span=span,
                   perSecond=(delta / span) if span > 0 else None, delta=round(delta, 6))
    # 间隔太短：不推进起点，沿用上一次算出来的速率
    return out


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
