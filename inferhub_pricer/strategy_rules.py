# -*- coding: utf-8 -*-
"""条件策略（规则表）：校验、归一化、匹配、冲突检测 —— 纯函数、无 IO。

一条规则：

    {"when": {"market": "low|ref|high", "metric": "pct|count", "op": "gt|gte|lt|lte|eq|between",
              "value": 89.9, "min": 85.0, "max": 90.0},
     "then": {"target": "high|ref|low", "action": "raise|match|cut",
              "unit": "pct|tier"}}

口径（用户 2026-12-15 拍板，2026-12-28 增加档位对手数量）：
  · 条件是**对手**（剔掉我自己之后的市场）的某个档位（low 最便宜档 / ref 主力档 / high 最贵档）；
  · `metric` 二选一：
      - pct（默认）= 该档位的折扣 %（pctOff，数值越大越便宜）；
      - count = **该档位上了多少个号**（对手在该档位的卖家数，按每个模型自己的对手簿算）；
  · 对手数量阈值是非负整数（个）；每个模型分别判断自己的档位人数；
  · 动作三选一：raise 抬价（更贵）/ match 同价 / cut 压价（更便宜）；
  · 幅度二选一：pct 固定 0.1pp / tier 相邻档；
  · 多规则按**列表顺序**判断，第一条命中生效（所以冲突有确定结果）；
  · 作用域：模型 > 平台 > 全局；模型/平台规则覆盖上级（空列表 = 明确不要规则），
    默认组合也按 模型 > 平台 > 全局 解析；规则都没命中时用默认组合。

这个模块只负责"规则本身"；作用域解析在 `strategy.py`，锚点计算在 `control.py`。
"""
from __future__ import annotations

import fnmatch
import math
from typing import Any, Dict, List, Optional, Tuple

MARKET_KEYS: Tuple[str, ...] = ("low", "ref", "high")
MARKET_LABEL: Dict[str, str] = {
    "low": "最便宜档",
    "ref": "主力档",
    "high": "最贵档",
}
METRIC_KEYS: Tuple[str, ...] = ("pct", "count")
METRIC_LABEL: Dict[str, str] = {
    "pct": "折扣",
    "count": "对手数量",
}
OPS: Tuple[str, ...] = ("gt", "gte", "lt", "lte", "eq", "between")
OP_LABEL: Dict[str, str] = {
    "gt": "大于",
    "gte": "大于等于",
    "lt": "小于",
    "lte": "小于等于",
    "eq": "等于",
    "between": "区间",
}

TARGETS: Tuple[str, ...] = ("high", "ref", "low")
ACTIONS: Tuple[str, ...] = ("raise", "match", "cut")
UNITS: Tuple[str, ...] = ("pct", "tier")
TARGET_LABEL: Dict[str, str] = {
    "high": "最贵档",
    "ref": "主力档",
    "low": "最便宜档",
}
ACTION_LABEL: Dict[str, str] = {
    "raise": "抬价",
    "match": "同价",
    "cut": "压价",
}
UNIT_LABEL: Dict[str, str] = {
    "pct": "0.1pp",
    "tier": "相邻档",
}

MIN_PCT = 50.0
MAX_PCT = 99.9
MAX_RULES_PER_SCOPE = 100
MAX_COUNT = 10_000_000
SCOPE_KEYS = ("global", "upstreams", "models", "model_default")


def parse_combo(value: Any) -> Tuple[str, str, str]:
    """把规则里的结果 / "ref:cut:pct" / {target, action, unit} 解析成三元组。"""
    if isinstance(value, str):
        parts = [x.strip().lower() for x in value.split(":")]
        if len(parts) != 3:
            raise ValueError("策略组合要写成 基准:动作:幅度，例如 ref:cut:pct")
        target, action, unit = parts
    elif isinstance(value, dict):
        target = str(value.get("target") or value.get("strategy_target") or "").strip().lower()
        action = str(value.get("action") or value.get("strategy_action") or "").strip().lower()
        unit = str(value.get("unit") or value.get("strategy_unit") or "").strip().lower()
    else:
        raise ValueError("策略组合需要是 {target, action, unit} 或 基准:动作:幅度")
    if target not in TARGETS:
        raise ValueError(f"基准只能是 {' / '.join(TARGETS)}（最贵档/主力档/最便宜档）")
    if action not in ACTIONS:
        raise ValueError(f"动作只能是 {' / '.join(ACTIONS)}（抬价/同价/压价）")
    if unit not in UNITS:
        raise ValueError(f"幅度只能是 {' / '.join(UNITS)}（0.1pp/相邻档）")
    return target, action, unit


