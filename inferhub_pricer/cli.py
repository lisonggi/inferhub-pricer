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
from . import control, estimate, sensing
from .control import HOLD, SET, SKIP, Reason
from .engine import Engine
from .fsutil import atomic_write_json, read_json
from .log import Log
from .params import fill_defaults, prune, resolve
from .price import fmt, price_of
from .transport import RateLimiter

DEFAULT_BASE = "https://inferhub.dev/api"


# ---------------------------------------------------------------------------
# 离线自检：不联网，走真实的"感知 -> 控制"链路，把七段规则钉一遍
# ---------------------------------------------------------------------------
def selftest() -> int:
    """不联网，但**不是**绕开感知层：直接构造平台行 + 撮合簿，让 sensing.build
    真的去算"我几家 / 对手几家"，然后交给 control.decide。这样自检和线上同一条路径。"""
    OFF = 10.0                     # 官方 input 价 $10/Mtok

    def facts(my_pct=80.0, book=((2.0, 30),), slot=None, routable=None,
              not_priced=False, drained=None, remaining=None, official=OFF,
              market_volume=None, sales=None, manual_minutes=None):
        """造一个 ModelFacts：book = [(价位, 该档卖家数)]，slot = 实测我几家。"""
        ask = None if not_priced else (price_of(official, my_pct) if my_pct is not None else None)
        row = {"officialInputPerMtok": str(official),
               "pctOff": None if my_pct is None else str(my_pct),
               "askInputPerMtok": "0" if not_priced else (str(ask) if ask else "0"),
               "avgPriceRequests": market_volume,
               "enabled": True, "enabledProviderCount": 10, "planBlockedProviderCount": 0}
        card = {"pricePointsIn": [[p, c] for p, c in book]}
        slot_rec = None if slot is None else {"k": slot, "ts": time.time(), "method": "probe"}
        f = sensing.build(row, card, {}, "cc/demo", routable=routable,
                          drained_ratio=drained, remaining_pct=remaining,
                          sales=sales, slot_rec=slot_rec)
        if f is not None and manual_minutes:
            f.manual_pct = my_pct
            f.manual_until = time.time() + 60 * float(manual_minutes)
        return f

    def p(**kw) -> dict:
        return resolve(kw, "cc/demo")

    def run(f, params=None, est=None):
        return control.decide(f, est, params or P0)

    P0 = p()
    cases: List[tuple] = [
        # ---- 没有别的卖家 -------------------------------------------------
        ("无竞品->不动", facts(book=()), P0, HOLD, Reason.HOLD_NO_COMPETITION, None),
        # ---- 我比市场贵：对手少就跟价，对手多就压一格 ---------------------
        ("对手少->跟到最低价", facts(my_pct=75.0, book=((2.0, 5),), slot=25),
         P0, SET, Reason.MATCH, 80.0),
        ("对手多->跟平不破价", facts(my_pct=75.0, book=((2.0, 30),), slot=2),
         P0, SET, Reason.MATCH, 80.0),
        # ---- 卖法（档位）：同一份市场，只换档位，目标价单调往便宜里走 --------
        ("稳价·比主力贵->跟平", facts(my_pct=75.0, book=((2.0, 30),), slot=25),
         P0, SET, Reason.MATCH, 80.0),
        ("稳价·已同价->已对齐不动", facts(my_pct=80.0, book=((2.0, 30),), slot=5),
         P0, HOLD, Reason.HOLD_AT_TARGET, None),
        ("稳价·我更便宜->抬回主力价", facts(my_pct=85.0, book=((2.0, 30),), slot=5),
         P0, SET, Reason.RAISE_MARKET, 80.0),
        ("抢单·比主力低一格", facts(my_pct=80.0, book=((2.0, 30),), slot=5),
         p(strategy="fast"), SET, Reason.UNDERCUT, 80.1),
        ("压价·比主力低三格", facts(my_pct=80.0, book=((2.0, 30),), slot=5),
         p(strategy="push"), SET, Reason.UNDERCUT, 80.3),
        ("惜售·比主力贵", facts(my_pct=80.0, book=((2.0, 30),), slot=5),
         p(strategy="shy"), SET, Reason.RAISE_MARKET, 79.7),
        ("清仓·压过全场最低", facts(my_pct=80.0, book=((2.0, 30), (2.2, 5)), slot=5),
         p(strategy="clear"), SET, Reason.UNDERCUT, 80.1),
        # ---- 状态互斥：手动锁 > 试价窗 > 档位锚点 --------------------------
        ("手动定过价->锁定不覆盖", facts(my_pct=80.0, book=((2.0, 30),), slot=5,
                                  manual_minutes=10),
         p(strategy="push"), HOLD, Reason.HOLD_MANUAL, None),
        # ---- 保护：不再"产能吃满就自动涨价"，号池没货就根本不动价 ----------
        ("产能吃满->不再自动涨价", facts(my_pct=80.0, book=((2.0, 30),), slot=5, drained=1.0),
         P0, HOLD, Reason.HOLD_AT_TARGET, None),
        ("号池没货->不动价", facts(my_pct=75.0, book=((2.0, 30),), slot=5, routable=0),
         P0, HOLD, Reason.HOLD_NO_QUOTA, None),
        # ---- 保护：恶意砸价 / 僵尸挂单 ------------------------------------
        ("恶意砸价->不跟", facts(my_pct=60.0, book=((0.2, 3),), slot=1),
         p(suspicious_price_pct_of_official=3.0), HOLD, Reason.HOLD_SUSPICIOUS_FLOOR, None),
        ("零星僵尸挂单->忽略它", facts(my_pct=60.0, book=((0.05, 2), (2.0, 10)), slot=1),
         P0, SET, Reason.MATCH, 80.0),
        ("有分量的崩盘->不跟", facts(my_pct=60.0, book=((0.02, 900),), slot=1),
         p(suspicious_price_pct_of_official=3.0), HOLD, Reason.HOLD_SUSPICIOUS_FLOOR, None),
        # ---- 保护：我这个模型没货 -> 只停车，不追价 -----------------------
        ("我没货->停车", facts(my_pct=60.0, book=((2.0, 30),), slot=0),
         P0, SET, Reason.PARK_NO_SUPPLY, 80.1),
        ("我没货且已停车->不动", facts(my_pct=80.1, book=((2.0, 30),), slot=0),
         P0, HOLD, Reason.HOLD_NO_SUPPLY, None),
        # ---- 学习：降价没换来量 -> 回撤一格 ------------------------------
        ("降价无效->回撤", facts(my_pct=80.5, book=((2.0, 30),), slot=5),
         P0, SET, Reason.ROLLBACK_INEFFECTIVE, 80.4),
        # ---- 边界：护城河 / 单模型最高折扣 / 未上架 ----------------------
        ("护城河挡住让价", facts(my_pct=92.0, book=((0.6, 300),), slot=10),
         p(max_pct_off=92.0), HOLD, Reason.HOLD_AT_THRESHOLD, None),
        ("单模型最高折扣卡住", facts(my_pct=98.0, book=((0.15, 300),), slot=1),
         P0, HOLD, Reason.HOLD_AT_THRESHOLD, None),
        ("单模型最高折扣=99.9 就能让", facts(my_pct=98.0, book=((0.15, 300),), slot=1),
         resolve({"model_max_pct_off": {"cc/demo": 99.9}}, "cc/demo"),
         SET, Reason.MATCH, 98.5),
        ("散户压着->抬到主力价", facts(official=0.66, my_pct=97.2, slot=73,
                                book=((0.01848, 76), (0.02376, 3), (0.033, 1),
                                      (0.03762, 178), (0.04092, 27), (0.0429, 1180))),
         P0, SET, Reason.RAISE_MARKET, 94.3),
        ("未上架跳过", facts(my_pct=None, not_priced=True, book=((2.0, 30),), slot=1),
         P0, SKIP, Reason.SKIP_NOT_LISTED, None),
    ]

    fails = 0
    for name, f, params, want_action, want_reason, want_pct in cases:
        est = estimate.ModelEstimate(model="cc/demo")
        if name == "降价无效->回撤":
            est.rollback = True
            est.ban_until = time.time() + 600
        d = run(f, params, est)
        ok = (d.action == want_action and d.reason == want_reason
              and (want_pct is None or (d.target_pct_off is not None
                                        and abs(d.target_pct_off - want_pct) < 1e-6)))
        if not ok:
            fails += 1
        print(f"{'PASS' if ok else 'FAIL'}  {name:<24} {d.action:<5} {d.reason.value:<22}"
              f" pctOff {fmt(d.my_pct_off, 1)} -> {fmt(d.target_pct_off, 1)}"
              f"  我 {fmt(f.my_units, 0)} / 对手 {fmt(f.rival_units, 0)}")
    print("\n全部通过" if not fails else f"\n{fails} 个用例失败")
    return 0 if not fails else 1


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
        log.info(f"平台规则: ask 最多 = 官方价的 {fmt(rules.get('maxAskPctOfOfficial'))} 倍, "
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
