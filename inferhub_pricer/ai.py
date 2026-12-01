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
TIMEOUT_SECONDS = 60         # 单次请求超时（思考型模型很慢；只跑在后台线程里，不占定价）
BATCH_SIZE = 8               # 一次问几个模型：太多会被输出长度/超时截断（思考也算长度）
WAIT_BUDGET_SECONDS = 60     # 整轮模式（同步等）最多耗这么久，剩下的模型下次再说
BG_BUDGET_SECONDS = 180      # 实时模式（后台线程）可以问久一点，但也要收手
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
SYSTEM_PROMPT = """你是一个自动比价系统的定价决策者。

平台只有一个价格旋钮：折扣 pctOff（0~100，**越大越便宜**，最小一格 0.1）。
挂单价 = 官方价 × (1 − pctOff/100)。你的任务：按用户给的目标，给每个模型一个目标折扣。

数据怎么读（每行一个模型）：
- 我的：我现在的折扣；括号里是我在这个价上已经挂了多久。
  比我便宜：折扣比我大的对手**家数**。> 0 = 我被压住了（别人在我下面卖）。
  簿：真实的对手价位，格式 "折扣×家数"，**便宜的在前**，系统已把我自己扣掉。
  30 分钟成交：我这个模型最近 30 分钟的成交笔数与上一笔距现在多久。
  "我的实测"：我在**每个价位**上挂了多久、出了几单（"折扣:单数/h"），系统按 24 小时
  半衰期衰减。这是判断"这个价到底卖不卖得动"最硬的证据 —— 没有数据时是 —。
  ⚠ "主力" 那一列是系统用启发式估的（会跳过"我占多数的档"），**可能不准**；
  到底哪一档算主力、自己该贴哪一格，以「簿」这一列的真实价位为准，你自己判断。

判断方向（先看有没有"需求"，再决定要不要动价）：
1. 我有成交 → 这个价能卖得动，优先保利润（可以往上抬到下一个真实档位，别主动降价）。
   尤其看「我的实测」：某个价位挂了几小时、单量明显更好，就往那一档靠。
2. 我没成交，但"比我便宜"的人很多、而且他们那个价位一直有单 → 我是被压住了 / 太贵了，
   可以往下一个真实档位靠（但别自己当成全场最低：压过全场会引发跟价战，
   系统会拒绝，这就是「不领跌」）。
3. 我没成交、"比我便宜"也是 0、簿里各档都没什么动静、实测各价位都是 0 单 → 
   大概率是**市场本来就没人买**，别降价（降价只丢利润，不会带来单）。
4. 别剧烈跳动：目标价通常和现在的价差在 0~3 个百分点内，除非数据明显变了。
5. 价格必须落在该模型的区间 [lo, hi] 内，否则会被系统夹回来。

回答格式：**最终只输出一个 JSON 对象，不要 markdown 代码块，不要任何前后说明**
（如果你需要在思考里推理，推理完再输出这唯一一个 JSON）：
{"decisions":[{"model":"<模型>","pctOff":<数字>,"why":"<不超过 10 个字的理由>"}]}
上面数据里的每一个模型都要给一条。"""


def _row_line(c: dict) -> str:
    def pct(v):
        return "—" if v is None else f"{float(v):.1f}"

    sales = c.get("sales")
    last = c.get("lastSaleAgo")
    tail = f"{sales}笔" if sales is not None else "—"
    if last is not None:
        tail += f"/{int(last)}秒前"
    age = c.get("myAge")
    mine = pct(c.get("my")) + (f"({int(age)}秒)" if age else "")
    return (f"{c.get('model')} | 我的 {mine} | "
            f"比我便宜 {c.get('below') if c.get('below') is not None else '—'} 家 | "
            f"对手 {c.get('sellers') if c.get('sellers') is not None else '—'} 家 | "
            f"簿 {c.get('book') or '—'} | "
            f"主力(系统估) {pct(c.get('ref'))}({c.get('refUnits') or 0}) | "
            f"30分钟成交 {tail} | "
            f"我的实测 {c.get('hist') or '—'} | "
            f"区间 {pct(c.get('lo'))}~{pct(c.get('hi'))} | 卖法 {c.get('strategy') or '—'}")


