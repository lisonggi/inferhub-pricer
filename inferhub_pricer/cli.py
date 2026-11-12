# -*- coding: utf-8 -*-
"""命令行入口。

    python -m inferhub_pricer.cli --selftest         离线自检（不联网）
    python -m inferhub_pricer.cli --dump             只读：打印竞价阶梯与决策
    python -m inferhub_pricer.cli --once             跑一轮（默认 dry-run，只打印不下发）
    python -m inferhub_pricer.cli --once --live      真的改价
    python -m inferhub_pricer.cli                    常驻循环（按 interval_seconds）

配置文件默认读「当前工作目录 / config.json」，可用 --config 指定相对或绝对路径。
"""
from __future__ import annotations

import argparse
import os
import random
import time
from typing import List, Optional

from .api import ApiError, Hub
from .decide import HOLD, SET, SKIP, Context, Reason, decide
from .engine import Engine
from .fsutil import atomic_write_json, read_json
from .log import Log
from .params import fill_defaults, prune, resolve
from .price import fmt
from .transport import RateLimiter

DEFAULT_BASE = "https://inferhub.dev/api"


# ---------------------------------------------------------------------------
# 离线自检：不联网，验证决策分支
# ---------------------------------------------------------------------------
def selftest() -> int:
    P = resolve({}, "cc/demo")
    cases: List[tuple] = []
    OFF = 10.0            # 官方 input 价 $10/Mtok，pctOff 90 => $1.0

    def ctx(**kw) -> Context:
        return Context(model="cc/demo", official=kw.pop("official", OFF), **kw)

    def p(**kw) -> dict:
        return resolve(kw, "cc/demo")

    cases.append(("无竞品->不动", ctx(my_pct_off=60.0), P, HOLD, Reason.HOLD_NO_COMPETITION))
    cases.append(("无竞品+指定价", ctx(my_pct_off=60.0),
                  p(no_competitor_pct_off=70.0, max_step_pp=50.0), SET, Reason.NO_COMPETITION_RAISE))
    # 供给比较：对手 vs 我的有效供给（默认阈值 50%）
    cases.append(("数量差不多->同价", ctx(my_pct_off=60.0, comp_prices=(2.0,), rival_units=50,
                                     my_units=50), P, SET, Reason.MATCH_RIVAL_BALANCED))
    cases.append(("我略少也算差不多->同价", ctx(my_pct_off=60.0, comp_prices=(2.0,),
                                          rival_units=50, my_units=40),
                  P, SET, Reason.MATCH_RIVAL_BALANCED))
    cases.append(("对手明显更多->让价", ctx(my_pct_off=60.0, comp_prices=(2.0, 2.5),
                                       rival_units=100, my_units=40),
                  P, SET, Reason.UNDERCUT_RIVAL_HEAVY))
    cases.append(("我已同价且数量差不多->不动", ctx(my_pct_off=80.0, comp_prices=(2.0,),
                                          rival_units=50, my_units=50), P, HOLD, None))
    cases.append(("我已同价但对手更多->让一格", ctx(my_pct_off=80.0, comp_prices=(2.0,),
                                          rival_units=200, my_units=50),
                  P, SET, Reason.UNDERCUT_RIVAL_HEAVY))
    cases.append(("我有效供给为0->不让价", ctx(my_pct_off=60.0, comp_prices=(2.0,),
                                        rival_units=50, my_units=0),
                  P, HOLD, Reason.HOLD_NO_MODEL_CAPACITY))
    cases.append(("已最便宜->涨价", ctx(my_pct_off=85.0, comp_prices=(2.0, 3.0)),
                  P, SET, Reason.ALREADY_CHEAPEST_RAISE))
    cases.append(("恶意砸价->不跟", ctx(my_pct_off=60.0, comp_prices=(0.2,)),
                  p(suspicious_price_pct_of_official=3.0), HOLD, Reason.HOLD_SUSPICIOUS_FLOOR))
    cases.append(("离群砸单->不跟", ctx(my_pct_off=60.0, comp_prices=(0.05, 2.0)),
                  P, HOLD, Reason.HOLD_SUSPICIOUS_FLOOR))
    cases.append(("额度低->不让价", ctx(my_pct_off=60.0, comp_prices=(2.0, 2.5), rival_units=300,
                                    my_units=10, quota_remaining=5.0),
                  P, HOLD, Reason.HOLD_LOW_QUOTA_NO_UNDERCUT))
    cases.append(("让价+单轮限幅", ctx(my_pct_off=60.0, comp_prices=(0.85, 0.9), rival_units=300,
                                  my_units=10), p(max_pct_off=92.0, max_step_pp=2.0), SET, None))
    cases.append(("防抖", ctx(my_pct_off=66.0, comp_prices=(3.4,), rival_units=1, my_units=50),
                  P, HOLD, None))
    cases.append(("阈值夹住", ctx(my_pct_off=85.0, comp_prices=(0.6, 0.7), rival_units=300,
                               my_units=10), p(max_pct_off=92.0, max_step_pp=50.0), SET, None))
    cases.append(("底价保护", ctx(my_pct_off=85.0, comp_prices=(0.4, 0.5), rival_units=300,
                               my_units=10),
                  p(min_price_pct_of_official=5.0, max_pct_off=99.0, max_step_pp=50.0), SET, None))
    cases.append(("未上架跳过", ctx(my_pct_off=None, my_price=None, comp_prices=(2.0,)),
                  P, SKIP, Reason.SKIP_NOT_LISTED))

    fails = 0
    for name, c, params, want_action, want_reason in cases:
        d = decide(c, params)
        ok = d.action == want_action and (want_reason is None or d.reason == want_reason)
        if not ok:
            fails += 1
        print(f"{'PASS' if ok else 'FAIL'}  {name:<18} action={d.action:<5} reason={str(d.reason):<30}"
              f" pctOff {fmt(d.my_pct_off, 1)} -> {fmt(d.target_pct_off, 1)}"
              f" price {fmt(d.my_price)} -> {fmt(d.target_price)}"
              + ("" if ok else f"   [期望 {want_action}/{want_reason}]"))
    print("\n全部通过" if not fails else f"\n{fails} 个用例失败")
    return 0 if not fails else 1


