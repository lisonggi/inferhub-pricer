# -*- coding: utf-8 -*-
"""估计层：把「事实」变成「关于这个模型的在线统计量」。

这一层回答四个问题，全部是**在线、可解释、可单测**的少量浮点数：

    1) 每个价位上我大概能卖多快？        -> buckets[pct].rate   （分桶 EWMA）
    2) 降价到底有没有换来量？            -> trial + rollback    （前后等长窗口双重差分）
    3) 对手会不会跟着我降？              -> follow              （改价后对手是否同向移动）
    4) 市场是不是变了（旧数据还能信吗）  -> ph + shift_ts       （Page-Hinkley 变化点检测）

为什么要这一层：控制层如果直接看「对手报价」就会变成跟价器，被小体量的自动化对手拖进
价格战。把主信号换成「我的成交随价格怎么变」，才能判断"该不该降"这个真正要花钱的决定。

方法出处（都是成熟方法，不是自创）：
    - 分桶 EWMA / 指数遗忘：非平稳在线估计的标准做法（Brown 1959 指数平滑）
    - UCB1 上界：Auer, Cesa-Bianchi & Fischer, "Finite-time Analysis of the Multiarmed
      Bandit Problem", Machine Learning 47, 2002
    - 带容量约束的探索：Badanidiyuru, Kleinberg & Slivkins, "Bandits with Knapsacks",
      FOCS 2013 / JACM 65(4) 2018（"limited-supply dynamic posted pricing" 是它的主例子）
    - 变化点检测：Page, "Continuous Inspection Schemes", Biometrika 1954（CUSUM）；
      Page-Hinkley 检验是它的在线序贯版本
    - 双重差分（DiD）：同期市场变化要减掉，否则"市场整体涨了"会被误判成"我降价有效"
    - 部分反馈下的定价学习：Keskin & Zeevi, "Dynamic Pricing with an Unknown Demand
      Model", Operations Research 62(5):1142-1167, 2014（贪心 ILS 会"不完全学习"）

这一层**不做任何决定**，只输出数字；决定在 control.py（纯函数）。
"""
from __future__ import annotations

import math
import time
from dataclasses import dataclass, field
from typing import Dict, Optional

from .price import pct_of as _pct_of


# ---- 内部常数（算法参数，不是用户设置；用户不需要也不能调）-----------------
BUCKET_ALPHA = 0.35          # 分桶 EWMA 的折扣：约等于"最近 3 次观测为主"
MODEL_ALPHA = 0.40           # 模型整体成交速率的 EWMA 折扣
PH_DELTA = 0.5               # Page-Hinkley 容差：每轮允许的漂移（单位：σ）
PH_LAMBDA = 3.0              # Page-Hinkley 触发阈值（单位：σ 的累计偏移）
PH_VAR_ALPHA = 0.10          # 在线 σ² 的 EWMA 折扣
TRIAL_WINDOW = 20 * 60       # 降价后的观察窗（秒）：够长才看得出成交变化
BAN_PERIOD = 60 * 60         # "降价无效"之后的锁定期（秒）：这段时间不再降
FOLLOW_ALPHA = 0.30          # 对手跟随倾向的 EWMA 折扣
TRIAL_MIN_GAIN = 1.15        # 降价：成交要至少多 15% 才算有效（否则视为噪声）
TRIAL_KEEP_RATE = 0.60       # 涨价：成交至少还要剩下 60% 才算"抬得住"
UCB_C = 0.60                 # UCB 探索系数（乘在相对不确定度上）
MAX_BUCKETS = 400            # 单模型最多记多少个价位（防止 state 无限膨胀）


def _pct_key(pct: Optional[float]) -> Optional[str]:
    if pct is None:
        return None
    return f"{round(float(pct), 1):.1f}"


def _f(value) -> Optional[float]:
    if value in (None, ""):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


