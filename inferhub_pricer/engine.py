# -*- coding: utf-8 -*-
"""一轮完整流程：采集 -> 决策 -> 下发 -> 回读校验。

只对"我确实有账号"的 upstream 发请求（管理 API 限流 30 次/分钟，和 MCP 共享一个桶）。
任何一步失败都降级继续，绝不让一个接口拖垮整轮。
"""
from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

from .api import Hub
from .decide import Decision, Context, Reason, decide
from .ladder import build_ladder
from .log import Log
from .params import model_selected, resolve
from .price import fmt, pct_of, price_of

SWEEP_ACCOUNT_TTL = 12 * 3600     # 账号 id 列表缓存多久
SWEEP_MIN_EVIDENCE = 20           # 一个模型要巡到这么多账号，才敢下"我卖不了"的结论
SWEEP_OTHERS_MIN = 50             # 别人今天有多少家在这个模型上成交（少于此数说明模型本身冷）
SWEEP_MIN_CHEAP_ROUNDS = 3        # 连续这么多轮"我已经是最低价（或并列）"仍无成交，才归因额度


# ---------------------------------------------------------------------------
# 采集：把三份 API 数据拼成决策上下文
# ---------------------------------------------------------------------------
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


def _join(*parts) -> str:
    return "；".join(str(p) for p in parts if p)


def pick_basis(row: dict, basis: str) -> Tuple[Optional[float], Optional[float], str]:
    """按 price_basis 选出（官方价, 我的挂单价, 维度）。"""
    o_in, o_out = _f(row.get("officialInputPerMtok")), _f(row.get("officialOutputPerMtok"))
    a_in, a_out = _f(row.get("askInputPerMtok")), _f(row.get("askOutputPerMtok"))
    if basis == "output":
        return o_out, a_out, "out"
    if basis == "blended":
        if o_in is None or o_out is None:
            return (o_in if o_in is not None else o_out), None, "in"
        return 0.8 * o_in + 0.2 * o_out, None, "in"
    return o_in, a_in, "in"


def build_context(row: dict, card_model: Optional[dict], market_row: Optional[dict],
                  model_key: str, p: dict, quota_remaining: Optional[float],
                  manage_unlisted: bool, routable: Optional[int] = None,
                  supply_slot: Optional[dict] = None,
                  accounts_total: Optional[int] = None,
                  cheap_rounds: int = 0) -> Optional[Context]:
    basis = str(p.get("price_basis") or "input")
    official, my_ask_price, _side = pick_basis(row, basis)
    if official is None or official <= 0:
        return None

    my_pct = _f(row.get("pctOff"))
    o_in, o_out = _f(row.get("officialInputPerMtok")), _f(row.get("officialOutputPerMtok"))
    ratio = (o_out / o_in) if (o_in and o_out and o_in > 0 and o_out > 0) else 1.0
    # 平台强制 pctOff 对 in/out 等比例，所以 out 价 = in 价 × 官方 out/in，
    # blended 价 = in 价 × (0.8 + 0.2 × 官方 out/in)。用 in 档位 × 系数即可，数学等价。
    factor = {"input": 1.0, "output": ratio}.get(basis, 0.8 + 0.2 * ratio)

    # ---- 我在这个模型上"挂着的账号数"（用于从阶梯里剔除自己）----
    enabled = _i(row.get("enabledProviderCount")) if row.get("enabled") else 0
    blocked = _i(row.get("planBlockedProviderCount")) or 0
    listed = max(0, int(enabled or 0) - int(blocked))
    capacity = None if routable is None else max(0, int(routable))

    my_ask_in = _f(row.get("askInputPerMtok"))
    if my_ask_in is None and my_pct is not None and o_in:
        my_ask_in = price_of(o_in, my_pct)

    # 从竞品阶梯里剔除我：按「这个模型上我挂着的账号数」剔（pricePointsIn 数的就是挂单账号）
    ladder = build_ladder(card_model, my_ask_in, listed, side="in")
    comp_prices = ladder.scaled(factor).prices

    # ---- 归因：我是"比人贵所以没成交"，还是"已经最便宜还没成交" ----
    # 只有后者才可能是额度问题；前者不能拿来当"我没额度"的证据。
    floor_in = ladder.floor
    cheapest_now = (my_ask_in is not None and floor_in is not None
                    and my_ask_in <= floor_in * (1 + 1e-9))
    rounds = (int(cheap_rounds) + 1) if cheapest_now else 0

    # ---- 我的「有效供给」：只信"这个账号真在这个模型上卖过"的实证 ----
    units, source, swept, alive = _effective_units(
        supply_slot, listed=listed, capacity=capacity, accounts_total=accounts_total,
        others_selling=_i(row.get("marketEarningProvidersToday")) or 0,
        cheap_rounds=rounds)

    if basis == "output":
        max_ask = _f(row.get("maxAskOut"))
    elif basis == "blended":
        mi, mo = _f(row.get("maxAskIn")), _f(row.get("maxAskOut"))
        max_ask = 0.8 * mi + 0.2 * mo if (mi is not None and mo is not None) else None
    else:
        max_ask = _f(row.get("maxAskIn"))

    market_min = None
    if market_row:
        if basis == "output":
            market_min = _f(market_row.get("minAskOut"))
        elif basis == "blended":
            a, b = _f(market_row.get("minAskIn")), _f(market_row.get("minAskOut"))
            if a is not None and b is not None:
                market_min = 0.8 * a + 0.2 * b
        else:
            market_min = _f(market_row.get("minAskIn"))

    my_price = my_ask_price
    if my_price is None and my_pct is not None:
        my_price = price_of(official, my_pct)

    return Context(
        model=model_key,
        official=official,
        my_pct_off=my_pct,
        my_price=my_price,
        comp_prices=comp_prices,
        rival_units=ladder.floor_units if ladder else None,
        my_units=units,
        my_model_enabled=listed,
        my_capacity=capacity,
        supply_units=ladder.supply_units if ladder else None,
        market_min=market_min,
        max_ask_price=max_ask,
        default_pct_off=_f(row.get("defaultDiscountPct")),
        quota_remaining=quota_remaining,
        manage_unlisted=manage_unlisted,
        my_units_source=source,
        swept_accounts=swept,
        alive_accounts=alive,
        cheap_rounds=rounds,
    )


