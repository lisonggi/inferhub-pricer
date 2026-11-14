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
from dataclasses import dataclass, field
from typing import Any, Dict, List, NamedTuple, Optional, Sequence, Tuple

from .api import Hub
from . import bounds as bounds_mod
from . import control, estimate, market as market_mod, pause as pause_mod, rowview, safety, sensing
from .store import (ManualRecord, ModelRecord, NobookRecord,
                    RecheckRecord, SlotRecord, Store, SwapRecord)
from .control import Decision, Reason
from .ladder import build_ladder, parse_price_points
from .log import Log
from .params import effective_max_pct, model_selected, resolve
from .price import TICK_PP, close_price, fmt, pct_of, price_of
from . import ladder as ladder_map
from .sensing import f as _f, i as _i

SALES_WINDOW = 30 * 60            # 成交流水窗口：最近这么久内有这个模型的成交才算"卖得掉"
BOOK_MIN_ROUNDS = 2               # 连续这么多轮"撮合簿里没我"才下结论（躲开改价后的目录延迟）
# 这一行的价和撮合簿是 now 那一刻读的；如果算到要写的时候已经过去这么久，
# 那就宁可这一轮不动 —— 拿旧数据下单比不动更糟（价格是实时变的东西）。
DECISION_FRESH_SECONDS = 60
LEDGER_KEEP = 4000                # 流水时间戳最多留这么多条（约 = 最近几千笔）
# 一轮最多翻几页成交流水（平台一页最多 100 行）。
# 原来固定 3 页 = 300 行，而实测流量约 111 行/分钟、一轮间隔 5 分钟 ≈ 550 行 —— 必然截断；
# 更糟的是水位在第 1 页就跳到最新，被截掉的那段**永远不会重扫**（线上 364 次扫描里 235 次
# 正好报"新增 300 笔"，就是撞上限的签名）。现在按"这轮实际跨了多长时间"估算需要几页，
# 上限只用来防跑飞：12 页 ≈ 1200 行 ≈ 11 分钟流量，加上一轮其它请求仍远低于 30 次/分钟。
# 自动校准的规则（不加用户参数，全部内部常数）
AUTO_PROBE_IDLE = 30 * 60          # 这么久没卖出去，才值得怀疑"我是不是压根没挂出去"
AUTO_PROBE_COOLDOWN = 60 * 60      # 同一个模型最多每小时自动校准一次（探针要临时抬价）
AUTO_PROBE_PER_ROUND = 1           # 一轮最多自动测一个（限流 30 次/分钟，探针要 10 次上下）

LEDGER_MAX_PAGES = 12
LEDGER_MIN_PAGES = 2              # 至少翻两页：一页用来测流量密度，一页用来确认真的追上了

# ---- 「我到底挂出了几家」的实测（唯一可信口径，见 AGENTS.md 2.1）-------------
# 平台没有任何按模型字段能回答这个问题；唯一随它变化的观测量是撮合簿
# `pricePointsIn`（价位 -> 卖家数）。而 pctOff 是按模型统一下发的 —— 我一动价，
# 我的 k 个账号会整批一起走。于是对同一次改价取"改前/改后"两本簿：
#     ① k = c(P0)_前 − c(P0)_后      我离开后，原来那一档少了几家
#     ② k = c(P1)_后 − c(P1)_前      我到达后，新的一档多了几家
# 两条必须相等才采纳（对手同期也在动价时会对不上，那就丢弃校准）。
PROBE_STEP_PP = 2.0               # 探针往"更贵"方向挪多少 pp（对手不会跟上来）
PROBE_FREE_TRIES = 6              # 落点被别人占着时，最多再一格格往上让几次（0.1pp/次）
PROBE_WAIT = 22.0                 # 探针每次轮询间隔（秒）
PROBE_ROUNDS = 5                  # 探针最多轮询几次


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



