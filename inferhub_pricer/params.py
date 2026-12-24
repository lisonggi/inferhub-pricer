# -*- coding: utf-8 -*-
"""参数：唯一真源。

一张 SPECS 表同时产出四样东西，避免"默认值 / 校验 / 前端表单 / 文档"各写一份：

    defaults()        引擎用的完整默认值
    resolve()         默认值 -> config -> 单模型覆盖
    validate_patch()  Web / CLI 写回配置时的类型与范围校验
    schema()          前端参数面板的渲染描述

⚠ 设计原则：**参数越少越好**。定价策略就是"用户选档位 + 若干护栏"（见 control.py），
不需要旋钮；这里只留"钱"和"运维"两类必须由人来定的事：

    钱：卖法档位（strategy）、最多打多少折（max_pct_off）、绝对底价、恶意砸价线
    运维：api_key、限速、单模型覆盖

所以别再往里加"要不要压价 / 让多少 / 同价容差 / 防抖死区 / 观察窗口"这类东西 ——
那些是策略，策略写死在 `control.decide()` 里，用测试守住。
"""
from __future__ import annotations

import copy
import fnmatch
import re
from dataclasses import dataclass
from typing import Any, Dict, Iterable, List, Optional, Tuple

from . import strategy_rules as rules_mod

# 字段种类（前端据此选控件）
INT = "int"
FLOAT = "float"
BOOL = "bool"
STR = "str"
SELECT = "select"
LIST = "list"             # 字符串数组
MAP = "map"               # 字符串 -> 任意值

# 分组（前端据此分 Tab）
GROUP_ORDER = ("core", "advanced")
GROUPS = {
    "core": ("核心", "只有这几项跟钱有关：最多让到哪、绝对底价、什么价算恶意砸价"),
    "advanced": ("高级", "密钥、限速、模型白名单；不确定就别动"),
}


@dataclass(frozen=True)
class Spec:
    key: str
    default: Any
    kind: str
    group: str
    label: str
    hint: str = ""
    minimum: Optional[float] = None
    maximum: Optional[float] = None
    step: Optional[float] = None
    suffix: str = ""
    options: Tuple[Tuple[str, str], ...] = ()
    editable: bool = True
    secret: bool = False
    # 不在参数面板里出现（只作为内部默认值 / 由挂单决策页管理，见 webapp 的 /api/range）
    hidden: bool = False


def _opt(*pairs: Tuple[str, str]) -> Tuple[Tuple[str, str], ...]:
    return tuple(pairs)


