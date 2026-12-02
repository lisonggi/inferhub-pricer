# -*- coding: utf-8 -*-
"""跨轮记忆：每条记录一个有名字的类型。

以前 `state.json` 是九个无主命名空间，形状靠约定、过期规则散在三个文件里，
引擎里十几处 `setdefault(...).get(...)`，删一个键就静默丢一份学习状态。

现在每条记录自己知道三件事：怎么序列化、什么时候过期、怎么读：

    ModelRecord     我最后一次下发的价格（冷却、回读校验用）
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
# AI 决策：大模型上一次给出的目标折扣（重启后还能接着用，不用等两分钟）
AI_STATE_KEY = "ai"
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
    """我上次给这个模型定的价（冷却 + 回读校验用）。"""

    model: str
    pct_off: Optional[float] = None
    price: Optional[float] = None
    since: float = 0.0
    reason: str = ""
    slug: str = ""
    uuid: str = ""
    verify_fail: Optional[float] = None      # 回读不一致的时间（有值 = 上次没生效）
    # 最近写入过的价（新的在前，最多 4 个）。额度抽干 / 冷却时平台不发布新价，
    # 簿里还留着我**上一轮**的价 —— 只记住最后一个价是认不出那一档的。
    prev_pcts: Tuple[float, ...] = ()
    # 写这次价之前，簿里"目标那个价位"已经有几家（不含我）。
    # 下一拍拿它和簿里的人数一比就知道平台有没有把我这一块挂到新价上：
    # 涨了 ≈ 我这一整块 = 已经挂上；没变 = 还是那批同价对手，我这一块还在旧价上。
    # （2026-12-02 线上：这一条没记住，主力价 67.8% ↔ 50.1% 16 秒一个来回。）
    tier: Optional[int] = None
    # 这个模型**真的被平台挂出去**多少个号（每个模型都不一样！）。
    # 在售账号数是"这个号在任何模型上还能接单"，不等于"这个号在这个模型上挂着" ——
    # 2026-12-02 实测（cbcn，在售 305）：把 deepseek-v4.1-flash 挪到空价位 -> 簿里出现
    # 305 家；同样的操作 kimi-k3.1-pro 只出现 214 家。平台没有任何按模型的账号数字段
    # （`enabledProviderCount` 是 upstream 级的，所有模型都一样），所以只能量。
    listed: Optional[int] = None
    listed_at: float = 0.0
    # 量到那个数的时候在售账号数是多少。账号增减以后 `listed` 会跟着变（新号也会挂上去），
    # 拿这两个一比就知道要不要按增减量平移 —— 不然账号加了一批，测量值就偏小，
    # 多出来的号会被当成市场对手（主力价又变成自己的价）。
    listed_live: Optional[int] = None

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
        if self.prev_pcts:
            out["prev_pcts"] = list(self.prev_pcts)
        if self.tier is not None:
            out["tier"] = int(self.tier)
        if self.listed is not None:
            out["listed"] = int(self.listed)
            out["listed_at"] = float(self.listed_at or 0.0)
            if self.listed_live is not None:
                out["listed_live"] = int(self.listed_live)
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
        listed = _f(d.get("listed"))
        listed_live = _f(d.get("listed_live"))
        return cls(model=model, pct_off=_f(d.get("pct_off")), price=_f(d.get("price")),
                   since=float(_f(d.get("ts")) or 0.0), reason=str(d.get("reason") or ""),
                   slug=str(d.get("slug") or ""), uuid=str(d.get("uuid") or ""),
                   verify_fail=_f(d.get("verify_fail")),
                   prev_pcts=tuple(recent[:4]),
                   tier=None if tier is None else int(tier),
                   listed=None if listed is None else int(listed),
                   listed_at=float(_f(d.get("listed_at")) or 0.0),
                   listed_live=None if listed_live is None else int(listed_live))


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
        """写一条"我上次的价"。

        ⚠ **不许把"这个模型真挂出去几家"（`listed`）顺手抹掉**：那个数是实测出来的
        （写价搬家时的家数增量 / 用户点「实测挂出数」），而 `writer.apply` 与手动改价
        都是**整条重写**记录。少了这一步，每改一次价就把来之不易的测量结果清零
        （2026-12-02：界面上一半模型的「挂出去」又变回「还没量到」）。
        """
        old = self.model(rec.model)
        if old is not None and rec.listed is None and old.listed is not None:
            rec = replace(rec, listed=old.listed,
                          listed_at=old.listed_at,
                          listed_live=old.listed_live)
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

    def forget_tier(self, model: str) -> None:
        """忘掉"写这次价之前那一档有几家"（`tier`）。

        实测挂出数会**绕过 writer** 直接改价再改回来，那个 `tier` 就对不上了：
        留着它，下一拍会把"从我探测价搬回来"当成一次正常的写价搬家，算出一次假涨幅。
        """
        rec = self.model(model)
        if rec is not None and rec.tier is not None:
            self.put_model(replace(rec, tier=None))

    def note_listed(self, model: str, listed: Optional[int], now: float,
                    slug: str = "", uuid: str = "", live: Optional[int] = None) -> None:
        """记下"这个模型真被平台挂出去几个号"（每个模型都不一样，见 ModelRecord.listed）。

        这是**测量结果**，不是判断：写价搬了一次家 / 用户点了"实测挂出数"，量到多少记多少。
        连"量的时候在售几个号"一起记（`live`）—— 账号增减时要按增减量平移这个数。
        记录不存在时也建一条（只带这个数），因为它是按模型的，和"我上次写的价"无关。
        """
        if listed is None or int(listed) < 0:
            return
        live_v = None if live is None else max(0, int(live))
        rec = self.model(model)
        if rec is None:
            self.put_model(ModelRecord(model=model, slug=slug, uuid=uuid,
                                       listed=int(listed), listed_at=float(now),
                                       listed_live=live_v))
            return
        self.put_model(replace(rec, listed=int(listed), listed_at=float(now),
                               listed_live=live_v))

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

    # -- AI 决策的目标折扣（大模型给的建议，形状由 ai.py 解释）----------------
    def ai_panel(self) -> dict:
        panel = self.state.get(AI_STATE_KEY)
        return dict(panel) if isinstance(panel, dict) else {}

    def put_ai_panel(self, panel: dict) -> None:
        self.state[AI_STATE_KEY] = dict(panel or {})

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
