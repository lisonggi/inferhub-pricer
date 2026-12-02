# -*- coding: utf-8 -*-
"""行契约：一条决策行「有哪些列、每列是什么、谁能改」的唯一真源。

为什么要有这个模块：同一个决策行以前被投影了五次 —— dataclass 字段、`ModelResult.row()`
的驼峰字典、手写的 TS `Row` 接口、以及控制台里 4 个没有校验的 `{**r, **fields}` 改写。
契约因此一直在漏：字段生产出来但零消费者，而 TS 接口手写到第 57 个键就漂了。
加一列「停售」相关的字段要改 7 个文件。

现在只有一张表 `FIELDS`：

    project(result) -> dict      # 引擎 -> 前端那一行（唯一的投影）
    patch(row, changes) -> dict  # 操作后的即时改写（唯一的改写，按键校验）
    contract() -> dict           # 契约文件内容（golden，也是 TS 的对账依据）

加一列只改这里；忘了写说明、忘了给 dataclass 字段定性、TS 接口少一列，测试都会当场失败。
"""
from __future__ import annotations

import dataclasses
import io
import json
import os
from collections import namedtuple
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Union

from . import control
from .price import pct_of

# 一条列的定义：key（给前端的驼峰名）、source（dataclass 属性名 或 派生函数）、
# 小数位（None = 原样）、一句人话。
Field = namedtuple("Field", "key source nd note")


def P(attr: str) -> Callable[[Any], Optional[float]]:
    """派生列：价格 -> 折扣 %（两位小数）。价格一律附带折扣，前端只展示折扣。"""
    return lambda row: _as_pct(getattr(row, "official", None), getattr(row, attr, None))


def _as_pct(official, price) -> Optional[float]:
    value = pct_of(official, price) if price else None
    return None if value is None else round(value, 2)


def F(key: str, source: Union[str, Callable[[Any], Any]], nd: Optional[int], note: str) -> Field:
    return Field(key, source, nd, note)