SPECS: Tuple[Spec, ...] = (
    # ================= 核心：只跟钱有关，就这 6 个 =================
    Spec("dry_run", True, BOOL, "core", "演练模式",
         "打开时只算不下发；确认没问题再关掉"),
    Spec("auto_run", False, BOOL, "core", "自动跑", "按间隔自己跑一轮，不用手点"),
    Spec("realtime_repricing", False, BOOL, "advanced", "实时定价",
         "撮合簿一变就给每个模型重算、该改就立刻改（不再等整分钟）。"
         "关掉 = 回到按间隔跑整轮"),
    Spec("interval_seconds", 300, INT, "core", "自动跑间隔",
         "只在「实时定价」关掉时生效", minimum=60, maximum=86400, step=30, suffix="秒"),
    # 策略组合：基准档位 × 动作 × 幅度。这是定价策略唯一的"意图"来源。
    # 优先级（用户定死）：手动 > 范围 > 策略。
    Spec("strategy_target", "ref", SELECT, "core", "基准档位",
         "从对手档位里挑一个基准：最贵档（折扣最小）/ 主力档（卖家最多）/ 最便宜档（折扣最大）。"
         "「最贵档/最便宜档」按**价格**说：最贵 = 价格最高、折扣最小。"
         "多平台/单模型可以在「条件策略」里单独设置",
         options=_opt(("high", "最贵档 —— 对手里价格最高的真实档（折扣最小）"),
                      ("ref", "主力档 —— 对手里最有分量的档位"),
                      ("low", "最便宜档 —— 对手里价格最低的真实档（折扣最大）"))),
    Spec("strategy_action", "match", SELECT, "core", "动作",
         "相对基准档位往哪边挪：抬价（更贵，折扣变小）/ 同价（不动）/ 压价（更便宜，折扣变大）。"
         "压价按设置直接执行（不再有「不领跌」拦截）",
         options=_opt(("raise", "抬价 —— 比基准更贵一格（价格更高，折扣 −0.1）"),
                      ("match", "同价 —— 和基准同价"),
                      ("cut", "压价 —— 比基准更便宜一格（价格更低，折扣 +0.1）"))),
    Spec("strategy_unit", "pct", SELECT, "core", "幅度",
         "抬价 / 压价挪多少：0.1pp（固定 0.1 个百分点）/ 相邻档（市场里相邻的真实档位）。"
         "没有相邻档、或最近的档位隔着超过 5pp 时自动退回 0.1pp",
         options=_opt(("pct", "0.1pp —— 固定挪 0.1 个百分点"),
                      ("tier", "相邻档 —— 跳到市场相邻的真实档位"))),
    Spec("halt_streak", 12, INT, "core", "熔断阈值（连续压价次数）",
         "同一个模型在 10 分钟内连续往便宜里调这么多次就熔断 30 分钟。"
         "0 = 不熔断。只算比市场最便宜档还深的压价，抬价不计",
         minimum=0, maximum=1000, step=1, suffix="次"),
    Spec("ref_min_pct_of_mine", 33.3, FLOAT, "core", "主力档对手占比（占我的 %）",
         "算市场主力档时，某一档的对手要占到我的在售账号数的百分之几才算有分量"
         "（默认 33.3% ≈ 1/3）。0 = 关闭占比条件。"
         "与下一项「家数门槛」满足其一即可（至少 3 家）；设了门槛后不再受全市场 1% 零星门槛限制。"
         "两项都 0 = 不按我占多数过滤",
         minimum=0.0, maximum=1000.0, step=0.1, suffix="%"),
    Spec("ref_min_units", 0, INT, "core", "主力档对手家数（绝对门槛）",
         "或者某一档的对手达到这么多家就算有分量（0 = 关闭这条）。"
         "例：设 50，则一档有 50 家对手即使不到我账号数的占比，也能当主力档",
         minimum=0, maximum=100000, step=1, suffix="家"),
    Spec("max_pct_off", 98.0, FLOAT, "core", "最高折扣（全局）",
         "最多愿意打多少折扣。98 = 不低于官方价 2%；让到这里就不再往下让",
         minimum=50, maximum=99.9, step=0.1, suffix="%", hidden=True),
    Spec("min_pct_off", 50.0, FLOAT, "core", "最低折扣（全局）",
         "最贵只允许到多少折扣。50 = 平台允许的最贵价。"
         "和最高折扣一起在「挂单决策」页里按模型设置（这里是没单独设过的模型的默认值）",
         minimum=50.0, maximum=99.9, step=0.1, suffix="%", hidden=True),
    Spec("min_price_pct_of_official", 0.1, FLOAT, "core", "绝对底价（占官方价）",
         "任何情况下挂单价都不低于官方价的百分之几", minimum=0.0, maximum=100.0,
         step=0.1, suffix="%"),
    Spec("suspicious_price_pct_of_official", 0.5, FLOAT, "core", "恶意砸价线（占官方价）",
         "最便宜档低于官方价的这个比例 -> 判定恶意砸价/僵尸挂单，只报警不跟（0 = 关闭）",
         minimum=0.0, maximum=100.0, step=0.1, suffix="%"),

    # ================= 高级：连接与运维 =================
    Spec("api_key", "", STR, "advanced", "API Key",
         "config 类型密钥：能读价、能改价，但不能花钱/提现", secret=True),
    Spec("base_url", "https://inferhub.dev/api", STR, "advanced", "管理 API 地址",
         "官方管理 API 基址"),
    Spec("only_models", [], LIST, "advanced", "只管理这些模型",
         "留空 = 全部已启用模型。支持通配符，例如 cbcn/*"),
    Spec("exclude_models", [], LIST, "advanced", "排除这些模型", "通配符，优先级高于白名单"),
    Spec("model_max_pct_off", {}, MAP, "advanced", "★ 单模型最高折扣",
         '按模型单独设最高折扣，例如 {"cbcn/glm-5.3": 99.9, "cbcn/kimi-k3": 97}。'
         '支持通配符 {"cbcn/*": 99}。留空 = 用上面的全局值。'
         '有的模型本来就该打到 99.9，一刀切会把它们卡死卖不出去', hidden=True),
    Spec("model_min_pct_off", {}, MAP, "advanced", "★ 单模型最低折扣",
         '按模型单独设最低折扣（最贵那一端），例如 {"cbcn/glm-5.3": 70}。'
         '支持通配符 {"cbcn/*": 60}。留空 = 用全局 min_pct_off', hidden=True),
    Spec("upstream_strategy", {}, MAP, "advanced", "★ 每个平台各自的默认策略组合",
         '按平台（upstream）分别设默认「基准:动作:幅度」，例如 '
         '{"codebuddy-cn": "ref:match:pct", "opencode-go": "low:cut:tier"}。'
         '留空 = 所有平台都用全局默认。条件都没命中时用它；'
         '每个平台只认自己的组合：改一个平台不会动另一个平台的价'),
    Spec("strategy_rules", {}, MAP, "advanced", "★ 条件策略规则与单模型默认组合",
         '按作用域保存条件规则和单模型默认组合：'
         '{"global": [...], "upstreams": {"slug": [...]}, "models": {"模型": [...]}, '
         '"model_default": {"模型": "基准:动作:幅度"}}。'
         '规则按顺序第一条命中生效；空的规则数组 = 明确不继承上级规则；'
         '界面在「条件策略」里设置', hidden=True),
    Spec("max_requests_per_minute", 90, INT, "advanced", "请求限速",
         "平台硬限制 100 次/分钟（与 MCP 共用一个桶），90 留一点余量。"
         "调小只会让自己排队干等，不会让平台更快",
         minimum=5, maximum=100, step=5, suffix="次/分"),
    Spec("verify_writes", True, BOOL, "advanced", "改价后回读校验",
         "每个写过的 upstream 多 1 次请求，确认平台真的收下了新价"),
    Spec("recheck_minutes", 30, INT, "advanced", "多久让平台重新检查账号",
         "账号/额度更新后平台不会自己重探，不检查新额度就永远不生效。"
         "0 = 关闭自动检查（仍可在界面上手动点一下）",
         minimum=0, maximum=1440, step=5, suffix="分钟"),
    Spec("transport", "auto", SELECT, "advanced", "网络传输方式",
         "auto = 先 urllib，遇到 TLS 握手/证书错误自动回退到系统 curl",
         options=_opt(("auto", "auto（推荐）"), ("urllib", "只用 urllib"), ("curl", "只用 curl"))),
    Spec("insecure_tls", False, BOOL, "advanced", "跳过 HTTPS 证书校验",
         "仅在确认被中间人代理拦截、且信任该链路时开启"),
    Spec("proxy_url", "", STR, "advanced", "SOCKS5 代理",
         "形如 socks5://用户名:密码@host:port（或 socks5h://）。留空 = 直连。"
         "所有访问平台 / 公开行情的请求都走它；支持用户名密码认证"),
    Spec("webhook_url", "", STR, "advanced", "告警 Webhook",
         "恶意砸价 / 回读不一致时推送一条消息（Discord/飞书/Slack 均可）"),
    Spec("upstreams", [], LIST, "advanced", "upstream 白名单",
         "留空 = 自动从 /publisher/pool 探测我有账号的 upstream（推荐）"),

    # ================= 仅文件配置（不给 UI 改） =================
    Spec("log_file", "pricing.log.jsonl", STR, "advanced", "日志文件", editable=False),
    Spec("state_file", "state.json", STR, "advanced", "状态文件", editable=False),
)

