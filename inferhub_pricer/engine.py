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
from .ladder import build_ladder, parse_price_points
from .log import Log
from .params import model_selected, resolve
from .price import close_price, fmt, pct_of, price_of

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


def _cnt_at(book, price) -> int:
    """撮合簿里某个价位有几家卖家（簿里没有这个价位 = 0 家）。"""
    if not price:
        return 0
    for p, c in book or ():
        if close_price(p, price):
            return int(c or 0)
    return 0


def _swap_calibration(swap: Optional[dict], book) -> Tuple[Optional[int], bool, bool]:
    """用「一次改价的改前簿 vs 改后簿」把「我到底挂出了几家」算出来。

    原理（实测验证，19/19 模型三条等式全部对上，见 AGENTS.md 2.1）：
    pctOff 是按模型统一下发的，所以我改一次价，我这 k 个账号会**整批**一起走。
    于是同一次改价能给出两条**互相独立**的等式：

        ① k = c(P0)_前 − c(P0)_后     我离开后，原来那一档少了几家
        ② k = c(P1)_后 − c(P1)_前     我到达后，新的一档多了几家

    两条必须相等才采纳；不相等说明对手同期也在动价，这批数据作废、等下次。

    返回 (k, zero_strike, evaluated)：
        k            可信的实测值（正数），None 表示没拿到可信样本
        zero_strike  两条都在 0 上对上了 —— 但"真 0"和"簿还没刷新"表现一样，
                     所以调用方要连续攒够 SLOT_ZERO_STRIKES 次才敢认 0。
        evaluated    这次样本是否已经真正评估过（无论结果如何）
    """
    if not swap:
        return None, False, False
    ts = _f(swap.get("ts")) or 0.0
    if time.time() - ts < SWAP_MIN_AGE:
        return None, False, False                # 公开簿 40~60 秒才刷新，太早看不出变化
    p0, p1 = _f(swap.get("p0")), _f(swap.get("p1"))
    c00, c10 = _i(swap.get("c00")), _i(swap.get("c10"))
    if not p0 or not p1 or c00 is None:
        return None, False, True
    c01, c11 = _cnt_at(book, p0), _cnt_at(book, p1)
    k_from_old = int(c00) - int(c01)
    k_from_new = int(c11) - int(c10 or 0)
    if c00 == 0 and c01 == 0 and k_from_new > 0:
        # 改价前我压根不在簿里（这个模型没挂出我的单）-> 只能靠"新档多出来的"这一条
        return k_from_new, False, True
    if k_from_old != k_from_new or k_from_old < 0:
        return None, False, True                 # 对手也在动价 -> 对不上，丢弃
    if k_from_old == 0:
        return None, True, True                  # 可能是真 0，也可能没刷新 -> 攒证据
    return k_from_old, False, True


def _slot_state(slot) -> Tuple[Optional[int], Optional[float], str]:
    """读跨轮记忆里的实测值：(k, 测出来的时间, 怎么测的)。

    没有时间戳的一律不采信：额度会变，来路不明的旧数字比"没数字"更危险
    （老版本 state.json 里存的是裸整数，直接丢掉重测）。
    """
    rec = slot if isinstance(slot, dict) else ({} if slot is None else {"k": slot})
    k, ts, method = _i(rec.get("k")), _f(rec.get("ts")), str(rec.get("method") or "")
    if k is None or not ts:
        return None, None, ""
    if time.time() - ts > SLOT_MAX_TTL:
        return None, None, ""
    return k, ts, method


