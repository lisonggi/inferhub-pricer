# -*- coding: utf-8 -*-
"""跨轮记忆：每条记录一个有名字的类型。

以前 `state.json` 是九个无主命名空间，形状靠约定、过期规则散在三个文件里
（`NOBOOK_TTL` / `SWAP_TTL` / `SLOT_TTL`），引擎里十几处 `setdefault(...).get(...)`，
删一个键就静默丢一份学习状态。

现在每条记录自己知道三件事：怎么序列化、什么时候过期、怎么读：

    SlotRecord      我到底挂出了几家（双向差分实测的结果）
    SwapRecord      一次改价的「改前簿 / 改后簿」（双向差分的原料）
    ZeroStrikes     连续几次"两条等式都在 0 上对上"（才敢认 0）
    NobookRecord    连续几轮"簿里没我"
    ModelRecord     我最后一次下发的价格（冷却、回读校验用）
    ManualRecord    用户亲手定的价（锁定期内引擎不覆盖）
    RecheckRecord   让平台重新探测账号的节奏（退避）

`Store(state)` 是这些记录在 state 上的类型化视图；过期清理集中在 `prune()`。

注意：`state["paused"]` 归 `pause.py` 的 `PauseStore`（停售那套规则在那里），
不在这里，避免两份。
"""
from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Dict, List, Optional

from .sensing import SLOT_MAX_TTL, SLOT_TTL, SWAP_MIN_AGE, SWAP_TTL

NOBOOK_TTL = 6 * 3600        # "没挂出去"的记忆最多留这么久（太久没确认就退回正常比价）
MANUAL_LOCK_SECONDS = 15 * 60   # 手动改价的锁定时长：这段时间引擎不覆盖你定的价


def _f(value) -> Optional[float]:
    if value in (None, ""):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _i(value) -> Optional[int]:
    if value in (None, ""):
        return None
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return None


def _dict(rec) -> dict:
    return rec if isinstance(rec, dict) else {}


# ---------------------------------------------------------------------------
# 供给实测
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class SlotRecord:
    """这个模型我到底挂出了几家（唯一可信口径）。"""

    model: str
    k: int                       # 我的有效供给（能卖的账号数），0 也是真值
    tier_units: int              # 我这一档一共几家（含对手）
    since: float                 # 什么时候测出来的
    method: str = ""             # 怎么测的：swap / swap-zero / routable0 …

    def age(self, now: float) -> float:
        return max(0.0, float(now) - float(self.since or 0.0))

    def stale(self, now: float) -> bool:
        """陈旧：只做标记，继续用（额度会变，但旧值比没有好）。"""
        return self.age(now) > SLOT_TTL

    def expired(self, now: float) -> bool:
        """太旧：彻底不采信。"""
        return self.age(now) > SLOT_MAX_TTL

    def to_dict(self) -> dict:
        return {"k": self.k, "cnt": self.tier_units, "ts": self.since, "method": self.method}

    @classmethod
    def from_dict(cls, model: str, d: Optional[dict]) -> Optional["SlotRecord"]:
        d = _dict(d)
        k = _i(d.get("k"))
        if k is None:
            return None
        return cls(model=model, k=k, tier_units=int(_i(d.get("cnt")) or 0),
                   since=float(_f(d.get("ts")) or 0.0), method=str(d.get("method") or ""))


@dataclass(frozen=True)
class SwapRecord:
    """一次改价的改前/改后簿 —— 双向差分把「我几家」精确算出来的原料。"""

    model: str
    p0: float                    # 改前价
    p1: float                    # 改后价
    c00: int                     # 改前：p0 那一档几家
    c10: int                     # 改前：p1 那一档几家
    since: float

    def readable(self, now: float) -> bool:
        """公开簿 40~60 秒才刷新 —— 太早读会把自己的改价读成"对手跑了"。"""
        return float(now) - float(self.since or 0.0) >= SWAP_MIN_AGE

    def expired(self, now: float) -> bool:
        return float(now) - float(self.since or 0.0) > SWAP_TTL

    def to_dict(self) -> dict:
        return {"p0": self.p0, "p1": self.p1, "c00": self.c00, "c10": self.c10, "ts": self.since}

    @classmethod
    def from_dict(cls, model: str, d: Optional[dict]) -> Optional["SwapRecord"]:
        d = _dict(d)
        p0, p1 = _f(d.get("p0")), _f(d.get("p1"))
        if not p0 or not p1:
            return None
        return cls(model=model, p0=p0, p1=p1, c00=int(_i(d.get("c00")) or 0),
                   c10=int(_i(d.get("c10")) or 0), since=float(_f(d.get("ts")) or 0.0))