def combo_key(value: Any) -> str:
    target, action, unit = parse_combo(value)
    return f"{target}:{action}:{unit}"


def _number(value: Any, what: str, index: int) -> float:
    if isinstance(value, bool):
        raise ValueError(f"第 {index} 条规则：{what}必须是数字（折扣 %）")
    try:
        x = float(value)
    except (TypeError, ValueError):
        raise ValueError(f"第 {index} 条规则：{what}必须是数字（折扣 %）") from None
    if not math.isfinite(x) or x < MIN_PCT - 1e-9 or x > MAX_PCT + 1e-9:
        raise ValueError(
            f"第 {index} 条规则的{what}必须在 {MIN_PCT:g} ~ {MAX_PCT:g} 之间（折扣 %）")
    return round(x, 1)


def _count_number(value: Any, what: str, index: int) -> int:
    """对手数量的阈值：非负整数（单位：个）。"""
    if isinstance(value, bool):
        raise ValueError(f"第 {index} 条规则：{what}必须是非负整数（个）")
    try:
        x = float(value)
    except (TypeError, ValueError):
        raise ValueError(f"第 {index} 条规则：{what}必须是非负整数（个）") from None
    if not math.isfinite(x) or x < 0 or x > MAX_COUNT:
        raise ValueError(f"第 {index} 条规则的{what}必须在 0 ~ {MAX_COUNT} 之间（个）")
    if abs(x - round(x)) > 1e-9:
        raise ValueError(f"第 {index} 条规则的{what}必须是整数（个）")
    return int(round(x))


def normalize_rule(raw: Any, index: int = 1) -> Dict[str, Any]:
    """校验并规范化一条规则（不合法抛 ValueError，整条保存失败而不是悄悄跳过）。"""
    if not isinstance(raw, dict):
        raise ValueError(f"第 {index} 条规则必须是对象")
    when = raw.get("when")
    then = raw.get("then")
    if not isinstance(when, dict):
        raise ValueError(f"第 {index} 条规则缺少 when（条件）")
    if then is None:
        raise ValueError(f"第 {index} 条规则缺少 then（采用的策略组合）")
    market = str(when.get("market") or "").strip().lower()
    metric = str(when.get("metric") or "").strip().lower()
    if market == "count" and not metric:
        # v7.14.0 的旧写法：没有档位、按全簿总数。迁移到主力档的数量条件，避免整份规则失效。
        market, metric = "ref", "count"
    if market not in MARKET_KEYS:
        raise ValueError(f"第 {index} 条规则：对手档位只能是 low / ref / high"
                         f"（最便宜档 / 主力档 / 最贵档）")
    metric = metric or "pct"
    if metric not in METRIC_KEYS:
        raise ValueError(f"第 {index} 条规则：判断维度只能是 pct / count（折扣 / 对手数量）")
    op = str(when.get("op") or "").strip().lower()
    if op not in OPS:
        raise ValueError(f"第 {index} 条规则：比较方式只能是 {' / '.join(OPS)}")
    out_when: Dict[str, Any] = {"market": market, "op": op}
    if metric != "pct":
        out_when["metric"] = metric
    parse_value = _count_number if metric == "count" else _number
    if op == "between":
        low = parse_value(when.get("min"), "区间下限", index)
        high = parse_value(when.get("max"), "区间上限", index)
        if low > high:
            raise ValueError(f"第 {index} 条规则：区间下限不能大于上限")
        out_when["min"] = low
        out_when["max"] = high
    else:
        out_when["value"] = parse_value(when.get("value"), "比较值", index)
    try:
        target, action, unit = parse_combo(then)
    except ValueError as e:
        raise ValueError(f"第 {index} 条规则的策略组合不合法：{e}") from None
    rule: Dict[str, Any] = {
        "when": out_when,
        "then": {"target": target, "action": action, "unit": unit},
    }
    rid = raw.get("id")
    if rid is not None:
        text = str(rid).strip()
        if text:
            rule["id"] = text[:64]
    return rule


def normalize_rules(raw: Any) -> List[Dict[str, Any]]:
    if raw is None:
        return []
    if not isinstance(raw, (list, tuple)):
        raise ValueError("条件规则需要是数组")
    if len(raw) > MAX_RULES_PER_SCOPE:
        raise ValueError(f"一个作用域最多 {MAX_RULES_PER_SCOPE} 条条件规则")
    return [normalize_rule(item, i + 1) for i, item in enumerate(raw)]


