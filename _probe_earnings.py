# -*- coding: utf-8 -*-
"""找「我这个模型到底有没有卖出去 / 有没有请求」的接口。"""
import json
import sys

sys.path.insert(0, ".")
import inferhub_pricer.log as logmod  # noqa: E402
from inferhub_pricer.api import Hub  # noqa: E402
from inferhub_pricer.transport import RateLimiter  # noqa: E402

cfg = json.load(open("config.json", encoding="utf-8"))
hub = Hub(cfg.get("base_url") or "https://inferhub.dev/api", cfg["api_key"],
          RateLimiter(6), logmod.Log(None, verbose=False))


def show(label, path):
    print(f"\n=== {label} ({path})")
    try:
        data = hub.request("GET", path)
    except Exception as e:  # noqa: BLE001
        print("  失败:", type(e).__name__, str(e)[:200])
        return None
    txt = json.dumps(data, ensure_ascii=False)
    print("  长度:", len(txt))
    if isinstance(data, dict):
        print("  顶层键:", list(data)[:20])
        for k, v in list(data.items())[:6]:
            if isinstance(v, (list, dict)):
                s = json.dumps(v, ensure_ascii=False)
                print(f"   {k}: {type(v).__name__}[{len(v)}] {s[:400]}")
            else:
                print(f"   {k}: {v}")
    elif isinstance(data, list):
        print(f"  list[{len(data)}] 第一条:", json.dumps(data[0], ensure_ascii=False)[:500] if data else "-")
    return data


show("我的收益总览", "/publisher/earnings")
show("收益流水", "/publisher/earnings/ledger?limit=3")
show("我的账号池", "/publisher/pool")
