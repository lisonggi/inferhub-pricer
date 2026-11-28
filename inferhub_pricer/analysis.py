# -*- coding: utf-8 -*-
"""分析面板的口径：把平台的分析数据 + 当前挂单 + 在架账号与额度拼成一张表。

数据来源（**服务端**就已经聚合好了，客户端不用自己攒历史）：

    GET /publisher/analytics   每个 upstream / 每个模型 × 24h/7d/30d/all：
                               reqs（成交笔数）、inputTokens、outputTokens、收入
                               外加最近 30 天的日收入
    GET /catalog               当前的对手簿（我的价、主力价、对手数）
    GET /publisher/pool        在架账号数 / 剩余额度

**平台不给"别人卖了多少"**，所以这里不编市场成交量。判断"是市场没需求还是我贵了"
只看可观测的事实：

    有成交                                    -> 有成交（价格不是问题）
    零成交 + 我自己停售了                      -> 停售中
    零成交 + 这个上游没有在售账号              -> 无在售（不是需求问题）
    零成交 + 我不比主力贵                      -> 需求差
    零成交 + 我比主力贵 0.5pp 以上             -> 价贵了
    零成交 + 只贵不到 0.5pp                    -> 几乎持平（这点差价解释不了零成交）
"""
from __future__ import annotations

from typing import Dict, Iterable, List, Optional

WINDOWS = ("24h", "7d", "30d", "all")
SYNTHETIC = {"pre-rollup", "deleted-model"}


def _f(value) -> Optional[float]:
    if value in (None, ""):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _i(value) -> Optional[int]:
    v = _f(value)
    return None if v is None else int(v)


def unit_price(earnings: Optional[float], tokens: Optional[int]) -> Optional[float]:
    """实际卖出单价（$/Mtok）= 收入 / token。没有 token 就是 None（不要显示 0）。"""
    if not earnings or not tokens:
        return None
    return round(float(earnings) / float(tokens) * 1e6, 4)


def gap_pp(my: Optional[float], ref: Optional[float]) -> Optional[float]:
    """我的折扣 - 主力价（pp）。正数 = 我比主力便宜（折扣更大 = 价格更低）。"""
    if my is None or ref is None:
        return None
    return round(float(my) - float(ref), 1)


def verdict(reqs: Optional[int], gap: Optional[float],
            onsale: Optional[int], paused: bool = False) -> str:
    """一条结论。`reqs` 是这个窗口里的成交笔数，`paused` = 我自己把它停售了。

    顺序是有讲究的：有成交就是有成交（停售过的模型也可能有历史成交）；
    没成交时先看是不是我自己关了它（停售中），再看有没有在售账号（无在售），
    最后才谈价格 —— 否则「停售」会被误报成「需求差」。
    """
    if reqs is None:
        return "unknown"
    if reqs > 0:
        return "selling"
    if paused:
        return "paused"
    if onsale is not None and onsale <= 0:
        return "not_listed"
    if gap is None:
        return "unknown"
    if gap <= -0.5:
        return "too_expensive"
    if gap >= 0:
        return "no_demand"
    return "borderline"


def models(payload: Optional[dict], window: str,
           live: Optional[Dict[str, dict]] = None,
           capacity: Optional[Dict[str, dict]] = None) -> List[dict]:
    """一张表：每个模型在这个窗口卖了多少、现在什么位置、为什么。

    `live`     {model_key: 行契约里的那一行}（给"我现在的价 / 主力价 / 对手数"）
    `capacity` {upstream_slug: {onsale, quota}}
    """
    payload = payload or {}
    live = live or {}
    capacity = capacity or {}
    out: List[dict] = []
    for up in payload.get("upstreams") or []:
        slug = str(up.get("slug") or "")
        prefix = str(up.get("prefix") or "")
        cap = capacity.get(slug) or {}
        for item in up.get("models") or []:
            key = str(item.get("key") or "")
            if not key or key in SYNTHETIC:
                continue
            model = f"{prefix}/{key}" if prefix else key
            earnings = (item.get("earnings") or {}).get(window)
            reqs = _i((item.get("reqs") or {}).get(window))
            tokens_in = _i((item.get("inputTokens") or {}).get(window)) or 0
            tokens_out = _i((item.get("outputTokens") or {}).get(window)) or 0
            tokens = tokens_in + tokens_out
            row = live.get(model) or {}
            if not reqs and not earnings and not row:
                # 没挂单、这个窗口也没成交 —— 是「我没在卖」而不是「分析对象」，不占一行
                continue
            my = _f(row.get("myPctOff"))
            ref = _f(row.get("refPctOff"))
            gap = gap_pp(my, ref)
            onsale = _i(cap.get("onsale"))
            quota = _f(cap.get("quota"))
            paused = row.get("modelEnabled") is False
            out.append({
                "model": model,
                "upstream": slug,
                "label": item.get("label") or key,
                "reqs": reqs,
                "earnings": round(float(earnings), 6) if earnings else 0.0,
                "tokensIn": tokens_in,
                "tokensOut": tokens_out,
                "tokens": tokens,
                "unitPrice": unit_price(_f(earnings), tokens),
                "myPct": my,
                "refPct": ref,
                "floorPct": _f(row.get("floorPctOff")),
                "gapPp": gap,
                "sellers": _i(row.get("sellers")),
                "onsale": onsale,
                "quota": quota,
                "inPool": bool(row),
                "paused": paused,
                "verdict": verdict(reqs, gap, onsale, paused),
            })
    out.sort(key=lambda r: (-(r["earnings"] or 0), -(r["reqs"] or 0), r["model"]))
    return out


def summary(payload: Optional[dict], window: str,
            rows: Iterable[dict]) -> dict:
    """窗口合计。收入/请求用平台的 totals，单价自己算（同一口径）。

    token 从**逐模型行**汇总：平台的模型值是 upstream 值的精确分解（合成键没有
    request/token），所以两条路等价，而逐模型行在 upstream 缺字段时仍然有数。
    """
    payload = payload or {}
    totals = payload.get("totals") or {}
    earnings = _f((totals.get("usage") or {}).get(window))
    reqs = _i((totals.get("reqs") or {}).get(window))
    rows = list(rows)
    # 平台的合计偶尔可能缺窗口键；模型值是它的精确分解，缺了就用它兜底
    if reqs is None:
        reqs = sum(int(r.get("reqs") or 0) for r in rows)
    if earnings is None:
        earnings = sum(float(r.get("earnings") or 0.0) for r in rows)
    tokens = sum(int(r.get("tokens") or 0) for r in rows)
    return {
        "window": window,
        "earnings": round(float(earnings), 6) if earnings else 0.0,
        "reqs": reqs or 0,
        "tokens": tokens,
        "unitPrice": unit_price(earnings, tokens),
        "models": len(rows),
        "selling": sum(1 for r in rows if r["verdict"] == "selling"),
        "idle": sum(1 for r in rows if r["verdict"] == "no_demand"),
        "expensive": sum(1 for r in rows if r["verdict"] == "too_expensive"),
        "notListed": sum(1 for r in rows if r["verdict"] == "not_listed"),
        "paused": sum(1 for r in rows if r["verdict"] == "paused"),
    }


def daily(payload: Optional[dict]) -> List[dict]:
    """最近 30 天日收入（平台已经按天聚合，缺的天不补）。"""
    out = []
    for item in (payload or {}).get("daily") or []:
        day = str(item.get("d") or "")
        amount = _f(item.get("amt"))
        if day and amount is not None:
            out.append({"d": day, "amount": round(float(amount), 6)})
    return out
