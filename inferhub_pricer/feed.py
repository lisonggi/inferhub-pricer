# -*- coding: utf-8 -*-
"""数据源：把平台的三份数据整理成决策需要的一份快照。

这里只做**读**，不做判断。三条读的节拍各不相同（撮合簿 3~4 秒真的会变、
我的报价 8 秒、成交 30 秒），所以拆成三个独立入口；`collect()` 是"全都要"
的一次性版本，给刷新 / 试算 / 手动跑一轮用。
"""
from __future__ import annotations

import math
import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

from .concurrent import gather
from .log import Log
from .sensing import f as _f, i as _i

SALES_WINDOW = 30 * 60            # 成交窗口：最近这么久内有成交才算"卖得掉"
LEDGER_KEEP = 4000
LEDGER_MAX_PAGES = 12             # 一轮最多翻几页（平台一页 100 行）
LEDGER_MIN_PAGES = 2


def ts(value) -> Optional[float]:
    """平台的时间字符串 -> epoch 秒（"2026-11-12 07:57:47.921469+00" / ISO 都吃）。"""
    if not value:
        return None
    text = str(value).strip().replace("Z", "+00:00")
    if text.endswith("+00"):
        text += ":00"
    try:
        from datetime import datetime
        return datetime.fromisoformat(text).timestamp()
    except (TypeError, ValueError):
        return None


@dataclass
class Snapshot:
    """一拍要用的全部事实。空 dict 表示那一路读失败（调用方自己降级）。"""

    cards: List[dict] = field(default_factory=list)
    pool: Dict[str, Any] = field(default_factory=dict)
    asks: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    market: Dict[str, Any] = field(default_factory=dict)
    sales: Dict[str, Any] = field(default_factory=dict)
    at: float = 0.0
    errors: Dict[str, Any] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return bool(self.cards)


def upstreams(cards: List[dict], pool: dict, cfg: dict,
              log: Optional[Log] = None) -> Dict[str, dict]:
    """我有账号的 upstream：prefix / 在架账号数 / 总账号数 / 额度。"""
    prefixes = {c["slug"]: c.get("prefix") for c in cards or []
                if isinstance(c, dict) and c.get("slug")}
    out: Dict[str, dict] = {}
    for u in (pool.get("upstreams") or []):
        slug = u.get("upstreamSlug")
        if not slug or not (u.get("total") or 0) > 0:
            continue
        out[slug] = {"prefix": prefixes.get(slug) or u.get("upstreamPrefix") or slug,
                     "my_live": u.get("routable"), "my_total": u.get("total"),
                     "quota": u.get("avgRemainingPct")}
    for slug in (cfg.get("upstreams") or []):
        if not isinstance(slug, str) or not slug or slug in out:
            continue
        meta = next((u for u in (pool.get("upstreams") or [])
                     if u.get("upstreamSlug") == slug), None) or {}
        out[slug] = {"prefix": prefixes.get(slug) or meta.get("upstreamPrefix") or slug,
                     "my_live": meta.get("routable"), "my_total": meta.get("total"),
                     "quota": meta.get("avgRemainingPct")}
    if not out and log is not None:
        log.warn("没有探测到任何 publisher upstream（/publisher/pool 为空或没配 upstreams）")
    return out


def read_asks(hub, slugs: List[str], workers: int = 1) -> Dict[str, dict]:
    """每个 upstream 读一次"我的报价"，并发。失败的 upstream 不出现在结果里。"""
    out: Dict[str, dict] = {}
    tabs = gather({s: (lambda s=s: hub.upstream_asks(s)) for s in slugs}, workers)
    for slug, tab in tabs.items():
        if isinstance(tab, Exception) or tab is None:
            continue
        out[slug] = tab
    return out


