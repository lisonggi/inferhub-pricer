# -*- coding: utf-8 -*-
"""AI 决策：让用户配的大模型按他的一句话目标，决定每个模型挂多少钱。

和整个项目一样的规矩：

· **大模型只决定「锚点」**（这个模型该挂到多少折扣）。之后所有护栏照旧 ——
  折扣范围、绝对底价、不领跌、熔断、冷却、手动锁全在 `control.decide()` 里。
  所以模型给出任何离谱的数，最多被夹回合法区间，不会把价格打到地板上。
· **失效即回落**：超时 / 报错 / 返回的不是 JSON / 数字不是数 —— 一律丢弃，
  引擎按卖法档位照常跑。模型抽风不能让店铺停卖。
· **不卡定价**：实时模式一拍 3 秒，所以默认在后台线程里问；问到之前继续用上一次的
  答案，超过 `TTL_SECONDS` 就回落到系统决策。整轮模式（60 秒一轮）才同步等它。
· **只在需要时问**：同一份行情最多 `REFRESH_SECONDS` 问一次，失败后退避
  `BACKOFF_SECONDS` —— 参数面板里没有这些旋钮，因为它们是实现细节，不是用户的钱。
"""
from __future__ import annotations

import json
import math
import re
import socket
import threading
import time
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple

from .log import Log
from .transport import http_request

DEFAULT_MODEL = "deepseek-chat"
DEFAULT_BASE_URL = "https://api.deepseek.com/v1"

REFRESH_SECONDS = 120        # 同一份行情最多这么久问一次大模型
TTL_SECONDS = 900            # 一条 AI 目标最多采信这么久（之后由档位接管）
DEGRADE_SECONDS = 600        # 这么久没有新目标 = 认定 AI 失效（状态里标红；价格仍用最后的目标到 TTL）
BACKOFF_SECONDS = 180        # 问失败之后这么久不再问（避免每拍都打一个挂掉的接口）
TIMEOUT_SECONDS = 120        # 单次请求超时（思考型模型很慢：8 个模型一批实测常要 60~90 秒）
BATCH_SIZE = 8               # 一次问几个模型：太多会被输出长度/超时截断（思考也算长度）
MIN_REQUEST_SECONDS = 30     # 剩余预算不足这个数就不再开新的一批（开了也只会超时）
WAIT_BUDGET_SECONDS = 150    # 整轮模式（同步等）最多耗这么久，剩下的模型下次再说
BG_BUDGET_SECONDS = 300      # 实时模式（后台线程）可以问久一点，但也要收手
STUCK_SECONDS = 600          # 后台那一轮卡了这么久 = 当作死了，重开一轮（否则永远不再问）
MAX_TOKENS = 4096            # 单次输出预算（思考型模型的思考也算在里面）
MAX_WHY = 40                 # 理由只留一句话，表格里放得下


# ---------------------------------------------------------------------------
# 配置
# ---------------------------------------------------------------------------
def ready(cfg: dict) -> Tuple[bool, str]:
    """配置齐不齐（不看开关）：(齐不齐, 缺什么)。"""
    cfg = cfg or {}
    if not str(cfg.get("ai_api_key") or "").strip():
        return False, "还没填 AI 的 API Key"
    if not str(cfg.get("ai_model") or "").strip():
        return False, "还没填 AI 模型名"
    if not str(cfg.get("ai_base_url") or "").strip():
        return False, "还没填 AI 接口地址"
    return True, ""


def configured(cfg: dict) -> Tuple[bool, str]:
    """能不能用 AI 决策：(能不能, 为什么不能)。先看开关，再看配置齐不齐。"""
    if not (cfg or {}).get("ai_enabled"):
        return False, "AI 决策没开"
    return ready(cfg)


def objective(cfg: dict) -> str:
    """用户的一句话目标（空的时候给个保守的默认）。"""
    text = str((cfg or {}).get("ai_prompt") or "").strip()
    return text or "尽可能最大化收益的同时保证销量"


def endpoint(cfg: dict) -> str:
    base = str((cfg or {}).get("ai_base_url") or DEFAULT_BASE_URL).strip().rstrip("/")
    if base.endswith("/chat/completions"):
        return base
    return base + "/chat/completions"