@dataclass(frozen=True)
class NobookRecord:
    """连续几轮"我比最低价还便宜、簿里却没有我这一档"（= 平台没挂我的单）。"""

    model: str
    on: bool = False
    streak: int = 0
    since: float = 0.0

    def expired(self, now: float) -> bool:
        return float(now) - float(self.since or 0.0) > NOBOOK_TTL

    def to_dict(self) -> dict:
        return {"on": self.on, "streak": self.streak, "ts": self.since}

    @classmethod
    def from_dict(cls, model: str, d: Optional[dict]) -> "NobookRecord":
        d = _dict(d)
        return cls(model=model, on=bool(d.get("on")), streak=int(_i(d.get("streak")) or 0),
                   since=float(_f(d.get("ts")) or 0.0))


# ---------------------------------------------------------------------------
# 我最后一次下发的价格
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class ModelRecord:
    """我上次给这个模型定的价（冷却 + 回读校验用）。"""

    model: str
    pct_off: Optional[float] = None
    price: Optional[float] = None
    since: float = 0.0
    reason: str = ""
    slug: str = ""
    uuid: str = ""
    verify_fail: Optional[float] = None      # 回读不一致的时间（有值 = 上次没生效）

    def cooldown_left(self, now: float, cooldown: float) -> int:
        """冷却还剩几秒（0 = 已经可以改价）。"""
        if not cooldown or not self.since:
            return 0
        left = float(cooldown) - (float(now) - float(self.since))
        return int(left) if left > 0 else 0

    def to_dict(self) -> dict:
        out = {"pct_off": self.pct_off, "price": self.price, "ts": self.since,
               "reason": self.reason, "slug": self.slug, "uuid": self.uuid}
        if self.verify_fail is not None:
            out["verify_fail"] = self.verify_fail
        return out

    @classmethod
    def from_dict(cls, model: str, d: Optional[dict]) -> Optional["ModelRecord"]:
        d = _dict(d)
        if not d:
            return None
        return cls(model=model, pct_off=_f(d.get("pct_off")), price=_f(d.get("price")),
                   since=float(_f(d.get("ts")) or 0.0), reason=str(d.get("reason") or ""),
                   slug=str(d.get("slug") or ""), uuid=str(d.get("uuid") or ""),
                   verify_fail=_f(d.get("verify_fail")))


@dataclass(frozen=True)
class ManualRecord:
    """用户亲手定的价：锁定期内引擎不覆盖它。

    为什么需要这条：手动改价是用户的一次判断（试试这个价 / 临时压一下），
    下一轮立刻被档位锚点覆盖掉，是最让人火大的一种"自动化"。锁定到期自动回到档位；
    换档位 = 一条新指令，立刻解锁。
    """

    model: str
    pct_off: float
    since: float = 0.0
    until: float = 0.0

    def left(self, now: float) -> float:
        return max(0.0, float(self.until or 0.0) - float(now))

    def expired(self, now: float) -> bool:
        return self.left(now) <= 0.0

    def to_dict(self) -> dict:
        return {"pct": self.pct_off, "ts": self.since, "until": self.until}

    @classmethod
    def from_dict(cls, model: str, d: Optional[dict]) -> Optional["ManualRecord"]:
        d = _dict(d)
        pct = _f(d.get("pct"))
        if pct is None:
            return None
        return cls(model=model, pct_off=pct, since=float(_f(d.get("ts")) or 0.0),
                   until=float(_f(d.get("until")) or 0.0))


@dataclass(frozen=True)
class RecheckRecord:
    """让平台重新探测账号的节奏：有证据才探，连续空转就退避。"""
    slug: str
    since: float = 0.0
    target: str = "recoverable"
    probed: int = 0
    recovered: int = 0
    idle: int = 0                # 连续多少次一个都没恢复

    def every(self, minutes: float) -> float:
        """两次探测之间至少隔多久（秒）：空转一次翻倍，最多 4 倍。"""
        return float(minutes) * 60 * min(4.0, 2.0 ** min(2, max(0, int(self.idle))))

    def due(self, now: float, minutes: float) -> bool:
        if minutes <= 0:
            return False
        return (float(now) - float(self.since or 0.0)) >= self.every(minutes)

    def next(self, recovered: int, probed: int, ts: float,
             target: Optional[str] = None) -> "RecheckRecord":
        idle = 0 if recovered else int(self.idle) + 1
        return replace(self, since=ts, probed=int(probed), recovered=int(recovered),
                       idle=idle, target=str(target or self.target))

    def to_dict(self) -> dict:
        return {"ts": self.since, "target": self.target, "probed": self.probed,
                "recovered": self.recovered, "idle": self.idle}

    @classmethod
    def from_dict(cls, slug: str, d: Optional[dict]) -> Optional["RecheckRecord"]:
        d = _dict(d)
        if not d:
            return None
        return cls(slug=slug, since=float(_f(d.get("ts")) or 0.0),
                   target=str(d.get("target") or "recoverable"),
                   probed=int(_i(d.get("probed")) or 0),
                   recovered=int(_i(d.get("recovered")) or 0),
                   idle=int(_i(d.get("idle")) or 0))


