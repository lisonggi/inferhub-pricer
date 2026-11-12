# -*- coding: utf-8 -*-
"""参数：唯一真源。

一张 SPECS 表同时产出三样东西，避免"默认值 / 校验 / 前端表单"三处各写一份：

    defaults()        引擎用的完整默认值
    validate_patch()  Web / CLI 写回配置时的类型与范围校验
    schema()          前端参数面板的渲染描述

新增一个参数 = 在 SPECS 里加一行。别的地方不需要改。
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
FLOAT_OPT = "float?"      # 可空的浮点（None = 用平台默认）
BOOL = "bool"
STR = "str"
SELECT = "select"
LIST = "list"             # 字符串数组
MAP = "map"               # 字符串 -> 任意值

# 分组（前端据此分 Tab）
GROUP_ORDER = ("core", "advanced")
GROUPS = {
    "core": ("核心", "只改这几个就够：什么时候让价、让多少、最多便宜到哪"),
    "advanced": ("高级", "边界保护、限速、范围白名单；不确定就别动"),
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


def _opt(*pairs: Tuple[str, str]) -> Tuple[Tuple[str, str], ...]:
    return tuple(pairs)


SPECS: Tuple[Spec, ...] = (
    # ---------------- 核心（就这 6 个）----------------
    Spec("dry_run", True, BOOL, "core", "演练模式（默认）",
         "开启时只算不下发；关掉才会真的改价"),
    Spec("auto_run", False, BOOL, "core", "自动运行", "按轮询间隔自动跑，不用手点"),
    Spec("interval_seconds", 300, INT, "core", "轮询间隔",
         "改价约 30 秒生效，太频繁没意义还吃限速", minimum=60, maximum=86400, step=30, suffix="秒"),
    Spec("rival_over_pct", 50.0, FLOAT, "core", "★ 对手比我多多少 % 才让价",
         "对手供给 ÷ 我的有效供给 > 1 + 该值 才让价，否则跟对手同价。"
         "例：对手 50 家 / 我 50 家 → 比值 1.0 → 同价；我 40 家 → 1.25 → 同价；"
         "对手 100 家 / 我 40 家 → 2.5 → 让价。填 0 表示只要对手比我多就让价",
         minimum=0, maximum=1000, step=10, suffix="%"),
    Spec("undercut_pct", 0.1, FLOAT, "core", "让价幅度",
         "该让价时，比对手最低价再便宜百分之几。默认 0.1 = 只让最小一格（利润最大化）",
         minimum=0.1, maximum=50, step=0.1, suffix="%"),
    Spec("max_pct_off", 98.0, FLOAT, "core", "★ 折扣上限（护城河）",
         "最多愿意打多少折扣。98 = 不低于官方价 2%。让到这里就不再往下让",
         minimum=50, maximum=99.9, step=0.1, suffix="%"),

    # ---------------- 高级 ----------------
    Spec("api_key", "", STR, "advanced", "API Key",
         "config 类型密钥：能读价、能改价，但不能花钱/提现", secret=True),
    Spec("base_url", "https://inferhub.dev/api", STR, "advanced", "管理 API 地址",
         "官方管理 API 基址；推理域名以外只用来读公开目录"),
    Spec("only_models", [], LIST, "advanced", "只管理这些模型",
         "留空 = 全部已启用模型。支持通配符，例如 cbcn/*"),
    Spec("exclude_models", [], LIST, "advanced", "排除这些模型", "通配符，优先级高于白名单"),
    Spec("min_pct_off", 50.0, FLOAT, "advanced", "最贵上限（平台固定 50）",
         "平台强制 ask ≤ 官方价 50%，一般不用改", minimum=50, maximum=99.9, step=0.1, suffix="%"),
    Spec("min_price_pct_of_official", 0.1, FLOAT, "advanced", "绝对底价（占官方价）",
         "任何情况下挂单价不低于官方价的百分之几", minimum=0.0, maximum=100, step=0.1, suffix="%"),
    Spec("min_price_abs", {}, MAP, "advanced", "单模型绝对底价（$/Mtok input）",
         '按模型写死价格下限，例如 {"cbcn/glm-5.3": 0.01}；"*" 表示所有模型的默认值'),
    Spec("suspicious_price_pct_of_official", 0.05, FLOAT, "advanced", "恶意砸价线（占官方价）",
         "对手低于官方价百分之几 → 判定恶意砸价，只报警不跟（0 = 关闭）",
         minimum=0.0, maximum=100, step=0.05, suffix="%"),
    Spec("dump_outlier_ratio", 4.0, FLOAT, "advanced", "离群倍数",
         "最低价比次低便宜这么多倍以上 → 疑似僵尸挂单，不跟（0 = 关闭）",
         minimum=0.0, maximum=1000, step=0.5, suffix="×"),
    Spec("no_competitor_pct_off", None, FLOAT_OPT, "advanced", "无竞品时的 pctOff",
         "没人卖时用哪个折扣；留空 = 保持现价不动（平台默认折扣是 100，等于白送）",
         minimum=50, maximum=99.9, step=0.1, suffix="%"),
    Spec("low_quota_pct", 15.0, FLOAT, "advanced", "额度不足线",
         "我方 upstream 剩余额度低于该值 → 禁止让价，只许涨价", minimum=0, maximum=100, step=1,
         suffix="%"),
    Spec("tie_band_pct", 0.5, FLOAT, "advanced", "同价位容差",
         "价差小于该值视为同一价位（永远不会小于 1.5 个 0.1pp 格）",
         minimum=0.0, maximum=10, step=0.1, suffix="%"),
    Spec("deadband_pct", 0.3, FLOAT, "advanced", "防抖死区",
         "目标价与现价差小于该值就不动，避免来回改价", minimum=0.0, maximum=10, step=0.1, suffix="%"),
    Spec("max_step_pp", 5.0, FLOAT, "advanced", "单轮最大调整",
         "单轮最多调多少个百分点 pctOff，防止一次跳太狠", minimum=0.1, maximum=50, step=0.1,
         suffix="pp"),
    Spec("cooldown_seconds_per_model", 180, INT, "advanced", "单模型冷却",
         "同一模型两次改价的最小间隔", minimum=0, maximum=86400, step=30, suffix="秒"),
    Spec("max_writes_per_cycle", 6, INT, "advanced", "单轮最多改价",
         "保护限速桶，多出来的顺延到下一轮", minimum=0, maximum=500, step=1, suffix="个"),
    Spec("max_requests_per_minute", 25, INT, "advanced", "请求限速",
         "平台硬上限 30 次/分钟（与 MCP 共享），留点余量", minimum=5, maximum=30, step=1,
         suffix="次/分"),
    Spec("supply_sweep_per_round", 8, INT, "advanced", "每轮巡场账号数",
         "每轮抽查几个账号，看它们在每个模型上到底有没有成交（=额度能不能用在该模型上）。"
         "0 = 关闭巡场（退回按落单账号数估算）", minimum=0, maximum=40, step=1, suffix="个"),
    Spec("price_basis", "input", SELECT, "advanced", "决策依据价格",
         "平台 pctOff 同时决定 in/out，这里选按哪个价比较",
         options=_opt(("input", "input（推荐）"), ("output", "output"),
                      ("blended", "blended 0.8×in + 0.2×out"))),
    Spec("manage_unlisted", False, BOOL, "advanced", "也为未上架模型预设价格",
         "默认只改我已在卖的模型"),
    Spec("skip_when_no_capacity", True, BOOL, "advanced", "没有可路由账号时跳过该 upstream",
         "没货可卖时改价没有意义"),
    Spec("verify_writes", True, BOOL, "advanced", "改价后回读校验",
         "每个写过的 upstream 多 1 次请求，确认平台真的收下了新价"),
    Spec("transport", "auto", SELECT, "advanced", "网络传输方式",
         "auto = 先 urllib，遇到 TLS 握手/证书错误自动回退到系统 curl",
         options=_opt(("auto", "auto（推荐）"), ("urllib", "只用 urllib"), ("curl", "只用 curl"))),
    Spec("insecure_tls", False, BOOL, "advanced", "跳过 HTTPS 证书校验",
         "仅在确认被中间人代理拦截、且信任该链路时开启"),
    Spec("webhook_url", "", STR, "advanced", "告警 Webhook",
         "疑似恶意砸价时推送一条消息（Discord/飞书/Slack 均可）"),
    Spec("upstreams", [], LIST, "advanced", "upstream 白名单",
         "留空 = 自动从 /publisher/pool 探测我有账号的 upstream（推荐）"),
    Spec("model_overrides", {}, MAP, "advanced", "单模型参数覆盖",
         '例如 {"cbcn/glm-5.3": {"max_pct_off": 97, "min_price_abs": 0.01}}'),

    # ---------------- 仅文件配置（不给 UI 改） ----------------
    Spec("log_file", "pricing.log.jsonl", STR, "advanced", "日志文件", editable=False),
    Spec("state_file", "state.json", STR, "advanced", "状态文件", editable=False),
)

BY_KEY: Dict[str, Spec] = {s.key: s for s in SPECS}


def defaults() -> Dict[str, Any]:
    """完整默认值（深拷贝，调用方可以随便改）。"""
    return {s.key: copy.deepcopy(s.default) for s in SPECS}


def fill_defaults(cfg: dict) -> dict:
    """补上缺失的参数（老配置文件里没有新加的键时用默认值，避免"引擎读到 None = 关闭"）。"""
    for s in SPECS:
        if s.editable and s.key not in cfg:
            cfg[s.key] = copy.deepcopy(s.default)
    return cfg


# 只读约定：需要改动请先 defaults() 或 resolve()
DEFAULTS: Dict[str, Any] = defaults()


# ---------------------------------------------------------------------------
# 解析：默认值 -> config -> 单模型覆盖
# ---------------------------------------------------------------------------
def resolve(cfg: Optional[dict], model_key: Optional[str] = None,
            override: Optional[dict] = None) -> Dict[str, Any]:
    """合并三层配置，并把 min_price_abs 解析成"这一个模型"的绝对底价数字。"""
    p = defaults()
    for k, v in (cfg or {}).items():
        if k in BY_KEY and v is not None:
            p[k] = copy.deepcopy(v)
    table = _abs_table(p.get("min_price_abs"))      # 先固化全局表，再叠加单模型覆盖
    if override:
        for k, v in override.items():
            if k in BY_KEY and v is not None:
                p[k] = copy.deepcopy(v)
        table.update(_abs_table(override.get("min_price_abs")))
    key = model_key or ""
    p["min_price_abs"] = float(table.get(key, table.get("*", 0.0)) or 0.0)
    return p


def _abs_table(raw: Any) -> Dict[str, float]:
    """min_price_abs 支持三种写法：{"模型": 价, "*": 价} / 单个数字 / 空。"""
    out: Dict[str, float] = {}
    if isinstance(raw, dict):
        for k, v in raw.items():
            try:
                out[str(k)] = float(v)
            except (TypeError, ValueError):
                continue
    elif isinstance(raw, (int, float)) and not isinstance(raw, bool):
        out["*"] = float(raw)
    return out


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
        n = int(float(value))
    elif kind == FLOAT:
        n = float(value)
    elif kind == FLOAT_OPT:
        if value in (None, ""):
            return None
        n = float(value)
    if kind in (INT, FLOAT, FLOAT_OPT):
        if n is not None:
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
        return {str(k): v for k, v in value.items()}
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
            continue                      # 掩码原样回来，不算修改
        try:
            applied[key] = _coerce(spec, value)
        except (TypeError, ValueError) as e:
            errors.append(str(e) or f"{key} 取值非法")

    merged = dict(base or {})
    merged.update(applied)
    lo, hi = merged.get("min_pct_off"), merged.get("max_pct_off")
    if isinstance(lo, (int, float)) and isinstance(hi, (int, float)) and lo > hi:
        errors.append("min_pct_off 不能大于 max_pct_off")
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
        if not s.editable:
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
