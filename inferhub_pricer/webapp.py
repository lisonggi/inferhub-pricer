#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""InferHub 自动调价 —— Web 控制台后端。

纯标准库 HTTP 服务（http.server），复用 ih 包的采集 / 决策 / 下发逻辑，
给 web/ 下的 React 前端提供 JSON API + SSE 实时日志。

    python -m inferhub_pricer.webapp           # http://127.0.0.1:8787
    python -m inferhub_pricer.webapp --port 9000 --open
    python -m inferhub_pricer.webapp --demo    # 假市场数据（不碰真实账号）
    python -m inferhub_pricer.webapp --host 0.0.0.0   # 自动生成访问 token（打印带 ?token= 的 URL）

设计要点
  · 跑一轮是**异步任务**（一轮可能 10~40 秒），前端轮询 /api/job，不会请求超时
  · 公开行情用 stale-while-revalidate 缓存，永不阻塞接口
  · config.json / state.json 原子写
  · 非本机绑定时强制 token 鉴权（否则同网段任何人都能改你的价）
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import secrets
import threading
import time
import traceback
import urllib.parse
import webbrowser
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Optional

from .__about__ import __version__ as VERSION
from .api import PUBLIC_CATALOG_URL, ApiError, Hub, get_public_json, is_not_served
from . import accounts as accounts_mod
from . import income as income_mod
from . import analysis as analysis_mod
from . import timeline as timeline_mod
from . import bounds as bounds_mod
from . import control, ladder, market as market_mod, rowview, sensing
from .store import MANUAL_LOCK_SECONDS, ManualRecord, ModelRecord, Store
from . import pause as pause_mod
from . import pool as pool_mod
from .engine import Engine
from .fsutil import atomic_write_json, read_json
from .log import Log
from . import ai as ai_mod
from .params import (effective_max_pct, effective_min_pct, strategy_by_upstream,
                     SPECS, fill_defaults, prune, resolve, schema, validate_patch)
from .price import PCT_MAX, PCT_MIN, TICK_PP, fmt, pct_of
from .transport import RateLimiter

PACKAGE_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = PACKAGE_DIR.parent          # 从源码运行时 = 仓库根目录
# 配置 / 状态 / 日志放哪：默认当前工作目录，可用环境变量覆盖（Docker / 服务端部署）
PAUSE_PROBE = 20              # 停售期间多久探一次市场（秒）：1~5 分钟的停售要靠它及时恢复
ACCOUNTS_TTL = 300.0          # 账号池（providers 页 + 额度窗口，十几条请求）多久重读一次
JOB_AI_BUDGET_SECONDS = 300   # 「立即决策」最多等大模型这么久（全部 51 个模型要分批问）

DATA_DIR = Path(os.environ.get("INFERHUB_DATA_DIR") or Path.cwd())


def _resolve_web_dist() -> Path:
    """前端产物目录：显式指定 > 仓库 web/dist > 随包发布的 web_dist。"""
    env = os.environ.get("INFERHUB_WEB_DIST")
    if env:
        return Path(env)
    for candidate in (PROJECT_ROOT / "web" / "dist", PACKAGE_DIR / "web_dist"):
        if candidate.is_dir():
            return candidate
    return PROJECT_ROOT / "web" / "dist"


WEB_DIST = _resolve_web_dist()
PUBLIC_TTL = 30.0             # 公开行情缓存（秒）：平台快照本身就是 30 秒一帧，别再多存 90 秒
PUBLIC_RETRY = 15.0           # 拉取失败后的重试间隔
# 两份数据的节拍完全不同，所以分开刷（实测：挂单 ~4 秒一变，行情 8~62 秒一变）。
# 挂单是"页面看起来实不实时"的关键，能压多快压多快；行情慢一半都没关系。
# 实时只做"挂单与决策"：决策用的对手簿在 /catalog 的 pricePointsIn（[价, 家数]）。
# 全市场那个公开接口（/v1/models）只服务"全市场"页，那页手动刷新就够，不值得后台常轮询。
DESK_POLL = 3.0               # 撮合簿（/catalog）多久看一次
MINE_EVERY = 2                # 每 N 个 tick 顺带刷一次余额 + 我的报价（3s × 2 = 6s）
PUBLIC_TIMEOUT = 45.0         # 公开接口超时（/v1/models 实测最慢 25s+）


def mask_key(key: str | None) -> str:
    if not key:
        return ""
    if len(key) <= 12:
        return key[:3] + "****"
    return f"{key[:10]}****{key[-4:]}"


# ---------------------------------------------------------------------------
# 公开行情（不需要 API key）
# ---------------------------------------------------------------------------
class PublicMarket:
    """/api/market（最低/最高挂单 + 最近成交） + /v1/models（每个卖家的全部挂单价）。

    两份合起来就能算出完整竞价阶梯：最低价、最低价上的卖家数、总卖家数、次低、价差、是否疑似砸价。
    策略：stale-while-revalidate —— 有数据立刻返回，过期就在后台刷新，永不阻塞请求。
    """

    def __init__(self, mine=None, live=None, on_update=None) -> None:
        self.lock = threading.Lock()
        self.rows: list[dict] = []
        self.ts = 0.0
        self.error = ""
        self._refreshing = False
        self._last_try = 0.0
        self._attempts = 0
        self._last_rates: dict[str, float] = {}
        self._parts: dict = {}    # 最近一次成功拉到的 {"levels": /v1/models, "rates": /market}
        self._market_ts = None    # 平台那一帧 /market 自己的时间戳（给界面/排障看）
        self._on_update = on_update   # 内容真的变了才通知（推给浏览器）
        self.mine = mine          # () -> {模型: 我的 pctOff}，用于把"我自己"从公开挂单里剔掉
        self.live = live          # () -> {upstreamSlug: 在架账号数}，剔自己时要扣几家

    # -- 对外 --
    def snapshot(self, cfg: dict, force: bool = False, wait: float = 0.0) -> dict:
        t0 = time.time()
        with self.lock:
            have = bool(self.rows)
            age = t0 - self.ts
            busy = self._refreshing
            cooling = t0 - self._last_try < PUBLIC_RETRY
            attempts0 = self._attempts
        if force or (not busy and not cooling and ((not have) or age > PUBLIC_TTL)):
            self.refresh(cfg)
        if wait:
            deadline = t0 + wait
            while time.time() < deadline:
                with self.lock:
                    finished = self._attempts > attempts0
                    done = finished and self.ts >= t0
                    refreshing = self._refreshing
                if done or (finished and not refreshing):
                    break                     # 成功或失败都立刻返回，绝不干等
                time.sleep(0.05)
        return self._pack()

    def refresh(self, cfg: dict, keys=("levels", "rates")) -> None:
        """后台刷新指定的几份数据（其余那份用缓存），重算完变了才推给浏览器。

        keys:
            "levels" = /v1/models（公开挂单，约 4 秒一变）—— 2 秒刷一次
            "rates"  = /market（最近成交价，8~62 秒一变）—— 8 秒刷一次
        两份拆开是因为节拍差 10 倍：行情跟着挂单一起 2 秒刷是白烧额度。
        """
        with self.lock:
            if self._refreshing:
                return
            self._refreshing = True
            self._last_try = time.time()
        threading.Thread(target=self._refresh, args=(dict(cfg), tuple(keys)),
                         daemon=True).start()

    # -- 刷新 --
    def _refresh(self, cfg: dict, keys=("levels", "rates")) -> None:
        base = (cfg.get("base_url") or "https://inferhub.dev/api").rstrip("/")
        urls = {"rates": f"{base}/market", "levels": PUBLIC_CATALOG_URL}
        fetched: dict = {}
        errs: list[str] = []

        def one(key: str) -> None:
            try:
                fetched[key] = get_public_json(
                    urls[key], timeout=PUBLIC_TIMEOUT, transport=cfg.get("transport", "auto"),
                    insecure_tls=bool(cfg.get("insecure_tls", False)))
            except Exception as e:  # noqa: BLE001
                fetched[key] = e

        todo = [k for k in keys if k in urls]
        threads = [threading.Thread(target=one, args=(k,), daemon=True) for k in todo]
        for t in threads:
            t.start()
        for t in threads:
            t.join(PUBLIC_TIMEOUT + 5)
        with self.lock:
            parts = dict(self._parts)
        for key in todo:
            value = fetched.get(key)
            if isinstance(value, dict):
                parts[key] = value
            else:
                errs.append(f"{key} 接口失败: {type(value).__name__}: {value}")
        with self.lock:
            self._parts = parts
            self._market_ts = (parts.get("rates") or {}).get("ts")
        try:
            rows, build_err = self._build(cfg, {"market": parts.get("rates"),
                                                "catalog": parts.get("levels")})
        except Exception as e:  # noqa: BLE001
            rows, build_err = [], f"行情组装失败: {type(e).__name__}: {e}"
        if build_err:
            errs.append(build_err)
        err = " / ".join(errs)
        with self.lock:
            changed = bool(rows) and rows != self.rows
            self._attempts += 1
            self._refreshing = False
            self.error = err
            if rows:
                self.rows = rows
                self.ts = time.time()
        # 只有内容真的变了才推给浏览器：2 秒刷一次，平台没换的时候界面不该闪
        if changed and self._on_update:
            try:
                self._on_update()
            except Exception:  # noqa: BLE001
                pass

    def _build(self, cfg: dict, parts: dict):
        err = ""
        market = parts.get("market")
        if isinstance(market, Exception):
            err = f"行情接口失败: {type(market).__name__}: {market}"
            market = None
        catalog = parts.get("catalog")
        if isinstance(catalog, Exception):
            err = (err + " / " if err else "") + f"目录接口失败: {type(catalog).__name__}: {catalog}"
            catalog = None
        if catalog is None:
            return [], err

        rates = dict(self._last_rates)
        if market:
            for item in market.get("models") or []:
                slug, rate = item.get("slug"), item.get("lastRate")
                if slug and rate:
                    rates[slug] = float(rate)
        else:
            err = err or "行情接口暂时不可用，最近成交价沿用缓存"

        sus_pct = float(cfg.get("suspicious_price_pct_of_official") or 0.0)
        try:
            mine = (self.mine() or {}) if self.mine else {}
        except Exception:  # noqa: BLE001
            mine = {}
        try:
            live = (self.live() or {}) if self.live else {}
        except Exception:  # noqa: BLE001
            live = {}

        rows: list[dict] = []
        for item in (catalog.get("data") or []):
            pricing = item.get("pricing") or {}
            asks_in = sorted(float(a) for a in (pricing.get("asks_in") or []) if a)
            if not asks_in:
                continue
            asks_out = sorted(float(a) for a in (pricing.get("asks_out") or []) if a)
            o_in = float(pricing.get("official_in") or 0) or None
            o_out = float(pricing.get("official_out") or 0) or None

            my_pct = float(mine[item["id"]]) if (o_in and item["id"] in mine) else None
            my_price = (o_in * (1 - my_pct / 100.0)) if (o_in and my_pct is not None) else None

            # 公开目录里的挂单是「所有人的」，包含我自己。定价与行情用同一个"扣自己"：
            # k = 我在这个 upstream 的在架账号数（公开接口拿不到时按 1 家算）。
            #
            # ⚠ 这个接口**已经是按价位聚合过的**：`asks_in` 里每个价位只出现一次
            # （实测 532 个模型 / 1521 条，重复价 0 条），拿不到"同一价位有几个卖家"。
            # 所以这里只能说"有几个价位"，绝不能再叫"家数/卖家数"。
            tiers = market_mod.collapse(asks_in, o_in)
            kept, _removed = market_mod.minus_me(
                tiers, (my_price,), live.get(item.get("owned_by")))
            v = market_mod.view(kept, o_in, sus_pct=sus_pct)

            floor = v.floor if v.floor is not None else asks_in[0]
            rows.append({
                "model": item["id"],
                "family": item.get("upstream_label") or item.get("owned_by") or "",
                "officialIn": o_in,
                "officialOut": o_out,
                "floorIn": round(floor, 8),
                "floorOut": round(asks_out[0], 8) if asks_out else None,
                "floorPctOff": round(100 * (1 - floor / o_in), 2) if o_in else None,
                "levels": len(kept),          # 不同价位的个数（不是卖家数）
                "myPctOff": round(my_pct, 2) if my_pct is not None else None,
                "second": round(v.second, 8) if v.second else None,
                "secondPctOff": (round(100 * (1 - v.second / o_in), 2)
                                 if (o_in and v.second) else None),
                "maxAskIn": round(v.max_price, 8) if v.max_price else None,
                "spreadX": round(v.max_price / floor, 1) if (floor and v.max_price) else None,
                "lastRate": rates.get(item["id"]),
                "lastRatePctOff": (round(100 * (1 - rates[item["id"]] / o_in), 2)
                                   if (o_in and rates.get(item["id"])) else None),
                "supportsCache": bool(item.get("supports_cache")),
                "modality": item.get("modality"),
                "flag": v.flag,
            })
        rows.sort(key=lambda r: r["model"])
        with self.lock:
            self._last_rates = rates
        return rows, err

    def _pack(self) -> dict:
        with self.lock:
            rows = self.rows
            return {
                "ts": self.ts,
                # 平台那一帧自己的时间戳（毫秒）。用来核对"我们到底是几秒后才看到"。
                "marketTs": self._market_ts,
                "age": round(time.time() - self.ts, 1) if self.ts else None,
                "refreshing": self._refreshing,
                "error": self.error,
                "attempts": self._attempts,
                "stats": {
                    "models": len(rows),
                    "dump": sum(1 for r in rows if r["flag"]),
                },
                "rows": rows,
            }


# ---------------------------------------------------------------------------
# 控制台状态（配置 / 状态 / 任务 / 日志）
# ---------------------------------------------------------------------------
def _official_of(cards, uuid: str) -> Optional[float]:
    """目录卡里的官方价（input）。"""
    for card in cards or []:
        for m in card.get("models") or []:
            if m.get("id") == uuid:
                raw = m.get("officialIn")
                try:
                    return float(raw) if raw is not None else None
                except (TypeError, ValueError):
                    return None
    return None