# ---------------------------------------------------------------------------
# 类型化视图
# ---------------------------------------------------------------------------
class Ledger:
    """我自己的成交流水（append-only）。

    用来回答"我这个模型到底还能不能卖动" —— 平台没有这个字段，只有流水。
    key 名沿用历史格式（`sales` / `sales_count` / `sales_recent` / `sales_watermark`），
    换布局会让线上已有的几万条流水作废（watermark 归零 -> 重新翻页 -> 重复计数）。
    """

    def __init__(self, by_model: Optional[Dict[str, float]] = None,
                 counts: Optional[Dict[str, int]] = None,
                 recent: Optional[List[list]] = None,
                 watermark: float = 0.0,
                 last_id: int = 0,
                 amounts: Optional[Dict[str, float]] = None,
                 since: float = 0.0) -> None:
        self.by_model: Dict[str, float] = dict(by_model or {})
        self.counts: Dict[str, int] = dict(counts or {})
        self.recent: List[list] = list(recent or [])
        self.watermark: float = float(watermark or 0.0)
        # 平台每条流水都有一个递增的 id —— 这才是**精确**的去重键。
        # 按页码翻页时新成交会把旧行往下挤，同一行可能被两页各读到一次；
        # 记下"已消费的最大 id"，重复读到就不会重复计数。
        self.last_id: int = int(last_id or 0)
        # 每个模型累计给我赚了多少（USD）。平台没有"按模型的收入"接口，
        # 只能从流水里逐行累加 —— 所以口径是"自本机开始记录流水起"。
        self.amounts: Dict[str, float] = dict(amounts or {})
        self.since: float = float(since or 0.0)


    def add(self, ts: float, model: str, amount: Optional[float] = None,
            row_id=None) -> None:
        """记一笔成交：最后一次成交时间取 max，笔数 +1，水位/id 抬高，收入累加。"""
        self.by_model[model] = max(float(self.by_model.get(model, 0.0)), float(ts))
        self.counts[model] = int(self.counts.get(model, 0)) + 1
        self.recent.append([float(ts), str(model)])
        self.watermark = max(self.watermark, float(ts))
        rid = _i(row_id)
        if rid is not None:
            self.last_id = max(self.last_id, int(rid))
        if amount:
            self.amounts[model] = round(float(self.amounts.get(model, 0.0)) + float(amount), 6)
            if not self.since:
                self.since = float(ts)

    def trim(self, keep: int) -> "Ledger":
        """只留最近 keep 笔（否则状态文件会无限长大）。"""
        self.recent.sort(key=lambda item: item[0])
        if keep > 0:
            self.recent = self.recent[-int(keep):]
        return self

    def window(self, now: float, seconds: float) -> Dict[str, int]:
        """最近 seconds 秒里，每个模型成交了几笔。"""
        out: Dict[str, int] = {}
        for ts, model in self.recent:
            if float(now) - float(ts) <= float(seconds):
                out[model] = out.get(model, 0) + 1
        return out

    def to_dict(self) -> dict:
        return {"sales": self.by_model, "sales_count": self.counts,
                "sales_recent": self.recent, "sales_watermark": self.watermark,
                "sales_last_id": self.last_id, "sales_amounts": self.amounts,
                "sales_since": self.since}

    @classmethod
    def from_dict(cls, d: Optional[dict]) -> "Ledger":
        d = _dict(d)
        by_model = {str(k): float(v) for k, v in _dict(d.get("sales")).items()
                    if _f(v) is not None}
        counts = {str(k): int(_i(v) or 0) for k, v in _dict(d.get("sales_count")).items()}
        recent = [[float(t), str(m)] for t, m in (d.get("sales_recent") or [])
                  if isinstance(t, (int, float)) and m]
        return cls(by_model=by_model, counts=counts, recent=recent,
                   watermark=float(_f(d.get("sales_watermark")) or 0.0),
                   last_id=int(_i(d.get("sales_last_id")) or 0),
                   amounts={str(k): float(v)
                            for k, v in _dict(d.get("sales_amounts")).items()
                            if _f(v) is not None},
                   since=float(_f(d.get("sales_since")) or 0.0))


