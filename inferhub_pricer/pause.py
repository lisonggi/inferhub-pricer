# -*- coding: utf-8 -*-
"""停售：记录、恢复判定、停售行的形状。

为什么要有这个模块：同一条规则（「市场主力价往回抬一格，或者停售时长到了，就恢复竞价」；
「一直停」只认手动恢复，市场回升也不自动开）
以前写在两个地方 —— 引擎里一份、控制台后台探测里一份，公式一样、中文说明两份、
阈值还被前端抄了第三份。改一次要改三处，测试也要写两遍。

现在这条规则只有这里一份。调用方要学的东西就三样：

    PauseStore(state)                # 停售记录存在 state["paused"] 里
    should_resume(rec, ref_pct, now) # -> (要不要恢复, 一句人话)
    row_fields(rec, ref_pct)         # 停售行要显示的数据
    status_text(rec, ref_pct, now)   # 停售行那一句说明

「平台说这个模型不在本套餐里」（404 not served）是永久条件：`mark_not_served()` 记进
`rec.blocked`，之后 `should_resume()` 永远返回 False —— 不再每轮重试，只保留手动恢复。

阈值（RECOVER_PP）也归这里，界面上不再自己写 0.1。
"""
from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Dict, Iterable, List, Optional, Tuple

from .price import fmt

# ---- 规则常数（不是用户设置；用户只选"停多久"）---------------------------
RECOVER_PP = 0.1        # 市场主力价往回抬一格（0.1pp）就算回升 —— 折扣的步进就是 0.1
DEFAULT_PAUSE_MINUTES = 3   # 没指定时长时停多久（分钟）。until=0 = 一直停，只能手动恢复

# 平台说「这个模型不在本套餐里」（404 not served）时的说明。
# 这是永久状态：自动恢复会一直失败（实测每 20 秒刷 4 条 error、记录永远删不掉），
# 所以记进 blocked，只保留「手动恢复」这一条路（换套餐后点一下就行）。
BLOCKED_NOT_SERVED = "本账号套餐不提供这个模型（平台 404 not served），已停止自动恢复"


@dataclass(frozen=True)
class PauseRecord:
    """一条停售记录。"""

    model: str
    slug: str
    uuid: str
    since: float                  # 什么时候停的
    until: float                  # 什么时候自动恢复；0 = 一直停（等我手动恢复）
    ref_pct: Optional[float]      # 停售那一刻的市场主力价（折扣 %）
    blocked: str = ""             # 非空 = 自动恢复被平台永久拒绝（如"不在本套餐里"），只能手动恢复

    # -- 序列化 ----------------------------------------------------------
    def to_dict(self) -> dict:
        out = {"ts": self.since, "until": self.until, "refPct": self.ref_pct,
               "slug": self.slug, "uuid": self.uuid}
        if self.blocked:
            out["blocked"] = self.blocked
        return out

    @classmethod
    def from_dict(cls, model: str, d: Optional[dict]) -> Optional["PauseRecord"]:
        if not isinstance(d, dict):
            return None
        return cls(model=model,
                   slug=str(d.get("slug") or ""),
                   uuid=str(d.get("uuid") or ""),
                   since=float(d.get("ts") or 0.0),
                   until=float(d.get("until") or 0.0),
                   ref_pct=None if d.get("refPct") is None else float(d["refPct"]),
                   blocked=str(d.get("blocked") or ""))

    # -- 读 --------------------------------------------------------------
    def expired(self, now: float) -> bool:
        """到点了没？until=0 表示一直停，永远不算到期。"""
        return bool(self.until) and self.until <= now

    def gained_pp(self, ref_pct: Optional[float]) -> Optional[float]:
        """市场回来多少 pp（>0 = 对手把价抬回去了 = 好事）。"""
        if self.ref_pct is None or ref_pct is None:
            return None
        return float(self.ref_pct) - float(ref_pct)

    def need_pp(self, ref_pct: Optional[float]) -> Optional[float]:
        """还差多少 pp 才算回升。"""
        gained = self.gained_pp(ref_pct)
        if gained is None:
            return None
        return max(0.0, RECOVER_PP - gained)

    def ready(self, ref_pct: Optional[float]) -> bool:
        gained = self.gained_pp(ref_pct)
        return gained is not None and gained >= RECOVER_PP - 1e-9


def _gain_phrase(gained: float) -> str:
    """把"市场回来多少 pp"说成一句人话（判定与停售行共用，只此一份）。"""
    if gained > 0:
        return (f"只回来 {gained:.1f}pp，还差 {max(0.0, RECOVER_PP - gained):.1f}pp"
                if gained < RECOVER_PP - 1e-9
                else f"回来了 {gained:.1f}pp")
    if gained == 0:
        return f"市场没动，还差 {RECOVER_PP:.1f}pp 才算回升"
    return f"市场还更便宜了 {abs(gained):.1f}pp"


def _market_phrase(gained: Optional[float]) -> str:
    """「一直停」时只播报行情，不许出现"还差多少才算回升"这种暗示自动恢复的话。"""
    if gained is None:
        return "市场主力价还没读出来"
    if gained > 0:
        return f"市场回升了 {gained:.1f}pp"
    if gained == 0:
        return "市场没动"
    return f"市场还更便宜了 {abs(gained):.1f}pp"


