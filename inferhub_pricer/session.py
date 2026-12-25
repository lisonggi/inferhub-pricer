# -*- coding: utf-8 -*-
"""实时定价：没有"轮"，一拍一拍地跑。

一拍做的事：

    /catalog 一读（3~4 秒一次，平台撮合簿就是这个节拍）
    /publisher/pool + 各 upstream 的 asks（每 N 拍一次）
    成交流水（30 秒一次 —— 它既是统计量来源，也是"成交"这个触发源）
    ↓
    对每个模型重算一次（同一份 Pricing.evaluate，与整轮完全一致）
    ↓
    有目标变化的才进写队列；写队列合并、并发、串行记账

为什么每拍全量重算而不是只算"变了的"：51 个模型的 decide 是纯计算（<15ms），
而漏判一次变化 = 该改没改。用复杂度换这点 CPU 不划算。
"""
from __future__ import annotations

import threading
import time
from typing import Callable, Dict, List, Optional

from . import feed
from .log import Log
from .pricing import (DECISION_FRESH_SECONDS, Context, Policy, Pricing, Tick,
                      card_index)
from .store import Store
from .writer import WriteQueue

CATALOG_POLL = 4.0          # 撮合簿节拍（平台 35~60 秒才变一次；4 秒足够，还能给额度留余量）
# 读预算（平台 100 次/分钟/账号，我们自留 90）：
#   catalog 20/min + 在售(pool) 10 + 我的报价(asks) ~13 + 成交流水 ~12 + 账号池 ~6
#   ≈ 61/min，剩下的留给改价和界面操作。
# 2026-12-07 线上血的教训：pool 每拍读（+10/min）就把总量顶到 ~99/min，
# 平台开始回 429，传输层按 Retry-After 睡 30~43 秒 —— 数据旧 16~20 秒、
# 改价也被拖慢，用户看到的就是"实时性全没了"。宁可 6 秒读一次在售。
POOL_EVERY = 10.0            # 在售数（/publisher/pool）多久读一次（秒）
ASK_EVERY = 15.0             # 我的报价 + 余额多久读一次（秒；每条 upstream 一次请求）
MARKET_EVERY = 10           # /market 只用于展示"最近成交价"，30 秒一次足够
LEDGER_EVERY = 120.0        # 成交流水：统计量 + "成交"触发源（一页 100 行，翻页很贵）
PRUNE_EVERY = 300.0         # 过期记录清理
RECHECK_EVERY = 600.0       # 账号重探的检查间隔（真正是否重探由 recheck_minutes 决定）
# 账号池多旧就不能再用来决策：`routable` 是"扣自己"的唯一依据，用一份过期的
# （比如 42 而实际是 199）会把 157 个自己的号留在簿里 -> 主力档变成我自己。
POOL_FRESH_SECONDS = 180.0
# 账号级核对（逐在售账号读每个模型的 pctOff）：只在"扣掉的我比在售数少"时触发；
# 同一份 3 分钟内不重复查（在售号最多 20 个时也就是 ~7 次/分钟，给 100/分钟留足余量），
# 5 分钟后过期（账号/模型配额一直在变）。
CALIBRATE_EVERY = 180.0
CALIBRATE_TTL = 300.0

# 实时模式的策略：写去重（目标与上次写成功的价相同就不发）、统计量只在新成交时更新、
# 日志只记变化、同类告警 10 分钟一条。
#
# **这里没有"写后等 N 秒"的窗口**，也没有每模型冷却：两次改价的间隔只由"要不要改"
# 和平台限速决定（目标与上次写成功的价相同就不发，跟时间无关）。平台本身没有每模型
# 改价冷却 —— PUT 只校验 0.1 步进和 50~99.9 区间。
REALTIME = Policy(dedupe_writes=True, estimate_always=False,
                  log_unchanged=False, notify_dedupe_seconds=600.0)