class Console:
    def __init__(self, config_path: Path, demo: bool = False, persist: bool = True):
        self.config_path = config_path
        self.demo = demo                         # 假市场 / 免真实 key
        self.persist = persist                   # False = 只活内存（--demo 用），绝不碰真实配置和状态
        self.lock = threading.Lock()             # 串行化一轮（同一时刻只跑一轮）
        self._job_lock = threading.Lock()
        self.cfg = self._load_cfg()
        self.records: deque = deque(maxlen=3000)
        self.seq = 0                     # 日志序号
        self.rev = 0                     # 状态版本号（变了就推给前端）
        self._cond = threading.Condition()   # 保护 records/seq/rev，同时唤醒 SSE
        self.log = Log(str(DATA_DIR / (self.cfg.get("log_file") or "pricing.log.jsonl")),
                          verbose=False, sink=self._push)
        if getattr(self, "_stale_keys", None):
            self.log.info(f"已忽略配置文件里过时的参数（新版不再使用）: {', '.join(self._stale_keys)}")
        # 一眼看出现在是演练还是实盘：2026-12-07 用户以为在演练，实际是实盘自动跑，
        # 价格被自动改了一整晚。启动就把这件事写进日志，配置一改也记（见 update_cfg）。
        if bool(self.cfg.get("dry_run", True)):
            self.log.info("演练模式：只读行情 / 只算决策，绝不向平台改价")
        elif bool(self.cfg.get("auto_run")):
            self.log.warn("⚠ 实盘 + 自动跑：引擎会自动改价（要演练请把「演练模式」打开）")
        else:
            self.log.warn("⚠ 实盘模式：手动跑一轮会真的改价（要演练请把「演练模式」打开）")
        self.state = read_json(str(DATA_DIR / (self.cfg.get("state_file") or "state.json")), {}) or {}
        self.last: dict | None = None
        self.job: dict = {"state": "idle", "startedAt": None, "finishedAt": None,
                          "live": False, "error": None}
        # 停售/恢复的进度（一键全部要发 N 次请求，不能让浏览器干等）
        self.sell_job: dict = {"state": "idle", "total": 0, "done": 0,
                               "enabled": False, "startedAt": None,
                               "finishedAt": None, "error": None}
        self.hub = None
        self._hub_sig = None
        self._verify: tuple[float, dict] | None = None
        # 收入速率：上一次"读到余额"的时刻 + 累计值（演练 / 刷新也算一次读数）
        # 多账号：**按账号各记一份**，显示的总量 = 各账号之和（加 / 删 key 不会凭空多出收入）。
        # `state["income"]` 是引擎整轮用的合并读数，口径是"合并余额"，不能拿来当状态条
        # 的数（换 key 会跳一大笔），所以这里从 per-account 的 mark 重新合。
        self._income_acct: dict = dict((self.state or {}).get("incomeByAccount") or {})
        self._income: dict = income_mod.combine(self._income_acct.values())
        self._mine_lock = threading.Lock()      # 保护 _income（ticker 和跑一轮都会推进它）
        self.mine: dict = {"ts": 0.0, "pool": {}, "asks": {}, "error": ""}
        # 挂单/决策的刷新统计：ticks = 读了几次簿，patched = 有几轮真的改了行上的市场数字。
        # 用来回答"数据到底刷没刷"（不靠猜），也方便排查"为什么界面不动"。
        self._desk: dict = {"ticks": 0, "patched": 0, "ts": 0.0, "error": ""}
        # 账号池的聚合结果（账号数 / 在售 / 有效 / 失效 / 耗尽 + 各类剩余积分）。
        # 计数用平台摘要，剩余积分从账号行算（见 pool.py 顶部的口径说明）。
        self._acct: dict = {"ts": 0.0, "agg": pool_mod.empty(0.0), "error": ""}
        self._live: dict = {}
        self._live_ts = 0.0
        self.public = PublicMarket(mine=self._my_positions, live=self._my_live,
                                   on_update=self.bump)
        self._desk_stop = threading.Event()
        self._wake = threading.Event()
        self._last_attempt = 0.0
        self._fail_streak = 0
        # 分析数据：平台 /publisher/analytics（服务端缓存 ~2 分钟），本地再缓存 60 秒
        self._analytics: dict = {"ts": 0.0, "data": {}, "pool": {}, "error": ""}
        # 时间线：只读决策日志（当前 + .1），增量读尾巴；分析页的「历史」就靠它
        log_path = str(self.log.path or "")
        self.timeline = timeline_mod.Timeline(
            [Path(log_path + ".1"), Path(log_path)] if log_path else [])
        self.session = None                  # 实时定价（realtime_repricing 打开时才有）
        # AI 决策的记忆：整个控制台共用一份（实时一拍与手动跑一轮看到同一批目标价）
        self.planner = ai_mod.Planner(self.cfg, self.log)
        self.ai_job: dict = {"state": "idle"}
        threading.Thread(target=self._auto_loop, name="auto-pricer", daemon=True).start()
        threading.Thread(target=self._pause_loop, name="pause-watcher", daemon=True).start()
        threading.Thread(target=self._desk_loop, name="desk-tick", daemon=True).start()
        threading.Thread(target=self._session_loop, name="pricing-session", daemon=True).start()

    # ---------- 实时定价：一个开关，两条路 ----------
    def _realtime(self) -> bool:
        return (bool(self.cfg.get("realtime_repricing"))
                and self.has_keys() and not self.demo)

    def _make_session(self):
        from .session import PricingSession
        session = PricingSession(self.get_hub(), self.cfg, self.state, self.log,
                                 on_rows=self._apply_session_rows, lock=self.lock,
                                 planner=self.planner)
        session.on_save = self.save_state
        session.on_mine = self._apply_session_mine
        session.on_pool = self._apply_session_pool
        return session

    def _apply_session_pool(self, pool: dict) -> None:
        """实时模式：账号池（= 在售数）**每拍**都读到，立刻摆到界面用的那份上。

        状态条上的「在售」和行上的「在售 N 家」必须同一个数、同一时刻 ——
        以前它只在 `on_mine`（每 2 拍）时才更新，比行上的慢 3 秒。
        调用点已经持有 `self.lock`（session 用它和「跑一轮」互斥），这里不再进。
        """
        if not isinstance(pool, dict) or not pool:
            return
        old = self.mine.get("pool") or {}
        self.mine = {**self.mine, "pool": pool, "ts": time.time()}
        # 只有**看得见的数**变了才推一帧（余额每拍都在抖，不该让整页每 3 秒重画一次）
        def sig(p):
            return [(u.get("upstreamSlug"), u.get("total"), u.get("routable"),
                     u.get("valid"), u.get("drained"))
                    for u in (p.get("upstreams") or [])]
        if sig(old) != sig(pool):
            self.bump()

    def _account_pools(self, merged: dict | None = None) -> list:
        """每个账号最近一次读到的账号池。

        多账号时 `MultiHub.pool()` 里已经顺手存了每个账号那一份（不额外发请求）；
        单账号就退回"合并 = 主账号"。界面「点开看每个账户」用它拆明细。
        """
        hub = self.get_hub()
        if hasattr(hub, "account_pools"):
            return hub.account_pools()
        pairs = accounts_mod.accounts(self.cfg)
        return [{"id": pairs[0][0] if pairs else "", "pool": merged or self.mine.get("pool") or {}}]

    def _advance_income(self, pool: dict, now: float) -> dict:
        """按账号推进收入读数，返回给界面的那一份（总量 = 各账号之和）。

        累计余额是**几个账号加起来**的：只用一个合并后的余额去算速率，加一把 key
        就会凭空多出一大笔"收入"。所以每个账号各记一份窗口，显示时再加起来。
        """
        pools = self._account_pools(pool)
        with self._mine_lock:
            ids = []
            for item in pools:
                acct = str(item.get("id") or "")
                ids.append(acct)
                bal = (item.get("pool") or {}).get("balances") or {}
                raw = bal.get("publisherEarningsUsdc")
                try:
                    total = float(raw) if raw not in (None, "") else None
                except (TypeError, ValueError):
                    total = None
                if total is None:
                    continue
                self._income_acct[acct] = income_mod.advance(
                    self._income_acct.get(acct), total, now, sig=acct)
            # 已经从配置里删掉的 key：它的余额不该再算进总量
            if len(self._income_acct) > len(ids):
                self._income_acct = {k: v for k, v in self._income_acct.items() if k in ids}
            self._income = income_mod.combine(self._income_acct.values())
            return income_mod.fields(self._income)

    def per_account(self) -> list:
        """每个平台账号的明细（余额 / 收益 / 收入 / 账号数 / 剩余积分）。

        状态条上的每个数都是这里的**总和**；点一下弹出这张表。
        """
        keys = {i: k for i, k in accounts_mod.accounts(self.cfg)}
        detail = self._acct.get("per") or {}
        out = []
        for item in self._account_pools():
            acct = str(item.get("id") or "")
            pool = item.get("pool") or {}
            bal = pool.get("balances") or {}
            d = detail.get(acct) or {}

            def num(value):
                try:
                    return float(value) if value not in (None, "") else None
                except (TypeError, ValueError):
                    return None

            out.append({
                "id": acct,
                "masked": mask_key(keys.get(acct, "")),
                "earnings": num(bal.get("publisherEarningsUsdc")),
                "balance": num(bal.get("consumerBalanceUsdc")),
                "income": income_mod.fields(self._income_acct.get(acct)),
                "accounts": d.get("counts") or {},
                "remaining": d.get("remaining"),
                "limit": d.get("limit"),
                "pct": d.get("pct"),
            })
        return out

    def _apply_session_mine(self, pool: dict, tabs: dict) -> None:
        """实时模式下"我的数据"由 session 读到，这里只负责摆到界面用的形状上。

        不进 `self.lock`：调用点已经持有它（session 用它和「跑一轮」互斥）。
        """
        now = time.time()
        asks, ask_rows = {}, {}
        for slug, tab in (tabs or {}).items():
            rows = [r for r in (tab.get("asks") or [])
                    if isinstance(r, dict) and r.get("upstreamCatalogModelId")]
            ask_rows[slug] = {r["upstreamCatalogModelId"]: r for r in rows}
            asks[slug] = {r["upstreamCatalogModelId"]: r.get("pctOff") for r in rows}
        inc = self._advance_income(pool, now)
        self.mine = {"ts": now, "pool": pool, "asks": asks, "ask_rows": ask_rows,
                     "income": inc, "error": ""}
        self._patch_my_prices(asks)
        # 账号池要读两页（~0.6s），放在后台：它进不进来都不该拖慢这一拍的定价。
        if (time.time() - float(self._acct.get("ts") or 0) >= ACCOUNTS_TTL
                and not getattr(self, "_acct_busy", False)):
            self._acct_busy = True
            threading.Thread(target=self._refresh_accounts_bg, args=(pool,),
                             name="accounts-refresh", daemon=True).start()

    def _refresh_accounts_bg(self, pool: dict) -> None:
        try:
            self.refresh_accounts(summary=pool)
        except Exception as e:                # noqa: BLE001
            self.log.warn(f"账号池刷新失败（不影响定价）: {type(e).__name__}: {e}")
        finally:
            self._acct_busy = False

    def _apply_session_rows(self, rows: list) -> None:
        """实时模式：行表由 session 每拍整体给出（投影已经做好）。"""
        last = self.last or {"ts": None, "summary": None, "mode": None, "upstreams": []}
        dry = bool(self.cfg.get("dry_run", True))
        self.last = {**last, "ts": time.time(), "rows": rows,
                     "mode": "dry" if dry else "live", "live_requested": not dry,
                     "realtime": True, "partial": False,
                     "summary": last.get("summary") or self._rows_summary(rows)}
        self.bump()

    @staticmethod
    def _rows_summary(rows: list) -> dict:
        return {"examined": len(rows),
                "changed": sum(1 for r in rows if r.get("written")),
                "would_change": sum(1 for r in rows if r.get("action") == "set"),
                "holds": sum(1 for r in rows if r.get("action") == "hold"),
                "skips": sum(1 for r in rows if r.get("action") == "skip"),
                "calls": 0, "reads": 0, "writes": 0, "duration": 0.0,
                "verified": 0, "mismatch": 0}

    def _session_loop(self) -> None:
        """盯住开关：打开就起实时定价，关掉就停。切换在拍边界生效（先收尾再交接）。"""
        while True:
            try:
                if self._realtime():
                    if self.session is None:
                        self.session = self._make_session()
                        self.session.start()
                        self.log.info("实时定价已启动：撮合簿一变就给每个模型重算"
                                      + ("（演练模式：只算不下发）"
                                         if self.cfg.get("dry_run", True) else "，改价立刻下发"))
                elif self.session is not None:
                    self.session.stop()
                    self.session = None
                    self.log.info("实时定价已停止：回到按间隔跑整轮")
            except Exception as e:            # noqa: BLE001
                self.log.warn(f"实时定价启停失败（继续重试）: {type(e).__name__}: {e}")
            time.sleep(2.0)

    # ---------- 配置 / 状态 ----------
    def _load_cfg(self) -> dict:
        if self.config_path.is_file():
            text = self.config_path.read_text(encoding="utf-8") or "{}"
        else:
            example = next((p for p in (PROJECT_ROOT / "config.example.json",
                                        DATA_DIR / "config.example.json") if p.is_file()), None)
            text = example.read_text(encoding="utf-8") if example else "{}"
            if self.persist:
                self.config_path.write_text(text, encoding="utf-8")   # 首次启动才落盘
        try:
            cfg = json.loads(text)
        except json.JSONDecodeError as e:
            raise SystemExit(f"config.json 不是合法 JSON: {e}")
        cfg["api_key"] = cfg.get("api_key") or os.environ.get("INFERHUB_API_KEY") or ""
        cfg.setdefault("auto_run", False)
        cfg, stale = prune(cfg)              # 老版本残留的参数直接丢掉
        cfg = fill_defaults(cfg)             # 新版本新增的参数缺失时给默认值
        self._stale_keys = stale
        return cfg

    def snapshot_payload(self) -> dict:
        """给前端的一整份快照。带上 rev —— 前端才知道自己这份是不是最新的。"""
        payload = dict(self.last or {"ts": None, "rows": [], "summary": None})
        payload["rev"] = self.rev
        payload["sell"] = self.sell_job
        payload["running"] = self.job.get("state") == "running"
        return payload

    def _refresh_rows_caps(self) -> None:
        """配置里的"折扣范围"变了 -> 立刻同步到快照的每一行（不等下一轮引擎）。"""
        if not self.last:
            return
        rows = []
        for r in self.last.get("rows") or []:
            model = r.get("model") or ""
            try:
                hi, hi_src = effective_max_pct(self.cfg, model)
            except Exception:                     # noqa: BLE001
                hi, hi_src = None, r.get("maxPctOffSource")
            try:
                lo, lo_src = effective_min_pct(self.cfg, model)
            except Exception:                     # noqa: BLE001
                lo, lo_src = None, r.get("minPctOffSource")
            if r.get("modelEnabled") is False:
                rows.append(r)                    # 停售的行不显示折扣范围，别动它
                continue
            rows.append(rowview.patch(r, {"maxPctOff": hi, "maxPctOffSource": hi_src,
                                         "minPctOff": lo, "minPctOffSource": lo_src}))
        self.last = {**self.last, "rows": rows, "ts": self.last.get("ts"), "rev": self.rev}

    def _patch_rows(self, models, **fields) -> None:
        """把若干行的字段改成新值（操作后界面立刻反映的关键）。

        列名必须来自 rowview 的字段表 —— 写错列名当场炸，不再静默多一个没人用的键。
        """
        if not self.last:
            return
        names = set(models or [])
        rows = []
        for r in self.last.get("rows") or []:
            if r.get("model") in names:
                r = rowview.patch(r, fields)
            rows.append(r)
        self.last = {**self.last, "rows": rows, "rev": self.rev}

    def public_cfg(self) -> dict:
        out = resolve(self.cfg)
        # 只读项（日志/状态文件名）不暴露给前端，避免"回写整份配置"时被拒
        for spec in SPECS:
            if not spec.editable:
                out.pop(spec.key, None)
        for spec in SPECS:                 # 密钥一律只给掩码（回写时 validate_patch 会忽略）
            if spec.secret:
                if spec.kind == "list":
                    items = [str(x) for x in (self.cfg.get(spec.key) or []) if str(x or "").strip()]
                    out[spec.key] = [mask_key(k) for k in items]
                    out["has_" + spec.key] = bool(items)
                else:
                    out[spec.key] = mask_key(self.cfg.get(spec.key))
                    out["has_" + spec.key] = bool(self.cfg.get(spec.key))
        out["has_key"] = self.has_keys()     # 老前端用的别名，别删
        return out

    def update_cfg(self, patch: dict) -> dict:
        result = validate_patch(patch, base=self.cfg)
        result.raise_if_invalid()
        before_strategy = self.cfg.get("strategy")
        before_per = dict(self.cfg.get("upstream_strategy") or {})
        audit_keys = ("dry_run", "auto_run", "realtime_repricing", "strategy",
                      "upstream_strategy", "max_pct_off", "min_pct_off",
                      "interval_seconds", "ai_enabled", "max_requests_per_minute")
        before = {k: self.cfg.get(k) for k in audit_keys}
        self.cfg.update(result.applied)
        changed = {k: (before.get(k), result.applied[k]) for k in audit_keys
                   if k in result.applied and before.get(k) != result.applied[k]}
        for key, (old, new) in changed.items():
            if key == "dry_run":
                if new:
                    self.log.info("配置已更新：切换到「演练模式」—— 不再向平台改价")
                else:
                    self.log.warn("⚠ 配置已更新：切换到「实盘」—— 引擎会真的改价")
            else:
                self.log.info(f"配置已更新：{key} {old} -> {new}")
        # 换档位 = 一条新指令：版本号 +1，引擎下一轮据此解锁手动价、按新档位重新对齐。
        # 两种都算"换"：值变了（参数页改的），或者这一笔请求就只带了档位这一个键
        # （状态条上点了一下 —— 点同一档也是"重新开始"的意思）。
        # 参数页"保存整份配置"时带的 strategy 是没变的旧值，不该重置任何东西。
        if "strategy" in result.applied and (
                result.applied["strategy"] != before_strategy
                or set(patch or {}) == {"strategy"}):
            Store(self.state).bump_strategy_rev()
        # 每个平台各自的卖法：只要这张表真的变了，也算一条新指令
        # （解锁哪个平台由 strategy.adopt / set_strategy 按 map 差异决定）
        if "upstream_strategy" in result.applied \
                and dict(result.applied["upstream_strategy"]) != before_per:
            Store(self.state).bump_strategy_rev()
        if result.applied.get("api_key") or "api_keys" in result.applied:
            if self.has_keys():
                self.demo = False             # 一旦填入真实 key 就退出 DEMO
                self.persist = True           # 真实账号的配置该落盘了
                self.hub = None
                self._hub_sig = None
                self._verify = None
                self.log.info(f"已填入真实 API key（{len(self.api_keys())} 个账号），"
                              f"退出 DEMO 模式")
        self._write_cfg()
        self._wake.set()
        self.bump()
        return {"applied": result.applied, "rejected": result.rejected, "config": self.public_cfg()}

    def _write_cfg(self) -> None:
        if not self.persist:
            return                           # DEMO 只在内存里改参数，绝不覆盖真实 config.json
        disk = {k: v for k, v in self.cfg.items() if not k.startswith("_")}
        if not disk.get("api_key"):
            disk.pop("api_key", None)
        if not disk.get("api_keys"):
            disk.pop("api_keys", None)
        try:
            atomic_write_json(str(self.config_path), disk)
        except Exception as e:  # noqa: BLE001
            self.log.warn(f"保存 config 失败: {e}")

    def save_state(self) -> None:
        if not self.persist:
            return                           # 同理：DEMO 的假数据不能覆盖真实 state.json
        try:
            # 多账号的收入窗口：每个账号各一份（重启后速率不用重新攒 30 秒）
            self.state["incomeByAccount"] = dict(self._income_acct)
            atomic_write_json(str(DATA_DIR / (self.cfg.get("state_file") or "state.json")), self.state)
        except Exception as e:  # noqa: BLE001
            self.log.warn(f"保存 state 失败: {e}")

    # ---------- 日志环形缓冲 + 事件推送 ----------
    def _push(self, rec: dict) -> None:
        """Log 的 sink：每条日志都进环形缓冲，并立刻叫醒所有 SSE 连接。"""
        with self._cond:
            self.seq += 1
            rec = dict(rec)
            rec["seq"] = self.seq
            self.records.append(rec)
            self._cond.notify_all()

    def bump(self) -> None:
        """状态变了（任务开始/结束、配置改动、改价下发）：版本号 +1 并推送。"""
        with self._cond:
            self.rev += 1
            self._cond.notify_all()

    def logs(self, since: int = 0) -> dict:
        with self._cond:
            return {"seq": self.seq, "rev": self.rev,
                    "lines": [r for r in self.records if r.get("seq", 0) > since]}

    def events(self, since_seq: int = 0, since_rev: int = 0, timeout: float = 15.0) -> dict:
        """给 SSE 用：没有新东西就挂在这里等（有事件立刻醒），超时返回以便发心跳。"""
        with self._cond:
            if self.seq <= since_seq and self.rev <= since_rev:
                self._cond.wait(timeout)
            return {"seq": self.seq, "rev": self.rev,
                    "lines": [r for r in self.records if r.get("seq", 0) > since_seq]}

    # ---------- hub / key ----------
    def api_keys(self) -> list:
        """配置里的全部平台 key（`api_key` = 主账号，`api_keys` = 其余），去重。"""
        return accounts_mod.keys_of(self.cfg)

    def has_keys(self) -> bool:
        return bool(self.api_keys())

    def get_hub(self):
        if self.demo and self.hub is not None:
            return self.hub
        keys = self.api_keys()
        # 配置里任何会影响"怎么连"的项变了都要重建 hub（尤其是限速：
        # 以前只比 api_key / base_url，用户在界面上把限速从 25 调到 90 根本不生效）
        sig = (tuple(keys), self.cfg.get("base_url"),
               int(self.cfg.get("max_requests_per_minute") or 90),
               str(self.cfg.get("transport") or "auto"),
               bool(self.cfg.get("insecure_tls")))
        if self.hub is None or sig != self._hub_sig:
            base = self.cfg.get("base_url") or "https://inferhub.dev/api"
            rate = int(self.cfg.get("max_requests_per_minute") or 90)
            hubs = [Hub(base, key, RateLimiter(rate), self.log,
                        transport=self.cfg.get("transport", "auto"),
                        insecure_tls=bool(self.cfg.get("insecure_tls", False)))
                    for key in keys]
            if len(hubs) <= 1:
                self.hub = hubs[0] if hubs else Hub(
                    base, "", RateLimiter(rate), self.log,
                    transport=self.cfg.get("transport", "auto"),
                    insecure_tls=bool(self.cfg.get("insecure_tls", False)))
            else:
                # 多账号：一条决策、同时下发；行情只读主账号一份（见 accounts.py）
                pairs = accounts_mod.accounts(self.cfg)
                self.hub = accounts_mod.MultiHub(
                    hubs, [i for i, _ in pairs], self.log)
                self.log.info(f"多账号：{len(hubs)} 把 key 一起管（"
                              f"{'、'.join(i for i, _ in pairs)}）；"
                              f"行情读一次，改价同时下发")
            self._hub_sig = sig
        return self.hub

    def verify_key(self, force: bool = False) -> dict:
        if self.demo:
            return {"ok": True, "demo": True, "email": "demo@local", "roles": ["publisher"]}
        if not self.has_keys():
            raise RuntimeError("还没有配置 API key")
        if not force and self._verify and time.time() - self._verify[0] < 120:
            return self._verify[1]
        hub = self.get_hub()
        keys = self.api_keys()
        out: list = []
        first: dict = {}
        for idx, key in enumerate(keys):
            one = hub
            if hasattr(hub, "hubs"):
                one = hub.hubs[idx]
            try:
                me = one.me() or {}
            except ApiError as e:
                if e.status in (401, 403):
                    self._verify = None
                    raise RuntimeError(
                        f"第 {idx + 1} 把 API key 无效或权限不足"
                        f"（HTTP {e.status} {e.code}）：{e.message}") from None
                raise
            info = {"ok": True, "id": me.get("id"), "email": me.get("email"),
                    "displayName": me.get("displayName"), "status": me.get("status"),
                    "roles": me.get("roles") or [], "balances": me.get("balances") or {},
                    "keyMasked": mask_key(key)}
            out.append(info)
            if not first:
                first = info
        if len(out) > 1:
            first = dict(first, accounts=out, ok=True)
        self._verify = (time.time(), first)
        return first

    # ---------- 公开行情 ----------
    def _my_positions(self) -> dict:
        """{模型: 我的 pctOff}，来自最近一轮结果。

        公开行情是"所有人的挂单"，算对手价之前要把自己扣掉（和定价同一个规则）。
        """
        out: dict = {}
        for row in ((self.last or {}).get("rows") or []):
            pct = row.get("myPctOff")
            if pct is None:
                continue
            out[row["model"]] = float(pct)
        return out

    def _my_live(self) -> dict:
        """{upstream 前缀: 我在架账号数}，15 秒内复用。

        只用于"把我在公开挂单里扣掉几家"。公开目录里的 `owned_by` 就是这个前缀。
        平台一旦报错就退回空表 —— 那边会按 1 家算。
        """
        now = time.time()
        with self.lock:
            # 15 秒：在售数随时在变（额度在烧），旧一点就可能差好几个号
            if self._live_ts and now - self._live_ts < 15:
                return dict(self._live)
        out: dict = {}
        try:
            pool = self.get_hub().pool() or {}
            for u in (pool.get("upstreams") or []):
                prefix = u.get("upstreamPrefix") or u.get("upstreamSlug")
                if prefix:
                    out[prefix] = u.get("routable")
        except Exception:  # noqa: BLE001
            out = {}
        with self.lock:
            self._live, self._live_ts = out, now
        return dict(out)

    def public_market(self, force: bool = False, wait: float = 0.0) -> dict:
        return self.public.snapshot(self.cfg, force=force, wait=wait)

    # ---------- 让平台重新检查账号 ----------
    def recheck(self, slug: str = "", target: str = "recoverable") -> dict:
        """账号/token/额度更新后，必须让平台重新探测，否则平台侧不生效。"""
        if not self.has_keys() and not self.demo:
            raise RuntimeError("还没有配置 API key")
        self.verify_key()
        with self.lock:
            engine = Engine(self.get_hub(), self.cfg, self.state, self.log)
            out = engine.recheck_accounts(slug or None, target=target)
            self.save_state()
            self.bump()
            return out

    # ---------- 账号管理：增 / 删 / 查 / 改 ----------
    def accounts(self, slug: str = "") -> dict:
        """我的 provider 账号列表（含派生状态，便于界面一眼看出"哪个号没货"）。

        每个号的「剩余」= **全部额度窗口**加起来（和账号池统计同一个口径，
        `pool.account_reading`）：账号行只带一个窗口，拿它显示会少一大半。
        """
        hub = self.get_hub()
        rows = hub.providers_all()
        if slug:
            rows = [r for r in rows if (r.get("upstreamSlug") or "") == slug]
        now = time.time()
        windows = None
        ids = [r.get("id") for r in rows if isinstance(r, dict) and r.get("id")]
        if ids:
            try:
                windows = hub.usage_windows(ids)
            except Exception as e:  # noqa: BLE001  读不到窗口就退回单窗口读数
                self.log.warn(f"读额度窗口失败（账号列表的剩余积分只按单窗口算）: "
                              f"{type(e).__name__}: {e}")
        out = []
        for r in rows:
            read = pool_mod.account_reading(r, windows, now)
            used_pct = None
            if read and read["limit"] > 0:
                used_pct = round(100.0 * (1.0 - read["remaining"] / read["limit"]), 1)
            elif r.get("observedUsedPct") is not None:
                used_pct = r.get("observedUsedPct")
            out.append({
                "id": r.get("id"),
                "name": r.get("displayName") or r.get("label") or "",
                "upstreamSlug": r.get("upstreamSlug"),
                "acct": r.get("_acct") or "",
                "enabled": bool(r.get("enabled")),
                "status": r.get("apiKeyCheckStatus"),
                "usedPct": used_pct,
                "limit": None if not read else int(round(read["limit"])),
                "remaining": None if not read else int(round(read["remaining"])),
                "windows": 0 if not read else int(read.get("windows") or 0),
                "window": r.get("observedWindow"),
                "drainedUntil": r.get("drainedUntil"),
                "cooldownUntil": r.get("cooldownUntil"),
                "modelCount": r.get("enabledModelCount"),
                "earnings": r.get("earningsLifetimeUsdc"),
                "drained": bool(r.get("drainedUntil")),
            })
        return {"accounts": out, "total": len(out)}

    def account_add(self, slug: str, keys: str, label_prefix: str = "",
                    acct: Optional[str] = None) -> dict:
        """批量加账号（换行分隔的 key / access token / refresh token）。

        `acct` = 加到哪个平台账号（多把 key 时用；不给 = 主账号）。
        """
        if not slug or not (keys or "").strip():
            raise RuntimeError("需要 upstreamSlug 和至少一行 key")
        hub = self.get_hub()
        if hasattr(hub, "add_providers"):
            try:
                out = hub.add_providers(slug, keys, label_prefix, acct=acct)
            except TypeError:                # 单账号 Hub 没有 acct 参数
                out = hub.add_providers(slug, keys, label_prefix)
        else:
            out = hub.add_providers(slug, keys, label_prefix)
        self.log.info(f"新增账号：成功 {out.get('created')} / 失败 {out.get('failed')}")
        self.bump()
        return out

    def account_update(self, provider_id: str, label=None, enabled=None) -> dict:
        if not provider_id:
            raise RuntimeError("缺少账号 id")
        out = self.get_hub().update_provider(provider_id, label=label, enabled=enabled)
        self.log.info(f"更新账号 {provider_id}: {out}")
        self.bump()
        return out

    def account_model(self, provider_id: str, model_id: str, enabled: bool) -> dict:
        if not provider_id or not model_id:
            raise RuntimeError("缺少账号 id 或模型 id")
        out = self.get_hub().set_provider_model(provider_id, model_id, enabled)
        self.log.info(f"账号 {provider_id} 的模型 {model_id} -> {'开' if enabled else '关'}")
        self.bump()
        return out

    def account_delete(self, provider_ids) -> dict:
        ids = [str(x) for x in (provider_ids or []) if str(x).strip()]
        if not ids:
            raise RuntimeError("没有指定要删的账号")
        if len(ids) == 1:
            out = self.get_hub().delete_provider(ids[0])
        else:
            out = self.get_hub().delete_providers(ids)
        self.log.warn(f"已删除账号 {len(ids)} 个: {out}")
        self.bump()
        return out

    def account_delete_invalid(self, slug: str) -> dict:
        if not slug:
            raise RuntimeError("需要 upstreamSlug")
        out = self.get_hub().delete_invalid_providers(slug)
        self.log.warn(f"已删除 {slug} 下失效账号: {out}")
        # 删完立刻重读一次账号池（不等 30 秒），界面上数字马上对得上
        try:
            self.refresh_accounts(force=True)
        except Exception as e:  # noqa: BLE001  删除已成功，刷新失败只记一笔
            self.log.warn(f"删除失效账号后刷新账号池失败（{type(e).__name__}: {e}）")
        self.bump()
        return out

    # ---------- 卖法（按平台）----------
    def _prefix_of(self, slug: str) -> str:
        """平台 -> 模型名前缀（cbcn / ocg）。只有它能把"平台"和 state 里的模型键对上。"""
        for r in ((self.last or {}).get("rows") or []):
            if r.get("slug") == slug:
                return str(r.get("model") or "").split("/")[0]
        for u in ((self.mine.get("pool") or {}).get("upstreams") or []):
            if u.get("upstreamSlug") == slug:
                return str(u.get("upstreamPrefix") or "")
        return ""

    def strategy_map(self) -> dict:
        """每个平台当前实际生效的卖法（没单独设过的 = 全局那个）。"""
        slugs = {str(r.get("slug")) for r in ((self.last or {}).get("rows") or [])
                 if r.get("slug")}
        slugs |= {str(u.get("slug"))
                  for u in ((self._acct.get("agg") or {}).get("upstreams") or [])
                  if u.get("slug")}
        return strategy_by_upstream(self.cfg, sorted(slugs), control.strategy_of(self.cfg))

    def platforms(self) -> list:
        """我能挂单的平台：slug / 前缀 / 模型数 / 当前卖法。界面的平台切换器用它。"""
        out: dict = {}
        for r in ((self.last or {}).get("rows") or []):
            slug = str(r.get("slug") or "")
            if not slug:
                continue
            item = out.setdefault(slug, {"slug": slug, "models": 0,
                                         "prefix": str(r.get("model") or "").split("/")[0]})
            item["models"] += 1
        for u in ((self._acct.get("agg") or {}).get("upstreams") or []):
            slug = str(u.get("slug") or "")
            if slug:
                out.setdefault(slug, {"slug": slug, "models": 0, "prefix": self._prefix_of(slug)})
        # 还没跑过一轮（`self.last` 为空）时也要能列出平台：从账号池的 upstreams 拿
        for u in ((self.mine.get("pool") or {}).get("upstreams") or []):
            slug = str(u.get("upstreamSlug") or "")
            if slug:
                out.setdefault(slug, {"slug": slug, "models": 0,
                                      "prefix": str(u.get("upstreamPrefix") or "")})
        per = dict(self.cfg.get("upstream_strategy") or {})
        default = control.strategy_of(self.cfg)
        for slug, item in out.items():
            own = per.get(slug)
            item["strategy"] = str(own or default)
            item["strategyOwn"] = bool(own)
            item["label"] = item["prefix"] or slug
        return sorted(out.values(), key=lambda x: x["slug"])

    def set_strategy(self, value: str, slug: str = "") -> dict:
        """换卖法：给 slug = 只改这个平台，不给 = 改全局默认（**并清掉各平台的单独设置**）。

        换档位 = 一条新指令：手动价立刻解锁（同一个档位再点一次也是"重新开始"）。

        为什么"全部"要清掉 `upstream_strategy`：以前只改全局 `strategy`，而任何一个
        单独设过档位的平台会继续按自己的档位跑 —— 用户在「全部」上点了「抢单」，
        钱最多的那个平台一动不动，看起来就是"换档位不生效"（2026-11-30 用户报的
        就是这个）。最后一条指令应该说了算：选了「全部」= 真的是全部。
        """
        mode = str(value or "").strip().lower()
        if mode not in control.STRATEGIES:
            raise RuntimeError("卖法只能是 " + " / ".join(control.STRATEGIES))
        store = Store(self.state)
        cleared = 0
        if slug:
            table = dict(self.cfg.get("upstream_strategy") or {})
            table[slug] = mode
            self.update_cfg({"upstream_strategy": table})
            prefix = self._prefix_of(slug)
            locks = store.drop_manual_for([prefix]) if prefix else 0
        else:
            patch = {"strategy": mode}
            table = self.cfg.get("upstream_strategy")
            if isinstance(table, dict) and table:
                cleared = len(table)
                patch["upstream_strategy"] = {}
            self.update_cfg(patch)
            locks = store.drop_all_manual()
        store.put_strategy_seen(store.strategy_rev(), self.strategy_map())
        self.save_state()
        label = control.STRATEGY_LABEL.get(mode, mode)
        self.log.info(f"卖法切到「{label}」"
                      f"（{'平台 ' + slug if slug else '全部平台'}）"
                      f"{f'：清掉 {cleared} 个平台的单独设置' if cleared else ''}"
                      f"{f'：解锁 {locks} 个手动价' if locks else ''}")
        return {"ok": True, "slug": slug or None, "strategy": mode, "unlocked": locks,
                "cleared": cleared, "strategies": self.strategy_map()}

    # ---------- 折扣范围（最低 / 最高折扣）：挂单决策页统一设置 ----------
    def range_set(self, models, low=None, high=None, band=None) -> dict:
        """给一批模型设折扣范围（写进 config.model_min_pct_off / model_max_pct_off）。

        `band` = 以**每个模型自己的当前折扣**为基准 ± 浮动：
            min = 当前 − band，max = 当前 + band（各自夹到 50~99.9）
        单独设 / 批量设走的是同一个入口（models 里几个就设几个）。
        """
        names = [str(m).strip() for m in (models or []) if str(m).strip()]
        if not names:
            raise RuntimeError("没有指定要设置的模型")

        def _pct(value, what):
            try:
                v = round(float(value), 1)
            except (TypeError, ValueError):
                raise RuntimeError(f"{what}必须是数字（50 ~ 99.9）") from None
            if not (50.0 <= v <= 99.9):
                raise RuntimeError(f"{what}必须在 50 ~ 99.9 之间")
            return v

        lows = dict(self.cfg.get("model_min_pct_off") or {})
        highs = dict(self.cfg.get("model_max_pct_off") or {})
        if band is not None:
            try:
                delta = abs(float(band))
            except (TypeError, ValueError):
                raise RuntimeError("浮动必须是数字（0 ~ 50）") from None
            if delta > 50:
                raise RuntimeError("浮动最多 50 个百分点")
            cur = {r.get("model"): r.get("myPctOff")
                   for r in ((self.last or {}).get("rows") or [])}
            missing = [n for n in names if cur.get(n) is None]
            if missing:
                raise RuntimeError(f"这些模型还没有挂价，没法按当前价浮动：{missing[0]}")
            for name in names:
                base = float(cur[name])
                lows[name] = _pct(max(50.0, base - delta), "最低折扣")
                highs[name] = _pct(min(99.9, base + delta), "最高折扣")
        else:
            if low is None and high is None:
                raise RuntimeError("最低折扣和最高折扣至少要设一个")
            if low is not None:
                v = _pct(low, "最低折扣")
                for name in names:
                    lows[name] = v
            if high is not None:
                v = _pct(high, "最高折扣")
                for name in names:
                    highs[name] = v

        for name in names:                     # 设反了当场拒绝，别等下一轮才发现
            lo_v = lows.get(name)
            hi_v = highs.get(name)
            if lo_v is not None and hi_v is not None and float(lo_v) > float(hi_v):
                raise RuntimeError(f"{name}：最低折扣 {lo_v}% 高于最高折扣 {hi_v}%")

        self.update_cfg({"model_min_pct_off": lows, "model_max_pct_off": highs})
        self._refresh_rows_caps()
        self.log.info(f"折扣范围：{len(names)} 个模型已更新"
                      f"（单独设过的：{len(set(lows) | set(highs))} 个）")
        return {"ok": True, "applied": len(names),
                "model_min_pct_off": lows, "model_max_pct_off": highs}

    def range_clear(self, models=None) -> dict:
        """清掉这些模型单独设的折扣范围（回落到全局默认）。models 为空 = 全部。"""
        lows = dict(self.cfg.get("model_min_pct_off") or {})
        highs = dict(self.cfg.get("model_max_pct_off") or {})
        names = [str(m).strip() for m in (models or []) if str(m).strip()]
        cleared = 0
        if names:
            for name in names:
                for table in (lows, highs):
                    if name in table:
                        table.pop(name)
                        cleared += 1
        else:
            cleared = len(lows) + len(highs)
            lows, highs = {}, {}
        self.update_cfg({"model_min_pct_off": lows, "model_max_pct_off": highs})
        self._refresh_rows_caps()
        self.log.info(f"折扣范围：清掉 {cleared} 条单模型设置，回落到全局默认")
        return {"ok": True, "cleared": cleared,
                "model_min_pct_off": lows, "model_max_pct_off": highs}

    # ---------- 单模型最高折扣（单独设，覆盖全局值）：批量设置 / 一键清除 ----------
    def caps_set(self, models, value) -> dict:
        """把一批模型的「最高折扣」写成同一个值（写进 config.model_max_pct_off）。"""
        res = self.range_set(models, high=value)
        return {"ok": True, "applied": res["applied"], "value": value,
                "model_max_pct_off": res["model_max_pct_off"],
                "global": self.cfg.get("max_pct_off")}

    def _no_platform_writes(self) -> bool:
        """演练模式（非 demo）= 一个字节都不许发给平台。

        停售/恢复是平台层的开关：演练时假装改了，平台上却还在售 —— 界面就在说谎
        （2026-12-08 用户："平台自己显示的是在售，出价台显示的停售"）。
        """
        return bool(self.cfg.get("dry_run", True)) and not self.demo

    def start_sell(self, models=None, enabled: bool = False, minutes=None) -> dict:
        """起一个后台任务做停售/恢复（一键全部是 N 次请求，同步会把浏览器挂住）。"""
        # 演练模式**不改平台状态**：这里必须直接拒绝，而不是在本地记一条"停售"。
        # 否则平台上明明还在售、出价台却显示停售（2026-12-08 用户报的）。
        if self._no_platform_writes():
            return {"started": False, "total": 0,
                    "error": "演练模式不会向平台下发停售/恢复：那边仍是在售。"
                             "要真的停售，先在参数页切到实盘。"}
        if self.sell_job.get("state") == "running":
            return {"started": False, "job": self.sell_job,
                    "error": "上一次停售/恢复还没做完"}
        rows = {r.get("model"): r for r in ((self.last or {}).get("rows") or [])}
        names = [str(m).strip() for m in (models or []) if str(m).strip()] or list(rows)
        if not names:
            raise ValueError("还没有跑过一轮，拿不到模型清单")
        todo = [n for n in names
                if n in rows and bool(rows[n].get("modelEnabled", True)) != bool(enabled)]
        token = time.time()
        self.sell_job = {"state": "done" if not todo else "running", "total": len(todo),
                         "done": 0, "enabled": bool(enabled), "startedAt": token,
                         "finishedAt": token if not todo else None, "error": None,
                         "minutes": minutes, "token": token}
        self.bump()
        if not todo:
            return {"started": True, "job": self.sell_job, "total": 0}

        def worker():
            try:
                out = self.sell(todo, enabled, minutes)
                if self.sell_job.get("token") == token:
                    self.sell_job.update({"state": "done", "finishedAt": time.time(),
                                          "done": len(out.get("done") or []),
                                          "failed": out.get("failed") or []})
            except Exception as e:              # noqa: BLE001
                if self.sell_job.get("token") == token:
                    self.sell_job.update({"state": "error", "finishedAt": time.time(),
                                          "error": str(e)})
            self.bump()

        threading.Thread(target=worker, name="sell", daemon=True).start()
        return {"started": True, "job": self.sell_job, "total": len(todo)}

    def sell(self, models=None, enabled: bool = False, minutes=None) -> dict:
        """停售 / 恢复竞价。models 为空 = 对当前所有模型一键操作。

        停售会顺便记一条"停售记录"（停售那一刻的市场主力价 + 到点时间）：
        停售期间引擎只读观察，等对手的自动程序把价抬回去（或到点）就自动恢复竞价。
        """
        if self._no_platform_writes():
            raise ValueError("演练模式不改平台状态：要停售/恢复请先切到实盘")
        rows = {r.get("model"): r for r in ((self.last or {}).get("rows") or [])}
        names = [str(m).strip() for m in (models or []) if str(m).strip()] or list(rows)
        if not names:
            raise ValueError("还没有跑过一轮，拿不到模型清单")
        live = not bool(self.cfg.get("dry_run", True)) and not self.demo
        now = time.time()
        # 停多久：没指定 = 默认；0 = 一直停（until=0，只能手动恢复）；其余 = 分钟数
        pause_min = (pause_mod.DEFAULT_PAUSE_MINUTES if minutes in (None, "")
                     else max(0, int(float(minutes))))
        until = (now + pause_min * 60 if pause_min else 0.0) if not enabled else 0.0
        store = pause_mod.PauseStore(self.state)
        hub = self.get_hub()
        done, failed = [], []
        for name in names:
            r = rows.get(name) or {}
            slug, uuid = r.get("slug"), r.get("uuid")
            if not slug or not uuid:
                failed.append(name)
                continue
            if bool(r.get("modelEnabled", True)) == bool(enabled):
                continue                        # 已经是这个状态，不用打接口
            try:
                if live:
                    hub.set_model_enabled(slug, uuid, enabled)
            except Exception as e:              # noqa: BLE001
                self.log.err(f"停售/恢复 {name} 失败: {e}")
                failed.append(name)
                continue
            done.append(name)
            self.sell_job["done"] = len(done)
            self.bump()
            if enabled:
                store.drop(name)
                r.update(rowview.patch(r, {
                    "modelEnabled": True, "reason": "hold_no_change", "action": "hold",
                    "reasonKind": control.kind_for("hold_no_change"),
                    "stateLabel": control.state_label("hold_no_change"),
                    "reasonText": "刚恢复竞价：正在按当前市场重新定价",
                    **pause_mod.cleared_fields(),
                }))
            else:
                rec = pause_mod.PauseRecord(
                    model=name, slug=slug, uuid=uuid, since=now, until=until,
                    ref_pct=r.get("refPctOff"))
                store.put(rec)
                # 界面立刻要有这几项，否则要等下一轮才显示"回升进度/剩余时间"
                r.update({"modelEnabled": False, "reason": "hold_paused", "action": "hold"})
                r.update(pause_mod.row_fields(rec, r.get("refPctOff")))
                r["reasonText"] = pause_mod.status_text(rec, r.get("refPctOff"), now)
                r["reasonKind"] = control.kind_for("hold_paused")
                r["stateLabel"] = control.state_label("hold_paused")
        verb = ("恢复竞价" if enabled
                else ("停售（一直停，等你手动恢复）" if not pause_min else "停售"))
        if done:
            self.log.info(f"{verb}：{len(done)} 个模型"
                          f"（{'、'.join(done[:5])}{'…' if len(done) > 5 else ''}）")
        self.save_state()
        self.bump()
        return {"ok": True, "enabled": bool(enabled), "done": done, "failed": failed,
                "minutes": pause_min, "live": live}

    def halt_clear(self, models=None) -> dict:
        """手动解除熔断：不给模型名就一键全解，给了就只解这些。"""
        from . import safety
        out = safety.clear(self.state, models)
        self._patch_rows(out["models"],
                         reason="hold_no_change", action="hold",
                         reasonKind=control.kind_for("hold_no_change"),
                         stateLabel=control.state_label("hold_no_change"),
                         reasonText="已解除熔断：下一轮就会恢复改价",
                         halted=False, actionLabel="不动")
        if not out["freed"]:
            self.log.info("解除熔断：当前没有处于熔断的模型"
                          "（防砸价 / 让价额度用完 / 价格异常 不是熔断，下一轮会自己重判）")
        if out["freed"]:
            self.log.info(f"手动解除熔断：{out['freed']} 个模型"
                          f"（{'全部' if not models else '、'.join(out['models'][:5])}）")
        self.save_state()
        self.bump()
        return out

    def manual_unlock(self, models=None) -> dict:
        """解除手动锁（= 允许引擎按档位重新定价）。给了模型就只解这些，不给就全解。

        锁本来是 15 分钟自动过期的；这个按钮是"我不想等了"。解除之后**价格不会自己动**，
        下一轮引擎按档位锚点重算，该改才改。
        """
        now = time.time()
        store = Store(self.state)
        names = [str(m).strip() for m in (models or []) if str(m).strip()]
        if names:
            freed = [n for n in names if store.manual(n, now) is not None]
            for name in freed:
                store.drop_manual(name)
        else:
            freed = store.locked_models(now)
            store.drop_all_manual()
        self._patch_rows(freed,
                         manualUntil=None, action="hold",
                         reason=control.Reason.HOLD_NO_CHANGE.value,
                         reasonKind=control.kind_for(control.Reason.HOLD_NO_CHANGE),
                         stateLabel=control.state_label(control.Reason.HOLD_NO_CHANGE),
                         actionLabel="不动",
                         reasonText="已解除手动锁：下一轮按档位重新定价")
        self.save_state()
        self.bump()
        if freed:
            self.log.info(f"解除手动锁：{len(freed)} 个模型"
                          f"（{'、'.join(freed[:5])}{'…' if len(freed) > 5 else ''}）")
        else:
            self.log.info("解除手动锁：当前没有处于手动锁的模型")
        return {"ok": True, "freed": len(freed), "models": freed}

    def caps_clear(self, models=None) -> dict:
        """清除单独设的折扣范围：给了模型名就只清这些，不给就一键清掉全部（回到全局值）。"""
        res = self.range_clear(models)
        return {"ok": True, "cleared": res["cleared"],
                "model_max_pct_off": res["model_max_pct_off"],
                "global": self.cfg.get("max_pct_off")}

    # ---------- 跑一轮 ----------
    def run(self, live_requested: bool = False, force_dry: bool = False) -> dict:
        live = bool(live_requested) and not force_dry and not bool(self.cfg.get("dry_run", True))
        if not self.has_keys() and not self.demo:
            raise RuntimeError("还没有配置 API key")
        self.verify_key()
        with self.lock:
            t0 = time.time()
            self._partial_ts = 0.0
            engine = Engine(self.get_hub(), self.cfg, self.state, self.log,
                            on_progress=lambda rows, rep: self._publish_partial(rows, rep, live),
                            income_mark=dict(self._income), planner=self.planner)
            report = engine.run(live=live)
            if report.income_mark:
                # 每一次读数都推进起点（演练也算）：这个数就是"两次读数之间"的平均收入。
                with self._mine_lock:
                    self._income = dict(report.income_mark)
            payload = {
                "ts": time.time(),
                "mode": "live" if live else "dry",
                "live_requested": bool(live_requested),
                "rows": [r.row() for r in report.rows],
                "summary": report.summary(),
                "mismatch": report.verify.get("mismatch") or [],
                "upstreams": report.upstreams,
                "partial": False,
            }
            self.last = payload
            if report.income_mark:
                # 每一次读数都推进起点（刷新也算），所以也要落盘 ——
                # 否则重启（每次部署）后第一次刷新又会显示 —。
                # 只动这一个键：定价记忆（改价记录 / 手动锁 / 成交流水）演练时仍然零副作用。
                self.state["income"] = dict(report.income_mark)
            if live or report.income_mark:
                self.save_state()
            self.bump()                  # 新快照已就绪：立刻推给前端
            return payload

    def _publish_partial(self, rows: list, report, live: bool) -> None:
        """一轮进行中：每处理完一个模型就更新快照，前端立刻能看到新的价格。

        平台没有批量改价接口，写是一个一个发的；但界面不必等整轮结束才刷新。
        更新频率限制在 0.4s 一次，避免刷屏。
        """
        now = time.time()
        if now - getattr(self, "_partial_ts", 0.0) < 0.4:
            return
        self._partial_ts = now
        self.last = {
            "ts": now,
            "mode": "live" if live else "dry",
            "live_requested": live,
            "rows": rows,
            "summary": report.summary(),
            "mismatch": [],
            "upstreams": report.upstreams,
            "partial": True,
        }
        self.bump()

    def start_run(self, live_requested: bool = False, force_dry: bool = False) -> dict:
        if not self.has_keys() and not self.demo:
            raise RuntimeError("还没有配置 API key")
        with self._job_lock:
            if self.job.get("state") == "running":
                return {"started": False, "job": self.job}
            self.job = {"state": "running", "startedAt": time.time(), "finishedAt": None,
                        "live": bool(live_requested), "error": None}
        self.bump()                      # 「运行中」立刻可见

        def worker() -> None:
            try:
                res = self.run(live_requested=live_requested, force_dry=force_dry)
                with self._job_lock:
                    self.job.update(state="done", finishedAt=time.time(), result=res.get("summary"))
                self._fail_streak = 0
            except Exception as e:  # noqa: BLE001
                self._fail_streak += 1
                with self._job_lock:
                    self.job.update(state="error", finishedAt=time.time(), error=str(e))
                self.log.err(f"运行失败: {e}")
            finally:
                self._last_attempt = time.time()
                self.bump()              # 「跑完了」立刻可见

        threading.Thread(target=worker, name="run-once", daemon=True).start()
        return {"started": True, "job": self.job}

    # ---------- 手动改价 ----------
    def manual_ask(self, slug: str, uuid: str, pct_off: float, force: bool = False) -> dict:
        if not self.has_keys() and not self.demo:
            raise RuntimeError("还没有配置 API key")
        if not slug or not uuid:
            raise RuntimeError("缺少 slug / uuid")
        try:
            pct = round(float(pct_off), 1)
        except (TypeError, ValueError):
            raise RuntimeError("pctOff 必须是数字") from None
        if not (PCT_MIN <= pct <= PCT_MAX):
            raise RuntimeError(f"pctOff 必须在 {PCT_MIN} ~ {PCT_MAX} 之间")
        # 手动改价也要守你自己的护栏（除非显式 force）：区间 + 绝对底价
        row = next((r for r in ((self.last or {}).get("rows") or [])
                    if r.get("uuid") == uuid and r.get("slug") == slug), None) or {}
        p = resolve(self.cfg, row.get("model") or f"{slug}/{uuid}")
        forced = bool(force)
        # 护栏只有一份定义（bounds 模块）：决策路径与手动改价路径用的是同一个区间
        lim = bounds_mod.bounds(row.get("official"),
                                max_pct_off=p.get("max_pct_off"),
                                min_pct_off=p.get("min_pct_off"),
                                min_price_pct_of_official=p.get("min_price_pct_of_official"))
        if not lim.fits(pct):
            if not forced:
                raise RuntimeError(lim.explain(pct) +
                                   "；确实要越过请打开强制开关")
            self.log.warn(f"手动改价越过护栏：{lim.explain(pct)}（强制下发）")
        dry = bool(self.cfg.get("dry_run", True)) and not forced
        if not dry:
            self.get_hub().set_ask(slug, uuid, pct)
            # 模型键必须跟引擎一样是 prefix/upstreamModelId —— 以前这里写的是 slug/uuid，
            # 于是这条"手动改价"记录永远命不中真正的模型（冷却和锁定都不生效，用户看不见）。
            model_key = row.get("model") or f"{slug}/{uuid}"
            with self.lock:
                store = Store(self.state)
                store.put_model(ModelRecord(model_key, pct_off=pct, price=None,
                                            since=time.time(), reason="manual",
                                            slug=slug, uuid=uuid))
                # 手动锁：锁定期内引擎不覆盖你亲手定的价（换档位会立刻解锁）
                store.put_manual(ManualRecord(model_key, pct_off=pct, since=time.time(),
                                              until=time.time() + MANUAL_LOCK_SECONDS))
                self.save_state()
            self.log.info(f"手动改价 {model_key} -> pctOff {pct}："
                          f"锁定 {MANUAL_LOCK_SECONDS // 60} 分钟内不覆盖"
                          f"（换档位会立刻解锁）")
        else:
            self.log.info(f"手动改价 {slug}/{uuid} -> pctOff {pct}（dry-run 未下发）")
        if not dry:
            self._patch_snapshot(uuid, pct, manual_until=time.time() + MANUAL_LOCK_SECONDS)
        self.bump()
        return {"ok": True, "applied": not dry, "pctOff": pct, "dry_run": dry,
                "locked_seconds": 0 if dry else MANUAL_LOCK_SECONDS}

    def _patch_snapshot(self, uuid: str, pct: float, manual_until: Optional[float] = None) -> None:
        """手动改价后，直接把最近那次快照里这一行改掉 —— 界面不用等下一轮刷新。"""
        rows = list((self.last or {}).get("rows") or [])
        for i, row in enumerate(rows):
            if row.get("uuid") != uuid:
                continue
            official = row.get("official") or 0.0
            price = round(official * (1 - pct / 100.0), 8) if official else None
            changes = {
                "prevPctOff": row.get("myPctOff"), "myPctOff": pct, "myPrice": price,
                "targetPctOff": pct, "targetPrice": price, "written": True,
                "deltaPp": round(pct - (row.get("myPctOff") or pct), 1),
            }
            if manual_until is not None:
                # 状态也要跟着变：手动锁是一段持续状态，界面靠 reason 派生 stateLabel
                changes.update({
                    "reason": control.Reason.HOLD_MANUAL.value,
                    "reasonKind": control.kind_for(control.Reason.HOLD_MANUAL),
                    "stateLabel": control.state_label(control.Reason.HOLD_MANUAL),
                    "actionLabel": control.short_label(control.Reason.HOLD_MANUAL),
                    "action": "hold",
                    "reasonText": f"手动价 {pct}%，锁定中不覆盖",
                    "manualUntil": manual_until,
                })
            rows[i] = rowview.patch(row, changes)
            if self.last is not None:
                self.last = {**self.last, "rows": rows, "ts": time.time()}
            return

    # ---------- 我自己的数据：余额 / 收益 / 我的报价（5 秒）------------------

    def refresh_pool(self) -> dict:
        """只读一次 `/publisher/pool`（**在售数的唯一来源**），3 秒一次。

        `routable` 就是"扣自己"用的 k，也是界面上「在售」那个数。额度在烧，
        隔几秒就可能差几个号 —— 只读这一个接口很便宜（一条小请求），
        余额 / 我的报价仍然走 `refresh_mine`（每 2 拍一次，含各 upstream 的 asks）。
        """
        try:
            pool = self.get_hub().pool() or {}
        except Exception as e:            # noqa: BLE001
            self.log.warn(f"读账号池失败（沿用在售数）: {type(e).__name__}: {e}")
            return (self.mine.get("pool") or {})
        now = time.time()
        with self.lock:
            if pool != (self.mine.get("pool") or {}):
                self.mine = {**self.mine, "pool": pool, "ts": now, "error": ""}
                self.bump()
        return pool

    def refresh_mine(self, cfg: dict | None = None, pool: dict | None = None) -> dict:
        """读一次"我自己的数据"：余额/收益 + 我每个 upstream 的报价。

        返回给界面的那份（`/api/mine`）。余额读数同时推进收入速率。
        `pool` = 调用方刚读过的那一份账号池（避免同一拍读两次）。
        """
        hub = self.get_hub()
        pool = pool or hub.pool() or {}
        asks: dict = {}
        ask_rows: dict = {}
        for u in (pool.get("upstreams") or []):
            slug = u.get("upstreamSlug")
            if not slug or not (u.get("total") or 0) > 0:
                continue
            try:
                tab = hub.upstream_asks(slug) or {}
            except Exception:  # noqa: BLE001  一个 upstream 失败不影响别的
                continue
            rows = [r for r in (tab.get("asks") or [])
                    if isinstance(r, dict) and r.get("upstreamCatalogModelId")]
            ask_rows[slug] = {r["upstreamCatalogModelId"]: r for r in rows}
            asks[slug] = {r["upstreamCatalogModelId"]: r.get("pctOff") for r in rows}
        now = time.time()
        inc = self._advance_income(pool, now)
        with self.lock:
            changed = (pool != self.mine.get("pool")) or (asks != self.mine.get("asks"))
            self.mine = {"ts": now, "pool": pool, "asks": asks, "ask_rows": ask_rows,
                         "error": ""}
            snap = {"ts": now, "balances": pool.get("balances") or {},
                    "upstreams": pool.get("upstreams") or [], "totals": pool.get("totals") or {},
                    "asks": asks, "income": inc}
        # 账号池的剩余积分要读账号行（两页）；30 秒一次就够，额度变化没这么快。
        snap["accounts"] = self.refresh_accounts(summary=pool)
        if changed:
            self._patch_my_prices(asks)
            self.bump()
        return snap

    def analytics(self, window: str = "24h", force: bool = False,
                  upstream: str = "") -> dict:
        """分析面板：平台按模型给的四窗口数据 + 当前挂单位置 + 在架账号与额度。

        平台服务端缓存 ~2 分钟，这里再缓存 60 秒 —— 面板切窗口/切模型都不该打接口。
        `force=True`（用户点刷新）跳过本地缓存。
        读失败时保留上一份（面板继续显示旧数据，比整块空着有用），并在 error 里说明。
        """
        window = window if window in analysis_mod.WINDOWS else "24h"
        now = time.time()
        fresh = now - float(self._analytics.get("ts") or 0.0) <= 60.0
        error = str(self._analytics.get("error") or "")
        if force or not fresh or not self._analytics.get("data"):
            hub = self.get_hub()
            read = getattr(hub, "analytics", None)
            try:
                if not callable(read):
                    raise RuntimeError("当前数据源不支持 /publisher/analytics")
                data = read() or {}
                pool = {}
                try:
                    pool = hub.pool() or {}
                except Exception as e:        # noqa: BLE001
                    self.log.warn(f"读账号池失败（面板沿用上一份）: {type(e).__name__}: {e}")
                self._analytics = {"ts": now, "data": data,
                                   "pool": pool or (self._analytics.get("pool") or {}),
                                   "error": ""}
                error = ""
            except Exception as e:            # noqa: BLE001
                error = f"{type(e).__name__}: {e}"
                self.log.warn(f"读分析数据失败（面板保留上一份）: {error}")
        payload = self._analytics.get("data") or {}
        live = {str(r.get("model")): r
                for r in ((self.last or {}).get("rows") or []) if r.get("model")}
        # 在售/额度：优先用面板自己读到的那一份，没有再退回界面上已缓存的那份
        pool = self._analytics.get("pool") or {}
        if not pool.get("upstreams"):
            pool = self.mine.get("pool") or {}
        capacity = {str(u.get("upstreamSlug")): {"onsale": u.get("routable"),
                                                 "quota": u.get("avgRemainingPct")}
                    for u in (pool.get("upstreams") or [])}
        rows = analysis_mod.models(payload, window, live, capacity)
        if upstream:
            # 只看一个平台：平台的 totals 是全局的，不能拿来当这个平台的合计，
            # 所以合计从筛出来的逐模型行汇总（同一口径）。
            rows = [r for r in rows if r.get("upstream") == upstream]
            totals = analysis_mod.summary(None, window, rows)
        else:
            totals = analysis_mod.summary(payload, window, rows)
        return {"ok": True, "ts": now, "window": window, "error": error,
                "upstream": upstream or None,
                "totals": totals, "models": rows}

    def analysis_timeline(self, model: str = "", hours: float = 6.0,
                          upstream: str = "") -> dict:
        """一个模型（或全部模型合计）的时间线 —— 直接读决策日志，不额外打接口。

        日志里每个 decision 行都带着当时的成交笔数 / 我的价 / 市场最低价 / 对手家数，
        所以这里能回答「销量掉的那几个小时，市场在干什么」。只读、增量读尾巴。
        """
        try:
            hours = max(0.2, min(48.0, float(hours or 6.0)))
        except (TypeError, ValueError):
            hours = 6.0
        self.timeline.poll()
        prefix = self._prefix_of(upstream) if upstream else ""
        if model:
            rows = self.timeline.series(model, hours)
        else:
            rows = self.timeline.aggregate(hours, prefix=prefix)
        models = self.timeline.models()
        if prefix:
            models = [m for m in models
                      if str(m.get("model") or "").startswith(prefix + "/")]
        return {"ok": True, "ts": time.time(), "hours": hours,
                "model": model or None, "upstream": upstream or None,
                "coverage": self.timeline.coverage,
                "rows": rows, "models": models}

    def refresh_accounts(self, force: bool = False, summary: dict | None = None) -> dict:
        """读一次账号池并聚合：账号数 / 在售 / 有效 / 失效 / 耗尽 + 各类剩余积分。

        为什么不是每次 tick 都读：`/publisher/providers` 一页只给 100 个账号，
        我 115 个账号要两页（14KB gzip），每 30 秒一次 ≈ 4 次/分钟。额度变化没这么快，
        但「清除失效」和用户点「刷新」时要立刻看到结果 -> `force=True`。

        `summary` 是 `/publisher/pool` 的原始返回（计数用它，平台口径为准）。
        """
        now = time.time()
        cached = self._acct.get("agg") or pool_mod.empty(now)
        if not force and self._acct.get("ts") and now - float(self._acct["ts"]) < ACCOUNTS_TTL:
            return cached
        if not self.has_keys() and self.hub is None:
            return cached
        summary = summary if summary is not None else (self.mine.get("pool") or {})
        hub = self.get_hub()
        try:
            rows = hub.providers_all()
        except Exception as e:  # noqa: BLE001  账号池读不到不该影响调价 / 界面其它部分
            self._acct["error"] = f"{type(e).__name__}: {e}"
            if not cached.get("total"):
                self.log.warn(f"账号池读取失败（{type(e).__name__}: {e}），继续用上一次的数")
            return cached
        # 剩余积分必须按**全部额度窗口**算：账号行只有其中一个窗口的读数
        # （2026-12-02 线上：574 个账号只算一个 = 47 万，实际 155 万）
        windows = None
        ids = [r.get("id") for r in rows if isinstance(r, dict) and r.get("id")]
        if ids:
            try:
                windows = hub.usage_windows(ids)
            except Exception as e:  # noqa: BLE001
                self.log.warn(f"读额度窗口失败（这一轮剩余积分只按单窗口算，会偏小）: "
                              f"{type(e).__name__}: {e}")
        agg = pool_mod.aggregate(rows, summary or None, now, windows=windows)
        # 每个账号各自的计数 + 剩余积分（弹窗「点开看每个账户」用；不额外发请求）
        # 计数要用**该账号自己的平台摘要**（/publisher/pool 的 upstreams/totals）：
        # 账号行里的 drainedUntil 是"窗口重置时刻"，和平台判定的 routable 不一致
        # （2026-12-09 实测：行说 11 个耗尽，平台说 11 个在售），两套口径一混，
        # 「各账户之和」就对不上「总量」。
        per: dict = {}
        by_acct: dict = {}
        primary = (accounts_mod.accounts(self.cfg) or [("", "")])[0][0]
        pool_by_acct = {str(p.get("id") or ""): (p.get("pool") or {})
                        for p in self._account_pools(summary)}
        for r in rows:
            if isinstance(r, dict):
                by_acct.setdefault(str(r.get("_acct") or primary), []).append(r)
        for acct, sub in by_acct.items():
            one = pool_mod.aggregate(sub, pool_by_acct.get(acct) or None, now,
                                     windows=windows)
            per[acct] = {
                "counts": {k: one.get(k) for k in ("total", "onsale", "valid", "invalid",
                                                   "drained", "cooling", "unchecked")},
                "remaining": (one.get("remaining") or {}).get("all"),
                "limit": (one.get("limit") or {}).get("all"),
                "pct": (one.get("pct") or {}).get("all"),
            }
        old = self._acct.get("agg") or {}
        changed = any(old.get(k) != agg.get(k)
                      for k in ("total", "onsale", "valid", "invalid", "drained", "remaining"))
        self._acct = {"ts": now, "agg": agg, "per": per, "error": ""}
        if changed:
            self.bump()
        return agg

    def _patch_my_prices(self, asks: dict) -> None:
        """平台上「我的报价」变了（比如你在官方后台改的）-> 立刻改到行上。

        只改「我的价」这几个字段：目标价 / 原因 / 决策都属于上一轮，不能跟着变。
        """
        last = self.last
        if not last:
            return
        rows = list(last.get("rows") or [])
        touched = False
        for i, row in enumerate(rows):
            pct = (asks.get(row.get("slug")) or {}).get(row.get("uuid"))
            if pct is None:
                continue
            try:
                pct = round(float(pct), 1)
            except (TypeError, ValueError):
                continue
            if row.get("myPctOff") is not None and abs(float(row["myPctOff"]) - pct) < 1e-9:
                continue
            official = row.get("official")
            price = round(float(official) * (1 - pct / 100.0), 8) if official else None
            rows[i] = rowview.patch(row, {"myPctOff": pct, "myPrice": price})
            touched = True
        if touched:
            self.last = {**last, "rows": rows}

    # ---------- 挂单与决策：撮合簿 3 秒一看 ---------------------------------
    def _desk_loop(self) -> None:
        """把「挂单与决策」这两页的数据刷到最新：撮合簿 3 秒，余额/我的报价 6 秒。

        实时**只做这两页**：决策用的对手簿就在 `/catalog` 的 `pricePointsIn`
        （[价, 家数]）。"全市场"那页看的是公开接口，手动刷新就够 —— 不值得后台
        2 秒一次烧额度（那是 30 次/分钟）。
        """
        n = 0
        fails = 0
        while not self._desk_stop.is_set():
            if self._realtime():
                # 实时定价自己读撮合簿并维护行表；这条只等开关变回去
                self._desk_stop.wait(2.0)
                continue
            cfg = dict(self.cfg)
            if self.demo or not self.has_keys():
                self._desk_stop.wait(10.0)
                continue
            try:
                # 在售数（在售 = 扣自己用的 k）6 秒一次就够；每拍读会把额度顶满（见 session 注释）
                pool = self.refresh_pool() if n % 2 == 0 else (self.mine.get("pool") or {})
                if n % MINE_EVERY == 0:
                    self.refresh_mine(cfg, pool=pool)  # 余额 / 我的报价（顺带推进收入速率）
                cards = self.get_hub().catalog()  # 决策的那本簿
                self._desk["ticks"] += 1
                self._desk["ts"] = time.time()
                self._desk["error"] = ""
                if self._refresh_desk(cards):
                    self._desk["patched"] += 1
                n += 1
                fails = 0
            except Exception as e:  # noqa: BLE001
                fails += 1
                if fails == 1:
                    self.log.warn(f"挂单/决策数据刷新失败（{type(e).__name__}: {e}），继续重试")
            self._desk_stop.wait(min(30.0, DESK_POLL * min(fails + 1, 6)))

    def _refresh_desk(self, cards) -> bool:
        """用刚读到的撮合簿，把决策页每一行的**市场数字**刷成最新的。

        只改市场侧（最低价 / 档数 / 卖家数 / 主力价 …）：目标价、原因、动作都属于
        上一轮决策，绝不能在这里变 —— 那会变成"没跑一轮却偷偷改了决策"。
        """
        last = self.last
        if not last or not cards:
            return False
        index: dict = {}
        for card in cards:
            slug = card.get("slug") if isinstance(card, dict) else None
            if not slug:
                continue
            by_uuid, by_upid = {}, {}
            for m in card.get("models") or []:
                if not isinstance(m, dict):
                    continue
                if m.get("id"):
                    by_uuid[m["id"]] = m
                if m.get("upstreamModelId"):
                    by_upid[m["upstreamModelId"]] = m
            index[slug] = (by_uuid, by_upid)
        pool = self.mine.get("pool") or {}
        live = {u.get("upstreamSlug"): u.get("routable") for u in (pool.get("upstreams") or [])}
        total = {u.get("upstreamSlug"): u.get("total") for u in (pool.get("upstreams") or [])}
        ask_rows = self.mine.get("ask_rows") or {}
        sus = float((self.cfg.get("suspicious_price_pct_of_official") or 0.0) or 0.0)
        rows = list(last.get("rows") or [])
        store = Store(self.state)
        touched = False
        for i, row in enumerate(rows):
            slug, uuid = row.get("slug"), row.get("uuid")
            by_uuid, by_upid = index.get(slug) or ({}, {})
            card = by_uuid.get(uuid) or by_upid.get(str(row.get("model") or "").split("/")[-1])
            ask = (ask_rows.get(slug) or {}).get(uuid)
            if not card or not ask:
                continue
            # 这一刷新也要和"决策那一拍"用同一套口径：同一个 k（在售数）、
            # 同一份"写价前的档位家数"。否则每 7 秒刷一次，主力价/对方家数会被另一套
            # k（在售数）重算一遍 —— 界面上一行里两个数互相打架（2026-12-02）。
            model_key = str(row.get("model") or "")
            rec = store.model(model_key)
            mine_age = None
            if rec is not None and rec.since:
                mine_age = max(0.0, time.time() - float(rec.since))
            try:
                facts = sensing.build(
                    ask, card, None, model_key,
                    my_live=live.get(slug), also_mine=(row.get("myPctOff"),),
                    my_total=total.get(slug), sus_pct=sus, sales={},
                    mine_age=mine_age,
                    prev_tier=(rec.tier if rec is not None else None),
                    prev_tier_pct=(rec.pct_off if rec is not None else None))
            except Exception:  # noqa: BLE001  一行的簿畸形不该拖垮整页
                continue
            if facts is None:
                continue
            official = row.get("official")
            changes = {
                "floor": facts.floor,
                "floorPctOff": (round(100 * (1 - facts.floor / official), 2)
                                if (official and facts.floor) else None),
                "floorUnits": facts.floor_units,
                "depth": facts.depth_below,
                "sellers": facts.sellers,
                "refPrice": facts.ref_price,
                "refUnits": facts.ref_units,
                "thinUnits": facts.thin_units,
                "dumping": facts.market_flag == "dump",
                # 「同价对手 / 簿里有没有我」也一起刷：它们是同一本簿算出来的，
                # 只刷新市价会让一行里两个数来自两本不同的簿（这就是"数互相打架"的来源）。
                "rivalsAtMine": facts.rivals_at_mine,
                "bookSynced": facts.book_synced,
                "myUnits": int(facts.removed or 0),
                # 「在售」是扣自己用的 k，每拍都可能变（账号在烧额度）—— 一并刷到行上。
                # 读不到就保留上一份（不把已知的数刷成「—」）。
                "onsaleUnits": (None if live.get(slug) is None else int(live[slug])),
            }
            if changes["onsaleUnits"] is None:
                changes.pop("onsaleUnits")
            if all(row.get(k) == v for k, v in changes.items()):
                continue
            rows[i] = rowview.patch(row, changes)
            touched = True
        if touched:
            self.last = {**last, "rows": rows}
            self.bump()
        return touched

    # ---------- 后台自动 ----------
    def _auto_loop(self) -> None:
        while True:
            try:
                if self._realtime():
                    # 实时定价接管了周期性行为；这里只等开关变回去
                    self._wake.wait(2.0)
                    self._wake.clear()
                    continue
                interval = max(60, int(self.cfg.get("interval_seconds") or 300))
                backoff = interval * min(2 ** max(0, self._fail_streak - 1), 8) if self._fail_streak else interval
                if (self.cfg.get("auto_run") and self.has_keys()
                        and time.time() - self._last_attempt >= backoff
                        and self.job.get("state") != "running"):
                    self.start_run(live_requested=not bool(self.cfg.get("dry_run", True)))
            except Exception:  # noqa: BLE001
                pass
            self._wake.wait(2.0)
            self._wake.clear()

    # ---------- 停售期间的主动探测 ----------
    def _pause_loop(self) -> None:
        """停售期间每 PAUSE_PROBE 秒探一次市场：价一回来就立刻恢复竞价。

        为什么单独一个线程：主循环默认 5 分钟一轮，停售 1~5 分钟的窗口里
        等主循环再判断就太慢了（等于停售时长实际上翻倍）。
        这个线程只用 1 次 /catalog 请求（没有别的开销），没有停售任务时纯睡觉。
        """
        while True:
            try:
                if self._realtime():
                    time.sleep(2.0)           # 实时定价每拍都在判停售，不需要这条
                    continue
                self.probe_paused()
            except Exception:                     # noqa: BLE001
                pass
            time.sleep(PAUSE_PROBE)

    def probe_paused(self) -> dict:
        """停售的模型：市场回升够了、或停售时长到点 -> 立刻恢复 + 重新定价。

        判定本身在 pause.should_resume（全系统唯一一份），这里只负责打接口与更新快照。
        """
        store = pause_mod.PauseStore(self.state)
        if not store or self.job.get("state") == "running":
            return {"resumed": []}
        if self._no_platform_writes():
            # 演练模式一个字节都没发给平台，这些记录全是假的（平台上一直是在售）。
            # 留着就会让出价台一直显示"停售"，与平台自相矛盾（2026-12-08）。
            names = store.models()
            for name in names:
                store.drop(name)
            self.save_state()
            self._update_rows(names, enabled=True)
            self.log.warn(f"演练模式：作废 {len(names)} 条停售记录"
                          f"（平台从未被关过，仍是在售）")
            self.bump()
            return {"resumed": []}
        hub = self.get_hub()
        try:
            cards = hub.catalog()
        except Exception as e:                    # noqa: BLE001
            self.log.warn(f"停售探测：读目录失败（下一轮再试）: {e}")
            return {"resumed": []}
        by_uuid, by_upid = Engine._card_index(cards)
        now = time.time()
        # 市场快照必须**扣掉我自己**：平台把我们的每个在架账号都算一个卖家，
        # 不扣的话"主力价回升了没"其实是在拿我自己的价跟自己比。
        live = {u.get("upstreamSlug"): u.get("routable")
                for u in ((self.mine.get("pool") or {}).get("upstreams") or [])}
        my_asks = self.mine.get("asks") or {}
        resumed, waiting, blocked = [], [], []
        for name, rec in store.items():
            card = by_uuid.get(rec.uuid) or by_upid.get(name.rsplit("/", 1)[-1])
            official = _official_of(cards, rec.uuid) or 0.0
            my_pct = (my_asks.get(rec.slug) or {}).get(rec.uuid)
            ref_pct = Engine._market_snapshot(
                card, official, my_pct=my_pct, my_live=live.get(rec.slug))[0]
            ok, why = pause_mod.should_resume(rec, ref_pct, now)
            if not ok:
                waiting.append(name)
                continue
            try:
                if not bool(self.cfg.get("dry_run", True)) and not self.demo:
                    hub.set_model_enabled(rec.slug, rec.uuid, True)
            except Exception as e:                # noqa: BLE001
                # 「不在本套餐里」= 永久条件：记进 blocked，别再每 20 秒重试一次
                # （以前这条 error 每轮刷 4 条、记录永远删不掉）。
                if is_not_served(e):
                    store.put(pause_mod.mark_not_served(rec))
                    blocked.append(name)
                    self.log.warn(f"  {name}: 平台说这个模型不在本账号套餐里，"
                                  f"已停止自动恢复（换套餐后手动点「立即恢复」）")
                    continue
                self.log.err(f"停售探测：恢复 {name} 失败 {e}")
                continue
            store.drop(name)
            resumed.append(name)
            self.log.info(f"  {name}: 自动恢复竞价 —— {why}")
        if resumed or blocked:
            self.save_state()
        if resumed:
            self._update_rows(resumed, enabled=True)
            self.bump()
            # 恢复之后立刻按当前市场重新定价（不等主循环那一轮）
            if not bool(self.cfg.get("dry_run", True)) and not self.demo:
                self.start_run(live_requested=True)
        return {"resumed": resumed, "waiting": waiting, "blocked": blocked}

    def _update_rows(self, models, enabled: bool) -> None:
        """把界面上的行立刻改成新状态（不等下一轮）。"""
        if not self.last:
            return
        names = set(models)
        rows = []
        for r in self.last.get("rows") or []:
            if r.get("model") in names:
                code = "hold_no_change" if enabled else "hold_paused"
                changes = {"modelEnabled": bool(enabled), "action": "hold",
                           "reason": code,
                           "reasonKind": control.kind_for(code),
                           "stateLabel": control.state_label(code),
                           "actionLabel": control.short_label(code),
                           "reasonText": ("刚恢复竞价：正在按当前市场重新定价" if enabled
                                          else "已停售")}
                if enabled:
                    changes.update(pause_mod.cleared_fields())
                r = rowview.patch(r, changes)
            rows.append(r)
        self.last = {**self.last, "rows": rows, "ts": time.time()}

    def ai_status(self) -> dict:
        """给界面用：AI 开没开、上次问到没、多少个模型有 AI 目标。

        读数一律来自 state 里的 `ai` 面板（引擎写完就落盘），不依赖某个 Engine 实例。
        """
        cfg = self.cfg
        usable, why = ai_mod.ready(cfg)
        on, _ = ai_mod.configured(cfg)
        st = self.planner.status()
        panel = Store(self.state).ai_panel()
        items = panel.get("items") or {}
        now = time.time()
        fresh = sum(1 for _m, r in items.items()
                    if now - float((r or {}).get("at") or 0.0) <= ai_mod.TTL_SECONDS)
        job = self.ai_job or {}
        return {"enabled": on, "usable": usable, "reason": "" if usable else why,
                "model": str(cfg.get("ai_model") or ""),
                "prompt": ai_mod.objective(cfg),
                "thinking": str(cfg.get("ai_thinking") or "default"),
                "at": st["at"] or panel.get("at") or None,
                "age": st["age"],
                "degraded": bool(st["degraded"]),
                "error": st["error"] or str(panel.get("err") or ""),
                "note": st.get("note") or "",
                "count": st["count"] or fresh, "busy": st["busy"],
                "busyFor": st.get("busyFor"),
                "job": job.get("state") or "idle",
                "jobTotal": job.get("total") or 0,
                "jobError": job.get("error") or ""}

    @staticmethod
    def _ai_card(row: dict) -> dict:
        """快照里的一行 -> 喂给大模型的一行（退化版：引擎那边还没见过这一行时才用）。"""
        depth = int(row.get("depth") or 0)
        # 快照里没有"比我便宜几家"：知道有几档更便宜时，拿最低档的家数当合理下界。
        below = 0 if depth <= 0 else int(row.get("floorUnits") or 1)
        mine = int(row.get("myUnits") or 0)
        sales = row.get("farmSales")
        return {"model": row.get("model"), "my": row.get("myPctOff"), "myAge": None,
                "ref": row.get("refPctOff"), "refUnits": row.get("refUnits") or 0,
                "floor": row.get("floorPctOff"), "floorUnits": row.get("floorUnits") or 0,
                "below": below, "pressed": ai_mod.press_label(below, mine), "mine": mine,
                "per100": row.get("salesPer100"),
                "perHour": (round(float(sales) * 2.0, 1)
                            if isinstance(sales, (int, float)) else None),
                "win": 1800,
                "sellers": row.get("sellers") or 0,
                "sales": sales, "lastSaleAgo": row.get("lastSaleAgo"),
                "hist": row.get("learned") or "",
                "lo": row.get("minPctOff"), "hi": row.get("maxPctOff"),
                "strategy": row.get("strategyLabel") or ""}

    def ai_decide(self, models=None) -> dict:
        """「立即决策」：让大模型现在就对这几行重新出价，然后立刻跑一拍把价跟上。

        和定时刷新的区别只有两点：**不管**「2 分钟一次」的间隔，也不看
        「行情没变就跳过」的指纹 —— 用户点了就是要现在。护栏照旧（AI 只换锚点）。
        """
        on, why = ai_mod.configured(self.cfg)
        if not on:
            raise RuntimeError(why)
        if (self.ai_job or {}).get("state") == "running":
            raise RuntimeError("上一次「立即决策」还没做完")
        rows = [r for r in ((self.last or {}).get("rows") or [])
                if r.get("model") and r.get("myPctOff") is not None]
        want = [str(m).strip() for m in (models or []) if str(m).strip()]
        if want:
            keep = set(want)
            rows = [r for r in rows if r.get("model") in keep]
        if not rows:
            raise RuntimeError("没有可决策的模型：先点一次「刷新」把行情读回来")
        # 优先用引擎算好的完整卡片（含对手簿 / 我挂多久 / 成交），
        # 只有引擎那边还没见过这一行时才退回快照拼一张。
        known = {m: c for m, c in self.planner.known(want).items()
                 if c.get("my") is not None}
        cards = {r["model"]: known.get(r["model"]) or self._ai_card(r) for r in rows}

        token = time.time()
        self.ai_job = {"state": "running", "total": len(cards), "startedAt": token,
                       "finishedAt": None, "error": None, "token": token}
        self.bump()

        def worker():
            try:
                ok = self.planner.refresh(cards, time.time(), wait=True, force=True,
                                          budget=JOB_AI_BUDGET_SECONDS)
                if not ok:
                    st = self.planner.status()
                    raise RuntimeError(st.get("error") or st.get("note")
                                       or "大模型没有给出决策")
                targets = {m: t.pct_off for m, t in self.planner.targets().items()
                           if m in cards}
                self.log.info(f"立即决策：AI 给了 {len(targets)} 个模型的目标价"
                              f"（{'、'.join(list(targets)[:5])}"
                              f"{'…' if len(targets) > 5 else ''}）")
                # 实时模式下一拍（≤3 秒）就会用上新的目标；整轮模式要手动踢一轮。
                if not self._realtime():
                    self.start_run(live_requested=True)
                if self.ai_job.get("token") == token:
                    self.ai_job.update(state="done", finishedAt=time.time())
            except Exception as e:            # noqa: BLE001
                self.log.warn(f"立即决策失败（价格照旧）：{e}")
                if self.ai_job.get("token") == token:
                    self.ai_job.update(state="error", finishedAt=time.time(),
                                       error=str(e)[:200])
            finally:
                self.bump()

        threading.Thread(target=worker, name="ai-decide", daemon=True).start()
        return {"started": True, "job": dict(self.ai_job), "models": list(cards)}

    def status(self) -> dict:
        last = self.last or {}
        interval = max(60, int(self.cfg.get("interval_seconds") or 300))
        realtime = self._realtime()
        auto = (not realtime) and bool(self.cfg.get("auto_run")) and self.has_keys()
        running = self.job.get("state") == "running"
        next_in = None
        next_at = None
        if auto and not running:
            # 倒计时 = "距下一次自动跑还有多久"（从上一轮跑完算起，和 _auto_loop 的判据一致）
            due = (self._last_attempt or time.time()) + interval
            next_at = due
            next_in = max(0, int(due - time.time()))
        mine_ts = float(self.mine.get("ts") or 0.0)
        session_stats = self.session.snapshot() if self.session is not None else None
        if realtime and session_stats:
            # 实时模式下 desk/mine 两条老循环不跑；数据的"多新"以 session 的读为准，
            # 否则界面上"数据 3 分钟前"会一直涨，看起来像卡住了。
            desk_ts = session_stats.get("catalogAt") or None
            mine_ts = float(session_stats.get("mineAt") or 0.0)
        else:
            desk_ts = self._desk.get("ts") or None
        return {
            "ok": True, "version": VERSION, "demo": self.demo,
            "rev": self.rev,
            "configPath": str(self.config_path.resolve()),
            "dataDir": str(DATA_DIR.resolve()),
            "hasKey": self.has_keys() or self.demo,
            "keyMasked": mask_key(self.api_keys()[0] if self.api_keys() else ""),
            "keyCount": len(self.api_keys()),
            "dryRun": bool(self.cfg.get("dry_run", True)),
            "autoRun": bool(self.cfg.get("auto_run")),
            "intervalSeconds": interval,
            "realtime": realtime,
            "realtimeStats": session_stats,
            # 平台调用量 / 每分钟节奏 / 429 次数：排查"数据变慢"先看这三个数
            # （多账号时是各账号之和；限速上限也是各账号之和）
            "apiCalls": getattr(self.get_hub(), "calls", 0) if self.has_keys() else 0,
            "apiPerMin": (getattr(getattr(self.get_hub(), "limiter", None), "used", lambda: 0)()
                          if self.has_keys() else 0),
            "apiCap": (getattr(getattr(self.get_hub(), "limiter", None), "per_minute", 0)
                       if self.has_keys() else 0),
            "rateLimited": getattr(self.get_hub(), "rate_limited", 0) if self.has_keys() else 0,
            "nextRunIn": next_in,
            "nextRunAt": next_at,
            "lastRunAt": last.get("ts"),
            "running": running,
            # 我自己的数据（5 秒一刷）：余额 / 收益 / 收入速率 / 数据有多新
            "balances": ((self.mine.get("pool") or {}).get("balances") or {}),
            "income": income_mod.fields(self._income),
            "mineTs": mine_ts or None,
            "mineAge": round(time.time() - mine_ts, 1) if mine_ts else None,
            # 挂单/决策的撮合簿刷新情况（几秒前读过、读了几次、改过几轮）
            "deskTs": desk_ts,
            "deskAge": round(time.time() - desk_ts, 1) if desk_ts else None,
            "deskTicks": (session_stats["stats"]["ticks"] if realtime and session_stats
                          else self._desk.get("ticks", 0)),
            "deskPatched": self._desk.get("patched", 0),
            # 账号池：账号数量 / 在售 / 有效 / 失效 / 耗尽 + 各类剩余积分
            "accounts": self._acct.get("agg") or pool_mod.empty(),
            # 每个平台账号的明细：状态条上的余额/账号/积分/周期收入都是它们的**总和**
            "perAccount": self.per_account(),
            "accountsAge": (round(time.time() - self._acct["ts"], 1)
                            if self._acct.get("ts") else None),
            # 平台切换器：slug / 前缀 / 模型数 / 当前卖法（多平台各认各的）
            # AI 决策：开没开 / 上次问到没 / 多少模型有目标（大模型是我们外部依赖）
            "ai": self.ai_status(),
            "upstreams": self.platforms(),
            "job": self.job.get("state"),
            "lastMode": last.get("mode"),
            "lastTs": last.get("ts"),
            "lastSummary": last.get("summary"),
            "failStreak": self._fail_streak,
            "sell": self.sell_job,
            "seq": self.seq,
        }


