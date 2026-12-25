# -*- coding: utf-8 -*-
"""跨轮记忆：每条记录一个有名字的类型。

以前 `state.json` 是九个无主命名空间，形状靠约定、过期规则散在三个文件里，
引擎里十几处 `setdefault(...).get(...)`，删一个键就静默丢一份学习状态。

现在每条记录自己知道三件事：怎么序列化、什么时候过期、怎么读：

    ModelRecord     我最后一次下发的价格（回读校验、去重用）
    ManualRecord    用户亲手定的价（锁定期内引擎不覆盖）
    RecheckRecord   让平台重新探测账号的节奏（退避）

`Store(state)` 是这些记录在 state 上的类型化视图；过期清理集中在 `prune()`。

注意：
  · `state["paused"]` 归 `pause.py` 的 `PauseStore`（停售那套规则在那里），不在这里。
  · 我自己的成交流水仍然放在 `state["supply"]` 下 —— 这是历史键名，改名字会让
    水位（watermark）归零、把已有几万笔流水重新算一遍，所以键名不动。
    `prune()` 会顺手清掉老版本留在 `state["supply"]` 里的供给实测记录
    （slots / swap / zero / nobook）。
"""
from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Dict, List, Optional, Tuple

MANUAL_LOCK_SECONDS = 15 * 60   # 手动改价的锁定时长：这段时间引擎不覆盖你定的价
LEDGER_STATE_KEY = "supply"     # 历史键名（成交流水住在这里），不要改
# 老版本放在 state["supply"] 里、现在已经没用的子命名空间（一次性清理）
DEAD_SUPPLY_KEYS = ("slots", "swap", "zero", "nobook")
LEDGER_KEYS = ("sales", "sales_count", "sales_recent", "sales_watermark",
               "sales_last_id", "sales_amounts", "sales_since")
# 收入速率的起点：上一次运行时的累计收入 + 时刻（见 engine._income_delta）
INCOME_STATE_KEY = "income"
# 自我学习：每个价位上我的实测成交（曝光小时数 / 成交笔数），见 learning.py
LEARNING_STATE_KEY = "learning"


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
# 我最后一次下发的价格
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class ModelRecord:
    """我上次给这个模型定的价（回读校验 + 去重用）。"""

    model: str
    pct_off: Optional[float] = None
    price: Optional[float] = None
    since: float = 0.0
    reason: str = ""
    slug: str = ""
    uuid: str = ""
    verify_fail: Optional[float] = None      # 回读不一致的时间（有值 = 上次没生效）
    # 连续回读不一致的次数（成功一次就清零）。第一次不一致允许**立刻重试一次**
    # （2026-12-01：平台整批把价重置回 50%，要马上改回来）；连续两次都对不上，
    # 说明平台根本不收这个价 —— 再每拍重发就是空烧额度（2026-12-07 线上）。
    verify_fails: int = 0
    # 最近写入过的价（新的在前，最多 4 个）。额度抽干 / 平台还没刷新时平台不发布新价，
    # 簿里还留着我**上一轮**的价 —— 只记住最后一个价是认不出那一档的。
    prev_pcts: Tuple[float, ...] = ()
    # 写这次价之前，簿里"目标那个价位"已经有几家（不含我）。
    # 下一拍拿它和簿里的人数一比就知道平台有没有把我这一块挂到新价上：
    # 涨了 ≈ 我这一整块 = 已经挂上；没变 = 还是那批同价对手，我这一块还在旧价上。
    # （2026-12-02 线上：这一条没记住，主力档 67.8% ↔ 50.1% 16 秒一个来回。）
    tier: Optional[int] = None
    # 这个模型上**实际挂出去**的我的账号数（观察值，不是账号池的全局在售数）：
    # 平台按模型/账号分批生效，一个模型可能只挂出去一部分号（2026-12-25 线上
    # `cbmi/kimi-k3.1-pro`：在售 6、簿里我那一档只有 5 家）。每拍从簿里观察更新；
    # 扣自己 / 判"我占多数"都用这个模型自己的块，不再拿全局在售数硬套。
    effective_units: Optional[int] = None
    # 上面这个观察值是在我哪个折扣价上看到的（只记"小于在售数"的部分块；
    # 用来认出"现价这一档就是我的部分账号"，别被旧价档的对手聚集档吸走）。
    effective_pct: Optional[float] = None

    def to_dict(self) -> dict:
        out = {"pct_off": self.pct_off, "price": self.price, "ts": self.since,
               "reason": self.reason, "slug": self.slug, "uuid": self.uuid}
        if self.verify_fail is not None:
            out["verify_fail"] = self.verify_fail
        if self.verify_fails:
            out["verify_fails"] = int(self.verify_fails)
        if self.prev_pcts:
            out["prev_pcts"] = list(self.prev_pcts)
        if self.tier is not None:
            out["tier"] = int(self.tier)
        if self.effective_units is not None:
            out["effective_units"] = int(self.effective_units)
        if self.effective_pct is not None:
            out["effective_pct"] = float(self.effective_pct)
        return out

    @classmethod
    def from_dict(cls, model: str, d: Optional[dict]) -> Optional["ModelRecord"]:
        d = _dict(d)
        if not d:
            return None
        recent = []
        for item in (d.get("prev_pcts") or []):
            value = _f(item)
            if value is not None:
                recent.append(float(value))
        tier = _f(d.get("tier"))
        eff = _i(d.get("effective_units"))
        eff_pct = _f(d.get("effective_pct"))
        return cls(model=model, pct_off=_f(d.get("pct_off")), price=_f(d.get("price")),
                   since=float(_f(d.get("ts")) or 0.0), reason=str(d.get("reason") or ""),
                   slug=str(d.get("slug") or ""), uuid=str(d.get("uuid") or ""),
                   verify_fail=_f(d.get("verify_fail")),
                   verify_fails=int(_f(d.get("verify_fails")) or 0),
                   prev_pcts=tuple(recent[:4]),
                   tier=None if tier is None else int(tier),
                   effective_units=None if eff is None else int(eff),
                   effective_pct=None if eff_pct is None else float(eff_pct))