# ---------------------------------------------------------------------------
# 提示词
# ---------------------------------------------------------------------------
SYSTEM_PROMPT = """只输出一个 JSON 对象：不要解释、不要复述数据、不要逐项分析、不要写思考过程。

价格旋钮：pctOff（0~100，**越大越便宜**，0.1 一格）。给每个模型一个目标折扣。

每行数据的含义：
我的 价格(挂了多久·我在这一档有几个号) | 比我便宜 的家数（后面标 压住 / 零星）
| 对手 总家数 | 簿 "折扣×家数"（便宜在前，已扣掉我） | 主力(系统估，**可能不准**，以簿为准)
| 30分钟成交 N笔(每100个号M笔)≈X单/h | 我的实测（每个价位的小时成交，★ = 我最好的一档）
| 区间 | 卖法

先判断我在不在**市场销量的第一梯队**（用户的口径）。平台的订单先给最便宜的价：
1. 我的实测里 ★ 那一档 = 我在这个模型上卖出过的最高速率，也就是第一梯队的样子。
2. 当前速率（X单/h）达到 ★ 的一半以上 → 我还在第一梯队 → 保价；量好就往更贵的真实档位抬。
3. 当前速率明显低于 ★，而且"比我便宜"标着 **压住** → 我不在第一梯队：
   **跟到簿里最便宜的那个真实档位**（他们比我先动了，不算领跌；可突破"一次 3 个百分点"）。
   标 **零星** 的不跟：一两家吃不下需求，跟着他们让价只是白丢利润。
4. 已经没人比我便宜、成交也是 0 → 市场本来就没人买：别降价（降价不会带来单）。

硬约束（不能违反）：
- 必须落在 [lo, hi] 内。
- 一次最多挪 3 个百分点；只有"要跟到对手最便宜的档"时不受这条限制。
- 不要主动当全场最低（不领跌）：市场最低价已经是我时，再降会被系统拒绝。

输出格式（就这一个形状，不要别的字段）：
{"decisions":[{"model":"<模型>","pctOff":<数字>,"why":"<≤10字，带数字依据>"}]}
数据里每个模型给一条。示例：{"decisions":[{"model":"cbcn/x","pctOff":82.8,"why":"62家压住无单"}]}
**键名必须就是 model / pctOff / why（英文），不要中文键名、不要直接给数组。**"""


def _row_line(c: dict) -> str:
    def pct(v):
        return "—" if v is None else f"{float(v):.1f}"

    sales = c.get("sales")
    last = c.get("lastSaleAgo")
    tail = f"{sales}笔" if sales is not None else "—"
    if last is not None:
        tail += f"/{int(last)}秒前"
    rate = c.get("per100")
    tail += f"(每100个号{rate if rate is not None else '—'}笔)"
    per_hour = c.get("perHour")
    if per_hour is not None:
        tail += f"≈{per_hour:g}单/h"
    age = c.get("myAge")
    mine = pct(c.get("my"))
    extra = []
    if age:
        extra.append(f"挂{int(age)}秒")
    if c.get("mine"):
        extra.append(f"{int(c['mine'])}个号")
    if extra:
        mine += "(" + "·".join(extra) + ")"
    return (f"{c.get('model')} | 我的 {mine} | "
            f"比我便宜 {c.get('below') if c.get('below') is not None else '—'} 家"
            f"{('·' + c['pressed']) if c.get('pressed') else ''} | "
            f"对手 {c.get('sellers') if c.get('sellers') is not None else '—'} 家 | "
            f"簿 {c.get('book') or '—'} | "
            f"主力(系统估) {pct(c.get('ref'))}({c.get('refUnits') or 0}) | "
            f"30分钟成交 {tail} | "
            f"我的实测 {c.get('hist') or '—'} | "
            f"区间 {pct(c.get('lo'))}~{pct(c.get('hi'))} | 卖法 {c.get('strategy') or '—'}")


def build_messages(cfg: dict, cards: Dict[str, dict]) -> List[dict]:
    rows = [_row_line(c) for c in cards.values() if c.get("model")]
    # 用户那句话放在**系统提示词的第一行**：它才是最高优先级，
    # 下面那些规则只是"怎么把它落地"的参考（以前目标混在数据里，容易被规则盖过去）。
    system = (f"用户给的目标（最高优先级，下面所有规则都只是实现它的手段）：\n"
              f"{objective(cfg)}\n\n" + SYSTEM_PROMPT)
    user = "\n".join([
        f"目标：{objective(cfg)}",
        "",
        "model | 我的 | 比我便宜 | 对手 | 簿 | 主力(系统估) | 30分钟成交 | 我的实测 | 区间 | 卖法",
        *rows,
        f"只回 JSON，共 {len(rows)} 条。",
    ])
    return [{"role": "system", "content": system},
            {"role": "user", "content": user}]


# ---------------------------------------------------------------------------
# 解析
# ---------------------------------------------------------------------------
def press_label(below, mine) -> str:
    """比我便宜的那批"有没有分量"：`压住` / `零星` / `""`（没人比我便宜）。

    一两家零星的根本吃不下需求，跟着他们让价只是白送利润（AGENTS §2.2 的不对称亏损）。
    至少到我号数的 1/10、且不少于 3 家，才算被压住。
    唯一的实现 —— 定时刷新（`pricing._ai_card`）和「立即决策」（`webapp._ai_card`）都用它。
    """
    try:
        n = int(below or 0)
        units = int(mine or 0)
    except (TypeError, ValueError):
        return ""
    if n <= 0:
        return ""
    need = max(3, int(round(units / 10.0))) if units else 3
    return "压住" if n >= need else "零星"


