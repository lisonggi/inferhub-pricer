# -*- coding: utf-8 -*-
"""估计层：把「事实」变成「关于这个模型的在线统计量」。

这一层只回答"我现在卖得怎么样"，**不决定价格**：

    1) 每个价位上我大概能卖多快？        -> buckets[pct].rate   （分桶 EWMA）
    2) 我这个模型最近卖多快？            -> rate / share        （窗口均值 + 份额）
    3) 市场是不是变了（旧数据还能信吗）  -> ph + shift_ts       （Page-Hinkley 变化点检测）

为什么不做"降价有没有用 -> 该不该回撤"那套了：价格意图现在由用户选的档位决定
（`control.decide` 的锚点）。以前那套"试价 -> 回撤 / 恢复到合理价 / 同步市场价"会
给出**第二个价格来源**，和档位锚点互相覆盖 —— 线上表现为 20 分钟一次的极限环
（64.0 ↔ 64.1、90.2 ↔ 64.0 …）。数据只用来解释行情，不拿来改主意。

方法出处（都是成熟方法，不是自创）：
    - 分桶 EWMA / 指数遗忘：非平稳在线估计的标准做法（Brown 1959 指数平滑）
    - 变化点检测：Page, "Continuous Inspection Schemes", Biometrika 1954（CUSUM）；
      Page-Hinkley 检验是它的在线序贯版本
"""
from __future__ import annotations

import dataclasses
import math
import time
from dataclasses import dataclass, field
from typing import Dict, Optional, Any

from .price import pct_of as _pct_of


# ---- 内部常数（算法参数，不是用户设置；用户不需要也不能调）-----------------
BUCKET_ALPHA = 0.35          # 分桶 EWMA 的折扣：约等于"最近 3 次观测为主"
MODEL_ALPHA = 0.40           # 模型整体成交速率的 EWMA 折扣
PH_DELTA = 0.5               # Page-Hinkley 容差：每轮允许的漂移（单位：σ）
PH_LAMBDA = 3.0              # Page-Hinkley 触发阈值（单位：σ 的累计偏移）
PH_VAR_ALPHA = 0.10          # 在线 σ² 的 EWMA 折扣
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
    cum: float = 0.0                          # 我累计成交笔数（单调递增）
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

    # -- 存 / 取 -------------------------------------------------------------
    def to_state(self) -> dict:
        """按 dataclass 字段自动导出。

        以前是一张手写的 23 键清单 —— 加了字段忘了写进来，学习状态就静默丢掉，
        而且没有任何测试会失败。现在字段就是清单。
        老 state 里已经不存在的键（trial / recover_to / revert_to …）读的时候自动忽略。
        """
        return {f.name: getattr(self, f.name)
                for f in dataclasses.fields(self) if f.name != "model"}

    @classmethod
    def from_state(cls, model: str, rec: Optional[dict]) -> "ModelEstimate":
        rec = rec if isinstance(rec, dict) else {}
        est = cls(model=model)
        for f in dataclasses.fields(cls):
            if f.name == "model":
                continue
            setattr(est, f.name, _coerce(rec.get(f.name), f.name, f.type))
        return est


def _coerce(value, name: str, kind) -> Any:
    """把 state 里读回来的值收敛回声明的类型（缺键 -> 字段默认值）。"""
    text = str(kind)
    optional = "Optional" in text
    if optional and "float" in text:
        return _f(value) or None               # 0 也当"没有"（和老口径一致）
    if optional and "dict" in text:
        return value if isinstance(value, dict) else None
    if "bool" in text:
        return bool(value)
    if "int" in text:
        return int(_f(value) or 0)
    if "float" in text:
        return float(_f(value) or 0.0)
    if "dict" in text.lower():
        if not isinstance(value, dict):
            return {}
        if name == "buckets":
            return {k: v for k, v in value.items() if isinstance(v, dict)}
        return value
    return value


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
    补拉的，一次补回几百笔会把"本轮速率"顶到几百/分钟。窗口均值天然平滑，
    也更接近"我现在卖得多快"。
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

    return est


def _page_hinkley(est: ModelEstimate, value: float, now: float) -> None:
    """Page-Hinkley 变化点检测：成交速率发生持续性偏移时把旧数据作废。

    要防的事：对手换了策略、平台改了撮合、需求峰谷切换 —— 这些时候
    "历史均值"不再是同一个分布，继续用它做解释会系统性偏。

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