def should_resume(rec: Optional[PauseRecord], ref_pct: Optional[float],
                  now: float) -> Tuple[bool, str]:
    """这个停售的模型现在该不该恢复竞价？返回 (要不要, 一句人话)。

    三条判定：
      0) **「一直停」（until=0）只认手动恢复** —— 市场回升也不自动动。
         界面上写的就是"一直停（你手动恢复）"，自动恢复会和它自相矛盾
         （2026-12-02 线上：设了一直停，25 秒后"市场回升 0.3pp"就自己解开，
          用户再设一次又解开，看起来就是"总是自动解开"）。
      1) 市场主力价往回抬了（对手的自动程序把价抬回去了）
      2) 停售时长到了（市场没回来也总比一直不卖好）
    「平台说本账号不提供这个模型」（rec.blocked）**一条都不认** —— 重试只会一直失败。
    """
    if rec is None:
        return False, "没有停售记录"
    if rec.blocked:
        return False, rec.blocked
    if not rec.until:
        gained = rec.gained_pp(ref_pct)
        tail = "" if gained is None else f"（{_market_phrase(gained)}）"
        return False, f"一直停：等你手动恢复{tail}"
    if rec.ready(ref_pct):
        return True, (f"市场主力价从 {fmt(float(rec.ref_pct), 1)}% 回到 "
                      f"{fmt(float(ref_pct), 1)}%（对手抬回去了 "
                      f"{float(rec.gained_pp(ref_pct) or 0):.1f}pp）")
    if rec.expired(now):
        return True, "停售时长到了，先恢复竞价"
    if ref_pct is None or rec.ref_pct is None:
        return False, "市场主力价还没读出来，再等一会儿"
    return False, (f"市场还没回来：主力价 {fmt(float(ref_pct), 1)}%，"
                   f"{_gain_phrase(float(rec.gained_pp(ref_pct) or 0.0))}")


def mark_not_served(rec: PauseRecord) -> PauseRecord:
    """平台说这个模型不在本套餐里：记下来，停止自动恢复（文案只此一份）。

    返回新记录（dataclass 是 frozen 的）；调用方负责 store.put(...) 落盘。
    """
    return replace(rec, blocked=BLOCKED_NOT_SERVED)


def status_text(rec: PauseRecord, ref_pct: Optional[float], now: float) -> str:
    """停售行上那句人话（带倒计时与恢复进度）。"""
    if rec.blocked:
        return f"已停售 · {rec.blocked}"
    if not rec.until:
        # 一直停：只播报行情，不出现"正在恢复 / 还差多少"这种暗示自动恢复的话
        gained = rec.gained_pp(ref_pct)
        head = "已停售 · 一直停（你手动恢复）"
        return head if gained is None else f"{head} · {_market_phrase(gained)}"
    if rec.ready(ref_pct):
        return "市场回升了，正在恢复竞价"
    left = int(max(0.0, rec.until - now))
    head = f"已停售 · 还有 {left // 60} 分 {left % 60} 秒"
    gained = rec.gained_pp(ref_pct)
    if gained is None:
        return f"{head} · 等对手的自动程序把价抬回去"
    return f"{head} · {_gain_phrase(float(gained))}"


def row_fields(rec: PauseRecord, ref_pct: Optional[float]) -> dict:
    """停售行要带的字段（界面直接用，不再自己算阈值）。"""
    return {
        "pauseUntil": rec.until or None,
        "pauseRefPct": rec.ref_pct,
        "pauseGainedPp": _round(rec.gained_pp(ref_pct)),
        "pauseNeedPp": _round(rec.need_pp(ref_pct)),
        # 「一直停」永远不算 ready —— 它不会自动恢复，界面也不许写"恢复中"
        "pauseReady": bool(rec.until) and rec.ready(ref_pct),
        "pauseBlocked": rec.blocked or None,
    }


def cleared_fields() -> dict:
    """恢复竞价后要把停售字段清空 —— 同一份清单，别在两处各写一遍。"""
    return {"pauseUntil": None, "pauseRefPct": None, "pauseGainedPp": None,
            "pauseNeedPp": None, "pauseReady": None, "pauseBlocked": None}


def _round(v: Optional[float]) -> Optional[float]:
    return None if v is None else round(float(v), 2)


class PauseStore:
    """state["paused"] 上的类型化视图。记录形状只有这里知道。"""

    KEY = "paused"

    def __init__(self, state: dict):
        self.state = state if state is not None else {}

    # -- 底层 ------------------------------------------------------------
    def _raw(self) -> Dict[str, dict]:
        raw = self.state.setdefault(self.KEY, {})
        return raw if isinstance(raw, dict) else {}

    # -- 读 --------------------------------------------------------------
    def get(self, model: str) -> Optional[PauseRecord]:
        return PauseRecord.from_dict(model, self._raw().get(model))

    def models(self) -> List[str]:
        return sorted(self._raw())

    def items(self) -> List[Tuple[str, PauseRecord]]:
        """快照式迭代：调用方可以在循环里 drop。"""
        out = []
        for model in self.models():
            rec = self.get(model)
            if rec is not None:
                out.append((model, rec))
        return out

    def __len__(self) -> int:
        return len(self._raw())

    def __bool__(self) -> bool:
        return len(self) > 0

    # -- 写 --------------------------------------------------------------
    def put(self, rec: PauseRecord) -> None:
        self._raw()[rec.model] = rec.to_dict()

    def drop(self, model: str) -> Optional[PauseRecord]:
        rec = self.get(model)
        self._raw().pop(model, None)
        return rec
