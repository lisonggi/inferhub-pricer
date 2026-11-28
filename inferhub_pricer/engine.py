# -*- coding: utf-8 -*-
"""整轮：采集 -> 决策 -> 下发 -> 回读。

这个模块只做**编排**：真正判断在 `pricing.py`，真正下发在 `writer.py`，
真正读在 `feed.py`。保留 `Engine.run()` 是因为「刷新 / 试算 / 手动跑一轮」
需要一个一次性入口；周期性行为已经搬到 `session.py`（`realtime_repricing` 打开时生效）。
"""
from __future__ import annotations

import copy
import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

from . import feed, income
from .control import Reason
from .feed import (LEDGER_KEEP, LEDGER_MAX_PAGES, LEDGER_MIN_PAGES, SALES_WINDOW)
from .log import Log
from .pricing import (DECISION_FRESH_SECONDS, Context, ModelResult, Policy, Pricing,
                      Tick, card_index, market_snapshot)
from .sensing import f as _f
from .store import RecheckRecord, Store
from .writer import WriteQueue

INCOME_MIN_SPAN = income.MIN_SPAN
_gather = feed.gather
_ts = feed.ts


@dataclass
class CycleReport:
    rows: List[ModelResult] = field(default_factory=list)
    examined: int = 0
    changed: int = 0
    calls: int = 0
    reads: int = 0
    writes: int = 0
    duration: float = 0.0
    dry_run: bool = True
    sales_window: int = 0
    income_usd: Optional[float] = None
    income_total: Optional[float] = None
    income_second: Optional[float] = None
    income_span: float = 0.0
    income_at: Optional[float] = None
    income_mark: Dict[str, Any] = field(default_factory=dict)
    verify: Dict[str, Any] = field(default_factory=dict)
    upstreams: List[str] = field(default_factory=list)

    def summary(self) -> dict:
        rows = self.rows
        return {
            "examined": self.examined,
            "changed": self.changed,
            "calls": self.calls,
            "reads": self.reads,
            "writes": self.writes,
            "duration": round(self.duration, 2),
            "would_change": sum(1 for r in rows if r.action == "set"),
            "holds": sum(1 for r in rows if r.action == "hold"),
            "skips": sum(1 for r in rows if r.action == "skip"),
            "dump_alerts": sum(1 for r in rows if r.reason == Reason.HOLD_SUSPICIOUS_FLOOR.value),
            "verified": self.verify.get("ok", 0),
            "mismatch": len(self.verify.get("mismatch") or []),
            "salesWindow": self.sales_window,
            "incomeUsd": round(self.income_usd, 6) if self.income_usd is not None else None,
            "incomeTotal": (round(self.income_total, 6)
                            if self.income_total is not None else None),
            "incomePerSecond": (self.income_second
                                if self.income_second is not None else None),
            "incomeSpan": round(self.income_span, 1),
            "incomeAt": self.income_at,
        }