# 供给实测全部在 sensing.py（唯一真源：measure_supply / count_at / resolve_supply）。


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
    income_total: Optional[float] = None    # 这个模型累计给我赚了多少 USD（自本机开始记录流水起）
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
    ref_price: Optional[float] = None       # 市场主力价（跳过零星小档）
    ref_units: int = 0                      # 主力档有几家
    thin_units: int = 0                     # 比主力价更便宜、但只是零星的卖家数
    max_pct_off: Optional[float] = None     # 这个模型当前生效的最高折扣
    max_pct_off_source: str = "global"      # model = 单模型单独设的 / global = 用全局
    share: Optional[float] = None           # 我的成交占市场成交的比例
    util: Optional[float] = None            # 产能利用率（1 = 全卖光）
    follow: Optional[float] = None          # 对手跟降倾向（0~1）
    sales_rate: Optional[float] = None      # 我这个模型的成交速率（笔/分钟）
    trial: str = ""                         # 试价：刚改过一次价，正在观察窗内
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
    pause_ready: Optional[bool] = None      # 回升够了没（界面不再自己比 0.1）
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
    trial_until: Optional[float] = None      # 试价观察窗到点时间（epoch 秒；空 = 没在观察）
    manual_until: Optional[float] = None     # 手动价锁到什么时候（epoch 秒；空 = 没锁）

    @property
    def rival_over(self) -> Optional[float]:
        """对手供给 ÷ 我的有效供给（倍数）。"""
        if self.rival_units is None or not self.my_units:
            return None
        return round(self.rival_units / self.my_units, 2)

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
    routable: Optional[int]
    report: "CycleReport"
    written: dict
    cooldown: float
    live: bool
    sales: dict
    capacity: dict
    store: Store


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
                self.log.warn(f"拉取成交流水失败（第 {page} 页，供给归因降级）: {e}")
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

    def auto_probe_candidates(self, rows: Sequence["ModelResult"],
                              now: Optional[float] = None) -> List[str]:
        """谁该被自动校准一次？返回 model_key 列表（最多 AUTO_PROBE_PER_ROUND 个）。

        两种都算"该测"，而且**都要定期复查**：

        * **判定没号**（我挂出了 0 家）—— 额度回来时必须能自动跟上，所以不看"多久没卖"，
          只要过了冷却就重新量一次；
        * **实测过期**（45 分钟）**且长时间没卖出去**（30 分钟）—— 数字可能已经不对了。

        探针要临时抬 2pp（这几十秒接不到单），所以同一个模型 1 小时最多测一次。
        """
        now = time.time() if now is None else float(now)
        store = Store(self.state)
        zero: List[Tuple[float, str]] = []      # 没号的：优先级最高
        stale: List[Tuple[float, str]] = []
        for row in rows or []:
            if row.model_enabled is False:                 # 停售中：不动
                continue
            if row.routable is not None and int(row.routable) <= 0:
                continue            # 号池全抽干：探针也测不出来，等 pool 里出现可接单的号再说
            if now - store.probe_last(row.model) < AUTO_PROBE_COOLDOWN:
                continue                                   # 刚测过，等冷却
            idle = float(row.last_sale_ago) if row.last_sale_ago is not None else 1e9
            if int(row.my_units or 0) == 0 and row.my_units_source in (
                    "measured", "no-book", "routable0"):
                zero.append((idle, row.model))             # 没号：定期复查，等额度回来
                continue
            if (row.slot_stale or row.slot_method in ("", "uncalibrated")) \
                    and idle >= AUTO_PROBE_IDLE:
                stale.append((idle, row.model))
        zero.sort(reverse=True)
        stale.sort(reverse=True)
        return [m for _, m in (zero + stale)[:AUTO_PROBE_PER_ROUND]]

    # -- 换档位：旧的学习待办作废 -------------------------------------------
    def _adopt_strategy(self, store: Store) -> None:
        """换档位 = 一条新指令：把上一个档位留下的待办全部作废。

        不清会发生什么（线上真的发生过）：你把卖法切到「抢单」，可模型上还压着上一档
        留下的"抬上去卖不动 -> 先不再抬"和 1 小时的抬价冷却 —— 于是它一动不动，
        界面还写着"价格合适"。档位换了，基于旧档位的结论就不再成立。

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
        # seen is None = 老状态（第一次跑这个版本）或者全新的 state。
        # 老版本留下的待办正是最该作废的东西：4.6.0 之前那条不销账的 revert_to
        # 会一路压住档位（档位是抢单、界面永远"先不再抬"）。第一次看到就当刚换过档位
        # 处理一遍；真没有待办时这一遍什么都不会发生。
        cleared = 0
        for model, raw in store.estimates().items():
            est = estimate.ModelEstimate.from_state(model, raw)
            if _clear_learning(est):
                store.put_estimate(model, est.to_state())
                cleared += 1
        locks = store.drop_all_manual()
        store.put_strategy_seen(rev, mode)
        if seen is None and not cleared and not locks:
            self.log.info(f"卖法「{label}」：第一次识别，没有需要作废的旧待办")
            return
        verb = "卖法切到" if seen is not None else "首次识别卖法"
        self.log.info(f"{verb}「{label}」：作废 {cleared} 个模型的旧待办"
                      f"（试价 / 回撤 / 恢复 / 冷却）"
                      f"{f'，解锁 {locks} 个手动价' if locks else ''}，这一轮按新档位重新对齐")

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
        if not live:
            # 演练 / 刷新 = **零副作用**：连跨轮记忆都不许动。
            # 否则一次「刷新」就能把"该回撤 / 该同步市场价"的意图悄悄抹掉 ——
            # 下一轮真跑时就不撤了，而用户以为只是看了你一眼。
            self.state = copy.deepcopy(self.state)
        store = Store(self.state)          # 跨轮记忆的类型化视图（一次 run 复用一个）
        calls0 = self.hub.calls
        cfg = self.cfg
        self._adopt_strategy(store)        # 换档位 = 一条新指令：旧的学习待办全部作废

        # /market 只用于"目录是否滞后"的交叉校验和展示，不参与定价核心 ->
        # 每 3 轮取一次就够（省 2/3 的调用），拿不到也不影响决策。
        round_no = store.bump_round()
        market = store.market_cache()
        if round_no % 3 == 1 or not market:
            try:
                market = self.hub.market() or {}
                store.put_market_cache(market)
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
        report = CycleReport(dry_run=not live, upstreams=sorted(upstreams),
                             sales_window=int(sales.get("window_sales") or 0))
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
                ctx = RowContext(
                    slug=slug, prefix=prefix, by_uuid=by_uuid, by_upid=by_upid,
                    market=market, routable=routable, report=report, written=written,
                    cooldown=cooldown, live=live and not no_capacity,
                    sales=sales, capacity=meta, store=store)
                result = self._handle_row(row, ctx)
                if result is not None:
                    report.rows.append(result)
                    self._progress(report)

        dropped = store.prune(time.time())        # 过期记录集中在这里清，状态文件不会越滚越大
        if dropped:
            self.log.info(f"清掉 {dropped} 条过期的跨轮记录（供给实测 / 改价观测 / 没挂出去）")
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
            sensing.build   只读平台数据，产出 ModelFacts（含双向差分实测的 k）
            estimate.update 维护这个模型的在线统计量（成交速率 / 份额 / 跟随倾向）
            control.decide  纯函数：给定事实 + 估计 -> 该干什么
            safety.screen   动作屏蔽 + 熔断：控制层想干的，这里决定允不允许

        跨轮记忆全部走 ctx.store 的类型化记录（store.py）：记录形状与过期规则只有那里知道。
        """
        (slug, prefix, by_uuid, by_upid) = (ctx.slug, ctx.prefix, ctx.by_uuid, ctx.by_upid)
        (market, routable, report) = (ctx.market, ctx.routable, ctx.report)
        (written, cooldown, live) = (ctx.written, ctx.cooldown, ctx.live)
        (sales, capacity, store) = (ctx.sales, ctx.capacity, ctx.store)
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
                    data_at=now, action_label="停售",
                    halted=safety.halted_until(self.state, model_key, now) is not None)
            row = dict(row)
            row["enabled"] = True            # 本轮就当它已经恢复，继续正常比价 + 写价

        p = resolve(self.cfg, model_key)      # 单模型最高折扣在这里生效
        cap_pct, cap_src = effective_max_pct(self.cfg, model_key)
        card = by_uuid.get(uuid) or by_upid.get(upid)
        sales = sales or {}
        capacity = capacity or {}

        # 「簿里没我」+「我到底有几家」都要跨轮记忆：单轮观测会被自己的改价弄瞎
        nb = store.nobook(model_key, now)          # 过期自动退回正常比价
        prev_on, prev_streak = nb.on, nb.streak
        swap_rec = store.swap(model_key, now)      # 过期自动丢掉
        slot_rec = store.slot(model_key, now)

        # ---- 感知层 ------------------------------------------------------
        facts = sensing.build(row, card, market.get(model_key), model_key,
                              routable=routable,
                              drained_ratio=capacity.get("drained_ratio"),
                              remaining_pct=capacity.get("remaining_pct"),
                              sales=sales,
                              slot_rec=(slot_rec.to_dict() if slot_rec else None),
                              swap=(swap_rec.to_dict() if swap_rec else None),
                              prev_nobook=prev_on, streak=prev_streak)
        if facts is None:
            return None
        # 手动锁：你在界面上亲手定的价。锁定期间档位不动它（第 5 道门），
        # 到期自动回到档位；换档位 = 新指令，立刻解锁。
        lock = store.manual(model_key, now)
        if lock is not None:
            facts.manual_pct = lock.pct_off
            facts.manual_until = lock.until
        store.put_nobook(NobookRecord(model_key, on=facts.unlisted,
                                      streak=facts.unlisted_rounds, since=now))

        # ---- 落盘实测结果 -------------------------------------------------
        sup = facts.supply or {}
        if sup.get("new") is not None:
            store.put_slot(SlotRecord(model_key, k=int(sup["new"]),
                                      tier_units=int(facts.tier_units), since=now,
                                      method="swap"))
            store.drop_swap(model_key)
            store.drop_zero(model_key)
        elif sup.get("zero_strike"):
            # 两条等式都在 0 上对上：可能真 0，也可能簿还没刷新 -> 连续攒够才算
            strikes = store.bump_zero(model_key, now)
            store.drop_swap(model_key)
            if strikes >= sensing.SLOT_ZERO_STRIKES:
                store.put_slot(SlotRecord(model_key, k=0, tier_units=int(facts.tier_units),
                                          since=now, method="swap-zero"))
                store.drop_zero(model_key)
        elif sup.get("evaluated"):
            store.drop_swap(model_key)           # 对不上（对手也在动价）-> 样本作废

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
        # 一次性待办：**已经做到的当场销账**（不需要动作）；要执行的那些等写成功再销账。
        _clear_intents(est, d.consumed)
        d.reason_text = d.reason_text or control.text_for(d.reason)

        # ---- 安全层（动作屏蔽 + 熔断）-------------------------------------
        # 试算（dry-run）用一份状态副本：只读地告诉你"会不会被拦"，绝不记账、
        # 也绝不触发熔断 —— 否则用户点几次「试算」就把当天额度烧光、把模型熔断。
        safety_state = self.state if live else copy.deepcopy(self.state)
        d, blocked = safety.screen(d, safety_state, now)
        if blocked:
            # 只有"连续同向改价"那个持续状态才叫熔断；其余是这一轮被拒绝，不是熔断。
            what = ("系统自己熔断了" if d.reason is Reason.HOLD_HALTED
                    else "这一轮被安全层拦下")
            self.log.warn(f"  {model_key}: {what} —— {d.reason_text or blocked}")

        result = _to_result(d, market.get(model_key), row, slug, uuid, upid, routable)
        result.data_at = now                 # 这一行的决策是拿这一刻读到的数据算的
        # 熔断是**持续状态**（可解除）；防砸价/额度用完/价格异常只是"这一轮被拒绝"。
        result.halted = safety.halted_until(self.state, model_key, now) is not None
        result.dumping = d.reason is Reason.HOLD_SUSPICIOUS_FLOOR
        result.action_label = control.short_label(d.reason, d.capped)
        result.anchor_pct_off = d.anchor_pct_off
        result.strategy_label = control.STRATEGY_LABEL.get(d.strategy, "")
        result.my_units_source = facts.my_units_source
        result.last_sale_ago = facts.last_sale_ago
        # 这一行是"这个模型我最近窗口内成交几笔"；所有模型的合计放在 report.sales_window
        result.farm_sales = int((sales.get("window_by_model") or {}).get(model_key) or 0)
        result.income_total = (sales.get("amount_by_model") or {}).get(model_key)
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
        pending = est.trial_pending(now)
        result.trial = "pending" if pending else ""
        result.trial_until = (round(now + est.trial_left(now), 3) if pending else None)
        result.manual_until = facts.manual_until or None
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
        store.put_estimate(model_key, est.to_state())

        if d.action != control.SET or d.target_pct_off is None:
            return result

        target = d.target_pct_off
        prev = store.model(model_key)
        left = prev.cooldown_left(now, cooldown) if prev is not None else 0
        if left:
            self.log.info(f"  {model_key}: 冷却中（{left}s），目标 pctOff {fmt(target, 1)} 顺延")
            # 改了原因，就要连原因文案 / 短词一起改 —— 否则界面会出现
            # "冷却"码配着"从 94.0 让到 94.1"的说明，自相矛盾。
            result.action = "hold"
            result.reason = Reason.HOLD_COOLDOWN.value
            result.reason_text = control.text_for(Reason.HOLD_COOLDOWN)
            result.action_label = control.short_label(Reason.HOLD_COOLDOWN)
            result.note = _join(result.note, f"冷却中（{left}s），到点后下发 {fmt(target, 1)}%")
            return result

        line = (f"  {model_key}: pctOff {fmt(d.my_pct_off, 1)} -> {fmt(target, 1)}"
                f"  (价 {fmt(d.my_price)} -> {fmt(d.target_price)},"
                f" 最低价 {fmt(d.floor)}, 对手 {d.rival_units} / 我 {d.my_units},"
                f" {d.reason_text or d.reason.value})")
        # 数据新鲜度硬闸：这一行的价和簿是 now 那一刻读的。如果算到这里已经过去太久
        # （读取慢 / 限流排队 / 号池探测），那就**宁可不动** —— 拿旧数据下单比不动更糟。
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
            # 演练：这一轮当作"已经下发"（state 是副本，不落盘），否则一条待办会在
            # 每次刷新里重复出现，看起来像卡住了。
            _clear_intents(est, d.applied)
            store.put_estimate(model_key, est.to_state())
            self.log.info(line + "   [dry-run]", sse=False)
            return result
        try:
            self.hub.set_ask(slug, uuid, target)
        except Exception as e:  # noqa: BLE001
            self.log.err(f"  {model_key}: 改价失败 {e}")
            result.write_error = str(e)
            return result
        result.written = True
        # 一次性待办执行完了才销账（写失败就留着，下一轮重试）
        _clear_intents(est, d.applied)
        # 下发成功后，"我的出价"就是新价 —— 快照必须立刻反映，否则界面要等下一轮才更新
        result.prev_pct_off = result.my_pct_off
        result.my_pct_off = target
        result.my_price = d.target_price
        written.setdefault(slug, {})[uuid] = (model_key, target)

        # 记下这次改价的「改前簿」：下一轮拿到「改后簿」就能用双向差分把
        # 「我这个模型到底挂出了几家」精确算出来（k = 旧档少了几家 = 新档多了几家）。
        if facts.my_price:
            store.put_swap(SwapRecord(
                model_key, p0=float(facts.my_price), p1=float(d.target_price or 0.0),
                c00=sensing.count_at(facts.book_raw, facts.my_price),
                c10=sensing.count_at(facts.book_raw, d.target_price), since=now))
        # 改价后要开一个"试价"：观察窗（约 20 分钟）结束后用成交笔数判断这次改价到底有没有用。
        # 例外：没货停车（PARK）不是价格实验 —— 给它开试价会在 20 分钟后得出"降价无效"，
        # 反过来让价格往上跳，和"没货"这个状态打架。
        if d.reason is not Reason.PARK_NO_SUPPLY:
            est = estimate.start_trial(est, facts, target, now)
        store.put_estimate(model_key, est.to_state())

        store.put_model(ModelRecord(model_key, pct_off=target, price=d.target_price,
                                    since=now, reason=d.reason.value, slug=slug, uuid=uuid))
        self.log.info(line + "   [已下发]", sse=False)
        return result

    # -- 回读校验 -----------------------------------------------------------
    @staticmethod
    def _drop_trial(store: Store, model_key: str, target: float) -> None:
        """这次改价平台没认 -> 把为它开的试价观察窗作废（价格根本没变过）。"""
        raw = store.estimate_raw(model_key)
        if not raw:
            return
        est = estimate.ModelEstimate.from_state(model_key, raw)
        p1 = _f((est.trial or {}).get("p1"))
        if est.trial and (p1 is None or abs(float(p1) - round(float(target), 1)) < 0.05):
            est.trial = None
            store.put_estimate(model_key, est.to_state())

    def _verify(self, written: dict, live: bool) -> dict:
        store = Store(self.state)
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
                    store.verify_ok(model_key)
                else:
                    out["mismatch"].append({"model": model_key, "want": round(float(target), 1),
                                            "got": got})
                    self.log.warn(f"  ⚠ 回读不一致 {model_key}: 期望 pctOff {fmt(target, 1)}, "
                                  f"平台显示 {fmt(got, 1)}（下一轮立刻重试）")
                    # 平台没收下这次改价 -> 清掉冷却时间戳，下一轮别被冷却挡住
                    store.verify_failed(model_key, time.time())
                    # 这次改价没生效 -> 改前/改后那对簿不能用来校准（会把 0 当成真值）
                    store.drop_swap(model_key)
                    # ...而且"试价观察窗"的前提也不成立：价格根本没变过。
                    # 不清掉它，下一轮会被观察窗挡住、永远重试不了（回读不一致 = 死循环）。
                    self._drop_trial(store, model_key, target)
        if out["checked"] and out["ok"] == out["checked"]:
            self.log.info(f"回读校验通过：{out['ok']}/{out['checked']} 个模型的价格已生效")
        elif out["mismatch"]:
            names = ", ".join(m["model"] for m in out["mismatch"][:5])
            self._webhook(f"⚠️ 回读不一致 {len(out['mismatch'])} 个：{names}（下一轮会自动重试）")
        return out

    # -- 主动校准（兜底 / 冷启动）--------------------------------------------
    def calibrate_slots(self, live: bool = False, step: float = PROBE_STEP_PP,
                        wait: float = PROBE_WAIT, rounds: int = PROBE_ROUNDS,
                        slug: Optional[str] = None,
                        models: Optional[Sequence[str]] = None) -> dict:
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
        if not live:
            self.state = copy.deepcopy(self.state)     # 演练：一个字节都不落盘
        store = Store(self.state)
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
        # 只量指定模型（界面上的「校准这一格」）—— 全量校准是 19 个模型一起挪价，贵且动静大；
        # 单个模型测一次只要 2~8 次请求。models 里的名字可以是 "kimi-k3.1-pro"，
        # 也可以是整行的 "cbcn/kimi-k3.1-pro"（两种都给，省得前端拆字符串）。
        only = set()
        for name in (models or []):
            name = str(name or "").strip()
            if not name:
                continue
            only.add(name.split("/", 1)[1] if "/" in name else name)
        plan: Dict[str, dict] = {}
        for mid, a in asks.items():
            if only and mid not in only:
                continue
            official = _f(a.get("officialInputPerMtok")) or 0.0
            ask0, p0 = _f(a.get("askInputPerMtok")) or 0.0, _f(a.get("pctOff"))
            if official <= 0 or ask0 <= 0 or p0 is None:
                continue                    # 未定价/图像模型：pctOff 没有意义
            if a.get("enabled") is False:
                continue                    # 停售中：停售 = 不派单，探针不该去动它的价
            book = parse_price_points(cards.get(mid) or {}, side="in")
            max_ask = _f(a.get("maxAskIn")) or 0.0
            lo = bounds_mod.bounds(official, max_ask_price=max_ask).lo   # 最贵能贵到哪
            room = p0 - lo
            if room < 0.3:
                continue                    # 已经贴着平台最贵价，没法再往上探
            # 落点：先按 step 往"更贵"（折扣更低）的方向挪 —— 这个方向对手不会跟上来；
            # 然后**挪到簿里没人站的那个价位**再出价：新价位本来是空的，
            # 簿里新冒出来的这几家就必然全是我的号（读数最干净，也不用赌别人不动）。
            # 如果 2pp 正压着别人的档位，就一格格（0.1pp）继续往上让，直到这个价没人占。
            p1 = round(p0 - min(step, room), 1)
            taken = set()
            for pt in book:
                try:
                    taken.add(round(float(pt[0]), 8))
                except (TypeError, ValueError, IndexError):
                    continue
            for _ in range(PROBE_FREE_TRIES):
                if round(price_of(official, p1), 8) not in taken:
                    break
                if p1 - TICK_PP < lo:          # 再让就超过平台允许的最贵价了
                    break
                p1 = round(p1 - TICK_PP, 1)
            ask1 = round(price_of(official, p1), 8)
            plan[mid] = {
                "uuid": a.get("upstreamCatalogModelId"), "p0": p0, "p1": p1,
                "ask0": ask0, "ask1": ask1,
                "c00": sensing.count_at(book, ask0),
                "c10": sensing.count_at(book, ask1),
            }
        report["planned"] = {m: {"from": g["p0"], "to": g["p1"], "free": g["c10"] == 0}
                             for m, g in plan.items()}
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
                                  "c0": sensing.count_at(book, g["ask0"]),
                                  "c1": sensing.count_at(book, g["ask1"])}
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
                        and sensing.count_at(book, g["ask0"]) == g["c00"]:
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
                store.put_slot(SlotRecord(f"{prefix}/{mid}", k=int(k1),
                                          tier_units=int(g["c00"]),
                                          since=time.time(), method="probe"))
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
                self.log.err(f"  {model_key}: 自动恢复失败 {e}")
                return False, f"自动恢复失败：{e}"
            self.log.info(f"  {model_key}: 自动恢复竞价 —— {why}")
        pause_mod.PauseStore(self.state).drop(model_key)
        return True, why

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


def _clear_learning(est) -> bool:
    """清掉"上一个档位留下的待办"（试价窗 / 回撤 / 恢复 / 冷却）。返回有没有真清掉东西。

    `sellable_pct`（战前卖得动的价）是**知识**不是待办，保留 —— 它不影响这一轮怎么定价。
    """
    had = bool(est.trial or est.rollback or est.recover_to is not None
               or est.revert_to is not None or est.ban_until or est.raise_ban_until)
    est.trial = None
    est.rollback = False
    est.recover_to = None
    est.revert_to = None
    est.ban_until = 0.0
    est.raise_ban_until = 0.0
    return had


def _clear_intents(est, names) -> None:
    """销账：决策说"这条一次性待办已经做到 / 已经执行"了，就把学习层那条指令清掉。

    漏掉这一步的后果：待办每轮重复压住档位（线上 8 行卡在"先不再抬"，档位是抢单）。
    """
    for name in names or ():
        if name == "rollback":
            est.rollback = False
        elif name == "recover_to":
            est.recover_to = None
        elif name == "revert_to":
            est.revert_to = None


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
