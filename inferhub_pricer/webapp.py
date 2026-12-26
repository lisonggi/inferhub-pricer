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
from urllib.parse import urlsplit

from .__about__ import __version__ as VERSION
from .api import PUBLIC_CATALOG_URL, ApiError, Hub, get_public_json, is_not_served
from . import income as income_mod
from . import account_pool as account_pool_mod
from . import analysis as analysis_mod
from . import strategy as strategy_mod
from . import strategy_rules as rules_mod
from . import timeline as timeline_mod
from . import bounds as bounds_mod
from . import control, ladder, market as market_mod, rowview, sensing
from .store import MANUAL_LOCK_SECONDS, ModelRecord, Store, make_manual
from . import pause as pause_mod
from . import pool as pool_mod
from .engine import Engine
from .external_api import ExternalApiStore, clean_proxy, parse_proxy_list
from .external_docs import PUBLIC_DOC_PATHS, docs_html, openapi_document
from .fsutil import atomic_write_json, read_json
from .log import Log
from .params import (effective_max_pct, effective_min_pct, global_combo, strategy_by_upstream,
                     SPECS, fill_defaults, prune, resolve, schema, validate_patch)
from .price import PCT_MAX, PCT_MIN, TICK_PP, fmt, pct_of
from .transport import RateLimiter, mask_proxy, probe_proxy

PACKAGE_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = PACKAGE_DIR.parent          # 从源码运行时 = 仓库根目录
# 配置 / 状态 / 日志放哪：默认当前工作目录，可用环境变量覆盖（Docker / 服务端部署）
PAUSE_PROBE = 20              # 停售期间多久探一次市场（秒）：1~5 分钟的停售要靠它及时恢复
ACCOUNTS_TTL = 10.0           # 账号池（providers 页 + 额度窗口）多久重读一次：实时 10 秒；一次约 4 条请求（2 页 + 2 批窗口）
# 平台 OpenAPI 明说这些 upstream 不支持 keys 每行 `credential|proxy` 的行内代理，
# 多个代理时只能按代理拆批、用请求级 proxy 字段下发。
NO_INLINE_PROXY_SLUGS = frozenset({"azure", "bedrock", "devin", "grok-build", "kiro"})
ADD_MAX_ACCOUNTS_PER_CALL = 100
ADD_MAX_DISTINCT_PROXIES_PER_CALL = 50
PROXY_BULK_MAX = 50

DATA_DIR = Path(os.environ.get("INFERHUB_DATA_DIR") or Path.cwd())


def _key_lines(keys) -> list:
    """把批量 keys 文本拆成非空行（保留原顺序）。"""
    return [ln.strip() for ln in str(keys or "").splitlines() if ln.strip()]


def _id_list(value) -> list:
    """把账号 id 输入（数组 / 单个字符串 / 逗号或换行分隔）规范成去重列表。"""
    raw: list = []

    def add(v) -> None:
        if v is None:
            return
        if isinstance(v, (list, tuple)):
            for item in v:
                add(item)
            return
        text = str(v).strip()
        if not text:
            return
        for part in text.replace("\n", ",").split(","):
            one = part.strip()
            if one:
                raw.append(one)

    add(value)
    out: list = []
    seen = set()
    for item in raw:
        if item not in seen:
            seen.add(item)
            out.append(item)
    return out


def _assignable_key_count(slug: str, keys) -> int:
    """这一批里会从代理池拿代理的 key 数。

    支持行内代理的平台：已经写了 `key|proxy` 的行自带代理，不消耗代理池；
    不支持行内代理的平台：所有行都按代理池分配。
    """
    lines = _key_lines(keys)
    if slug in NO_INLINE_PROXY_SLUGS:
        return len(lines)
    return sum(1 for ln in lines if "|" not in ln)


def _normalize_add_result(out: dict) -> dict:
    """给添加账号的返回补上明确的 id：每行 `id` / `providerId` + 顶层 `ids`。

    平台原始返回里成功行是 `providerId`；调用方（尤其自动化程序）需要知道
    新账号的 id 才能后续查询 / 删除 / 替换。单个成功时顶层再给一个 `id`。
    """
    if not isinstance(out, dict):
        return out
    rows = out.get("results") or []
    norm: list = []
    ids: list = []
    seen = set()
    for row in rows:
        if not isinstance(row, dict):
            continue
        item = dict(row)
        pid = item.get("providerId") or item.get("id")
        if pid:
            pid = str(pid)
            item["id"] = pid
            item["providerId"] = pid
            if item.get("ok") is not False and pid not in seen:
                seen.add(pid)
                ids.append(pid)
        norm.append(item)
    out["results"] = norm
    out["ids"] = ids
    if len(ids) == 1:
        out["id"] = ids[0]
    return out