class Store:
    """state 上的类型化视图。记录形状与过期规则只有这里知道。"""

    SUPPLY = "supply"

    def __init__(self, state: Optional[dict]):
        self.state = state if isinstance(state, dict) else {}

    # -- 底层 ------------------------------------------------------------
    def _read(self, key: str) -> dict:
        value = self.state.get(key)
        return value if isinstance(value, dict) else {}

    def _write(self, key: str) -> dict:
        value = self.state.get(key)
        if not isinstance(value, dict):
            value = {}
            self.state[key] = value
        return value

    def _supply_read(self, name: str) -> dict:
        value = self._read(self.SUPPLY).get(name)
        return value if isinstance(value, dict) else {}

    def _supply_write(self, name: str) -> dict:
        supply = self._write(self.SUPPLY)
        value = supply.get(name)
        if not isinstance(value, dict):
            value = {}
            supply[name] = value
        return value

    # -- 供给实测 --------------------------------------------------------
    def slot(self, model: str, now: float) -> Optional[SlotRecord]:
        raw = self._supply_read("slots")
        rec = SlotRecord.from_dict(model, raw.get(model))
        if rec is not None and rec.expired(now):
            raw.pop(model, None)
            return None
        return rec

    def put_slot(self, rec: SlotRecord) -> None:
        self._supply_write("slots")[rec.model] = rec.to_dict()

    def drop_slot(self, model: str) -> None:
        self._supply_read("slots").pop(model, None)

    # -- 改前/改后簿 -----------------------------------------------------
    def swap(self, model: str, now: float) -> Optional[SwapRecord]:
        raw = self._supply_read("swap")
        rec = SwapRecord.from_dict(model, raw.get(model))
        if rec is not None and rec.expired(now):
            raw.pop(model, None)
            return None
        return rec

    def put_swap(self, rec: SwapRecord) -> None:
        self._supply_write("swap")[rec.model] = rec.to_dict()

    def drop_swap(self, model: str) -> None:
        self._supply_read("swap").pop(model, None)

    # -- k = 0 的连续确认 -------------------------------------------------
    def zero(self, model: str) -> int:
        return int(_i(_dict(self._supply_read("zero").get(model)).get("n")) or 0)

    def bump_zero(self, model: str, now: float) -> int:
        strikes = self.zero(model) + 1
        self._supply_write("zero")[model] = {"n": strikes, "ts": now}
        return strikes

    def drop_zero(self, model: str) -> None:
        self._supply_read("zero").pop(model, None)

    # -- 簿里没我 --------------------------------------------------------
    def nobook(self, model: str, now: float) -> NobookRecord:
        rec = NobookRecord.from_dict(model, self._supply_read("nobook").get(model))
        if rec.expired(now):
            return NobookRecord(model=model)          # 太久没确认 -> 退回正常比价
        return rec

    def put_nobook(self, rec: NobookRecord) -> None:
        self._supply_write("nobook")[rec.model] = rec.to_dict()

    # -- 我上次的价 ------------------------------------------------------
    def model(self, model: str) -> Optional[ModelRecord]:
        return ModelRecord.from_dict(model, self._read("models").get(model))

    def put_model(self, rec: ModelRecord) -> None:
        self._write("models")[rec.model] = rec.to_dict()

    def verify_ok(self, model: str) -> None:
        rec = self.model(model)
        if rec is not None and rec.verify_fail is not None:
            self.put_model(replace(rec, verify_fail=None))

    def verify_failed(self, model: str, now: float) -> None:
        """平台没收下这次改价：清掉冷却时间戳（下一轮立刻重试），留下标记。"""
        rec = self.model(model)
        if rec is not None:
            self.put_model(replace(rec, since=0.0, verify_fail=float(now)))

    # -- 平台重新探测账号的节奏 -------------------------------------------
    def recheck(self, slug: str) -> Optional[RecheckRecord]:
        return RecheckRecord.from_dict(slug, self._read("recheck").get(slug))

    def put_recheck(self, rec: RecheckRecord) -> None:
        self._write("recheck")[rec.slug] = rec.to_dict()

    def recheck_last(self) -> Optional[RecheckRecord]:
        recs = [self.recheck(slug) for slug in self._read("recheck")]
        recs = [r for r in recs if r is not None]
        return max(recs, key=lambda r: r.since) if recs else None

    # -- 在线估计（形状归 estimate.py，这里只持有命名空间）------------------
    def estimate_raw(self, model: str) -> Optional[dict]:
        raw = self._read("estimate").get(model)
        return raw if isinstance(raw, dict) else None

    def estimates(self) -> Dict[str, dict]:
        """所有模型的在线估计（换档位时要把它们的学习待办一起清掉）。"""
        return {str(k): v for k, v in self._read("estimate").items()
                if isinstance(v, dict)}

    def put_estimate(self, model: str, rec: dict) -> None:
        self._write("estimate")[model] = rec

    # -- 我自己的成交流水 --------------------------------------------------
    def ledger(self) -> "Ledger":
        return Ledger.from_dict(self._read(self.SUPPLY))

    def put_ledger(self, ledger: "Ledger") -> None:
        self._write(self.SUPPLY).update(ledger.to_dict())

    # -- 手动锁（用户亲手定的价）-------------------------------------------
    def manual(self, model: str, now: float) -> Optional[ManualRecord]:
        raw = self._read("manual")
        rec = ManualRecord.from_dict(model, raw.get(model))
        if rec is not None and rec.expired(now):
            raw.pop(model, None)               # 过期就顺手清掉（不留垃圾）
            return None
        return rec

    def put_manual(self, rec: ManualRecord) -> None:
        self._write("manual")[rec.model] = rec.to_dict()

    def drop_manual(self, model: str) -> None:
        self._read("manual").pop(model, None)

    def drop_all_manual(self) -> int:
        raw = self._read("manual")
        n = len(raw)
        raw.clear()
        return n

    # -- 档位（卖法）的版本号：换了档位 = 一条新指令 -------------------------
    # 为什么要版本号而不是比字符串：用户可能把档位切走再切回来（"再试一次"），
    # 或者在同一档上点一下表示"重新开始"。比字符串会把这种意图当成"没变化"。
    def strategy_rev(self) -> int:
        return int(_i(self._read("meta").get("strategy_rev")) or 0)

    def bump_strategy_rev(self) -> int:
        meta = self._write("meta")
        meta["strategy_rev"] = self.strategy_rev() + 1
        return int(meta["strategy_rev"])

    def strategy_seen(self) -> Optional[dict]:
        mark = self._read("meta").get("strategy_seen")
        return mark if isinstance(mark, dict) else None

    def put_strategy_seen(self, rev: int, value: str) -> None:
        self._write("meta")["strategy_seen"] = {"rev": int(rev), "value": str(value)}

    # -- 轮次与行情缓存 ----------------------------------------------------
    def round_no(self) -> int:
        return int(_i(self._read("meta").get("round_no")) or 0)

    def bump_round(self) -> int:
        value = self.round_no() + 1
        self._write("meta")["round_no"] = value
        return value

    def market_cache(self) -> dict:
        cache = self._read("meta").get("market_cache")
        return cache if isinstance(cache, dict) else {}

    def put_market_cache(self, payload: dict) -> None:
        self._write("meta")["market_cache"] = payload

    # -- 自动校准的节奏 ----------------------------------------------
    PROBE = "probe"

    def probe_last(self, model: str) -> float:
        """这个模型上一次自动校准是什么时候（0 = 从没测过）。"""
        return float(_f(self._read(self.PROBE).get(model)) or 0.0)

    def put_probe(self, model: str, ts: float) -> None:
        self._write(self.PROBE)[model] = float(ts)

    # -- 集中清理 --------------------------------------------------------
    def prune(self, now: float) -> int:
        """清掉所有过期记录，返回清了几条（每轮跑一次，状态文件不会越滚越大）。"""
        removed = 0
        for name, record in (("swap", SwapRecord.from_dict), ("slots", SlotRecord.from_dict)):
            raw = self._supply_read(name)
            for model in list(raw):
                rec = record(model, raw.get(model))
                if rec is not None and rec.expired(now):
                    raw.pop(model, None)
                    removed += 1
        raw = self._supply_read("nobook")
        for model in list(raw):
            if NobookRecord.from_dict(model, raw.get(model)).expired(now):
                raw.pop(model, None)
                removed += 1
        probes = self._read(self.PROBE)          # 自动校准的节奏记录：一周以前的没用了
        for model in list(probes):
            if float(_f(probes.get(model)) or 0.0) < now - 7 * 24 * 3600:
                probes.pop(model, None)
                removed += 1
        manual = self._read("manual")             # 过期的手动锁没用了（引擎读的时候也会清）
        for model in list(manual):
            rec = ManualRecord.from_dict(model, manual.get(model))
            if rec is None or rec.expired(now):
                manual.pop(model, None)
                removed += 1
        return removed