MANUAL_MODES = ("countdown", "until", "permanent")


@dataclass(frozen=True)
class ManualRecord:
    """用户亲手定的价：有效期内引擎不覆盖它（优先级最高）。

    有效期有三种（用户自己选）：
        countdown  倒计时（until = 现在 + N 秒）
        until      到某个时刻（until = 绝对时间戳）
        permanent  永久（until = 0，只能手动「解锁」）

    为什么需要这条：手动改价是用户的一次判断（试试这个价 / 临时压一下），
    下一轮立刻被策略覆盖掉，是最让人火大的一种"自动化"。
    """

    model: str
    pct_off: float
    since: float = 0.0
    until: float = 0.0
    mode: str = "countdown"

    @property
    def permanent(self) -> bool:
        return self.mode == "permanent"

    def left(self, now: float) -> float:
        if self.permanent:
            return float("inf")
        return max(0.0, float(self.until or 0.0) - float(now))

    def expired(self, now: float) -> bool:
        return False if self.permanent else self.left(now) <= 0.0

    def to_dict(self) -> dict:
        return {"pct": self.pct_off, "ts": self.since, "until": self.until,
                "mode": self.mode}

    @classmethod
    def from_dict(cls, model: str, d: Optional[dict]) -> Optional["ManualRecord"]:
        d = _dict(d)
        pct = _f(d.get("pct"))
        if pct is None:
            return None
        mode = str(d.get("mode") or "").strip().lower()
        if mode not in MANUAL_MODES:
            # 老 state 没有 mode：until > 0 是倒计时，until <= 0 视为已过期（不能凭空变永久）
            mode = "countdown"
        return cls(model=model, pct_off=pct, since=float(_f(d.get("ts")) or 0.0),
                   until=float(_f(d.get("until")) or 0.0), mode=mode)


