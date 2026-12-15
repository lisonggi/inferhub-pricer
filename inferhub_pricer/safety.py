# -*- coding: utf-8 -*-
"""安全层：动作屏蔽（action shielding）+ 熔断器。

为什么单独一层：控制层是"想干什么"，这一层是"允许干什么"。
一条错代码、一个错误字段、一次平台语义变更，都可能让 71 个账号同时被打到 99.9%，
十分钟就能把一天的利润打光。所有"往便宜方向走"的动作都必须先过这里。

方法出处：
    - 动作屏蔽 / 安全强化学习：Alshiekh, Bloem, Ehlers, Heinzemann, Könighofer,
      Niekum, Topcu, "Safe Reinforcement Learning via Shielding", AAAI 2018
      —— 在学习/控制器外面套一层屏蔽器，危险动作直接不可选，而不是事后惩罚
    - 熔断器（circuit breaker）：工程上的标准容错模式（Nygard, Release It!, 2007）
      —— 熔断**按模型**记，且可以手动解除（`clear()`）；只拦压价、不拦抬价
    - 变点监管（连续同向变动 = 可疑）：同变化点检测思路，Page 1954

这一层只有"价格异常"是内部常数（`MAX_BELOW_FLOOR_PP` 之类），其余的压价预算只记账不拦；
熔断阈值可由用户设置（`halt_streak`：0 = 不熔断，默认 12），因为用户明确要求自己决定
"连续压价多少次才熔断"。
"""
from __future__ import annotations

import time
from dataclasses import replace
from datetime import datetime, timezone
from typing import Optional

from .control import HOLD, SET, Reason
from .price import pct_of

# ---- 内部常数（不是用户设置）-----------------------------------------------
MAX_CUT_TICKS_PER_MODEL_DAY = 30     # 单个模型一天累计最多让 30 格（= 3.0pp）
MAX_CUT_TICKS_TOTAL_DAY = 200        # 全部模型一天累计最多让 200 格（= 20pp）
MAX_DIRECTION_STREAK = 12            # 默认熔断阈值（用户可在参数页改 halt_streak；0 = 不熔断）
STREAK_WINDOW_SECONDS = 10 * 60      # "连续"的时间口径：10 分钟内。按"轮"计在实时模式下没有意义
HALT_SECONDS = 30 * 60               # 熔断持续多久
# 「目标价离谱」的判据（真砸价 / 算错了）。**必须用 pp 比，不能按"价格便宜百分之几"算**：
# 折扣 98% 时价格只剩官方价的 2%，这时便宜 0.2pp 就已经是"价格便宜 10%"了 ——
# 拿百分比当阈值会把每一次合法的一格压价都判成"算错了"（线上曾因此卡死 14/19 个模型）。
MAX_BELOW_FLOOR_PP = 3.0             # 比市场最便宜档再便宜超过这么多 pp -> 一定是算错了
MAX_BELOW_FLOOR_RATIO = 0.5          # 目标价不到最便宜档的一半 -> 价格量级/字段混了


def halt_streak(cfg: Optional[dict]) -> int:
    """用户设置的熔断阈值：0 = 不熔断；缺省 / 非法值按默认 12。"""
    if not isinstance(cfg, dict):
        return MAX_DIRECTION_STREAK
    raw = cfg.get("halt_streak", MAX_DIRECTION_STREAK)
    try:
        n = int(raw)
    except (TypeError, ValueError):
        return MAX_DIRECTION_STREAK
    return max(0, n)


