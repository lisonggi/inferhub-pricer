#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""演示数据（不需要真 API key 就能看界面 / 跑通整条链路）。

    python -m inferhub_pricer.webapp --demo

它实现和 ih.Hub 一样的接口（market / catalog / pool / upstream_asks / set_ask / me），
所以引擎完全不知道自己在跟假平台说话。改价会写进内存，下一轮读回来 —— 能真实看到收敛过程。
"""
from __future__ import annotations

import time
from typing import Dict, List, Optional

# comps_in 的元素可以是 float（1 个卖家）或 (价位, 卖家数)
DEMO_MODELS: List[dict] = [
    # 1) 最便宜档上有 300 家在卖 -> 货多 -> 压价抢单
    dict(slug="cbcn", upid="deepseek-v4-flash", official_in=0.22, official_out=0.88,
         my_pct=95.1, comps_in=[(0.01056, 300), (0.01078, 107), (0.0154, 71)],
         last_rate=0.0105, avg_in=0.012, providers=107),
    # 2) 最便宜档只有 2 家 -> 货少 -> 跟价，不白让
    dict(slug="cbcn", upid="glm-5.2", official_in=1.4, official_out=5.6,
         my_pct=96.0, comps_in=[(0.0546, 2), (0.06, 40)], last_rate=0.055, avg_in=0.08,
         providers=107),
    # 3) 我比最便宜档贵一点，货少 -> 直接跟价
    dict(slug="cbcn", upid="kimi-k3", official_in=3.0, official_out=15.0,
         my_pct=96.5, comps_in=[(0.081, 1), (0.102, 60)], last_rate=0.081, avg_in=0.12,
         providers=107),
    # 4) 我已经是最便宜 -> 抬价到"刚好还是最便宜"
    dict(slug="cc", upid="claude-opus-5", official_in=5.0, official_out=25.0,
         my_pct=98.0, comps_in=[(1.20, 5), (1.50, 3)], last_rate=9.19, avg_in=1.35,
         providers=4),
    # 5) 只有我一家在卖 -> 默认保持不动（平台的默认折扣是 100，不能拿来当目标）
    dict(slug="kiro", upid="kimi-k5", official_in=3.0, official_out=15.0,
         my_pct=90.0, comps_in=[], last_rate=3.70, avg_in=1.20, providers=2),
    # 6) 最便宜档离谱低（低于官方价 0.05%）-> 疑似恶意砸价，不跟 + 告警
    dict(slug="cx", upid="gpt-6-luna", official_in=10.0, official_out=40.0,
         my_pct=95.0, comps_in=[(0.0022, 1), (0.35, 30), (0.42, 12)],
         last_rate=0.0192, avg_in=0.30, providers=3),
    # 7) 压价会击穿自己的最高折扣 -> 停在阈值并标记 capped
    dict(slug="ag", upid="gemini-3-flash", official_in=0.6, official_out=2.4,
         my_pct=95.0, comps_in=[(0.01, 40), (0.011, 8)], last_rate=0.0031, avg_in=0.02,
         providers=6),
    # 8) 我还没上架 -> 只给建议，不动
    dict(slug="zai", upid="glm-5.3-flash", official_in=1.0, official_out=4.0,
         my_pct=None, comps_in=[(0.02, 9)], last_rate=0.0007, avg_in=0.002, providers=0),
]


def _units(comps) -> List[List[float]]:
    merged: Dict[float, int] = {}
    for item in comps or []:
        price, cnt = (float(item[0]), int(item[1])) if isinstance(item, (list, tuple)) else (float(item), 1)
        if price > 0:
            merged[round(price, 8)] = merged.get(round(price, 8), 0) + max(1, cnt)
    return [[price, cnt] for price, cnt in sorted(merged.items())]


class DemoHub:
    """和 ih.Hub 同接口的假平台。"""

    def __init__(self, log=None):
        self.log = log
        self.calls = 0
        self.demo = True
        self.writes: List[tuple] = []
        self._t0 = time.time()       # 演示用收益从此开始缓慢增长（收入速率仪表要有读数）
        self._pct: Dict[str, Optional[float]] = {m["upid"]: m["my_pct"] for m in DEMO_MODELS}
        # 假账号列表（账号管理演示用；绝不对真实账号做任何事）
        self._accounts = [
            {"id": f"demo-acc-{i}", "displayName": f"DEMO #{i + 1:02d}",
             "upstreamSlug": DEMO_MODELS[0]["slug"] if DEMO_MODELS else "demo",
             "enabled": True, "apiKeyCheckStatus": "ok",
             "observedUsedPct": 0 if i % 3 else 100,
             "drainedUntil": None if i % 3 else "2026-12-01 00:00:00+00",
             "enabledModelCount": len(DEMO_MODELS),
             "earningsLifetimeUsdc": "0.000000"}
            for i in range(6)
        ]

    # -- 读 --
    def market(self) -> dict:
        self.calls += 1
        out = {}
        for m in DEMO_MODELS:
            prices = [p for p, _ in _units(m["comps_in"])]
            mine = self._my_price(m)
            if mine:
                prices.append(mine)
            if not prices:
                continue
            out[f'{m["slug"]}/{m["upid"]}'] = {
                "slug": f'{m["slug"]}/{m["upid"]}', "family": m["slug"],
                "minAskIn": min(prices), "minAskOut": min(prices) * 4,
                "maxAskIn": max(prices), "maxAskOut": max(prices) * 4,
                "lastRate": m["last_rate"],
            }
        return out

    def catalog(self) -> list:
        self.calls += 1
        cards: Dict[str, dict] = {}
        for m in DEMO_MODELS:
            units = _units(m["comps_in"])
            mine = self._my_price(m)
            if mine:
                units = _units(units + [[mine, 1]])
            card = cards.setdefault(m["slug"], {
                "id": f"up-{m['slug']}", "slug": m["slug"], "prefix": m["slug"],
                "label": m["slug"].upper(), "status": "available", "models": [],
            })
            card["models"].append({
                "id": f'{m["slug"]}-{m["upid"]}',
                "upstreamModelId": m["upid"],
                "label": m["upid"],
                "officialIn": f'{m["official_in"]:.6f}',
                "officialOut": f'{m["official_out"]:.6f}',
                "pricePointsIn": units,
                "pricePointsOut": [[round(p * 4, 8), c] for p, c in units],
                "enabled": True, "modelDisabled": False,
            })
        return list(cards.values())

    def pool(self) -> dict:
        self.calls += 1
        slugs = {m["slug"]: m["providers"] for m in DEMO_MODELS}
        # 演示也要有余额：界面上的「钱包 / 收入」靠 `balances.publisherEarningsUsdc`。
        # 收益按秒缓慢增长（0.002/秒），这样「收入 $x/时」在 DEMO 里也是活的。
        earned = 12.0 + 0.002 * max(0.0, time.time() - self._t0)
        return {"balances": {"publisherEarningsUsdc": f"{earned:.6f}",
                             "publisher_earnings": f"{earned:.6f}"},
                "upstreams": [
            {"upstreamSlug": slug, "upstreamPrefix": slug, "upstreamLabel": slug.upper(),
             "total": n, "enabled": n, "valid": n, "routable": n, "avgRemainingPct": 70.0}
            for slug, n in slugs.items()
        ]}

    def upstream_asks(self, slug: str) -> dict:  # noqa: N802
        self.calls += 1
        rows = []
        for m in DEMO_MODELS:
            if m["slug"] != slug:
                continue
            mine = self._my_price(m)
            pct = self._pct.get(m["upid"])
            rows.append({
                "upstreamCatalogModelId": f'{slug}-{m["upid"]}',
                "upstreamModelId": m["upid"],
                "modelStatus": "ok", "modality": "text",
                "askInputPerMtok": None if mine is None else f"{mine:.6f}",
                "askOutputPerMtok": None if mine is None else f"{mine * 4:.6f}",
                "enabled": pct is not None,
                "enabledProviderCount": 1 if pct is not None else 0,
                "totalProviderCount": m["providers"],
                "officialInputPerMtok": f'{m["official_in"]:.6f}',
                "officialOutputPerMtok": f'{m["official_out"]:.6f}',
                "defaultDiscountPct": 100.0, "maxAskPct": 50.0,
                "maxAskIn": round(m["official_in"] * 0.5, 6),
                "maxAskOut": round(m["official_out"] * 0.5, 6),
                "pctOff": 50.0 if pct is None else pct,
                "avgPriceIn": m["avg_in"],
            })
        return {"upstreamSlug": slug, "providerCount": len(rows), "asks": rows}

    # -- 写 --
    def set_ask(self, slug: str, model_uuid: str, pct_off: float) -> bool:  # noqa: N802
        self.calls += 1
        self.writes.append((slug, model_uuid, round(float(pct_off), 1)))
        for m in DEMO_MODELS:
            if f'{m["slug"]}-{m["upid"]}' == model_uuid:
                self._pct[m["upid"]] = round(float(pct_off), 1)
        return True

    def me(self) -> dict:
        return {"id": "demo", "email": "demo@local", "status": "active",
                "roles": ["consumer", "publisher"],
                "balances": {"publisher_earnings": "0.000000"}}

    def ledger(self, page: int = 1, page_size: int = 100) -> dict:
        """假成交流水：让 DEMO 里也能看到"最近成交 / 成交速率 / 本机记录收入"。"""
        self.calls += 1
        if page > 1:
            return {"rows": [], "page": page, "pageSize": page_size, "hasMore": False}
        from datetime import datetime, timedelta, timezone
        now = datetime.now(timezone.utc)
        rows = []
        for i, m in enumerate(DEMO_MODELS):
            if i % 2:                       # 一半模型"最近有成交"，另一半没有
                continue
            for k in range(3):
                rows.append({
                    "id": f"{m['upid']}-{k}", "direction": "credit",
                    "amount_usdc": "0.0001", "reason": "usage",
                    "model": f"{m['slug']}/{m['upid']}", "prompt_tokens": 100,
                    "completion_tokens": 10, "cached_tokens": 0,
                    "created_at": (now - timedelta(seconds=20 * (k + 1)))
                    .isoformat().replace("+00:00", "+00"),
                })
        rows.sort(key=lambda r: r["created_at"], reverse=True)
        return {"rows": rows, "page": 1, "pageSize": page_size, "hasMore": False}

    def analytics(self, time_zone=None):  # noqa: ARG002
        """假的分析数据：演示模式（--demo）也能看到面板长什么样。

        形状与 `/publisher/analytics` 一致：upstreams[].models[] 带四个窗口的
        reqs / tokens / earnings，另加 30 天日收入。**合计与逐模型严格对得上**
        （真实数据也是这样：模型值是 upstream 值的精确分解）。
        """
        self.calls += 1
        from datetime import datetime, timedelta, timezone
        windows = ("24h", "7d", "30d", "all")
        scale = {"24h": 1, "7d": 6, "30d": 24, "all": 30}
        unit = 1.2                                  # 演示用的实际单价（$/Mtok）
        groups: Dict[str, List[dict]] = {}
        earn_sum = {w: 0.0 for w in windows}
        reqs_sum = {w: 0 for w in windows}
        for i, m in enumerate(DEMO_MODELS):
            base = 0 if i % 3 == 2 else 40 * (i + 1)
            tin, tout = base * 900, base * 120
            row = {"key": m["upid"], "label": m["upid"], "reqs": {},
                   "inputTokens": {}, "outputTokens": {},
                   "cachedTokens": {w: 0 for w in windows}, "earnings": {}}
            for w, n in scale.items():
                row["reqs"][w] = base * n
                row["inputTokens"][w] = tin * n
                row["outputTokens"][w] = tout * n
                row["earnings"][w] = round((tin + tout) * n * unit / 1e6, 6)
                earn_sum[w] += row["earnings"][w]
                reqs_sum[w] += row["reqs"][w]
            groups.setdefault(m["slug"], []).append(row)

        now = datetime.now(timezone.utc)
        weights = [1 + 0.6 * ((k * 7) % 11 - 5) / 5 for k in range(30)]
        total_w = sum(weights)
        daily = [{"d": (now - timedelta(days=29 - k)).strftime("%Y-%m-%d"),
                  "amt": round(earn_sum["30d"] * weights[k] / total_w, 6)}
                 for k in range(30)]
        return {
            "upstreams": [
                {"slug": slug, "prefix": slug, "label": slug.upper(), "models": rows,
                 "earnings": {w: round(sum(r["earnings"][w] for r in rows), 6)
                              for w in windows},
                 "reqs": {w: sum(r["reqs"][w] for r in rows) for w in windows}}
                for slug, rows in groups.items()
            ],
            "totals": {"usage": {w: round(earn_sum[w], 6) for w in windows},
                       "reqs": reqs_sum},
            "daily": daily,
        }

    def pricing_config(self) -> dict:
        return {"maxAskPctOfOfficial": 0.5, "platformFeePct": 20.0}

    # -- 账号管理（DEMO 用内存假数据，绝不碰真实账号）-------------------------
    def providers_all(self) -> list:
        self.calls += 1
        return [dict(self._accounts[i]) for i in range(len(self._accounts))]

    def usage_windows(self, ids, chunk: int = 100) -> dict:
        """DEMO 每个账号一个窗口（没有读数 = 界面显示「—」，不能当 0）。"""
        self.calls += 1
        wanted = {str(i) for i in (ids or ())}
        return {k: [{"windowKind": "demo", "usedTokens": None, "limitTokens": None,
                     "resetAt": None, "observedAt": None}]
                for k in wanted if k}

    def add_providers(self, slug: str, keys: str, label_prefix: str = "",
                      proxy: str = "", proxy_fallback: Optional[bool] = None,
                      probe_model: str = "",
                      monthly_spend_cap_usdc: Optional[float] = None) -> dict:
        self.calls += 1
        lines = [x for x in (keys or "").splitlines() if x.strip()]
        proxy = str(proxy or "").strip()
        results = []
        for line in lines:
            pid = f"demo-new-{len(self._accounts)}"
            key_hint = line[:6]
            inline = ""
            if "|" in line:
                line, inline = line.split("|", 1)
                inline = inline.strip()
                key_hint = line[:6]
            self._accounts.append({
                "id": pid,
                "displayName": f"{label_prefix or 'DEMO'} #{len(self._accounts)}",
                "upstreamSlug": slug, "enabled": True,
                "apiKeyCheckStatus": "ok", "observedUsedPct": 0,
                "enabledModelCount": len(DEMO_MODELS),
                "ownProxy": inline or proxy or None,
                "ownProxyAvailable": True,
                "ownProxyFallback": bool(proxy_fallback) if proxy_fallback is not None else False,
            })
            results.append({"index": len(results), "keyHint": key_hint, "ok": True,
                            "providerId": pid, "id": pid, "error": None})
        return {"created": len(lines), "failed": 0, "results": results}

    def set_provider_proxy(self, provider_id: str, proxy_url: str,
                           fallback: Optional[bool] = None) -> dict:
        self.calls += 1
        for a in self._accounts:
            if a["id"] == provider_id:
                a["ownProxy"] = str(proxy_url or "").strip() or None
                if fallback is not None:
                    a["ownProxyFallback"] = bool(fallback)
        return {"id": provider_id, "proxy": str(proxy_url or "").strip(),
                "fallback": bool(fallback)}

    def update_provider_proxy_fallback(self, provider_id: str, fallback: bool) -> dict:
        self.calls += 1
        for a in self._accounts:
            if a["id"] == provider_id:
                a["ownProxyFallback"] = bool(fallback)
        return {"id": provider_id, "fallback": bool(fallback)}

    def clear_provider_proxy(self, provider_id: str) -> dict:
        self.calls += 1
        for a in self._accounts:
            if a["id"] == provider_id:
                a["ownProxy"] = None
        return {"ok": True}

    def set_provider_proxies_bulk(self, provider_ids, proxy_urls,
                                  fallback: Optional[bool] = None) -> dict:
        self.calls += 1
        ids = [str(x) for x in (provider_ids or [])]
        urls = [str(x) for x in (proxy_urls or [])]
        results = []
        for pid, url in zip(ids, urls):
            for a in self._accounts:
                if a["id"] == pid:
                    a["ownProxy"] = url or None
                    if fallback is not None:
                        a["ownProxyFallback"] = bool(fallback)
            results.append({"id": pid, "ok": True, "proxy": url, "error": None})
        return {"results": results, "unchanged": ids[len(urls):]}

    def update_provider(self, provider_id: str, label=None, enabled=None) -> dict:
        self.calls += 1
        for a in self._accounts:
            if a["id"] == provider_id:
                if label is not None:
                    a["displayName"] = str(label)
                if enabled is not None:
                    a["enabled"] = bool(enabled)
        return {"ok": True}

    def set_provider_model(self, provider_id: str, model_id: str, enabled: bool) -> dict:
        self.calls += 1
        return {"ok": True}

    def delete_provider(self, provider_id: str) -> dict:
        self.calls += 1
        self._accounts = [a for a in self._accounts if a["id"] != provider_id]
        return {"ok": True}

    def delete_providers(self, provider_ids) -> dict:
        self.calls += 1
        ids = {str(x) for x in provider_ids or []}
        before = len(self._accounts)
        self._accounts = [a for a in self._accounts if a["id"] not in ids]
        return {"deleted": before - len(self._accounts)}

    def delete_invalid_providers(self, slug: str) -> dict:
        self.calls += 1
        before = len(self._accounts)
        self._accounts = [a for a in self._accounts
                          if not (a.get("upstreamSlug") == slug
                                  and a.get("apiKeyCheckStatus") != "ok")]
        return {"deleted": before - len(self._accounts)}

    def recheck_bulk(self, slug: str, target: str = "recoverable", limit: int = 100,
                     after_id=None) -> dict:
        self.calls += 1
        n = sum(1 for a in self._accounts if a.get("upstreamSlug") == slug)
        return {"checked": min(int(limit), n), "recovered": 0, "parked": 0,
                "invalidated": 0, "skipped": 0, "more": False, "nextCursor": None}

    # -- 内部 --
    def _my_price(self, m: dict) -> Optional[float]:
        pct = self._pct.get(m["upid"])
        if pct is None:
            return None
        return round(m["official_in"] * (1 - pct / 100.0), 8)