def make_manual(model: str, pct_off: float, now: float, mode: str = "countdown",
                minutes: float = 15.0, until: Optional[float] = None) -> ManualRecord:
    """按用户选的有效期造一条手动价记录（唯一实现，控制台与 CLI 共用）。"""
    mode = str(mode or "countdown").strip().lower()
    if mode not in MANUAL_MODES:
        mode = "countdown"
    until_ts = 0.0
    if mode == "countdown":
        until_ts = float(now) + max(0.0, float(minutes)) * 60.0
    elif mode == "until":
        until_ts = float(until or 0.0)
    return ManualRecord(model=model, pct_off=float(pct_off), since=float(now),
                        until=until_ts, mode=mode)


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

    用来回答"我这个模型最近卖得怎么样" —— 平台没有这个字段，只有流水。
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

    # -- 我上次的价 ------------------------------------------------------
    def model(self, model: str) -> Optional[ModelRecord]:
        return ModelRecord.from_dict(model, self._read("models").get(model))

    def put_model(self, rec: ModelRecord) -> None:
        self._write("models")[rec.model] = rec.to_dict()

    def note_effective(self, model: str, units: Optional[int], pct: Optional[float]) -> bool:
        """记下这个模型上观察到的"我实际挂出去几个号"（只改这两个字段）。

        只在已有记录时更新：没有记录说明这个模型还没写过价，观察值留在内存里给
        本拍决策用就够了 —— 不要凭空给没写过的模型造一条记录（写失败时也不能留）。
        返回是否真的改了（调用方不必关心）。
        """
        rec = self.model(model)
        if rec is None:
            return False
        new = replace(rec, effective_units=units, effective_pct=pct)
        if new == rec:
            return False
        self.put_model(new)
        return True

    def verify_ok(self, model: str) -> None:
        rec = self.model(model)
        if rec is not None and (rec.verify_fail is not None or rec.verify_fails):
            self.put_model(replace(rec, verify_fail=None, verify_fails=0))

    def verify_failed(self, model: str, now: float) -> None:
        """平台没收下这次改价：清掉"刚写过"的时间戳（下一轮立刻重试），留下标记 + 计数。"""
        rec = self.model(model)
        if rec is not None:
            self.put_model(replace(rec, since=0.0, verify_fail=float(now),
                                   verify_fails=int(rec.verify_fails) + 1))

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
        return {str(k): v for k, v in self._read("estimate").items()
                if isinstance(v, dict)}

    def put_estimate(self, model: str, rec: dict) -> None:
        self._write("estimate")[model] = rec

    # -- 我自己的成交流水 --------------------------------------------------
    def ledger(self) -> "Ledger":
        return Ledger.from_dict(self._read(LEDGER_STATE_KEY))

    def put_ledger(self, ledger: "Ledger") -> None:
        self._write(LEDGER_STATE_KEY).update(ledger.to_dict())

    # -- 收入速率的起点（上一次运行时的累计收入 + 时刻）---------------------
    def income_mark(self) -> dict:
        """上一次运行留下的"那一刻累计赚了多少"（形状只有 engine 关心）。"""
        return dict(self._read(INCOME_STATE_KEY))

    def put_income(self, mark: dict) -> None:
        self.state[INCOME_STATE_KEY] = dict(mark)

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

    def locked_models(self, now: float) -> List[str]:
        """现在还在锁定期里的模型（顺手把过期的清掉）。"""
        raw = self._read("manual")
        out = []
        for model in list(raw):
            rec = ManualRecord.from_dict(model, raw.get(model))
            if rec is None or rec.expired(now):
                raw.pop(model, None)
                continue
            out.append(model)
        return out

    def drop_all_manual(self) -> int:
        raw = self._read("manual")
        n = len(raw)
        raw.clear()
        return n

    # -- 自我学习（每个价位的实测成交，见 learning.py）-----------------------
    def learning(self) -> dict:
        """**可写**的那一份：学习是每拍增量累加，不走"复制-写回"。"""
        panel = self.state.get(LEARNING_STATE_KEY)
        if not isinstance(panel, dict):
            panel = self.state[LEARNING_STATE_KEY] = {}
        return panel

    def drop_manual_for(self, prefixes) -> int:
        """只解锁这些平台（model key 的 `prefix/`）下的手动价，别的平台不动。

        多平台时"换一个平台的档位"不该把另一个平台的手动价也解锁掉 ——
        那是两个互不相干的决定。
        """
        want = tuple(f"{str(p).strip()}/" for p in (prefixes or []) if str(p).strip())
        if not want:
            return 0
        raw = self._read("manual")
        hit = [name for name in raw if str(name).startswith(want)]
        for name in hit:
            raw.pop(name, None)
        return len(hit)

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

    def put_strategy_seen(self, rev: int, value) -> None:
        """记下"这个版本号下每个平台用的是哪个档位"。

        `value` 是 {slug: 档位}（多平台各认各的）；老 state 里是单个字符串，
        读的时候按"没有 map"处理（第一次识别）。
        """
        self._write("meta")["strategy_seen"] = {
            "rev": int(rev),
            "map": dict(value) if isinstance(value, dict) else {"": str(value)},
        }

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

    # -- 集中清理 --------------------------------------------------------
    def prune(self, now: float) -> int:
        """清掉所有过期记录，返回清了几条（每轮跑一次，状态文件不会越滚越大）。"""
        removed = 0
        manual = self._read("manual")             # 过期的手动锁没用了（引擎读的时候也会清）
        for model in list(manual):
            rec = ManualRecord.from_dict(model, manual.get(model))
            if rec is None or rec.expired(now):
                manual.pop(model, None)
                removed += 1
        # 老版本留下的无关键：功能已经删掉，数据一并清掉（成交流水保留）
        supply = self.state.get(LEDGER_STATE_KEY)
        if isinstance(supply, dict):
            for name in DEAD_SUPPLY_KEYS:
                if name in supply:
                    supply.pop(name, None)
                    removed += 1
        # 自我学习：很久没见过的模型整条丢掉（state 不会越滚越大）
        learn = self.state.get(LEARNING_STATE_KEY)
        if isinstance(learn, dict) and learn:
            from . import learning as learning_mod
            dropped = learning_mod.prune(learn, now)
            if dropped:
                removed += dropped
        return removed