# ---------------------------------------------------------------------------
# 字段表（顺序 = 界面上的自然顺序；改这里就等于改契约）
# ---------------------------------------------------------------------------
FIELDS: List[Field] = [
    # -- 身份 --------------------------------------------------------------
    F("model", "model", None, "模型名：prefix/upstreamModelId"),
    F("slug", "slug", None, "平台 upstream 简称"),
    F("uuid", "uuid", None, "upstreamCatalogModelId（停售/恢复要传这个）"),
    F("official", "official", None, "官方价（每百万 token）"),
    # -- 我的价 ------------------------------------------------------------
    F("myPctOff", "my_pct_off", None, "我的挂单折扣 %（唯一旋钮）"),
    F("myPrice", "my_price", None, "我的挂单价"),
    F("targetPctOff", "target_pct_off", None, "这一轮想挂的折扣 %"),
    F("targetPrice", "target_price", None, "这一轮想挂的价格"),
    F("deltaPp", "delta_pp", None, "这次改价走了多少 pp"),
    F("prevPctOff", "prev_pct_off", None, "改价前的折扣（界面显示 97.7% → 97.1%）"),
    F("written", "written", None, "是否真的下发了"),
    F("writeError", "write_error", None, "下发失败的报错"),
    # -- 市场 --------------------------------------------------------------
    F("floor", "floor", None, "市场最低价（含零星散单）"),
    F("floorPctOff", P("floor"), 2, "市场最低价对应的折扣 %"),
    F("second", "second", None, "次低档价格"),
    F("secondPctOff", P("second"), 2, "次低档对应的折扣 %"),
    F("depth", "depth", None, "比我更便宜的档位数（已扣掉我）"),
    F("sellers", "sellers", None, "对手簿的卖家总数（已扣掉我、已剔恶意竞价）"),
    F("refPrice", "ref_price", None, "市场主力价（跳过零星小档）"),
    F("refPctOff", P("ref_price"), 2, "市场主力价的折扣 %——定价相对它来定"),
    F("refUnits", "ref_units", None, "主力价那一档有几家"),
    F("thinUnits", "thin_units", None, "比主力价更便宜的零星卖家数"),
    F("marketMin", "market_min", None, "全市场最低成交价"),
    F("marketMinPctOff", P("market_min"), 2, "全市场最低成交价的折扣 %"),
    F("lastRate", "last_rate", None, "最近一笔成交价"),
    F("lastRatePctOff", P("last_rate"), 2, "最近一笔成交价的折扣 %"),
    # -- 对手 --------------------------------------------------------------
    F("floorUnits", "floor_units", None, "最低合法价那一档的家数（已扣掉我）"),
    F("lastSaleAgo", "last_sale_ago", None, "我这个模型上一次成交是多少秒前"),
    F("farmSales", "farm_sales", None, "这个模型最近窗口内我成交多少笔（不是所有模型合计）"),
    F("incomeTotal", "income_total", 6,
      "这个模型累计给我赚了多少 USD（自本机开始记录成交流水起；平台没有按模型的收入接口）"),
    # -- 在线估计 ----------------------------------------------------------
    F("salesRate", "sales_rate", 3, "我这个模型的成交速率（笔/分钟）"),
    # -- 折扣范围 ----------------------------------------------------------
    F("maxPctOff", "max_pct_off", None, "这个模型当前生效的最高折扣"),
    F("maxPctOffSource", "max_pct_off_source", None, "最高折扣哪来的：model = 单模型 / global = 全局"),
    F("minPctOff", "min_pct_off", None, "这个模型当前生效的最低折扣（最贵那一端）"),
    F("minPctOffSource", "min_pct_off_source", None, "最低折扣哪来的：model = 单模型 / global = 全局"),
    # -- AI 决策 -----------------------------------------------------------
    F("aiPctOff", "ai_pct_off", 1, "大模型这一次给的目标折扣（None = 这一次没走 AI）"),
    F("aiNote", "ai_note", None, "大模型给的一句话理由"),
    # -- 自我学习 ----------------------------------------------------------
    F("learned", "learned", None, "这个模型在各个价位上的实测成交（挂了多久、出了几单）"),
    # -- 我的量（AI 判断的尺度） -------------------------------------------
    F("onsaleUnits", "onsale_units", 0,
      "我在这个平台**在售**（能接单）的账号数 —— 这是「这个模型能挂出去多少号」的上限，"
      "不是这个模型的挂单数：每个模型的额度不一样，能挂出去多少是平台按模型算的"),
    F("listedUnits", "listed_units", 0,
      "这个模型**真被平台挂出去**几个号（把价搬到一个空价位、看簿里出现几家的那种实测）。"
      "空 = 还没量到过 —— 平台没有按模型的账号数字段，只能量"),
    F("listedExact", "listed_exact", None,
      "上面那个数是实测（true）还是估计（false = 账号数变过 / 还在搬，按上次量到的平移）"),
    F("listedHow", "listed_how", None, "这个数是怎么来的（写价搬家时自动量 / 上次量到的 / 只能是上限）"),
    F("rivalsAtMine", "rivals_at_mine", 0,
      "跟我在同一价位上的对手有几家（= 簿里那一档的家数 − 这个模型真挂出去的家数）。"
      "空 = 不知道（簿还没挂上我的价，或者这一档里有多少是我的量不准）"),
    F("bookSynced", "book_synced", None,
      "簿里现价那一档是不是我的块：true = 在 / false = 簿里没有我（还没挂上 / 号全接不了单）"
      " / 空 = 说不准"),
    F("myUnits", "my_units", 0,
      "这一拍从撮合簿里**扣掉了几家**（我在这本簿里占的家数 = 这个模型真挂出去的家数）"),
    F("salesPer100", "sales_per100", 1, "每 100 个号 30 分钟成交几笔（判断'卖得动'的尺度）"),
    # -- 决策 --------------------------------------------------------------
    F("strategyLabel", "strategy_label", None,
      "这一行用的档位：惜售 / 稳价 / 抢单 / 压价 / 清仓（决定挂价相对市场主力价落在哪一格）"),
    F("anchorPctOff", "anchor_pct_off", 2,
      "这个档位该落在哪一格（折扣 %）：决策就是往这个锚点对齐，剩下的全是护栏"),
    F("action", "action", None, "这一轮的动作：set / hold / skip"),
    F("reason", "reason", None, "决策原因码（界面不显示，显示 reasonText）"),
    F("reasonKind", lambda row: control.kind_for(row.reason), None,
      "原因分类：action/safety/paused/capped/info —— 界面靠它上色，别按码字面量分支"),
    F("reasonText", "reason_text", None, "决策原因的中文整句 —— 界面只显示这个"),
    F("note", "note", None, "补充说明（多段用；连接）"),
    F("capped", "capped", None, "目标价是否被最高折扣卡住"),
    # -- 数据新鲜度 --------------------------------------------------------
    F("dataAt", "data_at", 3,
      "这一行的决策是拿什么时刻从平台读到的数据算的（epoch 秒）。"
      "决策永远用当轮现读的价与撮合簿；这个数只是让你知道它有多新"),
    # -- 熔断 / 这一轮被拒绝（两件不同的事）--------------------------------
    F("halted", "halted", None,
      "现在在不在熔断期里（连续同向改价触发，默认 30 分钟，可手动解除）。"
      "只有它为真时「解除熔断」才有东西可解"),
    F("dumping", "dumping", None, "有人砸价、我不跟 —— 不是熔断，下一轮会重新判，没有需要解除的东西"),
    F("actionLabel", "action_label", None,
      "「动作」列那一格短词：改价 / 熔断 / 防砸价 / 今日不再让 / 价格异常 / 数据过期 / 封顶 / 停售 / 已对齐 / 手动锁 / 不领跌 / 不动"),
    F("stateLabel", lambda row: control.state_label(row.reason), None,
      "这一行现在处于什么状态（持续的）：已对齐 / 手动锁 / 不领跌 / 冷却 / "
      "熔断 / 停售 / 防砸价 / 今日不再让 / 未上架 / 改价 —— 由原因码派生，别在前端再写一份"),
    F("manualUntil", "manual_until", 3,
      "手动价的锁定期到点时间（epoch 秒）：这段时间引擎不覆盖你亲手定的价；空 = 没锁"),
    # -- 停售 --------------------------------------------------------------
    F("modelEnabled", "model_enabled", None, "这个模型我现在有没有在卖（停售 = false）"),
    F("pauseUntil", "pause_until", None, "停售到点时间；空 = 一直停（等手动恢复）"),
    F("pauseRefPct", "pause_ref_pct", None, "停售那一刻的市场主力价（折扣 %）"),
    F("pauseGainedPp", "pause_gained_pp", 2, "市场回来多少 pp（>0 = 对手抬回去了）"),
    F("pauseNeedPp", "pause_need_pp", 2, "还差多少 pp 才算回升"),
    F("pauseReady", "pause_ready", None, "回升够了没（阈值归 pause 模块，前端不许自己比）"),
    F("pauseBlocked", "pause_blocked", None,
      "非空 = 平台永久拒绝自动恢复（如「本账号套餐不提供这个模型」），只能手动点「立即恢复」"),
]

