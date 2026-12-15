# -*- coding: utf-8 -*-
"""备用账号池：本地保存待用 token，当前在跑的号额度不够时自动补一个新号。

为什么单独一个文件（`account_pool.json`）而不是塞进 `config.json`：
    1. token 是凭据，和"参数"生命周期不同（用完即删、可随时加）；
    2. 参数面板由 `/api/schema` 驱动，不适合放一堆密钥；
    3. 这个文件**绝不入库**（见 `.gitignore`），接口只返回掩码。

口径（用户 2026-12-15 拍板）：
    · 目标数量是**每条 upstream 的可用账号数**，大多数情况下保持 1；
    · 只加新号，**不停旧号**（旧号剩余额度继续用，不会因为补号被关掉）；
    · 只频繁检查**当前监控的少量账号**（`usage-windows?ids=...` 一次请求），
      不扫全部账号；
    · 用**百分比**判断要不要补号（不依赖平台显示的剩余积分点数）：
      每个阈值二选一 —— `metric="used"` 时已用达到 `pct`% 就补号，
      `metric="remaining"` 时剩余降到 `pct`% 就补号（`pct=0` = 不按这个条件提前补；
      剩余 0 / 抽干 / 失效仍然会补）。
"""
from __future__ import annotations

import hashlib
import os
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional

import json

from . import pool as pool_mod
from .fsutil import atomic_write_json

DEFAULT_CHECK_SECONDS = 15
MIN_CHECK_SECONDS = 5
MAX_CHECK_SECONDS = 300
MAX_EVENTS = 80
MAX_TIERS = 100
METRICS = ("used", "remaining")


def _pct(value, name: str = "百分比") -> float:
    try:
        num = float(value)
    except (TypeError, ValueError):
        raise ValueError(f"{name} 必须是数字") from None
    return round(max(0.0, min(100.0, num)), 1)


def _metric(value, default: str = "used") -> str:
    """阈值口径二选一：used（已用达到）/ remaining（剩余降到）。"""
    text = str(value or "").strip().lower()
    if not text:
        return default
    if text not in METRICS:
        raise ValueError("阈值口径只能是 used（已用达到）或 remaining（剩余降到）")
    return text


def _legacy_metric_pct(item: Dict[str, Any]) -> tuple:
    """兼容 v7.5.0 的 maxUsedPct / minRemainingPct 两个字段（只保留一个）。"""
    try:
        used = float(item.get("maxUsedPct") or 0.0)
    except (TypeError, ValueError):
        used = 0.0
    try:
        rem = float(item.get("minRemainingPct") or 0.0)
    except (TypeError, ValueError):
        rem = 0.0
    if rem > 0 and used <= 0:
        return "remaining", rem
    return "used", used


def normalize_tiers(raw, max_tiers: int = MAX_TIERS) -> List[Dict[str, Any]]:
    """按账号总积分（总额度 tokens）区间配置的百分比阈值；没匹配到用默认阈值。

    每条规则：minLimit / maxLimit（总积分范围，闭区间；0 = 这一侧不设限；
    minLimit == maxLimit 且 > 0 = 只匹配这个总积分的号）+ metric / pct（二选一：
    已用达到 或 剩余降到）。从上到下匹配，第一条命中的生效。
    """
    if raw in (None, ""):
        return []
    if not isinstance(raw, (list, tuple)):
        raise ValueError("额度档位必须是列表")
    if len(raw) > max_tiers:
        raise ValueError(f"额度档位最多 {max_tiers} 条")
    out: List[Dict[str, Any]] = []
    for idx, item in enumerate(raw, 1):
        if not isinstance(item, dict):
            raise ValueError(f"第 {idx} 条额度档位格式不对")
        try:
            lo = float(item.get("minLimit") or 0.0)
            hi = float(item.get("maxLimit") or 0.0)
        except (TypeError, ValueError):
            raise ValueError(f"第 {idx} 条额度档位的总积分上下限必须是数字") from None
        if lo < 0 or hi < 0:
            raise ValueError(f"第 {idx} 条额度档位的总积分不能小于 0")
        if hi > 0 and hi < lo:
            raise ValueError(f"第 {idx} 条额度档位的上限不能小于下限")
        if "metric" in item or "pct" in item:
            metric = _metric(item.get("metric"), "used")
            pct = _pct(item.get("pct", 0.0), f"第 {idx} 条阈值")
        else:
            metric, pct = _legacy_metric_pct(item)
            pct = _pct(pct, f"第 {idx} 条阈值")
        out.append({
            "minLimit": lo,
            "maxLimit": hi,
            "metric": metric,
            "pct": pct,
        })
    return out


