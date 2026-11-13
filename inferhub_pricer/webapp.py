#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""InferHub 自动调价 —— Web 控制台后端。

纯标准库 HTTP 服务（http.server），复用 ih 包的采集 / 决策 / 下发逻辑，
给 web/ 下的 React 前端提供 JSON API + SSE 实时日志。

    python server.py                     # http://127.0.0.1:8787
    python server.py --port 9000 --open
    python server.py --demo              # 假市场数据（不碰真实账号）
    python server.py --host 0.0.0.0      # 自动生成访问 token（打印带 ?token= 的 URL）

设计要点
  · 跑一轮是**异步任务**（一轮可能 10~40 秒），前端轮询 /api/job，不会请求超时
  · 公开行情用 stale-while-revalidate 缓存，永不阻塞接口
  · config.json / state.json 原子写
  · 非本机绑定时强制 token 鉴权（否则同网段任何人都能改你的价）
"""
from __future__ import annotations

import argparse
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

from .__about__ import __version__ as VERSION
from .api import PUBLIC_CATALOG_URL, ApiError, Hub, get_public_json
from . import ladder, sensing
from .engine import PAUSE_MINUTES, RECOVER_PP, Engine
from .fsutil import atomic_write_json, read_json
from .log import Log
from .params import effective_max_pct, SPECS, fill_defaults, prune, resolve, schema, validate_patch
from .price import PCT_MAX, PCT_MIN, TICK_PP, fmt, pct_of
from .transport import RateLimiter

PACKAGE_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = PACKAGE_DIR.parent          # 从源码运行时 = 仓库根目录
# 配置 / 状态 / 日志放哪：默认当前工作目录，可用环境变量覆盖（Docker / 服务端部署）
PAUSE_PROBE = 20              # 停售期间多久探一次市场（秒）：1~5 分钟的停售要靠它及时恢复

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
PUBLIC_TTL = 120.0            # 公开行情缓存秒数
PUBLIC_RETRY = 15.0           # 拉取失败后的重试间隔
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

    def __init__(self, mine=None) -> None:
        self.lock = threading.Lock()
        self.rows: list[dict] = []
        self.ts = 0.0
        self.error = ""
        self._refreshing = False
        self._last_try = 0.0
        self._attempts = 0
        self._last_rates: dict[str, float] = {}
        self.mine = mine          # () -> {模型: (我的 pctOff, 我的账号数)}，用于把"我自己"从供给里剔掉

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
            self._start(cfg)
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

    def _start(self, cfg: dict) -> None:
        with self.lock:
            if self._refreshing:
                return
            self._refreshing = True
            self._last_try = time.time()
        threading.Thread(target=self._refresh, args=(dict(cfg),), daemon=True).start()

    # -- 刷新 --
    def _refresh(self, cfg: dict) -> None:
        parts: dict = {}

        def fetch(key: str, url: str) -> None:
            try:
                parts[key] = get_public_json(
                    url, timeout=PUBLIC_TIMEOUT, transport=cfg.get("transport", "auto"),
                    insecure_tls=bool(cfg.get("insecure_tls", False)))
            except Exception as e:  # noqa: BLE001
                parts[key] = e

        base = (cfg.get("base_url") or "https://inferhub.dev/api").rstrip("/")
        threads = [threading.Thread(target=fetch, args=("market", f"{base}/market"), daemon=True),
                   threading.Thread(target=fetch, args=("catalog", PUBLIC_CATALOG_URL), daemon=True)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(PUBLIC_TIMEOUT + 5)
        try:
            rows, err = self._build(cfg, parts)
        except Exception as e:  # noqa: BLE001
            rows, err = [], f"行情组装失败: {type(e).__name__}: {e}"
        with self.lock:
            self._attempts += 1
            self._refreshing = False
            self.error = err
            if rows:
                self.rows = rows
                self.ts = time.time()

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
        ratio = 4.0            # 与 control.DUMP_OUTLIER_RATIO 一致：离群太多就不跟
        try:
            mine = (self.mine() or {}) if self.mine else {}
        except Exception:  # noqa: BLE001
            mine = {}

        rows: list[dict] = []
        for item in (catalog.get("data") or []):
            pricing = item.get("pricing") or {}
            asks_in = sorted(float(a) for a in (pricing.get("asks_in") or []) if a)
            if not asks_in:
                continue
            asks_out = sorted(float(a) for a in (pricing.get("asks_out") or []) if a)
            o_in = float(pricing.get("official_in") or 0) or None
            o_out = float(pricing.get("official_out") or 0) or None
            tick = (o_in or 0.0) * TICK_PP / 100.0 or 0.0

            # 公开目录里的挂单是「所有人的」，包含我自己。能定位到我的报价时先把我自己摘掉，
            # 这样"对手供给"才是纯对手（否则会把自己当成对手，白让利润）。
            my_units = None
            my_removed = 0
            rivals = asks_in
            if o_in and item["id"] in mine:
                my_pct, my_units = mine[item["id"]]
                my_price = o_in * (1 - float(my_pct) / 100.0)
                tol = max(0.5 * tick, my_price * 0.0005)
                kept = []
                for a in asks_in:
                    if my_removed < int(my_units) and abs(a - my_price) <= tol:
                        my_removed += 1
                        continue
                    kept.append(a)
                rivals = kept
            if not rivals:
                # 只有我自己在卖（或摘完就空了）：没有对手
                rows.append({
                    "model": item["id"],
                    "family": item.get("upstream_label") or item.get("owned_by") or "",
                    "officialIn": o_in, "officialOut": o_out,
                    "floorIn": round(asks_in[0], 8),
                    "floorOut": round(asks_out[0], 8) if asks_out else None,
                    "floorPctOff": round(100 * (1 - asks_in[0] / o_in), 2) if o_in else None,
                    "floorUnits": 0, "tier": 0, "supply": 0,
                    "myUnits": my_units, "mineRemoved": my_removed,
                    "second": None, "secondPctOff": None,
                    "maxAskIn": round(asks_in[-1], 8), "spreadX": None,
                    "lastRate": rates.get(item["id"]),
                    "lastRatePctOff": (round(100 * (1 - rates[item["id"]] / o_in), 2)
                                       if (o_in and rates.get(item["id"])) else None),
                    "supportsCache": bool(item.get("supports_cache")),
                    "modality": item.get("modality"), "flag": "",
                })
                continue

            floor = rivals[0]
            tied = [a for a in rivals if a <= floor + 0.5 * tick]
            higher = [a for a in rivals if a > floor + 0.5 * tick]
            second = higher[0] if higher else None
            flag = ""
            if o_in and sus_pct and floor < o_in * sus_pct / 100.0:
                flag = "dump"
            elif ratio and second and floor * ratio < second:
                flag = "outlier"
            rows.append({
                "model": item["id"],
                "family": item.get("upstream_label") or item.get("owned_by") or "",
                "officialIn": o_in,
                "officialOut": o_out,
                "floorIn": round(floor, 8),
                "floorOut": round(asks_out[0], 8) if asks_out else None,
                "floorPctOff": round(100 * (1 - floor / o_in), 2) if o_in else None,
                "floorUnits": len(tied),
                "tier": len(tied),
                "supply": len(rivals),
                "myUnits": my_units,
                "mineRemoved": my_removed,
                "second": round(second, 8) if second else None,
                "secondPctOff": round(100 * (1 - second / o_in), 2) if (o_in and second) else None,
                "maxAskIn": round(rivals[-1], 8),
                "spreadX": round(rivals[-1] / floor, 1) if floor else None,
                "lastRate": rates.get(item["id"]),
                "lastRatePctOff": (round(100 * (1 - rates[item["id"]] / o_in), 2)
                                   if (o_in and rates.get(item["id"])) else None),
                "supportsCache": bool(item.get("supports_cache")),
                "modality": item.get("modality"),
                "flag": flag,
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
                "age": round(time.time() - self.ts, 1) if self.ts else None,
                "refreshing": self._refreshing,
                "error": self.error,
                "attempts": self._attempts,
                "stats": {
                    "models": len(rows),
                    "dump": sum(1 for r in rows if r["flag"]),
                    "tierGt1": sum(1 for r in rows if r["floorUnits"] > 1),
                },
                "rows": rows,
            }


# ---------------------------------------------------------------------------
# 控制台状态（配置 / 状态 / 任务 / 日志）
# ---------------------------------------------------------------------------
def _market_ref_pct(card: Optional[dict], official: float) -> Optional[float]:
    """从目录卡算这个模型现在的市场主力价（折扣 %）。停售期间界面就看这个。"""
    if not card or not official:
        return None
    try:
        units = ladder.build_ladder(card, None, 0, side="in").units
    except Exception:                             # noqa: BLE001
        return None
    ref_price = sensing.market_reference(units)[0]
    return pct_of(official, ref_price) if ref_price else None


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
        self.public = PublicMarket(mine=self._my_positions)
        self._wake = threading.Event()
        self._last_attempt = 0.0
        self._fail_streak = 0
        threading.Thread(target=self._auto_loop, name="auto-pricer", daemon=True).start()
        threading.Thread(target=self._pause_loop, name="pause-watcher", daemon=True).start()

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
        """配置里的"最高出价"变了 -> 立刻同步到快照的每一行（不等下一轮引擎）。"""
        if not self.last:
            return
        rows = []
        for r in self.last.get("rows") or []:
            model = r.get("model") or ""
            try:
                pct, src = effective_max_pct(self.cfg, model)
            except Exception:                     # noqa: BLE001
                pct, src = None, r.get("maxPctOffSource")
            if r.get("modelEnabled") is False:
                rows.append(r)                    # 停售的行不显示上限，别动它
                continue
            r = dict(r)
            r["maxPctOff"] = pct
            r["maxPctOffSource"] = src
            rows.append(r)
        self.last = {**self.last, "rows": rows, "ts": self.last.get("ts"), "rev": self.rev}

    def _patch_rows(self, models, **fields) -> None:
        """把若干行的字段改成新值（操作后界面立刻反映的关键）。"""
        if not self.last:
            return
        names = set(models or [])
        rows = []
        for r in self.last.get("rows") or []:
            if r.get("model") in names:
                r = {**r, **fields}
            rows.append(r)
        self.last = {**self.last, "rows": rows, "rev": self.rev}

    def public_cfg(self) -> dict:
        out = resolve(self.cfg)
        # 只读项（日志/状态文件名）不暴露给前端，避免"回写整份配置"时被拒
        for spec in SPECS:
            if not spec.editable:
                out.pop(spec.key, None)
        out["api_key"] = mask_key(self.cfg.get("api_key"))
        out["has_key"] = bool(self.cfg.get("api_key"))
        return out

    def update_cfg(self, patch: dict) -> dict:
        result = validate_patch(patch, base=self.cfg)
        result.raise_if_invalid()
        self.cfg.update(result.applied)
        if result.applied.get("api_key"):
            self.demo = False                 # 一旦填入真实 key 就退出 DEMO
            self.persist = True               # 真实账号的配置该落盘了
            self.hub = None
            self._hub_sig = None
            self._verify = None
            self.log.info("已填入真实 API key，退出 DEMO 模式")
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
    def get_hub(self):
        if self.demo and self.hub is not None:
            return self.hub
        sig = (self.cfg.get("api_key"), self.cfg.get("base_url"))
        if self.hub is None or sig != self._hub_sig:
            self.hub = Hub(
                self.cfg.get("base_url") or "https://inferhub.dev/api",
                self.cfg.get("api_key"),
                RateLimiter(int(self.cfg.get("max_requests_per_minute") or 25)),
                self.log,
                transport=self.cfg.get("transport", "auto"),
                insecure_tls=bool(self.cfg.get("insecure_tls", False)))
            self._hub_sig = sig
        return self.hub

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

    # ---------- 公开行情 ----------
    def _my_positions(self) -> dict:
        """{模型: (我的 pctOff, 我的账号数)}，来自最近一轮结果。

        公开行情是"所有人的挂单"，用它算对手供给时必须先把自己摘掉。
        """
        out: dict = {}
        for row in ((self.last or {}).get("rows") or []):
            pct = row.get("myPctOff")
            if pct is None:
                continue
            out[row["model"]] = (float(pct), int(row.get("myUnits") or 1))
        return out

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
        """我的 provider 账号列表（含派生状态，便于界面一眼看出"哪个号没货"）。"""
        rows = self.get_hub().providers_all()
        if slug:
            rows = [r for r in rows if (r.get("upstreamSlug") or "") == slug]
        out = []
        for r in rows:
            out.append({
                "id": r.get("id"),
                "name": r.get("displayName") or r.get("label") or "",
                "upstreamSlug": r.get("upstreamSlug"),
                "enabled": bool(r.get("enabled")),
                "status": r.get("apiKeyCheckStatus"),
                "usedPct": r.get("observedUsedPct"),
                "window": r.get("observedWindow"),
                "drainedUntil": r.get("drainedUntil"),
                "cooldownUntil": r.get("cooldownUntil"),
                "modelCount": r.get("enabledModelCount"),
                "earnings": r.get("earningsLifetimeUsdc"),
                "drained": bool(r.get("drainedUntil")),
            })
        return {"accounts": out, "total": len(out)}

    def account_add(self, slug: str, keys: str, label_prefix: str = "") -> dict:
        """批量加账号（换行分隔的 key / access token / refresh token）。"""
        if not slug or not (keys or "").strip():
            raise RuntimeError("需要 upstreamSlug 和至少一行 key")
        out = self.get_hub().add_providers(slug, keys, label_prefix)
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
        self.bump()
        return out

    # ---------- 单模型最高出价（独立折扣上限）：批量设置 / 一键清除 ----------
    def caps_set(self, models, value) -> dict:
        """把一批模型的「最高出价」写成同一个值（写进 config.model_max_pct_off）。"""
        try:
            v = round(float(value), 1)
        except (TypeError, ValueError):
            raise RuntimeError("最高出价必须是数字（50 ~ 99.9）") from None
        if not (50.0 <= v <= 99.9):
            raise RuntimeError("最高出价必须在 50 ~ 99.9 之间")
        names = [str(m).strip() for m in (models or []) if str(m).strip()]
        if not names:
            raise RuntimeError("没有指定要设置的模型")
        table = dict(self.cfg.get("model_max_pct_off") or {})
        for name in names:
            table[name] = v
        self.update_cfg({"model_max_pct_off": table})
        self._refresh_rows_caps()
        self.log.info(f"最高出价：{len(names)} 个模型设为 {v}%"
                      f"（现在共 {len(table)} 个独立上限）")
        return {"ok": True, "applied": len(names), "value": v,
                "model_max_pct_off": table, "global": self.cfg.get("max_pct_off")}

    def start_sell(self, models=None, enabled: bool = False, minutes=None) -> dict:
        """起一个后台任务做停售/恢复（一键全部是 N 次请求，同步会把浏览器挂住）。"""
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
        rows = {r.get("model"): r for r in ((self.last or {}).get("rows") or [])}
        names = [str(m).strip() for m in (models or []) if str(m).strip()] or list(rows)
        if not names:
            raise ValueError("还没有跑过一轮，拿不到模型清单")
        live = not bool(self.cfg.get("dry_run", True)) and not self.demo
        now = time.time()
        pause_min = None if minutes in (None, 0, "0") else max(1, int(float(minutes)))
        until = now + (pause_min or PAUSE_MINUTES) * 60 if not enabled else 0
        paused = self.state.setdefault("paused", {})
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
                paused.pop(name, None)
                r.update({"modelEnabled": True, "reason": "hold_no_change",
                          "reasonText": "刚恢复竞价：正在按当前市场重新定价",
                          "action": "hold", "pauseUntil": None, "pauseRefPct": None,
                          "pauseGainedPp": None, "pauseNeedPp": None})
            else:
                paused[name] = {"ts": now, "until": until, "auto": True,
                                "refPct": r.get("refPctOff"), "slug": slug, "uuid": uuid,
                                "minutes": pause_min or PAUSE_MINUTES}
                r.update({
                    "modelEnabled": False, "reason": "hold_paused", "action": "hold",
                    # 界面立刻要有这几项，否则要等下一轮才显示"回升进度/剩余时间"
                    "pauseUntil": until or None,
                    "pauseRefPct": r.get("refPctOff"),
                    "pauseGainedPp": 0.0 if r.get("refPctOff") is not None else None,
                    "pauseNeedPp": RECOVER_PP,
                    "reasonText": (
                        "已停售（一直停 · 等市场价回升或你手动恢复）" if minutes == 0 else
                        f"已停售 · 还有 {pause_min or PAUSE_MINUTES} 分 0 秒 · "
                        f"等对手的自动程序把价抬回去（抬一格就自动恢复）"),
                })
        verb = "恢复竞价" if enabled else ("停售" if pause_min != 0 else "停售（等你手动恢复）")
        if done:
            self.log.info(f"{verb}：{len(done)} 个模型"
                          f"（{'、'.join(done[:5])}{'…' if len(done) > 5 else ''}）")
        self.save_state()
        self.bump()
        return {"ok": True, "enabled": bool(enabled), "done": done, "failed": failed,
                "minutes": pause_min, "live": live}

    def halt_clear(self, models=None) -> dict:
        """手动解除系统停手：不给模型名就一键全解，给了就只解这些。"""
        from . import safety
        out = safety.clear(self.state, models)
        self._patch_rows(out["models"],
                         reason="hold_no_change", action="hold",
                         reasonText="已解除停手：下一轮就会恢复改价")
        if out["freed"]:
            self.log.info(f"手动解除停手：{out['freed']} 个模型"
                          f"（{'全部' if not models else '、'.join(out['models'][:5])}）")
        self.save_state()
        self.bump()
        return out

    def caps_clear(self, models=None) -> dict:
        """清除独立上限：给了模型名就只清这些，不给就一键清掉全部（回到全局值）。"""
        table = dict(self.cfg.get("model_max_pct_off") or {})
        before = len(table)
        names = [str(m).strip() for m in (models or []) if str(m).strip()]
        if names:
            for name in names:
                table.pop(name, None)
        else:
            table = {}
        self.update_cfg({"model_max_pct_off": table})
        self._refresh_rows_caps()
        cleared = before - len(table)
        self.log.info(f"最高出价：清除 {cleared} 个独立上限"
                      f"（{'全部' if not names else '、'.join(names[:5])}"
                      f"{'…' if len(names) > 5 else ''}）-> 回落到全局 {self.cfg.get('max_pct_off')}%")
        return {"ok": True, "cleared": cleared, "model_max_pct_off": table,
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
                            on_progress=lambda rows, rep: self._publish_partial(rows, rep, live))
            report = engine.run(live=live)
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
            if live:
                self.save_state()
            self.bump()                  # 新快照已就绪：立刻推给前端
            return payload

    # ---------- 校准「我的有效挂出」 ----------
    def calibrate(self, live_requested: bool = False, force_dry: bool = False) -> dict:
        """主动量一次「每个模型我到底挂出了几家」。会真的改价（换来精确数字）。

        往"更贵"的方向挪 2pp，等公开簿刷新，再用两条等式交叉校验；最后一定还原。
        """
        live = bool(live_requested) and not force_dry and not bool(self.cfg.get("dry_run", True))
        if not self.cfg.get("api_key") and not self.demo:
            raise RuntimeError("还没有配置 API key")
        self.verify_key()
        with self.lock:
            engine = Engine(self.get_hub(), self.cfg, self.state, self.log)
            out = engine.calibrate_slots(live=live)
            if live:
                self.save_state()
            self.bump()
            return out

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
    def manual_ask(self, slug: str, uuid: str, pct_off: float, force: bool = False) -> dict:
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
        # 手动改价也要守你自己的护栏（除非显式 force）：区间 + 绝对底价
        row = next((r for r in ((self.last or {}).get("rows") or [])
                    if r.get("uuid") == uuid and r.get("slug") == slug), None) or {}
        p = resolve(self.cfg, row.get("model") or f"{slug}/{uuid}")
        lo = PCT_MIN                                            # 平台固定下限
        hi = min(PCT_MAX, float(p["max_pct_off"]))
        forced = bool(force)
        if not (lo <= pct <= hi):
            if not forced:
                raise RuntimeError(
                    f"pctOff {pct} 超出这个模型的最高出价 {hi}"
                    f"（全局 max_pct_off 或单模型 model_max_pct_off）；确实要越过请打开强制开关")
            self.log.warn(f"手动改价越过最高出价：pctOff {pct} > {hi}（强制下发）")
        official = row.get("official")
        if official:
            hard_min = float(official) * float(p["min_price_pct_of_official"]) / 100.0
            if hard_min > 0:
                floor_pct = min(PCT_MAX, 100.0 * (1.0 - hard_min / float(official)))
                if pct > floor_pct + 1e-9:
                    if not forced:
                        raise RuntimeError(
                            f"pctOff {pct} 会跌破你的绝对底价（官方价的 "
                            f"{float(p['min_price_pct_of_official']):.2f}%），最多 {floor_pct:.1f}")
                    self.log.warn(f"手动改价跌破绝对底价：pctOff {pct} > {floor_pct:.1f}（强制下发）")
        dry = bool(self.cfg.get("dry_run", True)) and not forced
        if not dry:
            self.get_hub().set_ask(slug, uuid, pct)
            with self.lock:
                self.state.setdefault("models", {})[f"{slug}/{uuid}"] = {
                    "pct_off": pct, "ts": time.time(), "reason": "manual", "slug": slug, "uuid": uuid}
                self.save_state()
        self.log.info(f"手动改价 {slug}/{uuid} -> pctOff {pct}" + ("（dry-run 未下发）" if dry else " 已下发"))
        if not dry:
            self._patch_snapshot(uuid, pct)
        self.bump()
        return {"ok": True, "applied": not dry, "pctOff": pct, "dry_run": dry}

    def _patch_snapshot(self, uuid: str, pct: float) -> None:
        """手动改价后，直接把最近那次快照里这一行改掉 —— 界面不用等下一轮刷新。"""
        rows = list((self.last or {}).get("rows") or [])
        for i, row in enumerate(rows):
            if row.get("uuid") != uuid:
                continue
            official = row.get("official") or 0.0
            new = dict(row)
            new["prevPctOff"] = row.get("myPctOff")
            new["myPctOff"] = pct
            new["myPrice"] = round(official * (1 - pct / 100.0), 8) if official else None
            new["targetPctOff"] = pct
            new["targetPrice"] = new["myPrice"]
            new["written"] = True
            new["deltaPp"] = (round(pct - (row.get("myPctOff") or pct), 1))
            rows[i] = new
            if self.last is not None:
                self.last = {**self.last, "rows": rows, "ts": time.time()}
            return

    # ---------- 后台自动 ----------
    def _auto_loop(self) -> None:
        while True:
            try:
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
    def _pause_loop(self) -> None:
        """停售期间每 PAUSE_PROBE 秒探一次市场：价一回来就立刻恢复竞价。

        为什么单独一个线程：主循环默认 5 分钟一轮，停售 1~5 分钟的窗口里
        等主循环再判断就太慢了（等于停售时长实际上翻倍）。
        这个线程只用 1 次 /catalog 请求（没有别的开销），没有停售任务时纯睡觉。
        """
        while True:
            try:
                self.probe_paused()
            except Exception:                     # noqa: BLE001
                pass
            time.sleep(PAUSE_PROBE)

    def probe_paused(self) -> dict:
        """停售的模型：市场主力价回升够多、或停售时长到点 -> 立刻恢复 + 重新定价。"""
        paused = self.state.get("paused") or {}
        if not paused or self.job.get("state") == "running":
            return {"resumed": []}
        hub = self.get_hub()
        try:
            cards = hub.catalog()
        except Exception as e:                    # noqa: BLE001
            self.log.warn(f"停售探测：读目录失败（下一轮再试）: {e}")
            return {"resumed": []}
        by_uuid, by_upid = Engine._card_index(cards)
        now = time.time()
        resumed, waiting = [], []
        for name, rec in list(paused.items()):
            slug, uuid = rec.get("slug"), rec.get("uuid")
            card = by_uuid.get(uuid) or by_upid.get(name.rsplit("/", 1)[-1])
            official = _official_of(cards, uuid) or 0.0
            ref_pct = _market_ref_pct(card, official)
            gained = None
            if ref_pct is not None and rec.get("refPct") is not None:
                gained = float(rec["refPct"]) - float(ref_pct)     # >0 = 市场更贵了
            due = float(rec.get("until") or 0) <= now
            why = ""
            if gained is not None and gained >= RECOVER_PP - 1e-9:
                why = (f"市场主力价从 {fmt(float(rec['refPct']), 1)}% 回到 "
                       f"{fmt(ref_pct, 1)}%（对手抬回去了 {gained:.1f}pp）")
            elif due:
                why = "停售时长到了"
            if not why:
                waiting.append(name)
                continue
            try:
                if not bool(self.cfg.get("dry_run", True)) and not self.demo:
                    hub.set_model_enabled(slug, uuid, True)
            except Exception as e:                # noqa: BLE001
                self.log.err(f"停售探测：恢复 {name} 失败 {e}")
                continue
            paused.pop(name, None)
            resumed.append(name)
            self.log.info(f"  {name}: 自动恢复竞价 —— {why}")
        if resumed:
            self.save_state()
            self._update_rows(resumed, enabled=True)
            self.bump()
            # 恢复之后立刻按当前市场重新定价（不等主循环那一轮）
            if not bool(self.cfg.get("dry_run", True)) and not self.demo:
                self.start_run(live_requested=True)
        return {"resumed": resumed, "waiting": waiting}

    def _update_rows(self, models, enabled: bool) -> None:
        """把界面上的行立刻改成新状态（不等下一轮）。"""
        if not self.last:
            return
        names = set(models)
        rows = []
        for r in self.last.get("rows") or []:
            if r.get("model") in names:
                r = dict(r)
                r["modelEnabled"] = bool(enabled)
                r["reason"] = "hold_no_change" if enabled else "hold_paused"
                r["reasonText"] = ("刚恢复竞价：正在按当前市场重新定价" if enabled
                                   else "已停售")
                r["action"] = "hold"
            rows.append(r)
        self.last = {**self.last, "rows": rows, "ts": time.time()}

    def status(self) -> dict:
        last = self.last or {}
        interval = max(60, int(self.cfg.get("interval_seconds") or 300))
        auto = bool(self.cfg.get("auto_run")) and bool(self.cfg.get("api_key"))
        next_in = None
        next_at = None
        if auto:
            due = (self._last_attempt or time.time()) + interval
            next_at = due
            next_in = max(0, int(due - time.time()))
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
            "nextRunIn": next_in,
            "nextRunAt": next_at,
            "running": self.job.get("state") == "running",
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
                return self._json(schema())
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
            if path == "/api/ask":
                return self._json(CONSOLE.manual_ask(str(body.get("slug") or ""),
                                                     str(body.get("uuid") or ""),
                                                     float(body.get("pctOff")),
                                                     force=bool(body.get("force"))))
            if path == "/api/calibrate":
                return self._json(CONSOLE.calibrate(live_requested=bool(body.get("live")),
                                                    force_dry=bool(body.get("dry"))))
            if path == "/api/recheck":
                return self._json(CONSOLE.recheck(str(body.get("slug") or ""),
                                                  str(body.get("target") or "recoverable")))
            # ---- 账号管理 ----
            if path == "/api/accounts/add":
                return self._json(CONSOLE.account_add(str(body.get("slug") or ""),
                                                      str(body.get("keys") or ""),
                                                      str(body.get("labelPrefix") or "")))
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
            if path == "/api/caps/set":
                return self._json(CONSOLE.caps_set(body.get("models") or [],
                                                   body.get("value")))
            if path == "/api/caps/clear":
                return self._json(CONSOLE.caps_clear(body.get("models") or []))
            if path == "/api/halt/clear":
                return self._json(CONSOLE.halt_clear(body.get("models") or []))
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