# dataclass 里存在、但**故意不下发**给前端的字段。
# 加字段时测试会强制你做这个决定：要么进 FIELDS，要么进这里。
INTERNAL = frozenset({"upstream_model"})


# ---------------------------------------------------------------------------
# 投影
# ---------------------------------------------------------------------------
def keys() -> List[str]:
    return [f.key for f in FIELDS]


def attrs() -> List[str]:
    """字段表里引用的 dataclass 属性名（派生列不算）。"""
    return [f.source for f in FIELDS if isinstance(f.source, str)]


def _round(value: Any, nd: Optional[int]) -> Any:
    if nd is None or value is None or isinstance(value, bool):
        return value
    if not isinstance(value, (int, float)):
        return value
    return round(float(value), nd)


def project(result: Any) -> dict:
    """一条 ModelResult -> 下发给前端的那一行。这是唯一的投影。"""
    out = {}
    for f in FIELDS:
        raw = f.source(result) if callable(f.source) else getattr(result, f.source, None)
        out[f.key] = _round(raw, f.nd)
    return out


def require(keys_: Iterable[str]) -> None:
    """这些键必须是契约里的列，否则当场炸（拼错列名是最贵的错）。"""
    known = set(keys())
    unknown = sorted(set(keys_) - known)
    if unknown:
        raise KeyError(f"行契约里没有这些列: {unknown}")


def patch(row: dict, changes: Dict[str, Any]) -> dict:
    """操作后即时改一行：只接受契约里的列，返回新行（不改入参）。"""
    require(changes)
    out = dict(row)
    out.update(changes)
    return out


# ---------------------------------------------------------------------------
# 契约文件（golden）：字段表的可提交快照，也是 TS 接口的对账依据
# ---------------------------------------------------------------------------
def contract() -> dict:
    return {
        "note": "由 inferhub_pricer/rowview.py 生成，不要手改；改字段请跑 "
                "`python -m inferhub_pricer.rowview`",
        "keys": keys(),
        "internal": sorted(INTERNAL),
        "fields": {
            f.key: {
                "from": f.source if isinstance(f.source, str) else "派生",
                "round": f.nd,
                "note": f.note,
            }
            for f in FIELDS
        },
    }


def write_contract(path: str) -> str:
    text = json.dumps(contract(), ensure_ascii=False, indent=2) + "\n"
    io.open(path, "w", encoding="utf-8", newline="\n").write(text)
    return path


def main() -> None:
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    path = os.path.join(root, "tests", "golden", "row_contract.json")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    print(write_contract(path))


if __name__ == "__main__":
    main()
