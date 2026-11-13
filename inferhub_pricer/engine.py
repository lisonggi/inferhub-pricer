# -*- coding: utf-8 -*-
"""一轮完整流程：采集 -> 决策 -> 下发 -> 回读校验。

只对"我确实有账号"的 upstream 发请求（管理 API 限流 30 次/分钟，和 MCP 共享一个桶）。
任何一步失败都降级继续，绝不让一个接口拖垮整轮。
"""
from __future__ import annotations

import copy

import json
import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

from .api import Hub
from . import control, estimate, safety, sensing
from .control import Decision, Reason
from .ladder import build_ladder, parse_price_points
from .log import Log
from .params import effective_max_pct, model_selected, resolve
from .price import close_price, fmt, pct_of, price_of
from . import ladder as ladder_map
from .sensing import measure_supply

PAUSE_MINUTES = 5                # 停售默认时长（到点自动恢复竞价）
RECOVER_PP = 0.1                 # 市场主力价往回抬一格（0.1pp）就算回升 —— 步进就是 0.1
SALES_WINDOW = 30 * 60            # 成交流水窗口：最近这么久内有这个模型的成交才算"卖得掉"
BOOK_MIN_ROUNDS = 2               # 连续这么多轮"撮合簿里没我"才下结论（躲开改价后的目录延迟）
NOBOOK_TTL = 6 * 3600             # "没挂出去"的记忆最多保留这么久（长时间无法确认就退回正常比价）
LEDGER_KEEP = 4000                # 流水时间戳最多留这么多条（约 = 最近几千笔）
LEDGER_MAX_PAGES = 3              # 一轮最多翻几页成交流水（平台一页最多 100 行）

# ---- 「我到底挂出了几家」的实测（唯一可信口径，见 AGENTS.md 2.1）-------------
# 平台没有任何按模型字段能回答这个问题；唯一随它变化的观测量是撮合簿
# `pricePointsIn`（价位 -> 卖家数）。而 pctOff 是按模型统一下发的 —— 我一动价，
# 我的 k 个账号会整批一起走。于是对同一次改价取"改前/改后"两本簿：
#     ① k = c(P0)_前 − c(P0)_后      我离开后，原来那一档少了几家
#     ② k = c(P1)_后 − c(P1)_前      我到达后，新的一档多了几家
# 两条必须相等才采纳（对手同期也在动价时会对不上，那就丢弃重测）。
SWAP_MIN_AGE = 90                 # 改价后至少等这么久再看簿（公开簿 40~60 秒才刷新）
SWAP_TTL = 8 * 60                 # 一次改价的观测最多留这么久（超时视为作废）
SLOT_TTL = 45 * 60                # 校准结果多久内算"新鲜"（超过只标记陈旧，继续用）
SLOT_MAX_TTL = 6 * 3600           # 超过这么久就丢弃（额度会变，不能永久相信）
SLOT_ZERO_STRIKES = 3             # k=0 与"簿没刷新"表现相同 -> 连续这么多次才敢认 0
PROBE_STEP_PP = 2.0               # 探针往"更贵"方向挪多少 pp（对手不会跟上来）
PROBE_WAIT = 22.0                 # 探针每次轮询间隔（秒）
PROBE_ROUNDS = 5                  # 探针最多轮询几次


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


def _ts(value) -> Optional[float]:
    """平台的时间字符串 -> epoch 秒（"2026-11-12 07:57:47.921469+00" / ISO 都吃）。"""
    if not value:
        return None
    text = str(value).strip().replace("Z", "+00:00")
    if text.endswith("+00"):
        text += ":00"
    try:
        from datetime import datetime
        return datetime.fromisoformat(text).timestamp()
    except (TypeError, ValueError):
        return None


def _join(*parts) -> str:
    return "；".join(str(p) for p in parts if p)


def _drained_ratio(upstream_row: dict) -> Optional[float]:
    """这个 upstream 上「被抽干的账号」占比（1.0 = 全卖光）。

    平台自己算的数（pool 的 drained / total），不是我们的阈值 —— 控制层只用它
    做"产能吃满 / 没吃满"的二值判断，不需要用户设任何百分比。
    """
    total = _f(upstream_row.get("total"))
    drained = _f(upstream_row.get("drained"))
    if not total or total <= 0 or drained is None:
        return None
    return max(0.0, min(1.0, drained / total))


def _cnt_at(book, price) -> int:
    """撮合簿里某个价位有几家卖家（簿里没有这个价位 = 0 家）。"""
    if not price:
        return 0
    for p, c in book or ():
        if close_price(p, price):
            return int(c or 0)
    return 0