def _bucket(n) -> int:
    """家数（或成交）只按**量级**进指纹：61 家和 62 家、241 和 249 都算同一档市场。

    为什么要这么做：撮合簿里每一档的家数每秒都在动（有人上下架），
    拿精确值当指纹，等于每拍都是"新行情" —— 51 个模型每两分钟全问一遍，
    AI 接口被打到超时（线上实测：一轮只能问 24~40/51），而且答案是上一份的翻版。
    """
    try:
        n = int(float(n or 0))
    except (TypeError, ValueError):
        return 0
    if n <= 0:
        return 0
    for level, edge in enumerate((2, 10, 30, 100, 300, 1000, 3000), start=1):
        if n <= edge:
            return level
    return 8


def _book_fp(book: str) -> str:
    """把 "83.3×3 > 81.4×196" 里的家数换成量级（价位一位不变）。"""
    out = []
    for part in str(book or "").split(" > "):
        pct, _, count = part.partition("×")
        out.append(f"{pct}×{_bucket(count)}")
    return " > ".join(out)


def _fp(card: dict) -> str:
    """行情指纹：只看市场（价位的**形状** + 家数的量级），加上成交的量级。

    为什么不看自己的价：AI 一拍把 82.4 定下来之后，"我的价"就变了；
    如果指纹跟着变，就会立刻再问一次 —— AI 追着自己的影子改价，
    系统又拿档位锚点对一遍，看起来就是"定了又被拉回来"。

    为什么不看精确值：家数每秒都在动、成交笔数每单都涨、`hist` 每拍都涨。
    照这些重问，AI 每次拿到的"新行情"其实还是上一个价 —— 既烧钱又会让它
    在两个价之间来回跳（2026-12-01：80% ↔ 73% 十分钟一个来回）。
    所以：**价位一位小数照旧，家数按量级，成交按量级**。
    """
    parts = {}
    for key, value in (card or {}).items():
        # `myAge` 是我自己挂了多久 —— 每秒都在涨，跟行情无关。把它算进指纹，
        # 等于"每拍都是新行情"，缓存命中率恒为 0（2026-12-01 实测：每轮都问满 51 个）。
        if key in ("my", "myAge", "lastSaleAgo", "sales", "per100", "perHour",
                   "hist", "mine"):
            continue
        if key == "book":
            parts[key] = _book_fp(value)
        elif key in ("below", "rivalsAtMine", "thinUnits", "refUnits", "floorUnits", "sellers"):
            parts[key] = _bucket(value)
        else:
            parts[key] = value
    rate = card.get("per100")
    if rate is None:
        parts["vol"] = "none"
    elif rate < 1:
        parts["vol"] = "low"
    elif rate < 3:
        parts["vol"] = "some"
    else:
        parts["vol"] = "good"
    return json.dumps(parts, sort_keys=True, ensure_ascii=False)


def _objects(text: str) -> List[str]:
    """文本里所有**括号配平**的 {...} 片段（按出现顺序）。

    为什么不用"第一个 { 到最后一个 }"：思考型模型会把 JSON 样例写在推理过程里，
    直接截取会拼出一段不是 JSON 的东西。这里按花括号配平切，再逐个试。
    """
    out: List[str] = []
    depth = 0
    start = -1
    in_str = False
    esc = False
    for i, ch in enumerate(text):
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch == "{":
            if depth == 0:
                start = i
            depth += 1
        elif ch == "}":
            if depth:
                depth -= 1
                if depth == 0 and start >= 0:
                    out.append(text[start:i + 1])
                    start = -1
    return out


def _known(cards: Dict[str, dict], model: str) -> Optional[str]:
    """把模型写出来的名字对到我们认识的模型键上（容忍引号 / 大小写 / 只写后缀）。"""
    if not model:
        return None
    if model in cards:
        return model
    low = model.strip().strip("\"'`").lower()
    for key in cards:
        if key.lower() == low:
            return key
    if "/" not in low:                       # 只写了 deepseek-v4-flash：后缀唯一才认
        hit = [k for k in cards if k.lower().endswith("/" + low)]
        if len(hit) == 1:
            return hit[0]
    return None


def _candidates(text: str) -> List[str]:
    """所有值得一试的 JSON 片段（越靠后越可能是正经答案）。

    先给"括号配平"的完整对象；再补上从每个 `{` 到最后一个 `}` 的切片 ——
    思考过程里常有半截花括号，配平扫描会因此整段失效，但真正的答案往往在后面。
    """
    out = list(reversed(_objects(text)))
    last = text.rfind("}")
    if last > 0:
        starts = [i for i, ch in enumerate(text) if ch == "{"]
        for i in reversed(starts[-40:]):
            if i < last:
                out.append(text[i:last + 1])
    return out


_FENCE = re.compile(r"```[a-zA-Z]*\s*(.+?)```", re.S)

