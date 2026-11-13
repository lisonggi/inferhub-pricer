# -*- coding: utf-8 -*-
"""inferhub_pricer —— InferHub 自动调价核心（纯逻辑 + 薄适配层）。

分层（依赖只能向下）：

    params      参数唯一真源（一张 SPECS 表 -> 默认值 / 校验 / 前端 schema）
    price       价格 <-> pctOff 换算，0.1pp 网格取整
    bounds      「这个价允不允许」：可行区间 + clamp/fits/explain（唯一真源）
    ladder      纯函数：把平台的挂单数据整理成 [(价位, 卖家数)] 并剔除我自己
    market      市场视图：同价容差 / 零星档剔除 / 市场主力价 / 砸价判定（唯一算法）
    sensing     感知层：平台数据 -> ModelFacts（含双向差分实测的"我挂出了几家"）
    estimate    估计层：在线统计量（成交速率 / 份额 / 产能 / 对手跟随 / 变化点）
    control     控制层：纯函数，给定事实 + 估计 -> 结论（七段式，先护栏后赚钱）
    pause       停售：记录 + 恢复判定 + 停售行（「回升一格就恢复」全系统只此一份）
    store       跨轮记忆的类型化记录（供给实测 / 改价观测 / 流水 / 轮次），含集中过期清理
    safety      安全层：动作屏蔽 + 熔断（危险改价直接不许下发）
    transport   HTTP 传输（urllib -> 自动回退 curl）、限速
    api         平台端点封装（管理 API + 公开目录）
    engine      一轮完整流程：感知 -> 估计 -> 控制 -> 安全 -> 下发 -> 回读校验
    log         结构化日志（文件轮转 + 内存接收器）
    fsutil      JSON 原子读写
    demo        内置假市场（--demo）
    webapp      Web 控制台后端（REST + SSE + 异步任务）
    cli         命令行入口

只有标准库，没有第三方依赖。
"""
from .__about__ import __author__, __license__, __version__
from .api import ApiError, Hub
from .control import HOLD, SET, SKIP, Decision, Reason, decide
from .engine import CycleReport, Engine, ModelResult
from .estimate import ModelEstimate
from .ladder import Ladder, build_ladder, parse_price_points
from .log import Log
from .params import (DEFAULTS, GROUPS, SPECS, Spec, defaults, model_selected,
                     resolve, schema, validate_patch)
from .bounds import Bounds
from .pause import PauseRecord, PauseStore, should_resume
from .store import Ledger, ModelRecord, NobookRecord, RecheckRecord, SlotRecord, Store, SwapRecord
from .price import (PCT_MAX, PCT_MIN, TICK_PP, finalize_pct, pct_of, price_of,
                    close_price, fmt, snap_down, snap_up)
from .sensing import ModelFacts
from .transport import RateLimiter, http_json, http_request

__all__ = [
    "__version__", "__author__", "__license__",
    "ApiError", "Hub",
    "HOLD", "SET", "SKIP", "Decision", "Reason", "decide",
    "CycleReport", "Engine", "ModelResult",
    "ModelFacts", "ModelEstimate",
    "Ladder", "build_ladder", "parse_price_points",
    "Log",
    "DEFAULTS", "GROUPS", "SPECS", "Spec", "defaults", "model_selected",
    "resolve", "schema", "validate_patch",
    "Bounds",
    "PauseRecord", "PauseStore", "should_resume",
    "Ledger", "ModelRecord", "NobookRecord", "RecheckRecord", "SlotRecord", "Store",
    "SwapRecord",
    "PCT_MAX", "PCT_MIN", "TICK_PP", "finalize_pct", "pct_of", "price_of",
    "close_price", "fmt", "snap_down", "snap_up",
    "RateLimiter", "http_json", "http_request",
]