BY_KEY: Dict[str, Spec] = {s.key: s for s in SPECS}
CORE_KEYS: Tuple[str, ...] = tuple(s.key for s in SPECS if s.group == "core")


def defaults() -> Dict[str, Any]:
    """完整默认值（深拷贝，调用方可以随便改）。"""
    return {s.key: copy.deepcopy(s.default) for s in SPECS}


def fill_defaults(cfg: dict) -> dict:
    """补上缺失的参数（老配置文件里没有新加的键时用默认值）。"""
    for s in SPECS:
        if s.editable and s.key not in cfg:
            cfg[s.key] = copy.deepcopy(s.default)
    return cfg


DEFAULTS: Dict[str, Any] = defaults()


# 老配置（v6 及以前）里的五档卖法 -> 新组合。只用于升级迁移，UI 不再暴露。
LEGACY_STRATEGY = {
    "shy": "high:raise:pct",
    "steady": "ref:match:pct",
    "fast": "ref:cut:pct",
    "push": "ref:cut:pct",      # 三格的老语义没有等价物；按"压价一格"迁移
    "clear": "low:cut:pct",
}


def resolve(cfg: Optional[dict], model_key: Optional[str] = None,
            override: Optional[dict] = None) -> Dict[str, Any]:
    """合并配置，并把「单模型折扣范围」解析成本模型实际生效的 min/max。

    查找顺序：精确模型名 -> 通配符（按声明顺序）-> 全局值。
    老配置里的 `strategy`（五档卖法）会自动迁移成新组合。
    """
    p = defaults()
    for k, v in (cfg or {}).items():
        if k in BY_KEY and v is not None:
            p[k] = copy.deepcopy(v)
    for k, v in (override or {}).items():
        if k in BY_KEY and v is not None:
            p[k] = copy.deepcopy(v)
    for source in (cfg or {}), (override or {}):
        # 老配置里的 strategy（五档卖法）优先迁移；新配置不会再带这个键（prune 会丢掉）
        legacy = LEGACY_STRATEGY.get(str(source.get("strategy") or "").lower())
        if legacy:
            p.update(dict(zip(COMBO_KEYS, legacy.split(":"))))
    key = model_key or ""
    m = _model_max(key, p.get("model_max_pct_off"))
    if m is not None:
        p["max_pct_off"] = m
    n = _model_max(key, p.get("model_min_pct_off"))
    if n is not None:
        p["min_pct_off"] = n
    return p


