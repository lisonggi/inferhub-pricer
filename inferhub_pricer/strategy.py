# -*- coding: utf-8 -*-
"""策略组合的落地：**每个平台各认自己的「目标 × 策略 × 幅度」**。

口径（用户定死）：
  · 手动 > 范围 > 策略。手动价是最高优先级，只按自己的有效期结束（倒计时 / 到点 / 永久），
    换策略**不会**偷偷解锁它 —— 否则"策略"就骑到"手动"头上了。
  · 生效组合 = `upstream_strategy[slug]`（这个平台单独设的）或三个全局值
  · 同一组合再点一次 = 重新开始（用版本号，不靠比字符串）
"""
from __future__ import annotations

from typing import Dict, Optional

from . import params
from .store import Store


def combo_key(combo: Dict[str, str]) -> str:
    """组合 -> "目标:策略:幅度"（state / 配置里都用它，便于比较和落盘）。"""
    return ":".join((str(combo.get("strategy_target") or "ref"),
                     str(combo.get("strategy_action") or "match"),
                     str(combo.get("strategy_unit") or "pct")))


def combo_label(combo: Dict[str, str]) -> str:
    from . import control
    return control.strategy_label(combo)


def _seen_map(seen: Optional[dict], want: Dict[str, dict]) -> Optional[Dict[str, str]]:
    """上次记下的"每个平台用哪个组合"。兼容老格式（state 里只有一个字符串）。"""
    if not isinstance(seen, dict):
        return None
    raw = seen.get("map")
    if not isinstance(raw, dict):
        value = seen.get("value")
        if isinstance(value, str) and value:
            return {slug: value for slug in want}
        return None
    if list(raw) == [""]:                       # 老格式："一个全局值"
        value = raw[""]
        return {slug: str(value) for slug in want} if value else None
    return {str(k): str(v) for k, v in raw.items()}


def adopt(store: Store, cfg: dict, upstreams: Dict[str, dict], log=None) -> Dict[str, dict]:
    """对齐"当前每个平台该用哪个组合"。返回 {slug: 组合 dict}。

    注意：这里**不再解锁手动价**。手动价在有效期内是最高优先级，
    「换策略」不是「覆盖手动价」的意思；要提前恢复策略，用户点行上的「解锁」。
    """
    want = params.strategy_by_upstream(cfg, upstreams.keys())
    if not want:
        return want
    rev = store.strategy_rev()
    seen = store.strategy_seen() or {}
    prev = _seen_map(seen, want)
    keys = {slug: combo_key(combo) for slug, combo in want.items()}

    if prev is None:
        changed = set(want)                    # 第一次识别：全部按"新指令"过一遍
    else:
        changed = {slug for slug, key in keys.items() if prev.get(slug) != key}
        if not changed:
            if int(seen.get("rev") or 0) == rev:
                return want                    # 什么都没变：什么都不做
            changed = set(want)                # 同一组合又点了一次 = 重新开始

    store.put_strategy_seen(rev, keys)
    if log is not None:
        text = "，".join(f"{slug}={combo_label(want[slug])}" for slug in sorted(want))
        if prev is None:
            log.info(f"策略（按平台）：{text}；第一次识别")
        else:
            touched = "，".join(f"{slug}={combo_label(want[slug])}"
                               for slug in sorted(changed))
            log.info(f"策略（按平台）：{text}；这次变了：{touched}")
    return want
