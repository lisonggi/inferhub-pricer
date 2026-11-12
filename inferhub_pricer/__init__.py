# -*- coding: utf-8 -*-
"""inferhub_pricer —— InferHub 自动调价核心（纯逻辑 + 薄适配层）。

分层（依赖只能向下）：

    params      参数唯一真源（一张 SPECS 表 -> 默认值 / 校验 / 前端 schema）
    price       价格 <-> pctOff 换算，0.1pp 网格取整
    ladder      纯函数：把平台的挂单数据整理成 [(价位, 卖家数)] 并剔除我自己
    decide      纯函数：给定上下文 + 参数 -> 决策（不做任何 IO）
    transport   HTTP 传输（urllib -> 自动回退 curl）、限速
    api         平台端点封装（管理 API + 公开目录）
    engine      一轮完整流程：采集 -> 决策 -> 下发 -> 回读校验
    log         结构化日志（文件轮转 + 内存接收器）
    fsutil      JSON 原子读写
    demo        内置假市场（--demo）
    webapp      Web 控制台后端（REST + SSE + 异步任务）
    cli         命令行入口

只有标准库，没有第三方依赖。
"""
from .__about__ import __author__, __license__, __version__
from .api import ApiError, Hub
from .decide import (HOLD, SET, SKIP, Context, Decision, Reason, decide)
from .engine import CycleReport, Engine, ModelResult, build_context
from .ladder import Ladder, build_ladder, parse_price_points
from .log import Log
from .params import (DEFAULTS, GROUPS, SPECS, Spec, defaults, model_selected,
                     resolve, schema, validate_patch)
from .price import (PCT_MAX, PCT_MIN, TICK_PP, finalize_pct, pct_of, price_of,
                    clamp_step, close_price, fmt, snap_down, snap_up)
from .transport import RateLimiter, http_json, http_request

__all__ = [
    "__version__", "__author__", "__license__",
    "ApiError", "Hub",
    "HOLD", "SET", "SKIP", "Context", "Decision", "Reason", "decide",
    "CycleReport", "Engine", "ModelResult", "build_context",
    "Ladder", "build_ladder", "parse_price_points",
    "Log",
    "DEFAULTS", "GROUPS", "SPECS", "Spec", "defaults", "model_selected",
    "resolve", "schema", "validate_patch",
    "PCT_MAX", "PCT_MIN", "TICK_PP", "finalize_pct", "pct_of", "price_of",
    "clamp_step", "close_price", "fmt", "snap_down", "snap_up",
    "RateLimiter", "http_json", "http_request",
]