def build_messages(cfg: dict, cards: Dict[str, dict]) -> List[dict]:
    rows = [_row_line(c) for c in cards.values() if c.get("model")]
    user = "\n".join([
        f"目标：{objective(cfg)}",
        "",
        "模型数据（pctOff，越大越便宜）：",
        "model | 我的 | 主力(家数) | 最低(家数) | 对手总数 | 区间 | 卖法 | 成交",
        *rows,
        "",
        '只返回 JSON：{"decisions":[{"model":"...","pctOff":数字,"why":"..."}]}',
    ])
    return [{"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": user}]


# ---------------------------------------------------------------------------
# 解析
# ---------------------------------------------------------------------------
def _fp(card: dict) -> str:
    """行情指纹：**只看市场**有没有变（不含我自己的价）。

    为什么不看自己的价：AI 一拍把 82.4 定下来之后，"我的价"就变了；
    如果指纹跟着变，就会立刻再问一次 —— AI 追着自己的影子改价，
    系统又拿档位锚点对一遍，看起来就是"定了又被拉回来"。市场没动就不要再问。
    """
    parts = {k: v for k, v in (card or {}).items()
             if k not in ("my", "lastSaleAgo")}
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


def parse(text: str, cards: Dict[str, dict]) -> Dict[str, Tuple[float, str]]:
    """模型返回的文本 -> {model: (目标折扣, 理由)}。认不出来就返回空（= 用系统决策）。"""
    raw = (text or "").strip()
    if not raw:
        return {}
    out: Dict[str, Tuple[float, str]] = {}
    # 从后往前试：正经的答案在最后（思考过程里的样例在前面）
    for blob in _candidates(raw):
        try:
            data = json.loads(blob)
        except Exception:                    # noqa: BLE001
            continue
        items = data.get("decisions") if isinstance(data, dict) else data
        if items is None and isinstance(data, dict):
            items = data                     # {"cc/m1": 84.3} 这种也行
        if isinstance(items, dict):
            items = [{"model": k, "pctOff": v} for k, v in items.items()]
        if not isinstance(items, list):
            continue
        for it in items:
            if not isinstance(it, dict):
                continue
            model = _known(cards, str(it.get("model") or ""))
            if model is None:
                continue                     # 我们不认识的模型：直接丢
            card = cards[model]
            try:
                pct = float(it.get("pctOff", it.get("pct")))
            except (TypeError, ValueError):
                continue
            if not math.isfinite(pct):
                continue
            lo, hi = card.get("lo"), card.get("hi")
            if lo is not None:
                pct = max(pct, float(lo))
            if hi is not None:
                pct = min(pct, float(hi))
            pct = round(min(max(pct, 50.0), 99.9), 1)
            why = str(it.get("why") or "").strip()[:MAX_WHY]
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


def _post(cfg: dict, payload: dict) -> Tuple[int, str]:
    status, body, _hdrs, err = http_request(
        "POST", endpoint(cfg),
        headers={"Content-Type": "application/json",
                 "Authorization": f"Bearer {str(cfg.get('ai_api_key') or '').strip()}"},
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        timeout=TIMEOUT_SECONDS,
        transport=cfg.get("transport", "auto"),
        insecure_tls=bool(cfg.get("insecure_tls", False)))
    if status == 0:
        raise RuntimeError(f"连不上 AI 接口：{err}")
    return status, body.decode("utf-8", "replace") if body else ""


