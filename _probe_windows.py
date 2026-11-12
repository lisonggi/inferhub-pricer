# -*- coding: utf-8 -*-
"""验证「每个模型有自己的额度」：看 usage-windows 的 windowKind 是不是按模型分的。"""
import json
import sys

sys.path.insert(0, ".")
import inferhub_pricer.log as logmod  # noqa: E402
from inferhub_pricer.api import Hub  # noqa: E402
from inferhub_pricer.transport import RateLimiter  # noqa: E402

cfg = json.load(open("config.json", encoding="utf-8"))
hub = Hub(cfg.get("base_url") or "https://inferhub.dev/api", cfg["api_key"],
          RateLimiter(8), logmod.Log(None, verbose=False))

# 我有哪些模型（cbcn 的 21 个）
asks = hub.request("GET", "/publisher/upstreams/codebuddy-cn/asks").get("asks") or []
models = {a["upstreamModelId"]: a["upstreamCatalogModelId"] for a in asks}
print("cbcn 模型数:", len(models))
print("模型名:", list(models)[:8], "...")

prov = hub.request("GET", "/publisher/providers?page=1&pageSize=3").get("rows") or []
pid = prov[0]["id"]
print("\n账号:", prov[0].get("displayName"), "| observedUsedPct:", prov[0].get("observedUsedPct"),
      "| observedWindow:", prov[0].get("observedWindow"))

wins = hub.request("GET", f"/publisher/providers/{pid}/usage-windows")
print(f"\nusage-windows 共 {len(wins)} 条，全部字段：")
for w in wins[:8]:
    print("  ", json.dumps(w, ensure_ascii=False)[:220])

kinds = [w.get("windowKind") for w in wins]
print("\n不同的 windowKind（共 %d 种）：" % len(set(kinds)))
for k in sorted(set(kinds)):
    print("   ", k, "  ← 是模型吗?", k in models or k in models.values())

# 全部账号的 usage-windows（1 次请求）
allw = hub.request("GET", "/publisher/providers/usage-windows")
print(f"\n/publisher/providers/usage-windows -> {len(allw)} 个账号")
one = next(iter(allw.values()))
print("单个账号的窗口数:", len(one))
print("窗口样例:", [w.get("windowKind") for w in one[:10]])
