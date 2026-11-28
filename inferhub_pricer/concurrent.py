# -*- coding: utf-8 -*-
"""互不依赖的读，一次并发打完。

`{name: () -> 结果}` -> `{name: 结果或异常}`。单个读失败不会中断其它读：
调用方拿到异常对象自己决定降级，绝不让一个接口拖垮整拍。

`workers <= 1` 时按串行跑 —— 测试用的假 Hub 就是这样，免得让假平台的
多线程竞争把测试搞成偶发失败。
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable, Dict, Optional


def gather(tasks: Dict[str, Optional[Callable[[], Any]]], workers: int = 1) -> Dict[str, Any]:
    todo = {k: v for k, v in (tasks or {}).items() if callable(v)}
    out: Dict[str, Any] = {}
    if not todo:
        return out
    if workers <= 1 or len(todo) == 1:
        for name, fn in todo.items():
            try:
                out[name] = fn()
            except Exception as e:  # noqa: BLE001
                out[name] = e
        return out
    with ThreadPoolExecutor(max_workers=min(workers, len(todo))) as ex:
        futs = {name: ex.submit(fn) for name, fn in todo.items()}
    for name, fut in futs.items():
        try:
            out[name] = fut.result()
        except Exception as e:  # noqa: BLE001
            out[name] = e
    return out
