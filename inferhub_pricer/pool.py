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

import time
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, Optional

# 界面上按这个顺序显示（也是 `remaining` / `pct` 的键）
# 总共积分 = 在售 + 冷却 + 失效（耗尽理论上没有分，按 0 算，不进 all）
CATS = ("onsale", "cooling", "invalid", "drained", "all")


def _active_until(value, now: float) -> tuple:
    """(是否还没到期, 到期时间戳)。空 = False；解析不了的非空值保守当未到期。"""
    text = str(value or "").strip()
    if not text:
        return False, None
    ts = parse_stamp(value)
    if ts is None:
        return True, None
    return ts > float(now), ts


def classify(row: Dict[str, Any], now: Optional[float] = None) -> Dict[str, Any]:
    """一个账号此刻算哪一类（在售 / 冷却 / 失效 / 耗尽互斥）。

    优先级：key 无效 → 失效；未检查 → 其他；drainedUntil > now → 耗尽；
    cooldownUntil > now → 冷却；启用且有效 → 在售；其余（停用等）→ 其他。
    `valid` 仍是"key 检查通过"（含耗尽/冷却），只做统计口径，不用于界面显示。
    """
    now = time.time() if now is None else float(now)
    status = str(row.get("apiKeyCheckStatus") or "").strip().lower()
    valid = status == "ok"
    enabled = bool(row.get("enabled"))
    invalid = bool(status) and not valid
    unchecked = not status
    drained, drained_at = _active_until(row.get("drainedUntil"), now)
    cooling, cooling_at = _active_until(row.get("cooldownUntil"), now)
    if invalid:
        category = "invalid"
    elif unchecked:
        category = "other"
    elif drained:
        category = "drained"
    elif cooling:
        category = "cooling"
    elif valid and enabled:
        category = "onsale"
    else:
        category = "other"
    return {
        "valid": valid,
        "unchecked": unchecked,
        "invalid": category == "invalid",
        "drained": category == "drained",
        "cooling": category == "cooling",
        "onsale": category == "onsale",
        "category": category,
        "drainedAt": drained_at if category == "drained" else None,
        "coolingAt": cooling_at if category == "cooling" else None,
    }


def _reading(row: Dict[str, Any]) -> Optional[Dict[str, float]]:
    """这个账号的额度读数。没有读数（从没探测到）返回 None —— 不能当 0 算。

    ⚠ 这是**降级**路径：`/publisher/providers` 的每一行只带**一个**窗口的读数
    （`observedWindow`，比如 `bonus2`）。一个账号其实有好几个额度窗口
    （bonus1..bonus19 + monthly），只算一个会让"剩余积分"严重偏小
    （2026-12-02 线上：574 个账号只算一个窗口 = 47 万，实际 155 万）。
    有 `usage-windows` 数据时走 `_windows_reading`。
    """
    try:
        limit = float(row.get("observedLimitTokens"))
        used = float(row.get("observedUsedTokens"))
    except (TypeError, ValueError):
        return None
    if limit <= 0:
        return None
    used = min(max(used, 0.0), limit)
    return {"limit": limit, "used": used, "remaining": max(0.0, limit - used),
            "windows": 1}


def parse_stamp(value) -> Optional[float]:
    """ISO 时间 -> epoch 秒（认 `2026-12-08T06:33:17Z` 和 `2026-12-08 06:33:17+00`）。"""
    text = str(value or "").strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00").replace(" ", "T"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.timestamp()


_stamp = parse_stamp              # 旧内部名字，保留兼容


def _windows_reading(windows, now: Optional[float]) -> Optional[Dict[str, float]]:
    """一个账号的**全部**额度窗口加起来（唯一正确的"剩余积分"口径）。

    `/publisher/providers/usage-windows` 每个账号给一组窗口：
        windowKind=bonus1/bonus2/…/monthly, usedTokens, limitTokens, resetAt
    已经过期的窗口（resetAt <= now）不算 —— 那份配额早就作废了，平台会另给一个新的。
    一个能用的窗口都没有 -> None（界面显示「—」，不能当 0）。
    """
    limit = used = 0.0
    count = 0
    for item in windows or ():
        if not isinstance(item, dict):
            continue
        try:
            lim = float(item.get("limitTokens"))
        except (TypeError, ValueError):
            continue
        if lim <= 0:
            continue
        reset = parse_stamp(item.get("resetAt"))
        if reset is not None and now is not None and reset <= float(now):
            continue
        try:
            spent = float(item.get("usedTokens"))
        except (TypeError, ValueError):
            spent = 0.0
        limit += lim
        used += min(max(spent, 0.0), lim)
        count += 1
    if not count:
        return None
    return {"limit": limit, "used": used, "remaining": max(0.0, limit - used),
            "windows": count}