def _merge_add_results(merged: list, out: dict, assignments: list) -> tuple:
    """把分批 add_providers 的结果合并，并把每行 index 映射回原始顺序。"""
    created = int(out.get("created") or 0)
    failed = int(out.get("failed") or 0)
    rows = out.get("results") or []
    for row in rows:
        local = row.get("index")
        if isinstance(local, int) and 0 <= local < len(assignments):
            orig = assignments[local][0]
        else:
            orig = assignments[0][0] + int(local or 0) if assignments else int(local or 0)
        item = dict(row)
        item["index"] = orig
        merged.append(item)
    return created, failed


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

    两份合起来就能算出完整竞价阶梯：最便宜档、最便宜档上的卖家数、总卖家数、次低、价差、是否疑似砸价。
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
        self._last_usage: dict[str, dict] = {}   # 全市场 24h 用量（/pricing/usage），按模型 slug
        self._parts: dict = {}    # 最近一次成功拉到的 {"levels": /v1/models, "rates": /market, "usage": /pricing/usage}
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

    def refresh(self, cfg: dict, keys=("levels", "rates", "usage")) -> None:
        """后台刷新指定的几份数据（其余那份用缓存），重算完变了才推给浏览器。

        keys:
            "levels" = /v1/models（公开挂单，约 4 秒一变）—— 2 秒刷一次
            "rates"  = /market（最近成交价，8~62 秒一变）—— 8 秒刷一次
            "usage"  = /pricing/usage（全市场 24h 成功请求/token，按模型汇总）
        三份拆开是因为节拍不同，别为了挂单节奏把另两份一起拉着刷。
        """
        with self.lock:
            if self._refreshing:
                return
            self._refreshing = True
            self._last_try = time.time()
        threading.Thread(target=self._refresh, args=(dict(cfg), tuple(keys)),
                         daemon=True).start()

    # -- 刷新 --
    def _refresh(self, cfg: dict, keys=("levels", "rates", "usage")) -> None:
        base = (cfg.get("base_url") or "https://inferhub.dev/api").rstrip("/")
        urls = {"rates": f"{base}/market", "levels": PUBLIC_CATALOG_URL,
                "usage": f"{base}/pricing/usage"}
        fetched: dict = {}
        errs: list[str] = []

        def one(key: str) -> None:
            try:
                fetched[key] = get_public_json(
                    urls[key], timeout=PUBLIC_TIMEOUT, transport=cfg.get("transport", "auto"),
                    insecure_tls=bool(cfg.get("insecure_tls", False)),
                    proxy=str(cfg.get("proxy_url") or ""))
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
                                                "catalog": parts.get("levels"),
                                                "usage": parts.get("usage")})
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

        # 全市场 24h 用量（公开 /pricing/usage）：平台按模型汇总所有卖家的成功请求。
        # 只用于「挂单与决策」页默认排序和展示，绝不参与定价；接口失败沿用缓存。
        usage = parts.get("usage")
        usage_by_slug = dict(self._last_usage)
        if isinstance(usage, dict):
            fresh_usage: dict[str, dict] = {}
            for item in usage.get("models") or []:
                slug = item.get("slug")
                if not slug:
                    continue
                try:
                    reqs = int(item.get("requests") or 0)
                    tin = int(item.get("inputTokens") or 0)
                    tout = int(item.get("outputTokens") or 0)
                except (TypeError, ValueError):
                    continue
                fresh_usage[str(slug)] = {
                    "requests": max(0, reqs),
                    "inputTokens": max(0, tin),
                    "outputTokens": max(0, tout),
                }
            if fresh_usage:
                usage_by_slug = fresh_usage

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
                # 全市场 24h 成功请求 / token（所有卖家合计，不是我自己的成交）
                "marketRequests": (usage_by_slug.get(item["id"]) or {}).get("requests", 0),
                "marketInputTokens": (usage_by_slug.get(item["id"]) or {}).get("inputTokens", 0),
                "marketOutputTokens": (usage_by_slug.get(item["id"]) or {}).get("outputTokens", 0),
                "supportsCache": bool(item.get("supports_cache")),
                "modality": item.get("modality"),
                "flag": v.flag,
            })
        rows.sort(key=lambda r: r["model"])
        with self.lock:
            self._last_rates = rates
            if isinstance(usage, dict) and usage_by_slug is not self._last_usage:
                self._last_usage = usage_by_slug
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
        self._income: dict = dict((self.state or {}).get("income") or {})
        self._mine_lock = threading.Lock()      # 保护 _income（ticker 和跑一轮都会推进它）
        self.mine: dict = {"ts": 0.0, "pool": {}, "asks": {}, "error": ""}
        # 挂单/决策的刷新统计：ticks = 读了几次簿，patched = 有几轮真的改了行上的市场数字。
        # 用来回答"数据到底刷没刷"（不靠猜），也方便排查"为什么界面不动"。
        self._desk: dict = {"ticks": 0, "patched": 0, "ts": 0.0, "error": ""}
        # 账号池的聚合结果（总共 / 在售 / 冷却 / 失效 / 耗尽 + 各类剩余积分）。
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
        self._session_sig = self._conn_sig()  # 这拍 session 用的连接指纹（换 key 要对不上）
        # 备用账号池：本地 token + 只监控少量号的额度，低阈值自动补号
        self.account_pool = account_pool_mod.AccountPoolStore(
            DATA_DIR / "account_pool.json")
        # 外部 API（其他程序用 API Key 加账号 / 查在售与积分）：单独一份文件
        self.external_api = ExternalApiStore(
            self.config_path.parent / "external_api.json", persist=self.persist)
        self.pool_guard = account_pool_mod.AccountPoolGuard(
            self.account_pool, self.get_hub, lambda: self.cfg, self.log)
        threading.Thread(target=self._auto_loop, name="auto-pricer", daemon=True).start()
        threading.Thread(target=self._pause_loop, name="pause-watcher", daemon=True).start()
        threading.Thread(target=self._desk_loop, name="desk-tick", daemon=True).start()
        threading.Thread(target=self._session_loop, name="pricing-session", daemon=True).start()
        if self.persist and not self.demo:
            threading.Thread(target=self._pool_loop, name="account-pool", daemon=True).start()

    # ---------- 实时定价：一个开关，两条路 ----------
    def _realtime(self) -> bool:
        return (bool(self.cfg.get("realtime_repricing"))
                and bool(self.cfg.get("api_key")) and not self.demo)

    def _make_session(self):
        from .session import PricingSession
        session = PricingSession(self.get_hub(), self.cfg, self.state, self.log,
                                 on_rows=self._apply_session_rows, lock=self.lock)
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
                     u.get("valid"), u.get("drained"), u.get("coolingDown"))
                    for u in (p.get("upstreams") or [])]
        if sig(old) != sig(pool):
            self.bump()
        self._maybe_refresh_accounts(pool)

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
        raw_total = (pool.get("balances") or {}).get("publisherEarningsUsdc")
        with self._mine_lock:
            try:
                total = float(raw_total) if raw_total not in (None, "") else None
            except (TypeError, ValueError):
                total = None
            if total is not None:
                self._income = income_mod.advance(self._income, total, now)
            inc = income_mod.fields(self._income)
        self.mine = {"ts": now, "pool": pool, "asks": asks, "ask_rows": ask_rows,
                     "income": inc, "error": ""}
        self._patch_my_prices(asks)
        self._maybe_refresh_accounts(pool)

    def _maybe_refresh_accounts(self, pool: dict) -> None:
        """账号池行/额度窗口后台刷新（按 ACCOUNTS_TTL；不阻塞定价那一拍）。"""
        if self.demo:
            return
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
                self.retire_stale_session()      # 换了 key / 限速：先停掉旧的，再用新 hub 重建
                if self._realtime():
                    if self.session is None:
                        self.session = self._make_session()
                        self._session_sig = self._conn_sig()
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
                out[spec.key] = mask_key(self.cfg.get(spec.key))
                out["has_" + spec.key] = bool(self.cfg.get(spec.key))
        out["has_key"] = bool(self.cfg.get("api_key"))     # 老前端用的别名，别删
        return out

    def update_cfg(self, patch: dict) -> dict:
        result = validate_patch(patch, base=self.cfg)
        result.raise_if_invalid()
        before_combo = global_combo(self.cfg)
        before_per = dict(self.cfg.get("upstream_strategy") or {})
        before_rules = rules_mod.safe_config(self.cfg.get("strategy_rules"))
        audit_keys = ("dry_run", "auto_run", "realtime_repricing",
                      "strategy_target", "strategy_action", "strategy_unit",
                      "upstream_strategy", "strategy_rules", "max_pct_off", "min_pct_off",
                      "interval_seconds", "proxy_url", "max_requests_per_minute")
        before = {k: self.cfg.get(k) for k in audit_keys}
        before_key = self.cfg.get("api_key")
        self.cfg.update(result.applied)
        changed = {k: (before.get(k), result.applied[k]) for k in audit_keys
                   if k in result.applied and before.get(k) != result.applied[k]}
        for key, (old, new) in changed.items():
            if key == "dry_run":
                if new:
                    self.log.info("配置已更新：切换到「演练模式」—— 不再向平台改价")
                else:
                    self.log.warn("⚠ 配置已更新：切换到「实盘」—— 引擎会真的改价")
            elif key == "strategy_rules":
                self.log.info("配置已更新：条件策略规则 / 单模型默认组合")
            else:
                self.log.info(f"配置已更新：{key} {old} -> {new}")
        # 换策略组合 = 一条新指令：版本号 +1。
        # 两种都算"换"：值变了（参数页改的），或者这一笔请求只带了组合里的键
        # （状态条上点了一下 —— 点同一个组合也是"重新开始"的意思）。
        # ⚠ 只更新策略；**不会**解锁手动价（手动 > 范围 > 策略，手动价有自己的有效期）。
        combo_keys = {"strategy_target", "strategy_action", "strategy_unit"}
        if combo_keys & set(result.applied):
            after_combo = global_combo(self.cfg)
            if after_combo != before_combo or set(patch or {}) <= combo_keys:
                Store(self.state).bump_strategy_rev()
        # 每个平台各自的组合：只要这张表真的变了，也算一条新指令
        if "upstream_strategy" in result.applied \
                and dict(result.applied["upstream_strategy"]) != before_per:
            Store(self.state).bump_strategy_rev()
        # 条件策略规则 / 单模型默认组合变了：同样视为一条新策略指令
        if "strategy_rules" in result.applied \
                and rules_mod.safe_config(result.applied["strategy_rules"]) != before_rules:
            Store(self.state).bump_strategy_rev()
        if result.applied.get("api_key") and result.applied["api_key"] != before_key:
            self.demo = False                 # 一旦填入真实 key 就退出 DEMO
            self.persist = True               # 真实账号的配置该落盘了
            self.hub = None
            self._hub_sig = None
            self._verify = None
            # 换 key = 换了**账户**：上一家的行情 / 挂单 / 账号池 / 收入全都不适用。
            # 2026-12-10 线上：状态条已经是新 key，出价台却还是旧账户的行与价格。
            self.last = None
            self.mine = {"ts": 0.0, "pool": {}, "asks": {}, "error": ""}
            self._acct = {"ts": 0.0, "agg": pool_mod.empty(0.0), "error": ""}
            self._income = {}
            self.state["income"] = {}
            self._live, self._live_ts = {}, 0.0
            self._forget_old_account()
            try:
                self.retire_stale_session()   # 跑着的实时定价还抓着旧 hub，立刻停掉
            except Exception as e:            # noqa: BLE001
                self.log.warn(f"停掉旧连接上的实时定价失败（稍后自动重建）: {e}")
            self.log.info("已填入真实 API key：账户变了，行情 / 账号池 / 收入按新账户重读")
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
        try:
            atomic_write_json(str(self.config_path), disk)
        except Exception as e:  # noqa: BLE001
            self.log.warn(f"保存 config 失败: {e}")

    def save_state(self) -> None:
        if not self.persist:
            return                           # 同理：DEMO 的假数据不能覆盖真实 state.json
        try:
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
    def _conn_sig(self) -> tuple:
        """「怎么连平台」的指纹：变了就必须重建 hub **并重启实时定价**。

        2026-12-10 线上：用户换了一把 key，状态条上的 key/账号都变了，但出价台还是旧账户的
        那一套 —— 实时定价的 `PricingSession` 在启动时就抓着一份 hub，`update_cfg` 只清了
        `self.hub`，跑着的 session 还在用旧 key 读行情、改价。
        """
        return (self.cfg.get("api_key"), self.cfg.get("base_url"),
                int(self.cfg.get("max_requests_per_minute") or 90),
                str(self.cfg.get("transport") or "auto"),
                bool(self.cfg.get("insecure_tls")),
                str(self.cfg.get("proxy_url") or ""))

    def get_hub(self):
        if self.demo and self.hub is not None:
            return self.hub
        # 配置里任何会影响"怎么连"的项变了都要重建 hub（尤其是限速：
        # 以前只比 api_key / base_url，用户在界面上把限速从 25 调到 90 根本不生效）
        sig = self._conn_sig()
        if self.hub is None or sig != self._hub_sig:
            self.hub = Hub(
                self.cfg.get("base_url") or "https://inferhub.dev/api",
                self.cfg.get("api_key"),
                RateLimiter(int(self.cfg.get("max_requests_per_minute") or 90)),
                self.log,
                transport=self.cfg.get("transport", "auto"),
                insecure_tls=bool(self.cfg.get("insecure_tls", False)),
                proxy=str(self.cfg.get("proxy_url") or ""))
            self._hub_sig = sig
        return self.hub

    def _forget_old_account(self) -> None:
        """换 key = 换账户：上一家的跨轮记忆一律作废。

        2026-12-10 线上：换了两把 key 里的另一把之后，`state["models"]` 还是旧账户
        最后写过的价 —— `drop_my_stale` 把对手站在我旧价上的那一档当成"我的陈旧挂单"
        整档抹掉（`cbcn/glm-5.2` 显示"对手 0 家"），回读校验还会把平台上的新价判成
        "被改回去了"、按旧账户的价重新下发。

        清掉的是**只对上一个账户成立**的：每模型记住的价 / 停售记录 / 自我学习 /
        成交流水水位。策略组合、折扣范围、手动价（用户亲手定的）是"你的意图"，
        与账户无关，保留。
        """
        for key in ("models", "paused", "learning", "supply", "ai"):
            self.state.pop(key, None)
        try:
            self.account_pool.clear_monitored()
            self.pool_guard.reset()
        except Exception:  # noqa: BLE001
            pass
        self.log.info("换了 API key（账户变了）：上一家的价格记忆 / 停售 / 学习 / 成交水位已清空")

    def retire_stale_session(self) -> bool:
        """连接指纹变了就停掉实时定价（下一拍由 `_session_loop` 用新 hub 重建）。

        返回 True = 刚刚停掉了一个还在用旧 key 的 session。
        """
        sig = self._conn_sig()
        if self.session is None or sig == self._session_sig:
            return False
        self.session.stop()
        self.session = None
        self._session_sig = sig
        self.log.warn("连接参数变了（换了 key / 限速 / 传输方式）：实时定价已停，按新配置重建")
        return True

    def verify_key(self, force: bool = False) -> dict:
        if self.demo:
            return {"ok": True, "demo": True, "email": "demo@local", "roles": ["publisher"]}
        if not self.cfg.get("api_key"):
            raise RuntimeError("还没有配置 API key")
        if not force and self._verify and time.time() - self._verify[0] < 120:
            return self._verify[1]
        try:
            me = self.get_hub().me()
        except ApiError as e:
            if e.status in (401, 403):
                self._verify = None
                raise RuntimeError(f"API key 无效或权限不足（HTTP {e.status} {e.code}）：{e.message}") from None
            raise
        info = {
            "ok": True, "id": me.get("id"), "email": me.get("email"),
            "displayName": me.get("displayName"), "status": me.get("status"),
            "roles": me.get("roles") or [], "balances": me.get("balances") or {},
        }
        self._verify = (time.time(), info)
        return info

    def proxy_test(self, proxy_url: Optional[str] = None) -> dict:
        """测一下当前（或传入的）SOCKS5 代理：连代理 -> CONNECT 平台域名 -> TLS 握手。

        只探测连通性，不发业务请求（不占平台的 100 次/分钟额度）。
        返回 ok/失败原因，密码一律打码。
        """
        raw = proxy_url if proxy_url is not None else self.cfg.get("proxy_url") or ""
        proxy = str(raw).strip()
        shown = mask_proxy(proxy) if proxy else ""
        if not proxy:
            return {"ok": False, "proxy": "", "error": "没有配置代理（留空 = 直连）"}
        base = str(self.cfg.get("base_url") or "https://inferhub.dev/api")
        host = urlsplit(base).hostname or "inferhub.dev"
        try:
            out = probe_proxy(proxy, host, 443, timeout=10.0)
        except Exception as e:  # noqa: BLE001
            return {"ok": False, "proxy": shown, "host": host, "error": str(e)}
        out["proxy"] = shown
        return out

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
        if not self.cfg.get("api_key") and not self.demo:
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
            flags = pool_mod.classify(r, now)
            remaining_pct = None
            if read and read["limit"] > 0:
                remaining_pct = round(100.0 * read["remaining"] / read["limit"], 1)
            out.append({
                "id": r.get("id"),
                "name": r.get("displayName") or r.get("label") or "",
                "upstreamSlug": r.get("upstreamSlug"),
                "enabled": bool(r.get("enabled")),
                "status": r.get("apiKeyCheckStatus"),
                "usedPct": used_pct,
                "remainingPct": remaining_pct,
                "limit": None if not read else int(round(read["limit"])),
                "remaining": None if not read else int(round(read["remaining"])),
                "windows": 0 if not read else int(read.get("windows") or 0),
                "window": r.get("observedWindow"),
                "drainedUntil": r.get("drainedUntil"),
                "cooldownUntil": r.get("cooldownUntil"),
                "drainedUntilTs": pool_mod.parse_stamp(r.get("drainedUntil")),
                "cooldownUntilTs": pool_mod.parse_stamp(r.get("cooldownUntil")),
                "modelCount": r.get("enabledModelCount"),
                "earnings": r.get("earningsLifetimeUsdc"),
                "drained": bool(flags["drained"]),
                "cooling": bool(flags["cooling"]),
                "onsale": bool(flags["onsale"]),
                "category": flags.get("category"),
                # 平台给账号单独配的代理（scheme://host:port，不含账号密码）与兜底开关
                "ownProxy": r.get("ownProxy") or None,
                "ownProxyAvailable": bool(r.get("ownProxyAvailable")),
                "ownProxyFallback": bool(r.get("ownProxyFallback")),
            })
        return {"accounts": out, "total": len(out)}

    # -- 平台校验 ----------------------------------------------------------
    def active_platform_slugs(self) -> set:
        """此刻还能加账号的平台（以平台当前的 upstream 池为准，含刚跑过一轮的行）。

        不能拿历史缓存/前端残留当依据：已经下线的 upstream 再加账号只会加到一个
        不存在（或已停用）的平台里，平台回失败也看不出原因。
        """
        slugs = {str(p.get("slug")) for p in self.platforms() if p.get("slug")}
        if self.cfg.get("api_key") or self.demo:
            try:
                pool = self.get_hub().pool() or {}
                for u in (pool.get("upstreams") or []):
                    slug = u.get("upstreamSlug") or u.get("slug")
                    if slug:
                        slugs.add(str(slug))
            except Exception as e:  # noqa: BLE001
                self.log.warn(f"读取平台列表失败（校验平台用）：{type(e).__name__}: {e}")
        return slugs

    def require_platform(self, slug: str) -> str:
        if slug not in self.active_platform_slugs():
            raise ValueError(f"平台 {slug} 不在当前账号池里（可能已下线），不能加到这个平台")
        return slug

    def account_add(self, slug: str, keys: str, label_prefix: str = "",
                    proxy: str = "", proxy_fallback: Optional[bool] = None,
                    probe_model: str = "",
                    monthly_spend_cap_usdc: Optional[float] = None,
                    proxies=None) -> dict:
        """批量加账号（换行分隔的 key / access token / refresh token）。

        `proxy` 是单个代理（旧入口，不能含换行）；`proxies` 是代理池（数组或
        多行字符串）。代理池有多个时按账号依次轮换分配：第 1 个 key 用第 1 个代理，
        第 2 个用第 2 个，用完后回到第 1 个。keys 某行写成 `key|proxy` 时该行自带
        代理优先（平台不支持行内代理的 upstream 除外，会按代理拆批下发）。
        `proxy_fallback` = 代理不可达时是否走 InferHub 网络。
        """
        if not slug or not (keys or "").strip():
            raise RuntimeError("需要 upstreamSlug 和至少一行 key")
        if proxies is not None:
            pool = parse_proxy_list(proxies)
        else:
            one = clean_proxy(proxy)
            pool = [one] if one else []
        if not pool and proxy_fallback is not None:
            proxy_fallback = bool(proxy_fallback)
        self.require_platform(slug)
        hub = self.get_hub()
        if len(pool) <= 1:
            one_proxy = pool[0] if pool else ""
            out = hub.add_providers(
                slug, keys, label_prefix, proxy=one_proxy,
                proxy_fallback=proxy_fallback, probe_model=probe_model,
                monthly_spend_cap_usdc=monthly_spend_cap_usdc)
            _normalize_add_result(out)
            self.log.info(f"新增账号：成功 {out.get('created')} / 失败 {out.get('failed')}"
                          + ("（已设默认代理）" if one_proxy else "")
                          + ("（代理不可达时走 InferHub 网络）" if proxy_fallback else ""))
            # 账号池缓存立刻失效，下一次查在售/积分就能看到新号
            self._acct["ts"] = 0.0
            self.bump()
            return out

        # ---- 多个代理：按账号轮换分配 ----
        lines = _key_lines(keys)
        inline_ok = slug not in NO_INLINE_PROXY_SLUGS
        assignments = []          # (原始行号, key 行, 这个号用的代理, 是否自带行内代理)
        pool_i = 0
        for idx, line in enumerate(lines):
            if inline_ok and "|" in line:
                suffix = line.split("|", 1)[1].strip()
                assignments.append((idx, line, suffix or line, True))
            else:
                pr = pool[pool_i % len(pool)]
                pool_i += 1
                assignments.append((idx, line, pr, False))

        merged: list = []
        created = 0
        failed = 0
        if inline_ok:
            # 平台一次最多 50 个不同代理、且代理不同时最多 100 个账号 -> 超了拆批
            chunks: list = []
            cur: list = []
            cur_proxies = set()
            for a in assignments:
                pr = a[2]
                if cur and (len(cur) >= ADD_MAX_ACCOUNTS_PER_CALL
                            or (pr not in cur_proxies
                                and len(cur_proxies) >= ADD_MAX_DISTINCT_PROXIES_PER_CALL)):
                    chunks.append(cur)
                    cur = []
                    cur_proxies = set()
                cur.append(a)
                cur_proxies.add(pr)
            if cur:
                chunks.append(cur)
            for chunk in chunks:
                chunk_lines = [a[1] if a[3] else f"{a[1]}|{a[2]}" for a in chunk]
                out = hub.add_providers(
                    slug, "\n".join(chunk_lines), label_prefix, proxy="",
                    proxy_fallback=proxy_fallback, probe_model=probe_model,
                    monthly_spend_cap_usdc=monthly_spend_cap_usdc)
                c, f = _merge_add_results(merged, out, chunk)
                created += c
                failed += f
        else:
            # 不支持行内代理的 upstream：同一个代理的 key 合并成一批，用请求级 proxy
            groups: dict = {}
            for a in assignments:
                groups.setdefault(a[2], []).append(a)
            for pr, items in groups.items():
                out = hub.add_providers(
                    slug, "\n".join(a[1] for a in items), label_prefix, proxy=pr,
                    proxy_fallback=proxy_fallback, probe_model=probe_model,
                    monthly_spend_cap_usdc=monthly_spend_cap_usdc)
                c, f = _merge_add_results(merged, out, items)
                created += c
                failed += f

        merged.sort(key=lambda r: int(r.get("index") or 0))
        out = {"created": created, "failed": failed, "results": merged}
        _normalize_add_result(out)
        self.log.info(f"新增账号：成功 {created} / 失败 {failed}"
                      + f"（代理池 {len(pool)} 个，按账号轮换）"
                      + ("（代理不可达时走 InferHub 网络）" if proxy_fallback else ""))
        # 账号池缓存立刻失效，下一次查在售/积分就能看到新号
        self._acct["ts"] = 0.0
        self.bump()
        return out

    def account_set_proxy(self, provider_id: str, proxy_url: str = "",
                          fallback: Optional[bool] = None,
                          clear: bool = False) -> dict:
        """给单个账号设 / 改 / 清自己的代理与兜底开关。"""
        if not provider_id:
            raise RuntimeError("缺少账号 id")
        hub = self.get_hub()
        proxy = str(proxy_url or "").strip()
        if clear:
            out = hub.clear_provider_proxy(provider_id)
        elif proxy:
            out = hub.set_provider_proxy(provider_id, clean_proxy(proxy),
                                         fallback=fallback)
        elif fallback is not None:
            out = hub.update_provider_proxy_fallback(provider_id, bool(fallback))
        else:
            out = hub.clear_provider_proxy(provider_id)
        self.log.info(f"更新账号 {provider_id} 的代理设置"
                      + ("（清空）" if clear else ""))
        self._acct["ts"] = 0.0
        self.bump()
        return out

    def account_proxy_fallback(self, provider_id: str, fallback: bool) -> dict:
        if not provider_id:
            raise RuntimeError("缺少账号 id")
        out = self.get_hub().update_provider_proxy_fallback(provider_id, bool(fallback))
        self.log.info(f"账号 {provider_id} 代理不可达时"
                      f"{'走 InferHub 网络' if fallback else '不走兜底'}")
        self._acct["ts"] = 0.0
        self.bump()
        return out

    # ---------- 外部 API：API Key 添加 / 查询账号 ----------
    def external_config(self) -> dict:
        snap = self.external_api.snapshot()
        snap["endpoints"] = {
            "add": "/api/ext/accounts/add",
            "accounts": "/api/ext/accounts",
            "pool": "/api/ext/pool",
            "status": "/api/ext/status",
            "proxy": "/api/ext/accounts/proxy",
            "update": "/api/ext/accounts/update",
            "delete": "/api/ext/accounts/delete",
            "deleteInvalid": "/api/ext/accounts/delete-invalid",
            "replace": "/api/ext/accounts/replace",
            "recheck": "/api/ext/recheck",
            "docs": "/api/ext/docs",
            "openapi": "/api/ext/openapi.json",
        }
        return snap

    def external_config_update(self, patch: dict) -> dict:
        """控制台里改外部 API 设置：生成/重置 key、默认代理池、默认兜底。"""
        patch = patch if isinstance(patch, dict) else {}
        if patch.get("rotateKey"):
            self.external_api.rotate_key()
            self.log.warn("外部 API Key 已重新生成（旧 key 立刻失效）")
        if patch.get("clearKey"):
            self.external_api.clear_key()
            self.log.warn("外部 API Key 已清除")
        proxy = patch.get("proxy") if "proxy" in patch else None
        proxies = patch.get("proxies") if "proxies" in patch else None
        fallback = patch.get("proxyFallback") if "proxyFallback" in patch else None
        if proxy is not None or proxies is not None or fallback is not None:
            self.external_api.update(proxy=proxy, proxies=proxies,
                                     proxy_fallback=fallback)
            defaults = self.external_api.defaults()
            self.log.info("外部 API 默认设置已更新："
                          f"代理池 {len(defaults.get('proxies') or [])} 个"
                          f"，兜底 {'开' if defaults.get('proxyFallback') else '关'}")
        self.bump()
        return self.external_config()

    def external_status(self, force: bool = False) -> dict:
        acc = self.refresh_accounts(force=force)
        return {"ok": True, "version": VERSION, "ts": time.time(),
                "dryRun": bool(self.cfg.get("dry_run", True)),
                "autoRun": bool(self.cfg.get("auto_run")),
                "accounts": acc}

    def external_accounts(self, slug: str = "", status: str = "",
                          force: bool = False) -> dict:
        """查询账号（默认全部；status=onsale 只看当前在售）。"""
        if force:
            self._acct["ts"] = 0.0
        out = self.accounts(slug)
        rows = out["accounts"]
        wanted = str(status or "").strip().lower()
        if wanted and wanted not in ("all", "*"):
            def hit(a: dict) -> bool:
                if wanted in ("onsale", "routable"):
                    return bool(a.get("onsale"))
                if wanted in ("cooling", "coolingdown"):
                    return bool(a.get("cooling"))
                if wanted in ("drained", "exhausted"):
                    return bool(a.get("drained"))
                if wanted == "invalid":
                    return str(a.get("status") or "").lower() not in ("", "ok")
                if wanted == "valid":
                    return str(a.get("status") or "").lower() == "ok"
                return True
            rows = [a for a in rows if hit(a)]
        return {"ok": True, "ts": time.time(), "slug": slug or None,
                "status": wanted or "all", "total": out["total"],
                "filtered": len(rows), "accounts": rows}

    def external_pool(self, slug: str = "", force: bool = False) -> dict:
        """查询账号池：在售 / 冷却 / 失效 / 耗尽 计数与各类剩余积分。"""
        agg = self.refresh_accounts(force=force)
        if not slug:
            return {"ok": True, "slug": None, **agg}
        ups = [u for u in (agg.get("upstreams") or []) if u.get("slug") == slug]
        if not ups:
            return {"ok": True, "slug": slug, "ts": agg.get("ts"),
                    "total": 0, "onsale": 0, "valid": 0, "invalid": 0,
                    "drained": 0, "cooling": 0, "thaws": [],
                    "remaining": {}, "limit": {}, "pct": {}, "byCat": {}}
        up = dict(ups[0])
        return {"ok": True, "slug": slug, **up}

    def external_add_accounts(self, payload: dict) -> dict:
        """外部程序加账号：单个 / 批量都走这里，默认代理池与兜底来自控制台设置。

        默认代理池按持久化游标轮换：这一批第 1 个号用上次停下的下一个代理，
        下一批接着往后走；请求里传 `proxies`（数组/多行）可覆盖这一批，
        传 `proxies: []` 或旧字段 `proxy: ""` 表示这一批不用代理。
        """
        payload = payload if isinstance(payload, dict) else {}
        slug = str(payload.get("slug") or payload.get("upstreamSlug")
                   or payload.get("upstream_slug") or "")
        raw_keys = payload.get("keys")
        if isinstance(raw_keys, (list, tuple)):
            keys = "\n".join(str(x).strip() for x in raw_keys if str(x).strip())
        else:
            keys = str(raw_keys or "")
        label = str(payload.get("labelPrefix") or payload.get("label_prefix") or "")
        defaults = self.external_api.defaults()

        explicit_pool = None
        if "proxies" in payload:
            explicit_pool = parse_proxy_list(payload.get("proxies"))
        elif "proxy" in payload:
            raw_proxy = payload.get("proxy")
            if isinstance(raw_proxy, (list, tuple)):
                explicit_pool = parse_proxy_list(raw_proxy)
            else:
                one = clean_proxy(raw_proxy)
                explicit_pool = [one] if one else []

        if explicit_pool is not None:
            pool_size = len(explicit_pool)
            assigned = list(explicit_pool)
            used_default_proxy = False
        else:
            default_pool = list(defaults.get("proxies") or [])
            pool_size = len(default_pool)
            assign_count = _assignable_key_count(slug, keys)
            if len(default_pool) > 1:
                assigned = self.external_api.take_proxies(assign_count)
            elif assign_count > 0:
                assigned = list(default_pool)
            else:
                assigned = []
            used_default_proxy = bool(assigned)

        if "proxyFallback" in payload:
            fallback = bool(payload.get("proxyFallback"))
        elif "proxy_fallback" in payload:
            fallback = bool(payload.get("proxy_fallback"))
        else:
            fallback = bool(defaults.get("proxyFallback"))
        probe = str(payload.get("probeModel") or payload.get("probe_model") or "")
        cap = payload.get("monthlySpendCapUsdc", payload.get("monthly_spend_cap_usdc"))
        out = self.account_add(slug, keys, label_prefix=label,
                               proxy="", proxy_fallback=fallback,
                               probe_model=probe, monthly_spend_cap_usdc=cap,
                               proxies=assigned)
        return {"ok": True, **out, "slug": slug,
                "proxyApplied": bool(assigned),
                "proxyPoolSize": pool_size,
                "proxyFallback": fallback,
                "usedDefaultProxy": used_default_proxy,
                "usedDefaultFallback": ("proxyFallback" not in payload
                                        and "proxy_fallback" not in payload)}

    def external_set_proxy(self, payload: dict) -> dict:
        """外部程序给已有账号设 / 改 / 清代理；支持单个或批量。

        批量时 `proxyUrls` / `proxies` 是代理池：按账号顺序轮换分配（不足则循环），
        超过平台每批 50 个账号的限制会自动拆批；不传代理池则用默认代理池并推进游标。
        """
        payload = payload if isinstance(payload, dict) else {}
        ids_raw = payload.get("ids") or payload.get("providerIds")
        fallback = payload.get("fallback")
        fallback_val = None if fallback is None else bool(fallback)

        if isinstance(ids_raw, (list, tuple)) and ids_raw:
            ids = [str(x).strip() for x in ids_raw if str(x).strip()]
            if not ids:
                raise RuntimeError("ids 不能为空")
            explicit_pool = None
            if "proxies" in payload:
                explicit_pool = parse_proxy_list(payload.get("proxies"))
            elif "proxyUrls" in payload:
                explicit_pool = parse_proxy_list(payload.get("proxyUrls"))
            elif "proxy" in payload:
                explicit_pool = parse_proxy_list(payload.get("proxy"))
            if explicit_pool is not None:
                if not explicit_pool:
                    raise RuntimeError("代理池不能为空")
                pool = explicit_pool
                assigned = [pool[i % len(pool)] for i in range(len(ids))]
                used_default_proxy = False
            else:
                defaults = self.external_api.defaults()
                default_pool = list(defaults.get("proxies") or [])
                if not default_pool:
                    raise RuntimeError("需要代理池（或先在外部 API 设置默认代理池）")
                pool = default_pool
                assigned = (self.external_api.take_proxies(len(ids))
                            if len(default_pool) > 1
                            else [default_pool[0]] * len(ids))
                used_default_proxy = True

            results: list = []
            unchanged: list = []
            for start in range(0, len(ids), PROXY_BULK_MAX):
                chunk_ids = ids[start:start + PROXY_BULK_MAX]
                chunk_urls = assigned[start:start + PROXY_BULK_MAX]
                out = self.get_hub().set_provider_proxies_bulk(
                    chunk_ids, chunk_urls, fallback=fallback_val)
                results.extend(out.get("results") or [])
                unchanged.extend(out.get("unchanged") or [])
            self._acct["ts"] = 0.0
            self.log.info(f"外部 API 批量设置代理：{len(ids)} 个账号"
                          f"（代理池 {len(pool)} 个，按账号轮换）")
            self.bump()
            return {"ok": True, "results": results, "unchanged": unchanged,
                    "usedDefaultProxy": used_default_proxy,
                    "proxyPoolSize": len(pool)}

        pid = str(payload.get("id") or payload.get("providerId") or "")
        if not pid:
            raise RuntimeError("需要账号 id（或 ids + 代理池批量设置）")
        clear = bool(payload.get("clear"))
        if clear:
            out = self.account_set_proxy(pid, "", fallback=fallback_val, clear=True)
            return {"ok": True, **out}

        explicit = None
        if "proxies" in payload:
            plist = parse_proxy_list(payload.get("proxies"))
            explicit = plist[0] if plist else ""
        elif "proxyUrls" in payload:
            plist = parse_proxy_list(payload.get("proxyUrls"))
            explicit = plist[0] if plist else ""
        elif "proxyUrl" in payload:
            explicit = clean_proxy(payload.get("proxyUrl"))
        elif "proxy" in payload:
            explicit = clean_proxy(payload.get("proxy"))

        if explicit is not None:
            if explicit:
                out = self.account_set_proxy(pid, explicit, fallback=fallback_val)
                return {"ok": True, **out}
            if fallback_val is not None:
                out = self.account_set_proxy(pid, "", fallback=fallback_val)
                return {"ok": True, **out}
            out = self.account_set_proxy(pid, "", clear=True)
            return {"ok": True, **out}

        if fallback_val is not None:
            out = self.account_set_proxy(pid, "", fallback=fallback_val)
            return {"ok": True, **out}

        defaults = self.external_api.defaults()
        default_pool = list(defaults.get("proxies") or [])
        if not default_pool:
            raise RuntimeError("需要 proxyUrl / proxies，或 clear=true（或先设置默认代理池）")
        assigned = (self.external_api.take_proxies(1)
                    if len(default_pool) > 1 else [default_pool[0]])
        out = self.account_set_proxy(pid, assigned[0])
        return {"ok": True, **out, "usedDefaultProxy": True,
                "proxyPoolSize": len(default_pool)}

    def external_delete_accounts(self, payload: dict) -> dict:
        """外部程序删除账号：单个 `id` 或批量 `ids` / `providerIds`。"""
        payload = payload if isinstance(payload, dict) else {}
        raw = payload.get("ids")
        if raw is None:
            raw = payload.get("providerIds")
        if raw is None:
            raw = payload.get("id")
        if raw is None:
            raw = payload.get("providerId")
        ids = _id_list(raw)
        if not ids:
            raise RuntimeError("需要账号 id（ids 数组或 id）")
        out = self.account_delete(ids)
        deleted = None
        if isinstance(out, dict):
            deleted = out.get("deleted")
        if deleted is None:
            deleted = len(ids)
        return {"ok": True, "requested": len(ids), "deleted": deleted,
                "deletedIds": ids, "result": out}

    def external_delete_invalid(self, payload: dict) -> dict:
        """外部程序删除某个平台下所有失效账号。"""
        payload = payload if isinstance(payload, dict) else {}
        slug = str(payload.get("slug") or payload.get("upstreamSlug")
                   or payload.get("upstream_slug") or "")
        if not slug:
            raise RuntimeError("需要 slug")
        out = self.account_delete_invalid(slug)
        deleted = None
        if isinstance(out, dict):
            deleted = out.get("deleted")
        return {"ok": True, "slug": slug, "deleted": deleted, "result": out}

    def external_replace_accounts(self, payload: dict) -> dict:
        """外部程序替换账号：先删旧账号，再用新凭据添加新账号入池。

        用于「账号无效 → 外部程序二次跑号拿到新凭据 → 删旧重新添加」的流程。
        注意顺序是先删后加（平台可能拒绝同一账号重复入池）；如果删成功但加失败，
        旧账号已经删除，错误信息会说明。
        """
        payload = payload if isinstance(payload, dict) else {}
        slug = str(payload.get("slug") or payload.get("upstreamSlug")
                   or payload.get("upstream_slug") or "")
        if not slug:
            raise RuntimeError("需要 slug")
        raw_ids = payload.get("ids")
        if raw_ids is None:
            raw_ids = payload.get("oldIds")
        if raw_ids is None:
            raw_ids = payload.get("old_ids")
        if raw_ids is None:
            raw_ids = payload.get("providerIds")
        if raw_ids is None:
            raw_ids = payload.get("id")
        if raw_ids is None:
            raw_ids = payload.get("providerId")
        ids = _id_list(raw_ids)
        if not ids:
            raise RuntimeError("需要旧账号 id（ids / oldIds / id）")

        if "keys" in payload:
            keys = payload.get("keys")
        elif "newKeys" in payload:
            keys = payload.get("newKeys")
        elif "new_keys" in payload:
            keys = payload.get("new_keys")
        else:
            keys = None
        if isinstance(keys, (list, tuple)):
            has_keys = any(str(x).strip() for x in keys)
        else:
            has_keys = bool(str(keys or "").strip())
        if not has_keys:
            raise RuntimeError("需要新凭据（keys / newKeys）")

        del_out = self.external_delete_accounts({"ids": ids})
        add_payload = dict(payload)
        add_payload["slug"] = slug
        add_payload["keys"] = keys
        try:
            add_out = self.external_add_accounts(add_payload)
        except Exception as e:  # noqa: BLE001
            raise RuntimeError(
                f"旧账号已删除 {del_out.get('deleted')} 个，但新账号添加失败：{e}") from e
        self.log.info(f"外部 API 替换账号（{slug}）：删旧 {del_out.get('deleted')} 个，"
                      f"加新 {add_out.get('created')} 个")
        return {
            "ok": True,
            "slug": slug,
            "deleted": del_out.get("deleted"),
            "deletedIds": ids,
            "created": add_out.get("created"),
            "failed": add_out.get("failed"),
            "id": add_out.get("id"),
            "ids": add_out.get("ids") or [],
            "results": add_out.get("results"),
            "proxyApplied": add_out.get("proxyApplied"),
            "proxyPoolSize": add_out.get("proxyPoolSize"),
            "proxyFallback": add_out.get("proxyFallback"),
            "usedDefaultProxy": add_out.get("usedDefaultProxy"),
            "usedDefaultFallback": add_out.get("usedDefaultFallback"),
        }

    def external_update_accounts(self, payload: dict) -> dict:
        """外部程序改账号：启用/停用（`enabled`）或改名字（`label`），支持单个/批量。"""
        payload = payload if isinstance(payload, dict) else {}
        raw = payload.get("ids")
        if raw is None:
            raw = payload.get("providerIds")
        if raw is None:
            raw = payload.get("id")
        if raw is None:
            raw = payload.get("providerId")
        ids = _id_list(raw)
        if not ids:
            raise RuntimeError("需要账号 id（ids 数组或 id）")
        label = payload.get("label")
        if label is not None:
            label = str(label)
        enabled = payload.get("enabled")
        if enabled is not None:
            enabled = bool(enabled)
        if label is None and enabled is None:
            raise RuntimeError("需要 enabled 或 label")
        results: list = []
        updated = 0
        for pid in ids:
            try:
                out = self.account_update(pid, label=label, enabled=enabled)
                results.append({"id": pid, "ok": True, "result": out})
                updated += 1
            except Exception as e:  # noqa: BLE001
                results.append({"id": pid, "ok": False, "error": str(e)})
        if updated == 0:
            raise RuntimeError(results[0].get("error") or "更新账号失败")
        return {"ok": True, "requested": len(ids), "updated": updated,
                "results": results}

    def external_recheck(self, payload: dict) -> dict:
        payload = payload if isinstance(payload, dict) else {}
        slug = str(payload.get("slug") or payload.get("upstreamSlug") or "")
        target = str(payload.get("target") or "recoverable")
        return {"ok": True, **self.recheck(slug, target)}

    def account_update(self, provider_id: str, label=None, enabled=None) -> dict:
        if not provider_id:
            raise RuntimeError("缺少账号 id")
        out = self.get_hub().update_provider(provider_id, label=label, enabled=enabled)
        self.log.info(f"更新账号 {provider_id}: {out}")
        self._acct["ts"] = 0.0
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
        self._acct["ts"] = 0.0
        self.bump()
        return out

    # -- 备用账号池 --------------------------------------------------------
    def pool_snapshot(self) -> dict:
        return self.account_pool.snapshot()

    def pool_add_tokens(self, slug: str, keys: str) -> dict:
        if slug:
            self.require_platform(slug)
        out = self.account_pool.add_tokens(slug, keys)
        if out.get("added"):
            self.log.info(f"备用账号池：加入 {out['added']} 个 token"
                          f"（{slug}）；重复 {out.get('duplicates', 0)} 个")
        return out

    def pool_remove_tokens(self, ids) -> dict:
        n = self.account_pool.remove_tokens(ids)
        if n:
            self.log.info(f"备用账号池：删掉 {n} 个备用 token")
        return {"removed": n}

    def pool_config(self, slug: str, **patch) -> dict:
        self.require_platform(slug)
        conf = self.account_pool.set_upstream(slug, **patch)
        self.log.info(f"备用账号池配置（{slug}）：{conf}")
        return conf

    def pool_check(self) -> dict:
        return {"results": self.pool_guard.check(force=True)}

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
        """每个平台当前实际生效的策略组合（没单独设过的 = 全局那个）。"""
        slugs = {str(r.get("slug")) for r in ((self.last or {}).get("rows") or [])
                 if r.get("slug")}
        slugs |= {str(u.get("slug"))
                  for u in ((self._acct.get("agg") or {}).get("upstreams") or [])
                  if u.get("slug")}
        return strategy_by_upstream(self.cfg, sorted(slugs), global_combo(self.cfg))

    def platforms(self) -> list:
        """我能挂单的平台：slug / 前缀 / 模型数 / 当前策略组合。界面的平台切换器用它。"""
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
        default = global_combo(self.cfg)
        per = dict(self.cfg.get("upstream_strategy") or {})
        for slug, item in out.items():
            own = per.get(slug)
            combo = None
            if own not in (None, "", {}):
                try:
                    from .params import combo_dict
                    combo = combo_dict(own)
                except (TypeError, ValueError):
                    combo = None
            item["strategy"] = dict(combo or default)
            item["strategyLabel"] = control.strategy_label(item["strategy"])
            item["strategyOwn"] = combo is not None
            item["label"] = item["prefix"] or slug
        return sorted(out.values(), key=lambda x: x["slug"])

    def set_strategy(self, value: str = "", slug: str = "",
                     target: str = "", action: str = "", unit: str = "") -> dict:
        """换策略组合：给 slug = 只改这个平台，不给 = 改全局默认（**并清掉各平台的单独设置**）。

        `value` 可以是 "目标:策略:幅度"，也可以分开传 target / action / unit。
        ⚠ 只改策略，**不解锁手动价**（手动 > 范围 > 策略；手动价有自己的有效期）。
        """
        if not value and (target or action or unit):
            value = ":".join((target or "ref", action or "match", unit or "pct"))
        try:
            from .params import parse_combo
            selected = ":".join(parse_combo(value))
        except (TypeError, ValueError) as e:
            raise RuntimeError(str(e)) from None
        store = Store(self.state)
        cleared = 0
        combo = dict(zip(("strategy_target", "strategy_action", "strategy_unit"),
                         selected.split(":")))
        if slug:
            table = dict(self.cfg.get("upstream_strategy") or {})
            table[slug] = selected
            self.update_cfg({"upstream_strategy": table})
        else:
            patch = dict(combo)
            table = self.cfg.get("upstream_strategy")
            if isinstance(table, dict) and table:
                cleared = len(table)
                patch["upstream_strategy"] = {}
            self.update_cfg(patch)
        store.put_strategy_seen(store.strategy_rev(), {
            name: ":".join((c["strategy_target"], c["strategy_action"], c["strategy_unit"]))
            for name, c in self.strategy_map().items()})
        self.save_state()
        label = control.strategy_label(combo)
        self.log.info(f"策略切到「{label}」"
                      f"（{'平台 ' + slug if slug else '全部平台'}）"
                      f"{f'：清掉 {cleared} 个平台的单独设置' if cleared else ''}")
        return {"ok": True, "slug": slug or None, "strategy": combo,
                "label": label, "cleared": cleared, "strategies": self.strategy_map()}

    # ---------- 条件策略（全局 / 平台 / 模型）----------
    def strategy_settings(self) -> dict:
        """给「条件策略」弹窗用：各作用域当前默认组合、规则、继承关系、冲突提示。"""
        slugs = set()
        model_slugs: dict = {}
        for r in ((self.last or {}).get("rows") or []):
            slug = str(r.get("slug") or "")
            model = str(r.get("model") or "")
            if slug:
                slugs.add(slug)
            if model:
                model_slugs[model] = slug
                if slug:
                    slugs.add(slug)
        for u in ((self._acct.get("agg") or {}).get("upstreams") or []):
            if u.get("slug"):
                slugs.add(str(u["slug"]))
        for u in ((self.mine.get("pool") or {}).get("upstreams") or []):
            if u.get("upstreamSlug"):
                slugs.add(str(u["upstreamSlug"]))
        slugs |= set((self.cfg.get("upstream_strategy") or {}).keys())
        conf = rules_mod.config_of(self.cfg)
        slugs |= set((conf.get("upstreams") or {}).keys())
        for model in list((conf.get("models") or {}).keys()) + list((conf.get("model_default") or {}).keys()):
            model_slugs.setdefault(str(model), "")
        return strategy_mod.settings(self.cfg, sorted(slugs), model_slugs)

    def set_strategy_scope(self, payload: dict) -> dict:
        """保存某个作用域的默认组合 / 条件规则；`inherit=True` 清除这一层的单独设置。"""
        payload = payload if isinstance(payload, dict) else {}
        scope = str(payload.get("scope") or "global").strip().lower()
        inherit = bool(payload.get("inherit"))
        has_combo = "combo" in payload
        has_rules = "rules" in payload
        conf = rules_mod.normalize_config(self.cfg.get("strategy_rules"))
        patch: dict = {}
        rules_dirty = False

        if scope == "global":
            if has_combo and payload.get("combo") is not None:
                target, action, unit = rules_mod.parse_combo(payload.get("combo"))
                patch.update({"strategy_target": target, "strategy_action": action,
                              "strategy_unit": unit})
            if has_rules:
                conf["global"] = rules_mod.normalize_rules(payload.get("rules") or [])
                rules_dirty = True
            if not patch and not rules_dirty:
                raise RuntimeError("没有要保存的全局策略")
        elif scope == "upstream":
            slug = str(payload.get("slug") or "").strip()
            if not slug:
                raise RuntimeError("缺少平台 slug")
            table = dict(self.cfg.get("upstream_strategy") or {})
            if inherit:
                if slug in table:
                    table.pop(slug, None)
                    patch["upstream_strategy"] = table
                if slug in conf["upstreams"]:
                    conf["upstreams"].pop(slug, None)
                    rules_dirty = True
            else:
                if not has_combo and not has_rules:
                    raise RuntimeError("没有要保存的平台策略")
                if has_combo:
                    if payload.get("combo") is None:
                        if slug in table:
                            table.pop(slug, None)
                            patch["upstream_strategy"] = table
                    else:
                        table[slug] = rules_mod.combo_key(payload.get("combo"))
                        patch["upstream_strategy"] = table
                if has_rules:
                    if payload.get("rules") is None:
                        if slug in conf["upstreams"]:
                            conf["upstreams"].pop(slug, None)
                            rules_dirty = True
                    else:
                        conf["upstreams"][slug] = rules_mod.normalize_rules(payload.get("rules"))
                        rules_dirty = True
        elif scope == "model":
            model = str(payload.get("model") or "").strip()
            if not model:
                raise RuntimeError("缺少模型名")
            if inherit:
                if model in conf["model_default"]:
                    conf["model_default"].pop(model, None)
                    rules_dirty = True
                if model in conf["models"]:
                    conf["models"].pop(model, None)
                    rules_dirty = True
            else:
                if not has_combo and not has_rules:
                    raise RuntimeError("没有要保存的模型策略")
                if has_combo:
                    if payload.get("combo") is None:
                        if model in conf["model_default"]:
                            conf["model_default"].pop(model, None)
                            rules_dirty = True
                    else:
                        conf["model_default"][model] = rules_mod.combo_key(payload.get("combo"))
                        rules_dirty = True
                if has_rules:
                    if payload.get("rules") is None:
                        if model in conf["models"]:
                            conf["models"].pop(model, None)
                            rules_dirty = True
                    else:
                        conf["models"][model] = rules_mod.normalize_rules(payload.get("rules"))
                        rules_dirty = True
        else:
            raise RuntimeError("作用域只能是 global / upstream / model")

        if rules_dirty:
            patch["strategy_rules"] = conf
        if patch:
            self.update_cfg(patch)
        return {"ok": True, "settings": self.strategy_settings()}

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

        停售会顺便记一条"停售记录"（停售那一刻的市场主力档 + 到点时间）：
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
                          "（防砸价 / 压价额度用完 / 价格异常 不是熔断，下一轮会自己重判）")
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
                         manualUntil=None, manualPermanent=False, action="hold",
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
        if not self.cfg.get("api_key") and not self.demo:
            raise RuntimeError("还没有配置 API key")
        self.verify_key()
        with self.lock:
            t0 = time.time()
            self._partial_ts = 0.0
            engine = Engine(self.get_hub(), self.cfg, self.state, self.log,
                            on_progress=lambda rows, rep: self._publish_partial(rows, rep, live),
                            income_mark=dict(self._income))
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
        if not self.cfg.get("api_key") and not self.demo:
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
    def manual_ask(self, slug: str, uuid: str, pct_off: float,
                   mode: str = "countdown", minutes: float = 15.0,
                   until: Optional[float] = None) -> dict:
        """手动改价：优先级最高（手动 > 范围 > 策略），有效期由用户自己选。

        mode：
            countdown  倒计时（默认 15 分钟，可改 minutes）
            until      到某个时刻（传 until = epoch 秒）
            permanent  永久（只能手动「解锁」）
        """
        if not self.cfg.get("api_key") and not self.demo:
            raise RuntimeError("还没有配置 API key")
        if not slug or not uuid:
            raise RuntimeError("缺少 slug / uuid")
        try:
            pct = round(float(pct_off), 1)
        except (TypeError, ValueError):
            raise RuntimeError("pctOff 必须是数字") from None
        if not (PCT_MIN <= pct <= PCT_MAX):
            raise RuntimeError(f"pctOff 必须在 {PCT_MIN} ~ {PCT_MAX} 之间")
        mode = str(mode or "countdown").strip().lower()
        if mode not in ("countdown", "until", "permanent"):
            raise RuntimeError("有效期只能是 countdown / until / permanent")
        now = time.time()
        if mode == "countdown":
            try:
                minutes = float(minutes)
            except (TypeError, ValueError):
                raise RuntimeError("倒计时必须是分钟数") from None
            if minutes <= 0:
                raise RuntimeError("倒计时必须大于 0 分钟")
        elif mode == "until":
            try:
                until_ts = float(until or 0.0)
            except (TypeError, ValueError):
                raise RuntimeError("到点时间必须是时间戳") from None
            if until_ts <= now:
                raise RuntimeError("到点时间必须晚于现在")
        row = next((r for r in ((self.last or {}).get("rows") or [])
                    if r.get("uuid") == uuid and r.get("slug") == slug), None) or {}
        p = resolve(self.cfg, row.get("model") or f"{slug}/{uuid}")
        # 「手动 > 范围」：手动价不再被折扣范围拦下。仍然守住平台硬边界（50~99.9），
        # 越界只提醒一句，不拒单 —— 用户亲手按的就是最高优先级。
        lim = bounds_mod.bounds(row.get("official"),
                                max_pct_off=None,
                                min_pct_off=None,
                                min_price_pct_of_official=p.get("min_price_pct_of_official"))
        if not lim.fits(pct):
            self.log.warn(f"手动改价超出护栏：{lim.explain(pct)}（手动价照常下发）")
        dry = bool(self.cfg.get("dry_run", True))
        lock = make_manual(row.get("model") or f"{slug}/{uuid}", pct, now,
                           mode=mode, minutes=minutes, until=until)
        if not dry:
            self.get_hub().set_ask(slug, uuid, pct)
            # 模型键必须跟引擎一样是 prefix/upstreamModelId —— 以前这里写的是 slug/uuid，
            # 于是这条"手动改价"记录永远命不中真正的模型（冷却和锁定都不生效，用户看不见）。
            model_key = row.get("model") or f"{slug}/{uuid}"
            with self.lock:
                store = Store(self.state)
                prev = store.model(model_key)
                # 保留最近写过的价：平台按账号分批生效新价，簿里可能同时留着旧价和
                # 中间价那一档；手动改价如果把 prev_pcts 清空，引擎就认不出那些自己。
                recent = ((prev.pct_off, *prev.prev_pcts) if prev is not None else ())
                keep = tuple(x for x in recent
                             if x is not None and abs(float(x) - float(pct)) > 1e-9)[:4]
                tier = prev.tier if (prev is not None and prev.pct_off == pct) else None
                same_pct = (prev is not None and prev.pct_off is not None
                            and abs(float(prev.pct_off) - float(pct)) < 1e-9)
                store.put_model(ModelRecord(model_key, pct_off=pct, price=None,
                                            since=now, reason="manual",
                                            slug=slug, uuid=uuid,
                                            prev_pcts=keep, tier=tier,
                                            effective_units=(prev.effective_units
                                                             if prev is not None else None),
                                            effective_pct=(prev.effective_pct
                                                           if same_pct else None)))
                store.put_manual(lock)
                self.save_state()
            if mode == "permanent":
                self.log.info(f"手动改价 {model_key} -> pctOff {pct}：永久锁定"
                              f"（点「解锁」才恢复策略）")
            else:
                self.log.info(f"手动改价 {model_key} -> pctOff {pct}："
                              f"锁定到 {time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(lock.until))}"
                              f" 之前不覆盖")
        else:
            self.log.info(f"手动改价 {slug}/{uuid} -> pctOff {pct}（dry-run 未下发）")
        if not dry:
            self._patch_snapshot(uuid, pct, manual_until=lock.until,
                                 permanent=lock.permanent)
        self.bump()
        return {"ok": True, "applied": not dry, "pctOff": pct, "dry_run": dry,
                "mode": mode, "until": lock.until, "permanent": lock.permanent,
                "locked_seconds": (0 if (dry or lock.permanent)
                                   else max(0, int(lock.until - now)))}

    def _patch_snapshot(self, uuid: str, pct: float, manual_until: Optional[float] = None,
                        permanent: bool = False) -> None:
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
            if manual_until is not None or permanent:
                # 状态也要跟着变：手动价是一段持续状态，界面靠 reason 派生 stateLabel
                text = (f"手动价 {pct}%，永久锁定（点「解锁」才恢复策略）" if permanent
                        else f"手动价 {pct}%，锁定中不覆盖")
                changes.update({
                    "reason": control.Reason.HOLD_MANUAL.value,
                    "reasonKind": control.kind_for(control.Reason.HOLD_MANUAL),
                    "stateLabel": control.state_label(control.Reason.HOLD_MANUAL),
                    "actionLabel": control.short_label(control.Reason.HOLD_MANUAL),
                    "action": "hold",
                    "reasonText": text,
                    "manualUntil": (None if permanent else manual_until),
                    "manualPermanent": bool(permanent),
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
        raw_total = (pool.get("balances") or {}).get("publisherEarningsUsdc")
        try:
            total = float(raw_total) if raw_total not in (None, "") else None
        except (TypeError, ValueError):
            total = None
        now = time.time()
        with self._mine_lock:
            if total is not None:
                self._income = income_mod.advance(self._income, total, now)
            inc = income_mod.fields(self._income)
        with self.lock:
            changed = (pool != self.mine.get("pool")) or (asks != self.mine.get("asks"))
            self.mine = {"ts": now, "pool": pool, "asks": asks, "ask_rows": ask_rows,
                         "error": ""}
            snap = {"ts": now, "balances": pool.get("balances") or {},
                    "upstreams": pool.get("upstreams") or [], "totals": pool.get("totals") or {},
                    "asks": asks, "income": inc}
        # 账号池的剩余积分要读账号行（两页）；10 秒一次（实时）。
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

        日志里每个 decision 行都带着当时的成交笔数 / 我的价 / 市场最便宜档 / 对手家数，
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
        """读一次账号池并聚合：总共 / 在售 / 冷却 / 失效 / 耗尽 + 各类剩余积分与解冻时间。

        为什么不是每次 tick 都读：`/publisher/providers` 一页只给 100 个账号，
        我 115 个账号要两页（14KB gzip），每 30 秒一次 ≈ 4 次/分钟。额度变化没这么快，
        但「清除失效」和用户点「刷新」时要立刻看到结果 -> `force=True`。

        `summary` 是 `/publisher/pool` 的原始返回（计数用它，平台口径为准）。
        """
        now = time.time()
        cached = self._acct.get("agg") or pool_mod.empty(now)
        if not force and self._acct.get("ts") and now - float(self._acct["ts"]) < ACCOUNTS_TTL:
            return cached
        if not self.cfg.get("api_key") and self.hub is None:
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
        old = self._acct.get("agg") or {}
        changed = any(old.get(k) != agg.get(k)
                      for k in ("total", "onsale", "cooling", "valid", "invalid",
                                "drained", "remaining", "coolingUntil", "drainedUntil"))
        self._acct = {"ts": now, "agg": agg, "error": ""}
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
            if self.demo or not cfg.get("api_key"):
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

        只改市场侧（最便宜档 / 档数 / 卖家数 / 主力档 …）：目标价、原因、动作都属于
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
            # 同一份"写价前的档位家数"。否则每 7 秒刷一次，主力档/对方家数会被另一套
            # k（在售数）重算一遍 —— 界面上一行里两个数互相打架（2026-12-02）。
            model_key = str(row.get("model") or "")
            rec = store.model(model_key)
            mine_age = None
            if rec is not None and rec.since:
                mine_age = max(0.0, time.time() - float(rec.since))
            try:
                tiers = (self.session.calibrated_tiers().get(model_key)
                         if self.session is not None else None)
                facts = sensing.build(
                    ask, card, None, model_key,
                    my_live=live.get(slug), also_mine=(row.get("myPctOff"),),
                    my_total=total.get(slug), sus_pct=sus, sales={},
                    mine_age=mine_age,
                    prev_tier=(rec.tier if rec is not None else None),
                    prev_tier_pct=(rec.pct_off if rec is not None else None),
                    ref_min_pct_of_mine=self.cfg.get("ref_min_pct_of_mine"),
                    ref_min_units=self.cfg.get("ref_min_units"),
                    effective_units=(rec.effective_units if rec is not None else None),
                    effective_pct=(rec.effective_pct if rec is not None else None),
                    my_tiers=tiers)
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
                if (self.cfg.get("auto_run") and self.cfg.get("api_key")
                        and time.time() - self._last_attempt >= backoff
                        and self.job.get("state") != "running"):
                    self.start_run(live_requested=not bool(self.cfg.get("dry_run", True)))
            except Exception:  # noqa: BLE001
                pass
            self._wake.wait(2.0)
            self._wake.clear()

    # ---------- 停售期间的主动探测 ----------
    def _pool_loop(self) -> None:
        """备用账号池：只查监控中的少量账号，低额度就补号（每 5 秒看一眼配置）。

        真正的频率由每个 upstream 的 `checkSeconds` 决定（默认 15 秒）。
        默认不扫全部账号 —— `check()` 只对 `monitored` 里的 id 调一次
        `/publisher/providers/usage-windows?ids=...`。
        """
        while True:
            try:
                if self.cfg.get("api_key") and not self.demo:
                    self.pool_guard.check()
            except Exception as e:  # noqa: BLE001
                self.log.warn(f"备用账号池检查失败：{type(e).__name__}: {e}")
            time.sleep(5.0)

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
        # 不扣的话"主力档回升了没"其实是在拿我自己的价跟自己比。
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

    def status(self) -> dict:
        last = self.last or {}
        interval = max(60, int(self.cfg.get("interval_seconds") or 300))
        realtime = self._realtime()
        auto = (not realtime) and bool(self.cfg.get("auto_run")) and bool(self.cfg.get("api_key"))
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
            "hasKey": bool(self.cfg.get("api_key")) or self.demo,
            "keyMasked": mask_key(self.cfg.get("api_key")),
            "dryRun": bool(self.cfg.get("dry_run", True)),
            "autoRun": bool(self.cfg.get("auto_run")),
            "intervalSeconds": interval,
            "realtime": realtime,
            "realtimeStats": session_stats,
            # 平台调用量 / 每分钟节奏 / 429 次数：排查"数据变慢"先看这三个数
            "apiCalls": getattr(self.get_hub(), "calls", 0) if self.cfg.get("api_key") else 0,
            "apiPerMin": (getattr(getattr(self.get_hub(), "limiter", None), "used", lambda: 0)()
                          if self.cfg.get("api_key") else 0),
            "apiCap": (getattr(getattr(self.get_hub(), "limiter", None), "per_minute", 0)
                       if self.cfg.get("api_key") else 0),
            "rateLimited": getattr(self.get_hub(), "rate_limited", 0) if self.cfg.get("api_key") else 0,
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
            # 账号池：总共 / 在售 / 冷却 / 失效 / 耗尽 + 各类剩余积分与解冻时间
            "accounts": self._acct.get("agg") or pool_mod.empty(),
            "accountsAge": (round(time.time() - self._acct["ts"], 1)
                            if self._acct.get("ts") else None),
            # 平台切换器：slug / 前缀 / 模型数 / 当前策略组合（多平台各认各的）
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

    def _external_authorized(self) -> bool:
        """外部程序接口：只认 `X-API-Key`（或 `Authorization: Bearer`）里的外部 API Key。"""
        got = self.headers.get("X-API-Key") or ""
        if not got:
            auth = self.headers.get("Authorization") or ""
            if auth.lower().startswith("bearer "):
                got = auth[7:].strip()
        return CONSOLE.external_api.authorized(got)

    def _external_get(self, path: str, q: dict):
        if path in ("/api/ext/docs", "/api/ext/docs/"):
            return self._send(200, docs_html().encode("utf-8"),
                              "text/html; charset=utf-8")
        if path == "/api/ext/openapi.json":
            return self._json(openapi_document())
        if path == "/api/ext/status":
            force = (q.get("force") or ["0"])[0] in ("1", "true", "yes")
            return self._json(CONSOLE.external_status(force=force))
        if path == "/api/ext/accounts":
            force = (q.get("force") or ["0"])[0] in ("1", "true", "yes")
            return self._json(CONSOLE.external_accounts(
                (q.get("slug") or [""])[0],
                (q.get("status") or [""])[0],
                force=force))
        if path == "/api/ext/pool":
            force = (q.get("force") or ["0"])[0] in ("1", "true", "yes")
            return self._json(CONSOLE.external_pool(
                (q.get("slug") or [""])[0], force=force))
        return self._err(404, f"未知接口 {path}")

    def _external_post(self, path: str, body: dict):
        if path == "/api/ext/accounts/add":
            return self._json(CONSOLE.external_add_accounts(body))
        if path == "/api/ext/accounts/delete":
            return self._json(CONSOLE.external_delete_accounts(body))
        if path == "/api/ext/accounts/delete-invalid":
            return self._json(CONSOLE.external_delete_invalid(body))
        if path == "/api/ext/accounts/replace":
            return self._json(CONSOLE.external_replace_accounts(body))
        if path == "/api/ext/accounts/update":
            return self._json(CONSOLE.external_update_accounts(body))
        if path == "/api/ext/accounts/proxy":
            return self._json(CONSOLE.external_set_proxy(body))
        if path == "/api/ext/recheck":
            return self._json(CONSOLE.external_recheck(body))
        return self._err(404, f"未知接口 {path}")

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
            if path in PUBLIC_DOC_PATHS:
                return self._guard(lambda: self._external_get(path, q))
            if path.startswith("/api/ext/"):
                if not self._external_authorized():
                    return self._err(401, "需要外部 API Key（请求头 X-API-Key）")
                return self._guard(lambda: self._external_get(path, q))
            if not self._authorized(q):
                return self._err(401, "需要访问 token")
            if path == "/api/status":
                return self._json(CONSOLE.status())
            if path == "/api/ext-config":
                return self._json(CONSOLE.external_config())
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
            if path == "/api/pool":
                return self._json(CONSOLE.pool_snapshot())
            if path == "/api/strategies":
                return self._json(CONSOLE.strategy_settings())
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
        if path.startswith("/api/ext/"):
            if not self._external_authorized():
                return self._err(401, "需要外部 API Key（请求头 X-API-Key）")
            body = self._body()
            return self._guard(lambda: self._external_post(path, body))
        if not self._authorized(q):
            return self._err(401, "需要访问 token")
        body = self._body()

        def handle():
            if path == "/api/ext-config":
                return self._json(CONSOLE.external_config_update(body))
            if path == "/api/proxy-test":
                return self._json(CONSOLE.proxy_test(body.get("proxy_url")))
            if path == "/api/run":
                return self._json(CONSOLE.start_run(live_requested=bool(body.get("live")),
                                                    force_dry=bool(body.get("dry"))))
            if path == "/api/run-sync":
                return self._json(CONSOLE.run(live_requested=bool(body.get("live")),
                                              force_dry=bool(body.get("dry"))))
            if path == "/api/mine":
                return self._json(CONSOLE.refresh_mine())
            if path == "/api/ask":
                return self._json(CONSOLE.manual_ask(
                    str(body.get("slug") or ""), str(body.get("uuid") or ""),
                    float(body.get("pctOff")),
                    mode=str(body.get("mode") or "countdown"),
                    minutes=float(body.get("minutes") or 15),
                    until=(None if body.get("until") in (None, "") else float(body.get("until")))))
            if path == "/api/recheck":
                return self._json(CONSOLE.recheck(str(body.get("slug") or ""),
                                                  str(body.get("target") or "recoverable")))
            # ---- 策略组合（按平台）----
            if path == "/api/strategy":
                return self._json(CONSOLE.set_strategy(
                    str(body.get("value") or ""), str(body.get("slug") or ""),
                    target=str(body.get("target") or ""),
                    action=str(body.get("action") or ""),
                    unit=str(body.get("unit") or "")))
            if path == "/api/strategies/save":
                return self._json(CONSOLE.set_strategy_scope(body))
            # ---- 账号管理 ----
            if path == "/api/accounts/add":
                proxy_raw = body.get("proxy")
                proxies_raw = body.get("proxies") if "proxies" in body else None
                if proxies_raw is None and isinstance(proxy_raw, (list, tuple)):
                    proxies_raw = proxy_raw
                    proxy_raw = ""
                return self._json(CONSOLE.account_add(
                    str(body.get("slug") or ""),
                    str(body.get("keys") or ""),
                    str(body.get("labelPrefix") or ""),
                    proxy=(proxy_raw if isinstance(proxy_raw, str) else ""),
                    proxy_fallback=(None if body.get("proxyFallback") is None
                                    else bool(body.get("proxyFallback"))),
                    probe_model=str(body.get("probeModel") or ""),
                    monthly_spend_cap_usdc=body.get("monthlySpendCapUsdc"),
                    proxies=proxies_raw))
            if path == "/api/accounts/proxy":
                return self._json(CONSOLE.external_set_proxy(body))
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
            if path == "/api/sell":
                return self._json(CONSOLE.start_sell(
                    body.get("models") or [],
                    bool(body.get("enabled", False)),
                    body.get("minutes")))
            if path == "/api/accounts/delete-invalid":
                return self._json(CONSOLE.account_delete_invalid(str(body.get("slug") or "")))
            # ---- 备用账号池 ----
            if path == "/api/pool/tokens":
                return self._json(CONSOLE.pool_add_tokens(str(body.get("slug") or ""),
                                                          str(body.get("keys") or "")))
            if path == "/api/pool/delete":
                return self._json(CONSOLE.pool_remove_tokens(body.get("ids") or []))
            if path == "/api/pool/config":
                return self._json(CONSOLE.pool_config(
                    str(body.get("slug") or ""),
                    enabled=body.get("enabled"),
                    target=body.get("target"),
                    metric=body.get("metric"),
                    pct=body.get("pct"),
                    tiers=body.get("tiers"),
                    checkSeconds=body.get("checkSeconds")))
            if path == "/api/pool/check":
                return self._json(CONSOLE.pool_check())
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