# 模型写出来的键名千奇百怪（线上 2026-12-02：deepseek-flash 回的是
# `{"model":"cbcn/deepseek-v4-flash","建议挂价":91.0,"卖法":"稳价","说明":"…"}`）。
# 宁可宽进：认得出来就收，认不出来的跳过 —— 价格旋钮只有一个 `pctOff`。
_MODEL_KEYS = ("model", "模型", "modelId", "model_id", "型号", "上游模型")
_PCT_KEYS = ("pctOff", "pct_off", "pctoff", "pct", "targetPctOff", "target_pct_off",
             "target", "off", "discount", "discountPct", "discount_pct", "offPct",
             "建议挂价", "挂价", "建议折扣", "折扣", "目标折扣", "目标价", "建议价")
_WHY_KEYS = ("why", "reason", "note", "explain", "说明", "理由", "依据", "原因")


def _pick(item: dict, keys) -> Any:
    """按键名取值（大小写无关，容忍模型用中文键）。"""
    by_low = {str(k).strip().lower(): v for k, v in item.items()}
    for key in keys:
        value = by_low.get(key.strip().lower())
        if value is not None:
            return value
    return None


def _as_pct(value) -> Optional[float]:
    """把模型给的数变成折扣 %：认 91 / "91%" / "91.0%" / 0.91（= 91%）。"""
    if value is None or isinstance(value, bool):
        return None
    text = str(value).strip().replace("%", "").replace("％", "").replace("折", "")
    try:
        v = float(text)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(v):
        return None
    if 0.4 <= v < 1.0:                        # 0.91 = 91%
        v *= 100.0
    return v if v > 0 else None


def _items_of(data) -> List[dict]:
    """把模型返回的 JSON 拆成"一条一个模型"的列表（认四种形状）。"""
    if isinstance(data, list):
        return [x for x in data if isinstance(x, dict)]
    if not isinstance(data, dict):
        return []
    for key in ("decisions", "decision", "items", "results"):
        inner = data.get(key)
        if isinstance(inner, list):
            return [x for x in inner if isinstance(x, dict)]
        if isinstance(inner, dict):
            return [{"model": k, "pctOff": v} for k, v in inner.items()]
    # 单个决策对象：{"model": …, "pctOff": …}
    if _pick(data, _MODEL_KEYS) is not None and _as_pct(_pick(data, _PCT_KEYS)) is not None:
        return [data]
    # {模型: 折扣} 这种 map（值不是数字的键跳过，比如 {"decisions":"nope"} 已经在上一步排除）
    flat = [{"model": k, "pctOff": v} for k, v in data.items()
            if _as_pct(v) is not None]
    return flat


def _payloads(text: str) -> List[str]:
    """所有值得 `json.loads` 的片段：原文（数组直接命中）/ 代码块 / 括号片段。"""
    out = [text.strip()]
    out.extend(m.group(1).strip() for m in _FENCE.finditer(text))
    out.extend(_candidates(text))
    return [p for p in out if p]


def parse(text: str, cards: Dict[str, dict]) -> Dict[str, Tuple[float, str]]:
    """模型返回的文本 -> {model: (目标折扣, 理由)}。认不出来就返回空（= 用系统决策）。

    宽进：JSON 数组 / `{"decisions":[...]}` / `{模型: 折扣}` / 一条一个对象，
    键名英文中文都认（`pctOff` = `建议挂价`，`why` = `说明`）。
    """
    raw = (text or "").strip()
    if not raw:
        return {}
    out: Dict[str, Tuple[float, str]] = {}
    # 从后往前试：正经的答案在最后（思考过程里的样例在前面）
    for blob in _payloads(raw):
        try:
            data = json.loads(blob)
        except Exception:                    # noqa: BLE001
            continue
        for it in _items_of(data):
            model = _known(cards, str(_pick(it, _MODEL_KEYS) or ""))
            if model is None:
                continue                     # 我们不认识的模型：直接丢
            card = cards[model]
            pct = _as_pct(_pick(it, _PCT_KEYS))
            if pct is None:
                continue
            lo, hi = card.get("lo"), card.get("hi")
            if lo is not None:
                pct = max(pct, float(lo))
            if hi is not None:
                pct = min(pct, float(hi))
            pct = round(min(max(pct, 50.0), 99.9), 1)
            why = str(_pick(it, _WHY_KEYS) or "").strip()[:MAX_WHY]
            out[model] = (pct, why)
        if out:
            break
    return out


THINKING_LEVELS = ("default", "off", "low", "medium", "high")