def _effective_units(slot: Optional[dict], listed: int, capacity: Optional[int],
                     accounts_total: Optional[int], others_selling: int,
                     cheap_rounds: int = 0):
    """算「我这个模型的有效供给」，并且**分清是价格问题还是额度问题**。

    平台没有任何"按模型的剩余额度"字段（`enabledProviderCount` 是 upstream 级的，21 个模型
    都是同一个数），所以只能看**这个账号在这个模型上到底有没有成交**
    （`/publisher/providers/{id}/asks` 里的 `totalTokenRequests`），滚动巡场、按比例外推。

    但"没成交"有两种完全不同的原因，必须分开：

        价格问题：我比最低价贵      -> 没成交是正常的，**不能**说"没额度"
        额度问题：我已经最便宜还 0 成交（连续 N 轮 + 巡场够多 + 别人在卖）-> 才是没额度

    返回 (units, source, swept, alive)，source：
        sweep           巡到过真成交，按比例外推
        sweep-no-quota  最便宜仍零成交 + 证据充分 -> 判定这个模型我卖不了
        estimate        证据不足（还没巡够，或价格还没到位）-> 名义估算
    """
    swept = int((slot or {}).get("swept") or 0)
    alive = int((slot or {}).get("alive") or 0)
    nominal = listed if capacity is None else min(listed, capacity)

    if swept >= SWEEP_MIN_EVIDENCE and alive > 0:
        total = max(swept, int(accounts_total or swept))
        units = max(1, round(alive * total / swept))
        if capacity is not None:
            units = min(units, max(1, capacity))
        return units, "sweep", swept, alive

    # 巡到的账号一个都没成交：先看是不是"价格还没到位"
    quota_problem = (swept >= SWEEP_MIN_EVIDENCE
                     and cheap_rounds >= SWEEP_MIN_CHEAP_ROUNDS
                     and others_selling >= SWEEP_OTHERS_MIN)
    if quota_problem:
        return 0, "sweep-no-quota", swept, alive
    return nominal, "estimate", swept, alive


def _slot_for(slot: Optional[dict], model_key: str) -> Optional[dict]:
    return (slot or {}).get(model_key)


