# -*- coding: utf-8 -*-
"""把单个账号的 per-model asks 原始字段全打出来（不隐藏 token 类字段），
看有没有"这个模型还能不能用/还剩多少"的字段。"""
import json
import sys

sys.path.insert(0, ".")
import inferhub_pricer.log as logmod  # noqa: E402
from inferhub_pricer.api import Hub  # noqa: E402
from inferhub_pricer.transport import RateLimiter  # noqa: E402

cfg = json.load(open("config.json", encoding="utf-8"))
hub = Hub(cfg.get("base_url") or "https://inferhub.dev/api", cfg["api_key"],
          RateLimiter(6), logmod.Log(None, verbose=False))

provs = hub.request("GET", "/publisher/providers?page=1&pageSize=6").get("rows") or []
print("抽样账号的 observedUsedPct:", [(p.get("displayName"), p.get("observedUsedPct"),
                                   p.get("observedWindow"), p.get("drainedUntil") is not None)
                                  for p in provs])

for pr in provs[:2]:
    print(f"\n===== {pr.get('displayName')}  usedPct={pr.get('observedUsedPct')} =====")
    asks = hub.request("GET", f"/publisher/providers/{pr['id']}/asks")
    for a in asks:
        if a.get("upstreamModelId") not in ("deepseek-v4.1-flash", "glm-5.3", "deepseek-v4-flash"):
            continue
        print(f"\n--- {a['upstreamModelId']} 全部字段 ---")
        print(json.dumps(a, ensure_ascii=False, indent=2)[:2000])

# 窗口结构对比
print("\n===== 不同账号的 usage-windows 差异 =====")
for pr in provs[:4]:
    w = hub.request("GET", f"/publisher/providers/{pr['id']}/usage-windows")
    kinds = sorted(x.get("windowKind") for x in w)
    print(f"{pr.get('displayName'):22s} {len(w):>3} 个窗口  用掉的: "
          f"{[(x['windowKind'], x['usedPct']) for x in w if x.get('usedPct')][:6]}")
