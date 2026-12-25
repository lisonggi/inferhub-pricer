# -*- coding: utf-8 -*-
"""外部添加 / 查询账号 API 的本机配置（`external_api.json`）。

为什么单独一份文件而不是放进 `params.SPECS`：
  · 参数表只放定价与运维旋钮（`tests/test_params.py` 盯着总数 <= 32）；
  · 这份配置只服务控制台的「外部 API」：API Key、默认代理池、默认兜底开关，
    与调价引擎无关，也不该出现在参数面板里；
  · 文件里存的是 API Key 与代理明文（和 `account_pool.json` 里的备用 token 一样，
    只在服务器 `data/` 下、权限 0600、绝不入库）。

外部接口鉴权只有一种：请求头 `X-API-Key: <key>`（或 `Authorization: Bearer <key>`）。
没生成 key 时外部接口一律拒绝（不能因为"没配置"就放开）。
"""
from __future__ import annotations

import json
import os
import secrets
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

from .fsutil import atomic_write_json

KEY_PREFIX = "iha_"


def _empty() -> Dict[str, Any]:
    return {"api_key": "", "proxies": [], "proxy_cursor": 0,
            "proxy_fallback": False, "updated_at": 0.0}


def clean_proxy(value: Any) -> str:
    """校验单个代理地址（不解析、不测试——平台保存时会自己测）。

    平台接受 `http://user:pass@host:port`、`socks5://user:pass@host:port` 或
    `host:port:user:password`；这里只挡掉换行 / 超长 / 控制字符。
    """
    text = str(value or "").strip()
    if not text:
        return ""
    if len(text) > 1024:
        raise ValueError("代理地址太长（最多 1024 个字符）")
    if any(ch in text for ch in ("\r", "\n", "\t", "\x00")):
        raise ValueError("代理地址不能包含换行或控制字符")
    return text


def parse_proxy_list(value: Any) -> List[str]:
    """把代理池输入（数组 / 多行字符串 / 单个代理）规范成去重后的列表。

    顺序保留；空行忽略；每个代理走 `clean_proxy` 校验。
    """
    if value is None:
        raw: List[Any] = []
    elif isinstance(value, str):
        raw = value.splitlines()
    elif isinstance(value, (list, tuple)):
        raw = list(value)
    else:
        raw = [value]
    out: List[str] = []
    seen = set()
    for item in raw:
        text = clean_proxy(item)
        if text and text not in seen:
            seen.add(text)
            out.append(text)
    return out


class ExternalApiStore:
    """`external_api.json` 的读写（线程安全，纯标准库）。"""

    def __init__(self, path: Path, persist: bool = True):
        self.path = Path(path)
        self.persist = bool(persist)
        self.lock = threading.RLock()
        self._data = self._load()

    # -- 文件 --------------------------------------------------------------
    def _load(self) -> Dict[str, Any]:
        if not self.persist:
            return _empty()
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return _empty()
        out = _empty()
        if isinstance(raw, dict):
            out["api_key"] = str(raw.get("api_key") or "")
            try:
                if "proxies" in raw:
                    out["proxies"] = parse_proxy_list(raw.get("proxies"))
                else:
                    # 旧版本只有单个 proxy；读进来迁成代理池（长度 1）
                    one = clean_proxy(raw.get("proxy"))
                    out["proxies"] = [one] if one else []
            except ValueError:
                out["proxies"] = []
            out["proxy_fallback"] = bool(raw.get("proxy_fallback"))
            try:
                out["proxy_cursor"] = max(0, int(raw.get("proxy_cursor") or 0))
            except (TypeError, ValueError):
                out["proxy_cursor"] = 0
            if out["proxies"]:
                out["proxy_cursor"] %= len(out["proxies"])
            else:
                out["proxy_cursor"] = 0
            try:
                out["updated_at"] = float(raw.get("updated_at") or 0.0)
            except (TypeError, ValueError):
                out["updated_at"] = 0.0
        return out

    def _save(self) -> None:
        if not self.persist:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_json(str(self.path), dict(self._data))
        try:
            os.chmod(self.path, 0o600)
        except OSError:
            pass

    # -- 读 ----------------------------------------------------------------
    def snapshot(self) -> Dict[str, Any]:
        """给已登录的控制台看的设置（含完整 key / 代理池以便复制）。"""
        with self.lock:
            proxies = list(self._data.get("proxies") or [])
            return {
                "api_key": self._data["api_key"],
                "hasKey": bool(self._data["api_key"]),
                "proxy": proxies[0] if proxies else "",
                "proxies": proxies,
                "proxyCount": len(proxies),
                "proxyCursor": int(self._data.get("proxy_cursor") or 0),
                "proxyFallback": bool(self._data["proxy_fallback"]),
                "updatedAt": self._data["updated_at"],
            }

    def defaults(self) -> Dict[str, Any]:
        """外部添加账号时用的默认值。"""
        with self.lock:
            proxies = list(self._data.get("proxies") or [])
            return {"proxy": proxies[0] if proxies else "",
                    "proxies": proxies,
                    "proxyFallback": bool(self._data["proxy_fallback"])}

    def authorized(self, provided: Optional[str]) -> bool:
        with self.lock:
            key = str(self._data.get("api_key") or "")
            got = str(provided or "")
            return bool(key) and bool(got) and secrets.compare_digest(got, key)

    def take_proxies(self, count: int) -> List[str]:
        """按上次停下的位置从默认代理池取 `count` 个代理（循环、持久化游标）。"""
        n_want = int(count or 0)
        with self.lock:
            pool = list(self._data.get("proxies") or [])
            n = len(pool)
            if n == 0 or n_want <= 0:
                return []
            cur = int(self._data.get("proxy_cursor") or 0) % n
            out = [pool[(cur + i) % n] for i in range(n_want)]
            nxt = (cur + n_want) % n
            if nxt != int(self._data.get("proxy_cursor") or 0):
                self._data["proxy_cursor"] = nxt
                self._data["updated_at"] = time.time()
                self._save()
            return out

    # -- 写 ----------------------------------------------------------------
    def rotate_key(self) -> Dict[str, Any]:
        """生成一把新的 API Key（旧 key 立刻失效）。"""
        with self.lock:
            self._data["api_key"] = KEY_PREFIX + secrets.token_urlsafe(24)
            self._data["updated_at"] = time.time()
            self._save()
            return self.snapshot()

    def clear_key(self) -> Dict[str, Any]:
        with self.lock:
            self._data["api_key"] = ""
            self._data["updated_at"] = time.time()
            self._save()
            return self.snapshot()

    def update(self, proxy: Any = None, proxies: Any = None,
               proxy_fallback: Any = None) -> Dict[str, Any]:
        """改默认代理池 / 兜底开关（传 None = 不改这一项）。

        `proxy` 是旧版单个代理入口；`proxies` 是新的代理池（数组或多行字符串）。
        两个都给时以 `proxies` 为准。
        """
        with self.lock:
            new_pool: Optional[List[str]] = None
            if proxies is not None:
                new_pool = parse_proxy_list(proxies)
            elif proxy is not None:
                one = clean_proxy(proxy)
                new_pool = [one] if one else []
            if new_pool is not None:
                if new_pool != list(self._data.get("proxies") or []):
                    self._data["proxies"] = new_pool
                    self._data["proxy_cursor"] = 0
            if proxy_fallback is not None:
                self._data["proxy_fallback"] = bool(proxy_fallback)
            self._data["updated_at"] = time.time()
            self._save()
            return self.snapshot()