def thresholds_for(conf: Dict[str, Any], limit: Optional[float]) -> tuple:
    """这个账号（总积分 limit）该用哪个阈值：(metric, pct)。

    按总积分区间从上到下第一条命中的生效；没有匹配到（或没配档位）用默认阈值。
    metric = used（已用达到 pct%）或 remaining（剩余降到 pct%）。
    """
    tries = conf.get("tiers") or []
    lim = None
    try:
        lim = float(limit) if limit is not None else None
    except (TypeError, ValueError):
        lim = None
    for item in tries:
        if not isinstance(item, dict):
            continue
        try:
            lo = float(item.get("minLimit") or 0.0)
            hi = float(item.get("maxLimit") or 0.0)
        except (TypeError, ValueError):
            continue
        if lim is None:
            if lo == 0 and hi == 0:
                return _metric(item.get("metric")), _pct(item.get("pct", 0.0))
            continue
        if lo > 0 and lim < lo:
            continue
        if hi > 0 and lim > hi:
            continue
        return _metric(item.get("metric")), _pct(item.get("pct", 0.0))
    if "metric" in conf or "pct" in conf:
        return _metric(conf.get("metric")), _pct(conf.get("pct", 0.0))
    metric, pct = _legacy_metric_pct(conf)
    return metric, _pct(pct)


def _tier_desc(tiers: List[Dict[str, Any]]) -> str:
    """把总积分档位写成一句人能看懂的话（日志用）。"""
    parts = []
    for item in tiers or []:
        if not isinstance(item, dict):
            continue
        try:
            lo = float(item.get("minLimit") or 0.0)
            hi = float(item.get("maxLimit") or 0.0)
        except (TypeError, ValueError):
            continue
        if lo > 0 and hi <= 0:
            span = f"≥{lo:g}"
        elif lo <= 0 and hi > 0:
            span = f"≤{hi:g}"
        elif lo > 0 and hi > 0:
            span = f"{lo:g}" if lo == hi else f"{lo:g}~{hi:g}"
        else:
            span = "任意"
        label = "已用达到" if _metric(item.get("metric")) == "used" else "剩余降到"
        parts.append(f"总积分 {span} → {label} {_pct(item.get('pct', 0.0)):g}%")
    return "；".join(parts)


def _migrate_conf(conf: Dict[str, Any]) -> Dict[str, Any]:
    """把 v7.5.0 的 maxUsedPct/minRemainingPct 二字段迁移成 metric/pct 单选。"""
    item = dict(conf)
    item.pop("minRemaining", None)          # 更老的绝对积分字段：不再使用
    if "metric" not in item and "pct" not in item:
        metric, pct = _legacy_metric_pct(item)
        item["metric"] = metric
        item["pct"] = _pct(pct)
    item.pop("maxUsedPct", None)
    item.pop("minRemainingPct", None)
    raw_tiers = item.get("tiers")
    try:
        item["tiers"] = normalize_tiers(raw_tiers or [])
    except ValueError:
        item["tiers"] = []
    return item


def _empty() -> Dict[str, Any]:
    return {"version": 1, "upstreams": {}, "tokens": [], "monitored": {},
            "stats": {}, "events": []}


def _hint(token: str) -> str:
    text = str(token or "")
    if len(text) <= 10:
        return ("*" * max(0, len(text) - 2)) + text[-2:] if text else ""
    return text[:6] + "…" + text[-4:]


def _sha(token: str) -> str:
    return hashlib.sha256(str(token or "").encode("utf-8")).hexdigest()


def _split_tokens(text: str) -> List[str]:
    """一行一个凭据。空行忽略；同一次粘贴里的重复去掉。"""
    out, seen = [], set()
    for line in str(text or "").splitlines():
        token = line.strip()
        if not token or token in seen:
            continue
        seen.add(token)
        out.append(token)
    return out


