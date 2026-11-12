# -*- coding: utf-8 -*-
"""查证：cbcn/deepseek-v4.1-flash 到底有没有账号能卖。

1) 175 个账号的 modelCount / enabledModelCount 分布（1 次请求）
2) 抽 3 个账号看它们的 per-model asks：v4.1-flash vs glm-5.3 有没有差别
"""
import collections
import json
import sys

sys.path.insert(0, ".")
import inferhub_pricer.log as logmod  # noqa: E402
from inferhub_pricer.api import Hub  # noqa: E402
from inferhub_pricer.transport import RateLimiter  # noqa: E402

cfg = json.load(open("config.json", encoding="utf-8"))
hub = Hub(cfg.get("base_url") or "https://inferhub.dev/api", cfg["api_key"],
          RateLimiter(8), logmod.Log(None, verbose=False))

page = hub.request("GET", "/publisher/providers?page=1&pageSize=200")
rows = page.get("rows") or []
print(f"账号总数 {page.get('total')}，本页 {len(rows)}")

cnt = collections.Counter((r.get("modelCount"), r.get("enabledModelCount")) for r in rows)
print("\n(modelCount, enabledModelCount) 分布：", dict(cnt))

drained = [r for r in rows if r.get("observedUsedPct") == 100]
nodrain = [r for r in rows if r.get("observedUsedPct") != 100]
print(f"observedUsedPct=100（抽干）: {len(drained)} 个 | 还有额度: {len(nodrain)} 个")
print("有额度账号的剩余百分比样例:", [r.get("observedUsedPct") for r in nodrain[:12]])
print("冷却中:", sum(1 for r in rows if r.get("cooldownUntil")),
      "| drainedUntil:", sum(1 for r in rows if r.get("drainedUntil")))

# 抽 2 个"还有额度"的账号 + 1 个抽干的，看 per-model 明细
sample = nodrain[:2] + drained[:1]
for pr in sample:
    print(f"\n=== {pr.get('displayName')}  已用 {pr.get('observedUsedPct')}%  "
          f"modelCount={pr.get('modelCount')} enabledModelCount={pr.get('enabledModelCount')}")
    try:
        asks = hub.request("GET", f"/publisher/providers/{pr['id']}/asks")
    except Exception as e:  # noqa: BLE001
        print("  读取失败:", e)
        continue
    for a in asks:
        if a.get("upstreamModelId") in ("deepseek-v4.1-flash", "glm-5.3", "deepseek-v4-flash"):
            print(f"   {a.get('upstreamModelId'):22s} status={a.get('modelStatus'):12s} "
                  f"enabled={a.get('enabled')} askIn={a.get('askInputPerMtok')} "
                  f"enabledPC={a.get('enabledProviderCount')} planBlk={a.get('planBlockedProviderCount')}")
