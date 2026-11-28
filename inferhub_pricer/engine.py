# -*- coding: utf-8 -*-
"""一轮完整流程：采集 -> 决策 -> 下发 -> 回读校验。

只对"我确实有账号"的 upstream 发请求（管理 API 限流 30 次/分钟，和 MCP 共享一个桶）。
任何一步失败都降级继续，绝不让一个接口拖垮整轮。
"""
from __future__ import annotations

import copy

import json
import math
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any, Dict, List, NamedTuple, Optional, Tuple

from .api import Hub, is_not_served
from . import bounds as bounds_mod
from . import control, estimate, income, market as market_mod, pause as pause_mod, rowview, safety, sensing
from .store import ManualRecord, ModelRecord, RecheckRecord, Store
from .control import Decision, Reason
from .log import Log
from .params import effective_max_pct, model_selected, resolve
from .price import fmt, pct_of, price_of
from . import ladder as ladder_map
from .sensing import f as _f, i as _i

SALES_WINDOW = 30 * 60            # 成交流水窗口：最近这么久内有这个模型的成交才算"卖得掉"
# 收入速率的最小间隔：算法只有一份（income.py），这里只是转出去给测试/调用方看
INCOME_MIN_SPAN = income.MIN_SPAN
BOOK_MIN_ROUNDS = 2               # 连续这么多轮"撮合簿里没我"才下结论（躲开改价后的目录延迟）
# 这一行的价和撮合簿是 now 那一刻读的；如果算到要写的时候已经过去这么久，
# 那就宁可这一轮不动 —— 拿旧数据下单比不动更糟（价格是实时变的东西）。
DECISION_FRESH_SECONDS = 60
# 改价间隔**只听** `cooldown_seconds_per_model`（0 = 不冷却，每轮都能改）。
#
# 这里以前还有一个内部下限 BOOK_SETTLE_SECONDS = 90，理由是"撮合簿 40~60 秒才刷新，
# 窗口里再决策会读到我自己还没搬走的旧价"。实测（/openapi.json）平台**没有**每模型
# 改价冷却：PUT 只校验 0.1 步进与 50~99.9 区间。而"把我自己的旧价当成对手"这件事，
# 感知层已经用数据解决了：`sensing.build` 把**最近写入过的价**一起交给
# `market.minus_me` 扣掉，再用 `market.drop_my_stale` 兜住"平台还没发布新价"的情况。
# 所以那个 90 秒下限只剩下副作用：用户把冷却设成 0，界面仍报「刚改过价，冷却完再下发」。
LEDGER_KEEP = 4000                # 流水时间戳最多留这么多条（约 = 最近几千笔）
# 一轮最多翻几页成交流水（平台一页最多 100 行）。
# 原来固定 3 页 = 300 行，而实测流量约 111 行/分钟、一轮间隔 5 分钟 ≈ 550 行 —— 必然截断；
# 更糟的是水位在第 1 页就跳到最新，被截掉的那段**永远不会重扫**（线上 364 次扫描里 235 次
# 正好报"新增 300 笔"，就是撞上限的签名）。现在按"这轮实际跨了多长时间"估算需要几页，
# 上限只用来防跑飞：12 页 ≈ 1200 行 ≈ 11 分钟流量，加上一轮其它请求仍远低于 30 次/分钟。
LEDGER_MAX_PAGES = 12
LEDGER_MIN_PAGES = 2              # 至少翻两页：一页用来测流量密度，一页用来确认真的追上了


# ---------------------------------------------------------------------------
# 采集：把三份 API 数据拼成决策上下文
# ---------------------------------------------------------------------------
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


def _gather(tasks: Dict[str, Any], workers: int = 1) -> Dict[str, Any]:
    """把一组互不依赖的读一次并发打完：{name: () -> 结果} -> {name: 结果或异常}。

    为什么：每读一次都要一次 HTTP 往返（新建连接 ~0.3s，keep-alive ~0.2s）。
    /catalog、/publisher/pool、/market、成交流水彼此不依赖，串行就是白等，
    并发只等最慢的那条。workers<=1 时按串行跑（测试用的假 Hub 就是这样，
    免得让假平台的多线程竞争把测试搞成偶发失败）。
    """
    todo = {k: v for k, v in (tasks or {}).items() if callable(v)}
    out: Dict[str, Any] = {}
    if not todo:
        return out
    if workers <= 1 or len(todo) == 1:
        for name, fn in todo.items():
            try:
                out[name] = fn()
            except Exception as e:  # noqa: BLE001
                out[name] = e
        return out
    with ThreadPoolExecutor(max_workers=min(workers, len(todo))) as ex:
        futs = {name: ex.submit(fn) for name, fn in todo.items()}
        for name, fut in futs.items():
            try:
                out[name] = fut.result()
            except Exception as e:  # noqa: BLE001
                out[name] = e
    return out