def build_context(row: dict, card_model: Optional[dict], market_row: Optional[dict],
                  model_key: str, p: dict, routable: Optional[int] = None,
                  sales: Optional[dict] = None,
                  prev_nobook: bool = False, streak: int = 0,
                  slot: Optional[dict] = None,
                  swap: Optional[dict] = None) -> Optional[Context]:
    """平台数据 -> 决策上下文。这一层只负责"读事实"，不做任何判断。

    唯一的例外是「我到底挂出了几家」：平台没有这个字段，只能靠撮合簿差分实测
    （见 `_swap_calibration`），所以要把跨轮记忆（slot / swap）带进来。
    """
    official = _f(row.get("officialInputPerMtok"))
    if official is None or official <= 0:
        return None
    capacity = None if routable is None else max(0, int(routable))
    my_pct = _f(row.get("pctOff"))
    my_ask = _f(row.get("askInputPerMtok"))

    # 未定价（ask=0）算"我没上架"：平台默认折扣实测是 100（= 白送），绝不能拿来上架
    not_priced = my_ask is not None and my_ask <= 0
    if not_priced:
        my_ask = None
    elif my_ask is None and my_pct is not None:
        my_ask = price_of(official, my_pct)

    enabled = _i(row.get("enabledProviderCount")) if row.get("enabled") else 0
    listed = max(0, int(enabled or 0) - (_i(row.get("planBlockedProviderCount")) or 0))

    # ---- 撮合簿：book_min = 市场最低价，cnt = 我这个价位一共有几家 ----------
    book = parse_price_points(card_model, side="in")
    book_min = book[0][0] if book else None
    cnt = _cnt_at(book, my_ask)

    # ---- 「我到底挂出了几家」：只认实测 ------------------------------------
    slot_k, slot_ts, slot_method = _slot_state(slot)
    if capacity is not None and capacity <= 0 and slot_k != 0:
        slot_k, slot_ts, slot_method = 0, time.time(), "routable0"   # 一个号都路由不了
    slot_new, zero_strike, swap_eval = _swap_calibration(swap, book)
    if slot_new is not None:
        slot_k, slot_ts, slot_method = slot_new, time.time(), "swap"
    if slot_k is not None and cnt and cnt < slot_k:
        slot_k = cnt                       # 平台说我的账号变少了（额度流失）-> 立刻跟随

    # 剔除自己：删掉"我这么多"家，剩下才是真对手。
    # 还没实测出来时只敢删 1 家 —— 删整档会把别人一起删掉，然后误判"我最便宜"去涨价。
    remove = min(cnt, max(0, int(slot_k))) if slot_k is not None else min(cnt, 1)
    ladder = build_ladder(card_model, my_ask, remove, side="in")

    # ---- 两份公开数据打架 = 目录还没刷新 -> 本轮不下"簿里没我"的结论 --------
    market_min = _f((market_row or {}).get("minAskIn"))
    laggy = bool(market_min and book_min
                 and abs(float(market_min) - float(book_min)) > float(book_min) * 1e-6)
    no_book, streak = _book_state(my_ask, book_min, laggy, prev_nobook, streak)

    units, source, last_ago, farm_n = _supply_units(
        sales, model_key, slot_k, cnt=cnt, listed=listed, capacity=capacity, no_book=no_book)

    my_price = None if not_priced else (
        my_ask if my_ask is not None else
        (price_of(official, my_pct) if my_pct is not None else None))

    return Context(
        model=model_key,
        official=official,
        my_pct_off=None if not_priced else my_pct,
        my_price=my_price,
        comp_prices=ladder.prices,
        rival_units=ladder.floor_units,
        my_units=units,
        my_units_source=source,
        slot=slot_k,
        slot_new=slot_new,
        slot_zero_strike=zero_strike,
        swap_evaluated=swap_eval,
        slot_count=cnt,
        slot_stale=bool(slot_ts and time.time() - slot_ts > SLOT_TTL),
        slot_age=None if not slot_ts else time.time() - slot_ts,
        slot_method=slot_method,
        book_raw=tuple(book),
        unlisted=no_book,
        unlisted_rounds=streak,
        last_sale_ago=last_ago,
        farm_sales=farm_n,
        supply_units=ladder.supply_units,
        market_min=market_min,
        max_ask_price=_f(row.get("maxAskIn")),
        my_capacity=capacity,
        upstream_listed=listed,
    )