@dataclass
class ModelEstimate:
    """一个模型的在线统计量。全部可序列化（存进 state.json）。"""

    model: str
    # 价位 -> {"n": 观测轮数, "rate": 每分钟成交笔数（EWMA）, "at": 最后观测时间}
    buckets: Dict[str, dict] = field(default_factory=dict)
    rate: Optional[float] = None              # 我这个模型的整体成交速率（笔/分钟）
    rate_prev: Optional[float] = None         # 上一轮的速率（用于变化检测的指针）
    share: Optional[float] = None             # 我的成交 / 市场成交（0~1）
    util: Optional[float] = None              # 产能利用率（0~1，1 = 全卖光）
    follow: Optional[float] = None            # 对手跟随倾向（0~1）
    cum: float = 0.0                          # 我累计成交笔数（单调递增，试次评估用）
    trial: Optional[dict] = None              # 正在观察的那次改价（降价/涨价都记）
    rollback: bool = False                    # 这次降价被判定"没换来量" -> 该回撤
    anchor_pct: Optional[float] = None        # 价格战前的"合理价格"（真能卖动的折扣）
    recover_to: Optional[float] = None        # 抢单无效 -> 恢复到合理价格（这个折扣）
    revert_to: Optional[float] = None         # 涨价后成交掉了 -> 同步到市场价（这个折扣）
    raise_ban_until: float = 0.0              # 在这之前不再抬价（抬价失败后的冷却）
    ban_until: float = 0.0                    # 在这之前不再主动降价
    # Page-Hinkley 状态
    ph_mean: float = 0.0
    ph_var: float = 0.0
    ph_sum: float = 0.0
    ph_min: float = 0.0
    ph_max: float = 0.0
    ph_n: int = 0
    shift_ts: float = 0.0                     # 最近一次检测到"机制变了"的时间
    updated: float = 0.0
    notes: Dict[str, str] = field(default_factory=dict)

    # -- 读 -----------------------------------------------------------------
    def rate_at(self, pct: Optional[float]) -> Optional[float]:
        buck = self.buckets.get(_pct_key(pct) or "")
        return _f((buck or {}).get("rate"))

    def samples_at(self, pct: Optional[float]) -> int:
        buck = self.buckets.get(_pct_key(pct) or "")
        return int((buck or {}).get("n") or 0)

    def ucb(self, pct: Optional[float]) -> Optional[float]:
        """这个价位的成交速率**上界**（UCB1 形式）。

        样本越少上界越乐观 —— 这是 bandit 里处理"没数据的地方"的标准做法：
        宁可短暂高估，也不要因为没数据就永远不去看。
        """
        rate = self.rate_at(pct)
        if rate is None:
            return None
        n = max(1, self.samples_at(pct))
        total = max(1, sum(int((b or {}).get("n") or 0) for b in self.buckets.values()))
        bonus = UCB_C * (rate + 1e-9) * math.sqrt(math.log(total + 1) / n)
        return rate + bonus

    def banned(self, now: Optional[float] = None) -> bool:
        """这段时间不再**降价**（降价无效后的冷却）。"""
        return self.ban_until > (now if now is not None else time.time())

    def raise_banned(self, now: Optional[float] = None) -> bool:
        """这段时间不再**抬价**（抬价后成交掉了的冷却）。"""
        return self.raise_ban_until > (now if now is not None else time.time())

    def trial_pending(self, now: Optional[float] = None) -> bool:
        if not self.trial:
            return False
        now = now if now is not None else time.time()
        return now - float(self.trial.get("ts") or 0) < TRIAL_WINDOW

    # -- 存 / 取 -------------------------------------------------------------
    def to_state(self) -> dict:
        return {
            "buckets": self.buckets, "rate": self.rate, "rate_prev": self.rate_prev,
            "share": self.share, "util": self.util, "follow": self.follow,
            "cum": self.cum, "trial": self.trial, "rollback": self.rollback,
            "anchor_pct": self.anchor_pct, "recover_to": self.recover_to,
            "revert_to": self.revert_to, "raise_ban_until": self.raise_ban_until,
            "ban_until": self.ban_until, "ph_mean": self.ph_mean, "ph_var": self.ph_var,
            "ph_sum": self.ph_sum, "ph_min": self.ph_min, "ph_max": self.ph_max,
            "ph_n": self.ph_n, "shift_ts": self.shift_ts,
            "updated": self.updated, "notes": self.notes,
        }

    @classmethod
    def from_state(cls, model: str, rec: Optional[dict]) -> "ModelEstimate":
        rec = rec if isinstance(rec, dict) else {}
        est = cls(model=model)
        zero_ok = ("cum", "ban_until", "raise_ban_until", "ph_mean", "ph_var", "ph_sum", "ph_min", "ph_max",
                   "shift_ts", "updated")
        for key in ("rate", "rate_prev", "share", "util", "follow", "cum", "ban_until",
                    "ph_mean", "ph_var", "ph_sum", "ph_min", "ph_max", "shift_ts",
                    "raise_ban_until", "updated"):
            setattr(est, key, _f(rec.get(key)) or (0.0 if key in zero_ok else None))
        est.ph_n = int(rec.get("ph_n") or 0)
        est.rollback = bool(rec.get("rollback"))
        est.revert_to = _f(rec.get("revert_to"))
        est.anchor_pct = _f(rec.get("anchor_pct"))
        est.recover_to = _f(rec.get("recover_to"))
        est.trial = rec.get("trial") if isinstance(rec.get("trial"), dict) else None
        est.notes = rec.get("notes") if isinstance(rec.get("notes"), dict) else {}
        buckets = rec.get("buckets")
        if isinstance(buckets, dict):
            est.buckets = {k: v for k, v in buckets.items() if isinstance(v, dict)}
        return est