class PricingSession:
    """一拍一拍地定价。线程安全：`tick()` 由单个线程串行调用。"""

    def __init__(self, hub, cfg: dict, state: dict, log: Optional[Log] = None,
                 on_rows: Optional[Callable[[List[dict]], None]] = None,
                 clock: Callable[[], float] = time.time, lock=None):
        self.hub = hub
        self.cfg = cfg
        self.state = state
        self.log = log or Log(None, verbose=False)
        self.on_rows = on_rows
        self.clock = clock
        self.lock = lock                  # 与「手动跑一轮」互斥：同一份 state 只有一个写者
        self.pricing = Pricing(hub, cfg, state, self.log)
        self.writes = WriteQueue(hub, cfg, self.log, clock=self.clock)
        self.policy = REALTIME

        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._asks: Dict[str, dict] = {}
        self._cards: list = []
        self._sales: dict = {}
        self._pool: dict = {}
        self._market: dict = {}
        self._cards_at = 0.0
        self._asks_at: Dict[str, float] = {}          # 每个 upstream 各自的新鲜度
        self._pool_at = 0.0
        self._sales_at = 0.0
        self._market_at = 0.0
        self._tick = Tick()
        self._last_prune = 0.0
        self._last_recheck = 0.0
        self._rechecking = False
        self._n = 0
        # 账号级核对：model_key -> {pctOff: 我的在售账号数}（见 feed.read_my_tiers）
        self._my_tiers: Dict[str, Dict[float, int]] = {}
        self._my_tiers_at = 0.0
        self._calibrate_due = False
        self.on_save: Optional[Callable[[], None]] = None
        self.on_mine: Optional[Callable[[dict, dict], None]] = None
        # 账号池（= 在售数）每拍都读，直接递给界面 —— 别让状态条的「在售」比行上的慢 6 秒
        self.on_pool: Optional[Callable[[dict], None]] = None
        self.stats = {"ticks": 0, "evaluated": 0, "writes": 0, "errors": 0,
                      "lastTickAt": None, "lastTickMs": None, "latencyMs": None}

    # -- 生命周期 ----------------------------------------------------------
    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="pricing-session",
                                        daemon=True)
        self._thread.start()

    def stop(self, timeout: float = 5.0) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=timeout)
            self._thread = None

    @property
    def running(self) -> bool:
        return bool(self._thread and self._thread.is_alive())

    def _loop(self) -> None:
        while not self._stop.is_set():
            t0 = self.clock()
            try:
                if self.lock is not None:
                    with self.lock:
                        self.tick()
                else:
                    self.tick()
                self.stats["errors"] = 0
            except Exception as e:            # noqa: BLE001
                self.stats["errors"] += 1
                self.log.warn(f"实时定价这一拍失败（继续）：{type(e).__name__}: {e}")
            self.stats["lastTickMs"] = round((self.clock() - t0) * 1000.0, 1)
            self._stop.wait(CATALOG_POLL)

    # -- 一拍 --------------------------------------------------------------
    def tick(self) -> dict:
        self._n += 1
        limiter = getattr(self.hub, "limiter", None)
        if limiter is not None and limiter.blocked_for() > 0.5:
            # 平台刚回 429、整条管道在退避：**这一拍直接跳过**，不要卡在 gather 里
            # 等 20~40 秒（那样整页数据都停在旧值，看起来就是"实时性没了"）。
            # 3 秒后再来；行情最多旧 60 秒，决策门槛会兜住。
            return {"ok": False, "reason": "rate_backoff"}
        self._read_phase(max(1, int(getattr(self.hub, "read_workers", 1) or 1)))
        if not self._cards:
            return {"ok": False, "reason": "no_catalog"}

        now = self._cards_at or self.clock()
        if now - self._pool_at > POOL_FRESH_SECONDS:
            # 在架账号数是"扣自己"的唯一依据：用一份过期的池子会把我的号当成对手
            # （2026-11-30 线上：池子停在 42，实际 199 —— 主力档就成了我自己的价）。
            if now - self._pool_at > POOL_FRESH_SECONDS * 2:
                self.log.warn(f"账号池已经 {int(now - self._pool_at)}s 没读到了，这一拍不决策")
            return {"ok": False, "reason": "stale_pool"}
        if not self._asks:
            return {"ok": False, "reason": "stale_asks"}
        fresh = [s for s in self._asks
                 if now - float(self._asks_at.get(s) or 0.0) <= DECISION_FRESH_SECONDS]
        if not fresh:
            # 所有平台的报价都过期了：这时候算出来的"我的价"是假的
            self.log.warn("我的报价超过 60 秒没刷新到，这一拍不决策")
            return {"ok": False, "reason": "stale_asks"}

        store = Store(self.state)
        ups = feed.upstreams(self._cards, self._pool, self.cfg)
        if self._calibrate_due:
            self._calibrate_due = False
            self._maybe_calibrate(ups, now)
        # 换档位 = 一条新指令：解锁**变了的那个平台**的手动价。
        # 演练模式下也要对齐：否则你在演练里换的档位被记成"没处理"，等切到实盘
        # 第一拍才一起补上 —— 那一刻会把你这期间手动锁定的价全解掉，看起来就是
        # "价格锁定莫名其妙失效"。
        from . import strategy as strategy_mod
        seen0 = store.strategy_seen()
        strategy_mod.adopt(store, self.cfg, ups, self.log)
        if store.strategy_seen() != seen0:
            self._save()                     # 换了档位要立刻落盘，别等下一次改价
        by_uuid, by_upid = card_index(self._cards)
        tick = Tick(seen=self._tick.seen, changed_at=self._tick.changed_at,
                    notified=self._tick.notified, seq=self._tick.seq)

        rows: List[dict] = []
        for slug in sorted(ups):
            meta = ups[slug]
            tab = self._asks.get(slug)
            if not meta.get("prefix") or tab is None:
                continue
            # 每个 upstream 的报价要**各自**新鲜：读失败的 upstream 会沿用上一份，
            # 一个公共的"最后成功时间"会被另一个 upstream 的成功刷掉（2026-11-30 线上：
            # cbcn 读到的是几十分钟前的价与簿，codebuddy/ocg 正常，于是两个"世界"打架）。
            age = now - float(self._asks_at.get(slug) or 0.0)
            if age > DECISION_FRESH_SECONDS:
                if self._n % 20 == 1:
                    self.log.warn(f"[{slug}] 我的报价已经 {int(age)}s 没读到了，这个平台先不决策")
                continue
            ctx = Context(slug=slug, prefix=meta["prefix"], by_uuid=by_uuid,
                          by_upid=by_upid, market=self._market, my_live=meta.get("my_live"),
                          my_total=meta.get("my_total"), store=store, sales=self._sales,
                          live=self._live(), now=now,
                          tick=tick, policy=self.policy,
                          my_tiers=self.calibrated_tiers())
            for row in (tab.get("asks") or []):
                result = self.pricing.evaluate(row, ctx)
                if result is not None:
                    rows.append(result.row())
        if tick.calibrate:
            self._calibrate_due = True

        ledger_fresh = self.clock() - self._sales_at < 1.0
        written = self.writes.apply(tick.pending, store)
        verify = self.writes.verify(written, store)
        end = self.clock()
        self._tick = tick
        n_written = len({u for m in written.values() for u in m})
        self.stats.update(ticks=self.stats["ticks"] + 1, evaluated=tick.examined,
                          writes=n_written, lastTickAt=end,
                          latencyMs=self._latency(tick, end))
        if written or ledger_fresh:
            self._save()
        self._housekeeping(store)
        if self.on_rows is not None and rows:
            self.on_rows(rows)
        return {"ok": True, "rows": len(rows), "written": written, "verify": verify,
                "latency_ms": self.stats["latencyMs"]}

    # -- 账号级核对 ----------------------------------------------------------
    def calibrated_tiers(self) -> Dict[str, Dict[float, int]]:
        """还在有效期内的账号级核对（过期就当作没有，下一拍按需重查）。"""
        if not self._my_tiers:
            return {}
        if self.clock() - self._my_tiers_at > CALIBRATE_TTL:
            return {}
        return self._my_tiers

    def _maybe_calibrate(self, ups: dict, now: float) -> None:
        """某模型"扣掉的我比在售数少" -> 查一次在售账号 × 每个模型的 pctOff。

        只在在售号不多时做（见 `feed.PROVIDER_CALIBRATE_MAX`），并且 3 分钟最多一次；
        失败不影响这一拍（沿用旧核对 / 观察到的有效块）。
        """
        if self._my_tiers_at and now - self._my_tiers_at < CALIBRATE_EVERY:
            return
        active = 0
        for meta in ups.values():
            try:
                active += int(meta.get("my_live") or 0)
            except (TypeError, ValueError):
                pass
        if active <= 0 or active > feed.PROVIDER_CALIBRATE_MAX:
            return
        self._my_tiers_at = now
        try:
            tiers = feed.read_my_tiers(self.hub, self._cards, self._pool, self.cfg,
                                       now=now, workers=2, log=self.log)
        except Exception as e:                # noqa: BLE001
            self.log.warn(f"账号级核对失败（不影响定价）: {type(e).__name__}: {e}")
            return
        if tiers and tiers != self._my_tiers:
            self._my_tiers = tiers
            self.log.info(f"账号级核对：{len(tiers)} 个模型，"
                          f"在售 {active} 个号（逐账号 pctOff）")
        elif tiers:
            self._my_tiers = tiers

    # -- 读 ----------------------------------------------------------------
    def _read_phase(self, workers: int) -> None:
        """一拍的所有读**一次并发打完**。

        撮合簿 / 账号池 / 行情 / 成交流水彼此不依赖，串行就是白等四次往返
        （实测一拍 1.4s，其中 1s 是排队等握手）。只有"我的报价"要等账号池
        回来才知道有哪些 upstream，所以它是第二段。
        """
        # 并发读别超过 2 条：4 条同时打出去时，平台会按"突发"一起回 429
        # （2026-12-07 线上 catalog 和 pool 同一秒双双 429，各睡 20~30 秒）。
        workers = max(1, min(2, int(workers or 1)))
        limiter = getattr(self.hub, "limiter", None)
        tight = limiter is not None and limiter.remaining() < 8
        ages = list(self._asks_at.values())
        mine_due = (not self._asks or not ages
                    or (not tight and min(ages) <= self.clock() - ASK_EVERY))
        pool_due = (not self._pool
                    or (not tight and self.clock() - self._pool_at >= POOL_EVERY))
        market_due = not tight and (self._market_at <= 0 or self._n % MARKET_EVERY == 1)
        ledger_due = not tight and (self._n == 1 or self.clock() - self._sales_at >= LEDGER_EVERY)

        tasks = {"catalog": self.hub.catalog}
        if pool_due:
            # 在售数（= 扣自己用的 k）比撮合簿慢一点没关系，但**不能每拍读**：
            # 那是 20 次/分钟，正好把 100 的额度顶满，换来 30 秒的 429 退避。
            tasks["pool"] = self.hub.pool
        if market_due:
            tasks["market"] = self.hub.market
        if ledger_due:
            tasks["sales"] = lambda: feed.read_sales(self.hub, self.state, self.log)
        got = feed.gather(tasks, workers)

        cards = got.get("catalog")
        if isinstance(cards, Exception) or not cards:
            self.log.warn(f"读撮合簿失败（沿用上一拍）: {cards}")
        else:
            self._cards = cards
            self._cards_at = self.clock()

        if "pool" in got:
            pool = got.get("pool")
            if isinstance(pool, Exception) or pool is None:
                self.log.warn(f"读账号池失败（沿用上一份）: {pool}")
            else:
                self._pool = pool or {}
                self._pool_at = self.clock()
                if self.on_pool is not None:
                    self.on_pool(self._pool)

        if "market" in got:
            market = got.get("market")
            if isinstance(market, Exception) or market is None:
                self.log.warn(f"读行情快照失败（只影响展示）: {market}")
            else:
                self._market = market or {}
                self._market_at = self.clock()

        if "sales" in got:
            sales = got.get("sales")
            if isinstance(sales, Exception) or sales is None:
                self.log.warn(f"读成交流水失败（沿用上一份）: {sales}")
            else:
                self._sales = sales
            self._sales_at = self.clock()

        if not mine_due:
            return
        ups = feed.upstreams(self._cards, self._pool, self.cfg)
        slugs = [s for s, m in ups.items() if m.get("prefix")]
        if not slugs:
            return
        tabs = feed.read_asks(self.hub, slugs, workers)
        for slug, tab in tabs.items():
            self._asks[slug] = tab
            self._asks_at[slug] = self.clock()
        if tabs:
            if self.on_mine is not None:
                self.on_mine(self._pool, tabs)

    # -- 杂务 --------------------------------------------------------------
    def _housekeeping(self, store: Store) -> None:
        now = self.clock()
        if now - self._last_prune >= PRUNE_EVERY:
            self._last_prune = now
            dropped = store.prune(now)
            if dropped:
                self.log.info(f"清掉 {dropped} 条过期的跨轮记录（过期手动锁 / 老版本残留）")
                self._save()
        if (now - self._last_recheck >= RECHECK_EVERY and self._live()
                and not self._rechecking):
            # 账号重探是**真实上游探测**（一批 6 个、最多 5 批），实测能把一拍拖到 7 秒。
            # 它跟定价无关，放到后台线程，绝不占拍的预算。
            self._last_recheck = now
            self._rechecking = True
            threading.Thread(target=self._recheck_bg, args=(store,),
                             name="pricing-recheck", daemon=True).start()

    def _recheck_bg(self, store: Store) -> None:
        try:
            self._recheck(store)
        except Exception as e:                # noqa: BLE001
            self.log.warn(f"账号重探失败（不影响定价）: {type(e).__name__}: {e}")
        finally:
            self._rechecking = False

    def _recheck(self, store: Store) -> None:
        """账号 token/额度更新后平台不会自己重探；不重探的话新额度永远不生效。"""
        minutes = float(self.cfg.get("recheck_minutes") or 0)
        if minutes <= 0:
            return
        last = store.recheck_last()
        if last is not None and not last.due(self.clock(), minutes):
            return
        from .engine import Engine
        Engine(self.hub, self.cfg, self.state, self.log).recheck_accounts()

    def _save(self) -> None:
        save = getattr(self, "on_save", None)
        if callable(save):
            try:
                save()
            except Exception as e:            # noqa: BLE001
                self.log.warn(f"保存状态失败: {e}")

    def _live(self) -> bool:
        return not bool(self.cfg.get("dry_run", True))

    # -- 观测 --------------------------------------------------------------
    def _latency(self, tick: Tick, end: float) -> Optional[float]:
        """决策输入变化 -> 这一拍写完的毫秒数（AC1）。"""
        if not tick.pending:
            return None
        vals = [max(0.0, end - tick.changed_at.get(i.model_key, end)) * 1000.0
                for i in tick.pending]
        return round(max(vals), 1)

    def snapshot(self) -> dict:
        ages = [self.clock() - t for t in self._asks_at.values() if t]
        return {"running": self.running,
                "policy": {"estimateOnSaleOnly": not REALTIME.estimate_always,
                           "logOnChangeOnly": not REALTIME.log_unchanged},
                "stats": dict(self.stats),
                "catalogAt": self._cards_at or None,
                "mineAt": max(self._asks_at.values()) if self._asks_at else None,
                "ages": {"catalog": round(self.clock() - self._cards_at, 1)
                         if self._cards_at else None,
                         "asks": round(max(ages), 1) if ages else None,
                         "pool": round(self.clock() - self._pool_at, 1)
                         if self._pool_at else None,
                         "sales": round(self.clock() - self._sales_at, 1)
                         if self._sales_at else None}}