# ---------------------------------------------------------------------------
# 结果
# ---------------------------------------------------------------------------
@dataclass
class ModelResult:
    model: str
    slug: str
    uuid: str
    upstream_model: str
    action: str
    reason: str
    official: float
    my_pct_off: Optional[float] = None
    my_price: Optional[float] = None
    floor: Optional[float] = None
    rival_units: Optional[int] = None       # 最低价档的「对手」家数（已剔除我）
    my_units: Optional[int] = None          # 我这个模型的有效供给（能卖的账号数）
    second: Optional[float] = None
    depth: int = 0
    supply: Optional[int] = None            # 该模型全部档位的对手总数
    my_model_enabled: Optional[int] = None  # 该模型上我启用的账号数（upstream 级口径，仅供参考）
    my_units_total: Optional[int] = None    # 该 upstream 下我的账号总数
    routable: Optional[int] = None          # 该 upstream 当前可接单的账号数
    my_units_source: str = "estimate"       # sweep / sweep-no-quota / estimate
    swept_accounts: int = 0                 # 巡场抽查到多少个账号
    alive_accounts: int = 0                 # 其中在这个模型上真成交过的账号数
    cheap_rounds: int = 0                   # 连续多少轮「我已是最便宜」仍零成交
    rival_heavy: bool = False               # 对手是否明显比我多（决定让价 / 同价）
    market_min: Optional[float] = None
    last_rate: Optional[float] = None
    avg_price_in: Optional[float] = None
    target_pct_off: Optional[float] = None
    target_price: Optional[float] = None
    delta_pp: Optional[float] = None
    capped: bool = False
    note: str = ""
    written: bool = False
    prev_pct_off: Optional[float] = None    # 改价前的折扣（写了才有；前端显示 "97.7 → 97.1"）
    write_error: str = ""

    @property
    def rival_over(self) -> Optional[float]:
        """对手供给 ÷ 我的有效供给（倍数）。"""
        if self.rival_units is None or not self.my_units:
            return None
        return round(self.rival_units / self.my_units, 2)

    def row(self) -> dict:
        """给 Web 前端的驼峰行。价格一律额外给出"折扣百分比"（前端只展示折扣）。"""
        def as_pct(price):
            value = pct_of(self.official, price) if price else None
            return round(value, 2) if value is not None else None

        return {
            "model": self.model, "slug": self.slug, "uuid": self.uuid,
            "official": self.official, "myPctOff": self.my_pct_off, "myPrice": self.my_price,
            "floor": self.floor, "floorPctOff": as_pct(self.floor),
            "rivalUnits": self.rival_units, "second": self.second,
            "secondPctOff": as_pct(self.second),
            "depth": self.depth, "supply": self.supply,
            "myUnits": self.my_units, "myModelEnabled": self.my_model_enabled,
            "myUnitsTotal": self.my_units_total, "routable": self.routable,
            "myUnitsSource": self.my_units_source, "sweptAccounts": self.swept_accounts,
            "aliveAccounts": self.alive_accounts, "cheapRounds": self.cheap_rounds,
            "rivalOver": self.rival_over, "rivalHeavy": self.rival_heavy,
            "marketMin": self.market_min, "marketMinPctOff": as_pct(self.market_min),
            "lastRate": self.last_rate, "lastRatePctOff": as_pct(self.last_rate),
            "avgPriceIn": self.avg_price_in,
            "action": self.action, "reason": self.reason, "capped": self.capped,
            "note": self.note, "targetPctOff": self.target_pct_off,
            "targetPrice": self.target_price, "deltaPp": self.delta_pp,
            "written": self.written, "prevPctOff": self.prev_pct_off,
            "writeError": self.write_error,
        }


@dataclass
class CycleReport:
    rows: List[ModelResult] = field(default_factory=list)
    examined: int = 0
    changed: int = 0
    calls: int = 0
    reads: int = 0          # 采集阶段用掉的请求（与模型数无关）
    writes: int = 0         # 实际下发的改价次数
    duration: float = 0.0
    dry_run: bool = True
    verify: Dict[str, Any] = field(default_factory=dict)
    upstreams: List[str] = field(default_factory=list)

    def summary(self) -> dict:
        rows = self.rows
        return {
            "examined": self.examined,
            "changed": self.changed,
            "calls": self.calls,
            "reads": self.reads,
            "writes": self.writes,
            "duration": round(self.duration, 2),
            "would_change": sum(1 for r in rows if r.action == "set"),
            "holds": sum(1 for r in rows if r.action == "hold"),
            "skips": sum(1 for r in rows if r.action == "skip"),
            "dump_alerts": sum(1 for r in rows if r.reason == Reason.HOLD_SUSPICIOUS_FLOOR.value),
            "verified": self.verify.get("ok", 0),
            "mismatch": len(self.verify.get("mismatch") or []),
        }