def read_sales(hub, state: dict, log: Optional[Log] = None,
               window: int = SALES_WINDOW) -> dict:
    """增量拉成交流水：每模型最后成交时间 + 累计笔数 + 窗口内笔数。

    `/publisher/providers/{id}/asks` 的累计请求数是账号生命周期值：卖过 ≠ 现在有额度。
    只有真实成交能证明"我现在真卖得掉"。平台一页 100 行（约 20 秒成交），
    所以按时间水位往前翻，翻到已知边界或上限为止。
    """
    from .store import Store

    log = log or Log(None, verbose=False)
    store = Store(state)
    ledger = store.ledger()
    by_model, counts = ledger.by_model, ledger.counts
    watermark, last_id0 = ledger.watermark, dict(ledger.last_id or {})
    consumed: set = set()

    def _seen(row) -> bool:
        rid = _i(row.get("id"))
        stamp = ts(row.get("created_at"))
        acct = str(row.get("_acct") or "")
        # id 是**各账号各自递增**的：多账号时必须按账号比（单账号时 acct="" 与老数据一致）
        last = int(last_id0.get(acct) or last_id0.get("") or 0)
        if rid is not None and last and rid <= last:
            return True
        return stamp is not None and stamp <= watermark

    def _duplicate(row) -> bool:
        rid = _i(row.get("id"))
        if rid is None:
            return False
        key = (str(row.get("_acct") or ""), rid)
        if key in consumed:
            return True
        consumed.add(key)
        return False

    fresh = 0
    new_by_model: Dict[str, int] = {}
    budget = LEDGER_MIN_PAGES
    pages = 0
    caught_up = False
    for page in range(1, LEDGER_MAX_PAGES + 1):
        if page > budget:
            break
        try:
            data = hub.ledger(page=page, page_size=100)
        except Exception as e:                # noqa: BLE001
            log.warn(f"拉取成交流水失败（第 {page} 页，成交统计降级）: {e}")
            break
        rows = data.get("rows") or []
        if not rows:
            caught_up = True
            break
        pages = page
        oldest = newest = None
        for row in rows:
            stamp = ts(row.get("created_at"))
            if stamp is None:
                continue
            oldest = stamp if oldest is None else min(oldest, stamp)
            newest = stamp if newest is None else max(newest, stamp)
            model = row.get("model")
            if not model or _seen(row) or _duplicate(row):
                continue
            amount = _f(row.get("amount_usdc"))
            if amount is not None and str(row.get("direction") or "credit") != "credit":
                amount = -amount
            ledger.add(stamp, model, amount=amount, row_id=row.get("id"),
                       acct=str(row.get("_acct") or ""))
            new_by_model[model] = new_by_model.get(model, 0) + 1
            fresh += 1
        if page == 1 and oldest is not None and newest is not None and newest > oldest:
            if not watermark:
                budget = LEDGER_MAX_PAGES
            else:
                gap = max(0.0, newest - watermark)
                need = int(math.ceil(gap / (newest - oldest))) + 1
                budget = max(LEDGER_MIN_PAGES, min(LEDGER_MAX_PAGES, need))
        if _seen(rows[-1]) or not data.get("hasMore"):
            caught_up = True
            break

    now = time.time()
    if fresh:
        ledger.trim(LEDGER_KEEP)
        store.put_ledger(ledger)
    if fresh and not caught_up:
        log.warn(f"成交流水本轮翻到第 {pages} 页仍未追上更早的成交"
                 f"（上限 {LEDGER_MAX_PAGES} 页）：更早那段不会重扫，笔数与收入会偏小")
    window_by_model = ledger.window(now, window)
    window_total = sum(window_by_model.values())
    if fresh:
        log.info(f"成交流水：新增 {fresh} 笔（{pages} 页，"
                 f"{'已追上' if caught_up else '未追上'}），"
                 f"最近 {window // 60} 分钟我共成交 {window_total} 笔")
    return {"by_model": by_model, "count_by_model": counts,
            "new_by_model": new_by_model, "amount_by_model": ledger.amounts,
            "income_since": ledger.since, "window_by_model": window_by_model,
            "window_sales": window_total, "farm": window_total,
            "window": float(window), "now": now}


def collect(hub, cfg: dict, state: dict, log: Optional[Log] = None, *,
            live: bool, workers: int = 1, want_market: bool = True) -> Snapshot:
    """所有读**一次并发打完**，再按 upstream 并发读我的报价。

    串行读 6 次就是 6 次往返（新建 TLS ~0.3s）；并发只等最慢的那条（实测 3.2s -> 0.9s）。
    """
    log = log or Log(None, verbose=False)
    got = gather({"catalog": hub.catalog, "pool": hub.pool,
                  "market": hub.market if want_market else None,
                  "sales": (lambda: read_sales(hub, state, log))},
                 workers)
    snap = Snapshot(at=time.time())
    cards = got.get("catalog")
    if isinstance(cards, Exception) or cards is None:
        snap.errors["catalog"] = got.get("catalog")
        return snap
    snap.cards = cards
    for name in ("pool", "market", "sales"):
        value = got.get(name)
        if isinstance(value, Exception) or value is None:
            snap.errors[name] = value
            value = {}
        setattr(snap, name, value)
    slugs = [s for s, m in upstreams(cards, snap.pool, cfg).items() if m.get("prefix")]
    snap.asks = read_asks(hub, slugs, workers)
    return snap