class Engine:
    """一次性跑完一拍：采集 -> 决策 -> 下发 -> 回读。无状态（state 由调用方持有）。"""

    def __init__(self, hub, cfg: dict, state: Optional[dict] = None,
                 log: Optional[Log] = None, on_progress=None,
                 income_mark: Optional[dict] = None):
        self.hub = hub
        self.cfg = cfg
        self.state = state if state is not None else {}
        self.log = log or Log(None, verbose=False)
        self.income_mark = dict(income_mark if income_mark is not None
                                else Store(self.state).income_mark())
        self.on_progress = on_progress
        self.pricing = Pricing(hub, cfg, self.state, self.log)
        self.writes = WriteQueue(hub, cfg, self.log)

    # -- 收入速率 ----------------------------------------------------------
    def _income_delta(self, store: Store, pool: dict, sales: dict,
                      live: bool, report: CycleReport) -> None:
        now = time.time()
        balance = _f((pool.get("balances") or {}).get("publisherEarningsUsdc"))
        if balance is not None:
            total, source = float(balance), "balance"
        else:
            amounts = sales.get("amount_by_model") or {}
            total = round(sum(float(v or 0.0) for v in amounts.values()), 6)
            source = "ledger"
        out = income.advance(self.income_mark, total, now, source=source)
        report.income_total = out.get("total")
        report.income_usd = out.get("delta")
        report.income_second = out.get("perSecond")
        report.income_span = float(out.get("span") or 0.0)
        report.income_at = out.get("at")
        self.income_mark = dict(out)
        report.income_mark = dict(out)

    # -- 换档位 = 一条新指令：解锁旧档位留下的手动价 ------------------------
    def _adopt_strategy(self, store: Store) -> None:
        from . import control
        mode = control.strategy_of(self.cfg)
        rev = store.strategy_rev()
        seen = store.strategy_seen()
        label = control.STRATEGY_LABEL.get(mode, mode)
        if seen is not None and int(seen.get("rev") or 0) == rev \
                and str(seen.get("value") or "") == mode:
            return
        locks = store.drop_all_manual()
        store.put_strategy_seen(rev, mode)
        if seen is None and not locks:
            self.log.info(f"卖法「{label}」：第一次识别，没有需要解锁的手动价")
            return
        verb = "卖法切到" if seen is not None else "首次识别卖法"
        self.log.info(f"{verb}「{label}」"
                      f"{f'：解锁 {locks} 个手动价' if locks else '：没有手动价要解锁'}，"
                      f"这一拍按新档位重新对齐")

    # -- 主流程 ------------------------------------------------------------
    def run(self, live: bool = False) -> CycleReport:
        t0 = time.time()
        if not live:
            # 演练 / 刷新 = 零副作用：连跨轮记忆都不许动（否则一次「刷新」就悄悄改了
            # 改价记录 / 手动锁 / 成交流水）。
            self.state = copy.deepcopy(self.state)
            self.pricing.state = self.state
            self.writes = WriteQueue(self.hub, self.cfg, self.log)
        store = Store(self.state)
        calls0 = self.hub.calls
        self._adopt_strategy(store)

        round_no = store.bump_round()
        market = store.market_cache()
        want_market = bool(round_no % 3 == 1 or not market)
        snap = feed.collect(self.hub, self.cfg, self.state, self.log, live=live,
                            workers=self._read_workers(), want_market=want_market)
        if not snap.ok:
            self.log.err(f"拉取 /catalog 失败: {snap.errors.get('catalog')}")
            return CycleReport(duration=time.time() - t0, dry_run=not live,
                               calls=self.hub.calls - calls0)
        if snap.errors.get("market"):
            self.log.warn(f"拉取 /market 失败（继续，只用目录卡里的挂单）: "
                          f"{snap.errors['market']}")
        if want_market and snap.market:
            store.put_market_cache(snap.market)
        market = snap.market or market
        if snap.errors.get("pool"):
            self.log.warn(f"拉取 /publisher/pool 失败（继续，只是少了能接单账号数）: "
                          f"{snap.errors['pool']}")
        if snap.errors.get("sales"):
            self.log.warn(f"成交流水读取失败（成交统计降级）: {snap.errors['sales']}")

        pool = snap.pool
        if live and self.recheck_due():
            res = self.recheck_accounts()
            if res.get("batches"):
                try:
                    pool = self.hub.pool()
                except Exception:            # noqa: BLE001
                    pass

        ups = feed.upstreams(snap.cards, pool, self.cfg, self.log)
        if not ups:
            return CycleReport(duration=time.time() - t0, dry_run=not live,
                               calls=self.hub.calls - calls0)
        reads = self.hub.calls - calls0
        by_uuid, by_upid = card_index(snap.cards)
        report = CycleReport(dry_run=not live, upstreams=sorted(ups),
                             sales_window=int(snap.sales.get("window_sales") or 0))
        self._income_delta(store, pool, snap.sales, live, report)
        cooldown = float(self.cfg.get("cooldown_seconds_per_model") or 0)
        tick = Tick()
        policy = Policy()

        for slug, meta in ups.items():
            prefix = meta.get("prefix")
            if not prefix:
                self.log.warn(f"upstream {slug} 缺少 prefix，跳过")
                continue
            tab = snap.asks.get(slug)
            if tab is None:
                self.log.err(f"[{slug}] 读取报价失败")
                continue
            rows = tab.get("asks") or []
            if not rows and (tab.get("providerCount") or 0) == 0:
                self.log.info(f"[{slug}] 该 upstream 下没有我的报价，跳过")
                continue
            self.log.info(f"[{slug}] 模型 {len(rows)} 行"
                          + (f"，额度剩余 {float(meta['quota']):.1f}%"
                             if meta.get("quota") is not None else ""))
            ctx = Context(slug=slug, prefix=prefix, by_uuid=by_uuid, by_upid=by_upid,
                          market=market, my_live=meta.get("my_live"),
                          my_total=meta.get("my_total"), store=store, sales=snap.sales,
                          cooldown=cooldown, live=live, now=time.time(),
                          tick=tick, policy=policy)
            for row in rows:
                result = self.pricing.evaluate(row, ctx)
                if result is not None:
                    report.rows.append(result)
                    self._progress(report)

        written = self.writes.apply(tick.pending, store)
        if written:
            self._progress(report)
        dropped = store.prune(time.time())
        if dropped:
            self.log.info(f"清掉 {dropped} 条过期的跨轮记录（过期手动锁 / 老版本残留）")
        report.verify = self.writes.verify(written, store)
        report.examined = tick.examined
        report.changed = sum(1 for r in report.rows if r.written)
        report.calls = self.hub.calls - calls0
        report.duration = time.time() - t0
        report.writes = len({u for models in written.values() for u in models})
        report.reads = report.calls - report.writes
        self.log.info(f"本轮完成: 检查 {report.examined} 个模型, 改价 {report.changed} 个, "
                      f"API 调用 {report.calls} 次（读 {report.reads} + 写 {report.writes}）, "
                      f"耗时 {report.duration:.1f}s"
                      f"{'（dry-run）' if not live else ''}")
        return report

    def _progress(self, report: "CycleReport") -> None:
        if not self.on_progress:
            return
        try:
            self.on_progress([r.row() for r in report.rows], report)
        except Exception:                    # noqa: BLE001
            pass

    def _read_workers(self) -> int:
        return max(1, int(getattr(self.hub, "read_workers", 1) or 1))

    def _refresh_sales(self) -> dict:
        """成交扫描的单一实现在 feed.read_sales；这里只转出去给旧调用点。"""
        return feed.read_sales(self.hub, self.state, self.log)

    # -- 让平台重新检查账号 ------------------------------------------------
    def recheck_accounts(self, slug: Optional[str] = None, target: str = "recoverable",
                         limit: int = 6, max_batches: int = 5) -> dict:
        slug = slug or self._pick_upstream()
        out: Dict[str, Any] = {"ok": False, "slug": slug, "target": target,
                               "batches": 0, "probed": 0, "recovered": 0}
        if not slug:
            out["error"] = "没有找到我有账号的 upstream"
            return out
        after = None
        for _ in range(max(1, int(max_batches))):
            try:
                data = self.hub.recheck_bulk(slug, target=target, limit=limit, after_id=after)
            except Exception as e:            # noqa: BLE001
                out["error"] = f"{type(e).__name__}: {e}"
                self.log.warn(f"重新检查账号失败（{slug}，{out['batches']} 批后）: {e}")
                break
            out["batches"] += 1
            out["probed"] += int(data.get("checked") or 0)
            out["recovered"] += int(data.get("recovered") or 0)
            out["last"] = data
            after = data.get("nextCursor")
            if not after or not data.get("more"):
                break
        out["ok"] = not out.get("error")
        if out["batches"]:
            store = Store(self.state)
            prev = store.recheck(slug) or RecheckRecord(slug)
            store.put_recheck(prev.next(recovered=out["recovered"], probed=out["probed"],
                                        ts=time.time(), target=target))
            self.log.info(f"已让平台重新检查账号（{slug}：{out['probed']} 个 / "
                          f"{out['batches']} 批，恢复 {out['recovered']}）")
        return out

    def recheck_due(self) -> bool:
        minutes = float(self.cfg.get("recheck_minutes") or 0)
        if minutes <= 0:
            return False
        last = Store(self.state).recheck_last()
        if last is None:
            return True
        return last.due(time.time(), minutes)

    def _pick_upstream(self) -> Optional[str]:
        for slug in (self.cfg.get("upstreams") or []):
            if isinstance(slug, str) and slug:
                return slug
        try:
            pool = self.hub.pool()
        except Exception:                    # noqa: BLE001
            return None
        best = None
        for u in (pool.get("upstreams") or []):
            slug = u.get("upstreamSlug")
            if slug and (u.get("total") or 0) > 0:
                if best is None or (u.get("total") or 0) > (best[1] or 0):
                    best = (slug, u.get("total"))
        return best[0] if best else None

    # -- 兼容旧调用点（webapp / 测试直接调这些静态方法）------------------
    _card_index = staticmethod(card_index)
    _market_snapshot = staticmethod(market_snapshot)

    def upstreams(self, cards: List[dict], pool: dict) -> Dict[str, dict]:
        return feed.upstreams(cards, pool, self.cfg, self.log)


__all__ = ["Engine", "CycleReport", "ModelResult", "DECISION_FRESH_SECONDS", "_gather",
           "SALES_WINDOW", "LEDGER_MAX_PAGES", "LEDGER_MIN_PAGES", "LEDGER_KEEP",
           "INCOME_MIN_SPAN", "Policy", "Tick", "Context", "feed"]
