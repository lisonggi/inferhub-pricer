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
    运维：api_key、限速、冷却、单模型覆盖

所以别再往里加"要不要让价 / 让多少 / 同价容差 / 防抖死区 / 观察窗口"这类东西 ——
那些是策略，策略写死在 `control.decide()` 里，用测试守住。
"""
from __future__ import annotations

import copy
import fnmatch
import re
from dataclasses import dataclass
from typing import Any, Dict, Iterable, List, Optional, Tuple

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
    "advanced": ("高级", "密钥、限速、冷却、模型白名单；不确定就别动"),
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
    # 卖法（档位）：这是"我想卖多快"的唯一旋钮 —— 一句话，五个档
    Spec("strategy", "steady", SELECT, "core", "卖法（档位，全局默认）",
         "决定我的挂价相对市场主力价落在哪一格。价由档位说话，别再靠自动涨价去猜市场。"
         "⚠ 不领跌：市场最低价就在我这个价上时，任何档位都不会再往下让"
         "（想更便宜，得等对手先动）。"
         "多平台时可以在下面「每个平台各自的卖法」里按平台覆盖，这里管的是没单独设过的平台",
         options=_opt(("shy", "惜售 —— 落到比主力贵的第一个真实价位，宁可不出单也不贱卖"),
                      ("steady", "稳价 —— 与主力并列，一定能卖但不抢量"),
                      ("fast", "抢单 —— 市场已经更便宜时，落到比主力便宜的第一个真实价位"),
                      ("push", "压价 —— 市场已经更便宜时，落到比主力便宜的第二个真实价位"),
                      ("clear", "清仓 —— 市场已经更便宜时，压过全场最低的真实价位一格"))),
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
         "最低价低于官方价的这个比例 -> 判定恶意砸价/僵尸挂单，只报警不跟（0 = 关闭）",
         minimum=0.0, maximum=100.0, step=0.1, suffix="%"),
    # AI 决策：开着的时候由大模型给每个模型定目标折扣；它不给就按上面的卖法档位跑
    Spec("ai_enabled", False, BOOL, "core", "AI 决策",
         "开着 = 由下面配的大模型按你的一句话目标给每个模型定目标折扣；"
         "大模型超时 / 报错 / 给不出合法价时，自动回落到卖法档位（不会停卖）。"
         "护栏全部照旧：折扣范围、绝对底价、不领跌、熔断、冷却、手动锁"),
    Spec("ai_prompt", "尽可能最大化收益的同时保证销量", STR, "core", "AI 目标（一句话）",
         "写给大模型的一句话，例如「尽可能最大化收益的同时保证销量」"
         "或「保住利润，没成交的模型才让价」"),
    Spec("ai_model", "deepseek-chat", STR, "advanced", "AI 模型",
         "接口上的模型名（DeepSeek: deepseek-chat；SiliconFlow: deepseek-ai/DeepSeek-V3；"
         "OpenAI: gpt-4o-mini；本机 vLLM 也行）"),
    Spec("ai_base_url", "https://api.deepseek.com/v1", STR, "advanced", "AI 接口地址",
         "任意 OpenAI 兼容的 /v1 基址；填到 /chat/completions 也认"),
    Spec("ai_api_key", "", STR, "advanced", "AI API Key",
         "给大模型用的 key（和平台 key 无关，独立计费）", secret=True),
    Spec("ai_thinking", "default", SELECT, "advanced", "AI 思考等级",
         "思考型模型（返回 reasoning_content 的那些）会先想再答，想得越多越慢越贵。"
         "关闭 = 发 thinking.type=disabled（实测最省）；低/中/高 = reasoning_effort。"
         "接口不认这些字段时自动退回默认重试一次",
         options=_opt(("default", "默认（不干预）"), ("off", "关闭（最快最省）"),
                      ("low", "低"), ("medium", "中"), ("high", "高"))),

    # ================= 高级：连接与运维 =================
    Spec("api_key", "", STR, "advanced", "API Key",
         "config 类型密钥：能读价、能改价，但不能花钱/提现", secret=True),
    Spec("api_keys", [], LIST, "advanced", "更多 API Key",
         "一行一个（或逗号分隔）config 类型密钥：多个平台账号一起管 —— "
         "价格同一条决策、同时下发，行情/撮合簿只读一次。留空 = 只有上面那一把",
         secret=True),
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
    Spec("upstream_strategy", {}, MAP, "advanced", "★ 每个平台各自的卖法",
         '按平台（upstream）分别设卖法，例如 {"codebuddy-cn": "steady", "opencode-go": "fast"}。'
         '留空 = 所有平台都用上面那个「卖法」。'
         '每个平台只认自己的档位：改一个平台不会动另一个平台的价',
         options=_opt(("shy", "惜售"), ("steady", "稳价"), ("fast", "抢单"),
                      ("push", "压价"), ("clear", "清仓"))),
    Spec("cooldown_seconds_per_model", 180, INT, "advanced", "单模型冷却",
         "同一模型两次改价的最小间隔。0 = 不冷却（每轮都可以改）。"
         "平台本身没有每模型改价冷却（PUT 只校验 0.1 步进和 50~99.9 区间）；"
         "撮合簿 40~60 秒的滞后由「把我最近写过的价一起从簿里扣掉」处理，不用靠等",
         minimum=0, maximum=86400, step=30, suffix="秒"),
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


def resolve(cfg: Optional[dict], model_key: Optional[str] = None,
            override: Optional[dict] = None) -> Dict[str, Any]:
    """合并配置，并把「单模型折扣范围」解析成本模型实际生效的 min/max。

    查找顺序：精确模型名 -> 通配符（按声明顺序）-> 全局值。
    """
    p = defaults()
    for k, v in (cfg or {}).items():
        if k in BY_KEY and v is not None:
            p[k] = copy.deepcopy(v)
    for k, v in (override or {}).items():
        if k in BY_KEY and v is not None:
            p[k] = copy.deepcopy(v)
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


def upstream_strategy(cfg: Optional[dict], slug: str) -> Optional[str]:
    """这个平台单独设的卖法；没单独设 = None（用全局那个）。

    多平台是常态（一个平台 156 个号、另一个 1 个号），它们的竞争格局和数量完全不同，
    同一个档位对两边未必都合适，所以档位可以按平台各设各的。
    """
    table = (cfg or {}).get("upstream_strategy")
    if not isinstance(table, dict) or not slug:
        return None
    value = table.get(slug)
    if not isinstance(value, str) or not value.strip():
        return None
    return value.strip().lower()


def strategy_by_upstream(cfg: Optional[dict], slugs: Iterable[str],
                         default: str) -> Dict[str, str]:
    """每个平台当前实际生效的卖法（没单独设的用 `default`）。"""
    return {slug: (upstream_strategy(cfg, slug) or default) for slug in slugs}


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
        return str(value).strip()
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
        if not isinstance(value, dict):
            raise ValueError(f"{spec.label} 需要是 JSON 对象")
        out = {str(k): v for k, v in value.items()}
        if spec.options:                     # 值只能是这几个（例如每个平台的卖法）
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
            if spec.secret and spec.kind == LIST:
                # 前端回传的是**掩码列表**：把掩码项丢掉，只收真 key。
                # 整份都是掩码 = 原样回传（参数页保存整份配置），忽略这个键，
                # 绝不能把已有的 key 清空；真要清空就传空列表/空字符串。
                items = _coerce(spec, value)
                real = [x for x in items if "****" not in str(x)]
                if items and not real:
                    continue
                value = real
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