@dataclass
class _Write:
    """一条待下发的改价（决策算完了，价还没发出去）。"""

    slug: str
    uuid: str
    target: float
    target_price: Optional[float]
    model_key: str
    result: "ModelResult"
    line: str            # 日志那一行（下发成功后打出来）
    prev_pcts: tuple     # 我最近写过的价（给 market.drop_my_stale 认自己）
    reason: str
    now: float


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
    floor_units: Optional[int] = None       # 最低合法价那一档的家数（已扣我）
    second: Optional[float] = None
    depth: int = 0
    sellers: Optional[int] = None           # 对手簿里的卖家总数（已扣我、已剔恶意）
    last_sale_ago: Optional[int] = None     # 这个模型我上一次成交是多少秒前（None = 最近没成交）
    farm_sales: int = 0                     # 我最近窗口内一共成交了多少笔（证明我还在出货）
    income_total: Optional[float] = None    # 这个模型累计给我赚了多少 USD（自本机开始记录流水起）
    market_min: Optional[float] = None
    last_rate: Optional[float] = None
    # ---- 市场侧在线统计量（用户要能看到"为什么"）------------------------
    ref_price: Optional[float] = None       # 市场主力价（跳过零星小档）
    ref_units: int = 0                      # 主力档有几家
    thin_units: int = 0                     # 比主力价更便宜、但只是零星的卖家数
    max_pct_off: Optional[float] = None     # 这个模型当前生效的最高折扣
    max_pct_off_source: str = "global"      # model = 单模型单独设的 / global = 用全局
    sales_rate: Optional[float] = None      # 我这个模型的成交速率（笔/分钟）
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
    pause_ready: Optional[bool] = None      # 回升够了没（界面不再自己比 0.1）
    pause_blocked: Optional[str] = None     # 非空 = 平台不让恢复（如"本账号套餐不提供"），只能手动恢复
    reason_text: str = ""                   # 决策原因的中文整句（界面只显示这个）
    note: str = ""
    written: bool = False
    prev_pct_off: Optional[float] = None    # 改价前的折扣（写了才有；前端显示 "97.7 → 97.1"）
    write_error: str = ""
    data_at: Optional[float] = None         # 这一行的决策是拿什么时刻读到的数据算的（epoch 秒）
    # ---- 熔断 / 这一轮被拒绝（两件不同的事，界面的按钮和计数都靠它们）----------
    halted: bool = False                    # 现在在不在熔断期里（只有这个能"解除熔断"）
    dumping: bool = False                   # 有人砸价、我不跟（不是熔断，解除也没用）
    action_label: str = "不动"              # 「动作」列那一格短词（后端给，前端别自己映射）
    anchor_pct_off: Optional[float] = None  # 这一档该落在哪一格（折扣 %）—— 决策就是往它对齐
    strategy_label: str = ""                # 这一行用的档位（惜售 / 稳价 / 抢单 / 压价 / 清仓）
    manual_until: Optional[float] = None    # 手动价锁到什么时候（epoch 秒；空 = 没锁）

    def row(self) -> dict:
        """给 Web 前端的驼峰行。列的定义（叫什么、什么类型、谁在用）全在 rowview。"""
        return rowview.project(self)


