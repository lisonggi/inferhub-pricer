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
TTL_SECONDS = 300            # 一条 AI 目标最多用这么久（之后回落到系统档位）
BACKOFF_SECONDS = 180        # 问失败之后这么久不再问（避免每拍都打一个挂掉的接口）
TIMEOUT_SECONDS = 20         # 单次请求超时
MAX_WHY = 40                 # 理由只留一句话，表格里放得下


# ---------------------------------------------------------------------------
# 配置
# ---------------------------------------------------------------------------
def configured(cfg: dict) -> Tuple[bool, str]:
    """能不能用 AI 决策：(能不能, 为什么不能)。"""
    cfg = cfg or {}
    if not cfg.get("ai_enabled"):
        return False, "AI 决策没开"
    if not str(cfg.get("ai_api_key") or "").strip():
        return False, "还没填 AI 的 API Key"
    if not str(cfg.get("ai_model") or "").strip():
        return False, "还没填 AI 模型名"
    if not str(cfg.get("ai_base_url") or "").strip():
        return False, "还没填 AI 接口地址"
    return True, ""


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

必须遵守：
1. 只填数字，不要解释过程；why 用不超过 15 个字说明理由。
2. 价格必须落在该模型的区间 [lo, hi] 内，否则会被系统夹回来。
3. 别为了抢单把自己压成全市场最低：市场最低价已经是我的价时，再让价会引发跟价战，
   系统会直接拒绝（不领跌）。想让价，必须有人已经比我更便宜。
4. 卖得慢但对手少（或我占多数档位）时可以抬价保利润；成交多而对手多时可以小幅让价。
5. 不要剧烈跳动：目标价通常和现在的价差在 0~3 个百分点内，除非数据明显变了。

只返回 JSON：
{"decisions":[{"model":"<模型>","pctOff":<数字>,"why":"<理由>"}]}
上面数据里的每一个模型都要给一条。"""


def _row_line(c: dict) -> str:
    def pct(v):
        return "—" if v is None else f"{float(v):.1f}"

    sales = c.get("sales")
    last = c.get("lastSaleAgo")
    tail = f"{sales}笔" if sales is not None else "—"
    if last is not None:
        tail += f"/{int(last)}秒前"
    return (f"{c.get('model')} | 我的 {pct(c.get('my'))} | "
            f"主力 {pct(c.get('ref'))}({c.get('refUnits') or 0}) | "
            f"最低 {pct(c.get('floor'))}({c.get('floorUnits') or 0}) | "
            f"对手 {c.get('sellers') if c.get('sellers') is not None else '—'} 家 | "
            f"区间 {pct(c.get('lo'))}~{pct(c.get('hi'))} | "
            f"卖法 {c.get('strategy') or '—'} | 近30分钟成交 {tail}")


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
def parse(text: str, cards: Dict[str, dict]) -> Dict[str, Tuple[float, str]]:
    """模型返回的文本 -> {model: (目标折扣, 理由)}。认不出来就返回空（= 用系统决策）。"""
    raw = (text or "").strip()
    if not raw:
        return {}
    start, end = raw.find("{"), raw.rfind("}")
    if start < 0 or end <= start:
        return {}
    try:
        data = json.loads(raw[start:end + 1])
    except Exception:                        # noqa: BLE001
        return {}
    items = data.get("decisions") if isinstance(data, dict) else data
    if items is None and isinstance(data, dict):
        items = data                          # {"cc/m1": 84.3} 这种也行
    if isinstance(items, dict):
        items = [{"model": k, "pctOff": v} for k, v in items.items()]
    if not isinstance(items, list):
        return {}

    out: Dict[str, Tuple[float, str]] = {}
    for it in items:
        if not isinstance(it, dict):
            continue
        model = str(it.get("model") or "").strip()
        card = cards.get(model)
        if card is None or not model:
            continue                         # 我们不认识的模型：直接丢
        try:
            pct = float(it.get("pctOff"))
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
    return out


def call(cfg: dict, messages: List[dict]) -> str:
    """一次 OpenAI 兼容的 chat/completions 调用，返回文本内容。"""
    payload = json.dumps({
        "model": str(cfg.get("ai_model") or DEFAULT_MODEL),
        "messages": messages,
        "temperature": 0.2,
        "max_tokens": 1600,
    }, ensure_ascii=False).encode("utf-8")
    status, body, _hdrs, err = http_request(
        "POST", endpoint(cfg),
        headers={"Content-Type": "application/json",
                 "Authorization": f"Bearer {str(cfg.get('ai_api_key') or '').strip()}"},
        data=payload, timeout=TIMEOUT_SECONDS,
        transport=cfg.get("transport", "auto"),
        insecure_tls=bool(cfg.get("insecure_tls", False)))
    if status == 0:
        raise RuntimeError(f"连不上 AI 接口：{err}")
    text = body.decode("utf-8", "replace") if body else ""
    if status >= 400:
        raise RuntimeError(f"AI 接口回 {status}：{text[:200]}")
    try:
        data = json.loads(text)
        return data["choices"][0]["message"]["content"] or ""
    except Exception:                        # noqa: BLE001
        raise RuntimeError(f"AI 返回的不是 chat/completions 格式：{text[:200]}") from None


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

    # -- 读 ----------------------------------------------------------------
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

    def status(self) -> dict:
        with self._lock:
            return {"at": self._at or None, "error": self._err,
                    "count": len(self._targets), "busy": self._busy}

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

    def refresh(self, cards: Dict[str, dict], now: float, wait: bool = False) -> bool:
        """到期就问一次。`wait=False` 时在后台线程里问，绝不卡住定价那一拍。"""
        ok, why = configured(self.cfg)
        if not ok:
            with self._lock:
                self._err = why
            return False
        if not cards:
            return False
        if not self.due(now):
            return False
        if wait:
            return self._ask(cards, now)
        with self._lock:
            if self._busy:
                return False
            self._busy = True
        threading.Thread(target=self._ask_bg, args=(dict(cards), now),
                         name="pricing-ai", daemon=True).start()
        return True

    def _ask_bg(self, cards, now) -> None:
        try:
            self._ask(cards, now)
        except Exception as e:               # noqa: BLE001
            self.log.warn(f"AI 决策失败（用系统档位继续）: {e}")
        finally:
            with self._lock:
                self._busy = False

    def _ask(self, cards: Dict[str, dict], now: float) -> bool:
        with self._lock:
            self._busy = True
            self._tried = now
        try:
            text = self._send(self.cfg, build_messages(self.cfg, cards))
            got = parse(text, cards)
            if not got:
                raise RuntimeError("返回里没有可用的决策（不是 JSON / 没认得模型）")
        except Exception as e:               # noqa: BLE001
            with self._lock:
                self._err = str(e)[:200]
            self.log.warn(f"AI 决策失败（回落到系统档位）: {e}")
            return False
        finally:
            with self._lock:
                self._busy = False
        with self._lock:
            self._err = ""
            self._at = now
            self._targets = {m: Target(m, pct, why, now) for m, (pct, why) in got.items()}
        self.log.info(f"AI 决策：{len(got)} 个模型的目标折扣已更新"
                      f"（模型 {self.cfg.get('ai_model') or '—'}）")
        return True


def test_connection(cfg: dict) -> dict:
    """界面上「测一下」：问一句最小的请求，确认 key / 地址 / 模型名对得上。"""
    ok, why = configured(cfg)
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
            "endpoint": endpoint(cfg)}


__all__ = ["Planner", "Target", "configured", "objective", "build_messages",
           "parse", "call", "test_connection", "endpoint"]