def screen(decision, state: dict, now: Optional[float] = None,
           cfg: Optional[dict] = None):
    """把控制层的决定过一遍屏蔽器。返回 (最终决定, 是否被拦下的说明)。

    **「每天压价总量」不再拦人（2026-12-02 用户要求：不管让了多少，该让必须让）。**
    这条闸原来的意思是"怕机器人跟对手拼价拼到亏损"，但它实际干的事是：用户把 23 个
    模型的范围设成 90~95，一步就让掉 198 格，之后一整天所有模型都被挡在
    "今天的压价额度用完了"上，设置根本执行不下去。亏损这件事真正的护栏是：
    折扣区间（`min/max_pct_off` + 绝对底价）、连续同向熔断。
    现在这里只**统计**今天让了多少格（给面板/日志看），从不拦。
    """
    now = now if now is not None else time.time()
    if decision.action != SET or decision.target_pct_off is None:
        return decision, ""
    limit = halt_streak(cfg)

    # ---- 一致性检查：目标价必须能由「事实」解释 --------------------------
    # 这一条比"限幅"更有用：它挡住的是"代码算错/字段读错"导致的荒谬目标，
    # 而不是合法的"从很贵跟到市场最便宜档"（那可能一次跨 20pp，但它是对的）。
    floor = decision.floor
    target_price = decision.target_price
    # 只有**继续往便宜里走**才可能是"算错了"。往上抬（pctOff 变小）永远不亏钱 ——
    # 哪怕抬完仍然比市场最便宜档深（历史遗留的深价），那恰恰是系统该做的事。
    # 以前不分方向，于是"从 95% 抬回 90%、而市场最便宜档是 80%"被判成价格异常，
    # 深的价永远抬不回来（2026-12-01 用户报的）。
    my_now = decision.my_pct_off
    going_deeper = (my_now is None
                    or float(decision.target_pct_off) > float(my_now) + 1e-9)
    # 用户自己设的折扣范围（min/max）夹出来的价是"人的配置"，不是算错：
    # control 把锚点夹到边界时已经标了 `capped` / `range_clamped`（策略的目标落在
    # 区间外也算）。那种一律放行 —— 线上实测：用户把范围设成 90~99，而平台上的价是
    # 83.3（太贵），引擎把它收进区间到 90，90 比最便宜档 83.3 深 6.7pp，
    # 于是被判成"价格异常"，永远收不进区间。
    from_config = bool(getattr(decision, "capped", False)
                       or getattr(decision, "range_clamped", False))
    if floor and target_price and going_deeper and not from_config:
        floor_pct = pct_of(decision.official, float(floor)) if decision.official else None
        target_pct = decision.target_pct_off
        too_deep = (floor_pct is not None and target_pct is not None
                    and float(target_pct) - float(floor_pct) > MAX_BELOW_FLOOR_PP)
        too_cheap = float(target_price) < float(floor) * MAX_BELOW_FLOOR_RATIO
        if too_deep or too_cheap:
            tp = "—" if target_pct is None else f"{float(target_pct):.1f}"
            fp = "—" if floor_pct is None else f"{float(floor_pct):.1f}"
            return _hold(decision, Reason.HOLD_ABSURD,
                         f"目标价 ${float(target_price):.4f}（折扣 {tp}%）比市场最便宜档 "
                         f"${float(floor):.4f}（折扣 {fp}%）便宜太多：比最便宜档还低 "
                         f"{MAX_BELOW_FLOOR_PP:.1f}pp 以上、或者不到它的一半 —— "
                         f"只有算错了才会这样，已拒绝"), "below_floor"

    store = state.setdefault("safety", {})
    day = _today(now)
    if store.get("day") != day:                       # 跨天清零
        store.clear()
        store["day"] = day
        store["cut_ticks"] = 0
        store["models"] = {}

    my_pct = decision.my_pct_off
    target = float(decision.target_pct_off)
    if my_pct is None:
        return decision, ""
    delta = target - float(my_pct)
    if abs(delta) < 1e-9:
        return decision, ""

    # ---- 只把"比市场最便宜档还便宜"算作压价 --------------------------------
    # 从 60% 一步跟到最便宜档（可能跨 20pp）不是压价，是追平竞争；真正会让利润
    # 持续流失的是"一直比最便宜档更便宜"，所以预算只按"低于最便宜档多深"来记。
    floor_pct = pct_of(float(decision.official or 0.0), float(floor)) if floor else None
    depth = 0.0 if floor_pct is None else max(0.0, target - float(floor_pct))
    is_cut = (delta > 0 and depth > 1e-9)      # 真的往便宜方向走（pctOff 变大 = 更便宜）

    # ---- 熔断：只拦压价，绝不拦抬价 --------------------------------------
    # 抬价永远不亏钱，拦它 = 白少赚。之前这条检查放在最前面，把"该抬价"的行
    # 也一起拦下来，界面上就出现"明明该抬价，却说系统自己熔断了"的矛盾。
    # 熔断是**按模型**记的：某个模型连续压价不该把别的模型一起冻住。
    halts = store.setdefault("halted", {})
    if limit > 0:                       # 0 = 不熔断：连已有熔断记录也直接放行
        until = float(halts.get(decision.model) or 0)
        if until > now and is_cut:
            left = int(until - now)
            return _hold(decision, Reason.HOLD_HALTED,
                         f"这个模型连着好几轮往便宜里调，系统自己熔断了："
                         f"还有 {left // 60} 分 {left % 60} 秒恢复（也可以一键解除）"), "halted"

    models = store.setdefault("models", {})
    rec = models.get(decision.model) or {"cut_ticks": 0, "day": day}
    if rec.get("day") != day:
        rec = {"cut_ticks": 0, "day": day}

    if depth > 1e-9:
        spent_model = float(rec.get("cut_ticks") or 0)
        spent_total = float(store.get("cut_ticks") or 0)
        # 只记账，不拦（见函数开头）。留着这个数是为了面板/日志能说"今天让了多少格"，
        # 也为了让「这个机器人在跟价吗」这件事有据可查。
        rec["cut_ticks"] = spent_model + depth
        store["cut_ticks"] = spent_total + depth
        models[decision.model] = rec

    # 连续往便宜里调太多 -> 这个模型熔断（防住"两边抖"或"我们自己在往下推"）。
    # 口径是**时间窗**，不是"轮数"：实时模式一拍 3 秒，按轮计会在 40 秒内就熔断。
    # 抬价不计入（它不烧预算、也不亏钱），窗口自己过期，不需要手工清零。
    streaks = store.setdefault("streaks", {})
    if not is_cut or from_config or limit <= 0:
        # 你设的范围夹出来的价不算"跟风压价"，不涨连击（否则改一次范围就用光连击名额）
        # 熔断关掉（halt_streak=0）时也不再累计
        return decision, ""
    raw = streaks.get(decision.model) or []
    hist = ([float(t) for t in raw] if isinstance(raw, list) else [])   # 兼容旧版的整数计数
    hist = [t for t in hist if now - t < STREAK_WINDOW_SECONDS]
    hist.append(now)
    streaks[decision.model] = hist[-limit:]
    if len(hist) >= limit:
        halts[decision.model] = now + HALT_SECONDS
        streaks[decision.model] = []
        return _hold(decision, Reason.HOLD_HALTED,
                     f"这个模型 {STREAK_WINDOW_SECONDS // 60} 分钟内连着 "
                     f"{limit} 次往便宜里调，系统自己熔断 "
                     f"{HALT_SECONDS // 60} 分钟（可以一键解除）"), "streak"
    return decision, ""