def _book_state(my_ask: Optional[float], book_min: Optional[float], laggy: bool,
                prev: bool, streak: int) -> Tuple[bool, int]:
    """撮合簿状态机：返回 (是否"平台没挂我的单", 连续观察到该状态的轮数)。

    为什么需要记忆：我的价一旦挪到别人也占着的价位上，"簿里有没有这一档"就不再能
    证明是我，单轮观测会失明。所以：

        my_ask < 簿里最低价              -> 簿里没我（definitive），连续 2 轮才确认
        之前确认过、而最低价跌到我的价    -> 我被挂出来了（definitive，立刻恢复）
        其它（我等于/高于别人占着的价位）  -> 保持上一次结论，不翻来覆去
        两份公开数据打架（目录没刷新）     -> 本轮不下结论
    """
    if laggy or book_min is None or my_ask is None:
        return prev, streak
    if my_ask < book_min * (1 - 1e-9):
        n = streak + 1
        return (prev or n >= BOOK_MIN_ROUNDS), n
    if prev and my_ask <= book_min * (1 + 1e-9):
        return False, 0
    return prev, streak


def _supply_units(sales: Optional[dict], model_key: str, slot: Optional[int],
                  cnt: int, listed: int, capacity: Optional[int],
                  no_book: bool):
    """算「我这个模型的有效供给」并说明来源。

    优先级：
        slot 有值        实测值（撮合簿双向差分，唯一可信的按模型口径）
        最近有成交       sold（正向证据：真卖掉过 = 一定有货）
        簿里没有我       no-book -> 0（平台没挂我的单）
        以上都没有       estimate（按"这一档都是我、再用能接单数封顶"估）
    """
    window = float((sales or {}).get("window") or SALES_WINDOW)
    farm_n = int((sales or {}).get("farm") or 0)
    last_ts = (sales or {}).get("by_model", {}).get(model_key)
    now = float((sales or {}).get("now") or time.time())
    last_ago = None if not last_ts else int(max(0.0, now - float(last_ts)))

    if slot is not None:
        return max(0, int(slot)), "measured", last_ago, farm_n
    # 「最近成交过」只能证明**有货**（>0），不能证明有几家 ——
    # 绝不能拿"我这一档一共几家"当我的家数（那一档里绝大多数是别人）。
    est = (min(cnt, capacity) if capacity is not None else cnt) if cnt > 0 else 0
    if last_ago is not None and last_ago <= window:
        return max(1, est), "sold", last_ago, farm_n
    if no_book:
        return 0, "no-book", last_ago, farm_n
    if cnt > 0:
        return est, "estimate", last_ago, farm_n
    return (min(listed, capacity) if capacity is not None else listed), "estimate", last_ago, farm_n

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
            "myUnitsSource": self.my_units_source, "lastSaleAgo": self.last_sale_ago,
            "farmSales": self.farm_sales, "unlisted": self.unlisted,
            "unlistedRounds": self.unlisted_rounds,
            "slotCount": self.slot_count, "slotMethod": self.slot_method,
            "slotAge": self.slot_age, "slotStale": self.slot_stale,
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

    # -- 我最近真的卖掉了什么（唯一可信的"有效供给"证据）--------------------
    def _refresh_sales(self) -> dict:
        """增量拉成交流水，累计「每个模型最后一次成交是什么时候」。

        为什么不用累计计数：`/publisher/providers/{id}/asks` 的 `totalTokenRequests`
        是账号生命周期内的累计值，卖过 ≠ 现在有额度。实测 cbcn/deepseek-v4.1-flash
        累计看着"很有货"，但它已经是最便宜、市场 500+ 家在卖，我却一单不出 ——
        只有我自己的成交流水能证明"我现在真卖得掉"。

        平台一页最多 100 行（约 20 秒的成交），而一轮通常间隔几分钟 —— 只拉一页会漏掉
        中间绝大部分成交。所以按时间戳水位**往前翻**，翻到已知数据或者翻页上限为止；
        正常情况下只需 1 次请求，成交很密集时才多花 1~2 次。
        """
        store = self.state.setdefault("supply", {})
        by_model: Dict[str, float] = {k: float(v) for k, v in (store.get("sales") or {}).items()}
        stamps: List[float] = [float(x) for x in (store.get("sales_ts") or [])]
        watermark = float(store.get("sales_watermark") or 0.0)

        fresh = 0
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
                stamps.append(ts)
                fresh += 1
            # 已经翻到手头已知的旧数据（或没更多数据）就不再浪费请求
            if oldest is None or oldest <= watermark or not data.get("hasMore"):
                break
        if fresh:
            watermark = max(stamps)
            stamps = sorted(stamps)[-LEDGER_KEEP:]
            store["sales"], store["sales_ts"], store["sales_watermark"] = by_model, stamps, watermark

        now = time.time()
        farm = sum(1 for ts in stamps if now - ts <= SALES_WINDOW)
        if fresh:
            self.log.info(f"成交流水：新增 {fresh} 笔，最近 {SALES_WINDOW // 60} 分钟我共成交 {farm} 笔")
        return {"by_model": by_model, "farm": farm, "window": SALES_WINDOW, "now": now}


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
                                          routable, report, written, cooldown, cap,
                                          live and not no_capacity, sales=sales)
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
                    cooldown: float, cap: Optional[int], live: bool,
                    sales: Optional[dict] = None) -> Optional[ModelResult]:
        upid, uuid = row.get("upstreamModelId"), row.get("upstreamCatalogModelId")
        if not upid or not uuid:
            return None
        model_key = f"{prefix}/{upid}"
        if not model_selected(self.cfg, model_key):
            return None
        if not row.get("enabled"):
            return None

        p = resolve(self.cfg, model_key)      # 单模型最高出价在这里生效
        card = by_uuid.get(uuid) or by_upid.get(upid)
        # 「簿里没我」+「我到底有几家」都要跨轮记忆：单轮观测会被自己的改价弄瞎
        supply_store = self.state.setdefault("supply", {})
        nb_store = supply_store.setdefault("nobook", {})
        slot_store = supply_store.setdefault("slots", {})
        swap_store = supply_store.setdefault("swap", {})
        zero_store = supply_store.setdefault("zero", {})
        rec = nb_store.get(model_key) or {}
        prev_on = bool(rec.get("on"))
        if prev_on and time.time() - float(rec.get("ts") or 0) > NOBOOK_TTL:
            prev_on, prev_streak = False, 0        # 太久没确认过 -> 退回正常比价
        else:
            prev_streak = int(rec.get("streak") or 0)
        swap_rec = swap_store.get(model_key)
        if swap_rec and time.time() - float(swap_rec.get("ts") or 0) > SWAP_TTL:
            swap_store.pop(model_key, None)        # 太久没等到 → 作废
            swap_rec = None
        ctx = build_context(row, card, market.get(model_key), model_key, p,
                            routable=routable, sales=sales,
                            prev_nobook=prev_on, streak=prev_streak,
                            slot=slot_store.get(model_key),
                            swap=swap_rec)
        if ctx is None:
            return None
        nb_store[model_key] = {"on": ctx.unlisted, "streak": ctx.unlisted_rounds,
                               "ts": time.time()}
        # ---- 落盘实测结果 ----------------------------------------------------
        if ctx.slot_new is not None:
            slot_store[model_key] = {"k": int(ctx.slot_new), "cnt": int(ctx.slot_count),
                                     "ts": time.time(), "method": "swap"}
            swap_store.pop(model_key, None)
            zero_store.pop(model_key, None)
        elif ctx.slot_zero_strike:
            # 两条等式都在 0 上对上：可能真 0，也可能簿还没刷新 -> 连续攒够才算
            strikes = int((zero_store.get(model_key) or {}).get("n") or 0) + 1
            zero_store[model_key] = {"n": strikes, "ts": time.time()}
            swap_store.pop(model_key, None)
            if strikes >= SLOT_ZERO_STRIKES:
                slot_store[model_key] = {"k": 0, "cnt": int(ctx.slot_count),
                                         "ts": time.time(), "method": "swap-zero"}
                zero_store.pop(model_key, None)
        elif ctx.swap_evaluated:
            swap_store.pop(model_key, None)      # 对不上（对手也在动价）-> 这批样本作废
        if ctx.slot is not None and ctx.slot_method != "routable0":
            old = slot_store.get(model_key)
            old_k = _i(old.get("k")) if isinstance(old, dict) else _i(old)
            if old_k != int(ctx.slot):
                # 平台说我的账号数变了（额度流失 / 新账号上线）-> 立刻跟随并重新计时
                slot_store[model_key] = {"k": int(ctx.slot), "cnt": int(ctx.slot_count),
                                         "ts": time.time(), "method": ctx.slot_method}

        report.examined += 1
        d = decide(ctx, p)
        market_row = market.get(model_key)
        result = _to_result(d, market_row, row, slug, uuid, upid, routable)
        result.my_units_source = ctx.my_units_source
        result.last_sale_ago = ctx.last_sale_ago
        result.farm_sales = ctx.farm_sales
        result.unlisted = ctx.unlisted
        result.unlisted_rounds = ctx.unlisted_rounds
        result.slot_count = int(ctx.slot_count or 0)
        result.slot_method = ctx.slot_method or ("uncalibrated" if ctx.slot is None else "")
        result.slot_age = None if ctx.slot_age is None else int(ctx.slot_age)
        result.slot_stale = ctx.slot_stale
        self.log.decision({
            "model": model_key, "action": d.action, "reason": d.reason.value, "note": d.note,
            "official": ctx.official, "my_pct_off": d.my_pct_off, "my_price": d.my_price,
            "floor": d.floor, "rival_units": d.rival_units, "my_units": d.my_units,
            "my_units_source": ctx.my_units_source, "unlisted": ctx.unlisted,
            "last_sale_ago": ctx.last_sale_ago, "farm_sales": ctx.farm_sales,
            "rival_over": result.rival_over,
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
        # 记下这次改价的「改前簿」：下一轮拿到「改后簿」就能用双向差分把
        # 「我这个模型到底挂出了几家」精确算出来（k = 旧档少了几家 = 新档多了几家）。
        if d.my_price:
            swap_store[model_key] = {
                "p0": float(d.my_price), "p1": float(d.target_price or 0.0),
                "c00": _cnt_at(ctx.book_raw, d.my_price),
                "c10": _cnt_at(ctx.book_raw, d.target_price),
                "ts": time.time(),
            }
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
            cards = self._card_index(self.hub.catalog())[1]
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
                slot_store[mid] = {"k": int(k1), "cnt": int(g["c00"]),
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
            self.state.setdefault("recheck", {})[slug] = {
                "ts": time.time(), "target": target, "probed": out["probed"],
                "recovered": out["recovered"]}
            self.log.info(f"已让平台重新检查账号（{slug}：{out['probed']} 个 / "
                          f"{out['batches']} 批，恢复 {out['recovered']}）")
        return out

    # -- 什么时候该 recheck ------------------------------------------------
    def recheck_due(self) -> bool:
        minutes = float(self.cfg.get("recheck_minutes") or 0)
        if minutes <= 0:
            return False
        last = ((self.state.get("recheck") or {}).values() or [{}])
        last_ts = max((float(v.get("ts") or 0) for v in last if isinstance(v, dict)), default=0.0)
        return (time.time() - last_ts) >= minutes * 60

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
        capped=d.capped, note=d.note,
    )