# ---------------------------------------------------------------------------
# 打印阶梯
# ---------------------------------------------------------------------------
def print_dump(report) -> None:
    if not report.rows:
        print("（没有可展示的模型）")
        return
    hdr = (f"{'模型':<34}{'官方':>9}{'我的价':>9}{'最低价':>9}{'对手/我':>10}"
           f"{'次低':>9}{'决策':>28}{'目标pctOff':>11}")
    print(hdr)
    print("-" * 118)
    for r in report.rows:
        both = f"{r.rival_units if r.rival_units is not None else '-'}/{r.my_units if r.my_units is not None else '-'}"
        print(f"{r.model:<34}{fmt(r.official):>9}{fmt(r.my_price):>9}{fmt(r.floor):>9}"
              f"{both:>10}"
              f"{fmt(r.second):>9}{r.reason:>28}{fmt(r.target_pct_off, 1):>11}")


# ---------------------------------------------------------------------------
# main
# ---------------------------------------------------------------------------
def load_config(path: str) -> dict:
    cfg = read_json(path)
    if cfg is None:
        raise SystemExit(f"找不到配置文件 {path}（可以从 config.example.json 复制一份）")
    cfg["api_key"] = cfg.get("api_key") or os.environ.get("INFERHUB_API_KEY") or ""
    cfg, _stale = prune(cfg)             # 老版本残留的参数直接丢掉
    return fill_defaults(cfg)            # 新版本新增的参数缺失时给默认值


def main(argv: Optional[list] = None) -> int:
    ap = argparse.ArgumentParser(prog="inferhub-pricer", description="InferHub 自动比价调价机器人")
    ap.add_argument("--config", default="config.json",
                    help="配置文件路径（默认：当前工作目录下的 config.json）")
    ap.add_argument("--once", action="store_true", help="只跑一轮")
    ap.add_argument("--live", action="store_true", help="真的下发改价（默认 dry-run）")
    ap.add_argument("--dry-run", action="store_true", help="强制 dry-run")
    ap.add_argument("--dump", action="store_true", help="只读：打印竞价阶梯与决策")
    ap.add_argument("--selftest", action="store_true", help="离线自检决策逻辑")
    ap.add_argument("--interval", type=int, default=None, help="覆盖轮询间隔（秒）")
    args = ap.parse_args(argv)

    if args.selftest:
        return selftest()

    cfg = load_config(args.config)
    if args.interval:
        cfg["interval_seconds"] = args.interval
    live = bool(args.live) and not args.dry_run and not bool(cfg.get("dry_run", True))
    if args.live and not live:
        print("⚠ config 里 dry_run=true，仍然只做只读演练；要真下单请把 dry_run 改成 false")
    if not cfg.get("api_key"):
        raise SystemExit("缺少 API key：在 config.json 填 api_key，或设置环境变量 INFERHUB_API_KEY\n"
                         "建议用 kind=config 的密钥（可读价、可改价，但不能花钱、不能提现）")

    log = Log(cfg.get("log_file") or "pricing.log.jsonl")
    hub = Hub(cfg.get("base_url") or DEFAULT_BASE, cfg["api_key"],
              RateLimiter(int(cfg.get("max_requests_per_minute") or 25)), log,
              transport=cfg.get("transport", "auto"),
              insecure_tls=bool(cfg.get("insecure_tls", False)))
    state_path = cfg.get("state_file") or "state.json"
    state = read_json(state_path, {}) or {}

    def save_state() -> None:
        try:
            atomic_write_json(state_path, state)
        except Exception as e:  # noqa: BLE001
            log.warn(f"写 state 失败: {e}")

    rules = hub.pricing_config()
    if rules:
        log.info(f"平台规则: ask 上限 = 官方价的 {fmt(rules.get('maxAskPctOfOfficial'))} 倍, "
                 f"平台抽成 {fmt(rules.get('platformFeePct'))}")
    log.info(f"InferHub 调价机器人启动，模式 = {'LIVE 真实改价' if live else 'DRY-RUN 只读演练'}，"
             f"间隔 {cfg.get('interval_seconds', 300)}s")

    interval = max(30, int(cfg.get("interval_seconds") or 300))
    engine = Engine(hub, cfg, state, log)
    rc = 0
    try:
        while True:
            try:
                report = engine.run(live=live)
                if args.dump:
                    print_dump(report)
                if args.once or args.dump:
                    break
            except ApiError as e:
                rc = 2
                log.err(f"本轮失败: {e}")
                if args.once:
                    break
            except Exception as e:  # noqa: BLE001
                rc = 3
                log.err(f"未预期异常: {type(e).__name__}: {e}")
                if args.once:
                    break
            save_state()
            if not (args.once or args.dump):
                pause = interval + random.uniform(0, min(30, interval * 0.1))
                log.info(f"休眠 {pause:.0f}s 后进入下一轮")
                time.sleep(pause)
    except KeyboardInterrupt:
        log.info("收到 Ctrl-C，退出")
    finally:
        save_state()
        log.close()
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
