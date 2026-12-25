# -*- coding: utf-8 -*-
"""外部添加 / 查询账号 API 的本机配置（`external_api.json`）。

为什么单独一份文件而不是放进 `params.SPECS`：
  · 参数表只放定价与运维旋钮（`tests/test_params.py` 盯着总数 <= 32）；
  · 这份配置只服务控制台的「外部 API」：API Key、默认代理、默认兜底开关，
    与调价引擎无关，也不该出现在参数面板里；
  · 文件里存的是 API Key 明文（和 `account_pool.json` 里的备用 token 一样，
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
from typing import Any, Dict, Optional

from .fsutil import atomic_write_json

KEY_PREFIX = "iha_"


def _empty() -> Dict[str, Any]:
    return {"api_key": "", "proxy": "", "proxy_fallback": False, "updated_at": 0.0}


def clean_proxy(value: Any) -> str:
    """校验默认代理地址（不解析、不测试——平台保存时会自己测）。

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
                out["proxy"] = clean_proxy(raw.get("proxy"))
            except ValueError:
                out["proxy"] = ""
            out["proxy_fallback"] = bool(raw.get("proxy_fallback"))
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
        """给已登录的控制台看的设置（含完整 key 以便复制）。"""
        with self.lock:
            return {
                "api_key": self._data["api_key"],
                "hasKey": bool(self._data["api_key"]),
                "proxy": self._data["proxy"],
                "proxyFallback": bool(self._data["proxy_fallback"]),
                "updatedAt": self._data["updated_at"],
            }

    def defaults(self) -> Dict[str, Any]:
        """外部添加账号时用的默认值。"""
        with self.lock:
            return {"proxy": self._data["proxy"],
                    "proxyFallback": bool(self._data["proxy_fallback"])}

    def authorized(self, provided: Optional[str]) -> bool:
        with self.lock:
            key = str(self._data.get("api_key") or "")
            got = str(provided or "")
            return bool(key) and bool(got) and secrets.compare_digest(got, key)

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

    def update(self, proxy: Any = None, proxy_fallback: Any = None) -> Dict[str, Any]:
        """改默认代理 / 兜底开关（传 None = 不改这一项）。"""
        with self.lock:
            if proxy is not None:
                self._data["proxy"] = clean_proxy(proxy)
            if proxy_fallback is not None:
                self._data["proxy_fallback"] = bool(proxy_fallback)
            self._data["updated_at"] = time.time()
            self._save()
            return self.snapshot()