def halted_until(state: dict, model: str, now: Optional[float] = None,
                 cfg: Optional[dict] = None) -> Optional[float]:
    """这个模型现在在熔断期里吗（返回解除时刻；不在就是 None）。

    「熔断」是一个**持续状态**：连续同向改价太多轮触发，按模型记，默认 30 分钟，可以手动解除。
    它和「这一轮被拒绝」不是一回事 —— 防砸价 / 压价额度用完 / 价格异常都是当轮重新判的，
    没有需要"解除"的东西（所以界面上那个「解除熔断」按钮只对这个状态有效）。
    `halt_streak=0`（不熔断）时一律返回 None。
    """
    if cfg is not None and halt_streak(cfg) <= 0:
        return None
    store = (state or {}).get("safety") or {}
    until = float(((store.get("halted") or {}).get(model)) or 0.0)
    now = now if now is not None else time.time()
    return until if until > now else None


def clear(state: dict, models=None, now: Optional[float] = None) -> dict:
    """手动解除熔断：给了模型名就只解这些，不给就全解。

    用户的期望很直接：系统自己熔断了，我要能一键放开，也能只放开某一个。
    解除只清「熔断 + 连续计数」，**不动**压价额度（那是当天真金白银花掉的账）。
    """
    store = state.setdefault("safety", {})
    halts = store.get("halted") or {}
    streaks = store.get("streaks") or {}
    names = [str(m).strip() for m in (models or []) if str(m).strip()]
    if names:
        freed = [n for n in names if float(halts.get(n) or 0) > 0]
        for n in names:
            halts.pop(n, None)
            streaks.pop(n, None)
    else:
        freed = [n for n, ts in halts.items() if float(ts or 0) > 0]
        halts.clear()
        streaks.clear()
    store["halted"] = halts
    store["streaks"] = streaks
    store.pop("halted_until", None)      # 老版本留下的全局开关，顺手清掉
    store.pop("streak", None)
    return {"ok": True, "freed": len(freed), "models": freed}


def _hold(decision, reason, message: str):
    # 原因码必须和「已经到最高折扣」分开：那是"想改、但最高折扣不让"，
    # 这是"系统自己熔断"，两种情况用户该做的事完全不同（后者只要等）。
    # message 是直接显示给人的中文整句，别在这里塞代码名。
    return replace(decision, action=HOLD, reason=reason, reason_text=message,
                   target_pct_off=None, target_price=None, delta_pp=None,
                   note=("；".join([p for p in (decision.note, message) if p])))


def _today(now: float) -> str:
    return datetime.fromtimestamp(now, tz=timezone.utc).strftime("%Y-%m-%d")