# ---------------------------------------------------------------------------
# 更新
# ---------------------------------------------------------------------------
def update(prev: Optional[ModelEstimate], facts, new_sales: int = 0,
           window_sales: Optional[int] = None, now: Optional[float] = None,
           window: Optional[float] = None) -> ModelEstimate:
    """吃进一个模型的最新事实，推进所有在线统计量。

    参数
        prev          上一轮这个模型的估计（None = 第一次见）
        facts         sensing.ModelFacts
        new_sales     距上一轮新增的成交笔数（由 engine 从我自己的成交流水算）
        window_sales  最近窗口内我的成交笔数（算份额 + 算速率都用它）
        now           当前时间戳
        window        那个窗口有多长（秒）

    速率口径用「窗口均值」而不是「本轮增量 ÷ 本轮间隔」：成交流水是按水位往前翻页
    补拉的，一次补回几百笔会把"本轮速率"顶到几百/分钟，进而把"降价前基线"抬得虚高，
    之后任何降价都会被误判成"没换来量"。窗口均值天然平滑，也更接近"我现在卖得多快"。
    """
    now = now if now is not None else time.time()
    est = ModelEstimate.from_state(facts.model, prev.to_state() if prev else None)
    dt = max(0.0, now - (est.updated or now))
    est.updated = now
    est.cum += max(0, int(new_sales or 0))

    # ---- 1) 分桶 EWMA：这个价位上我能卖多快 -------------------------------
    if dt > 0 and facts.my_pct is not None:
        if window_sales is not None and window:
            inst = max(0.0, float(window_sales)) / (float(window) / 60.0)   # 窗口均值
        else:
            inst = max(0.0, float(new_sales)) / (dt / 60.0)                 # 退化：本轮增量
        key = _pct_key(facts.my_pct)
        buck = est.buckets.get(key) or {"n": 0, "rate": inst}
        buck["rate"] = (_ema(inst, _f(buck.get("rate")), BUCKET_ALPHA))
        buck["n"] = int(buck.get("n") or 0) + 1
        buck["at"] = now
        est.buckets[key] = buck
        if len(est.buckets) > MAX_BUCKETS:
            _trim_buckets(est.buckets)
        est.rate_prev = est.rate
        est.rate = _ema(inst, est.rate, MODEL_ALPHA)

    # ---- 2) 变化点检测：机制变了就把旧数据丢掉（不然后面全是错的）---------
    if est.rate is not None:
        _page_hinkley(est, est.rate, now)

    # ---- 3) 份额与产能利用率 ---------------------------------------------
    if facts.market_volume and facts.market_volume > 0:
        mine = window_sales if window_sales is not None else facts.my_sales
        est.share = _clamp(float(mine or 0) / float(facts.market_volume), 0.0, 1.0)
    util_drained = facts.drained_ratio
    util_quota = (None if facts.remaining_pct is None else 1.0 - facts.remaining_pct / 100.0)
    est.util = max([x for x in (util_drained, util_quota) if x is not None], default=est.util)
    if est.util is not None:
        est.util = _clamp(est.util, 0.0, 1.0)

    # ---- 4) 试次评估：降价到底有没有换来量 ---------------------------------
    _evaluate_trial(est, facts, now)

    return est


