# -*- coding: utf-8 -*-
"""结构化日志：文件（自动轮转）+ 内存接收器（Web SSE 用）。"""
from __future__ import annotations

import json
import os
import sys
from datetime import datetime, timezone
from typing import Callable, Optional

LOG_MAX_BYTES = 20 * 1024 * 1024


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _clock() -> str:
    return datetime.now().strftime("%H:%M:%S")


class Log:
    """sink 是额外接收器（Web 控制台的环形缓冲）；path 为空则只打屏/推送。"""

    def __init__(self, path: Optional[str] = None, verbose: bool = True,
                 sink: Optional[Callable[[dict], None]] = None,
                 max_bytes: int = LOG_MAX_BYTES):
        self.path = path
        self.verbose = verbose
        self.sink = sink
        self.max_bytes = max_bytes
        self._writes = 0
        self._fh = None
        if path:
            directory = os.path.dirname(os.path.abspath(path))
            if directory and not os.path.isdir(directory):
                os.makedirs(directory, exist_ok=True)
            self._rotate_if_needed()
            self._fh = open(path, "a", encoding="utf-8")

    def _rotate_if_needed(self) -> None:
        """日志超过上限就滚一份（进程长跑也要滚，不能只在启动时判断）。"""
        if not (self.max_bytes and self.path and os.path.isfile(self.path)):
            return
        try:
            if os.path.getsize(self.path) > self.max_bytes:
                if self._fh:
                    self._fh.close()
                    self._fh = None
                os.replace(self.path, self.path + ".1")     # 只保留上一份，够复盘也不吃满磁盘
                self._fh = open(self.path, "a", encoding="utf-8")
        except OSError:
            pass

    # -- 内部 --
    def _emit(self, record: dict) -> None:
        if self.sink:
            try:
                self.sink(record)
            except Exception:  # noqa: BLE001  接收器坏了不能影响调价
                pass
        if self._fh:
            try:
                self._fh.write(json.dumps(record, ensure_ascii=False, default=str) + "\n")
                self._fh.flush()
            except (OSError, ValueError):
                return
            self._writes += 1
            if self._writes % 200 == 0:          # 每 200 条查一次大小，避免每条都 stat
                self._rotate_if_needed()

    def _say(self, text: str, stream=None) -> None:
        if self.verbose:
            print(text, file=stream or sys.stdout)

    # -- 对外 --
    def info(self, msg: str, sse: bool = True, **kw) -> None:
        self._say(f"[{_clock()}] {msg}")
        if sse:
            self._emit({"ts": now_iso(), "level": "info", "msg": msg, **kw})

    def warn(self, msg: str, **kw) -> None:
        self._say(f"[{_clock()}] WARN {msg}")
        self._emit({"ts": now_iso(), "level": "warn", "msg": msg, **kw})

    def err(self, msg: str, **kw) -> None:
        self._say(f"[{_clock()}] ERROR {msg}", sys.stderr)
        self._emit({"ts": now_iso(), "level": "error", "msg": msg, **kw})

    def decision(self, row: dict) -> None:
        self._emit({"ts": now_iso(), "level": "decision", **row})

    def close(self) -> None:
        if self._fh:
            self._fh.close()
            self._fh = None
