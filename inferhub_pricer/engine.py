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
SLOT_PROBE_TTL = 20 * 60          # 写入"只有我能占的价"之后，多久之内观察到的档位家数算校准
LEDGER_KEEP = 4000                # 流水时间戳最多留这么多条（约 = 最近几千笔）
LEDGER_MAX_PAGES = 3              # 一轮最多翻几页成交流水（平台一页最多 100 行）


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
                  sales: Optional[dict] = None,
                  prev_nobook: bool = False,
                  streak: int = 0,
                  slot: Optional[int] = None,
                  probe: Optional[dict] = None) -> Optional[Context]:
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

    # ---- 我在这个模型上"挂着的账号数"（只用于展示，不可用于剔除自己）----
    # enabledProviderCount 实测是 **upstream 级**的（21 个模型全是 175，连图像模型都是），
    # 不能当"这个模型上有几个账号"。真正能用的数字见下面 slot 的测量。
    enabled = _i(row.get("enabledProviderCount")) if row.get("enabled") else 0
    blocked = _i(row.get("planBlockedProviderCount")) or 0
    listed = max(0, int(enabled or 0) - int(blocked))     # upstream 口径，仅供参考
    capacity = None if routable is None else max(0, int(routable))

    my_ask_in = _f(row.get("askInputPerMtok"))
    not_priced = my_ask_in is not None and my_ask_in <= 0      # 平台给了 0 价 = 还没定价
    if not_priced:
        my_ask_in = None
    elif my_ask_in is None and my_pct is not None and o_in:
        my_ask_in = price_of(o_in, my_pct)

    # ---- 我在撮合簿里那一档的家数 = 平台认为我有几个账号在卖 ----
    # 实测（改价前后对照）：这一档的卖家数**就是**我这个模型上真正能接单的账号数
    # （glm-5.3 是 2，deepseek-v4-flash 是 12；没额度时这一档根本不存在 = 0）。
    book = parse_price_points(card_model, side="in")      # 未剔除我：原始撮合簿
    book_min = book[0][0] if book else None
    cnt = 0
    if my_ask_in is not None:
        for price, c in book:
            if close_price(price, my_ask_in):
                cnt = int(c or 0)
                break

    # 校准：上一轮我写的是一个"只有我能占"的价（让价一格 / 停在最低价下方 / 涨价），
    # 这一轮簿里出现了它 -> 这一档的家数就是我的真实槽位，记下来以后别再猜。
    # 注意：落回"同价"那种写法不算（那一档本来就有别人），所以由 probe.unique 把关。
    slot_measured = None
    if cnt > 0:
        probed = (probe and probe.get("unique") and my_ask_in is not None
                  and close_price(my_ask_in, _f(probe.get("price")))
                  and time.time() - float(probe.get("ts") or 0) <= SLOT_PROBE_TTL)
        if probed:
            slot_measured = cnt
    slot = slot_measured if slot_measured is not None else (slot if slot and slot > 0 else None)
    if slot is not None and cnt and cnt < slot:
        slot = cnt                 # 平台说我的账号变少了（额度流失）-> 立刻跟随
    if cnt > 0:
        # 展示/比值用的"我的账号数"：校准过就用实测值，否则先按"这档都是我"估、并用能接单数封顶
        units_slot = slot if slot else (cnt if capacity is None else min(cnt, capacity))
        # 剔除自己：校准过才敢剔到整档；没校准时至少留 1 家（可能是别人，不能跟着一起剔掉）
        remove = min(cnt, slot) if slot else min(cnt, 1)
    else:
        # 我的价不在簿里、而且比最低价还贵 -> 只是"还没跟到市场价"，不能据此说我没货
        units_slot = listed if capacity is None else min(listed, capacity)
        remove = 0

    ladder = build_ladder(card_model, my_ask_in, remove, side="in")
    comp_prices = ladder.scaled(factor).prices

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

    # ---- 精准判断「我到底有没有在售的有效供给」----
    # 实测规律（21 个模型全量对照）：我在售时，我的挂单价**就是**公开撮合簿里的最低价
    # （簿里那一档就是我）。反过来，我比公开最低价还便宜、簿里却没有我这一档 ——
    # 就是平台**没把我的卖单挂出去**（这个模型上一个账号都接不了单）。
    # 这正是 "cbcn/deepseek-v4.1-flash 我比最低价便宜 3pp 却一单不出" 的原因。
    # 两份公开数据（/catalog 的档位 vs /market 的最低价）对不上 -> 目录还没刷新，本轮不下结论
    laggy = bool(market_min and book_min
                 and abs(float(market_min) - float(book_min)) > float(book_min) * 1e-6)
    no_book, streak = _book_state(my_ask_in, book_min, laggy, prev_nobook, streak)

    units, source, last_ago, farm_n = _supply_units(
        sales, model_key=model_key, slot=units_slot, no_book=no_book)

    my_price = my_ask_price
    if my_price is None and my_pct is not None and not not_priced:
        my_price = price_of(official, my_pct)

    return Context(
        model=model_key,
        official=official,
        my_pct_off=None if not_priced else my_pct,
        my_price=None if not_priced else my_price,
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
        last_sale_ago=last_ago,
        farm_sales=farm_n,
        unlisted=no_book,
        unlisted_rounds=streak,
        slot=slot,
        slot_measured=slot_measured,
        slot_count=cnt,
        upstream_listed=listed,
    )