def _model_max(model_key: str, table: Any) -> Optional[float]:
    """单模型最高折扣：精确名优先，其次通配符（含 "*"），都没有就 None。"""
    if not isinstance(table, dict) or not model_key:
        return None
    for name, value in table.items():
        if name == model_key:
            try:
                return max(50.0, min(99.9, float(value)))
            except (TypeError, ValueError):
                return None
    for name, value in table.items():
        if isinstance(name, str) and ("*" in name or "?" in name) \
                and fnmatch.fnmatch(model_key, name):
            try:
                return max(50.0, min(99.9, float(value)))
            except (TypeError, ValueError):
                return None
    return None


# 策略组合的三个维度（与 control.py / strategy_rules.py 保持一致）
COMBO_TARGETS = rules_mod.TARGETS
COMBO_ACTIONS = rules_mod.ACTIONS
COMBO_UNITS = rules_mod.UNITS
COMBO_KEYS = ("strategy_target", "strategy_action", "strategy_unit")


def parse_combo(value: Any) -> tuple:
    """把 "ref:cut:pct"（或 {target, action, unit}）解析成三元组；不合法抛 ValueError。"""
    if isinstance(value, dict):
        target = str(value.get("target") or value.get("strategy_target") or "").lower()
        action = str(value.get("action") or value.get("strategy_action") or "").lower()
        unit = str(value.get("unit") or value.get("strategy_unit") or "").lower()
    else:
        parts = [x.strip().lower() for x in str(value or "").split(":")]
        if len(parts) != 3:
            raise ValueError("策略组合要写成 目标:策略:幅度，例如 ref:cut:pct")
        target, action, unit = parts
    if target not in COMBO_TARGETS or action not in COMBO_ACTIONS or unit not in COMBO_UNITS:
        raise ValueError("策略组合只能是 "
                         f"{'/'.join(COMBO_TARGETS)} : {'/'.join(COMBO_ACTIONS)} : "
                         f"{'/'.join(COMBO_UNITS)}")
    return target, action, unit


def combo_dict(value: Any) -> Dict[str, str]:
    if isinstance(value, str):
        value = LEGACY_STRATEGY.get(value.strip().lower(), value)
    target, action, unit = parse_combo(value)
    return {"strategy_target": target, "strategy_action": action, "strategy_unit": unit}


def global_combo(cfg: Optional[dict]) -> Dict[str, str]:
    """全局策略组合（坏值按 主力/同价/折扣 回落；老 strategy 自动迁移）。"""
    cfg = cfg or {}
    legacy = LEGACY_STRATEGY.get(str(cfg.get("strategy") or "").strip().lower())
    if legacy:
        target, action, unit = legacy.split(":")
    else:
        target = str(cfg.get("strategy_target") or "ref").strip().lower()
        action = str(cfg.get("strategy_action") or "match").strip().lower()
        unit = str(cfg.get("strategy_unit") or "pct").strip().lower()
    return {"strategy_target": target if target in COMBO_TARGETS else "ref",
            "strategy_action": action if action in COMBO_ACTIONS else "match",
            "strategy_unit": unit if unit in COMBO_UNITS else "pct"}


