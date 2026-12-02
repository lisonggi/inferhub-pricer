# -*- coding: utf-8 -*-
"""单模型定价：感知 -> 估计 -> 控制 -> 安全 -> 写意图。

一个模型的一次判断**只在这里发生**。整轮（`engine.Engine.run`）与实时调度
（`session.PricingSession`）调用的是同一个 `Pricing.evaluate()` —— 不存在两套决策。

分工：

    sensing.build   只读平台数据，产出 ModelFacts（撮合簿已扣掉我自己）
    estimate.update 维护在线统计量（成交速率 / 变化点）
    control.decide  纯函数，六道门：给定事实 + 估计 -> 该干什么
    safety.screen   屏蔽器：只在大约要写的时候过，因为它会扣让价额度、涨同向连击

跨轮记忆全部走 Store 的类型化记录（`store.py`）：记录的形状与过期规则只有那里知道。
"""
from __future__ import annotations

import copy
import json
import time
from dataclasses import dataclass, field, replace
from typing import Any, Dict, List, Optional, Tuple

from . import control, estimate, pause as pause_mod, rowview, safety, sensing
from . import ai as ai_mod
from . import learning as learning_mod
from . import market as market_mod
from .api import is_not_served
from .control import HOLD, SET, Decision, Reason
from .intent import WriteIntent
from .ladder import build_ladder
from .log import Log
from .params import (effective_max_pct, effective_min_pct, model_selected, resolve,
                     upstream_strategy)
from .price import fmt, pct_of, price_of
from .sensing import f as _f, parse_price_points
from .store import Store

# 这一行的价和撮合簿是 now 那一刻读的；算到要写时已经过去这么久，就宁可不动。
# 拿旧数据下单比不动更糟（价格是实时变的东西）。
DECISION_FRESH_SECONDS = 60
# 刚写完的这么多秒里，我们手里的"我的价"快照可能还是写之前的（实时模式约 7 秒重读一次）。
# 这段时间不拿"平台报的价"当证据，免得每一拍都重复下发同一个价；
# 过了这段窗口还对我们上次写的价 —— 说明平台侧把价改回去了（重置 / 人工 / 别的客户端），
# 必须重新主张（2026-12-01 线上：整批被重置成 50%，价格一直回不去）。
OWN_WRITE_GRACE_SECONDS = 15.0
RESUME_BACKOFF_SECONDS = 60      # 停售恢复请求失败后，多久再试（实时模式一拍 3 秒，必须退避）


def join(*parts) -> str:
    return "；".join(str(p) for p in parts if p)


@dataclass
class ModelResult:
    """一个模型这一拍的全部结论（也是行契约的唯一来源）。"""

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
    floor_units: Optional[int] = None
    second: Optional[float] = None
    depth: int = 0
    sellers: Optional[int] = None
    last_sale_ago: Optional[int] = None
    farm_sales: int = 0
    income_total: Optional[float] = None
    market_min: Optional[float] = None
    last_rate: Optional[float] = None
    ref_price: Optional[float] = None
    ref_units: int = 0
    thin_units: int = 0
    max_pct_off: Optional[float] = None
    max_pct_off_source: str = "global"
    min_pct_off: Optional[float] = None
    min_pct_off_source: str = "global"
    ai_pct_off: Optional[float] = None
    ai_note: str = ""
    learned: str = ""        # 自我学习：这个模型在各个价位上的实测成交
    my_units: int = 0        # 这一拍从簿里扣掉了几家（= 我真正挂出去的家数，不是账号总数）
    onsale_units: Optional[int] = None   # 这个模型此刻在售（能接单）的账号数 = 挂单数的上限
    listed_units: Optional[int] = None   # 这个模型**真被平台挂出去**几个号（量到的；None = 还没量到）
    listed_exact: bool = False           # 上面这个数是实测（False = 只是上限）
    listed_how: str = ""                 # 这个数是怎么来的（人话）
    rivals_at_mine: Optional[int] = None   # 跟我在同一价位上的对手有几家（不知道时 None）
    book_synced: Optional[bool] = None     # 簿里现价那一档是不是我的块（false = 簿里没有我）
    sales_per100: Optional[float] = None   # 每 100 个号 30 分钟成交几笔
    sales_rate: Optional[float] = None
    target_pct_off: Optional[float] = None
    target_price: Optional[float] = None
    delta_pp: Optional[float] = None
    capped: bool = False
    model_enabled: bool = True
    pause_until: Optional[float] = None
    pause_ref_pct: Optional[float] = None
    pause_gained_pp: Optional[float] = None
    pause_need_pp: Optional[float] = None
    pause_ready: Optional[bool] = None
    pause_blocked: Optional[str] = None
    reason_text: str = ""
    note: str = ""
    written: bool = False
    prev_pct_off: Optional[float] = None
    write_error: str = ""
    data_at: Optional[float] = None
    halted: bool = False
    dumping: bool = False
    action_label: str = "不动"
    anchor_pct_off: Optional[float] = None
    strategy_label: str = ""
    manual_until: Optional[float] = None

    def row(self) -> dict:
        return rowview.project(self)


