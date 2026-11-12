# -*- coding: utf-8 -*-
"""文件读写：JSON 原子写（断电不会留下半个文件）。"""
from __future__ import annotations

import json
import os
from typing import Any, Optional


def read_json(path: str, default: Any = None) -> Any:
    if not path or not os.path.isfile(path):
        return default
    try:
        with open(path, "r", encoding="utf-8") as f:
            text = f.read().strip()
        return json.loads(text) if text else default
    except (OSError, json.JSONDecodeError):
        return default


def atomic_write_json(path: str, obj: Any) -> None:
    """先写临时文件 + fsync，再 os.replace —— 断电也不会留下半个 JSON。"""
    directory = os.path.dirname(os.path.abspath(path))
    if directory and not os.path.isdir(directory):
        os.makedirs(directory, exist_ok=True)
    tmp = f"{path}.tmp{os.getpid()}"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=2)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)
