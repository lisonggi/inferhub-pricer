# -*- coding: utf-8 -*-
"""搞清两件事：
A) pricePointsIn 的"家数"到底怎么数（我的 175 个账号算几家？）
B) 有没有"我这个模型到底卖没卖出去"的接口（/publisher/earnings 之类）
"""
import json
import sys

sys.path.insert(0, ".")
import inferhub_pricer.log as logmod  # noqa: E402
from inferhub_pricer.api import Hub  # noqa: E402
from inferhub_pricer.transport import RateLimiter  # noqa: E402

cfg = json.load(open("config.json", encoding="utf-8"))
hub = Hub(cfg.get("base_url") or "https://inferhub.dev/api", cfg["api_key"],
          RateLimiter(8), logmod.Log(None, verbose=False))

asks = hub.request("GET", "/publisher/upstreams/codebuddy-cn/asks").get("asks") or []
my_price = {a["upstreamModelId"]: a.get("askInputPerMtok") for a in asks}
my_pct = {a["upstreamModelId"]: a.get("pctOff") for a in asks}

cat = hub.request("GET", "/catalog")
models = {}
for up in cat:
    if up.get("prefix") == "cbcn":
        for m in up.get("models") or []:
            models[m.get("upstreamModelId")] = m

print(f"{'模型':26s}{'档位总家数':>10}{'我挂这档':>9}{'我pctOff':>9}{'最低档':>22}")
for name, m in models.items():
    pts = m.get("pricePointsIn") or []
    total = sum(int(c) for _, c in pts)
    mine = None
    if my_price.get(name):
        want = round(float(my_price[name]), 8)
        for p, c in pts:
            if abs(float(p) - want) <= max(float(p) * 0.0005, 1e-9):
                mine = (p, c)
                break
    print(f"{name:26s}{total:>10}{str(mine):>22}{str(my_pct.get(name)):>9}"
          f"{str(pts[0] if pts else None):>22}")

print("\n=== /publisher/earnings ===")
try:
    e = hub.request("GET", "/publisher/earnings")
    print(json.dumps(e, ensure_ascii=False)[:1200])
except Exception as ex:  # noqa: BLE001
    print("失败:", ex)

print("\n=== /publisher/earnings/ledger?limit=3 ===")
try:
    led = hub.request("GET", "/publisher/earnings/ledger?limit=3")
    print(json.dumps(led, ensure_ascii=False)[:1500])
except Exception as ex:  # noqa: BLE001
    print("失败:", ex)