def card_index(cards: List[dict]) -> Tuple[Dict[str, dict], Dict[str, dict]]:
    """目录卡 -> (按 uuid 索引, 按 upstreamModelId 索引)。"""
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


def _listed_of(store, model_key: str) -> Optional[int]:
    """这个模型真挂出去几家（量到过才有；量不到返回 None = 按在售数扣）。"""
    try:
        rec = store.model(model_key)
    except Exception:                       # noqa: BLE001
        return None
    return None if rec is None else rec.listed


def paused_market(card: Optional[dict], official: float,
                  my_pct: Optional[float] = None, my_live: Optional[int] = None,
                  my_total: Optional[int] = None,
                  my_listed: Optional[int] = None):
    """停售行看的市场视图（**扣掉我自己之后**的那一本簿）。

    **必须把我自己从簿里扣掉**：平台把我们的每一个在架账号都算一个卖家，
    不扣的话"主力家数"里有我一半（实测 2026-11-29：53 家是我 + 18 家对手 = 71）。
    停售恢复的判据就是"主力价回升了没"，拿含我自己的数去比没有任何意义。

    `my_listed` = 这个模型真挂出去几家（`store.ModelRecord.listed`）：只挂了一部分号的
    模型，拿在售数去扣会把同价对手一起抹掉。

    返回 `market.MarketView`（None = 这张卡没有可用的簿）。停售行的每一个数
    （主力价/家数、最低价/家数、零星、对手总数、次低）都从这一份视图取 ——
    否则就会出现"主力 95.9% / 131 家，最低也是 95.9% / 0 家"这种自相矛盾
    （2026-12-02 用户指出的）。
    """
    if not card or not official:
        return None
    try:
        units = parse_price_points(card, side="in")
    except Exception:                       # noqa: BLE001
        return None
    if not units:
        return None
    my_ask = (official * (1 - float(my_pct) / 100.0)) if my_pct else None
    budget = market_mod.my_units(my_live, my_total)
    if my_listed is not None and int(my_listed) > 0:
        budget = min(budget, int(my_listed))
    if my_ask:
        units, _removed = market_mod.minus_me(units, (my_ask,), budget, my_total=None)
    return market_mod.view(units, official)


def market_snapshot(card: Optional[dict], official: float,
                    my_pct: Optional[float] = None, my_live: Optional[int] = None,
                    my_total: Optional[int] = None,
                    my_listed: Optional[int] = None):
    """目录卡 -> (主力价折扣%, 主力档家数, 最低价折扣%)。停售恢复判定用这三个数。"""
    view = paused_market(card, official, my_pct, my_live, my_total, my_listed)
    if view is None:
        return None, 0, None
    return (pct_of(official, view.ref_price) if view.ref_price else None,
            int(view.ref_units or 0),
            pct_of(official, view.floor) if view.floor else None)


@dataclass(frozen=True)
class Policy:
    """一拍的行为策略。整轮用默认值（= 历史行为），实时模式改这几项。

    差异只在这一处显式表达，不在 evaluate 里写 `if realtime:` 的分支。
    """

    dedupe_writes: bool = False      # 目标与上次写成功的价相同就不发（实时模式省额度）
    estimate_always: bool = True     # 每拍都更新统计量；实时模式只在新成交时更新
    log_unchanged: bool = True       # 结论没变也记一条 decision；实时模式只记变化
    notify_dedupe_seconds: float = 0.0   # 同一模型同类告警的最小间隔


@dataclass
class Tick:
    """一拍：算了几个、这一拍要下发什么、每个模型上次的结论。"""

    examined: int = 0
    pending: List[WriteIntent] = field(default_factory=list)
    seen: Dict[str, tuple] = field(default_factory=dict)
    changed_at: Dict[str, float] = field(default_factory=dict)
    notified: Dict[str, float] = field(default_factory=dict)
    seq: int = 0

    def next_seq(self) -> int:
        self.seq += 1
        return self.seq