def call(cfg: dict, messages: List[dict]) -> str:
    """一次 OpenAI 兼容的 chat/completions 调用，返回文本内容。

    思考型模型（`reasoning_content`、`content` 为空、`finish_reason=length`）也认：
    正文为空时退回思考内容，交给 `parse` 从里面按括号配平捞 JSON。
    """
    payload = {
        "model": str(cfg.get("ai_model") or DEFAULT_MODEL),
        "messages": messages,
        "temperature": 0.2,
        "max_tokens": MAX_TOKENS,
    }
    extra = thinking_fields(cfg)
    if extra:
        payload.update(extra)
    status, text = _post(cfg, payload)
    if status == 400 and extra:
        # 有的接口不认 thinking / reasoning_effort，会直接 400。
        # 去掉这两类字段再试一次（参数是"锦上添花"，不能因为它让定价失去 AI）。
        payload = {k: v for k, v in payload.items() if k not in extra}
        status, text = _post(cfg, payload)
    if status >= 400:
        raise RuntimeError(f"AI 接口回 {status}：{text[:200]}")
    try:
        data = json.loads(text)
        choice = (data.get("choices") or [{}])[0]
        msg = choice.get("message") or {}
    except Exception:                        # noqa: BLE001
        raise RuntimeError(f"AI 返回的不是 chat/completions 格式：{text[:200]}") from None
    out = _text_of(msg)
    if not out.strip():
        why = choice.get("finish_reason") or "?"
        raise RuntimeError(f"AI 返回了空内容（finish_reason={why}）："
                           f"模型把输出预算花光了，换一个非思考模型或调小批量")
    return out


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
        self._restored = False
        self._fps: Dict[str, str] = {}      # 每个模型上次问过的行情指纹
        self._known: Dict[str, dict] = {}   # 最近一次看到的行情（「立即决策」直接复用）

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
                    "count": len(self._targets), "busy": self._busy,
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
        `budget` = 同步等多久（秒）；不给就用默认（整轮 60s / 后台 180s）。
        """
        ok, why = configured(self.cfg)
        if not ok:
            with self._lock:
                self._err = why
            return False
        if not cards:
            return False
        if not force and not self.due(now):
            return False
        if wait:
            return self._ask(cards, now, budget or WAIT_BUDGET_SECONDS, force)
        with self._lock:
            if self._busy:
                return False
            self._busy = True
        threading.Thread(target=self._ask_bg, args=(dict(cards), now, force),
                         name="pricing-ai", daemon=True).start()
        return True

    def _ask_bg(self, cards, now, force=False) -> None:
        try:
            self._ask(cards, now, BG_BUDGET_SECONDS, force)
        except Exception as e:               # noqa: BLE001
            self.log.warn(f"AI 决策失败（用系统档位继续）: {e}")
        finally:
            with self._lock:
                self._busy = False

    def _ask(self, cards: Dict[str, dict], now: float, budget: float,
             force: bool = False) -> bool:
        with self._lock:
            self._busy = True
            self._tried = now
        got: Dict[str, Tuple[float, str]] = {}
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
            if not todo:
                with self._lock:
                    self._err = ""
                    self._at = now
                return True
            # 一次问太多会被输出长度截断（51 个模型 ≈ 3000+ token，实时实测
            # finish_reason=length、content 为空），所以分批。
            deadline = time.time() + budget
            enough = True
            errs = []
            for i in range(0, len(todo), BATCH_SIZE):
                batch = dict(todo[i:i + BATCH_SIZE])
                if i and time.time() > deadline:
                    enough = False
                    break                    # 预算到了：先用手上这批，下次再问剩下的
                try:
                    text = self._send(self.cfg, build_messages(self.cfg, batch))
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
            self.log.warn(f"AI 决策失败（回落到系统档位）: {e}")
            return False
        finally:
            with self._lock:
                self._busy = False
        with self._lock:
            # 部分批次失败时保留那句错误（界面上能看到"没拿全"），但目标照常更新
            self._err = errs[-1] if errs else ""
            self._at = now
            # 保留没被这次回答覆盖的旧目标（它们各自到期就自然失效）——
            # 否则"模型这次漏答了几个"会让那些行在 AI 价 / 档位价之间来回跳。
            for model, (pct, why) in got.items():
                self._targets[model] = Target(model, pct, why, now)
        self.log.info(f"AI 决策：{len(got)} 个模型的目标折扣已更新"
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