# ---------------------------------------------------------------------------
# 引擎
# ---------------------------------------------------------------------------
class Engine:
    """一轮 = 采集 -> 决策 -> 下发 -> 回读。无状态（除了由调用方持有的 state）。

    请求预算（关键：平台**没有**批量改价接口，但读接口全是批量的）
    ------------------------------------------------------------------
        读：/market 1 + /catalog 1 + /publisher/pool 1 + /publisher/upstreams/{slug}/asks 1/upstream
            —— 无论你管 1 个还是 100 个模型，都是固定这几次
        写：PUT /publisher/upstreams/{slug}/asks/{modelId}，只能一个一个来
        回读：写入后每个 upstream 再读 1 次（一次覆盖该 upstream 的所有模型）
    所以"避免限流"靠的是：读全部批量 + 写按限流预算封顶（超出的顺延下一轮，不硬等）。
    """

    def __init__(self, hub: Hub, cfg: dict, state: Optional[dict] = None,
                 log: Optional[Log] = None, on_progress=None):
        self.hub = hub
        self.cfg = cfg
        self.state = state if state is not None else {}
        self.log = log or Log(None, verbose=False)
        self.on_progress = on_progress          # 每处理完一个模型就回调一次（前端实时刷新）

    # -- 供给巡场：这个账号到底能不能卖这个模型 -----------------------------
    def _list_accounts(self) -> Tuple[List[str], Dict[str, str]]:
        """我的账号 id 列表 + 各自所属 upstream 前缀（分页，最多 5 页）。"""
        ids: List[str] = []
        prefixes: Dict[str, str] = {}
        page = 1
        while page <= 5:
            data = self.hub.providers(page=page, page_size=100)
            rows = data.get("rows") or []
            for r in rows:
                pid = r.get("id")
                if not pid:
                    continue
                ids.append(pid)
                if r.get("upstreamPrefix"):
                    prefixes[pid] = str(r["upstreamPrefix"])
            total = int(data.get("total") or 0)
            size = int(data.get("pageSize") or 100) or 100
            if not rows or page * size >= total:
                break
            page += 1
        return ids, prefixes

    def _sweep_supply(self, budget: int) -> Dict[str, dict]:
        """滚动巡场：每轮抽查几个账号，记录「这个账号在这个模型上有没有真卖出去」。

        数据源是 `/publisher/providers/{id}/asks` 里的 `totalTokenRequests` —— 这是唯一
        能证明"该账号的额度确实能用在该模型上"的证据。平台没有按模型的剩余额度字段，
        所以不写死、靠轮转持续刷新：额度刷新后，下一轮巡到就自动跟上。

        返回 {model_key: {"alive": 有成交的账号数, "swept": 巡到的账号数, "ts": 最近一次}},
        存在 state["supply"] 里跨轮累积（进程重启也不丢）。
        """
        store = self.state.setdefault("supply", {})
        meta = store.setdefault("accounts", {})
        if budget <= 0:
            return store.get("agg") or {}

        ids = store.get("ids") or []
        if not ids or time.time() - float(store.get("ids_ts") or 0) > SWEEP_ACCOUNT_TTL:
            ids, prefixes = self._list_accounts()
            if ids:
                store["ids"], store["ids_ts"], store["prefixes"] = ids, time.time(), prefixes
                self.log.info(f"供给巡场：拿到 {len(ids)} 个账号，按轮分组走访")
        prefixes = store.get("prefixes") or {}
        if not ids:
            return store.get("agg") or {}

        def last_ts(pid: str) -> float:
            return float((meta.get(pid) or {}).get("ts") or 0.0)

        todo = sorted(ids, key=last_ts)[:budget]
        ok = 0
        for pid in todo:
            try:
                rows = self.hub.provider_asks(pid)
            except Exception as e:  # noqa: BLE001
                self.log.warn(f"巡场读账号 {pid[:8]} 失败: {e}")
                continue
            models: Dict[str, dict] = {}
            for r in rows or []:
                mid = r.get("upstreamModelId")
                if not mid:
                    continue
                models[mid] = {
                    "status": r.get("modelStatus"),
                    "enabled": bool(r.get("enabled")),
                    "req": _i(r.get("totalTokenRequests")) or 0,
                }
            meta[pid] = {"ts": time.time(), "models": models}
            ok += 1

        agg: Dict[str, dict] = {}
        for pid, m in meta.items():
            prefix = prefixes.get(pid)
            if not prefix:
                continue
            for mid, info in (m.get("models") or {}).items():
                key = f"{prefix}/{mid}"
                slot = agg.setdefault(key, {"alive": 0, "swept": 0, "ts": 0.0})
                slot["swept"] += 1
                slot["ts"] = max(slot["ts"], float(m.get("ts") or 0))
                if (info.get("req") or 0) > 0:
                    slot["alive"] += 1
        store["agg"] = agg
        if ok:
            dead = sum(1 for s in agg.values() if s["alive"] == 0)
            self.log.info(f"供给巡场：本轮扫了 {ok} 个账号（累计 {len(meta)}/{len(ids)}），"
                          f"{len(agg)} 个模型里有 {dead} 个从没在我这里成交过")
        return agg

    # -- 有哪些 upstream 是我真正有账号的 -----------------------------------
    def upstreams(self, cards: List[dict], pool: dict) -> Dict[str, dict]:
        prefixes = {c["slug"]: c.get("prefix") for c in cards or []
                    if isinstance(c, dict) and c.get("slug")}
        out: Dict[str, dict] = {}
        for u in (pool.get("upstreams") or []):
            slug = u.get("upstreamSlug")
            if not slug or not (u.get("total") or 0) > 0:
                continue
            out[slug] = {
                "prefix": prefixes.get(slug) or u.get("upstreamPrefix") or slug,
                "routable": u.get("routable"),
                "quota": u.get("avgRemainingPct"),
            }
        for slug in (self.cfg.get("upstreams") or []):
            if not isinstance(slug, str) or not slug or slug in out:
                continue
            meta = next((u for u in (pool.get("upstreams") or [])
                         if u.get("upstreamSlug") == slug), None) or {}
            out[slug] = {"prefix": prefixes.get(slug) or meta.get("upstreamPrefix") or slug,
                         "routable": meta.get("routable"),
                         "quota": meta.get("avgRemainingPct")}
        if not out:
            self.log.warn("没有探测到任何 publisher upstream（/publisher/pool 为空或没配 upstreams）")
        return out

    # -- 主流程 -------------------------------------------------------------
    def run(self, live: bool = False) -> CycleReport:
        t0 = time.time()
        calls0 = self.hub.calls
        cfg = self.cfg

        try:
            market = self.hub.market()
        except Exception as e:  # noqa: BLE001
            self.log.warn(f"拉取 /market 失败（继续，只用目录卡里的挂单）: {e}")
            market = {}
        try:
            cards = self.hub.catalog()
        except Exception as e:  # noqa: BLE001
            self.log.err(f"拉取 /catalog 失败: {e}")
            return CycleReport(duration=time.time() - t0, dry_run=not live,
                               calls=self.hub.calls - calls0)
        pool = {}
        try:
            pool = self.hub.pool()
        except Exception as e:  # noqa: BLE001
            self.log.warn(f"拉取 /publisher/pool 失败（不影响调价，只是少了额度保护）: {e}")

        upstreams = self.upstreams(cards, pool)
        if not upstreams:
            return CycleReport(duration=time.time() - t0, dry_run=not live,
                               calls=self.hub.calls - calls0)
        reads = self.hub.calls - calls0         # 采集阶段已用掉的请求（与模型数无关）
        supply = self._sweep_supply(int(cfg.get("supply_sweep_per_round") or 0))
        by_uuid, by_upid = self._card_index(cards)
        report = CycleReport(dry_run=not live, upstreams=sorted(upstreams))
        written: Dict[str, Dict[str, Tuple[str, float]]] = {}
        cooldown = float(cfg.get("cooldown_seconds_per_model") or 0)
        max_writes = int(cfg.get("max_writes_per_cycle") or 0)

        # 写入是按模型一个一个发的（平台没有批量接口），所以这里先看限流桶还剩多少额度，
        # 只改"这一分钟真能打出去"的数量，剩下的顺延下一轮 —— 硬打只会被 429 或者卡住几十秒。
        cap = max_writes or None
        limiter = getattr(self.hub, "limiter", None)
        if live and limiter is not None and hasattr(limiter, "remaining"):
            reserve = 2 if cfg.get("verify_writes", True) else 1   # 回读 + 余量
            budget = max(0, limiter.remaining() - reserve)
            if cap is not None:
                budget = min(budget, cap)
            if cap is None or budget < cap:
                self.log.info(f"限流预算：本分钟还剩 {limiter.remaining()} 次 -> 本轮最多改 {budget} 个"
                              f"（读 {reads} 次已用，多出来的顺延下一轮）")
            cap = budget

        for slug, meta in upstreams.items():
            prefix = meta.get("prefix")
            if not prefix:
                self.log.warn(f"upstream {slug} 缺少 prefix，跳过")
                continue
            if meta.get("routable") == 0 and cfg.get("skip_when_no_capacity", True):
                self.log.info(f"[{slug}] 当前没有可路由账号（routable=0），跳过调价")
                continue
            try:
                tab = self.hub.upstream_asks(slug)
            except Exception as e:  # noqa: BLE001
                self.log.err(f"[{slug}] 读取报价失败: {e}")
                continue
            rows = tab.get("asks") or []
            if not rows and (tab.get("providerCount") or 0) == 0:
                self.log.info(f"[{slug}] 该 upstream 下没有我的账号，跳过")
                continue
            quota = meta.get("quota")
            routable = meta.get("routable")
            self.log.info(f"[{slug}] 账号 {tab.get('providerCount', '?')} 个, "
                          f"模型 {len(rows)} 行, 剩余额度 {fmt(quota, 1)}%"
                          if quota is not None else
                          f"[{slug}] 账号 {tab.get('providerCount', '?')} 个, 模型 {len(rows)} 行")

            for row in rows:
                result = self._handle_row(row, slug, prefix, by_uuid, by_upid, market, quota,
                                          routable, report, written, cooldown, cap, live,
                                          supply=supply,
                                          accounts_total=_i(tab.get("providerCount")))
                if result is not None:
                    report.rows.append(result)
                    self._progress(report)

        report.verify = self._verify(written, live)
        report.changed = sum(1 for r in report.rows if r.written)
        report.calls = self.hub.calls - calls0
        report.duration = time.time() - t0
        report.writes = len({u for models in written.values() for u in models})
        report.reads = report.calls - report.writes          # 读（含回读校验）与写分开统计
        self.log.info(f"本轮完成: 检查 {report.examined} 个模型, 改价 {report.changed} 个, "
                      f"API 调用 {report.calls} 次（读 {report.reads} + 写 {report.writes}）, "
                      f"耗时 {report.duration:.1f}s"
                      f"{'（dry-run）' if not live else ''}")
        return report

    def _progress(self, report: "CycleReport") -> None:
        """把"到目前为止的结果"推给调用方（Web 控制台用它做实时刷新）。"""
        if not self.on_progress:
            return
        try:
            self.on_progress([r.row() for r in report.rows], report)
        except Exception:  # noqa: BLE001
            pass

    # -- 单个模型 -----------------------------------------------------------
    def _handle_row(self, row: dict, slug: str, prefix: str, by_uuid: dict, by_upid: dict,
                    market: dict, quota, routable, report: CycleReport, written: dict,
                    cooldown: float, cap: Optional[int], live: bool,
                    supply: Optional[dict] = None,
                    accounts_total: Optional[int] = None) -> Optional[ModelResult]:
        upid, uuid = row.get("upstreamModelId"), row.get("upstreamCatalogModelId")
        if not upid or not uuid:
            return None
        model_key = f"{prefix}/{upid}"
        if not model_selected(self.cfg, model_key):
            return None
        manage_unlisted = bool(self.cfg.get("manage_unlisted"))
        if not row.get("enabled") and not manage_unlisted:
            return None

        override = (self.cfg.get("model_overrides") or {}).get(model_key) or {}
        p = resolve(self.cfg, model_key, override)
        card = by_uuid.get(uuid) or by_upid.get(upid)
        # 「连续最便宜却零成交」的轮数必须跨轮累计，否则永远分不清价格问题和额度问题
        cheap = self.state.setdefault("supply", {}).setdefault("cheap", {})
        ctx = build_context(row, card, market.get(model_key), model_key, p, quota,
                            manage_unlisted, routable,
                            supply_slot=_slot_for(supply, model_key),
                            accounts_total=accounts_total,
                            cheap_rounds=int(cheap.get(model_key) or 0))
        if ctx is None:
            return None
        if cheap.get(model_key) != ctx.cheap_rounds:
            cheap[model_key] = ctx.cheap_rounds

        report.examined += 1
        d = decide(ctx, p)
        market_row = market.get(model_key)
        result = _to_result(d, market_row, row, slug, uuid, upid, routable)
        result.my_units_source = ctx.my_units_source
        result.swept_accounts = ctx.swept_accounts
        result.alive_accounts = ctx.alive_accounts
        result.cheap_rounds = ctx.cheap_rounds
        self.log.decision({
            "model": model_key, "action": d.action, "reason": d.reason.value, "note": d.note,
            "official": ctx.official, "my_pct_off": d.my_pct_off, "my_price": d.my_price,
            "floor": d.floor, "rival_units": d.rival_units, "my_units": d.my_units,
            "my_units_source": ctx.my_units_source, "swept": ctx.swept_accounts,
            "alive": ctx.alive_accounts, "rival_over": result.rival_over,
            "rival_heavy": d.rival_heavy, "supply": d.supply,
            "my_model_enabled": result.my_model_enabled, "second": d.second,
            "market_min": ctx.market_min, "last_rate": result.last_rate,
            "target_pct_off": d.target_pct_off, "target_price": d.target_price,
            "dry_run": not live,
        })

        if d.reason is Reason.HOLD_SUSPICIOUS_FLOOR:
            self._webhook(f"⚠️ {model_key} 出现疑似恶意砸价: 最低价 {fmt(d.floor)}"
                          f"（官方 {fmt(ctx.official)}），已拒绝跟随")
        if d.action != "set" or d.target_pct_off is None:
            return result

        target = d.target_pct_off
        prev = (self.state.get("models") or {}).get(model_key) or {}
        if cooldown and prev.get("ts") and time.time() - prev["ts"] < cooldown:
            left = int(cooldown - (time.time() - prev["ts"]))
            self.log.info(f"  {model_key}: 冷却中（{left}s），目标 pctOff {fmt(target, 1)} 顺延")
            result.action = "hold"
            result.reason = Reason.HOLD_COOLDOWN.value
            result.note = _join(result.note, f"冷却中（{left}s），到点后下发 {fmt(target, 1)}%")
            return result
        if cap is not None and sum(len(v) for v in written.values()) >= cap:
            self.log.warn(f"  本轮改价已达上限 {cap}，剩余待改模型顺延到下一轮")
            result.action = "hold"
            result.reason = Reason.HOLD_WRITE_CAP.value
            result.note = _join(result.note, f"本轮额度/限流预算已满，{fmt(target, 1)}% 顺延下一轮")
            return result

        line = (f"  {model_key}: pctOff {fmt(d.my_pct_off, 1)} -> {fmt(target, 1)}"
                f"  (价 {fmt(d.my_price)} -> {fmt(d.target_price)},"
                f" 最低价 {fmt(d.floor)}, 对手 {d.rival_units} / 我 {d.my_units}, {d.reason})")
        if not live:
            self.log.info(line + "   [dry-run]", sse=False)
            return result
        try:
            self.hub.set_ask(slug, uuid, target)
        except Exception as e:  # noqa: BLE001
            self.log.err(f"  {model_key}: 改价失败 {e}")
            result.write_error = str(e)
            return result
        result.written = True
        # 下发成功后，"我的出价"就是新价 —— 快照必须立刻反映，否则界面要等下一轮才更新
        result.prev_pct_off = result.my_pct_off
        result.my_pct_off = target
        result.my_price = d.target_price
        written.setdefault(slug, {})[uuid] = (model_key, target)
        self.state.setdefault("models", {})[model_key] = {
            "pct_off": target, "price": d.target_price, "ts": time.time(),
            "reason": d.reason.value, "slug": slug, "uuid": uuid,
        }
        self.log.info(line + "   [已下发]", sse=False)
        return result

    # -- 回读校验 -----------------------------------------------------------
    def _verify(self, written: dict, live: bool) -> dict:
        out = {"checked": 0, "ok": 0, "mismatch": [], "skipped": True}
        if not live or not written or not self.cfg.get("verify_writes", True):
            return out
        out["skipped"] = False
        for slug, models in written.items():
            try:
                tab = self.hub.upstream_asks(slug)
            except Exception as e:  # noqa: BLE001
                self.log.warn(f"[{slug}] 回读校验失败: {e}")
                continue
            live_pct = {r.get("upstreamCatalogModelId"): r.get("pctOff")
                        for r in (tab.get("asks") or []) if r.get("upstreamCatalogModelId")}
            for uuid, (model_key, target) in models.items():
                out["checked"] += 1
                got = _f(live_pct.get(uuid))
                if got is not None and abs(got - round(float(target), 1)) < 0.05:
                    out["ok"] += 1
                else:
                    out["mismatch"].append({"model": model_key, "want": round(float(target), 1),
                                            "got": got})
                    self.log.warn(f"  ⚠ 回读不一致 {model_key}: 期望 pctOff {fmt(target, 1)}, "
                                  f"平台显示 {fmt(got, 1)}")
        if out["checked"] and out["ok"] == out["checked"]:
            self.log.info(f"回读校验通过：{out['ok']}/{out['checked']} 个模型的价格已生效")
        return out

    # -- 工具 ---------------------------------------------------------------
    @staticmethod
    def _card_index(cards: List[dict]) -> Tuple[Dict[str, dict], Dict[str, dict]]:
        by_uuid: Dict[str, dict] = {}
        by_upid: Dict[str, dict] = {}
        for c in cards or []:
            if not isinstance(c, dict):
                continue
            for m in (c.get("models") or []):
                if m.get("id"):
                    by_uuid[m["id"]] = m
                if m.get("upstreamModelId"):
                    by_upid[m["upstreamModelId"]] = m
        return by_uuid, by_upid

    def _webhook(self, text: str) -> None:
        url = self.cfg.get("webhook_url")
        if not url:
            return
        try:
            from .transport import http_request
            status, _, _, err = http_request(
                "POST", url, headers={"Content-Type": "application/json"},
                data=json.dumps({"content": text, "text": text}, ensure_ascii=False).encode("utf-8"),
                timeout=20, transport=self.cfg.get("transport", "auto"),
                insecure_tls=bool(self.cfg.get("insecure_tls", False)))
            if status == 0 or status >= 400:
                self.log.warn(f"webhook 发送失败: {err or status}")
        except Exception as e:  # noqa: BLE001
            self.log.warn(f"webhook 发送失败: {e}")