def thinking_fields(cfg: dict) -> dict:
    """思考等级 -> 请求体里那几个字段。

    各家接口的名字不一样，这里只发最通用的两种（实测 io.iioooo 那个代理认第一个）：
        关闭    thinking.type = disabled          （真正的 0 思考 token）
        低/中/高 reasoning_effort = low/medium/high
    接口不认这些字段时 `call` 会自动去掉它们重试一次，绝不会因此调不动价。
    """
    level = str((cfg or {}).get("ai_thinking") or "default").strip().lower()
    if level == "off":
        return {"thinking": {"type": "disabled"}}
    if level in ("low", "medium", "high"):
        return {"reasoning_effort": level}
    return {}


def _text_of(message: dict) -> str:
    """从 message 里取正文：普通模型在 content，思考型模型可能只有 reasoning_content，
    还有把 content 写成 [{type:text,text:...}] 的兼容实现。"""
    parts: List[str] = []
    content = message.get("content")
    if isinstance(content, str) and content.strip():
        parts.append(content)
    elif isinstance(content, list):
        for chunk in content:
            if isinstance(chunk, dict) and chunk.get("text"):
                parts.append(str(chunk["text"]))
    if not parts:
        # 思考型模型：content 是空的，答案（有时连 JSON 一起）在 reasoning_content 里
        think = message.get("reasoning_content") or message.get("reasoning")
        if isinstance(think, str) and think.strip():
            parts.append(think)
    return "\n".join(parts)


def _is_timeout(err) -> bool:
    """这次失败是不是"等太久"（不是 DNS / 证书 / 拒绝连接那种）。"""
    if isinstance(err, (TimeoutError, socket.timeout)):
        return True
    text = str(err or "").lower()
    return "timed out" in text or "timeout" in text


def _post(cfg: dict, payload: dict, timeout: Optional[float] = None) -> Tuple[int, str]:
    status, body, _hdrs, err = http_request(
        "POST", endpoint(cfg),
        headers={"Content-Type": "application/json",
                 "Authorization": f"Bearer {str(cfg.get('ai_api_key') or '').strip()}"},
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        timeout=float(timeout or TIMEOUT_SECONDS),
        transport=cfg.get("transport", "auto"),
        insecure_tls=bool(cfg.get("insecure_tls", False)))
    if status == 0:
        secs = int(round(float(timeout or TIMEOUT_SECONDS)))
        if _is_timeout(err):
            # 思考型模型（尤其 high）问 8 个模型很容易超过一分钟。说清等了多久、怎么办，
            # 别只丢一句 "The read operation timed out"。
            raise RuntimeError(f"AI 接口超时：等了 {secs} 秒还没返回"
                               f"（可以调低「AI 思考等级」，或让它每批少问几个模型）")
        raise RuntimeError(f"连不上 AI 接口：{err}")
    return status, body.decode("utf-8", "replace") if body else ""


def _chat(cfg: dict, messages: List[dict], extra: dict,
          timeout: Optional[float] = None) -> Tuple[str, str]:
    """发一次请求，返回 (正文, finish_reason)。正文按 `_text_of` 取（含思考兜底）。"""
    payload = {
        "model": str(cfg.get("ai_model") or DEFAULT_MODEL),
        "messages": messages,
        "temperature": 0.2,
        "max_tokens": MAX_TOKENS,
    }
    if extra:
        payload.update(extra)
    status, text = _post(cfg, payload, timeout)
    if status == 400 and extra:
        # 有的接口不认 thinking / reasoning_effort，会直接 400。
        # 去掉这两类字段再试一次（参数是"锦上添花"，不能因为它让定价失去 AI）。
        payload = {k: v for k, v in payload.items() if k not in extra}
        status, text = _post(cfg, payload, timeout)
    if status >= 400:
        raise RuntimeError(f"AI 接口回 {status}：{text[:200]}")
    try:
        data = json.loads(text)
        choice = (data.get("choices") or [{}])[0]
        msg = choice.get("message") or {}
    except Exception:                        # noqa: BLE001
        raise RuntimeError(f"AI 返回的不是 chat/completions 格式：{text[:200]}") from None
    return _text_of(msg), str(choice.get("finish_reason") or "")


def _unusable(text: str, finish: str) -> bool:
    """这次回答能不能用：空的 / 被截断到没写出 JSON / 根本没有 JSON。"""
    if not (text or "").strip():
        return True
    if "{" not in text:
        return True
    return finish == "length" and "}" not in text


def call(cfg: dict, messages: List[dict], timeout: Optional[float] = None) -> str:
    """一次 OpenAI 兼容的 chat/completions 调用，返回文本内容。

    思考型模型（`reasoning_content`、`content` 为空、`finish_reason=length`）也认：
    正文为空时退回思考内容，交给 `parse` 从里面按括号配平捞 JSON。

    **自动纠偏**：如果"想"把输出预算用光了（线上实测：`thinking=high` 时
    一整批 8 个模型的思考就能超 4096 token，正文一个字还没写），
    就关掉思考把同一批再问一次 —— 这一问又便宜又快，几乎一定给出 JSON。
    """
    extra = thinking_fields(cfg)
    text, finish = _chat(cfg, messages, extra, timeout)
    already_off = extra == {"thinking": {"type": "disabled"}}
    if extra and not already_off and _unusable(text, finish):
        try:
            text2, finish2 = _chat(cfg, messages, {"thinking": {"type": "disabled"}}, timeout)
        except Exception as e:               # noqa: BLE001
            if text.strip():
                return text                  # 退而求其次：用思考内容让 parse 试试
            raise RuntimeError(f"关掉思考重试也失败：{e}") from None
        if not _unusable(text2, finish2):
            return text2
        if text.strip():
            return text
    if not (text or "").strip():
        raise RuntimeError(f"AI 返回了空内容（finish_reason={finish or '?'}）："
                           f"换一个非思考模型，或把「AI 思考等级」调成关闭")
    return text