class AccountPoolStore:
    """`account_pool.json` 的读写（线程安全）。"""

    def __init__(self, path: Path):
        self.path = Path(path)
        self.lock = threading.RLock()

    # -- 文件 --------------------------------------------------------------
    def _load(self) -> Dict[str, Any]:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            data = _empty()
            if isinstance(raw, dict):
                for key in data:
                    if key in raw:
                        data[key] = raw[key] or data[key]
            return data
        except (OSError, ValueError):
            return _empty()

    def _save(self, data: Dict[str, Any]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_json(str(self.path), data)
        try:                       # 只有本人能读；Windows 上忽略（没有 POSIX 权限）
            os.chmod(self.path, 0o600)
        except OSError:
            pass

    # -- 查询 --------------------------------------------------------------
    def snapshot(self) -> Dict[str, Any]:
        with self.lock:
            data = self._load()
            tokens = [{"id": t.get("id"), "slug": t.get("slug"),
                       "hint": t.get("hint") or _hint(t.get("token") or ""),
                       "addedAt": t.get("addedAt")}
                      for t in data.get("tokens") or []]
            upstreams: Dict[str, Dict[str, Any]] = {}
            for slug, conf in (data.get("upstreams") or {}).items():
                if not isinstance(conf, dict):
                    continue
                item = _migrate_conf(conf)
                item.setdefault("metric", "used")
                item.setdefault("pct", 0.0)
                item.setdefault("tiers", [])
                upstreams[str(slug)] = item
            return {
                "path": str(self.path),
                "upstreams": upstreams,
                "tokens": tokens,
                "monitored": data.get("monitored") or {},
                "stats": data.get("stats") or {},
                "events": (data.get("events") or [])[-20:],
            }

    def upstream(self, slug: str) -> Dict[str, Any]:
        with self.lock:
            return dict(((self._load().get("upstreams") or {}).get(slug) or {}))

    def monitored(self, slug: str) -> List[str]:
        with self.lock:
            return [str(x) for x in ((self._load().get("monitored") or {}).get(slug) or [])]

    def clear_monitored(self) -> None:
        """换 key = 换账户：监控里的 providerId 全是上一家的，清掉。token 保留。"""
        with self.lock:
            data = self._load()
            data["monitored"] = {}
            data["stats"] = {}
            self._save(data)

    # -- 写 ----------------------------------------------------------------
    def add_tokens(self, slug: str, text: str) -> Dict[str, Any]:
        tokens = _split_tokens(text)
        if not slug or not tokens:
            return {"added": 0, "duplicates": 0, "invalid": 0}
        with self.lock:
            data = self._load()
            existing = {_sha(t.get("token") or "") for t in data.get("tokens") or []}
            added, duplicates = 0, 0
            now = time.time()
            for token in tokens:
                digest = _sha(token)
                if digest in existing:
                    duplicates += 1
                    continue
                existing.add(digest)
                data["tokens"].append({
                    "id": uuid.uuid4().hex,
                    "slug": slug,
                    "token": token,
                    "hint": _hint(token),
                    "addedAt": now,
                })
                added += 1
            self._save(data)
        return {"added": added, "duplicates": duplicates, "invalid": 0}

    def remove_tokens(self, ids) -> int:
        wanted = {str(x) for x in (ids or []) if str(x)}
        if not wanted:
            return 0
        with self.lock:
            data = self._load()
            before = len(data.get("tokens") or [])
            data["tokens"] = [t for t in data.get("tokens") or []
                              if str(t.get("id")) not in wanted]
            self._save(data)
            return before - len(data["tokens"])

    def set_upstream(self, slug: str, **patch) -> Dict[str, Any]:
        if not slug:
            raise ValueError("缺少 upstreamSlug")
        with self.lock:
            data = self._load()
            table = data.setdefault("upstreams", {})
            conf = dict(table.get(slug) or {})
            if "enabled" in patch and patch["enabled"] is not None:
                conf["enabled"] = bool(patch["enabled"])
            if "target" in patch and patch["target"] is not None:
                conf["target"] = max(0, min(10000, int(float(patch["target"]))))
            conf.pop("minRemaining", None)
            conf.pop("maxUsedPct", None)
            conf.pop("minRemainingPct", None)
            if "metric" in patch and patch["metric"] is not None:
                conf["metric"] = _metric(patch["metric"])
            if "pct" in patch and patch["pct"] is not None:
                conf["pct"] = _pct(patch["pct"], "阈值")
            if "tiers" in patch and patch["tiers"] is not None:
                conf["tiers"] = normalize_tiers(patch["tiers"])
            if "checkSeconds" in patch and patch["checkSeconds"] is not None:
                value = int(float(patch["checkSeconds"]))
                conf["checkSeconds"] = max(MIN_CHECK_SECONDS,
                                           min(MAX_CHECK_SECONDS, value))
            conf.setdefault("enabled", False)
            conf.setdefault("target", 1)
            conf.setdefault("metric", "used")
            conf.setdefault("pct", 0.0)
            conf.setdefault("tiers", [])
            conf.setdefault("checkSeconds", DEFAULT_CHECK_SECONDS)
            table[slug] = conf
            self._save(data)
            return dict(conf)

    def take_token(self, slug: str) -> Optional[Dict[str, Any]]:
        """取一个该 upstream 的备用 token（**不删除**，成功后由 consume 删）。"""
        with self.lock:
            data = self._load()
            for token in data.get("tokens") or []:
                if str(token.get("slug")) == str(slug):
                    return dict(token)
            return None

    def consume_token(self, token_id: str, ok: bool, reason: str = "") -> None:
        with self.lock:
            data = self._load()
            token = None
            rest = []
            for item in data.get("tokens") or []:
                if str(item.get("id")) == str(token_id):
                    token = item
                else:
                    rest.append(item)
            if token is None:
                return
            data["tokens"] = rest
            if not ok:
                data.setdefault("events", []).append({
                    "ts": time.time(),
                    "slug": token.get("slug"),
                    "level": "warn",
                    "text": f"备用 token {token.get('hint')} 补号失败：{reason or '未知错误'}",
                })
            data["events"] = (data.get("events") or [])[-MAX_EVENTS:]
            self._save(data)

    def put_state(self, slug: str, monitored: List[str], stats: Dict[str, Any],
                  event: Optional[str] = None) -> None:
        with self.lock:
            data = self._load()
            data.setdefault("monitored", {})[slug] = list(monitored)
            data.setdefault("stats", {})[slug] = dict(stats or {})
            if event:
                data.setdefault("events", []).append({
                    "ts": time.time(), "slug": slug, "level": "info", "text": event})
                data["events"] = (data.get("events") or [])[-MAX_EVENTS:]
            self._save(data)


class AccountPoolGuard:
    """按 upstream 检查**被监控的少量账号**，不够就从一个本地 token 补一个新号。

    只在 Console（控制台）里跑后台线程；CLI/单测可以直接调 `check(force=True)`。
    """

    def __init__(self, store: AccountPoolStore, hub_getter, cfg_getter, log):
        self.store = store
        self.hub_getter = hub_getter
        self.cfg_getter = cfg_getter
        self.log = log
        self._last: Dict[str, float] = {}
        self._rows: Dict[str, tuple] = {}       # slug -> (ts, rows)
        self._optimistic: Dict[str, float] = {}  # providerId -> 到期时刻
        self._warned: set = set()

    def reset(self) -> None:
        """换 key 后清掉缓存（账号 id 全变了）。"""
        self._last.clear()
        self._rows.clear()
        self._optimistic.clear()
        self._warned.clear()

    # -- 读平台 ------------------------------------------------------------
    def _rows_for(self, hub, slug: str, now: float, force: bool = False):
        cached = self._rows.get(slug)
        if cached and not force and now - cached[0] < 300:
            return cached[1]
        try:
            rows = hub.providers_all()
        except Exception as e:  # noqa: BLE001
            self._warn_once(f"rows:{slug}", f"备用账号池读账号列表失败：{e}")
            return cached[1] if cached else []
        only = [r for r in rows if str(r.get("upstreamSlug")) == slug]
        self._rows[slug] = (now, only)
        return only

    def _warn_once(self, key: str, text: str):
        if key in self._warned:
            return
        self._warned.add(key)
        try:
            self.log.warn(text)
        except Exception:  # noqa: BLE001
            pass

    @staticmethod
    def _status(row: Dict[str, Any]) -> tuple:
        """(可用?, 说明)。drain/cooldown 用平台字段；unchecked 先当可用（刚加的新号）。"""
        if not row:
            return False, "账号不在列表里"
        if not row.get("enabled"):
            return False, "已停用"
        status = str(row.get("apiKeyCheckStatus") or "").strip().lower()
        if status and status != "ok":
            return False, f"key 状态 {status}"
        if row.get("drainedUntil"):
            return False, "已抽干"
        if row.get("cooldownUntil"):
            return False, "冷却中"
        return True, ""

    @staticmethod
    def _pcts(read: Optional[Dict[str, Any]]) -> tuple:
        """(剩余 %, 已用 %)：按全部额度窗口的合计算；没有读数返回 (None, None)。"""
        if not read or not read.get("limit"):
            return None, None
        limit = float(read["limit"])
        if limit <= 0:
            return None, None
        remaining = max(0.0, min(limit, float(read["remaining"])))
        used = max(0.0, min(limit, float(read["used"])))
        return round(100.0 * remaining / limit, 1), round(100.0 * used / limit, 1)

    def _health(self, hub, slug: str, monitored: List[str], now: float):
        rows = self._rows_for(hub, slug, now)
        by_id = {str(r.get("id")): r for r in rows}
        windows = {}
        if monitored:
            try:
                windows = hub.usage_windows(monitored)
            except Exception as e:  # noqa: BLE001
                self._warn_once(f"win:{slug}", f"备用账号池读额度失败：{e}")
        detail = []
        for pid in monitored:
            row = by_id.get(str(pid))
            if not row and self._optimistic.get(str(pid), 0.0) > now:
                detail.append({"id": pid, "name": pid, "remaining": None,
                               "limit": None, "remainingPct": None, "usedPct": None,
                               "healthy": True, "why": "刚补的号，等平台验证"})
                continue
            ok, why = self._status(row or {})
            read = pool_mod.account_reading(row or {}, windows, now)
            remaining = None if read is None else int(round(read["remaining"]))
            limit = None if read is None else int(round(read["limit"]))
            remaining_pct, used_pct = self._pcts(read)
            if not ok:
                detail.append({"id": pid, "name": (row or {}).get("displayName") or pid,
                               "remaining": remaining, "limit": limit,
                               "remainingPct": remaining_pct, "usedPct": used_pct,
                               "healthy": False, "why": why})
                continue
            if remaining is None:
                # 没有额度读数（平台不报，比如 opencode-go）：不能当 0；只能按账号状态算健康。
                detail.append({"id": pid, "name": row.get("displayName") or pid,
                               "remaining": None, "limit": None,
                               "remainingPct": None, "usedPct": None,
                               "healthy": True, "why": "无额度读数"})
                continue
            detail.append({"id": pid, "name": row.get("displayName") or pid,
                           "remaining": remaining, "limit": limit,
                           "remainingPct": remaining_pct, "usedPct": used_pct,
                           "healthy": True, "why": ""})
        return by_id, detail

    def _seed(self, rows, slug: str, target: int):
        """监控为空时，先把最新的一两 个账号纳入监控（不额外加号）。"""
        usable = []
        for row in rows:
            ok, _ = self._status(row)
            if ok:
                usable.append(str(row.get("id")))
            if len(usable) >= max(1, target):
                break
        return usable

    # -- 检查 --------------------------------------------------------------
    def check(self, force: bool = False, now: Optional[float] = None) -> List[Dict[str, Any]]:
        now = float(now if now is not None else time.time())
        data = self.store.snapshot()
        out = []
        cfg = self.cfg_getter() or {}
        live = not bool(cfg.get("dry_run", True))
        for slug, conf in (data.get("upstreams") or {}).items():
            if not conf.get("enabled") or int(conf.get("target") or 0) <= 0:
                continue
            every = max(MIN_CHECK_SECONDS, int(conf.get("checkSeconds") or DEFAULT_CHECK_SECONDS))
            if not force and now - self._last.get(slug, 0.0) < every:
                continue
            self._last[slug] = now
            try:
                out.append(self._check_one(str(slug), conf, now, live))
            except Exception as e:  # noqa: BLE001  一个平台失败不能拖垮另一个
                self._warn_once(f"check:{slug}", f"备用账号池检查失败（{slug}）：{e}")
                out.append({"slug": slug, "ok": False, "error": f"{type(e).__name__}: {e}"})
        return out

    def _check_one(self, slug: str, conf: Dict[str, Any], now: float, live: bool):
        hub = self.hub_getter()
        target = max(1, int(conf.get("target") or 1))
        default_metric = _metric(conf.get("metric"))
        default_pct = _pct(conf.get("pct", 0.0))
        tiers = conf.get("tiers") or []
        monitored = self.store.monitored(slug)
        rows = self._rows_for(hub, slug, now)
        if not monitored:
            monitored = self._seed(rows, slug, target)
        by_id, detail = self._health(hub, slug, monitored, now)

        # 保留健康的监控号（把已经低额度/失效的移出监控，但不从平台停掉）
        # 阈值用百分比：按这个账号的总积分匹配额度档位（没匹配到用默认），
        # 口径二选一：已用达到 pct% 或 剩余降到 pct%。
        keep = []
        for item in detail:
            pid = item["id"]
            if item["healthy"] and item.get("remaining") is not None:
                metric, pct = thresholds_for(conf, item.get("limit"))
                rem = int(item["remaining"])
                rem_pct = item.get("remainingPct")
                used_pct = item.get("usedPct")
                item["metric"] = metric
                item["pct"] = pct
                why = ""
                if rem <= 0:
                    why = "已用完（剩余 0）"
                elif pct > 0 and metric == "used" and used_pct is not None \
                        and float(used_pct) >= pct:
                    why = f"已用 {float(used_pct):g}% ≥ 阈值 {pct:g}%"
                elif pct > 0 and metric == "remaining" and rem_pct is not None \
                        and float(rem_pct) <= pct:
                    why = f"剩余 {float(rem_pct):g}% ≤ 阈值 {pct:g}%"
                if why:
                    item["healthy"] = False
                    item["why"] = why
            if item["healthy"]:
                keep.append(pid)

        added = []
        error = ""
        healthy_before = len(keep)
        low = [f"{item.get('name') or item.get('id')}：{item.get('why')}"
               for item in detail if not item.get("healthy") and item.get("why")]
        why_text = "；".join(low) if low else f"健康账号 {healthy_before} 个 < 目标 {target}"
        while len(keep) < target:
            token = self.store.take_token(slug)
            if token is None:
                error = "备用 token 不够"
                break
            if not live:
                error = "演练模式：不补号"
                break
            try:
                res = hub.add_providers(slug, str(token.get("token")))
            except Exception as e:  # noqa: BLE001
                # 网络抖动 / 429 / 平台 5xx 不是 token 的错：token 留在池里下轮再试
                # （只有平台明确回"这把 key 不行"才 consume_token 删掉）
                error = f"补号失败（token 已保留，下轮重试）：{type(e).__name__}: {e}"
                try:
                    self.log.warn(f"备用账号池补号请求失败（{slug}）：{type(e).__name__}: {e}")
                except Exception:  # noqa: BLE001
                    pass
                break
            created = int((res or {}).get("created") or 0)
            pid = ""
            for item in (res or {}).get("results") or []:
                if item.get("ok") and item.get("providerId"):
                    pid = str(item["providerId"])
                    break
            if not created or not pid:
                err = next((str(x.get("error")) for x in (res or {}).get("results") or []
                            if x.get("error")), "平台没有返回 providerId")
                self.store.consume_token(str(token.get("id")), False, err)
                error = f"补号失败：{err}"
                break
            self.store.consume_token(str(token.get("id")), True)
            keep.append(pid)
            added.append({"id": pid, "hint": token.get("hint")})
            self._optimistic[pid] = now + 180
            self._rows.pop(slug, None)      # 下一拍重新读一次账号列表（新号可能晚几秒才出现）
            try:
                label = "已用达到" if default_metric == "used" else "剩余降到"
                tier_text = _tier_desc(tiers) or "未配档位"
                self.log.warn(f"备用账号池补号（{slug}）：新增 {pid}（"
                              f"{token.get('hint')}）；原因：{why_text}；"
                              f"目标 {target}，默认阈值 {label} {default_pct:g}%；"
                              f"档位：{tier_text}")
            except Exception:  # noqa: BLE001
                pass

        stats = {
            "checkedAt": now,
            "healthy": len(keep),
            "target": target,
            "metric": default_metric,
            "pct": default_pct,
            "tiers": tiers,
            "monitored": [dict(item, healthy=(item["id"] in keep)) for item in detail],
            "added": added,
            "error": error,
            "live": live,
        }
        event = None
        if added:
            event = f"补号 {len(added)} 个，当前健康 {len(keep)}/{target}"
        self.store.put_state(slug, keep, stats, event=event)
        return {"slug": slug, "ok": not error, **stats}