def account_reading(row: Dict[str, Any], windows: Optional[Dict[str, Any]] = None,
                    now: Optional[float] = None) -> Optional[Dict[str, float]]:
    """一个账号当前的额度读数：优先"全部窗口合计"，没有窗口数据就退回账号行。

    账号管理页（每个号的「剩余」）和账号池统计（每类的「余 X」）都走这一个入口，
    否则两边又会给出两个不同的数。
    """
    if not isinstance(row, dict):
        return None
    if windows is not None:
        read = _windows_reading(windows.get(str(row.get("id") or "")), now)
        if read is not None:
            return read
    return _reading(row)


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
              now: Optional[float] = None,
              windows: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """账号池的一行字：计数 + 各类别剩余积分。

    `summary` 是 `/publisher/pool` 的 `totals`（或 `upstreams` 列表），有就用它做计数，
    没有就退回按账号行数。

    `windows` 是 `/publisher/providers/usage-windows` 的返回（providerId -> 窗口列表）。
    **给了就用它算剩余积分**：一个账号有好几个额度窗口，账号行只带其中一个，
    拿它算会严重偏小（2026-12-02 线上：47 万 vs 实际 155 万）。
    没给（老调用方 / 接口读失败）就退回账号行里的单窗口读数。
    """
    rows = [r for r in (rows or ()) if isinstance(r, dict)]
    by_up_summary = []
    if isinstance(summary, dict) and "totals" in summary:
        # `/publisher/pool` 原样传进来：`totals` 是全池摘要，`upstreams` 是每个平台的摘要
        by_up_summary = [u for u in (summary.get("upstreams") or []) if isinstance(u, dict)]
        summary = summary.get("totals") or None
    elif isinstance(summary, dict) and "upstreams" in summary:
        by_up_summary = [u for u in (summary.get("upstreams") or []) if isinstance(u, dict)]
        summary = _merge_summary(by_up_summary)
    elif isinstance(summary, (list, tuple)):
        by_up_summary = [u for u in summary if isinstance(u, dict)]
        summary = _merge_summary(by_up_summary)

    # ---- 计数 ----
    counts = {"total": 0, "onsale": 0, "valid": 0, "invalid": 0, "drained": 0,
              "cooling": 0, "unchecked": 0}
    buckets = {kind: _blank() for kind in CATS}
    by_up: Dict[str, Dict[str, Any]] = {}
    cooling_until: Optional[float] = None
    drained_until: Optional[float] = None
    thaws: list = []
    for row in rows:
        flags = classify(row, now)
        counts["total"] += 1
        for key in ("valid", "invalid", "drained", "cooling", "unchecked", "onsale"):
            if flags.get(key):
                counts[key] += 1
        cat = flags.get("category")
        # 口径唯一：和账号管理页共用 `account_reading`（同一个"全部窗口"算法）
        read = account_reading(row, windows, now)
        # 总共积分 = 在售 + 冷却 + 失效（耗尽按 0，未检查/停用不计）
        if cat in ("onsale", "cooling", "invalid"):
            _add(buckets["all"], read)
        if cat in ("onsale", "cooling", "invalid", "drained"):
            _add(buckets[cat], read)
        if cat == "cooling" and flags.get("coolingAt") is not None:
            cooling_until = (flags["coolingAt"] if cooling_until is None
                             else min(cooling_until, flags["coolingAt"]))
        if cat == "drained" and flags.get("drainedAt") is not None:
            drained_until = (flags["drainedAt"] if drained_until is None
                             else min(drained_until, flags["drainedAt"]))
        thaw = None
        until = (flags.get("coolingAt") if cat == "cooling"
                 else flags.get("drainedAt") if cat == "drained" else None)
        if cat in ("cooling", "drained") and until is not None:
            thaw = {"id": str(row.get("id") or ""),
                    "name": str(row.get("displayName") or row.get("label")
                                or row.get("id") or ""),
                    "kind": cat, "until": float(until),
                    "remaining": None if not read else int(round(read["remaining"])),
                    "limit": None if not read else int(round(read["limit"]))}
            thaws.append(thaw)
        slug = str(row.get("upstreamSlug") or "")
        if slug:
            up = by_up.setdefault(slug, {"slug": slug,
                                         "counts": {"total": 0, "onsale": 0, "valid": 0,
                                                    "invalid": 0, "drained": 0, "cooling": 0},
                                         "bucket": _blank(),
                                         "allModelsOn": True,
                                         "coolingUntil": None, "drainedUntil": None,
                                         "thaws": [],
                                         "buckets": {kind: _blank() for kind in CATS}})
            # 「所有账号都开着全部模型」时，某个模型的可售账号数 = 在售账号数
            # （平台没有"每个模型有几个账号"的批量接口，只能退而求其次）
            try:
                total_models = int(row.get("modelCount") or 0)
                on_models = int(row.get("enabledModelCount") or 0)
            except (TypeError, ValueError):
                total_models = on_models = 0
            if total_models > 0 and on_models < total_models:
                up["allModelsOn"] = False
            up["counts"]["total"] += 1
            for key in ("onsale", "valid", "invalid", "drained", "cooling"):
                if flags.get(key):
                    up["counts"][key] += 1
            if cat in ("onsale", "cooling", "invalid"):
                _add(up["bucket"], read)
                _add(up["buckets"]["all"], read)
            for key in ("onsale", "cooling", "invalid", "drained"):
                if flags.get(key):
                    _add(up["buckets"][key], read)
            if cat == "cooling" and flags.get("coolingAt") is not None:
                at = flags["coolingAt"]
                up["coolingUntil"] = at if up["coolingUntil"] is None else min(up["coolingUntil"], at)
            if cat == "drained" and flags.get("drainedAt") is not None:
                at = flags["drainedAt"]
                up["drainedUntil"] = at if up["drainedUntil"] is None else min(up["drainedUntil"], at)
            if thaw is not None:
                up["thaws"].append(thaw)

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

    # 每个平台同样以平台摘要为准 —— `/publisher/pool` 的 `upstreams[].routable`
    # 就是引擎决策用的 `my_live`。用账号行自己数会差几个号（冷却/抽干的判定时点
    # 不同），界面上就会出现三个"在售"互相打架（2026-12-02：行数 523 / 平台 527 /
    # 摘要总数 528）。
    for u in by_up_summary:
        up = by_up.get(str(u.get("upstreamSlug") or ""))
        if up is None:
            continue
        for key, src in (("total", "total"), ("onsale", "routable"), ("valid", "valid"),
                         ("invalid", "invalid"), ("drained", "drained"),
                         ("cooling", "coolingDown")):
            value = u.get(src)
            if value is None:
                continue
            try:
                up["counts"][key] = int(value)
            except (TypeError, ValueError):
                pass
        # 平台摘要给的是这个平台最早的重置/耗尽结束时间；账号行没有时用它兜底
        if up.get("drainedUntil") is None:
            at = parse_stamp(u.get("nextDrainEndsAt"))
            if at is not None:
                up["drainedUntil"] = at
        if up.get("drainedUntil") is not None:
            at = float(up["drainedUntil"])
            drained_until = at if drained_until is None else min(drained_until, at)
        if up.get("coolingUntil") is not None:
            at = float(up["coolingUntil"])
            cooling_until = at if cooling_until is None else min(cooling_until, at)

    thaws.sort(key=lambda x: (x.get("until") or 0.0, x.get("name") or ""))
    out: Dict[str, Any] = {"ts": now, **counts,
                           "coolingUntil": cooling_until, "drainedUntil": drained_until,
                           "thaws": thaws,
                           "remaining": {}, "limit": {}, "pct": {}, "readings": {}}
    for kind in CATS:
        info = _finish(buckets[kind])
        for field in ("remaining", "limit", "pct", "readings"):
            out[field][kind] = info[field]
    # 全池总量：**有窗口数据时按窗口算**（账号行的单窗口读数是偏小的）。
    # 没有窗口数据时才退回摘要 —— 摘要的 usedTokens/limitTokens 也是"每个账号只算
    # 最新那个窗口"，口径和账号行一样偏小，所以它只能当兜底。
    if summary and windows is None:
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
         "coolingUntil": up.get("coolingUntil"), "drainedUntil": up.get("drainedUntil"),
         "thaws": sorted(up.get("thaws") or [],
                         key=lambda x: (x.get("until") or 0.0, x.get("name") or "")),
         # 这个平台的账号是不是"全部模型都开着"（界面据此说"在售账号数 = 这个模型的可售账号数"）
         "allModelsOn": bool(up.get("allModelsOn", True)),
         # 每个平台、每一类各自的剩余积分（`—` = 那一类没有额度读数，不能当 0）
         "byCat": {kind: _finish(up["buckets"][kind]) for kind in CATS}}
        for up in by_up.values()
    ]
    return out


def empty(now: Optional[float] = None) -> Dict[str, Any]:
    """还没读到账号时的形状（界面照样能渲染，不会因为缺键报错）。"""
    return aggregate([], None, now)