CONSOLE: Console | None = None
TOKEN: str = ""


class Server(ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request, client_address):
        import sys
        exc = sys.exc_info()[1]
        if isinstance(exc, (ConnectionAbortedError, ConnectionResetError, BrokenPipeError, TimeoutError)):
            return          # 浏览器关掉 SSE / 页面时会有这种噪音，忽略
        super().handle_error(request, client_address)


class Handler(BaseHTTPRequestHandler):
    server_version = f"inferhub-console/{VERSION}"

    # ---------- helpers ----------
    def log_message(self, fmt, *args):
        pass

    def _send(self, code: int, body: bytes, ctype: str = "application/json; charset=utf-8", extra=None):
        try:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            for k, v in (extra or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionAbortedError, ConnectionResetError, OSError):
            self.close_connection = True

    def _json(self, obj, code: int = 200):
        self._send(code, json.dumps(obj, ensure_ascii=False).encode("utf-8"))

    def _err(self, code: int, msg: str):
        self._json({"error": msg}, code)

    def _body(self) -> dict:
        n = int(self.headers.get("Content-Length") or 0)
        if not n:
            return {}
        try:
            return json.loads(self.rfile.read(n).decode("utf-8") or "{}")
        except json.JSONDecodeError:
            return {}

    def _authorized(self, q: dict) -> bool:
        if not TOKEN:
            return True
        got = self.headers.get("X-Token") or ""
        if not got:
            auth = self.headers.get("Authorization") or ""
            if auth.lower().startswith("bearer "):
                got = auth[7:].strip()
        if not got:
            got = (q.get("token") or [""])[0]
        return secrets.compare_digest(str(got), TOKEN)

    def _guard(self, fn):
        try:
            return fn()
        except (RuntimeError, ValueError) as e:
            return self._err(400, str(e))
        except ApiError as e:
            return self._err(502, f"上游接口错误: {e}")
        except Exception as e:  # noqa: BLE001
            traceback.print_exc()
            return self._err(500, f"{type(e).__name__}: {e}")

    # ---------- routes ----------
    def do_GET(self):
        u = urllib.parse.urlparse(self.path)
        path, q = u.path, urllib.parse.parse_qs(u.query)
        try:
            if not path.startswith("/api/"):
                return self._static(path)
            if not self._authorized(q):
                return self._err(401, "需要访问 token")
            if path == "/api/status":
                return self._json(CONSOLE.status())
            if path == "/api/job":
                return self._json(CONSOLE.job)
            if path == "/api/schema":
                return self._json({**schema(),
                                   "grid": {"min": PCT_MIN, "max": PCT_MAX, "tick": TICK_PP}})
            if path == "/api/market":
                force = (q.get("force") or ["0"])[0] in ("1", "true", "yes")
                return self._json(CONSOLE.public_market(force=force, wait=40.0 if force else 0.0))
            if path == "/api/verify":
                return self._guard(lambda: self._json(CONSOLE.verify_key(force=True)))
            if path == "/api/config":
                return self._json(CONSOLE.public_cfg())
            if path == "/api/snapshot":
                want = (q.get("rev") or [""])[0]
                if want.isdigit() and int(want) == int(getattr(CONSOLE, "rev", -1)):
                    return self._not_modified()      # 没变化：304，连 26KB 都不发
                return self._json(CONSOLE.snapshot_payload())
            if path == "/api/mine":
                return self._json(CONSOLE.refresh_mine())         # GET = 立刻刷一次
            if path == "/api/analysis":
                return self._json(CONSOLE.analytics((q.get("window") or ["24h"])[0],
                                                    force=(q.get("force") or [""])[0] in ("1", "true"),
                                                    upstream=(q.get("upstream") or [""])[0]))
            if path == "/api/analysis/timeline":
                return self._json(CONSOLE.analysis_timeline(
                    (q.get("model") or [""])[0],
                    (q.get("hours") or ["6"])[0],
                    (q.get("upstream") or [""])[0]))
            if path == "/api/accounts":
                return self._json(CONSOLE.accounts((q.get("slug") or [""])[0]))
            if path == "/api/logs":
                return self._json(CONSOLE.logs(int((q.get("since") or ["0"])[0])))
            if path == "/api/events":
                return self._sse(int((q.get("since") or ["0"])[0]),
                                 int((q.get("rev") or ["0"])[0]))
            if path == "/api/health":
                return self._json({"ok": True, "version": VERSION})
            return self._err(404, f"未知接口 {path}")
        except Exception as e:  # noqa: BLE001
            traceback.print_exc()
            return self._err(500, f"{type(e).__name__}: {e}")

    def do_POST(self):
        path = urllib.parse.urlparse(self.path).path
        q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
        if not self._authorized(q):
            return self._err(401, "需要访问 token")
        body = self._body()

        def handle():
            if path == "/api/run":
                return self._json(CONSOLE.start_run(live_requested=bool(body.get("live")),
                                                    force_dry=bool(body.get("dry"))))
            if path == "/api/run-sync":
                return self._json(CONSOLE.run(live_requested=bool(body.get("live")),
                                              force_dry=bool(body.get("dry"))))
            if path == "/api/mine":
                return self._json(CONSOLE.refresh_mine())
            if path == "/api/ask":
                return self._json(CONSOLE.manual_ask(str(body.get("slug") or ""),
                                                     str(body.get("uuid") or ""),
                                                     float(body.get("pctOff")),
                                                     force=bool(body.get("force"))))
            if path == "/api/recheck":
                return self._json(CONSOLE.recheck(str(body.get("slug") or ""),
                                                  str(body.get("target") or "recoverable")))
            # ---- 卖法（按平台）----
            if path == "/api/strategy":
                return self._json(CONSOLE.set_strategy(str(body.get("value") or ""),
                                                       str(body.get("slug") or "")))
            # ---- 账号管理 ----
            if path == "/api/accounts/add":
                return self._json(CONSOLE.account_add(str(body.get("slug") or ""),
                                                      str(body.get("keys") or ""),
                                                      str(body.get("labelPrefix") or ""),
                                                      acct=body.get("acct")))
            if path == "/api/accounts/update":
                return self._json(CONSOLE.account_update(
                    str(body.get("id") or ""),
                    label=body.get("label"),
                    enabled=None if body.get("enabled") is None else bool(body.get("enabled"))))
            if path == "/api/accounts/model":
                return self._json(CONSOLE.account_model(str(body.get("id") or ""),
                                                        str(body.get("modelId") or ""),
                                                        bool(body.get("enabled"))))
            if path == "/api/accounts/delete":
                return self._json(CONSOLE.account_delete(body.get("ids") or []))
            if path == "/api/range/set":
                return self._json(CONSOLE.range_set(body.get("models") or [],
                                                    low=body.get("min"),
                                                    high=body.get("max"),
                                                    band=body.get("band")))
            if path == "/api/range/clear":
                return self._json(CONSOLE.range_clear(body.get("models") or []))
            if path == "/api/caps/set":
                return self._json(CONSOLE.caps_set(body.get("models") or [],
                                                   body.get("value")))
            if path == "/api/caps/clear":
                return self._json(CONSOLE.caps_clear(body.get("models") or []))
            if path == "/api/halt/clear":
                return self._json(CONSOLE.halt_clear(body.get("models") or []))
            if path == "/api/manual/unlock":
                return self._json(CONSOLE.manual_unlock(body.get("models") or []))
            if path == "/api/ai/test":
                return self._json(ai_mod.test_connection(CONSOLE.cfg))
            if path == "/api/ai/decide":
                return self._json(CONSOLE.ai_decide(body.get("models") or []))
            if path == "/api/sell":
                return self._json(CONSOLE.start_sell(
                    body.get("models") or [],
                    bool(body.get("enabled", False)),
                    body.get("minutes")))
            if path == "/api/accounts/delete-invalid":
                return self._json(CONSOLE.account_delete_invalid(str(body.get("slug") or "")))
            if path == "/api/auto":
                CONSOLE.update_cfg({"auto_run": bool(body.get("enabled"))})
                return self._json(CONSOLE.status())
            return self._err(404, f"未知接口 {path}")

        return self._guard(handle)

    def do_PUT(self):
        path = urllib.parse.urlparse(self.path).path
        q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
        if not self._authorized(q):
            return self._err(401, "需要访问 token")
        if path != "/api/config":
            return self._err(404, f"未知接口 {path}")
        return self._guard(lambda: self._json(CONSOLE.update_cfg(self._body())))

    # ---------- SSE ----------
    def _not_modified(self):
        self.send_response(304)
        self.send_header("Cache-Control", "no-store")
        self.end_headers()

    def _sse(self, since: int, rev: int = 0):
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "keep-alive")
        self.send_header("X-Accel-Buffering", "no")
        self.end_headers()
        last_seq, last_rev = since, rev
        try:
            self.wfile.write(b"retry: 1500\n\n")
            self.wfile.flush()
            while True:
                data = CONSOLE.events(last_seq, last_rev, timeout=15.0)
                if data["lines"] or data["rev"] != last_rev:
                    last_seq, last_rev = data["seq"], data["rev"]
                    chunk = "data: " + json.dumps(
                        {"seq": last_seq, "rev": last_rev, "lines": data["lines"]},
                        ensure_ascii=False)
                    self.wfile.write((chunk + "\n\n").encode("utf-8"))
                else:
                    self.wfile.write(b": ping\n\n")     # 心跳，顺便探活
                self.wfile.flush()
        except (BrokenPipeError, ConnectionAbortedError, ConnectionResetError, OSError):
            return

    # ---------- 静态文件 ----------
    def _static(self, path: str):
        if not WEB_DIST.is_dir():
            return self._send(200, _MISSING_HTML.encode("utf-8"), "text/html; charset=utf-8")
        rel = urllib.parse.unquote(path).lstrip("/") or "index.html"
        target = (WEB_DIST / rel).resolve()
        if not str(target).startswith(str(WEB_DIST.resolve())):
            return self._err(403, "forbidden")
        if target.is_dir():
            target = target / "index.html"
        if not target.is_file():
            target = WEB_DIST / "index.html"          # SPA fallback
        ctype = {
            ".html": "text/html; charset=utf-8",
            ".js": "text/javascript; charset=utf-8",
            ".css": "text/css; charset=utf-8",
            ".svg": "image/svg+xml",
            ".json": "application/json; charset=utf-8",
            ".woff2": "font/woff2",
            ".png": "image/png",
            ".ico": "image/x-icon",
        }.get(target.suffix, "application/octet-stream")
        self._send(200, target.read_bytes(), ctype)