def upstream_strategy(cfg: Optional[dict], slug: str) -> Optional[Dict[str, str]]:
    """这个平台单独设的默认策略组合；没单独设 = None（用全局那个）。"""
    table = (cfg or {}).get("upstream_strategy")
    if not isinstance(table, dict) or not slug:
        return None
    value = table.get(slug)
    if value in (None, "", {}):
        return None
    if isinstance(value, str):
        legacy = LEGACY_STRATEGY.get(value.strip().lower())
        if legacy:
            value = legacy
    try:
        return combo_dict(value)
    except (TypeError, ValueError):
        return None


def model_strategy(cfg: Optional[dict], model_key: str) -> Optional[Dict[str, str]]:
    """这个模型单独设的默认策略组合（精确名优先于通配符）；没设 = None。"""
    if not model_key:
        return None
    table = rules_mod.config_of(cfg).get("model_default") or {}
    key = rules_mod.lookup_key(table, model_key)
    if key is None:
        return None
    try:
        return combo_dict(table[key])
    except (TypeError, ValueError):
        return None


def strategy_by_upstream(cfg: Optional[dict], slugs: Iterable[str],
                         default: Optional[Dict[str, str]] = None) -> Dict[str, Dict[str, str]]:
    """每个平台当前实际生效的策略组合（没单独设的用全局值）。"""
    base = default if isinstance(default, dict) else global_combo(cfg)
    return {slug: (upstream_strategy(cfg, slug) or dict(base)) for slug in slugs}


def effective_max_pct(cfg: dict, model_key: str) -> Tuple[float, str]:
    """这个模型当前**实际生效**的最高折扣，以及它是哪来的。

    返回 (pct, source)，source ∈ {"model", "global"}：
        单模型覆盖（精确名优先于通配符）-> "model"
        用全局 max_pct_off              -> "global"
    界面要能一眼看出"这个 99.9 是我单独给它开的，还是全局都是这个数"。
    """
    cfg = cfg or {}
    base = float(cfg.get("max_pct_off") or 98.0)
    override = _model_max(model_key or "", cfg.get("model_max_pct_off"))
    if override is not None:
        return min(max(float(override), 50.0), 99.9), "model"
    return min(max(base, 50.0), 99.9), "global"


def effective_min_pct(cfg: dict, model_key: str) -> Tuple[float, str]:
    """这个模型当前**实际生效**的最低折扣（最贵那一端），以及它是哪来的。

    返回 (pct, source)，source ∈ {"model", "global"}：单模型覆盖优先于全局值。
    """
    cfg = cfg or {}
    base = float(cfg.get("min_pct_off") or 50.0)
    override = _model_max(model_key or "", cfg.get("model_min_pct_off"))
    if override is not None:
        return min(max(float(override), 50.0), 99.9), "model"
    return min(max(base, 50.0), 99.9), "global"


def model_selected(cfg: dict, model_key: str) -> bool:
    only = cfg.get("only_models") or []
    excl = cfg.get("exclude_models") or []
    if any(fnmatch.fnmatch(model_key, pat) for pat in excl):
        return False
    if only:
        return any(fnmatch.fnmatch(model_key, pat) for pat in only)
    return True


def prune(cfg: dict) -> Tuple[Dict[str, Any], List[str]]:
    """丢掉配置文件里已经不是参数的键（老版本残留），返回 (干净配置, 被丢掉的键)。"""
    stale = [k for k in cfg if k not in BY_KEY]
    return ({k: v for k, v in cfg.items() if k in BY_KEY}, stale)


# ---------------------------------------------------------------------------
# 校验（Web / CLI 写回配置走这里）
# ---------------------------------------------------------------------------
@dataclass
class PatchResult:
    applied: Dict[str, Any]
    rejected: List[str]
    errors: List[str]

    def raise_if_invalid(self) -> None:
        if self.errors:
            raise ValueError("；".join(self.errors))


_SPLIT = re.compile(r"[\s,]+")


