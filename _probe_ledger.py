# -*- coding: utf-8 -*-
"""用收益流水看「我每个模型最近有没有成交」，并测分页能力。"""
import collections
import json
import sys
import time

sys.path.insert(0, ".")
import inferhub_pricer.log as logmod  # noqa: E402
from inferhub_pricer.api import Hub  # noqa: E402
from inferhub_pricer.transport import RateLimiter  # noqa: E402

cfg = json.load(open("config.json", encoding="utf-8"))
hub = Hub(cfg.get("base_url") or "https://inferhub.dev/api", cfg["api_key"],
          RateLimiter(6), logmod.Log(None, verbose=False))

for q in ("?pageSize=200", "?limit=500"):
    try:
        led = hub.request("GET", "/publisher/earnings/ledger" + q)
        rows = led.get("rows") or []
        print(f"{q}: 返回 {len(rows)} 行, pageSize={led.get('pageSize')}, hasMore={led.get('hasMore')}")
    except Exception as e:  # noqa: BLE001
        print(q, "失败:", type(e).__name__, str(e)[:120])

led = hub.request("GET", "/publisher/earnings/ledger?pageSize=200")
rows = led.get("rows") or []
if rows:
    ts = [r.get("created_at", "") for r in rows]
    print("\n时间跨度:", min(ts)[:19], "→", max(ts)[:19], f"（{len(rows)} 行）")
    per = collections.Counter(r.get("model") for r in rows)
    print("\n按模型统计我最近的成交笔数：")
    for m, c in per.most_common():
        print(f"  {m:32s}{c:>5} 笔")
    print("\n没出现在流水里的模型（说明最近根本没成交）：")
    asks = hub.request("GET", "/publisher/upstreams/codebuddy-cn/asks").get("asks") or []
    mine = {f"cbcn/{a['upstreamModelId']}" for a in asks}
    zero = sorted(mine - set(per))
    print("  ", zero or "（所有模型都有成交）")
