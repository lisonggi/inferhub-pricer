# -*- coding: utf-8 -*-
"""账号池：把 `/publisher/providers` 的账号行聚合成界面上那一条信息。

界面上要的是「账号数量 / 在售（剩多少积分）/ 有效（剩多少积分）/ 失效（剩多少积分）/ 耗尽」。
两件事必须说清楚，不然以后又会有人各算一套：

1. **计数用平台的摘要**（`/publisher/pool` 的 `totals`）。`valid` / `routable` / `drained`
   都是平台自己的定义，我们照抄：
   - `valid`     = key 检查通过（`apiKeyCheckStatus == "ok"`）
   - `routable`  = 此刻能接单（启用 + 有效 + 没耗尽 + 不在冷却）→ 界面上的「在售」
   - `drained`   = 被平台停用，等额度重置 → 界面上的「耗尽」
   - 三个数互不重叠地覆盖全部账号：`total = routable + drained + 冷却 + 失效 + 未检查`
2. **剩余积分只能从账号行算**（`observedLimitTokens - observedUsedTokens`）。
   摘要只给全池总量（`limitTokens - usedTokens`），分不出「在售的那 42 个还剩多少」。
   没有读数的账号（`observedLimitTokens` 空/0）不参与平均，界面显示「—」而不是 0。

纯函数、无 IO：`aggregate(rows, summary)` 只吃数据。
"""

from __future__ import annotations

from typing import Any, Dict, Iterable, Optional

# 界面上按这个顺序显示（也是 `remaining` / `pct` 的键）
CATS = ("onsale", "valid", "invalid", "drained", "all")


def classify(row: Dict[str, Any]) -> Dict[str, bool]:
    """一个账号此刻算哪一类（**互不排斥**：一个「在售」账号同时也是「有效」）。"""
    status = str(row.get("apiKeyCheckStatus") or "").strip().lower()
    valid = status == "ok"
    enabled = bool(row.get("enabled"))
    drained = bool(row.get("drainedUntil"))
    cooling = bool(row.get("cooldownUntil"))
    return {
        "valid": valid,
        "unchecked": not status,
        "invalid": bool(status) and not valid,
        "drained": drained,
        "cooling": cooling,
        # 在售 = 平台判定的 routable（这里用同样的四个条件，摘要缺失时兜底）
        "onsale": valid and enabled and not drained and not cooling,
    }


def _reading(row: Dict[str, Any]) -> Optional[Dict[str, float]]:
    """这个账号的额度读数。没有读数（从没探测到）返回 None —— 不能当 0 算。"""
    try:
        limit = float(row.get("observedLimitTokens"))
        used = float(row.get("observedUsedTokens"))
    except (TypeError, ValueError):
        return None
    if limit <= 0:
        return None
    used = min(max(used, 0.0), limit)
    return {"limit": limit, "used": used, "remaining": max(0.0, limit - used)}


def _blank() -> Dict[str, float]:
    return {"readings": 0, "remaining": 0.0, "limit": 0.0, "used": 0.0}


def _add(bucket: Dict[str, float], read: Optional[Dict[str, float]]) -> None:
    if not read:
        return
    bucket["readings"] += 1
    bucket["remaining"] += read["remaining"]
    bucket["limit"] += read["limit"]
    bucket["used"] += read["used"]


def _finish(bucket: Dict[str, float]) -> Dict[str, Any]:
    limit = bucket["limit"]
    pct = round(100.0 * bucket["remaining"] / limit, 1) if limit > 0 else None
    if not bucket["readings"]:
        return {"remaining": None, "limit": None, "pct": None, "readings": 0}
    return {
        "remaining": int(round(bucket["remaining"])),
        "limit": int(round(limit)),
        "pct": pct,
        "readings": int(bucket["readings"]),
    }


def _merge_summary(upstreams: Iterable[Dict[str, Any]]) -> Dict[str, int]:
    """把每个 upstream 的摘要加成一个总数（我的账号一般只挂一两条上游）。"""
    out = {"total": 0, "enabled": 0, "valid": 0, "invalid": 0, "unchecked": 0,
           "routable": 0, "drained": 0, "coolingDown": 0, "withQuota": 0,
           "usedTokens": 0.0, "limitTokens": 0.0}
    for u in upstreams or ():
        if not isinstance(u, dict):
            continue
        for key in ("total", "enabled", "valid", "invalid", "unchecked", "routable",
                    "drained", "coolingDown", "withQuota"):
            try:
                out[key] += int(u.get(key) or 0)
            except (TypeError, ValueError):
                pass
        for key in ("usedTokens", "limitTokens"):
            try:
                out[key] += float(u.get(key) or 0)
            except (TypeError, ValueError):
                pass
    return out


