# -*- coding: utf-8 -*-
"""策略落地：默认组合 + 条件策略，支持 全局 / 平台 / 模型 三级作用域。

口径（用户定死）：
  · 手动 > 折扣范围 > 策略。手动价是最高优先级，只按自己的有效期结束（倒计时 / 到点 / 永久），
    换策略**不会**偷偷解锁它 —— 否则"策略"就骑到"手动"头上了。
  · 默认组合 = 模型（model_default） > 平台（upstream_strategy[slug]） > 全局三个值。
  · 规则来源 = 模型规则（strategy_rules.models[模型]） > 平台规则（upstreams[slug]） > 全局规则。
    某层写了 key（哪怕是空数组 []）就表示"这一层自己定，不继承上级"。
  · 规则按列表顺序从上到下，第一条命中生效；都没命中用默认组合。
  · 同一组合再点一次 = 重新开始（用版本号，不靠比字符串）。
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional

from . import params
from . import strategy_rules as rules_mod
from .store import Store


def combo_key(combo: Dict[str, str]) -> str:
    """组合 -> "基准:动作:幅度"（state / 配置里都用它，便于比较和落盘）。"""
    return ":".join((str(combo.get("strategy_target") or "ref"),
                     str(combo.get("strategy_action") or "match"),
                     str(combo.get("strategy_unit") or "pct")))


def combo_label(combo: Dict[str, str]) -> str:
    from . import control
    return control.strategy_label(combo)


def _rule_combo(rule: Dict[str, Any]) -> Dict[str, str]:
    target, action, unit = rules_mod.parse_combo(rule.get("then") or {})
    return {"strategy_target": target, "strategy_action": action, "strategy_unit": unit}


def _rules_scope(cfg: Optional[dict], slug: str, model_key: str):
    """(规则列表, 作用域, 命中的 key)。模型 > 平台 > 全局。"""
    cfg = cfg or {}
    conf = rules_mod.config_of(cfg)
    key = rules_mod.lookup_key(conf.get("models"), model_key)
    if key is not None:
        return list(conf["models"][key]), "model", key
    if slug and slug in (conf.get("upstreams") or {}):
        return list(conf["upstreams"][slug]), "upstream", slug
    return list(conf.get("global") or []), "global", ""


def _default_combo(cfg: Optional[dict], slug: str, model_key: str):
    """(默认组合, 来源)。模型 > 平台 > 全局。"""
    cfg = cfg or {}
    own = params.model_strategy(cfg, model_key)
    if own:
        return own, "model"
    up = params.upstream_strategy(cfg, slug)
    if up:
        return up, "upstream"
    return params.global_combo(cfg), "global"


def resolve_for(cfg: Optional[dict], slug: str, model_key: str,
                market: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """这个模型此刻该用哪个策略组合。

    `market` = {"low": 最便宜档折扣%, "ref": 主力档折扣%, "high": 最贵档折扣%,
    "low_count": 最便宜档对手数, "ref_count": 主力档对手数,
    "high_count": 最贵档对手数}
    （已经扣掉我自己；每个模型分别按自己的对手簿算）。缺读数的维度条件不命中。
    """
    rules, rules_source, matched_key = _rules_scope(cfg, slug, model_key)
    default_combo, combo_source = _default_combo(cfg, slug, model_key)
    idx, rule = rules_mod.match_rules(rules, market)
    if rule is not None:
        try:
            combo = _rule_combo(rule)
        except (TypeError, ValueError):        # 手工改坏的配置：跳过规则用默认
            combo = None
        if combo is not None:
            return {
                "combo": combo,
                "label": combo_label(combo),
                "source": rules_source,
                "ruleIndex": int(idx) + 1,
                "rule": rule,
                "rulesSource": rules_source,
                "rulesKey": matched_key,
                "defaultCombo": default_combo,
                "defaultSource": combo_source,
            }
    return {
        "combo": default_combo,
        "label": combo_label(default_combo),
        "source": combo_source,
        "ruleIndex": None,
        "rule": None,
        "rulesSource": rules_source,
        "rulesKey": matched_key,
        "defaultCombo": default_combo,
        "defaultSource": combo_source,
    }


def settings(cfg: Optional[dict], slugs: List[str],
             model_slugs: Optional[Dict[str, str]] = None) -> Dict[str, Any]:
    """给「条件策略」界面用的完整作用域快照（规则已规范化 + 冲突提示）。"""
    cfg = cfg or {}
    conf = rules_mod.config_of(cfg)
    global_combo = params.global_combo(cfg)
    model_slugs = dict(model_slugs or {})
    up_keys = set(conf.get("upstreams") or {})
    up_keys |= set((cfg.get("upstream_strategy") or {}).keys())
    all_slugs = sorted(set(slugs or []) | up_keys)

    upstreams: Dict[str, Any] = {}
    for slug in all_slugs:
        own_combo = params.upstream_strategy(cfg, slug)
        own_rules_key = slug in (conf.get("upstreams") or {})
        own_rules = list(conf["upstreams"][slug]) if own_rules_key else None
        eff_rules = own_rules if own_rules_key else list(conf.get("global") or [])
        eff_default = own_combo or global_combo
        upstreams[slug] = {
            "slug": slug,
            "ownCombo": own_combo is not None,
            "combo": own_combo,
            "parentCombo": dict(global_combo),
            "effectiveCombo": dict(own_combo or global_combo),
            "inheritedCombo": dict(global_combo),
            "comboLabel": combo_label(own_combo or global_combo),
            "ownRules": own_rules_key,
            "rules": own_rules,
            "effectiveRules": eff_rules,
            "rulesSource": "upstream" if own_rules_key else "global",
            "conflicts": rules_mod.conflicts(eff_rules),
        }

    model_keys = set(model_slugs) | set(conf.get("models") or {}) | set(conf.get("model_default") or {})
    models: Dict[str, Any] = {}
    for model in sorted(model_keys):
        slug = model_slugs.get(model, "")
        own_combo = params.model_strategy(cfg, model)
        model_rules_key = rules_mod.lookup_key(conf.get("models"), model)
        own_rules = (list(conf["models"][model_rules_key])
                     if model_rules_key is not None else None)
        up_combo = params.upstream_strategy(cfg, slug)
        up_rules_key = bool(slug) and slug in (conf.get("upstreams") or {})
        up_rules = list(conf["upstreams"][slug]) if up_rules_key else None
        if model_rules_key is not None:
            eff_rules, rules_source = own_rules or [], "model"
        elif up_rules_key:
            eff_rules, rules_source = up_rules or [], "upstream"
        else:
            eff_rules, rules_source = list(conf.get("global") or []), "global"
        eff_combo = own_combo or up_combo or global_combo
        defaults = {
            "model": rules_mod.combo_key(own_combo) if own_combo else None,
            "upstream": rules_mod.combo_key(up_combo) if up_combo else None,
            "global": rules_mod.combo_key(global_combo),
        }
        models[model] = {
            "model": model,
            "slug": slug,
            "ownCombo": own_combo is not None,
            "combo": own_combo,
            "parentCombo": dict(up_combo or global_combo),
            "effectiveCombo": dict(eff_combo),
            "inheritedCombo": dict(eff_combo),
            "comboLabel": combo_label(eff_combo),
            "defaultSource": ("model" if own_combo else
                              ("upstream" if up_combo else "global")),
            "inheritedDefaults": defaults,
            "ownRules": model_rules_key is not None,
            "rules": own_rules,
            "effectiveRules": eff_rules,
            "rulesSource": rules_source,
            "conflicts": rules_mod.conflicts(eff_rules),
        }

    return {
        "global": {
            "combo": dict(global_combo),
            "comboLabel": combo_label(global_combo),
            "rules": list(conf.get("global") or []),
            "conflicts": rules_mod.conflicts(conf.get("global") or []),
        },
        "upstreams": upstreams,
        "models": models,
        "knownUpstreams": sorted(set(slugs or []) | up_keys),
        "knownModels": sorted(model_keys),
    }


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
    """对齐"当前每个平台该用哪个默认组合"。返回 {slug: 组合 dict}。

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