def _to_result(d: Decision, market_row: Optional[dict], asks_row: Optional[dict], slug: str,
               uuid: str, upid: str, routable: Optional[int] = None) -> ModelResult:
    asks_row = asks_row or {}
    enabled = _i(asks_row.get("enabledProviderCount")) if asks_row.get("enabled") else 0
    blocked = _i(asks_row.get("planBlockedProviderCount")) or 0
    model_enabled = max(0, int(enabled or 0) - int(blocked))
    return ModelResult(
        model=d.model, slug=slug, uuid=uuid, upstream_model=upid,
        action=d.action, reason=d.reason.value if isinstance(d.reason, Reason) else str(d.reason),
        official=d.official, my_pct_off=d.my_pct_off, my_price=d.my_price,
        floor=d.floor, rival_units=d.rival_units, my_units=d.my_units,
        second=d.second, depth=d.depth, supply=d.supply,
        my_model_enabled=model_enabled,
        my_units_total=_i(asks_row.get("totalProviderCount")),
        routable=_i(routable),
        rival_heavy=d.rival_heavy, market_min=d.market_min,
        last_rate=_f((market_row or {}).get("lastRate")),
        avg_price_in=_f((market_row or {}).get("avgPriceIn")),
        target_pct_off=d.target_pct_off, target_price=d.target_price, delta_pp=d.delta_pp,
        capped=d.capped, note=d.note,
    )
