# -*- coding: utf-8 -*-
"""把 cbcn 每个模型的「供给相关字段」原样打出来，看 v4.1-flash 到底有没有账号能卖。"""
import json
import sys

sys.path.insert(0, ".")
import inferhub_pricer.log as logmod  # noqa: E402
from inferhub_pricer.api import Hub  # noqa: E402
from inferhub_pricer.transport import RateLimiter  # noqa: E402

cfg = json.load(open("config.json", encoding="utf-8"))
hub = Hub(cfg.get("base_url") or "https://inferhub.dev/api", cfg["api_key"],
          RateLimiter(8), logmod.Log(None, verbose=False))

tab = hub.request("GET", "/publisher/upstreams/codebuddy-cn/asks")
print("providerCount(upstream):", tab.get("providerCount"))
keys = ("upstreamModelId", "modelStatus", "enabled", "enabledProviderCount", "totalProviderCount",
        "planBlockedProviderCount", "blockedPlans", "pctOff", "officialInputPerMtok",
        "avgPriceRequests", "marketEarningProvidersToday", "cheapestActivePct", "activeProviderCount")
print(f"\n{'model':26s}{'status':10s}{'en':6s}{'enPC':>6}{'totalPC':>8}{'planBlk':>8}{'blockedPlans':>14}"
      f"{'pctOff':>8}{'avgReq':>9}{'mktProv':>8}{'activePC':>9}")
for r in tab.get("asks") or []:
    print(f"{r.get('upstreamModelId',''):26s}{str(r.get('modelStatus')):10s}"
          f"{str(r.get('enabled')):6s}{str(r.get('enabledProviderCount')):>6}"
          f"{str(r.get('totalProviderCount')):>8}{str(r.get('planBlockedProviderCount')):>8}"
          f"{str(r.get('blockedPlans')):>14}{str(r.get('pctOff')):>8}"
          f"{str(r.get('avgPriceRequests')):>9}{str(r.get('marketEarningProvidersToday')):>8}"
          f"{str(r.get('activeProviderCount')):>9}")

print("\n=== /catalog 里 cbcn 各模型的字段 ===")
cat = hub.request("GET", "/catalog")
for up in cat:
    if up.get("prefix") != "cbcn":
        continue
    print("upstream activeProviders:", up.get("activeProviders"), "| enabled:", up.get("enabled"),
          "| upstreamDisabled:", up.get("upstreamDisabled"))
    for m in up.get("models") or []:
        pts = m.get("pricePointsIn") or []
        print(f"  {m.get('upstreamModelId'):26s} enabled={m.get('enabled')} "
              f"modelDisabled={m.get('modelDisabled')} 档数={len(pts)} "
              f"最低档={pts[0] if pts else None}")
