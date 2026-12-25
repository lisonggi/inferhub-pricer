# -*- coding: utf-8 -*-
"""测试用「假平台」。

FakeHub      —— 静态/可注入失败的 Hub 替身（不联网）
SimPlatform  —— 会响应改价的模拟市场，能真实复现"我改价 -> 平台生效 -> 下一轮读回来"的闭环，
                用来验证收敛性、不会来回震荡、永远不会越界。
"""
from __future__ import annotations

import copy
import sys
from pathlib import Path
from typing import Dict, List, Optional

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import inferhub_pricer as ih


def ask_of(official: float, pct: float) -> float:
    return round(official * (1 - pct / 100.0), 6)


def units(comps) -> List[List[float]]:
    """comps 元素可以是 float 或 (价位, 卖家数)。"""
    merged: Dict[float, int] = {}
    for item in comps or []:
        if isinstance(item, (list, tuple)):
            price, cnt = float(item[0]), int(item[1])
        else:
            price, cnt = float(item), 1
        if price > 0:
            merged[round(price, 8)] = merged.get(round(price, 8), 0) + max(1, cnt)
    return [[price, cnt] for price, cnt in sorted(merged.items())]


def price_of_unit(item) -> float:
    return float(item[0]) if isinstance(item, (list, tuple)) else float(item)