def start_trial(est: ModelEstimate, facts, target_pct: float,
                now: Optional[float] = None) -> ModelEstimate:
    """记下"我刚把价格从 p0 挪到 p1"，之后用等长窗口比较成交。

    两个方向都要记（这是 win-continue / lose-reverse 的两半）：
        降价（pct 变大）：成交没变多 -> 回撤 + 本周期不再降
        涨价（pct 变小）：成交掉太多 -> 撤回原价（抬价是探索，亏了就退回去）
    """
    now = now if now is not None else time.time()
    if facts.my_pct is None or target_pct is None:
        return est
    delta = float(target_pct) - float(facts.my_pct)
    if abs(delta) < 1e-9:
        return est
    est.trial = {
        "p0": round(float(facts.my_pct), 2), "p1": round(float(target_pct), 2),
        "dir": "cut" if delta > 0 else "raise",
        "ts": now, "sales0": est.cum, "rate0": est.rate,
        "floor0": facts.floor, "share0": est.share, "util0": est.util,
    }
    est.rollback = False
    est.revert_to = None
    if delta > 0 and est.anchor_pct is None:
        # 价格战之前我们卖得动的那个折扣 = 之后的"合理价格"。
        # 只记第一次：连着往下试几格时，合理价格仍然是战前那个，不是被打下来的价。
        est.anchor_pct = round(float(facts.my_pct), 2)
    return est


def _evaluate_trial(est: ModelEstimate, facts, now: float) -> None:
    trial = est.trial
    if not trial:
        return
    started = float(trial.get("ts") or 0)
    if now - started < TRIAL_WINDOW:
        return                                        # 还没到期，不动结论
    p0 = _f(trial.get("p0"))
    basis = est.rate_at(p0)
    if basis is None:                                  # 降价前没有基线 -> 无法判断
        est.trial = None
        return
    elapsed_min = max(1e-6, (now - started) / 60.0)
    got = max(0.0, est.cum - float(trial.get("sales0") or 0))
    expect = basis * elapsed_min
    direction = str(trial.get("dir") or "cut")

    if direction == "raise":
        # 抬价：成交明显掉了就撤回去（lose-reverse）
        kept = got >= max(1.0, expect * TRIAL_KEEP_RATE)
        est.notes["trial"] = (f"抬价 {trial.get('p0')}->{trial.get('p1')} 后 {elapsed_min:.0f} 分钟成交 "
                              f"{got:.0f} 笔（抬价前基线约 {expect:.1f} 笔）")
        if not kept:
            # 抬上去卖不动，说明对手没跟着涨上来、他们比我便宜 -> 同步到他们的价格
            # （而不是回到价格战那个更低的价，那样等于白打一场还回原地）。
            market = _pct_of(facts.official, facts.ref_price) if facts.ref_price else None
            est.revert_to = market if market is not None else _f(trial.get("p0"))
            est.raise_ban_until = now + BAN_PERIOD
            est.notes["rollback"] = (
                f"抬价后成交掉了（对手没跟上来）-> 同步到市场价 {est.revert_to}%")
        else:
            # 涨价守住了成交 -> 这个水平就是新的"合理价格"
            est.anchor_pct = _f(trial.get("p1")) or est.anchor_pct
        est.trial = None
        return
    # 双重差分：市场同期也在变（facts.my_sales 是全窗口的，拿不到同期增量时
    # 退化为"与降价前的基线比"，这也是保守方向 —— 只有在明显变多时才算有效）
    effective = got > max(1.0, expect * TRIAL_MIN_GAIN)
    est.notes["trial"] = (f"降价 {trial.get('p0')}->{trial.get('p1')} 后 {elapsed_min:.0f} 分钟成交 "
                          f"{got:.0f} 笔（降价前基线约 {expect:.1f} 笔）")
    if not effective:
        est.rollback = True
        est.ban_until = now + BAN_PERIOD
        # 恢复合理价格：抢单无效就别赖在被打下来的价位上（回撤一格只会永远卡在那里）
        est.recover_to = est.anchor_pct if est.anchor_pct is not None else _f(trial.get("p0"))
        est.notes["rollback"] = (
            f"降价没换来成交（对手跟着降） -> 恢复到合理价格 {est.recover_to}%，"
            f"本额度周期内不再往下试")
    else:
        # 这一格确实换来了量 -> 它成为新的合理价格
        est.anchor_pct = _f(trial.get("p1")) or est.anchor_pct
    # 对手有没有跟着我降？（follow 系数，控制层用）
    floor0 = _f(trial.get("floor0"))
    floor_now = facts.floor
    followed = bool(floor0 and floor_now and floor_now < floor0 * (1 - 1e-9))
    est.follow = _ema(1.0 if followed else 0.0, est.follow, FOLLOW_ALPHA)
    est.trial = None


