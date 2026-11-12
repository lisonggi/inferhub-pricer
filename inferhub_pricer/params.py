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
GROUP_ORDER = ("connection", "compete", "bounds", "runtime", "scope")
GROUPS = {
    "connection": ("连接与模式", "API Key、接口地址、演练/实盘"),
    "compete": ("竞争规则", "怎么跟价、怎么让价、怎么保持第一"),
    "bounds": ("价格边界", "防亏本 / 防恶意砸价 / 你自己的阈值"),
    "runtime": ("运行", "轮询、限速、防抖、通知"),
    "scope": ("目标范围", "管哪些模型 / 单模型覆盖参数"),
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
    # ---------------- 连接与模式 ----------------
    Spec("api_key", "", STR, "connection", "API Key", "config 类型密钥：能读价、能改价，但不能花钱/提现",
         editable=True, secret=True),
    Spec("base_url", "https://inferhub.dev/api", STR, "connection", "管理 API 地址",
         "官方管理 API 基址；推理域名以外只用来读公开目录", editable=True),
    Spec("dry_run", True, BOOL, "connection", "演练模式（默认）",
         "开启时只计算不下发；关掉才会真的改价"),
    Spec("auto_run", False, BOOL, "connection", "自动轮询", "按 interval_seconds 自动跑"),
    Spec("interval_seconds", 300, INT, "connection", "轮询间隔", "改价约 30 秒生效，太频繁没意义还吃限速",
         minimum=60, maximum=86400, step=30, suffix="秒"),

    # ---------------- 竞争规则 ----------------
    Spec("supply_metric", "floor", SELECT, "compete", "「数量」口径",
         "floor = 最低价那一档上有多少家对手在卖（对手供给，推荐）",
         options=_opt(("floor", "最低价档的对手供给（推荐）"),
                      ("total", "该模型总供给"),
                      ("tier", "最低价的档位数"),
                      ("both", "前两者都超标才让价"))),
    Spec("match_floor_units_max", 3, INT, "compete", "跟价阈值（对手供给 ≤ N）",
         "最低价那一档上的对手家数 ≤N → 跟他同价（他会先卖完）；>N → 让一格抢单",
         minimum=0, maximum=1000000, step=1),
    Spec("match_supply_max", 2, INT, "compete", "跟价阈值（总供给 ≤ N）",
         "仅 total / both 口径生效", minimum=0, maximum=1000000, step=1),
    Spec("match_depth_max", 1, INT, "compete", "跟价阈值（档位 ≤ N）",
         "仅 tier 口径生效", minimum=0, maximum=1000, step=1),
    Spec("undercut_pct", 0.1, FLOAT, "compete", "让价幅度",
         "抢单时比最低价再便宜百分之几。默认 0.1 = 只让最小一格（0.1pp），够抢单又最赚钱",
         minimum=0.1, maximum=50, step=0.1, suffix="%"),
    Spec("min_undercut_pct", 0.1, FLOAT, "compete", "最小让价",
         "让价的硬下限，防止 0.1pp 取整把让价吃掉。默认 0.1 = 一格",
         minimum=0.0, maximum=10, step=0.1, suffix="%"),
    Spec("keep_cheapest_edge_pct", 0.0, FLOAT, "compete", "保持第一额外让的缝",
         "我已是最便宜时，除了必须避开同价带之外，还额外便宜百分之几。默认 0 = 完全不让，"
         "贴着同价带的上沿定价（利润最大化）",
         minimum=0.0, maximum=20, step=0.1, suffix="%"),
    Spec("tie_band_pct", 0.5, FLOAT, "compete", "同价位容差",
         "价差小于该值视为同一价位（永远不会小于 1.5 个 0.1pp 格）",
         minimum=0.0, maximum=10, step=0.1, suffix="%"),
    Spec("deadband_pct", 0.3, FLOAT, "compete", "防抖死区",
         "目标价与现价差小于该值就不动，避免来回改价", minimum=0.0, maximum=10, step=0.1, suffix="%"),
    Spec("max_step_pp", 5.0, FLOAT, "compete", "单轮最大调整",
         "单轮最多调多少个百分点 pctOff，防止一次跳太狠", minimum=0.1, maximum=50, step=0.1, suffix="pp"),

    # ---------------- 价格边界 ----------------
    Spec("max_pct_off", 99.0, FLOAT, "bounds", "★ 折扣上限（阈值）",
         "最多愿意打多少折扣。97 = 不低于官方价 3%。这是你的护城河",
         minimum=50, maximum=99.9, step=0.1, suffix="%"),
    Spec("min_price_pct_of_official", 0.1, FLOAT, "bounds", "绝对底价（占官方价）",
         "任何情况下挂单价不低于官方价的百分之几", minimum=0.0, maximum=100, step=0.1, suffix="%"),
    Spec("min_price_abs", {}, MAP, "bounds", "单模型绝对底价（$/Mtok input）",
         '按模型写死价格下限，例如 {"cbcn/glm-5.3": 0.01}；"*" 表示所有模型的默认值'),
    Spec("suspicious_price_pct_of_official", 0.05, FLOAT, "bounds", "恶意线（占官方价）",
         "竞品低于官方价百分之几 → 判定恶意砸价，只报警不跟（0 = 关闭）",
         minimum=0.0, maximum=100, step=0.05, suffix="%"),
    Spec("dump_outlier_ratio", 4.0, FLOAT, "bounds", "离群倍数",
         "最低价比次低便宜这么多倍以上 → 疑似僵尸挂单，不跟（0 = 关闭）",
         minimum=0.0, maximum=1000, step=0.5, suffix="×"),
    Spec("min_pct_off", 50.0, FLOAT, "bounds", "最贵上限（平台固定 50）",
         "平台强制 ask ≤ 官方价 50%，一般不用改", minimum=50, maximum=99.9, step=0.1, suffix="%"),
    Spec("no_competitor_pct_off", None, FLOAT_OPT, "bounds", "无竞品时的 pctOff",
         "没人卖的时候用哪个折扣；留空 = 保持现价不动（平台的默认折扣是 100，等于白送）",
         minimum=50, maximum=99.9, step=0.1, suffix="%"),
    Spec("low_quota_pct", 15.0, FLOAT, "bounds", "额度不足线",
         "我方该 upstream 剩余额度低于该值 → 禁止让价，只许涨价", minimum=0, maximum=100, step=1, suffix="%"),

    # ---------------- 运行 ----------------
    Spec("cooldown_seconds_per_model", 180, INT, "runtime", "单模型冷却",
         "同一模型两次改价的最小间隔", minimum=0, maximum=86400, step=30, suffix="秒"),
    Spec("max_writes_per_cycle", 6, INT, "runtime", "单轮最多改价",
         "保护限速桶，多出来的顺延到下一轮", minimum=0, maximum=500, step=1, suffix="个"),
    Spec("max_requests_per_minute", 25, INT, "runtime", "请求限速",
         "平台硬上限 30 次/分钟（与 MCP 共享），留点余量", minimum=5, maximum=30, step=1, suffix="次/分"),
    Spec("price_basis", "input", SELECT, "runtime", "决策依据价格",
         "平台 pctOff 同时决定 in/out，这里选按哪个价比较",
         options=_opt(("input", "input（推荐）"), ("output", "output"), ("blended", "blended 0.8×in + 0.2×out"))),
    Spec("manage_unlisted", False, BOOL, "runtime", "也为未上架模型预设价格",
         "默认只改我已在卖的模型"),
    Spec("skip_when_no_capacity", True, BOOL, "runtime", "无可路由账号时跳过该 upstream",
         "没货可卖时改价没有意义"),
    Spec("verify_writes", True, BOOL, "runtime", "改价后回读校验",
         "每个写过的 upstream 多 1 次请求，确认平台真的收下了新价"),
    Spec("transport", "auto", SELECT, "runtime", "网络传输方式",
         "auto = 先 urllib，遇到 TLS 握手/证书错误自动回退到系统 curl",
         options=_opt(("auto", "auto（推荐）"), ("urllib", "只用 urllib"), ("curl", "只用 curl"))),
    Spec("insecure_tls", False, BOOL, "runtime", "跳过 HTTPS 证书校验",
         "仅在确认被中间人代理拦截、且信任该链路时开启"),
    Spec("webhook_url", "", STR, "runtime", "告警 Webhook",
         "疑似恶意砸价时推送一条消息（Discord/飞书/Slack 均可）"),

    # ---------------- 目标范围 ----------------
    Spec("only_models", [], LIST, "scope", "只管理这些模型",
         "留空 = 全部已启用模型。支持通配符，例如 cc/*"),
    Spec("exclude_models", [], LIST, "scope", "排除这些模型", "通配符，优先级高于白名单"),
    Spec("upstreams", [], LIST, "scope", "upstream 白名单",
         "留空 = 自动从 /publisher/pool 探测我有账号的 upstream（推荐）"),
    Spec("model_overrides", {}, MAP, "scope", "单模型参数覆盖",
         '例如 {"cbcn/glm-5.3": {"max_pct_off": 97, "min_price_abs": 0.01}}'),

    # ---------------- 仅文件配置（不给 UI 改） ----------------
    Spec("log_file", "pricing.log.jsonl", STR, "runtime", "日志文件", editable=False),
    Spec("state_file", "state.json", STR, "runtime", "状态文件", editable=False),
)

BY_KEY: Dict[str, Spec] = {s.key: s for s in SPECS}


def defaults() -> Dict[str, Any]:
    """完整默认值（深拷贝，调用方可以随便改）。"""
    return {s.key: copy.deepcopy(s.default) for s in SPECS}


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