class FakeHub:
    """Hub 替身：读取返回内存数据，写入记到 writes。source 不为空时每次都从 source 取快照。"""

    def __init__(self, market=None, cards=None, pool=None, asks=None, source=None,
                 ledger=None, accounts=None, provider_asks=None, analytics=None):
        self.calls = 0
        self.market_data = market if market is not None else {}
        self.analytics_data = analytics if analytics is not None else {}
        self.cards_data = cards if cards is not None else []
        self.pool_data = pool if pool is not None else {"upstreams": []}
        self.asks_data = asks if asks is not None else {}
        self.source = source
        self.writes: List[tuple] = []
        self.toggles: List[tuple] = []                  # 停售/恢复（slug, uuid, enabled）
        self.enable_attempts = 0                       # set_model_enabled 被调用几次（含失败）
        self.ledger_rows = ledger or []                # 成交流水行（{"model", "created_at"}）
        self.accounts_data = accounts or []            # 兼容旧测试
        self.provider_asks_data = provider_asks or {}   # 兼容旧测试
        self.windows_data: Dict[str, list] = {}         # 额度窗口（providerId -> 窗口列表）
        self.fail_market: Optional[Exception] = None
        self.fail_catalog: Optional[Exception] = None
        self.fail_pool: Optional[Exception] = None
        self.fail_asks: Optional[Exception] = None
        self.fail_model_enabled: Optional[Exception] = None
        self.add_calls: List[dict] = []                 # 每次 add_providers 的参数（多代理拆批测试用）

    def _snap(self) -> dict:
        return self.source.snapshot() if self.source else {
            "market": self.market_data, "cards": self.cards_data,
            "pool": self.pool_data, "asks": self.asks_data,
        }

    def market(self):
        self.calls += 1
        if self.fail_market:
            raise self.fail_market
        return copy.deepcopy(self._snap()["market"])

    def catalog(self):
        self.calls += 1
        if self.fail_catalog:
            raise self.fail_catalog
        return copy.deepcopy(self._snap()["cards"])

    def pool(self):
        self.calls += 1
        if self.fail_pool:
            raise self.fail_pool
        return copy.deepcopy(self._snap()["pool"])

    def upstream_asks(self, slug):  # noqa: N802
        self.calls += 1
        if self.fail_asks:
            raise self.fail_asks
        data = self._snap()["asks"]
        return copy.deepcopy(data.get(slug, {"upstreamSlug": slug, "providerCount": 0, "asks": []}))

    def set_ask(self, slug, model_uuid, pct_off):  # noqa: N802
        self.calls += 1
        self.writes.append((slug, model_uuid, round(float(pct_off), 1)))
        return True

    def set_model_enabled(self, slug, model_uuid, enabled):  # noqa: N802
        """停售 / 恢复（PATCH upstreams/{slug}/models/{uuid}/enabled）。"""
        self.calls += 1
        self.enable_attempts += 1
        if self.fail_model_enabled is not None:
            raise self.fail_model_enabled
        self.toggles.append((slug, model_uuid, bool(enabled)))
        return True

    def providers(self, page=1, page_size=100):
        """我的账号列表（兼容旧测试，新版不用）。"""
        self.calls += 1
        start = max(0, (int(page) - 1) * int(page_size))
        rows = copy.deepcopy(self.accounts_data[start:start + int(page_size)])
        return {"rows": rows, "total": len(self.accounts_data), "pageSize": int(page_size)}

    def provider_asks(self, provider_id):  # noqa: N802
        """单个账号 × 全部模型（兼容旧测试，新版不用）。"""
        self.calls += 1
        return copy.deepcopy(self.provider_asks_data.get(provider_id) or [])

    def ledger(self, page=1, page_size=100):
        self.calls += 1
        size = int(page_size)
        size = int(page_size)
        start = max(0, (int(page) - 1) * size)
        rows = self.ledger_rows[start:start + size]
        return {"rows": copy.deepcopy(rows), "page": int(page), "pageSize": size,
                "hasMore": len(self.ledger_rows) > start + len(rows)}

    def analytics(self, time_zone=None):  # noqa: ARG002
        """我的分析数据（/publisher/analytics）。测试里直接喂一份 payload。"""
        self.calls += 1
        return copy.deepcopy(self.analytics_data)

    # -- 账号管理（测试用：真的在内存里增删改）--------------------------------
    def providers_all(self):
        self.calls += 1
        return copy.deepcopy(self.accounts_data)

    def usage_windows(self, ids, chunk=100):
        """额度窗口（providerId -> 窗口列表）。默认空 = 退回账号行的单窗口读数。"""
        self.calls += 1
        wanted = {str(i) for i in (ids or ())}
        return {k: copy.deepcopy(v) for k, v in self.windows_data.items() if k in wanted}

    def add_providers(self, slug, keys, label_prefix="", proxy="",
                      proxy_fallback=None, probe_model="",
                      monthly_spend_cap_usdc=None):
        self.calls += 1
        proxy = str(proxy or "").strip()
        self.add_args = {"slug": slug, "keys": keys, "label_prefix": label_prefix,
                         "proxy": proxy, "proxy_fallback": proxy_fallback,
                         "probe_model": probe_model,
                         "monthly_spend_cap_usdc": monthly_spend_cap_usdc}
        self.add_calls.append(dict(self.add_args))
        lines = [x for x in (keys or "").splitlines() if x.strip()]
        results = []
        for line in lines:
            pid = f"acc-{len(self.accounts_data)}"
            inline = ""
            if "|" in line:
                line, inline = line.split("|", 1)
                inline = inline.strip()
            self.accounts_data.append({
                "id": pid, "displayName": label_prefix or "acc",
                "upstreamSlug": slug, "enabled": True, "apiKeyCheckStatus": "ok",
                "observedUsedPct": 0, "enabledModelCount": 1,
                "ownProxy": inline or proxy or None, "ownProxyAvailable": True,
                "ownProxyFallback": (bool(proxy_fallback)
                                     if proxy_fallback is not None else False)})
            results.append({"index": len(results), "keyHint": line[:6], "ok": True,
                            "providerId": pid, "error": None})
        self.added = len(lines)
        return {"created": len(lines), "failed": 0, "results": results}

    def set_provider_proxy(self, provider_id, proxy_url, fallback=None):
        self.calls += 1
        self.proxy_set = (provider_id, proxy_url, fallback)
        for a in self.accounts_data:
            if a.get("id") == provider_id:
                a["ownProxy"] = str(proxy_url or "").strip() or None
                if fallback is not None:
                    a["ownProxyFallback"] = bool(fallback)
        return {"id": provider_id, "proxy": str(proxy_url or "").strip(),
                "fallback": bool(fallback)}

    def update_provider_proxy_fallback(self, provider_id, fallback):
        self.calls += 1
        self.proxy_fallback_set = (provider_id, bool(fallback))
        for a in self.accounts_data:
            if a.get("id") == provider_id:
                a["ownProxyFallback"] = bool(fallback)
        return {"id": provider_id, "fallback": bool(fallback)}

    def clear_provider_proxy(self, provider_id):
        self.calls += 1
        self.proxy_cleared = provider_id
        for a in self.accounts_data:
            if a.get("id") == provider_id:
                a["ownProxy"] = None
        return {"ok": True}

    def set_provider_proxies_bulk(self, provider_ids, proxy_urls, fallback=None):
        self.calls += 1
        self.proxy_bulk = ([str(x) for x in (provider_ids or [])],
                           [str(x) for x in (proxy_urls or [])], fallback)
        ids = [str(x) for x in (provider_ids or [])]
        urls = [str(x) for x in (proxy_urls or [])]
        results = []
        for pid, url in zip(ids, urls):
            for a in self.accounts_data:
                if a.get("id") == pid:
                    a["ownProxy"] = url or None
                    if fallback is not None:
                        a["ownProxyFallback"] = bool(fallback)
            results.append({"id": pid, "ok": True, "proxy": url, "error": None})
        return {"results": results, "unchanged": ids[len(urls):]}

    def update_provider(self, provider_id, label=None, enabled=None):
        self.calls += 1
        for a in self.accounts_data:
            if a["id"] == provider_id:
                if label is not None:
                    a["displayName"] = label
                if enabled is not None:
                    a["enabled"] = bool(enabled)
        self.updated = (provider_id, label, enabled)
        return {"ok": True}

    def set_provider_model(self, provider_id, model_id, enabled):
        self.calls += 1
        self.model_toggle = (provider_id, model_id, bool(enabled))
        return {"ok": True}

    def delete_provider(self, provider_id):
        self.calls += 1
        self.accounts_data = [a for a in self.accounts_data if a["id"] != provider_id]
        return {"ok": True}

    def delete_providers(self, provider_ids):
        self.calls += 1
        ids = {str(x) for x in provider_ids or []}
        before = len(self.accounts_data)
        self.accounts_data = [a for a in self.accounts_data if a["id"] not in ids]
        return {"deleted": before - len(self.accounts_data)}

    def delete_invalid_providers(self, slug):
        self.calls += 1
        before = len(self.accounts_data)
        self.accounts_data = [a for a in self.accounts_data
                              if not (a.get("upstreamSlug") == slug
                                      and a.get("apiKeyCheckStatus") != "ok")]
        return {"deleted": before - len(self.accounts_data)}

    def recheck_bulk(self, slug, target="recoverable", limit=100, after_id=None):
        """模拟平台的重新检查：分页 + 一批最多 limit 个。"""
        self.calls += 1
        self.recheck_calls = getattr(self, "recheck_calls", 0) + 1
        self.recheck_args = (slug, target, limit, after_id)
        n = len([a for a in self.accounts_data if a.get("upstreamSlug") == slug])
        return {"checked": min(int(limit), n), "recovered": 0, "parked": 0,
                "invalidated": 0, "skipped": 0, "more": False, "nextCursor": None}

    def me(self):
        return {"id": "u1", "email": "test@local", "roles": ["publisher"]}