def _page_hinkley(est: ModelEstimate, value: float, now: float) -> None:
    """Page-Hinkley 变化点检测：成交速率发生持续性偏移时把旧数据作废。

    要防的事：对手换了策略、平台改了撮合、需求峰谷切换 —— 这些时候
    "历史均值"不再是同一个分布，继续用它做决定会系统性犯错。

    标准形式（Page 1954；Basseville & Nikiforov 1993）：

        m_t = m_{t-1} + (x_t - m_{t-1}) / t          在线均值
        S_t = S_{t-1} + (x_t - m_{t-1}) - δσ          累计偏移
        若 S_t - min(S) > λσ   -> 上跳
        若 max(S) - S_t > λσ   -> 下跳

    σ 用在线 EWMA 估（否则阈值只能拍脑袋）。判出变化后把每个价位的样本
    置信度减半，而不是清零：既承认"旧数据可能过期"，也不至于从零开始。
    """
    est.ph_n += 1
    if est.ph_n == 1:
        est.ph_mean = float(value)
        return
    mean_prev = est.ph_mean
    est.ph_mean = mean_prev + (float(value) - mean_prev) / est.ph_n
    dev = float(value) - mean_prev
    est.ph_var = _ema(dev * dev, (est.ph_var or None), PH_VAR_ALPHA)
    sigma = math.sqrt(max(0.0, est.ph_var))
    scale = max(sigma, abs(est.ph_mean) * 0.05, 1e-3)
    est.ph_sum += dev - PH_DELTA * scale
    est.ph_min = min(est.ph_min, est.ph_sum)
    est.ph_max = max(est.ph_max, est.ph_sum)
    if est.ph_sum - est.ph_min > PH_LAMBDA * scale:
        _reset_learning(est, now, "上跳")
    elif est.ph_max - est.ph_sum > PH_LAMBDA * scale:
        _reset_learning(est, now, "下跳")


def _reset_learning(est: ModelEstimate, now: float, direction: str = "") -> None:
    for buck in est.buckets.values():
        buck["n"] = max(1, int(buck.get("n") or 1) // 2)     # 置信度减半，不是清零
    est.ph_sum, est.ph_min, est.ph_max, est.ph_n = 0.0, 0.0, 0.0, 0
    est.shift_ts = now
    est.notes["shift"] = (f"检测到成交机制变化（{direction}）-> 旧样本置信度减半，重新学习"
                          if direction else "检测到成交机制变化 -> 旧样本置信度减半，重新学习")


def _trim_buckets(buckets: Dict[str, dict]) -> None:
    """桶太多时扔掉最久没去的那些（内存纪律，不影响近期决策）。"""
    items = sorted(buckets.items(), key=lambda kv: float((kv[1] or {}).get("at") or 0))
    for key, _ in items[: max(1, len(items) - MAX_BUCKETS)]:
        buckets.pop(key, None)


def _ema(new: float, old: Optional[float], alpha: float) -> float:
    if old is None:
        return float(new)
    return float(alpha) * float(new) + (1.0 - float(alpha)) * float(old)


def _clamp(x: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, x))