def _coerce(spec: Spec, value: Any) -> Any:
    kind = spec.kind
    if kind == BOOL:
        return bool(value)
    if kind == INT:
        n: Any = int(float(value))
    elif kind == FLOAT:
        n = float(value)
    if kind in (INT, FLOAT):
        if spec.minimum is not None and n < spec.minimum:
            raise ValueError(f"{spec.label} 不能小于 {_num(spec.minimum)}")
        if spec.maximum is not None and n > spec.maximum:
            raise ValueError(f"{spec.label} 不能大于 {_num(spec.maximum)}")
        return n
    if kind == STR:
        text = str(value).strip()
        if spec.key == "proxy_url" and text and not re.match(r"(?i)^socks5h?://", text):
            raise ValueError(f"{spec.label} 只支持 socks5:// 或 socks5h://")
        return text
    if kind == SELECT:
        v = str(value).strip()
        allowed = [k for k, _ in spec.options]
        if v not in allowed:
            raise ValueError(f"{spec.label}（{spec.key}）只能是 {' / '.join(allowed)}")
        return v
    if kind == LIST:
        if isinstance(value, str):
            items: Iterable[Any] = _SPLIT.split(value)
        elif isinstance(value, (list, tuple)):
            items = value
        else:
            raise ValueError(f"{spec.label} 需要是数组")
        return [str(x).strip() for x in items if str(x).strip()]
    if kind == MAP:
        if spec.key == "strategy_rules":
            return rules_mod.normalize_config(value)
        if not isinstance(value, dict):
            raise ValueError(f"{spec.label} 需要是 JSON 对象")
        out = {str(k): v for k, v in value.items()}
        if spec.key == "upstream_strategy":
            # 每个平台的策略组合："目标:策略:幅度"（旧值按坏值拒绝，不悄悄改成别的）
            for name, combo in out.items():
                if isinstance(combo, str):
                    combo = LEGACY_STRATEGY.get(combo.strip().lower(), combo)
                try:
                    out[name] = ":".join(rules_mod.parse_combo(combo))
                except (TypeError, ValueError) as e:
                    raise ValueError(f"{spec.label} 的 {name} 取值不合法：{e}") from None
        elif spec.options:                   # 值只能是这几个
            allowed = [k for k, _ in spec.options]
            bad = sorted({str(v) for v in out.values() if str(v) not in allowed})
            if bad:
                raise ValueError(f"{spec.label} 的取值只能是 {' / '.join(allowed)}，"
                                 f"这几项不认识: {', '.join(bad)}")
        return out
    raise ValueError(f"{spec.label} 类型未知: {kind}")


def _num(x: float) -> str:
    return str(int(x)) if float(x).is_integer() else str(x)


def validate_patch(patch: Optional[dict], base: Optional[dict] = None) -> PatchResult:
    """校验并规范化一次配置写入。

    · 非白名单键 -> rejected（不报错，前端可能传了只读字段）
    · 类型/范围错误 -> errors（调用方应把它原样返回给用户）
    · api_key 带 **** 说明前端回传的是掩码 -> 忽略
    """
    applied: Dict[str, Any] = {}
    rejected: List[str] = []
    errors: List[str] = []

    for key, value in (patch or {}).items():
        spec = BY_KEY.get(key)
        if spec is None or not spec.editable:
            rejected.append(key)
            continue
        if spec.secret and isinstance(value, str) and "****" in value:
            continue
        try:
            applied[key] = _coerce(spec, value)
        except (TypeError, ValueError) as e:
            errors.append(str(e) or f"{key} 取值非法")

    merged = dict(base or {})
    merged.update(applied)
    lo = merged.get("min_price_pct_of_official")
    hi = merged.get("max_pct_off")
    minexpensive = merged.get("min_pct_off")
    if isinstance(lo, (int, float)) and isinstance(hi, (int, float)):
        if float(hi) < 50.0:
            errors.append("最高折扣 max_pct_off 不能低于 50%")
        if 100.0 - float(hi) < float(lo):
            errors.append("绝对底价 min_price_pct_of_official 与最高折扣 max_pct_off 冲突")
    if isinstance(minexpensive, (int, float)) and isinstance(hi, (int, float)):
        if float(minexpensive) > float(hi):
            errors.append("最低折扣 min_pct_off 不能高于最高折扣 max_pct_off")
    return PatchResult(applied=applied, rejected=rejected, errors=errors)


# ---------------------------------------------------------------------------
# 前端 schema
# ---------------------------------------------------------------------------
def schema() -> dict:
    groups = []
    for gid in GROUP_ORDER:
        title, desc = GROUPS[gid]
        groups.append({"id": gid, "title": title, "desc": desc})
    fields = []
    for s in SPECS:
        if not s.editable or s.hidden:
            continue
        fields.append({
            "key": s.key,
            "group": s.group,
            "kind": s.kind,
            "label": s.label,
            "hint": s.hint,
            "default": s.default,
            "min": s.minimum,
            "max": s.maximum,
            "step": s.step,
            "suffix": s.suffix,
            "options": [{"value": k, "label": v} for k, v in s.options],
            "secret": s.secret,
        })
    return {"groups": groups, "fields": fields}