class SimPlatform:
    """会响应改价的模拟市场。

    models: [{slug, upid, official_in, official_out, my_pct, comps_in:[price | (price,count)], last_rate}]
    react:   可选回调 (round_no, sim) -> None，模拟竞争对手的应对
    """

    def __init__(self, models: List[dict], react=None, providers: int = 3):
        self.models = copy.deepcopy(models)
        self.react = react
        self.round = 0
        self.providers = providers
        self.write_log: List[tuple] = []

    # ---------- 当前状态 ----------
    def my_ask(self, m: dict):
        return None if m["my_pct"] is None else ask_of(m["official_in"], m["my_pct"])

    def snapshot(self) -> dict:
        market, asks = {}, {}
        by_slug: Dict[str, dict] = {}
        for m in self.models:
            slug, upid = m["slug"], m["upid"]
            mine = self.my_ask(m)
            rows = units(m["comps_in"])
            if mine:
                # 平台把**我的每个在售账号**都算一个卖家（挂单价是 upstream 级的，
                # 一次写入作用于全部账号）—— 所以簿里我这一档有 providers 家。
                rows = units(rows + [[mine, self.providers]])
            prices = [p for p, _ in rows]
            uid = f"{slug}-{upid}"
            card = by_slug.setdefault(slug, {
                "id": f"up-{slug}", "slug": slug, "prefix": slug, "label": slug.upper(),
                "status": "available", "dev": False, "models": [],
            })
            card["models"].append({
                "id": uid, "upstreamModelId": upid, "label": upid,
                "officialIn": f'{m["official_in"]:.6f}', "officialOut": f'{m["official_out"]:.6f}',
                "pricePointsIn": rows,
                "pricePointsOut": [[round(p * 5, 8), c] for p, c in rows],
                "enabled": True, "modelDisabled": False,
            })
            if prices:
                key = f"{slug}/{upid}"
                market[key] = {"slug": key, "family": slug,
                               "minAskIn": prices[0], "minAskOut": prices[0] * 5,
                               "maxAskIn": prices[-1], "maxAskOut": prices[-1] * 5,
                               "lastRate": m.get("last_rate")}
            asks.setdefault(slug, {"upstreamSlug": slug, "providerCount": self.providers,
                                   "asks": []})["asks"].append({
                "upstreamCatalogModelId": uid, "upstreamModelId": upid,
                "modelStatus": "ok", "modality": "text",
                "askInputPerMtok": None if mine is None else f"{mine:.6f}",
                "askOutputPerMtok": None if mine is None else f"{mine * 5:.6f}",
                "enabled": m["my_pct"] is not None,
                "enabledProviderCount": self.providers if m["my_pct"] is not None else 0,
                "totalProviderCount": self.providers,
                "officialInputPerMtok": f'{m["official_in"]:.6f}',
                "officialOutputPerMtok": f'{m["official_out"]:.6f}',
                "defaultDiscountPct": 100.0, "maxAskPct": 50.0,
                "maxAskIn": round(m["official_in"] * 0.5, 6),
                "maxAskOut": round(m["official_out"] * 0.5, 6),
                "pctOff": m["my_pct"] if m["my_pct"] is not None else 50.0,
                "avgPriceIn": None,
            })
        pool = {"upstreams": [
            {"upstreamSlug": s, "upstreamLabel": s.upper(), "upstreamPrefix": s,
             "total": self.providers, "enabled": self.providers, "routable": self.providers,
             "avgRemainingPct": 70.0, "withQuota": self.providers}
            for s in by_slug
        ]}
        return {"market": market, "cards": list(by_slug.values()), "pool": pool, "asks": asks}

    # ---------- hub ----------
    def hub(self) -> FakeHub:
        plat = self

        class _Bound(FakeHub):
            def __init__(self):
                super().__init__(source=plat)

            def set_ask(self, slug, model_uuid, pct_off):  # noqa: N802
                self.calls += 1
                self.writes.append((slug, model_uuid, round(float(pct_off), 1)))
                for m in plat.models:
                    if f'{m["slug"]}-{m["upid"]}' == model_uuid:
                        m["my_pct"] = round(float(pct_off), 1)
                        plat.write_log.append((plat.round, f'{m["slug"]}/{m["upid"]}', m["my_pct"]))
                return True

        return _Bound()

    def step(self, cfg: dict, state: dict, live: bool = True):
        """跑一轮（默认真实下发），然后让竞争对手反应一次。"""
        self.round += 1
        hub = self.hub()
        engine = ih.Engine(hub, cfg, state, ih.Log(None, verbose=False))
        report = engine.run(live=live)
        if self.react:
            self.react(self.round, self)
        return report, hub