# ---------------------------------------------------------------------------
# 规划器
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class Target:
    model: str
    pct_off: float
    why: str = ""
    at: float = 0.0

    def expired(self, now: float) -> bool:
        return (now - float(self.at or 0.0)) > TTL_SECONDS


class Planner:
    """问一次大模型，把所有模型的目标折扣拿回来。

    `send` 可注入（测试用）：默认就是 `call`。
    """

    def __init__(self, cfg: dict, log: Optional[Log] = None, send=None):
        self.cfg = cfg
        self.log = log or Log(None, verbose=False)
        self._send = send or call
        self._lock = threading.Lock()
        self._targets: Dict[str, Target] = {}
        self._at = 0.0            # 最近一次成功
        self._tried = 0.0         # 最近一次尝试（成功后也更新）
        self._err = ""
        self._busy = False
        self._busy_since = 0.0    # 这一轮从什么时候开始（卡死时的判据）
        self._gen = 0             # 轮次编号：看门狗重开之后，旧线程的结果一律丢弃
        self._restored = False
        self._fps: Dict[str, str] = {}      # 每个模型上次问过的行情指纹
        self._known: Dict[str, dict] = {}   # 最近一次看到的行情（「立即决策」直接复用）
        self._note = ""           # 这一次没问成的原因（"上一轮还在问"这种，不是错误）

    # -- 读 ----------------------------------------------------------------
    def observe(self, cards: Dict[str, dict]) -> None:
        """记住这一刻的行情。`/.api/ai/decide` 直接拿它去问，不用把感知再算一遍。"""
        if not cards:
            return
        with self._lock:
            self._known.update(cards)

    def known(self, models=None) -> Dict[str, dict]:
        with self._lock:
            if not models:
                return dict(self._known)
            keep = set(models)
            return {m: c for m, c in self._known.items() if m in keep}

    def targets(self, now: Optional[float] = None) -> Dict[str, Target]:
        now = time.time() if now is None else now
        with self._lock:
            return {m: t for m, t in self._targets.items() if not t.expired(now)}

    def target(self, model: str, now: Optional[float] = None) -> Optional[Target]:
        now = time.time() if now is None else now
        with self._lock:
            t = self._targets.get(model)
            if t is None or t.expired(now):
                return None
            return t

    def status(self, now: Optional[float] = None) -> dict:
        now = time.time() if now is None else now
        with self._lock:
            age = (now - self._at) if self._at else None
            return {"at": self._at or None, "error": self._err,
                    "note": self._note,
                    "count": len(self._targets), "busy": self._busy,
                    "busyFor": (round(now - self._busy_since, 1)
                                if self._busy and self._busy_since else None),
                    "age": round(age, 1) if age is not None else None,
                    # 这么久没拿到新目标 = AI 失效（价格仍用最后的目标，直到 TTL 到期）
                    "degraded": bool(self._at and age is not None and age > DEGRADE_SECONDS)}

    def due(self, now: float) -> bool:
        gap = BACKOFF_SECONDS if self._err else REFRESH_SECONDS
        return not self._busy and (now - self._tried) >= gap

    # -- 写 ----------------------------------------------------------------
    def load(self, panel: dict) -> None:
        """从上次进程留下的面板里恢复（重启后不必等两分钟才有 AI 价）。只恢复一次。"""
        items = (panel or {}).get("items") or {}
        if not isinstance(items, dict) or not items:
            return
        got = {}
        for model, rec in items.items():
            try:
                got[str(model)] = Target(str(model), float(rec["pct"]),
                                         str(rec.get("why") or ""), float(rec.get("at") or 0.0))
            except (KeyError, TypeError, ValueError):
                continue
        with self._lock:
            if got and not self._targets:
                self._targets = got
                self._at = float((panel or {}).get("at") or 0.0)

    def restore(self, panel: dict) -> None:
        """`load` 的幂等版（每拍都会调）：已经恢复过就什么都不做。"""
        with self._lock:
            if self._restored:
                return
            self._restored = True
        self.load(panel)

    def reset(self) -> None:
        """换账户时清空：上一家的 AI 目标 / 行情指纹不能拿来给新账户定价。"""
        with self._lock:
            self._targets = {}
            self._at = 0.0
            self._err = ""
            self._tried = 0.0
            self._fps = {}
            self._known = {}
            self._restored = True

    def panel(self) -> dict:
        with self._lock:
            return {"at": self._at, "model": str(self.cfg.get("ai_model") or ""),
                    "err": self._err,
                    "items": {m: {"pct": t.pct_off, "why": t.why, "at": t.at}
                              for m, t in self._targets.items()}}

    def refresh(self, cards: Dict[str, dict], now: float, wait: bool = False,
                force: bool = False, budget: Optional[float] = None) -> bool:
        """到期就问一次。`wait=False` 时在后台线程里问，绝不卡住定价那一拍。

        `force=True` = 用户点了「立即决策」：**不管**刷新间隔和行情指纹，现在就问。
        `budget` = 同步等多久（秒）；不给就用默认（整轮 150s / 后台 300s）。
        """
        ok, why = configured(self.cfg)
        if not ok:
            with self._lock:
                self._err = why
            return False
        if not cards:
            return False
        now = float(now)
        # 后台那一轮如果卡死了（线上实测：一直 busy=true，四小时再没问过），
        # 这里把它当死掉、重开一轮 —— 否则 AI 永远不会恢复，界面只会一直「AI 失效」。
        with self._lock:
            stuck_for = (now - self._busy_since) if self._busy else 0.0
            in_flight = bool(self._busy) and stuck_for <= STUCK_SECONDS
        if in_flight and wait:
            # 用户点「立即决策」时定时那一轮正在问：**等它回来**再判定。
            # 线上 2026-12-02：连点三次全报「大模型没有给出决策」，其实那一轮
            # 30 秒后就给出了目标 —— 报错文案是假的，动作也没做。
            return self._wait_in_flight(budget or WAIT_BUDGET_SECONDS)
        if in_flight:
            with self._lock:
                self._note = f"上一轮 AI 还在问（已 {int(stuck_for)} 秒），过一会儿再点"
            return False
        with self._lock:
            self._busy = False
        if stuck_for > STUCK_SECONDS:
            self.log.warn(f"AI 决策上一轮卡了 {int(stuck_for)} 秒还没回来：重开一轮")
        if not force and not self.due(now):
            return False
        if wait:
            return self._ask(cards, now, budget or WAIT_BUDGET_SECONDS, force)
        with self._lock:
            if self._busy:
                return False             # 两个调用方同时进来：只让一个去问
            self._busy = True
            self._busy_since = now
        try:
            threading.Thread(target=self._ask_bg, args=(dict(cards), now, force),
                             name="pricing-ai", daemon=True).start()
        except Exception:
            with self._lock:             # 线程都起不来：别把 busy 永远留在 true
                self._busy = False
            raise
        return True

    def _wait_in_flight(self, budget: float) -> bool:
        """等正在跑的那一轮回来（最多 `budget` 秒）。拿到新目标 = True。"""
        with self._lock:
            base = float(self._at or 0.0)
        deadline = time.time() + max(1.0, float(budget or 0.0))
        while time.time() < deadline:
            time.sleep(0.5)
            with self._lock:
                if not self._busy:
                    break
        with self._lock:
            if float(self._at or 0.0) > base:
                self._note = ""
                return True
            if self._busy:
                self._note = (f"上一轮 AI 还在问（已 "
                              f"{int(time.time() - self._busy_since)} 秒没回来），过一会儿再点")
            else:
                self._note = ""          # 那一轮回来了但没拿到目标：让 error 说话
            return False

    def _ask_bg(self, cards, now, force=False) -> None:
        try:
            self._ask(cards, now, BG_BUDGET_SECONDS, force)
        except Exception as e:               # noqa: BLE001
            self.log.warn(f"AI 决策失败（用系统档位继续）: {e}")

    def _ask(self, cards: Dict[str, dict], now: float, budget: float,
             force: bool = False) -> bool:
        started = time.time()
        with self._lock:
            # 每一轮都有自己的编号：看门狗判死之后重开的那一轮会把编号 +1，
            # 旧线程回来时 `_gen` 已经对不上 —— 它既不能清掉新一轮的 busy，
            # 也不能拿更旧的行情去覆盖新的目标。
            self._gen += 1
            gen = self._gen
            self._busy = True
            self._busy_since = float(now)
            self._tried = float(now)
        got: Dict[str, Tuple[float, str]] = {}
        reused = 0
        snippet = ""
        try:
            # 只问"行情变了"的模型：价格和对手都没动 = 上次的答案还成立，
            # 给它续期就行（否则每两分钟把 51 个模型重问一遍，钱和时间都白花）。
            todo = []
            for model, c in cards.items():
                fp = _fp(c)
                if force or self._fps.get(model) != fp:
                    todo.append((model, c))
                elif model in self._targets:
                    with self._lock:
                        t = self._targets[model]
                        self._targets[model] = Target(model, t.pct_off, t.why, now)
                    reused += 1
            if not todo:
                with self._lock:
                    self._err = ""
                    self._note = ""
                    self._at = float(now)
                    self._tried = float(now)
                return True
            # 一次问太多会被输出长度截断（51 个模型 ≈ 3000+ token，实时实测
            # finish_reason=length、content 为空），所以分批。
            deadline = time.time() + budget
            enough = True
            errs = []
            for i in range(0, len(todo), BATCH_SIZE):
                batch = dict(todo[i:i + BATCH_SIZE])
                left = deadline - time.time()
                if i and left < MIN_REQUEST_SECONDS:
                    enough = False
                    break                    # 预算不够再问一批了：剩下的下一轮接着问
                try:
                    msgs = build_messages(self.cfg, batch)
                    if self._send is call:
                        # 单次请求最多吃掉剩余预算（但至少给 MIN_REQUEST_SECONDS）
                        text = self._send(self.cfg, msgs,
                                          timeout=min(TIMEOUT_SECONDS,
                                                      max(MIN_REQUEST_SECONDS, left)))
                    else:
                        text = self._send(self.cfg, msgs)
                except Exception as e:       # noqa: BLE001
                    # 某一批超时/报错不该把前面几批已经拿到的目标一起丢掉
                    errs.append(str(e)[:160])
                    self.log.warn(f"AI 决策：这一批（{len(batch)} 个模型）失败，继续下一批: {e}")
                    continue
                if not snippet:
                    snippet = (text or "").strip().replace("\n", " ")[:160]
                done = parse(text, batch)
                got.update(done)
                with self._lock:             # 问到过的就记住指纹（下次行情没变就不再问）
                    for model in done:
                        self._fps[model] = _fp(batch[model])
            if not got:
                raise RuntimeError(errs[-1] if errs else
                                   "返回里没有可用的决策（不是 JSON / 没认得模型）"
                                   + (f"：{snippet}" if snippet else "：返回是空的"))
            if errs:
                with self._lock:
                    self._err = errs[-1]
            if not enough:
                self.log.info(f"AI 决策：这一轮只问了 {len(got)}/{len(todo)} 个模型"
                              f"（耗时到上限，剩下的下一轮接着问）")
        except Exception as e:               # noqa: BLE001
            with self._lock:
                self._err = str(e)[:300]
                self._tried = float(now) + max(0.0, time.time() - started)
            self.log.warn(f"AI 决策失败（回落到系统档位）: {e}")
            return False
        finally:
            with self._lock:
                if self._gen == gen:
                    self._busy = False
                    self._busy_since = 0.0
        done = float(now) + max(0.0, time.time() - started)
        with self._lock:
            if self._gen != gen:
                # 这一轮已经被看门狗判死、新的一轮在跑：旧行情的结果直接丢掉，
                # 否则会把它更早的时间戳写回去（看起来像"刚回来"其实不是）。
                return False
            # 部分批次失败时保留那句错误（界面上能看到"没拿全"），但目标照常更新
            self._err = errs[-1] if errs else ""
            self._note = ""
            # `_at` 用**这一轮回来的时刻**（不是开始时刻）：一轮要问好几分钟，
            # 拿开始时刻算 age，会在一轮还没结束时就被判成「AI 失效」。
            self._at = done
            self._tried = done
            # 保留没被这次回答覆盖的旧目标（它们各自到期就自然失效）——
            # 否则"模型这次漏答了几个"会让那些行在 AI 价 / 档位价之间来回跳。
            for model, (pct, why) in got.items():
                self._targets[model] = Target(model, pct, why, now)
        self.log.info(f"AI 决策：{len(got)} 个模型的目标折扣已更新"
                      f"{f'，{reused} 个沿用上次（行情没变）' if reused else ''}"
                      f"（模型 {self.cfg.get('ai_model') or '—'}）")
        return True


def test_connection(cfg: dict) -> dict:
    """界面上「测一下」：问一句最小的请求，确认 key / 地址 / 模型名对得上。

    故意**不看开关**：还没开 AI 的时候也该能先测通，再决定要不要打开。
    """
    ok, why = ready(cfg)
    if not ok:
        return {"ok": False, "error": why}
    t0 = time.time()
    try:
        text = call(cfg, [{"role": "user", "content": "只回一个字：好"}])
    except Exception as e:                   # noqa: BLE001
        return {"ok": False, "error": str(e), "ms": int((time.time() - t0) * 1000)}
    return {"ok": True, "ms": int((time.time() - t0) * 1000),
            "reply": (text or "").strip()[:60],
            "model": str(cfg.get("ai_model") or ""),
            "thinking": str(cfg.get("ai_thinking") or "default"),
            "endpoint": endpoint(cfg)}


__all__ = ["Planner", "Target", "configured", "objective", "build_messages",
           "parse", "call", "test_connection", "endpoint"]