@dataclass
class Context:
    """一拍里所有模型共享的东西。"""

    slug: str
    prefix: str
    by_uuid: Dict[str, dict]
    by_upid: Dict[str, dict]
    market: Dict[str, dict]
    my_live: Optional[int]
    my_total: Optional[int]
    store: Store
    sales: dict
    cooldown: float
    live: bool
    now: float
    tick: Tick
    policy: Policy
    # 这一拍要不要**同步**等大模型（整轮模式等；实时模式一拍 3 秒，绝不等）
    ai_wait: bool = False


class Pricing:
    """决策 + 写意图。只依赖注入进来的 hub / cfg / state / log，自己无状态。"""

    def __init__(self, hub, cfg: dict, state: Optional[dict] = None,
                 log: Optional[Log] = None, planner=None):
        self.hub = hub
        self.cfg = cfg
        self.state = state if state is not None else {}
        self.log = log or Log(None, verbose=False)
        self._resume_at: Dict[str, float] = {}
        # 唯一的例外状态：AI 决策的行情卡片与上一次的目标（跨拍复用，见 ai.py）。
        # 除此之外这里仍然无状态 —— 决策只看当拍事实。
        # planner 由调用方传进来时**整个控制台共用一份**（实时/整轮看到同一个 AI 目标）。
        self._ai = planner or ai_mod.Planner(self.cfg, self.log)
        self._ai_cards: Dict[str, dict] = {}
        self._ai_tick = None
        self._ai_saved_at = 0.0

    # -- 停售 --------------------------------------------------------------
    def resume(self, rec, model_key: str, slug: Optional[str], uuid: Optional[str],
               ref_pct: Optional[float], now: float, live: bool):
        """要不要恢复竞价：判定在 pause 模块，这里只负责"恢复"这个动作。

        恢复请求失败（不是"不在套餐里"那种永久条件）要退避 60 秒：
        实时模式一拍 3 秒，不退避就是每拍往平台打一次必然失败的请求。
        """
        if rec is None:
            rec = pause_mod.PauseRecord(
                model=model_key, slug=str(slug or ""), uuid=str(uuid or ""), since=now,
                until=now + pause_mod.DEFAULT_PAUSE_MINUTES * 60, ref_pct=None)
            pause_mod.PauseStore(self.state).put(rec)
        wait = self._resume_at.get(model_key, 0.0) - now
        if wait > 0:
            return False, f"上次恢复失败，{int(wait)}s 后再试"
        ok, why = pause_mod.should_resume(rec, ref_pct, now)
        if not ok:
            return False, why
        if live and rec.slug and rec.uuid:
            try:
                self.hub.set_model_enabled(rec.slug, rec.uuid, True)
            except Exception as e:           # noqa: BLE001
                if is_not_served(e):
                    blocked = pause_mod.mark_not_served(rec)
                    pause_mod.PauseStore(self.state).put(blocked)
                    self._resume_at.pop(model_key, None)
                    self.log.warn(f"  {model_key}: 平台说这个模型不在本账号套餐里，"
                                  f"已停止自动恢复（换套餐后手动点「立即恢复」）")
                    return False, blocked.blocked
                self._resume_at[model_key] = now + RESUME_BACKOFF_SECONDS
                self.log.err(f"  {model_key}: 自动恢复失败 {e}")
                return False, f"自动恢复失败：{e}"
            self.log.info(f"  {model_key}: 自动恢复竞价 —— {why}")
        self._resume_at.pop(model_key, None)
        pause_mod.PauseStore(self.state).drop(model_key)
        return True, why

    # -- 告警 --------------------------------------------------------------
    def notify(self, text: str) -> None:
        url = self.cfg.get("webhook_url")
        if not url:
            return
        try:
            from .transport import http_request
            status, _, _, err = http_request(
                "POST", url, headers={"Content-Type": "application/json"},
                data=json.dumps({"content": text, "text": text},
                                ensure_ascii=False).encode("utf-8"),
                timeout=20, transport=self.cfg.get("transport", "auto"),
                insecure_tls=bool(self.cfg.get("insecure_tls", False)))
            if status == 0 or status >= 400:
                self.log.warn(f"webhook 发送失败: {err or status}")
        except Exception as e:               # noqa: BLE001
            self.log.warn(f"webhook 发送失败: {e}")

    def _notify_once(self, ctx: Context, key: str, text: str) -> None:
        """同一模型同一类告警，`notify_dedupe_seconds` 内只发一次。"""
        window = float(ctx.policy.notify_dedupe_seconds or 0.0)
        if window > 0:
            last = ctx.tick.notified.get(key)
            if last is not None and ctx.now - last < window:
                return
            ctx.tick.notified[key] = ctx.now
        self.notify(text)

    # -- AI 决策 -----------------------------------------------------------
    def _maybe_ai(self, ctx) -> None:
        """一拍只问一次大模型；实时模式在后台问，绝不占定价那一拍的预算。

        卡片是**上一拍**算出来的那批数（每个模型一行），所以第一拍没有卡片 = 不问，
        第二拍开始才有 AI 目标。这样就不用为了喂模型把感知算两遍。
        """
        if ctx.tick is self._ai_tick:
            return
        self._ai_tick = ctx.tick
        on, _why = ai_mod.configured(self.cfg)
        if not on:
            return
        self._ai.restore(Store(self.state).ai_panel())
        self._ai.observe(self._ai_cards)
        if not self._ai_cards:
            return
        self._ai.refresh(self._ai_cards, ctx.now, wait=ctx.ai_wait)
        st = self._ai.status()
        if st["at"] and st["at"] != self._ai_saved_at:
            self._ai_saved_at = float(st["at"])
            Store(self.state).put_ai_panel(self._ai.panel())

    def _ai_card(self, facts, p: dict, mine_age: Optional[float] = None,
                 now: Optional[float] = None, hist: str = "") -> dict:
        """喂给大模型的一行：市场全貌 + 我自己的位置 + 成交。

        大模型只有看到"对手簿长什么样、我在第几层、我卖了多少、挂了多久"，
        才分得清是"市场本来就没人买"还是"我太贵 / 我被压住了"。
        """
        off = float(facts.official or 0.0)

        def pc(price):
            if not price or off <= 0:
                return None
            return round(100.0 * (1.0 - float(price) / off), 1)

        tiers = []
        for price, count in (facts.clean_book or ()):
            pct = pc(price)
            if pct is None or not count:
                continue
            tiers.append((pct, int(count)))
        cheapest = sorted(tiers, key=lambda t: -t[0])[:5]      # 最便宜的 5 档
        my_pct = facts.my_pct
        below = sum(c for pct, c in tiers
                    if my_pct is not None and pct > float(my_pct) + 1e-9)
        at_mine = sum(c for pct, c in tiers
                      if my_pct is not None and abs(pct - float(my_pct)) <= 1e-9)
        lo, _ = effective_min_pct(self.cfg, facts.model)
        hi, _ = effective_max_pct(self.cfg, facts.model)
        # 我的挂单量：簿里我那一整块 = 在售账号数（decision 扣自己用的就是这个口径）。
        # 没有它，"30 分钟成交 3 笔"看起来像"卖得动"—— 但 3 笔 / 241 个号其实是没量。
        mine = int(facts.my_block or facts.removed or 0)
        sales = int(facts.my_sales or 0)
        per100 = round(100.0 * sales / mine, 1) if mine > 0 else None
        win = float(facts.my_window or 1800.0)
        per_hour = round(sales * 3600.0 / win, 1) if win > 0 else None
        # 比我便宜的那批"有没有分量"：一两家零星的根本吃不下需求，跟着他们让价只是白送利润
        # （AGENTS §2.2 的不对称亏损）。规则只有一份：`ai.press_label()`。
        pressed = ai_mod.press_label(below, mine)
        return {"model": facts.model, "my": my_pct,
                "myAge": int(mine_age) if mine_age else None,
                "rivalsAtMine": at_mine,                  # 和我同一档的**对手**家数
                "mine": mine,                             # 我在这一档挂了多少个号
                "per100": per100,                         # 每 100 个号 30 分钟成交几笔
                "perHour": per_hour,                      # 折成"单/小时"（和我的实测同一把尺）
                "win": int(win),                          # 成交窗口多长（秒）
                "ref": pc(facts.ref_price), "refUnits": int(facts.ref_units or 0),
                "floor": pc(facts.floor), "floorUnits": int(facts.floor_units or 0),
                "below": below,                           # 比我便宜的对手家数
                "pressed": pressed,                       # 压住 / 零星 / ""（没人比我便宜）
                "sellers": int(facts.sellers or 0),
                "book": " > ".join(f"{pct:.1f}×{c}" for pct, c in cheapest),
                "sales": sales, "lastSaleAgo": facts.last_sale_ago,
                "hist": hist,                             # 我自己在这个价位的实测成交
                "lo": lo, "hi": hi,
                "strategy": control.STRATEGY_LABEL.get(control.strategy_of(p), "")}

    # -- 单个模型 ----------------------------------------------------------
    def evaluate(self, row: dict, ctx: Context) -> Optional[ModelResult]:
        self._maybe_ai(ctx)
        upid, uuid = row.get("upstreamModelId"), row.get("upstreamCatalogModelId")
        if not upid or not uuid:
            return None
        model_key = f"{ctx.prefix}/{upid}"
        if not model_selected(self.cfg, model_key):
            return None
        now = ctx.now
        card = ctx.by_uuid.get(uuid) or ctx.by_upid.get(upid)

        if not row.get("enabled"):
            return self._paused(row, ctx, model_key, slug=ctx.slug, uuid=uuid,
                                upid=upid, card=card, now=now)

        p = resolve(self.cfg, model_key)
        # 每个平台可以各设各的档位：这个平台单独设过就用它的（slug = 这一行所属 upstream）
        per_up = upstream_strategy(self.cfg, ctx.slug)
        if per_up:
            p["strategy"] = per_up
        cap_pct, cap_src = effective_max_pct(self.cfg, model_key)
        sales = ctx.sales or {}

        prev_rec = ctx.store.model(model_key)
        also_mine = ((prev_rec.pct_off, *prev_rec.prev_pcts) if prev_rec is not None else ())
        mine_age = None
        if prev_rec is not None and prev_rec.since:
            mine_age = max(0.0, now - float(prev_rec.since))
        facts = sensing.build(row, card, ctx.market.get(model_key), model_key,
                              my_live=ctx.my_live, also_mine=also_mine,
                              mine_age=mine_age, my_total=ctx.my_total,
                              sus_pct=float(p.get("suspicious_price_pct_of_official") or 0.0),
                              sales=sales,
                              prev_tier=(prev_rec.tier if prev_rec is not None else None),
                              prev_tier_pct=(prev_rec.pct_off if prev_rec is not None
                                             else None),
                              prev_listed=(prev_rec.listed if prev_rec is not None
                                           else None),
                              prev_listed_live=(prev_rec.listed_live if prev_rec is not None
                                                else None))
        if facts is None:
            return None
        # 量到了"这个模型真挂出去几个号"就记下来（每个模型都不一样，见 ModelRecord.listed）。
        # 只在**精确**时记，而且**只往大了改**：搬家是分批上簿的，先读到的只是下限；
        # 号真变少了由读数时按在售数封顶来处理（别把好数覆盖成小一点的）。
        old_listed = prev_rec.listed if prev_rec is not None else None
        if (facts.listed_exact and facts.listed
                and (old_listed is None or int(facts.listed) > int(old_listed))):
            ctx.store.note_listed(model_key, int(facts.listed), now,
                                  slug=ctx.slug, uuid=uuid, live=ctx.my_live)
            self.log.info(f"  {model_key}: 这个模型真挂出去 {int(facts.listed)} 家"
                          f"（{facts.listed_how}；在售 {ctx.my_live} 家是上限）")
        lock = ctx.store.manual(model_key, now)
        if lock is not None:
            facts.manual_pct = lock.pct_off
            facts.manual_until = lock.until

        ctx.tick.examined += 1

        hist = ""
        if ctx.live and facts.my_pct is not None:
            # 自我学习：把"我在这个价上挂了多久、期间出了几单"记一笔（只记事实，不产生价格）
            try:
                counts = (sales or {}).get("count_by_model") or {}
                panel = ctx.store.learning()
                learning_mod.observe(panel, model_key, facts.my_pct, now,
                                     sold_total=counts.get(model_key))
                hist = learning_mod.describe(panel.get(model_key) or {}, now)
            except Exception:                # noqa: BLE001
                pass

        est = self._estimate(ctx, facts, model_key)
        ai_t = self._ai.target(model_key, now) if ai_mod.configured(self.cfg)[0] else None
        d = control.decide(facts, est, p,
                           ai=(ai_t.pct_off, ai_t.why) if ai_t is not None else None)
        d.reason_text = d.reason_text or control.text_for(d.reason)
        ai_on = ai_mod.configured(self.cfg)[0]
        if d.ai_pct_off is not None and d.ai_note:
            d.reason_text = f"{d.reason_text}（AI 理由：{d.ai_note}）"
        elif (ai_on and not facts.not_priced
              and d.reason not in (Reason.SKIP_NOT_LISTED, Reason.SKIP_NO_OFFICIAL_PRICE)):
            # AI 开着但这一行没有目标（没问到 / 过期了）：说清这一行现在是谁在定价，
            # 别让用户以为"AI 开着却按档位跑"是 bug。
            d.reason_text = f"{d.reason_text}（AI 没有这一行的目标 · 按卖法）"
        if not facts.not_priced and ai_mod.configured(self.cfg)[0]:
            self._ai_cards[model_key] = self._ai_card(facts, p, mine_age, now, hist)

        blocked = ""
        if not ctx.live:
            # 演练：只在副本上过屏蔽器 —— 让你看到"会不会被拦"，但绝不记账。
            d, blocked = safety.screen(d, self._safety_copy(), now)
        else:
            d, blocked = self._gate(d, ctx, model_key, prev_rec, now)

        result = self._result(d, ctx, row, model_key, slug=ctx.slug, uuid=uuid, upid=upid)
        result.data_at = now
        result.halted = safety.halted_until(self.state, model_key, now) is not None
        result.dumping = (d.reason is Reason.HOLD_SUSPICIOUS_FLOOR
                          or facts.market_flag in ("dump", "outlier"))
        result.action_label = control.short_label(d.reason, d.capped)
        result.anchor_pct_off = d.anchor_pct_off
        result.strategy_label = control.STRATEGY_LABEL.get(d.strategy, "")
        result.last_sale_ago = facts.last_sale_ago
        result.farm_sales = int((sales.get("window_by_model") or {}).get(model_key) or 0)
        result.income_total = (sales.get("amount_by_model") or {}).get(model_key)
        result.sales_rate = est.rate
        result.manual_until = facts.manual_until or None
        result.ref_price = facts.ref_price
        result.ref_units = int(facts.ref_units or 0)
        result.thin_units = int(facts.thin_units or 0)
        result.max_pct_off = cap_pct
        result.max_pct_off_source = cap_src
        result.min_pct_off, result.min_pct_off_source = effective_min_pct(self.cfg, model_key)
        result.ai_pct_off = d.ai_pct_off
        result.ai_note = d.ai_note
        result.learned = hist
        result.my_units = int(facts.removed or 0)
        # 在售 = 平台判定的 routable：它是"这个号在任何模型上还能接单"，是**上限**
        result.onsale_units = None if ctx.my_live is None else int(ctx.my_live)
        result.listed_units = facts.listed
        result.listed_exact = bool(facts.listed_exact)
        result.listed_how = facts.listed_how
        result.rivals_at_mine = facts.rivals_at_mine
        result.book_synced = facts.book_synced
        base = int(facts.my_block or result.my_units or 0)
        if base > 0:
            result.sales_per100 = round(100.0 * result.farm_sales / base, 1)

        self._log(ctx, d, result, facts, est, blocked)
        if blocked:
            self.log.warn(f"  {model_key}: 被安全层拦下 —— {blocked}")
        if d.reason is Reason.HOLD_SUSPICIOUS_FLOOR:
            self._notify_once(ctx, f"dump:{model_key}",
                              f"⚠️ {model_key} 出现疑似恶意砸价: 最低价 {fmt(d.floor)}"
                              f"（官方 {fmt(facts.official)}），已拒绝跟随")
        if d.action != SET or d.target_pct_off is None:
            return result
        if not ctx.live:
            return result

        target = d.target_pct_off
        prev = ctx.store.model(model_key)
        recent = ((d.my_pct_off, prev.pct_off, *prev.prev_pcts) if prev is not None
                  else (d.my_pct_off,))
        keep = tuple(x for x in recent
                     if x is not None and abs(float(x) - float(target)) > 1e-9)[:4]
        ctx.tick.pending.append(WriteIntent(
            slug=ctx.slug, uuid=uuid, model_key=model_key, target=target,
            target_price=d.target_price, result=result,
            line=(f"  {model_key}: pctOff {fmt(d.my_pct_off, 1)} -> {fmt(target, 1)}"
                  f"  (价 {fmt(d.my_price)} -> {fmt(d.target_price)},"
                  f" 最低价 {fmt(d.floor)}, 最低档 {d.floor_units} 家,"
                  f" {d.reason_text or d.reason.value})"),
            prev_pcts=keep, reason=d.reason.value, at=now, seq=ctx.tick.next_seq(),
            tier=market_mod.count_at(facts.book_raw, d.target_price)))
        return result

    # -- 门槛：冷却 / in-flight / 数据新鲜度 / 屏蔽器 ------------------------
    def _gate(self, d: Decision, ctx: Context, model_key: str, prev, now: float):
        """要写之前的所有门槛，按代价从低到高排。

        `safety.screen()` 放在**最后**：它会扣让价额度、涨同向连击。以前它在冷却判断
        之前被调用，于是"因为冷却被挡下"的那次决策也记了一笔账 —— 60 秒节奏下是瑕疵，
        3 秒节奏下会在 40 秒内把模型熔断、把日额度烧光。
        """
        if d.action != SET or d.target_pct_off is None:
            return d, ""
        target = float(d.target_pct_off)
        # "平台上的价"以**平台这一刻报的 pctOff** 为准，不是"我上次写成功的那个"。
        # 2026-12-01 线上：平台把我们的挂单整批重置回 50%（最贵），而我们记着上次写的是
        # 93.1% —— 于是去重把每一次"改回 93.1"都吞了，界面上一直是"平台上已经就是这个价了"，
        # 价格永远回不去（用户看到的是"决策说不用动"）。
        # 但刚写完的十几秒里，"我的价"快照还可能是写之前的（实时模式 ~7 秒才重读一次），
        # 这段时间不能拿它当证据 —— 否则每一拍都会重复下发同一个价。
        same_target = (prev is not None and prev.pct_off is not None
                       and not prev.verify_fail
                       and abs(float(prev.pct_off) - target) < 1e-9)
        known = d.my_pct_off is not None
        just_wrote = (prev is not None and bool(prev.since)
                      and (now - float(prev.since)) < OWN_WRITE_GRACE_SECONDS)
        matches_platform = known and abs(float(d.my_pct_off) - target) < 0.05
        if (ctx.policy.dedupe_writes and same_target
                and (not known or just_wrote or matches_platform)):
            # 平台上确实已经就是这个价了（上一次写成功、只是撮合簿还没刷新）——
            # 再发一次同样的 PUT 是纯浪费额度，还会让"写了几次"这件事失真。
            return self._hold(d, Reason.HOLD_NO_CHANGE,
                              control.text_for(Reason.HOLD_NO_CHANGE),
                              "平台上已经就是这个价了", keep_target=True), ""
        if same_target and known and not matches_platform and not just_wrote:
            self.log.warn(f"  {model_key}: 平台上的价是 {fmt(d.my_pct_off, 1)}%，"
                          f"不是我们上次写的 {fmt(target, 1)}%（被改回去了）：重新下发")

        left = prev.cooldown_left(now, ctx.cooldown) if prev is not None else 0
        if left:
            self.log.info(f"  {model_key}: 冷却中（还有 {left}s / 你设的 {ctx.cooldown:.0f}s），"
                          f"目标 pctOff {fmt(target, 1)} 顺延")
            return self._hold(d, Reason.HOLD_COOLDOWN,
                              control.text_for(Reason.HOLD_COOLDOWN),
                              f"冷却中（还有 {left}s）：你设的每模型冷却 {ctx.cooldown:.0f} 秒，"
                              f"到点再下发（目标 {fmt(target, 1)}%）",
                              keep_target=True), ""

        age = time.time() - now
        if age > DECISION_FRESH_SECONDS:
            self.log.warn(f"  {model_key}: 这一行的数据已经 {age:.0f}s 旧了，这一拍不改")
            return self._hold(d, Reason.HOLD_STALE_DATA,
                              control.text_for(Reason.HOLD_STALE_DATA),
                              f"数据已 {int(age)}s 旧：宁可不动，下一拍重读"), ""

        return safety.screen(d, self.state, now)

    def _hold(self, d: Decision, reason: Reason, text: str, note: str = "",
              keep_target: bool = False) -> Decision:
        """把决定改写成"不动"。`keep_target` = 目标还留着、只是这一拍不下发（冷却）。"""
        return replace(d, action=HOLD, reason=reason, reason_text=text,
                       target_pct_off=(d.target_pct_off if keep_target else None),
                       target_price=(d.target_price if keep_target else None),
                       delta_pp=None, note=join(d.note, note))

    def _safety_copy(self) -> dict:
        return {"safety": copy.deepcopy(self.state.get("safety") or {})}

    # -- 停售行 ------------------------------------------------------------
    def _paused(self, row: dict, ctx: Context, model_key: str, *, slug: str, uuid: str,
                upid: Any, card: Optional[dict], now: float) -> ModelResult:
        official = _f(row.get("officialInputPerMtok")) or 0.0
        pct = _f(row.get("pctOff"))
        store = pause_mod.PauseStore(self.state)
        rec = store.get(model_key)
        # 停售行的每一个数都从**同一份**市场视图取（主力/最低/零星/对手总数/次低），
        # 否则会出现"主力 95.9% / 131 家、最低也是 95.9% / 0 家"这种自相矛盾。
        view = paused_market(card, official, pct, ctx.my_live, ctx.my_total,
                             my_listed=_listed_of(ctx.store, model_key))
        ref_pct = (pct_of(official, view.ref_price)
                   if view is not None and view.ref_price else None)
        resume, why = self.resume(rec, model_key, slug, uuid, ref_pct, now, ctx.live)
        if resume:
            row = dict(row)
            row["enabled"] = True
            return self.evaluate(row, ctx)
        rec = store.get(model_key) or rec
        note = (control.text_for(Reason.HOLD_PAUSED) if rec is None
                else pause_mod.status_text(rec, ref_pct, now))
        fields = {} if rec is None else pause_mod.row_fields(rec, ref_pct)
        return ModelResult(
            model=model_key, slug=slug, uuid=uuid, upstream_model=str(upid),
            action="hold", reason=Reason.HOLD_PAUSED.value,
            official=official, my_pct_off=pct,
            my_price=(price_of(official, pct) if pct else None),
            reason_text=note, model_enabled=False,
            income_total=(ctx.sales.get("amount_by_model") or {}).get(model_key),
            onsale_units=None if ctx.my_live is None else int(ctx.my_live),
            ref_price=None if view is None else view.ref_price,
            ref_units=0 if view is None else int(view.ref_units or 0),
            thin_units=0 if view is None else int(view.thin_units or 0),
            floor=None if view is None else view.floor,
            floor_units=0 if view is None else int(view.floor_units or 0),
            second=None if view is None else view.second,
            sellers=0 if view is None else int(view.sellers or 0),
            pause_until=fields.get("pauseUntil"),
            pause_ref_pct=fields.get("pauseRefPct"),
            pause_gained_pp=fields.get("pauseGainedPp"),
            pause_need_pp=fields.get("pauseNeedPp"),
            pause_ready=fields.get("pauseReady"),
            pause_blocked=fields.get("pauseBlocked"),
            data_at=now, action_label="停售",
            halted=safety.halted_until(self.state, model_key, now) is not None)

    # -- 估计层 ------------------------------------------------------------
    def _estimate(self, ctx: Context, facts, model_key: str):
        """统计量只在"有新成交"或第一次见时更新。

        `estimate.update` 是有状态的 EWMA；同一份窗口数据被反复喂进去，会把权重
        全都堆到同一个观测上，`rate` / `ph_var` 失真。实时模式一拍 20 次，
        所以必须显式控制更新时机（Policy.estimate_always）。
        """
        raw = ctx.store.estimate_raw(model_key)
        first = raw is None
        prev = estimate.ModelEstimate.from_state(model_key, raw)
        new_sales = int((ctx.sales.get("new_by_model") or {}).get(model_key) or 0)
        if not (ctx.policy.estimate_always or first or new_sales > 0):
            return prev
        est = estimate.update(
            prev, facts, new_sales=new_sales,
            window_sales=int((ctx.sales.get("window_by_model") or {}).get(model_key) or 0),
            window=float(ctx.sales.get("window") or 1800.0), now=ctx.now)
        ctx.store.put_estimate(model_key, est.to_state())
        return est

    # -- 结论 -> 行 --------------------------------------------------------
    def _result(self, d: Decision, ctx: Context, row: dict, model_key: str, *,
                slug: str, uuid: str, upid: Any) -> ModelResult:
        asks_row = row or {}
        return ModelResult(
            model=d.model, slug=slug, uuid=uuid, upstream_model=str(upid),
            action=d.action,
            reason=d.reason.value if isinstance(d.reason, Reason) else str(d.reason),
            official=d.official, my_pct_off=d.my_pct_off, my_price=d.my_price,
            floor=d.floor, floor_units=d.floor_units,
            second=d.second, depth=d.depth, sellers=d.sellers,
            market_min=d.market_min,
            last_rate=_f((ctx.market.get(model_key) or {}).get("lastRate")),
            target_pct_off=d.target_pct_off, target_price=d.target_price, delta_pp=d.delta_pp,
            capped=d.capped, model_enabled=d.model_enabled,
            reason_text=d.reason_text, note=d.note)

    # -- 日志 --------------------------------------------------------------
    def _log(self, ctx: Context, d: Decision, result: ModelResult, facts, est,
             blocked: str) -> None:
        sig = (result.action, result.reason, result.target_pct_off, result.my_pct_off,
               result.capped, result.halted, result.model_enabled, result.pause_blocked,
               blocked or "")
        prev = ctx.tick.seen.get(result.model)
        ctx.tick.seen[result.model] = sig
        if prev != sig:
            ctx.tick.changed_at[result.model] = ctx.now
        if prev == sig and not ctx.policy.log_unchanged:
            return
        self.log.decision({
            "model": result.model, "action": d.action, "reason": d.reason.value,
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
            "dry_run": not ctx.live,
        })