# 供给实测已搬到 sensing.py（唯一真源）；这里保留一个名字，老测试和外部脚本还能用
def _swap_calibration(swap, book):
    return measure_supply(swap, book)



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
    my_units_source: str = "estimate"       # sold / no-book / estimate
    last_sale_ago: Optional[int] = None     # 这个模型我上一次成交是多少秒前（None = 最近没成交）
    farm_sales: int = 0                     # 我最近窗口内一共成交了多少笔（证明号池在出货）
    unlisted: bool = False                  # 我比公开最低价还便宜、撮合簿里却没有我这一档
    unlisted_rounds: int = 0                # 连续多少轮处于上面那个状态
    slot_count: int = 0                     # 撮合簿里我这一档一共几家（含对手）
    slot_method: str = ""                   # 我这个供给数是怎么测出来的
    slot_age: Optional[int] = None          # 这个数是多少秒前测的
    slot_stale: bool = False                # 已经陈旧，该重新复核
    rival_heavy: bool = False               # 对手是否明显比我多（决定让价 / 同价）
    market_min: Optional[float] = None
    last_rate: Optional[float] = None
    avg_price_in: Optional[float] = None
    # ---- 估计层给出的在线统计量（用户要能看到"为什么"）------------------
    ref_price: Optional[float] = None       # 市场主力价（跳过零星小档后的参照价）
    ref_units: int = 0                      # 主力档有几家
    thin_units: int = 0                     # 比主力价更便宜、但只是零星的卖家数
    max_pct_off: Optional[float] = None     # 这个模型当前生效的最高出价（折扣上限）
    max_pct_off_source: str = "global"      # model = 单模型单独设的 / global = 用全局
    share: Optional[float] = None           # 我的成交占市场成交的比例
    util: Optional[float] = None            # 产能利用率（1 = 全卖光）
    follow: Optional[float] = None          # 对手跟降倾向（0~1）
    sales_rate: Optional[float] = None      # 我这个模型的成交速率（笔/分钟）
    trial: str = ""                         # 正在验证的降价试次状态
    capacity_full: bool = False             # 产能是否吃满
    target_pct_off: Optional[float] = None
    target_price: Optional[float] = None
    delta_pp: Optional[float] = None
    capped: bool = False
    model_enabled: bool = True              # 这个模型我现在有没有在卖（停售 = False）
    # ---- 停售专用（界面在停售期间显示对手行情与恢复进度，不显示我的价）----
    pause_until: Optional[float] = None     # 停售到点时间
    pause_ref_pct: Optional[float] = None   # 停售那一刻的市场主力价（折扣）
    pause_gained_pp: Optional[float] = None # 市场回来多少 pp（>0 = 涨回去了 = 好事）
    pause_need_pp: Optional[float] = None   # 还差多少 pp 才算恢复
    reason_text: str = ""                   # 决策原因的中文整句（界面只显示这个）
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
            "myUnitsSource": self.my_units_source, "lastSaleAgo": self.last_sale_ago,
            "farmSales": self.farm_sales, "unlisted": self.unlisted,
            "unlistedRounds": self.unlisted_rounds,
            "slotCount": self.slot_count, "slotMethod": self.slot_method,
            "slotAge": self.slot_age, "slotStale": self.slot_stale,
            "rivalOver": self.rival_over, "rivalHeavy": self.rival_heavy,
            "marketMin": self.market_min, "marketMinPctOff": as_pct(self.market_min),
            "lastRate": self.last_rate, "lastRatePctOff": as_pct(self.last_rate),
            "avgPriceIn": self.avg_price_in,
            "refPrice": self.ref_price, "refPctOff": as_pct(self.ref_price),
            "refUnits": self.ref_units, "thinUnits": self.thin_units,
            "maxPctOff": self.max_pct_off, "maxPctOffSource": self.max_pct_off_source,
            "share": None if self.share is None else round(self.share, 4),
            "util": None if self.util is None else round(self.util, 4),
            "follow": None if self.follow is None else round(self.follow, 3),
            "salesRate": None if self.sales_rate is None else round(self.sales_rate, 3),
            "trial": self.trial, "capacityFull": self.capacity_full,
            "action": self.action, "reason": self.reason, "capped": self.capped,
            "modelEnabled": self.model_enabled,
            "pauseUntil": self.pause_until,
            "pauseRefPct": self.pause_ref_pct,
            "pauseGainedPp": None if self.pause_gained_pp is None else round(self.pause_gained_pp, 2),
            "pauseNeedPp": None if self.pause_need_pp is None else round(self.pause_need_pp, 2),
            "reasonText": self.reason_text,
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

    # -- 我最近真的卖掉了什么（唯一可信的"有效供给"证据）--------------------
    def _refresh_sales(self) -> dict:
        """增量拉成交流水：每个模型最后一次成交时间 + 累计笔数 + 最近窗口内笔数。

        为什么必须用我自己的成交流水：`/publisher/providers/{id}/asks` 的
        `totalTokenRequests` 是账号生命周期累计值，卖过 ≠ 现在有额度。实测
        cbcn/deepseek-v4.1-flash 累计看着"很有货"，但它已经是最便宜、市场 500+ 家在卖，
        我却一单不出 —— 只有真实成交能证明"我现在真卖得掉"。

        平台一页最多 100 行（约 20 秒的成交），而一轮通常间隔几分钟 —— 只拉一页会漏掉
        中间绝大部分成交。所以按时间戳水位**往前翻**，翻到已知数据或者翻页上限为止；
        正常情况下只需 1 次请求，成交很密集时才多花 1~2 次。
        """
        store = self.state.setdefault("supply", {})
        by_model: Dict[str, float] = {k: float(v) for k, v in (store.get("sales") or {}).items()}
        counts: Dict[str, int] = {k: int(v) for k, v in (store.get("sales_count") or {}).items()}
        recent = [[float(t), str(m)] for t, m in (store.get("sales_recent") or [])
                  if isinstance(t, (int, float)) and m]
        watermark = float(store.get("sales_watermark") or 0.0)

        fresh = 0
        new_by_model: Dict[str, int] = {}
        for page in range(1, LEDGER_MAX_PAGES + 1):
            try:
                data = self.hub.ledger(page=page, page_size=100)
            except Exception as e:  # noqa: BLE001
                self.log.warn(f"拉取成交流水失败（第 {page} 页，供给归因降级）: {e}")
                break
            rows = data.get("rows") or []
            if not rows:
                break
            oldest = None
            for row in rows:
                ts, model = _ts(row.get("created_at")), row.get("model")
                if ts is None:
                    continue
                oldest = ts if oldest is None else min(oldest, ts)
                if not model or ts <= watermark:
                    continue
                by_model[model] = max(by_model.get(model, 0.0), ts)
                counts[model] = counts.get(model, 0) + 1
                new_by_model[model] = new_by_model.get(model, 0) + 1
                recent.append([ts, model])
                fresh += 1
            # 已经翻到手头已知的旧数据（或没更多数据）就不再浪费请求
            if oldest is None or oldest <= watermark or not data.get("hasMore"):
                break

        now = time.time()
        if fresh:
            watermark = max([watermark] + [t for t, _ in recent])
            recent.sort()
            recent = recent[-LEDGER_KEEP:]
            store["sales"], store["sales_count"] = by_model, counts
            store["sales_recent"], store["sales_watermark"] = recent, watermark
        window_by_model: Dict[str, int] = {}
        for ts, model in recent:
            if now - ts <= SALES_WINDOW:
                window_by_model[model] = window_by_model.get(model, 0) + 1
        window_total = sum(window_by_model.values())
        if fresh:
            self.log.info(f"成交流水：新增 {fresh} 笔，最近 {SALES_WINDOW // 60} 分钟我共成交 {window_total} 笔")
        return {"by_model": by_model, "count_by_model": counts, "new_by_model": new_by_model,
                "window_by_model": window_by_model, "window_sales": window_total,
                "farm": window_total, "window": float(SALES_WINDOW), "now": now}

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
                "drained_ratio": _drained_ratio(u),
                "remaining_pct": _f(u.get("avgRemainingPct")),
            }
        for slug in (self.cfg.get("upstreams") or []):
            if not isinstance(slug, str) or not slug or slug in out:
                continue
            meta = next((u for u in (pool.get("upstreams") or [])
                         if u.get("upstreamSlug") == slug), None) or {}
            out[slug] = {"prefix": prefixes.get(slug) or meta.get("upstreamPrefix") or slug,
                         "routable": meta.get("routable"),
                         "quota": meta.get("avgRemainingPct"),
                         "drained_ratio": _drained_ratio(meta),
                         "remaining_pct": _f(meta.get("avgRemainingPct"))}
        if not out:
            self.log.warn("没有探测到任何 publisher upstream（/publisher/pool 为空或没配 upstreams）")
        return out

    # -- 主流程 -------------------------------------------------------------
    def run(self, live: bool = False) -> CycleReport:
        t0 = time.time()
        calls0 = self.hub.calls
        cfg = self.cfg

        # /market 只用于"目录是否滞后"的交叉校验和展示，不参与定价核心 ->
        # 每 3 轮取一次就够（省 2/3 的调用），拿不到也不影响决策。
        meta = self.state.setdefault("meta", {})
        round_no = int(meta.get("round_no") or 0) + 1
        meta["round_no"] = round_no
        market = meta.get("market_cache") or {}
        if round_no % 3 == 1 or not market:
            try:
                market = self.hub.market() or {}
                meta["market_cache"] = market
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
            self.log.warn(f"拉取 /publisher/pool 失败（继续，只是少了能接单账号数）: {e}")

        # 账号 token/额度更新后平台不会自己重探 -> 定期让平台重新检查一遍，
        # 否则新额度永远不生效（我这边会一直显示"没有可路由账号"）。只动探测，不改价。
        if live and self.recheck_due():
            res = self.recheck_accounts()
            if res.get("batches"):
                try:
                    pool = self.hub.pool()           # 检查完再看一次能接单账号
                except Exception:  # noqa: BLE001
                    pass

        upstreams = self.upstreams(cards, pool)
        if not upstreams:
            return CycleReport(duration=time.time() - t0, dry_run=not live,
                               calls=self.hub.calls - calls0)
        reads = self.hub.calls - calls0         # 采集阶段已用掉的请求（与模型数无关）
        sales = self._refresh_sales()           # 1 次请求：我最近的成交流水（供给归因用）
        by_uuid, by_upid = self._card_index(cards)
        report = CycleReport(dry_run=not live, upstreams=sorted(upstreams))
        written: Dict[str, Dict[str, Tuple[str, float]]] = {}
        cooldown = float(cfg.get("cooldown_seconds_per_model") or 0)

        # 本轮要改几个价，完全由决策决定，没有任何"这一轮最多改 N 个"的人为闸门：
        # 平台限流由 RateLimiter.wait() 自己阻塞等待，算好的决策一律当轮下发，绝不顺延。

        for slug, meta in upstreams.items():
            prefix = meta.get("prefix")
            if not prefix:
                self.log.warn(f"upstream {slug} 缺少 prefix，跳过")
                continue
            # 没可路由账号时不下发改价，但**行照常算出来**——否则界面会变成空表，
            # 看起来像坏了；而且"全部抽干"这件事必须让用户一眼看到。
            no_capacity = (meta.get("routable") == 0)
            if no_capacity:
                self.log.info(f"[{slug}] 当前没有可路由账号（routable=0）-> 本轮只诊断，不下发")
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
                result = self._handle_row(row, slug, prefix, by_uuid, by_upid, market,
                                          routable, report, written, cooldown,
                                          live and not no_capacity, sales=sales,
                                          capacity=meta)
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
                    market: dict, routable, report: CycleReport, written: dict,
                    cooldown: float, live: bool,
                    sales: Optional[dict] = None,
                    capacity: Optional[dict] = None) -> Optional[ModelResult]:
        """一个模型的一轮：感知 -> 估计 -> 控制 -> 安全 -> 写入 -> 记账。

        这一版把"读事实"和"做判断"彻底分开（v2.5 之前是揉在一起的）：
            sensing.build   只读平台数据，产出 ModelFacts（含双向差分实测的 k）
            estimate.update 维护这个模型的在线统计量（成交速率 / 份额 / 跟随倾向）
            control.decide  纯函数：给定事实 + 估计 -> 该干什么
            safety.screen   动作屏蔽 + 熔断：控制层想干的，这里决定允不允许
        """
        upid, uuid = row.get("upstreamModelId"), row.get("upstreamCatalogModelId")
        if not upid or not uuid:
            return None
        model_key = f"{prefix}/{upid}"
        if not model_selected(self.cfg, model_key):
            return None
        now = time.time()
        if not row.get("enabled"):
            # 手动停售：不参与比价、不改价，但**照样留一行**（否则界面上凭空消失，
            # 用户连"恢复"都没地方点）。停售期间只读观察：到点了、或者市场主力价
            # 回到停售之前的水平以上，就自动恢复竞价。
            card = by_uuid.get(uuid) or by_upid.get(upid)
            official = _f(row.get("officialInputPerMtok")) or 0.0
            pct = _f(row.get("pctOff"))
            rec = (self.state.get("paused") or {}).get(model_key) or {}
            ref_pct, ref_units, floor_pct = self._market_snapshot(card, official)
            anchor = _f(rec.get("refPct"))
            gained = None if (anchor is None or ref_pct is None) else anchor - ref_pct
            resume, why = self._resume_decision(rec, row, card, official,
                                               model_key, now, live)
            if not resume:
                left = int(max(0.0, float(rec.get("until") or 0) - now))
                left_txt = f"还有 {left // 60} 分 {left % 60} 秒" if left else "已到点"
                note = (control.text_for(Reason.HOLD_PAUSED) if not rec else
                        f"已停售 · {left_txt} · {why}")
                return ModelResult(
                    model=model_key, slug=slug, uuid=uuid, upstream_model=str(upid),
                    action="hold", reason=Reason.HOLD_PAUSED.value,
                    official=official, my_pct_off=pct,
                    my_price=(price_of(official, pct) if pct else None),
                    reason_text=note, model_enabled=False,
                    ref_price=(official * (1 - ref_pct / 100.0) if ref_pct else None),
                    ref_units=int(ref_units or 0),
                    floor=(official * (1 - floor_pct / 100.0) if floor_pct else None),
                    pause_until=_f(rec.get("until")),
                    pause_ref_pct=anchor, pause_gained_pp=gained,
                    pause_need_pp=(None if gained is None
                                   else max(0.0, RECOVER_PP - gained)))
            row = dict(row)
            row["enabled"] = True            # 本轮就当它已经恢复，继续正常比价 + 写价

        p = resolve(self.cfg, model_key)      # 单模型最高出价在这里生效
        cap_pct, cap_src = effective_max_pct(self.cfg, model_key)
        card = by_uuid.get(uuid) or by_upid.get(upid)
        sales = sales or {}
        capacity = capacity or {}

        supply_store = self.state.setdefault("supply", {})
        nobook_store = supply_store.setdefault("nobook", {})
        slot_store = supply_store.setdefault("slots", {})
        swap_store = supply_store.setdefault("swap", {})
        zero_store = supply_store.setdefault("zero", {})
        est_store = self.state.setdefault("estimate", {})

        # 「簿里没我」+「我到底有几家」都要跨轮记忆：单轮观测会被自己的改价弄瞎
        nb = nobook_store.get(model_key) or {}
        prev_on = bool(nb.get("on"))
        if prev_on and now - float(nb.get("ts") or 0) > NOBOOK_TTL:
            prev_on, prev_streak = False, 0        # 太久没确认过 -> 退回正常比价
        else:
            prev_streak = int(nb.get("streak") or 0)
        swap_rec = swap_store.get(model_key)
        if swap_rec and now - float(swap_rec.get("ts") or 0) > SWAP_TTL:
            swap_store.pop(model_key, None)
            swap_rec = None

        # ---- 感知层 ------------------------------------------------------
        facts = sensing.build(row, card, market.get(model_key), model_key,
                              routable=routable,
                              drained_ratio=capacity.get("drained_ratio"),
                              remaining_pct=capacity.get("remaining_pct"),
                              sales=sales, slot_rec=slot_store.get(model_key),
                              swap=swap_rec, prev_nobook=prev_on, streak=prev_streak)
        if facts is None:
            return None
        nobook_store[model_key] = {"on": facts.unlisted, "streak": facts.unlisted_rounds,
                                   "ts": now}

        # ---- 落盘实测结果 -------------------------------------------------
        sup = facts.supply or {}
        if sup.get("new") is not None:
            slot_store[model_key] = {"k": int(sup["new"]), "cnt": int(facts.tier_units),
                                     "ts": now, "method": "swap"}
            swap_store.pop(model_key, None)
            zero_store.pop(model_key, None)
        elif sup.get("zero_strike"):
            # 两条等式都在 0 上对上：可能真 0，也可能簿还没刷新 -> 连续攒够才算
            strikes = int((zero_store.get(model_key) or {}).get("n") or 0) + 1
            zero_store[model_key] = {"n": strikes, "ts": now}
            swap_store.pop(model_key, None)
            if strikes >= sensing.SLOT_ZERO_STRIKES:
                slot_store[model_key] = {"k": 0, "cnt": int(facts.tier_units),
                                         "ts": now, "method": "swap-zero"}
                zero_store.pop(model_key, None)
        elif sup.get("evaluated"):
            swap_store.pop(model_key, None)      # 对不上（对手也在动价）-> 样本作废

        report.examined += 1

        # ---- 估计层 ------------------------------------------------------
        est_prev = estimate.ModelEstimate.from_state(model_key, est_store.get(model_key))
        est = estimate.update(
            est_prev, facts,
            new_sales=int((sales.get("new_by_model") or {}).get(model_key) or 0),
            window_sales=int((sales.get("window_by_model") or {}).get(model_key) or 0),
            window=float(sales.get("window") or 1800.0), now=now)

        # ---- 控制层 ------------------------------------------------------
        d = control.decide(facts, est, p)
        if d.reason is Reason.ROLLBACK_INEFFECTIVE:
            est.rollback = False          # 已经回撤，别每轮都重复回撤
        if d.reason is Reason.REVERT_RAISE:
            est.revert_to = None          # 已经同步到市场价，别每轮都重复
        if d.reason is Reason.RECOVER_PRICE:
            est.recover_to = None         # 已经恢复合理价格，别每轮都重复

        d.reason_text = control.text_for(d.reason)

        # ---- 安全层（动作屏蔽 + 熔断）-------------------------------------
        # 试算（dry-run）用一份状态副本：只读地告诉你"会不会被拦"，绝不记账、
        # 也绝不触发熔断 —— 否则用户点几次「试算」就把当天额度烧光、把模型熔断。
        safety_state = self.state if live else copy.deepcopy(self.state)
        d, blocked = safety.screen(d, safety_state, now)
        if blocked:
            self.log.warn(f"  {model_key}: 系统自己停手了 —— {d.reason_text or blocked}")

        result = _to_result(d, market.get(model_key), row, slug, uuid, upid, routable)
        result.my_units_source = facts.my_units_source
        result.last_sale_ago = facts.last_sale_ago
        result.farm_sales = int((sales.get("window_sales") or 0))
        result.unlisted = facts.unlisted
        result.unlisted_rounds = facts.unlisted_rounds
        result.slot_count = int(facts.tier_units or 0)
        result.slot_method = str(sup.get("method") or ("uncalibrated" if facts.my_units is None else ""))
        result.slot_age = None if sup.get("age") is None else int(sup["age"])
        result.slot_stale = bool(sup.get("stale"))
        result.share = est.share
        result.util = est.util
        result.follow = est.follow
        result.sales_rate = est.rate
        result.trial = "pending" if est.trial_pending(now) else ("" if not est.trial else "")
        result.capacity_full = facts.capacity_full
        result.ref_price = facts.ref_price
        result.ref_units = int(facts.ref_units or 0)
        result.thin_units = int(facts.thin_units or 0)
        result.max_pct_off = cap_pct
        result.max_pct_off_source = cap_src
        self.log.decision({
            "model": model_key, "action": d.action, "reason": d.reason.value,
            "reasonText": d.reason_text, "note": d.note,
            "official": facts.official, "my_pct_off": d.my_pct_off, "my_price": d.my_price,
            "floor": d.floor, "rival_units": d.rival_units, "my_units": d.my_units,
            "my_units_source": facts.my_units_source, "unlisted": facts.unlisted,
            "last_sale_ago": facts.last_sale_ago, "farm_sales": result.farm_sales,
            "rival_over": result.rival_over,
            "rival_heavy": d.rival_heavy, "supply": d.supply,
            "my_model_enabled": result.my_model_enabled, "second": d.second,
            "market_min": facts.market_min, "last_rate": result.last_rate,
            "target_pct_off": d.target_pct_off, "target_price": d.target_price,
            "share": est.share, "util": est.util, "follow": est.follow,
            "sales_rate": est.rate, "capacity_full": facts.capacity_full,
            "safety_blocked": blocked or None,
            "dry_run": not live,
        })

        if d.reason is Reason.HOLD_SUSPICIOUS_FLOOR:
            self._webhook(f"⚠️ {model_key} 出现疑似恶意砸价: 最低价 {fmt(d.floor)}"
                          f"（官方 {fmt(facts.official)}），已拒绝跟随")

        # 估计结果先落盘（无论这一轮改不改价），下一轮才有连续性
        est_store[model_key] = est.to_state()

        if d.action != control.SET or d.target_pct_off is None:
            return result

        target = d.target_pct_off
        prev = (self.state.get("models") or {}).get(model_key) or {}
        if cooldown and prev.get("ts") and now - prev["ts"] < cooldown:
            left = int(cooldown - (now - prev["ts"]))
            self.log.info(f"  {model_key}: 冷却中（{left}s），目标 pctOff {fmt(target, 1)} 顺延")
            result.action = "hold"
            result.reason = Reason.HOLD_COOLDOWN.value
            result.note = _join(result.note, f"冷却中（{left}s），到点后下发 {fmt(target, 1)}%")
            return result

        line = (f"  {model_key}: pctOff {fmt(d.my_pct_off, 1)} -> {fmt(target, 1)}"
                f"  (价 {fmt(d.my_price)} -> {fmt(d.target_price)},"
                f" 最低价 {fmt(d.floor)}, 对手 {d.rival_units} / 我 {d.my_units},"
                f" {d.reason_text or d.reason.value})")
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

        # 记下这次改价的「改前簿」：下一轮拿到「改后簿」就能用双向差分把
        # 「我这个模型到底挂出了几家」精确算出来（k = 旧档少了几家 = 新档多了几家）。
        if facts.my_price:
            swap_store[model_key] = {
                "p0": float(facts.my_price), "p1": float(d.target_price or 0.0),
                "c00": sensing.count_at(facts.book_raw, facts.my_price),
                "c10": sensing.count_at(facts.book_raw, d.target_price),
                "ts": now,
            }
        # 降价要开一个"试次"：观察窗结束后用成交笔数判断这次降价到底有没有用
        est = estimate.start_trial(est, facts, target, now)
        est_store[model_key] = est.to_state()

        self.state.setdefault("models", {})[model_key] = {
            "pct_off": target, "price": d.target_price, "ts": now,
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
                    rec = (self.state.get("models") or {}).get(model_key)
                    if rec:
                        rec.pop("verify_fail", None)
                else:
                    out["mismatch"].append({"model": model_key, "want": round(float(target), 1),
                                            "got": got})
                    self.log.warn(f"  ⚠ 回读不一致 {model_key}: 期望 pctOff {fmt(target, 1)}, "
                                  f"平台显示 {fmt(got, 1)}（下一轮立刻重试）")
                    # 平台没收下这次改价 -> 清掉冷却时间戳，下一轮别被冷却挡住
                    rec = (self.state.get("models") or {}).get(model_key)
                    if rec:
                        rec["verify_fail"] = time.time()
                        rec["ts"] = 0
                    # 这次改价没生效 -> 改前/改后那对簿不能用来校准（会把 0 当成真值）
                    swap_all = (self.state.get("supply") or {}).get("swap")
                    if isinstance(swap_all, dict):
                        swap_all.pop(model_key, None)
        if out["checked"] and out["ok"] == out["checked"]:
            self.log.info(f"回读校验通过：{out['ok']}/{out['checked']} 个模型的价格已生效")
        elif out["mismatch"]:
            names = ", ".join(m["model"] for m in out["mismatch"][:5])
            self._webhook(f"⚠️ 回读不一致 {len(out['mismatch'])} 个：{names}（下一轮会自动重试）")
        return out

    # -- 主动校准（兜底 / 冷启动）--------------------------------------------
    def calibrate_slots(self, live: bool = False, step: float = PROBE_STEP_PP,
                        wait: float = PROBE_WAIT, rounds: int = PROBE_ROUNDS,
                        slug: Optional[str] = None) -> dict:
        """把「每个模型我到底挂出了几家」一次性精确量出来。

        为什么必须挪价：平台没有任何按模型字段能回答这个数（第 1~9 步探测结论），
        唯一随它变化的观测量是撮合簿，而撮合簿只在"我动了价"的时候才暴露我的家数。

        做法（实测 19/19 模型三条等式全部对上）：
            1. 全部模型统一往**更贵**挪 step pp（对手不会跟着涨价 -> 新档归我独占）
            2. 等公开簿刷新，记录「旧档少了几家」和「新档多了几家」
            3. 两条等式相等才采纳（k），最后挪回原价并确认恢复原值
        「更贵」这个方向是特意选的：这段时间接不到单，但绝不会亏钱。

        会真的改价！所以 live=False 时只演练（读一遍簿、算出要改成什么，不写）。
        """
        supply_store = self.state.setdefault("supply", {})
        slot_store = supply_store.setdefault("slots", {})
        report = {"ok": False, "live": live, "models": {}, "restored": None}
        slug = slug or self._pick_upstream()
        if not slug:
            report["error"] = "没有找到我有账号的 upstream"
            return report
        try:
            tab = self.hub.upstream_asks(slug)
            asks = {a.get("upstreamModelId"): a for a in (tab.get("asks") or [])}
            catalog = self.hub.catalog()
            cards = self._card_index(catalog)[1]
            # 槽位必须按 model_key（prefix/upid）存，否则主流程按 "cbcn/xxx" 读不到
            prefix = next((c.get("prefix") for c in catalog or []
                           if c.get("slug") == slug and c.get("prefix")), None) or slug
        except Exception as e:  # noqa: BLE001
            report["error"] = f"读取报价/目录失败: {e}"
            return report
        plan: Dict[str, dict] = {}
        for mid, a in asks.items():
            official = _f(a.get("officialInputPerMtok")) or 0.0
            ask0, p0 = _f(a.get("askInputPerMtok")) or 0.0, _f(a.get("pctOff"))
            if official <= 0 or ask0 <= 0 or p0 is None:
                continue                    # 未定价/图像模型：pctOff 没有意义
            book = parse_price_points(cards.get(mid) or {}, side="in")
            max_ask = _f(a.get("maxAskIn")) or 0.0
            lo = pct_of(official, max_ask) if max_ask else 50.0
            lo = max(50.0, 50.0 if lo is None else lo)
            room = p0 - lo
            if room < 0.3:
                continue                    # 已经贴着平台最贵价，没法再往上探
            p1 = round(p0 - min(step, room), 1)
            plan[mid] = {
                "uuid": a.get("upstreamCatalogModelId"), "p0": p0, "p1": p1,
                "ask0": ask0, "ask1": round(price_of(official, p1), 8),
                "c00": _cnt_at(book, ask0), "c10": _cnt_at(book, round(price_of(official, p1), 8)),
            }
        report["planned"] = {m: {"from": g["p0"], "to": g["p1"]} for m, g in plan.items()}
        if not plan:
            report["error"] = "没有可探测的模型（ask=0 或已贴平台最贵价）"
            return report
        if not live:
            report["ok"] = True
            report["note"] = "演练：没动任何价格"
            return report

        after: Dict[str, dict] = {}
        try:
            self.log.info(f"开始校准「我的有效挂出」：{len(plan)} 个模型统一 +{step}pp（更贵），"
                          f"期间接不到单但不会亏钱")
            for mid, g in plan.items():
                self.hub.set_ask(slug, g["uuid"], g["p1"])
            for _ in range(max(1, rounds)):
                time.sleep(max(5.0, float(wait)))
                tab2 = self.hub.upstream_asks(slug)
                asks2 = {a.get("upstreamModelId"): a for a in (tab2.get("asks") or [])}
                cards2 = self._card_index(self.hub.catalog())[1]
                settled = 0
                for mid, g in plan.items():
                    book = parse_price_points(cards2.get(mid) or {}, side="in")
                    after[mid] = {"pct": _f((asks2.get(mid) or {}).get("pctOff")),
                                  "c0": _cnt_at(book, g["ask0"]),
                                  "c1": _cnt_at(book, g["ask1"])}
                    seen = (after[mid]["c1"] or 0) > (g["c10"] or 0)
                    gone = (after[mid]["c0"] or 0) < (g["c00"] or 0)
                    if seen or gone:
                        settled += 1
                if settled >= max(1, int(len(plan) * 0.9)):
                    break
        finally:
            self.log.info("校准结束，正在把价格全部还原")
            for mid, g in plan.items():
                try:
                    self.hub.set_ask(slug, g["uuid"], g["p0"])
                except Exception as e:  # noqa: BLE001
                    self.log.err(f"  !! {mid} 还原失败（请手动改回 pctOff {g['p0']}）: {e}")

        restored = 0
        for _ in range(max(1, rounds)):
            time.sleep(max(5.0, float(wait)))
            try:
                tab3 = self.hub.upstream_asks(slug)
                asks3 = {a.get("upstreamModelId"): a for a in (tab3.get("asks") or [])}
                cards3 = self._card_index(self.hub.catalog())[1]
            except Exception as e:  # noqa: BLE001
                self.log.warn(f"还原确认读取失败: {e}")
                break
            restored = 0
            for mid, g in plan.items():
                pct = _f((asks3.get(mid) or {}).get("pctOff"))
                book = parse_price_points(cards3.get(mid) or {}, side="in")
                if pct is not None and abs(pct - g["p0"]) < 0.05 \
                        and _cnt_at(book, g["ask0"]) == g["c00"]:
                    restored += 1
            if restored >= max(1, int(len(plan) * 0.9)):
                break
        report["restored"] = f"{restored}/{len(plan)}"

        for mid, g in plan.items():
            af = after.get(mid) or {}
            k1 = None if af.get("c0") is None else g["c00"] - af["c0"]
            k2 = None if af.get("c1") is None else af["c1"] - (g["c10"] or 0)
            agree = k1 is not None and k2 is not None and k1 == k2 and k1 >= 0
            report["models"][mid] = {"k": k1 if agree else None, "old": k1, "new": k2,
                                     "tier": g["c00"], "agree": bool(agree)}
            if agree:
                slot_store[f"{prefix}/{mid}"] = {"k": int(k1), "cnt": int(g["c00"]),
                                                 "ts": time.time(), "method": "probe"}
        good = sum(1 for v in report["models"].values() if v["agree"])
        report["ok"] = True
        report["agreed"] = f"{good}/{len(plan)}"
        self.log.info(f"校准完成：{good}/{len(plan)} 个模型三条等式一致，已还原 {restored}/{len(plan)}")
        return report

    # -- 让平台重新检查账号（否则账号更新了平台不生效）------------------------
    def recheck_accounts(self, slug: Optional[str] = None, target: str = "recoverable",
                         limit: int = 6, max_batches: int = 5) -> dict:
        """调 POST /publisher/providers/recheck-bulk，把「我更新的账号」让平台重新探测。

        平台侧不会自动感知 token/额度变化，不 recheck 的话新额度一直不生效，
        我这边就永远是「没有可路由账号」。

        ⚠ 每一行都是一次**真实的上游探测**（平台自己说的 "each row is a real upstream
        probe"），所以一批不能大：`limit=6` 大约几秒，`limit=100` 会直接超过 HTTP 超时。
        翻页靠 `nextCursor` + `more`，剩下的下一轮继续。
        """
        slug = slug or self._pick_upstream()
        out: Dict[str, Any] = {"ok": False, "slug": slug, "target": target,
                               "batches": 0, "probed": 0, "recovered": 0}
        if not slug:
            out["error"] = "没有找到我有账号的 upstream"
            return out
        after = None
        for _ in range(max(1, int(max_batches))):
            try:
                data = self.hub.recheck_bulk(slug, target=target, limit=limit, after_id=after)
            except Exception as e:  # noqa: BLE001
                out["error"] = f"{type(e).__name__}: {e}"
                self.log.warn(f"重新检查账号失败（{slug}，{out['batches']} 批后）: {e}")
                break
            out["batches"] += 1
            out["probed"] += int(data.get("checked") or 0)
            out["recovered"] += int(data.get("recovered") or 0)
            out["last"] = data
            after = data.get("nextCursor")
            if not after or not data.get("more"):
                break
        out["ok"] = not out.get("error")
        if out["batches"]:
            # 只有真的打通过才记账（失败了下一轮重试，别等半小时）
            prev = (self.state.get("recheck") or {}).get(slug) or {}
            idle = 0 if out["recovered"] else int(prev.get("idle") or 0) + 1
            self.state.setdefault("recheck", {})[slug] = {
                "ts": time.time(), "target": target, "probed": out["probed"],
                "recovered": out["recovered"], "idle": idle}
            self.log.info(f"已让平台重新检查账号（{slug}：{out['probed']} 个 / "
                          f"{out['batches']} 批，恢复 {out['recovered']}）")
        return out

    # -- 什么时候该 recheck ------------------------------------------------
    def recheck_due(self) -> bool:
        """要不要让平台重新探测账号（每一行都是一次真实上游探测，很贵）。

        实测代价：每 30 分钟 5 批 = 30 次探测、约 25 秒；26 次里只恢复了 1 个号。
        所以改成「有证据才探 + 连续空转就退避」：

            · 上次探完一个都没恢复 -> 间隔翻倍（最多 4 倍，即 30 分钟变 2 小时）
            · 恢复过账号           -> 回到基础间隔
            · 能接单账号数明显掉了  -> 不等间隔，立刻探（大概率真有额度回来了）
        """
        minutes = float(self.cfg.get("recheck_minutes") or 0)
        if minutes <= 0:
            return False
        recs = [v for v in (self.state.get("recheck") or {}).values() if isinstance(v, dict)]
        if not recs:
            return True
        last = max(recs, key=lambda v: float(v.get("ts") or 0))
        idle = int(last.get("idle") or 0)
        every = minutes * 60 * min(4.0, 2.0 ** min(2, idle))
        return (time.time() - float(last.get("ts") or 0)) >= every

    @staticmethod
    def _market_snapshot(card: Optional[dict], official: float):
        """目录卡 -> (主力价折扣%, 主力档家数, 最低价折扣%)。停售期间就显示这几个数。"""
        if not card or not official:
            return None, 0, None
        try:
            units = ladder_map.build_ladder(card, None, 0, side="in").units
        except Exception:                      # noqa: BLE001
            return None, 0, None
        if not units:
            return None, 0, None
        ref_price, ref_units = sensing.market_reference(units)[:2]
        floor_pct = pct_of(official, units[0][0])
        return ((pct_of(official, ref_price) if ref_price else None),
                int(ref_units or 0), floor_pct)

    @staticmethod
    def _market_ref(card: Optional[dict], official: float) -> Tuple[Optional[float], int]:
        ref_pct, ref_units, _floor = Engine._market_snapshot(card, official)
        return ref_pct, ref_units

    def _resume_decision(self, rec: dict, row: dict, card: Optional[dict],
                         official: float, model_key: str, now: float,
                         live: bool) -> Tuple[bool, str]:
        """停售的模型该不该恢复竞价？返回 (是否恢复, 原因说明)。

        两条判据，任一成立就恢复：
          1) 市场主力价回到停售之前的水平以上（对手的自动程序已经把价抬回去了）
          2) 停售时长到了（默认 30 分钟）—— 不能一直不卖
        恢复会真的把平台开关打开（live 时），并且同一轮就重新定价。
        """
        if not rec:
            # 没有停售记录（可能是别处手动关的）：给一个默认窗口，照常等
            rec = {"until": now + PAUSE_MINUTES * 60, "refPct": None, "auto": True}
            self.state.setdefault("paused", {})[model_key] = rec
        ref_pct, _units, _floor = self._market_snapshot(card, official)
        why = ""
        if rec.get("refPct") is not None and ref_pct is not None:
            gained = float(rec["refPct"]) - float(ref_pct)     # >0 = 市场比停售时更贵
            if gained >= RECOVER_PP - 1e-9:
                why = (f"市场主力价已经从 {fmt(float(rec['refPct']), 1)}% 回到 "
                       f"{fmt(ref_pct, 1)}%（对手的自动程序抬回去了 {gained:.1f}pp）")
                resume = True
            else:
                why = (f"市场主力价还在 {fmt(ref_pct, 1)}%，比停售时只回来了 "
                       f"{max(0.0, gained):.1f}pp（要 {RECOVER_PP:.1f}pp）")
                resume = False
        else:
            resume = False
            why = "市场主力价还没读出来"
        if not resume and float(rec.get("until") or 0) <= now:
            why = "停售时长到了，先恢复竞价（市场没回来也总比一直不卖好）"
            resume = True
        if resume:
            if live:
                try:
                    self.hub.set_model_enabled(rec.get("slug"), rec.get("uuid"), True)
                except Exception as e:      # noqa: BLE001
                    self.log.err(f"  {model_key}: 自动恢复失败 {e}")
                    return False, f"自动恢复失败：{e}"
                self.log.info(f"  {model_key}: 自动恢复竞价 —— {why}")
            (self.state.get("paused") or {}).pop(model_key, None)
        return resume, why

    def _pick_upstream(self) -> Optional[str]:
        """挑一个我有账号的 upstream（校准一次只动一个 tab，避免一次改太多）。"""
        for slug in (self.cfg.get("upstreams") or []):
            if isinstance(slug, str) and slug:
                return slug
        try:
            pool = self.hub.pool()
        except Exception:  # noqa: BLE001
            return None
        best = None
        for u in (pool.get("upstreams") or []):
            slug = u.get("upstreamSlug")
            if slug and (u.get("total") or 0) > 0:
                if best is None or (u.get("total") or 0) > (best[1] or 0):
                    best = (slug, u.get("total"))
        return best[0] if best else None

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
        capped=d.capped, model_enabled=d.model_enabled,
        reason_text=d.reason_text, note=d.note,
    )
