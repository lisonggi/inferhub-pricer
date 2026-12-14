# -*- coding: utf-8 -*-
"""自我学习：从**自己的成交**里学「这个价位到底卖不卖得动」。

系统不预测市场，只记事实：我在折扣 X 上挂了多久、这段时间出了几单。
得到的是"实测成交速率"（单/小时）。它解决的问题很具体：

    同样的"没成交"，可能是三种完全相反的情况：
      ① 市场本来就没人买        -> 降价只会丢利润，别动
      ② 我被别人压住了（更便宜）-> 可以往下一个真实档位靠
      ③ 我太贵了（我在最便宜）  -> 也该往下靠一点

只看撮合簿分不清 ① 和 ③；只看"我有没有成交"分不清 ② 和 ③。
所以把"我在每个价位上的实测速率"记下来（给人看，也用于"卖不卖得动"的判断）。

三条规矩：

· **只记自己的成交**：平台没有"别人成交了什么价"的明细，这是唯一可靠的口径。
· **纯事实**：这里只产出数字，绝不产生价格。价格仍然只由手动价 / 策略组合决定。
· **会忘**：按 24 小时半衰期衰减，只留离当前价最近的若干个档，state 不会越滚越大。
"""
from __future__ import annotations

import math
from typing import Dict, List, Optional

BAND_PP = 1.0                 # 一个桶多宽（折扣百分点）
HALF_LIFE_HOURS = 24.0        # 老数据的半衰期：昨天的行情不该压住今天的判断
MAX_HOURS_PER_OBS = 900 / 3600.0   # 单次最多记 15 分钟曝光（进程睡了一夜不算进去）
MAX_BANDS = 12                # 每个模型留几个桶（离当前价最近的优先）
MIN_HOURS = 0.03              # 曝光不到 ~2 分钟就不算"测过"
STALE_DAYS = 14               # 这么久没见过的模型整条丢掉


def band_of(pct: float) -> str:
    """折扣 -> 桶名（1pp 一格，向下取整）。"""
    return f"{math.floor(float(pct) / BAND_PP) * BAND_PP:.1f}"


def _decay(cell: dict, now: float) -> None:
    """把桶里的数衰减到 now（就地改）。"""
    t = float(cell.get("t") or 0.0)
    if t and now > t:
        f = 0.5 ** ((now - t) / (HALF_LIFE_HOURS * 3600.0))
        cell["h"] = float(cell.get("h") or 0.0) * f
        cell["n"] = float(cell.get("n") or 0.0) * f
    cell["t"] = now


def _trim(bands: Dict[str, dict], pct: float) -> None:
    """桶太多就按"离当前价近"和"样本多"取舍，state 保持小。"""
    if len(bands) <= MAX_BANDS:
        return
    def score(item):
        name, cell = item
        try:
            near = abs(float(name) - float(pct))
        except (TypeError, ValueError):
            near = 999.0
        return (-(float(cell.get("n") or 0.0) + float(cell.get("h") or 0.0)), near)
    for name, _cell in sorted(bands.items(), key=score)[MAX_BANDS:]:
        bands.pop(name, None)


def observe(panel: dict, model: str, pct: Optional[float], now: float,
            sold_total: Optional[int] = None) -> None:
    """记一次：从上次观察到 now，我一直挂在上次的价上，期间出了几单。

    `sold_total` = 平台流水里这个模型的**累计**成交笔数（用差分算"这段时间出了几单"，
    重复调用同一个读数不会重复计数）。
    """
    if pct is None or not model:
        return
    rec = panel.get(model)
    if not isinstance(rec, dict):
        rec = {"bands": {}, "seen": 0.0, "pct": None, "sold": None}
        panel[model] = rec
    bands = rec.get("bands")
    if not isinstance(bands, dict):
        bands = rec["bands"] = {}

    last = float(rec.get("seen") or 0.0)
    prev = rec.get("pct")
    dt = 0.0 if not last else max(0.0, min(now - last, MAX_HOURS_PER_OBS * 3600.0))

    new_sales = 0
    if sold_total is not None:
        old = rec.get("sold")
        if old is not None:
            new_sales = max(0, int(sold_total) - int(old))
        rec["sold"] = int(sold_total)

    if prev is not None and dt > 0:
        cell = bands.setdefault(band_of(prev), {"h": 0.0, "n": 0.0, "t": now})
        _decay(cell, now)
        cell["h"] = float(cell.get("h") or 0.0) + dt / 3600.0
        cell["n"] = float(cell.get("n") or 0.0) + new_sales
        _trim(bands, float(pct))

    rec["seen"] = now
    rec["pct"] = float(pct)


def rows(rec: dict, now: float) -> List[dict]:
    """这个模型的实测表（按折扣从便宜到贵之前的顺序：升序）。"""
    out = []
    for name, cell in (rec or {}).get("bands", {}).items():
        t = float((cell or {}).get("t") or 0.0)
        f = 0.5 ** (max(0.0, now - t) / (HALF_LIFE_HOURS * 3600.0)) if t else 1.0
        hours = float((cell or {}).get("h") or 0.0) * f
        sales = float((cell or {}).get("n") or 0.0) * f
        if hours < MIN_HOURS:
            continue
        out.append({"pct": float(name), "hours": round(hours, 2),
                    "sales": round(sales, 2),
                    "rate": round(sales / hours, 2) if hours > 0 else 0.0})
    return sorted(out, key=lambda r: r["pct"])


def describe(rec: dict, now: float, limit: int = 5) -> str:
    """给大模型看的一行：「★82.0:875单/h(0.2h) 80.0:232单/h(0.8h)」。

    按折扣排好（便宜的在前面），★ 标出**我自己卖出过的最高速率** —— 它就是
    "我在这个模型上属于第一梯队"的样子，当前速率和它比就能判断。
    小时数一起给：0.02h 的一单不算证据。
    """
    items = rows(rec, now)
    if not items:
        return ""
    picked = sorted(items, key=lambda r: -r["pct"])[:limit]
    best = max(items, key=lambda r: r["rate"])
    if best["rate"] > 0 and best["pct"] not in [r["pct"] for r in picked]:
        picked.append(best)                 # 最好的那一档必须被看到
    parts = []
    for r in sorted(picked, key=lambda r: r["pct"]):
        star = "★" if best["rate"] > 0 and abs(r["pct"] - best["pct"]) < 1e-9 else ""
        parts.append(f"{star}{r['pct']:.1f}:{r['rate']:.0f}单/h({r['hours']:.1f}h)")
    return " ".join(parts)


def prune(panel: dict, now: float) -> int:
    """丢掉很久没见过的模型（state 不会越滚越大）。返回清掉几条。"""
    gone = [m for m, rec in panel.items()
            if now - float((rec or {}).get("seen") or 0.0) > STALE_DAYS * 86400]
    for m in gone:
        panel.pop(m, None)
    return len(gone)