def _book_state(my_ask: Optional[float], book_min: Optional[float], laggy: bool,
                prev: bool, streak: int) -> Tuple[bool, int]:
    """撮合簿状态机：返回 (是否没挂出去, 连续观察到"簿里没我"的轮数)。

    为什么需要**记忆**：我的价一旦挪到别人也占着的价位上，"簿里有没有这一档"就不再能
    证明是我，单轮观测会失明。所以：

        my_ask < 簿里最低价          -> 簿里没我（definitive），连续 2 轮才确认
        之前确认过、而簿里最低价跌到我的价 -> 我被挂出来了（definitive，立刻恢复）
        其它（不确定：我等于/高于别人占着的价位） -> 保持上一次结论，不翻来覆去
        两份公开数据打架（目录还没刷新）        -> 本轮不下结论
    """
    if laggy or book_min is None or my_ask is None:
        return prev, streak
    if my_ask < book_min * (1 - 1e-9):
        n = streak + 1
        return (prev or n >= BOOK_MIN_ROUNDS), n
    if prev and my_ask <= book_min * (1 + 1e-9):
        return False, 0                    # 最低价跌到我的价 -> 平台把我的卖单挂出来了
    return prev, streak


def _supply_units(sales: Optional[dict], model_key: str, slot: int, no_book: bool):
    """算「我这个模型的有效供给」。

    两条证据，都是平台自己给出的、可精确判定的：

    1. **撮合簿里我那一档的家数**（`/catalog` 的 `pricePointsIn`）
       平台在那一档里把我记成几家，就是我真正能接单的账号数（实测 glm-5.3=2、
       deepseek-v4-flash=12；没额度时这一档根本不存在 = 0）。
    2. **我自己的成交流水**（`/publisher/earnings/ledger`）
       最近真的卖掉过 -> 一定有供给（覆盖目录延迟、刚恢复额度等意外）。

    返回 (units, source, last_sale_ago_seconds, farm_sales)，source：
        sold      最近真成交过（供给有效）
        no-book   簿里没我这一档（平台没挂我的单 -> 这个模型我没货）
        estimate  簿里有我，但最近没成交（不归因额度）
    """
    window = float((sales or {}).get("window") or SALES_WINDOW)
    farm_n = int((sales or {}).get("farm") or 0)
    last_ts = (sales or {}).get("by_model", {}).get(model_key)
    last_ago = None if not last_ts else int(max(0.0, (sales or {}).get("now", last_ts) - last_ts))
    units = max(0, int(slot or 0))

    if last_ago is not None and last_ago <= window:
        return units, "sold", last_ago, farm_n     # 最近真卖出去了 -> 供给有效
    if no_book:
        return 0, "no-book", last_ago, farm_n      # 平台没挂我的单 -> 这个模型我没货
    return units, "estimate", last_ago, farm_n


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
            self.log.warn(f"拉取 /publisher/pool 失败（不影响调价，只是少了额度保护）: {e}")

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
            no_capacity = (meta.get("routable") == 0 and cfg.get("skip_when_no_capacity", True))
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
                result = self._handle_row(row, slug, prefix, by_uuid, by_upid, market, quota,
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
                    market: dict, quota, routable, report: CycleReport, written: dict,
                    cooldown: float, cap: Optional[int], live: bool,
                    sales: Optional[dict] = None) -> Optional[ModelResult]:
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
        # 「簿里没我」+「我的真实槽位」都要跨轮记忆：单轮观测会被自己的改价弄瞎
        supply_store = self.state.setdefault("supply", {})
        nb_store = supply_store.setdefault("nobook", {})
        slot_store = supply_store.setdefault("slots", {})
        probe_store = supply_store.setdefault("probe", {})
        seen_store = supply_store.setdefault("seen", {})
        seen = seen_store.get(model_key) or {}
        rec = nb_store.get(model_key) or {}
        prev_on = bool(rec.get("on"))
        if prev_on and time.time() - float(rec.get("ts") or 0) > NOBOOK_TTL:
            prev_on, prev_streak = False, 0        # 太久没确认过 -> 退回正常比价
        else:
            prev_streak = int(rec.get("streak") or 0)
        ctx = build_context(row, card, market.get(model_key), model_key, p, quota,
                            manage_unlisted, routable, sales=sales,
                            prev_nobook=prev_on, streak=prev_streak,
                            slot=_i(slot_store.get(model_key)),
                            probe=probe_store.get(model_key))
        if ctx is None:
            return None
        nb_store[model_key] = {"on": ctx.unlisted, "streak": ctx.unlisted_rounds,
                               "ts": time.time()}
        seen_store[model_key] = {"price": _f(row.get("askInputPerMtok")),
                                 "cnt": int(ctx.slot_count or 0), "ts": time.time()}
        if ctx.slot_measured is not None:
            slot_store[model_key] = int(ctx.slot_measured)
            probe_store.pop(model_key, None)       # 校准完成
        elif ctx.slot:
            slot_store[model_key] = int(ctx.slot)  # 跟随平台（额度变少时立刻收缩）

        report.examined += 1
        d = decide(ctx, p)
        market_row = market.get(model_key)
        result = _to_result(d, market_row, row, slug, uuid, upid, routable)
        result.my_units_source = ctx.my_units_source
        result.last_sale_ago = ctx.last_sale_ago
        result.farm_sales = ctx.farm_sales
        result.unlisted = ctx.unlisted
        result.unlisted_rounds = ctx.unlisted_rounds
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
        # 记下"我刚写了一个只有我能占的价"，下一轮簿里出现它就能把槽位校准出来
        probe_store[model_key] = {
            "price": float(d.target_price or 0.0), "ts": time.time(),
            "unique": d.reason not in (Reason.MATCH_RIVAL_BALANCED,
                                       Reason.ENTER_MARKET_MATCH_FLOOR),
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
        if out["checked"] and out["ok"] == out["checked"]:
            self.log.info(f"回读校验通过：{out['ok']}/{out['checked']} 个模型的价格已生效")
        elif out["mismatch"]:
            names = ", ".join(m["model"] for m in out["mismatch"][:5])
            self._webhook(f"⚠️ 回读不一致 {len(out['mismatch'])} 个：{names}（下一轮会自动重试）")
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