def aggregate(rows: Iterable[Dict[str, Any]], summary: Optional[Dict[str, Any]] = None,
              now: Optional[float] = None) -> Dict[str, Any]:
    """账号池的一行字：计数 + 各类别剩余积分。

    `summary` 是 `/publisher/pool` 的 `totals`（或 `upstreams` 列表），有就用它做计数，
    没有就退回按账号行数。剩余积分永远按行算。
    """
    rows = [r for r in (rows or ()) if isinstance(r, dict)]
    if isinstance(summary, dict) and "totals" in summary:
        # `/publisher/pool` 原样传进来：`totals` 就是全池摘要
        summary = summary.get("totals") or None
    elif isinstance(summary, dict) and "upstreams" in summary:
        summary = _merge_summary(summary.get("upstreams") or [])
    elif isinstance(summary, (list, tuple)):
        summary = _merge_summary(summary)

    # ---- 计数 ----
    counts = {"total": 0, "onsale": 0, "valid": 0, "invalid": 0, "drained": 0,
              "cooling": 0, "unchecked": 0}
    buckets = {kind: _blank() for kind in CATS}
    by_up: Dict[str, Dict[str, Any]] = {}
    for row in rows:
        flags = classify(row)
        counts["total"] += 1
        for key in ("valid", "invalid", "drained", "cooling", "unchecked", "onsale"):
            if flags.get(key):
                counts[key] += 1
        read = _reading(row)
        _add(buckets["all"], read)
        if flags["onsale"]:
            _add(buckets["onsale"], read)
        if flags["valid"]:
            _add(buckets["valid"], read)
        if flags["invalid"]:
            _add(buckets["invalid"], read)
        if flags["drained"]:
            _add(buckets["drained"], read)
        slug = str(row.get("upstreamSlug") or "")
        if slug:
            up = by_up.setdefault(slug, {"slug": slug, "counts": {"total": 0, "onsale": 0,
                                                                 "valid": 0, "invalid": 0,
                                                                 "drained": 0},
                                         "bucket": _blank(),
                                         "buckets": {kind: _blank() for kind in CATS}})
            up["counts"]["total"] += 1
            for key in ("onsale", "valid", "invalid", "drained"):
                if flags.get(key):
                    up["counts"][key] += 1
            _add(up["bucket"], read)
            # 每个平台也要分得清"在售的那几个还剩多少 / 失效的那几个还剩多少"
            _add(up["buckets"]["all"], read)
            for key in ("onsale", "valid", "invalid", "drained"):
                if flags.get(key):
                    _add(up["buckets"][key], read)

    # 平台摘要优先：它才是「平台认为有几个在售 / 几个耗尽」的权威
    if summary:
        for key, src in (("total", "total"), ("onsale", "routable"), ("valid", "valid"),
                         ("invalid", "invalid"), ("drained", "drained"),
                         ("cooling", "coolingDown"), ("unchecked", "unchecked")):
            try:
                value = summary.get(src)
            except AttributeError:
                value = None
            if value is not None:
                counts[key] = int(value)

    out: Dict[str, Any] = {"ts": now, **counts,
                           "remaining": {}, "limit": {}, "pct": {}, "readings": {}}
    for kind in CATS:
        info = _finish(buckets[kind])
        for field in ("remaining", "limit", "pct", "readings"):
            out[field][kind] = info[field]
    # 全池总量：摘要给了就直接用（它包含那些没读到 limit 的账号）
    if summary:
        try:
            total_limit = float(summary.get("limitTokens") or 0)
            total_used = float(summary.get("usedTokens") or 0)
        except (TypeError, ValueError):
            total_limit = total_used = 0.0
        if total_limit > 0:
            out["limit"]["all"] = int(round(total_limit))
            out["remaining"]["all"] = int(round(max(0.0, total_limit - total_used)))
            out["pct"]["all"] = round(100.0 * out["remaining"]["all"] / total_limit, 1)

    out["upstreams"] = [
        {"slug": up["slug"], **up["counts"], **_finish(up["bucket"]),
         # 每个平台、每一类各自的剩余积分（`—` = 那一类没有额度读数，不能当 0）
         "byCat": {kind: _finish(up["buckets"][kind]) for kind in CATS}}
        for up in by_up.values()
    ]
    return out


def empty(now: Optional[float] = None) -> Dict[str, Any]:
    """还没读到账号时的形状（界面照样能渲染，不会因为缺键报错）。"""
    return aggregate([], None, now)