_MISSING_HTML = """<!doctype html><meta charset="utf-8">
<body style="font-family:system-ui;background:#0b1220;color:#e2e8f0;padding:40px;line-height:1.7">
<h2>前端还没构建</h2>
<p>在项目目录执行：</p>
<pre style="background:#111827;padding:16px;border-radius:8px">cd web
npm install
npm run build</pre>
<p>然后刷新本页。开发模式可用 <code>npm run dev</code>（端口 5273，已代理 /api 到 8787）。</p>
</body>"""


def is_loopback(host: str) -> bool:
    return host in ("127.0.0.1", "localhost", "::1", "0:0:0:0:0:0:0:1")


def main():
    global CONSOLE, TOKEN
    ap = argparse.ArgumentParser(description="InferHub 自动调价 Web 控制台")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8787)
    ap.add_argument("--config", default="config.json")
    ap.add_argument("--token", default="", help="访问 token；绑定非本机地址时会自动生成")
    ap.add_argument("--open", action="store_true", help="启动后自动打开浏览器")
    ap.add_argument("--demo", action="store_true", help="用内置假市场数据启动（不需要 API key）")
    args = ap.parse_args()

    CONSOLE = Console(DATA_DIR / args.config, demo=args.demo, persist=not args.demo)
    if args.demo:
        from . import demo as demo_module
        CONSOLE.log.close()                                   # 假数据绝不能写进真实审计日志
        CONSOLE.log = Log(str(DATA_DIR / "demo.log.jsonl"), verbose=False, sink=CONSOLE._push)
        CONSOLE.hub = demo_module.DemoHub(CONSOLE.log)
        CONSOLE.log.info("已启用 DEMO 模式：市场数据是假的，改价只写内存（不会碰你的账号，"
                         "也不会改 config.json / state.json）")

    if not is_loopback(args.host):
        TOKEN = args.token or secrets.token_urlsafe(18)
        print("⚠ 正在监听非本机地址：所有 /api 请求都必须带 token。")
    elif args.token:
        TOKEN = args.token

    srv = Server((args.host, args.port), Handler)
    url = f"http://{args.host}:{args.port}/" + (f"?token={TOKEN}" if TOKEN else "")
    print(f"InferHub 调价控制台 v{VERSION} 已启动: {url}")
    print("提示: 保持这个窗口开着；Ctrl-C 退出。")
    CONSOLE.log.info(f"Web 控制台已启动 {url}")
    if args.open:
        threading.Timer(0.8, lambda: webbrowser.open(url)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\n已退出")
    finally:
        srv.server_close()


if __name__ == "__main__":
    main()