class RowContext(NamedTuple):
    """一轮里所有行共享的东西。

    以前 `_handle_row` 有 14 个参数（slug / prefix / by_uuid / by_upid / market /
    routable / report / written / cooldown / live / sales / capacity …），
    调用方要按位置数着传。它们本来就一起旅行，所以打包成一个类型。
    """

    slug: str
    prefix: str
    by_uuid: dict
    by_upid: dict
    market: dict
    my_live: Optional[int]           # 我在架账号数（只用于把自己从撮合簿里扣掉）
    my_total: Optional[int]          # 我的账号总数（用来认出簿里那一档是不是我）
    report: "CycleReport"
    written: dict
    cooldown: float
    live: bool
    sales: dict
    store: Store
    pending: list          # 这一轮要下发的改价（决策全部算完后再并发打）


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
    sales_window: int = 0    # 我最近窗口内一共成交多少笔（所有模型合计，给页脚用）
    # 收入速率：上一次运行（自动跑 / 刷新）到现在，平均每秒赚多少 USD
    income_usd: Optional[float] = None      # 这一段赚了多少
    income_total: Optional[float] = None    # 平台累计收入（余额口径）
    income_second: Optional[float] = None   # 每秒平均（None = 还没有可比的起点）
    income_span: float = 0.0                # 这一段有多长（秒）
    income_at: Optional[float] = None       # 上一次运行的时刻
    income_mark: Dict[str, Any] = field(default_factory=dict)   # 本次"读到余额"的观测（交给调用方保存）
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
            "salesWindow": self.sales_window,
            "incomeUsd": round(self.income_usd, 6) if self.income_usd is not None else None,
            "incomeTotal": (round(self.income_total, 6)
                            if self.income_total is not None else None),
            "incomePerSecond": (self.income_second
                                if self.income_second is not None else None),
            "incomeSpan": round(self.income_span, 1),
            "incomeAt": self.income_at,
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
                 log: Optional[Log] = None, on_progress=None,
                 income_mark: Optional[dict] = None):
        self.hub = hub
        self.cfg = cfg
        self.state = state if state is not None else {}
        self.log = log or Log(None, verbose=False)
        # 上一次"读到余额"的时刻 + 累计值。由调用方持有并跨轮传递 —— 因为
        # **演练 / 刷新也算一次读数**（用户只要"两次读数之间"的平均收入，
        # 不需要真的改过价）。传 None 时退回读 state。
        self.income_mark = dict(income_mark if income_mark is not None
                                else Store(self.state).income_mark())
        self.on_progress = on_progress          # 每处理完一个模型就回调一次（前端实时刷新）

    # -- 我最近真的卖掉了什么（成交是"我还卖得动"的唯一硬证据）----------------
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
        store = Store(self.state)
        ledger = store.ledger()
        by_model, counts = ledger.by_model, ledger.counts
        # 边界用"本轮开始时"的快照值。不能拿 ledger.last_id 边加边比 ——
        # 一页里的行是按 id **从大到小**排的，边加边比会把同一页剩下的行全判成"见过"。
        watermark, last_id0 = ledger.watermark, ledger.last_id

        consumed: set = set()          # 本轮已经收下的流水 id（翻页漂移时同一行会出现在两页）

        def _seen(row) -> bool:
            """这条流水在**本轮开始之前**就已经算过了吗（边界判据，不含本轮内存去重）。"""
            rid = _i(row.get("id"))
            ts = _ts(row.get("created_at"))
            if rid is not None and last_id0 and rid <= last_id0:
                return True                  # id 判据：精确
            return ts is not None and ts <= watermark

        def _duplicate(row) -> bool:
            """本轮里刚才是不是已经收过这一条了（新行会把旧行往下挤，两页可能各读到一次）。"""
            rid = _i(row.get("id"))
            if rid is None:
                return False
            if rid in consumed:
                return True
            consumed.add(rid)
            return False

        fresh = 0
        new_by_model: Dict[str, int] = {}
        budget = LEDGER_MIN_PAGES      # 本轮打算翻几页（第 1 页之后按实际流量密度修正）
        pages = 0
        caught_up = False              # 真的翻到"以前算过的边界"了吗
        for page in range(1, LEDGER_MAX_PAGES + 1):
            if page > budget:
                break
            try:
                data = self.hub.ledger(page=page, page_size=100)
            except Exception as e:  # noqa: BLE001
                self.log.warn(f"拉取成交流水失败（第 {page} 页，成交统计降级）: {e}")
                break
            rows = data.get("rows") or []
            if not rows:
                caught_up = True
                break
            pages = page
            oldest = newest = None
            for row in rows:
                ts = _ts(row.get("created_at"))
                if ts is None:
                    continue
                oldest = ts if oldest is None else min(oldest, ts)
                newest = ts if newest is None else max(newest, ts)
                model = row.get("model")
                if not model or _seen(row) or _duplicate(row):
                    continue
                amount = _f(row.get("amount_usdc"))
                if amount is not None and str(row.get("direction") or "credit") != "credit":
                    amount = -amount
                ledger.add(ts, model, amount=amount, row_id=row.get("id"))
                new_by_model[model] = new_by_model.get(model, 0) + 1
                fresh += 1
            # 第 1 页顺便量一下流量密度：这页覆盖多少秒、要追多少秒 -> 这轮该翻几页。
            # 平时追上只需 1 次请求；成交密集时自动多翻，而不是硬截在 300 行。
            if page == 1 and oldest is not None and newest is not None and newest > oldest:
                if not watermark:
                    # 头一次跑（没有历史边界）：能翻多深翻多深，只受上限约束
                    budget = LEDGER_MAX_PAGES
                else:
                    gap = max(0.0, newest - watermark)      # 要追多久
                    need = int(math.ceil(gap / (newest - oldest))) + 1
                    budget = max(LEDGER_MIN_PAGES, min(LEDGER_MAX_PAGES, need))
            # 这页最旧的那行以前就算过（或平台说没有更多了）-> 已经追上，停
            if _seen(rows[-1]) or not data.get("hasMore"):
                caught_up = True
                break

        now = time.time()
        if fresh:
            ledger.trim(LEDGER_KEEP)               # 只留最近 LEDGER_KEEP 笔
            store.put_ledger(ledger)
            watermark = ledger.watermark
        if fresh and not caught_up:
            # 不装作没漏：这段窗口里可能有成交没被算进笔数与收入
            self.log.warn(f"成交流水本轮翻到第 {pages} 页仍未追上更早的成交"
                          f"（上限 {LEDGER_MAX_PAGES} 页）：更早那段不会重扫，"
                          f"笔数与收入会偏小")
        window_by_model = ledger.window(now, SALES_WINDOW)
        window_total = sum(window_by_model.values())
        if fresh:
            self.log.info(f"成交流水：新增 {fresh} 笔（{pages} 页，"
                          f"{'已追上' if caught_up else '未追上'}），"
                          f"最近 {SALES_WINDOW // 60} 分钟我共成交 {window_total} 笔")
        return {"by_model": by_model, "count_by_model": counts, "new_by_model": new_by_model,
                "amount_by_model": ledger.amounts, "income_since": ledger.since,
                "window_by_model": window_by_model, "window_sales": window_total,
                "farm": window_total, "window": float(SALES_WINDOW), "now": now}

    # -- 收入速率：上一次运行（自动跑 / 刷新）到现在 -------------------------
    def _income_delta(self, store: Store, pool: dict, sales: dict,
                      live: bool, report: CycleReport) -> None:
        """算"上一次运行到现在"的平均每秒收入，并（实盘时）把起点推到此刻。

        口径

            收入   = `/publisher/pool` 的 `balances.publisherEarningsUsdc`（平台累计，权威）
                     读不到时退回成交流水累加（自本机开始记录）
            这一段 = 上一次自动跑 / 手动刷新 -> 现在
            速率   = (这一次累计 − 上一次累计) ÷ 这一段秒数

        为什么用"差值"而不是固定窗口：用户要的是"这一轮赚了多少、花了多久"。
        固定 30 分钟窗口会把上一轮的成交一直摊在里面，看不出这一轮到底怎么样。

        **"读一次余额"就算一次观测**：自动跑、跑一轮、刷新都算。所以这个数不需要
        真的改过价才有 —— 刷新一次就看到"上次读数到现在"的平均收入。
        间隔太短（连点刷新）时不动起点，沿用上一次算出来的速率 —— 否则会拿几秒钟
        去除，得到一个离谱的数。
        """
        now = time.time()
        balance = _f((pool.get("balances") or {}).get("publisherEarningsUsdc"))
        if balance is not None:
            total, source = float(balance), "balance"
        else:
            amounts = sales.get("amount_by_model") or {}
            total = round(sum(float(v or 0.0) for v in amounts.values()), 6)
            source = "ledger"
        # 算法只有一份（income.py）：控制台每 5 秒也在用同一个 mark 推进，
        # 所以"状态条上的速率"和"跑一轮算出来的速率"永远是同一个数。
        out = income.advance(self.income_mark, total, now, source=source)
        report.income_total = out.get("total")
        # 没测出来（第一次 / 间隔太短）就不给"这一段赚了多少"，界面显示 — 而不是 0
        report.income_usd = out.get("delta")
        report.income_second = out.get("perSecond")
        report.income_span = float(out.get("span") or 0.0)
        report.income_at = out.get("at")
        # 观测交给调用方（webapp 存内存 + 实盘时落盘）；这里不改 state ——
        # 演练 / 刷新对**定价记忆**仍然是零副作用，只有这一个展示口径在推进。
        self.income_mark = dict(out)
        report.income_mark = dict(out)

    # -- 换档位：旧的手动锁作废 ---------------------------------------------
    def _adopt_strategy(self, store: Store) -> None:
        """换档位 = 一条新指令：解锁上一档留下的手动价。

        不清会发生什么：你把卖法切到「抢单」，可某个模型上还锁着 15 分钟前你手动
        定的价 —— 于是它一动不动，界面写着"手动锁"。档位换了，就是"按新卖法来"。

        用版本号而不是比字符串：把档位切走再切回来、或者在同一档上再点一次，
        都是"重新开始"的意思，比字符串会被当成"没有变化"。
        """
        mode = control.strategy_of(self.cfg)
        rev = store.strategy_rev()
        seen = store.strategy_seen()
        label = control.STRATEGY_LABEL.get(mode, mode)
        if seen is not None and int(seen.get("rev") or 0) == rev \
                and str(seen.get("value") or "") == mode:
            return
        locks = store.drop_all_manual()
        store.put_strategy_seen(rev, mode)
        if seen is None and not locks:
            self.log.info(f"卖法「{label}」：第一次识别，没有需要解锁的手动价")
            return
        verb = "卖法切到" if seen is not None else "首次识别卖法"
        self.log.info(f"{verb}「{label}」"
                      f"{f'：解锁 {locks} 个手动价' if locks else '：没有手动价要解锁'}，"
                      f"这一轮按新档位重新对齐")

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
                # 我在架账号数：只用于把自己从撮合簿里扣掉（见 market.minus_me）
                "my_live": u.get("routable"),
                "my_total": u.get("total"),
                "quota": u.get("avgRemainingPct"),
            }
        for slug in (self.cfg.get("upstreams") or []):
            if not isinstance(slug, str) or not slug or slug in out:
                continue
            meta = next((u for u in (pool.get("upstreams") or [])
                         if u.get("upstreamSlug") == slug), None) or {}
            out[slug] = {"prefix": prefixes.get(slug) or meta.get("upstreamPrefix") or slug,
                         "my_live": meta.get("routable"),
                         "my_total": meta.get("total"),
                         "quota": meta.get("avgRemainingPct")}
        if not out:
            self.log.warn("没有探测到任何 publisher upstream（/publisher/pool 为空或没配 upstreams）")
        return out

    # -- 主流程 -------------------------------------------------------------
    def run(self, live: bool = False) -> CycleReport:
        t0 = time.time()
        if not live:
            # 演练 / 刷新 = **零副作用**：连跨轮记忆都不许动。
            # 否则一次「刷新」就能把跨轮状态（改价记录 / 手动锁 / 成交流水）悄悄改掉 ——
            # 而用户以为只是看了你一眼。
            self.state = copy.deepcopy(self.state)
        store = Store(self.state)          # 跨轮记忆的类型化视图（一次 run 复用一个）
        calls0 = self.hub.calls
        cfg = self.cfg
        self._adopt_strategy(store)        # 换档位 = 一条新指令：解锁旧档位留下的手动价

        # ---- 采集：互不依赖的读**一次并发打完** ------------------------------
        # 以前一条一条串行读，每读一次还新建一条 TLS 连接（实测 ~0.3s）。一轮 6 次读
        # 就有 2 秒纯等握手；现在 /catalog、/publisher/pool、/market、成交流水同时发，
        # 整体只等最慢的那条（~0.4s）。
        round_no = store.bump_round()
        market = store.market_cache()
        want_market = bool(round_no % 3 == 1 or not market)   # 只用于展示，3 轮一次
        got = _gather({"catalog": self.hub.catalog,
                       "pool": self.hub.pool,
                       "market": self.hub.market if want_market else None,
                       "sales": self._refresh_sales},
                      self._read_workers())
        cards = got.get("catalog")
        if isinstance(cards, Exception) or cards is None:
            self.log.err(f"拉取 /catalog 失败: {got.get('catalog')}")
            return CycleReport(duration=time.time() - t0, dry_run=not live,
                               calls=self.hub.calls - calls0)
        if want_market:
            market = got.get("market")
            if isinstance(market, Exception) or market is None:
                self.log.warn(f"拉取 /market 失败（继续，只用目录卡里的挂单）: {market}")
                market = {}
            else:
                store.put_market_cache(market)
        pool = got.get("pool")
        if isinstance(pool, Exception) or pool is None:
            self.log.warn(f"拉取 /publisher/pool 失败（继续，只是少了能接单账号数）: {pool}")
            pool = {}
        sales = got.get("sales")
        if isinstance(sales, Exception) or sales is None:
            self.log.warn(f"成交流水读取失败（成交统计降级）: {sales}")
            sales = {}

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
        by_uuid, by_upid = self._card_index(cards)
        report = CycleReport(dry_run=not live, upstreams=sorted(upstreams),
                             sales_window=int(sales.get("window_sales") or 0))
        # 收入速率：上一次运行（自动跑 / 刷新）到现在，平均每秒赚多少
        self._income_delta(store, pool, sales, live, report)
        written: Dict[str, Dict[str, Tuple[str, float]]] = {}
        pending: List[_Write] = []              # 决策算完的改价，最后一次性并发下发
        cooldown = float(cfg.get("cooldown_seconds_per_model") or 0)

        # 本轮要改几个价，完全由决策决定，没有任何"这一轮最多改 N 个"的人为闸门：
        # 平台限流由 RateLimiter.wait() 自己阻塞等待，算好的决策一律当轮下发，绝不顺延。

        # 每个 upstream 一次读，**全部并发**：有 20 个 upstream 时就是 4 秒 vs 0.3 秒。
        tabs = _gather({s: (lambda s=s: self.hub.upstream_asks(s))
                        for s, m in upstreams.items() if m.get("prefix")},
                       self._read_workers())
        for slug, meta in upstreams.items():
            prefix = meta.get("prefix")
            if not prefix:
                self.log.warn(f"upstream {slug} 缺少 prefix，跳过")
                continue
            tab = tabs.get(slug)
            if isinstance(tab, Exception) or tab is None:
                self.log.err(f"[{slug}] 读取报价失败: {tab}")
                continue
            rows = tab.get("asks") or []
            if not rows and (tab.get("providerCount") or 0) == 0:
                self.log.info(f"[{slug}] 该 upstream 下没有我的报价，跳过")
                continue
            quota = meta.get("quota")
            my_live = meta.get("my_live")
            my_total = meta.get("my_total")
            self.log.info(f"[{slug}] 模型 {len(rows)} 行"
                          + (f"，额度剩余 {fmt(quota, 1)}%" if quota is not None else ""))

            for row in rows:
                ctx = RowContext(
                    slug=slug, prefix=prefix, by_uuid=by_uuid, by_upid=by_upid,
                    market=market, my_live=my_live, my_total=my_total,
                    report=report, written=written,
                    cooldown=cooldown, live=live,
                    sales=sales, store=store, pending=pending)
                result = self._handle_row(row, ctx)
                if result is not None:
                    report.rows.append(result)
                    self._progress(report)

        if pending:
            self._flush_writes(pending, written, store)
            self._progress(report)                 # 写完再推一次，界面立刻看到新价
        dropped = store.prune(time.time())        # 过期记录集中在这里清，状态文件不会越滚越大
        if dropped:
            self.log.info(f"清掉 {dropped} 条过期的跨轮记录（过期手动锁 / 老版本残留）")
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
    def _handle_row(self, row: dict, ctx: "RowContext") -> Optional[ModelResult]:
        """一个模型的一轮：感知 -> 估计 -> 控制 -> 安全 -> 写入 -> 记账。

        这一版把"读事实"和"做判断"彻底分开（v2.5 之前是揉在一起的）：
            sensing.build   只读平台数据，产出 ModelFacts（撮合簿已扣掉我自己）
            estimate.update 维护这个模型的在线统计量（成交速率 / 变化点）
            control.decide  纯函数：给定事实 + 估计 -> 该干什么（六道门）
            safety.screen   动作屏蔽 + 熔断：控制层想干的，这里决定允不允许

        跨轮记忆全部走 ctx.store 的类型化记录（store.py）：记录形状与过期规则只有那里知道。
        """
        (slug, prefix, by_uuid, by_upid) = (ctx.slug, ctx.prefix, ctx.by_uuid, ctx.by_upid)
        (market, my_live, report) = (ctx.market, ctx.my_live, ctx.report)
        my_total = ctx.my_total
        (written, cooldown, live) = (ctx.written, ctx.cooldown, ctx.live)
        (sales, store) = (ctx.sales, ctx.store)
        upid, uuid = row.get("upstreamModelId"), row.get("upstreamCatalogModelId")
        if not upid or not uuid:
            return None
        model_key = f"{prefix}/{upid}"
        if not model_selected(self.cfg, model_key):
            return None
        now = time.time()
        if not row.get("enabled"):
            # 手动停售：不参与比价、不改价，但**照样留一行**（否则界面上凭空消失，
            # 用户连"恢复"都没地方点）。要不要恢复由 pause 模块判定 —— 全系统只有那一份。
            card = by_uuid.get(uuid) or by_upid.get(upid)
            official = _f(row.get("officialInputPerMtok")) or 0.0
            pct = _f(row.get("pctOff"))
            pause_store = pause_mod.PauseStore(self.state)
            rec = pause_store.get(model_key)
            ref_pct, ref_units, floor_pct = self._market_snapshot(card, official)
            resume, why = self._resume_decision(rec, model_key, slug, uuid,
                                                ref_pct, now, live)
            if not resume:
                # 这一步可能刚把记录标成 blocked（平台说不在本套餐里）—— 重新读一次，
                # 否则行上还会显示「还有 0 分 0 秒」的旧文案（看起来像卡住了）。
                rec = pause_store.get(model_key) or rec
                note = (control.text_for(Reason.HOLD_PAUSED) if rec is None
                        else pause_mod.status_text(rec, ref_pct, now))
                fields = ({} if rec is None else pause_mod.row_fields(rec, ref_pct))
                return ModelResult(
                    model=model_key, slug=slug, uuid=uuid, upstream_model=str(upid),
                    action="hold", reason=Reason.HOLD_PAUSED.value,
                    official=official, my_pct_off=pct,
                    my_price=(price_of(official, pct) if pct else None),
                    reason_text=note, model_enabled=False,
                    income_total=(sales.get("amount_by_model") or {}).get(model_key),
                    ref_price=(official * (1 - ref_pct / 100.0) if ref_pct else None),
                    ref_units=int(ref_units or 0),
                    floor=(official * (1 - floor_pct / 100.0) if floor_pct else None),
                    pause_until=fields.get("pauseUntil"),
                    pause_ref_pct=fields.get("pauseRefPct"),
                    pause_gained_pp=fields.get("pauseGainedPp"),
                    pause_need_pp=fields.get("pauseNeedPp"),
                    pause_ready=fields.get("pauseReady"),
                    pause_blocked=fields.get("pauseBlocked"),
                    data_at=now, action_label="停售",
                    halted=safety.halted_until(self.state, model_key, now) is not None)
            row = dict(row)
            row["enabled"] = True            # 本轮就当它已经恢复，继续正常比价 + 写价

        p = resolve(self.cfg, model_key)      # 单模型最高折扣在这里生效
        cap_pct, cap_src = effective_max_pct(self.cfg, model_key)
        card = by_uuid.get(uuid) or by_upid.get(upid)
        sales = sales or {}

        # ---- 感知层 ------------------------------------------------------
        # 上一个写入的价也要拿去扣自己：撮合簿 40~60 秒才刷新，补跑时旧价那一档
        # 里还是我的账号，只按现价扣会漏掉 → 市场主力价落到我自己的旧价上。
        prev_rec = store.model(model_key)
        # 最近写入过的几个价都算"我的"：额度抽干 / 冷却时平台不发布新价，簿里还是
        # 我上一轮那一档 —— 只带最后一个价认不出来（见 market.drop_my_stale）。
        also_mine = ((prev_rec.pct_off, *prev_rec.prev_pcts) if prev_rec is not None else ())
        facts = sensing.build(row, card, market.get(model_key), model_key,
                              my_live=my_live, also_mine=also_mine, my_total=my_total,
                              sus_pct=float(p.get("suspicious_price_pct_of_official") or 0.0),
                              sales=sales)
        if facts is None:
            return None
        # 手动锁：你在界面上亲手定的价。锁定期间档位不动它（第 6 道门），
        # 到期自动回到档位；换档位 = 新指令，立刻解锁。
        lock = store.manual(model_key, now)
        if lock is not None:
            facts.manual_pct = lock.pct_off
            facts.manual_until = lock.until

        report.examined += 1

        # ---- 估计层 ------------------------------------------------------
        est_prev = estimate.ModelEstimate.from_state(model_key, store.estimate_raw(model_key))
        est = estimate.update(
            est_prev, facts,
            new_sales=int((sales.get("new_by_model") or {}).get(model_key) or 0),
            window_sales=int((sales.get("window_by_model") or {}).get(model_key) or 0),
            window=float(sales.get("window") or 1800.0), now=now)

        # ---- 控制层 ------------------------------------------------------
        d = control.decide(facts, est, p)
        d.reason_text = d.reason_text or control.text_for(d.reason)

        # ---- 安全层（动作屏蔽 + 熔断）-------------------------------------
        # 试算（dry-run）用一份状态副本：只读地告诉你"会不会被拦"，绝不记账、
        # 也绝不触发熔断 —— 否则用户点几次「试算」就把当天额度烧光、把模型熔断。
        # **只复制 safety 那一小片**：screen() 只碰 state["safety"]，而整份 state 深拷贝
        # 一次要 60~70ms（实测 0.6MB），每轮 20 多个模型就是 1.5 秒纯浪费 ——
        # 这段本该花在网络上的时间，全花在给自己抄一份账本上了。
        safety_state = (self.state if live else
                        {"safety": copy.deepcopy(self.state.get("safety") or {})})
        d, blocked = safety.screen(d, safety_state, now)
        if blocked:
            # 只有"连续同向改价"那个持续状态才叫熔断；其余是这一轮被拒绝，不是熔断。
            what = ("系统自己熔断了" if d.reason is Reason.HOLD_HALTED
                    else "这一轮被安全层拦下")
            self.log.warn(f"  {model_key}: {what} —— {d.reason_text or blocked}")

        result = _to_result(d, market.get(model_key), row, slug, uuid, upid)
        result.data_at = now                 # 这一行的决策是拿这一刻读到的数据算的
        # 熔断是**持续状态**（可解除）；防砸价/额度用完/价格异常只是"这一轮被拒绝"。
        result.halted = safety.halted_until(self.state, model_key, now) is not None
        # 「有人挂离谱低价」= 簿里有档被判砸价/僵尸，我没跟它（哪怕其余档还能照常定价）。
        # 它不是熔断，没有需要"解除"的东西 —— 界面的计数和按钮靠这个区分。
        result.dumping = (d.reason is Reason.HOLD_SUSPICIOUS_FLOOR
                          or facts.market_flag in ("dump", "outlier"))
        result.action_label = control.short_label(d.reason, d.capped)
        result.anchor_pct_off = d.anchor_pct_off
        result.strategy_label = control.STRATEGY_LABEL.get(d.strategy, "")
        result.last_sale_ago = facts.last_sale_ago
        # 这一行是"这个模型我最近窗口内成交几笔"；所有模型的合计放在 report.sales_window
        result.farm_sales = int((sales.get("window_by_model") or {}).get(model_key) or 0)
        result.income_total = (sales.get("amount_by_model") or {}).get(model_key)
        result.sales_rate = est.rate
        result.manual_until = facts.manual_until or None
        result.ref_price = facts.ref_price
        result.ref_units = int(facts.ref_units or 0)
        result.thin_units = int(facts.thin_units or 0)
        result.max_pct_off = cap_pct
        result.max_pct_off_source = cap_src
        self.log.decision({
            "model": model_key, "action": d.action, "reason": d.reason.value,
            "reasonText": d.reason_text, "note": d.note,
            "official": facts.official, "my_pct_off": d.my_pct_off, "my_price": d.my_price,
            "floor": d.floor, "floor_units": d.floor_units,
            "last_sale_ago": facts.last_sale_ago, "farm_sales": result.farm_sales,
            "sellers": d.sellers, "second": d.second,
            "market_min": facts.market_min, "last_rate": result.last_rate,
            "target_pct_off": d.target_pct_off, "target_price": d.target_price,
            "anchor_pct_off": d.anchor_pct_off, "strategy": d.strategy,
            "sales_rate": est.rate, "removed_mine": facts.removed,
            "stale_dropped": facts.stale,
            "safety_blocked": blocked or None,
            "dry_run": not live,
        })

        if d.reason is Reason.HOLD_SUSPICIOUS_FLOOR:
            self._webhook(f"⚠️ {model_key} 出现疑似恶意砸价: 最低价 {fmt(d.floor)}"
                          f"（官方 {fmt(facts.official)}），已拒绝跟随")

        # 估计结果先落盘（无论这一轮改不改价），下一轮才有连续性
        store.put_estimate(model_key, est.to_state())

        if d.action != control.SET or d.target_pct_off is None:
            return result

        target = d.target_pct_off
        prev = store.model(model_key)
        # 冷却就是用户设的那个数（0 = 不冷却）。簿滞后不靠"等一会儿"，靠扣掉我自己的旧价。
        left = prev.cooldown_left(now, cooldown) if prev is not None else 0
        if left:
            self.log.info(f"  {model_key}: 冷却中（还有 {left}s / 你设的 {cooldown:.0f}s），"
                          f"目标 pctOff {fmt(target, 1)} 顺延")
            # 改了原因，就要连原因文案 / 短词一起改 —— 否则界面会出现
            # "冷却"码配着"从 94.0 让到 94.1"的说明，自相矛盾。
            result.action = "hold"
            result.reason = Reason.HOLD_COOLDOWN.value
            result.reason_text = control.text_for(Reason.HOLD_COOLDOWN)
            result.action_label = control.short_label(Reason.HOLD_COOLDOWN)
            result.note = _join(result.note,
                                f"冷却中（还有 {left}s）：你设的每模型冷却 {cooldown:.0f} 秒，"
                                f"到点再下发（目标 {fmt(target, 1)}%）")
            return result

        line = (f"  {model_key}: pctOff {fmt(d.my_pct_off, 1)} -> {fmt(target, 1)}"
                f"  (价 {fmt(d.my_price)} -> {fmt(d.target_price)},"
                f" 最低价 {fmt(d.floor)}, 最低档 {d.floor_units} 家,"
                f" {d.reason_text or d.reason.value})")
        # 数据新鲜度硬闸：这一行的价和簿是 now 那一刻读的。如果算到这里已经过去太久
        # （读取慢 / 限流排队），那就**宁可不动** —— 拿旧数据下单比不动更糟。
        data_age = time.time() - now
        if data_age > DECISION_FRESH_SECONDS:
            self.log.warn(f"  {model_key}: 这一行的数据已经 {data_age:.0f}s 旧了，"
                          f"这一轮不改（下一轮重新读一遍再决定）")
            result.action = "hold"
            result.reason = Reason.HOLD_STALE_DATA.value
            result.reason_text = control.text_for(Reason.HOLD_STALE_DATA)
            result.action_label = control.short_label(Reason.HOLD_STALE_DATA)
            result.note = _join(result.note, f"数据已 {int(data_age)}s 旧：宁可不动，下一轮重读")
            result.target_pct_off = None
            result.target_price = None
            return result
        if not live:
            self.log.info(line + "   [dry-run]", sse=False)
            return result
        # 决策是纯计算，**下发留给这一轮的最后一次并发**（_flush_writes）：
        # 逐个串行写 24 个模型 = 24 × 0.2s ≈ 5 秒，并发 8 条 ≈ 0.7 秒。
        # 记下"我刚刚离开的那个价"：额度抽干 / 冷却时平台不发布新价，
        # 簿里那一档就是这个价 —— 只记"上次写的价"会漏掉它（见 market.drop_my_stale）。
        recent = ((d.my_pct_off, prev.pct_off, *prev.prev_pcts) if prev is not None
                  else (d.my_pct_off,))
        keep = tuple(x for x in recent if x is not None and abs(float(x) - float(target)) > 1e-9)[:4]
        ctx.pending.append(_Write(slug=slug, uuid=uuid, target=target,
                                  target_price=d.target_price, model_key=model_key,
                                  result=result, line=line, prev_pcts=keep,
                                  reason=d.reason.value, now=now))
        return result

    # -- 并发下发 + 记账 -----------------------------------------------------
    def _flush_writes(self, pending: List["_Write"], written: dict, store: Store) -> None:
        """把这一轮的改价一次并发下发。

        每条改价互相独立（一个 (upstream, model) 一个 PUT），所以顺序无关；
        平台限流由 RateLimiter 自己排队（100/分钟），不会因为并发而超限。
        """
        workers = max(1, int(getattr(self.hub, "write_workers", 1) or 1))

        def one(item: "_Write"):
            try:
                self.hub.set_ask(item.slug, item.uuid, item.target)
                return True, None
            except Exception as e:  # noqa: BLE001
                return False, e

        if workers <= 1 or len(pending) <= 1:
            outs = [one(p) for p in pending]
        else:
            with ThreadPoolExecutor(max_workers=min(workers, len(pending))) as ex:
                outs = list(ex.map(one, pending))

        for item, (ok, err) in zip(pending, outs):
            if not ok:
                self.log.err(f"  {item.model_key}: 改价失败 {err}")
                item.result.write_error = str(err)
                continue
            item.result.written = True
            # 下发成功后，"我的出价"就是新价 —— 快照必须立刻反映
            item.result.prev_pct_off = item.result.my_pct_off
            item.result.my_pct_off = item.target
            item.result.my_price = item.target_price
            written.setdefault(item.slug, {})[item.uuid] = (item.model_key, item.target)
            store.put_model(ModelRecord(item.model_key, pct_off=item.target,
                                        price=item.target_price, since=item.now,
                                        reason=item.reason, slug=item.slug,
                                        uuid=item.uuid, prev_pcts=item.prev_pcts))
            self.log.info(item.line + "   [已下发]", sse=False)

    def _read_workers(self) -> int:
        """这个 hub 允许几条并发读（真 Hub 8；测试用的假 Hub 1 = 串行）。"""
        return max(1, int(getattr(self.hub, "read_workers", 1) or 1))

    def _verify(self, written: dict, live: bool) -> dict:
        store = Store(self.state)
        out = {"checked": 0, "ok": 0, "mismatch": [], "skipped": True}
        if not live or not written or not self.cfg.get("verify_writes", True):
            return out
        out["skipped"] = False
        tabs = _gather({s: (lambda s=s: self.hub.upstream_asks(s)) for s in written},
                       self._read_workers())
        for slug, models in written.items():
            tab = tabs.get(slug)
            if isinstance(tab, Exception) or tab is None:
                self.log.warn(f"[{slug}] 回读校验失败: {tab}")
                continue
            live_pct = {r.get("upstreamCatalogModelId"): r.get("pctOff")
                        for r in (tab.get("asks") or []) if r.get("upstreamCatalogModelId")}
            for uuid, (model_key, target) in models.items():
                out["checked"] += 1
                got = _f(live_pct.get(uuid))
                if got is not None and abs(got - round(float(target), 1)) < 0.05:
                    out["ok"] += 1
                    store.verify_ok(model_key)
                else:
                    out["mismatch"].append({"model": model_key, "want": round(float(target), 1),
                                            "got": got})
                    self.log.warn(f"  ⚠ 回读不一致 {model_key}: 期望 pctOff {fmt(target, 1)}, "
                                  f"平台显示 {fmt(got, 1)}（下一轮立刻重试）")
                    # 平台没收下这次改价 -> 清掉冷却时间戳，下一轮别被冷却挡住
                    store.verify_failed(model_key, time.time())
        if out["checked"] and out["ok"] == out["checked"]:
            self.log.info(f"回读校验通过：{out['ok']}/{out['checked']} 个模型的价格已生效")
        elif out["mismatch"]:
            names = ", ".join(m["model"] for m in out["mismatch"][:5])
            self._webhook(f"⚠️ 回读不一致 {len(out['mismatch'])} 个：{names}（下一轮会自动重试）")
        return out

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
            store = Store(self.state)
            prev = store.recheck(slug) or RecheckRecord(slug)
            store.put_recheck(prev.next(recovered=out["recovered"], probed=out["probed"],
                                        ts=time.time(), target=target))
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
        last = Store(self.state).recheck_last()
        if last is None:
            return True
        return last.due(time.time(), minutes)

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
        view = market_mod.view(units, official)
        return ((pct_of(official, view.ref_price) if view.ref_price else None),
                int(view.ref_units or 0),
                (pct_of(official, view.floor) if view.floor else None))

    @staticmethod
    def _market_ref(card: Optional[dict], official: float) -> Tuple[Optional[float], int]:
        ref_pct, ref_units, _floor = Engine._market_snapshot(card, official)
        return ref_pct, ref_units

    def _resume_decision(self, rec, model_key: str, slug: Optional[str],
                         uuid: Optional[str], ref_pct: Optional[float],
                         now: float, live: bool):
        """要不要恢复竞价：判定逻辑在 pause 模块，这里只负责"恢复"这个动作。"""
        if rec is None:
            # 没有停售记录（可能是别处手动关的）：补一条默认窗口，照常等。
            # slug/uuid 必须从当前行传进来 —— 否则"恢复"这一步打不开平台开关。
            rec = pause_mod.PauseRecord(
                model=model_key, slug=str(slug or ""), uuid=str(uuid or ""), since=now,
                until=now + pause_mod.DEFAULT_PAUSE_MINUTES * 60, ref_pct=None)
            pause_mod.PauseStore(self.state).put(rec)
        resume, why = pause_mod.should_resume(rec, ref_pct, now)
        if not resume:
            return False, why
        if live and rec.slug and rec.uuid:
            try:
                self.hub.set_model_enabled(rec.slug, rec.uuid, True)
            except Exception as e:          # noqa: BLE001
                # 平台明确的「不在本套餐里」是永久条件：记进 blocked，别再每轮重试
                # （以前每轮刷一条 error、记录永远删不掉，模型一直卡在「停售 · 0:00」）。
                if is_not_served(e):
                    blocked = pause_mod.mark_not_served(rec)
                    pause_mod.PauseStore(self.state).put(blocked)
                    self.log.warn(f"  {model_key}: 平台说这个模型不在本账号套餐里，"
                                  f"已停止自动恢复（换套餐后手动点「立即恢复」）")
                    return False, blocked.blocked
                self.log.err(f"  {model_key}: 自动恢复失败 {e}")
                return False, f"自动恢复失败：{e}"
            self.log.info(f"  {model_key}: 自动恢复竞价 —— {why}")
        pause_mod.PauseStore(self.state).drop(model_key)
        return True, why

    def _pick_upstream(self) -> Optional[str]:
        """挑一个我有账号的 upstream（重新探测账号时一次只动一个 tab）。"""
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
               uuid: str, upid: str) -> ModelResult:
    asks_row = asks_row or {}
    return ModelResult(
        model=d.model, slug=slug, uuid=uuid, upstream_model=upid,
        action=d.action, reason=d.reason.value if isinstance(d.reason, Reason) else str(d.reason),
        official=d.official, my_pct_off=d.my_pct_off, my_price=d.my_price,
        floor=d.floor, floor_units=d.floor_units,
        second=d.second, depth=d.depth, sellers=d.sellers,
        market_min=d.market_min,
        last_rate=_f((market_row or {}).get("lastRate")),
        target_pct_off=d.target_pct_off, target_price=d.target_price, delta_pp=d.delta_pp,
        capped=d.capped, model_enabled=d.model_enabled,
        reason_text=d.reason_text, note=d.note,
    )