def normalize_config(raw: Any) -> Dict[str, Any]:
    """规范化整个 `cfg.strategy_rules` 结构。

    {
      "global": [规则...],
      "upstreams": {"slug": [规则...]},      # key 存在（含空数组）= 不继承全局规则
      "models": {"模型": [规则...]},          # key 存在（含空数组）= 不继承上级规则
      "model_default": {"模型": "ref:cut:pct"} # 单模型默认组合（支持通配符）
    }
    """
    out: Dict[str, Any] = {"global": [], "upstreams": {}, "models": {}, "model_default": {}}
    if raw is None or raw == {}:
        return out
    if isinstance(raw, (list, tuple)):          # 方便：直接写数组 = 全局规则
        out["global"] = normalize_rules(raw)
        return out
    if not isinstance(raw, dict):
        raise ValueError("条件策略配置需要是对象（或全局规则数组）")
    unknown = sorted(set(raw) - set(SCOPE_KEYS))
    if unknown:
        raise ValueError(f"条件策略配置有不认识的字段：{', '.join(unknown)}")
    out["global"] = normalize_rules(raw.get("global") or [])
    for field in ("upstreams", "models"):
        table = raw.get(field) or {}
        if not isinstance(table, dict):
            raise ValueError(f"条件策略的 {field} 需要是对象（key -> 规则数组）")
        clean: Dict[str, List[Dict[str, Any]]] = {}
        for key, rules in table.items():
            name = str(key).strip()
            if not name:
                raise ValueError(f"条件策略的 {field} 里有空 key")
            clean[name] = normalize_rules(rules)
        out[field] = clean
    defaults = raw.get("model_default") or {}
    if not isinstance(defaults, dict):
        raise ValueError("条件策略的 model_default 需要是对象（模型 -> 默认组合）")
    clean_defaults: Dict[str, str] = {}
    for key, value in defaults.items():
        name = str(key).strip()
        if not name:
            raise ValueError("条件策略的 model_default 里有空 key")
        try:
            clean_defaults[name] = combo_key(value)
        except ValueError as e:
            raise ValueError(f"单模型默认组合（{name}）不合法：{e}") from None
    out["model_default"] = clean_defaults
    return out


def safe_config(raw: Any) -> Dict[str, Any]:
    """读取时的防御：手工改坏的配置不让整个定价崩掉（退回空规则）。"""
    try:
        return normalize_config(raw)
    except (TypeError, ValueError):
        return {"global": [], "upstreams": {}, "models": {}, "model_default": {}}


def config_of(cfg: Optional[dict]) -> Dict[str, Any]:
    return safe_config((cfg or {}).get("strategy_rules"))


def lookup_key(table: Any, model_key: str) -> Optional[str]:
    """模型名查表：精确名优先，其次通配符（* / ?，按声明顺序）。"""
    if not isinstance(table, dict) or not model_key:
        return None
    if model_key in table:
        return model_key
    for pattern in table:
        if isinstance(pattern, str) and ("*" in pattern or "?" in pattern) \
                and fnmatch.fnmatch(model_key, pattern):
            return pattern
    return None


def condition_range10(when: Dict[str, Any]) -> Optional[Tuple[int, int]]:
    """折扣条件在 0.1 网格上覆盖的区间（十分位整数，闭区间）；空集返回 None。"""
    if not isinstance(when, dict):
        return None
    if str(when.get("metric") or "").strip().lower() == "count":
        return None
    op = str(when.get("op") or "").strip().lower()

    def tenths(x):
        try:
            return int(round(float(x) * 10))
        except (TypeError, ValueError):
            return None

    low, high = 500, 999

    def clamp(a: int, b: int) -> Optional[Tuple[int, int]]:
        a, b = max(low, a), min(high, b)
        return (a, b) if a <= b else None

    if op == "between":
        lo, hi = tenths(when.get("min")), tenths(when.get("max"))
        if lo is None or hi is None or lo > hi:
            return None
        return clamp(lo, hi)
    value = tenths(when.get("value"))
    if value is None:
        return None
    if op == "gt":
        return clamp(value + 1, high)
    if op == "gte":
        return clamp(value, high)
    if op == "lt":
        return clamp(low, value - 1)
    if op == "lte":
        return clamp(low, value)
    if op == "eq":
        return clamp(value, value)
    return None


def condition_range_count(when: Dict[str, Any]) -> Optional[Tuple[int, int]]:
    """对手数量条件覆盖的整数区间（闭区间）；空集返回 None。"""
    if not isinstance(when, dict):
        return None
    op = str(when.get("op") or "").strip().lower()

    def count(x):
        try:
            n = int(round(float(x)))
        except (TypeError, ValueError):
            return None
        return n if 0 <= n <= MAX_COUNT else None

    def clamp(a: int, b: int) -> Optional[Tuple[int, int]]:
        a, b = max(0, a), min(MAX_COUNT, b)
        return (a, b) if a <= b else None

    if op == "between":
        lo, hi = count(when.get("min")), count(when.get("max"))
        if lo is None or hi is None or lo > hi:
            return None
        return clamp(lo, hi)
    value = count(when.get("value"))
    if value is None:
        return None
    if op == "gt":
        return clamp(value + 1, MAX_COUNT)
    if op == "gte":
        return clamp(value, MAX_COUNT)
    if op == "lt":
        return clamp(0, value - 1)
    if op == "lte":
        return clamp(0, value)
    if op == "eq":
        return clamp(value, value)
    return None


