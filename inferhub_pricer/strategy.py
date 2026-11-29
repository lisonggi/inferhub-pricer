# -*- coding: utf-8 -*-
"""卖法（档位）的落地：**每个平台各认自己的档位**，换档位 = 一条新指令。

为什么要单独一个模块：这条规则以前写在 `engine._adopt_strategy` 里，只有"整轮"那条路
会执行 —— 而线上跑的是实时定价（`session`），于是"换档位解锁手动价"在实时模式下
根本没发生。规则只能有一份，两条路都调这里。

口径：
  · 生效档位 = `upstream_strategy[slug]`（这个平台单独设的）或全局 `strategy`
  · 某个平台的档位变了 -> 只解锁**那个平台**的手动价，别的平台不动
  · 版本号变了、但每个平台的档位都没变（同一个档位再点一次 = 重新开始）-> 全解锁
  · 第一次识别（老 state 里没有这张表）-> 所有平台按"新指令"过一遍，与旧行为一致
"""
from __future__ import annotations

from typing import Dict, Optional

from . import control, params
from .store import Store


def _seen_map(seen: Optional[dict], want: Dict[str, str]) -> Optional[Dict[str, str]]:
    """上次记下的"每个平台用哪个档位"。兼容老格式（state 里只有一个字符串）。"""
    if not isinstance(seen, dict):
        return None
    raw = seen.get("map")
    if not isinstance(raw, dict):
        value = seen.get("value")
        return {slug: str(value) for slug in want} if isinstance(value, str) and value else None
    if list(raw) == [""]:                       # 老格式："一个全局值"
        return {slug: raw[""] for slug in want}
    return {str(k): str(v) for k, v in raw.items()}


def adopt(store: Store, cfg: dict, upstreams: Dict[str, dict], log=None) -> Dict[str, str]:
    """对齐"当前每个平台该用哪个档位"，需要的话解锁手动价。返回 {slug: 档位}。"""
    default = control.strategy_of(cfg)
    want = params.strategy_by_upstream(cfg, upstreams.keys(), default)
    if not want:
        return want
    rev = store.strategy_rev()
    seen = store.strategy_seen() or {}
    prev = _seen_map(seen, want)

    if prev is None:
        changed = set(want)                    # 第一次识别：全部按"新指令"过一遍
    else:
        changed = {slug for slug, mode in want.items() if prev.get(slug) != mode}
        if not changed:
            if int(seen.get("rev") or 0) == rev:
                return want                    # 什么都没变：什么都不做
            changed = set(want)                # 同一档又点了一次 = 重新开始

    prefixes = [str(upstreams.get(slug, {}).get("prefix") or "") for slug in changed]
    locks = store.drop_manual_for(prefixes)
    store.put_strategy_seen(rev, want)
    if log is not None:
        text = "，".join(f"{slug}={control.STRATEGY_LABEL.get(want[slug], want[slug])}"
                         for slug in sorted(want))
        if prev is None and not locks:
            log.info(f"卖法（按平台）：{text}；第一次识别，没有需要解锁的手动价")
        else:
            log.info(f"卖法（按平台）：{text}"
                     + (f"；解锁 {locks} 个手动价（只动变了的平台）" if locks
                        else "；没有手动价要解锁"))
    return want