def _compare_int(actual: int, op: str, low: int, high: int) -> bool:
    if op == "between":
        return low <= actual <= high
    if op == "gt":
        return actual > low
    if op == "gte":
        return actual >= low
    if op == "lt":
        return actual < low
    if op == "lte":
        return actual <= low
    if op == "eq":
        return actual == low
    return False


def rule_matches(rule: Dict[str, Any], market: Optional[Dict[str, Any]]) -> bool:
    """这个对手市场是否满足这条规则。

    `market` = {"low": 折扣%, "ref": 折扣%, "high": 折扣%,
               "low_count": 最便宜档对手数, "ref_count": 主力档对手数,
               "high_count": 最贵档对手数}
    （已扣掉我自己；每个模型各自的对手簿；缺读数的维度条件不命中）。
    """
    if not isinstance(rule, dict) or not isinstance(market, dict):
        return False
    when = rule.get("when")
    if not isinstance(when, dict):
        return False
    key = str(when.get("market") or "").strip().lower()
    metric = str(when.get("metric") or "pct").strip().lower()
    op = str(when.get("op") or "").strip().lower()
    if metric == "count":
        actual = market.get(f"{key}_count")
        if actual is None:
            return False
        try:
            a = int(round(float(actual)))
        except (TypeError, ValueError):
            return False
        if op == "between":
            try:
                lo = int(round(float(when.get("min"))))
                hi = int(round(float(when.get("max"))))
            except (TypeError, ValueError):
                return False
            return _compare_int(a, op, lo, hi)
        try:
            v = int(round(float(when.get("value"))))
        except (TypeError, ValueError):
            return False
        return _compare_int(a, op, v, v)

    actual = market.get(key)
    if actual is None:
        return False
    try:
        a = int(round(float(actual) * 10))
    except (TypeError, ValueError):
        return False
    if op == "between":
        try:
            lo = int(round(float(when.get("min")) * 10))
            hi = int(round(float(when.get("max")) * 10))
        except (TypeError, ValueError):
            return False
        return _compare_int(a, op, lo, hi)
    try:
        v = int(round(float(when.get("value")) * 10))
    except (TypeError, ValueError):
        return False
    return _compare_int(a, op, v, v)


def match_rules(rules: Any, market: Optional[Dict[str, Any]]) -> Tuple[Optional[int], Optional[Dict]]:
    """按顺序找第一条命中的规则，返回 (0 起的序号, 规则)；没有命中返回 (None, None)。"""
    if not isinstance(rules, (list, tuple)):
        return None, None
    for i, rule in enumerate(rules):
        if rule_matches(rule, market):
            return i, rule
    return None, None


def conflicts(rules: Any) -> List[Dict[str, Any]]:
    """提示规则之间的条件重叠（按顺序前面的优先，所以只是提醒不是错误）。"""
    if not isinstance(rules, (list, tuple)):
        return []
    out: List[Dict[str, Any]] = []
    for i in range(len(rules)):
        when_i = (rules[i] or {}).get("when") if isinstance(rules[i], dict) else None
        if not isinstance(when_i, dict):
            continue
        market_i = str(when_i.get("market") or "").strip().lower()
        metric_i = str(when_i.get("metric") or "pct").strip().lower()
        range_i = (condition_range_count(when_i) if metric_i == "count"
                   else condition_range10(when_i))
        if range_i is None:
            continue
        for j in range(i + 1, len(rules)):
            when_j = (rules[j] or {}).get("when") if isinstance(rules[j], dict) else None
            if not isinstance(when_j, dict):
                continue
            if str(when_j.get("market") or "").strip().lower() != market_i:
                continue
            if str(when_j.get("metric") or "pct").strip().lower() != metric_i:
                continue
            range_j = (condition_range_count(when_j) if metric_i == "count"
                       else condition_range10(when_j))
            if range_j is None:
                continue
            if max(range_i[0], range_j[0]) <= min(range_i[1], range_j[1]):
                out.append({
                    "a": i + 1,
                    "b": j + 1,
                    "text": f"第 {i + 1} 条与第 {j + 1} 条条件重叠；"
                            f"按顺序第 {i + 1} 条优先",
                })
    return out
