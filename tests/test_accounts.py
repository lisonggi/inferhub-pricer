# -*- coding: utf-8 -*-
"""多账号（多把 config 类型 key）的合并 / 分发。

这些用例钉的是「一个账号」的语义：
    · 行情（/market、目录卡）只读**主账号**一份 —— 用户明确要求不要重复获取；
    · 账号自己的数据（pool / asks / ledger / providers / analytics）各读一次再合并；
    · 一条决策、同时下发：写入只发给「开着这个模型」的账号。
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from inferhub_pricer import accounts as acc_mod
from inferhub_pricer import params
from inferhub_pricer.api import ApiError


class _Limiter:
    def __init__(self, used=0, remaining=90):
        self.per_minute = 90
        self._used = used
        self._remaining = remaining

    def used(self):
        return self._used

    def remaining(self):
        return max(0, self._remaining - self._used)

    def blocked_for(self):
        return 0.0


class StubHub:
    """一个假的平台账号：只实现 MultiHub 用到的那几个端点，并记录调用次数。"""

    read_workers = 4
    write_workers = 4

    def __init__(self, name, *, market=None, catalog=None, pool=None, asks=None,
                 providers=None, ledger=None, analytics=None, fail=None):
        self.name = name
        self.key = f"sk-test-{name}"
        self.calls = 0
        self.rate_limited = 0
        self.limiter = _Limiter()
        self._market = market or {}
        self._catalog = catalog or []
        self._pool = pool or {"upstreams": [], "balances": {}, "totals": {}}
        self._asks = asks or {}
        self._providers = providers or []
        self._ledger = ledger or []
        self._analytics = analytics or {"upstreams": [], "totals": {}, "daily": []}
        self.fail = set(fail or ())
        self.ask_writes = []
        self.toggles = []

    def _hit(self, what):
        self.calls += 1
        if what in self.fail:
            raise ApiError(500, "boom", f"{self.name}: {what}")

    def market(self):
        self._hit("market")
        return dict(self._market)

    def catalog(self):
        self._hit("catalog")
        return list(self._catalog)

    def pool(self):
        self._hit("pool")
        return dict(self._pool)

    def upstream_asks(self, slug):
        self._hit("asks")
        return dict(self._asks.get(slug) or {})

    def set_ask(self, slug, uuid, pct):
        self._hit("set_ask")
        self.ask_writes.append((slug, uuid, round(float(pct), 1)))
        return True

    def set_model_enabled(self, slug, uuid, enabled):
        self._hit("set_model_enabled")
        self.toggles.append((slug, uuid, bool(enabled)))
        return True

    def ledger(self, page=1, page_size=100):
        self._hit("ledger")
        start = (int(page) - 1) * int(page_size)
        rows = self._ledger[start:start + int(page_size)]
        return {"rows": [dict(r) for r in rows], "hasMore":
                len(self._ledger) > start + len(rows)}

    def providers(self, page=1, page_size=100):
        self._hit("providers")
        start = (int(page) - 1) * int(page_size)
        rows = self._providers[start:start + int(page_size)]
        return {"rows": [dict(r) for r in rows], "total": len(self._providers)}

    def providers_all(self):
        return self.providers(1, 100)["rows"]

    def usage_windows(self, ids, chunk=100):
        self._hit("usage_windows")
        return {str(i): [{"windowKind": "daily", "usedTokens": 1,
                          "limitTokens": 10}] for i in ids}

    def provider_asks(self, pid):
        self._hit("provider_asks")
        return []

    def update_provider(self, pid, **kw):
        self._hit("update_provider")
        return dict(kw, id=pid)

    def set_provider_model(self, pid, mid, enabled):
        self._hit("set_provider_model")
        return {"ok": True}

    def delete_provider(self, pid):
        self._hit("delete_provider")
        return {"deleted": 1, "ids": [pid]}

    def delete_providers(self, ids):
        self._hit("delete_providers")
        return {"deleted": len(list(ids)), "ids": list(ids)}

    def delete_invalid_providers(self, slug):
        self._hit("delete_invalid")
        return {"deleted": 2, "ids": ["a", "b"]}

    def add_providers(self, slug, keys, label_prefix="", acct=None):
        self._hit("add")
        return {"created": 1, "failed": 0, "acct": acct}

    def recheck_bulk(self, slug, target="recoverable", **kw):
        self._hit("recheck")
        return {"checked": 3, "recovered": 1, "more": False, "nextCursor": None}

    def recheck_provider(self, pid):
        return {"ok": True}

    def analytics(self, time_zone=None):
        self._hit("analytics")
        return self._analytics

    def me(self):
        self._hit("me")
        return {"id": self.name, "email": f"{self.name}@x"}

    def pricing_config(self):
        return {}

    def public_models(self, *a, **kw):
        return {}


def _pool(*ups, balances=None, totals=None):
    return {"upstreams": list(ups), "balances": dict(balances or {}),
            "totals": dict(totals or {}), "generatedAt": "t"}


def _ask(uuid, pct, enabled=True, *, on=None, total=None):
    return {"upstreamCatalogModelId": uuid, "upstreamModelId": f"m-{uuid}",
            "enabled": enabled, "pctOff": pct,
            "enabledProviderCount": on if on is not None else (1 if enabled else 0),
            "totalProviderCount": total if total is not None else 10,
            "activeProviderCount": 0, "officialInputPerMtok": "10.0",
            "askInputPerMtok": "5.0", "modelStatus": "ok"}


class TestAccountList(unittest.TestCase):
    def test_primary_first_then_extra_keys_and_dedup(self):
        cfg = {"api_key": "sk-aaaa1111", "api_keys": ["sk-bbbb2222", "sk-aaaa1111", ""]}
        keys = acc_mod.keys_of(cfg)
        self.assertEqual(keys, ["sk-aaaa1111", "sk-bbbb2222"])
        pairs = acc_mod.accounts(cfg)
        self.assertEqual([k for _, k in pairs], keys)
        self.assertEqual(len({i for i, _ in pairs}), 2, "账号 id 不能撞车")

    def test_id_is_stable_and_does_not_leak_the_key(self):
        key = "sk-airo-abcdefghijklmnop"
        one = acc_mod.account_id(key)
        self.assertEqual(one, acc_mod.account_id(key))
        self.assertNotIn("abcdefghij", one)
        self.assertTrue(one)

    def test_api_keys_alone_is_enough(self):
        self.assertEqual(acc_mod.keys_of({"api_key": "", "api_keys": ["k-1"]}), ["k-1"])


class TestMultiHubReads(unittest.TestCase):
    def setUp(self):
        self.a = StubHub(
            "a",
            market={"cc/m1": {"minAskIn": 1.0}},
            catalog=[{"slug": "cc", "prefix": "cc", "models": []}],
            pool=_pool({"upstreamSlug": "cc", "upstreamPrefix": "cc", "total": 10,
                        "routable": 6, "valid": 8, "drained": 2,
                        "avgRemainingPct": 40.0},
                       balances={"publisherEarningsUsdc": "1.50"},
                       totals={"providers": 10}),
            asks={"cc": {"upstreamSlug": "cc", "providerCount": 10,
                         "asks": [_ask("u1", 60.0, True), _ask("u2", 70.0, False)]}},
            providers=[{"id": "p-a", "upstreamSlug": "cc", "enabled": True}],
            ledger=[{"id": "100", "created_at": "2026-12-09 01:00:00+00",
                     "model": "cc/m1", "amount_usdc": "0.1", "reason": "usage"}],
        )
        self.b = StubHub(
            "b",
            market={"cc/m1": {"minAskIn": 9.9}},
            catalog=[{"slug": "ocg", "prefix": "ocg", "models": []}],
            pool=_pool({"upstreamSlug": "cc", "upstreamPrefix": "cc", "total": 5,
                        "routable": 3, "valid": 5, "drained": 0,
                        "avgRemainingPct": 100.0},
                       {"upstreamSlug": "ocg", "upstreamPrefix": "ocg", "total": 2,
                        "routable": 2, "valid": 2, "drained": 0,
                        "avgRemainingPct": 50.0},
                       balances={"publisherEarningsUsdc": "2.50"},
                       totals={"providers": 7}),
            asks={"cc": {"upstreamSlug": "cc", "providerCount": 5,
                         "asks": [_ask("u1", 60.0, True), _ask("u2", 65.0, True)]}},
            providers=[{"id": "p-b", "upstreamSlug": "cc", "enabled": True}],
            ledger=[{"id": "900", "created_at": "2026-12-09 01:00:05+00",
                     "model": "cc/m2", "amount_usdc": "0.2", "reason": "usage"}],
        )
        self.hub = acc_mod.MultiHub([self.a, self.b], ["A", "B"])

    def test_market_is_read_once(self):
        self.hub.market()
        self.assertEqual((self.a.calls, self.b.calls), (1, 0),
                         "行情是全市场同一份：只读主账号")

    def test_limiter_shim_has_everything_the_scheduler_calls(self):
        """`session.py` 用 `hub.limiter.blocked_for() / remaining()`；少一个整拍就失败。

        2026-12-09 线上：`_LimiterShim` 少了 `remaining`，多账号时实时定价每一拍都抛
        AttributeError，界面一行都没有。
        """
        lim = self.hub.limiter
        self.assertEqual(lim.per_minute, 180)          # 每个账号各自 90/分钟
        self.assertEqual(lim.used(), 0)
        self.assertEqual(lim.remaining(), 180)
        self.assertEqual(lim.blocked_for(), 0.0)
        self.a.limiter._used = 3
        self.assertEqual(lim.used(), 3)
        self.assertEqual(lim.remaining(), 177)

    def test_catalog_uses_primary_and_adds_upstreams_only_it_lacks(self):
        self.hub.pool()                      # 先知道每个账号有哪些 upstream
        cards = self.hub.catalog()
        self.assertEqual([c["slug"] for c in cards], ["cc", "ocg"])
        self.assertEqual(self.a.calls, 2)   # 账号池 + 目录
        self.assertEqual(self.b.calls, 2, "第二个账号只在缺 upstream 时读目录（池 + 目录）")

    def test_pool_sums_counts_and_balances(self):
        pool = self.hub.pool()
        up = {u["upstreamSlug"]: u for u in pool["upstreams"]}
        self.assertEqual(up["cc"]["total"], 15)
        self.assertEqual(up["cc"]["routable"], 9)          # 扣自己用的 k = 两个账号之和
        self.assertAlmostEqual(float(pool["balances"]["publisherEarningsUsdc"]), 4.0)
        self.assertEqual(pool["totals"]["providers"], 17)
        # 剩余额度是百分比：按账号数加权，不能相加
        self.assertAlmostEqual(up["cc"]["avgRemainingPct"], 60.0, places=1)

    def test_asks_are_merged_and_enabled_is_any_account(self):
        tab = self.hub.upstream_asks("cc")
        rows = {r["upstreamCatalogModelId"]: r for r in tab["asks"]}
        self.assertEqual(tab["providerCount"], 15)
        self.assertTrue(rows["u2"]["enabled"], "只要有一个账号开着，这个模型就是在售")
        self.assertEqual(rows["u2"]["enabledProviderCount"], 1)
        self.assertEqual(rows["u1"]["enabledProviderCount"], 2)

    def test_one_account_failing_does_not_lose_the_other(self):
        self.b.fail.add("asks")
        tab = self.hub.upstream_asks("cc")
        self.assertEqual(len(tab["asks"]), 2, "另一个账号的报价照常返回")

    def test_pool_snapshots_are_kept_per_account_for_the_breakdown(self):
        self.hub.pool()
        pools = self.hub.account_pools()
        self.assertEqual([p["id"] for p in pools], ["A", "B"])
        self.assertEqual(pools[0]["pool"]["upstreams"][0]["total"], 10)
        self.assertEqual(pools[1]["pool"]["upstreams"][0]["total"], 5)

    def test_ledger_is_merged_newest_first_without_duplicates(self):
        data = self.hub.ledger(page=1, page_size=100)
        ids = [r["id"] for r in data["rows"]]
        self.assertEqual(ids, ["900", "100"])
        self.assertEqual([r["_acct"] for r in data["rows"]], ["B", "A"])

    def test_providers_are_tagged_with_their_account(self):
        rows = self.hub.providers_all()
        self.assertEqual({r["id"]: r["_acct"] for r in rows}, {"p-a": "A", "p-b": "B"})

    def test_usage_windows_go_to_the_owning_account(self):
        self.hub.providers_all()
        out = self.hub.usage_windows(["p-b"])
        self.assertEqual(list(out), ["p-b"])
        self.assertEqual((self.a.calls, self.b.calls), (1, 2))

    def test_delete_routes_to_the_owning_account(self):
        self.hub.providers_all()
        self.hub.delete_provider("p-b")
        self.assertEqual(self.b.calls, 2)
        self.assertEqual(self.a.calls, 1)

    def test_analytics_sums_per_model(self):
        self.a._analytics = {"totals": {"usage": {"24h": 1.5}, "reqs": {"24h": 10}},
                            "upstreams": [{"slug": "cc", "prefix": "cc",
                                           "models": [{"key": "m1", "label": "M1",
                                                       "earnings": {"24h": 1.0},
                                                       "reqs": {"24h": 4}}]}],
                            "daily": [{"date": "2026-12-09", "usage": 1.0}]}
        self.b._analytics = {"totals": {"usage": {"24h": 2.5}, "reqs": {"24h": 20}},
                            "upstreams": [{"slug": "cc", "prefix": "cc",
                                           "models": [{"key": "m1", "label": "M1",
                                                       "earnings": {"24h": 2.0},
                                                       "reqs": {"24h": 6}}]}],
                            "daily": [{"date": "2026-12-09", "usage": 3.0}]}
        data = self.hub.analytics()
        self.assertEqual(data["totals"]["usage"]["24h"], 4.0)
        models = data["upstreams"][0]["models"]
        self.assertEqual(models[0]["earnings"]["24h"], 3.0)
        self.assertEqual(models[0]["reqs"]["24h"], 10)
        self.assertEqual(data["daily"][0]["usage"], 4.0)


class TestMultiHubWrites(unittest.TestCase):
    def setUp(self):
        self.a = StubHub("a")
        self.b = StubHub("b")
        self.hub = acc_mod.MultiHub([self.a, self.b], ["A", "B"])
        self.hub._on[("cc", "u1")] = [0, 1]
        self.hub._on[("cc", "u2")] = [1]          # 只有 B 开着

    def test_one_decision_is_written_to_every_account_that_has_the_model(self):
        self.hub.set_ask("cc", "u1", 61.0)
        self.assertEqual(self.a.ask_writes, [("cc", "u1", 61.0)])
        self.assertEqual(self.b.ask_writes, [("cc", "u1", 61.0)])

    def test_only_the_accounts_that_have_the_model(self):
        self.hub.set_ask("cc", "u2", 66.0)
        self.assertEqual(self.a.ask_writes, [])
        self.assertEqual(self.b.ask_writes, [("cc", "u2", 66.0)])

    def test_nothing_to_write_is_not_an_error(self):
        self.hub._on[("cc", "u3")] = []
        self.assertTrue(self.hub.set_ask("cc", "u3", 50.0))
        self.assertEqual((self.a.ask_writes, self.b.ask_writes), ([], []))

    def test_pause_and_resume_hit_every_account(self):
        self.hub.set_model_enabled("cc", "u2", False)
        self.assertEqual(len(self.a.toggles) + len(self.b.toggles), 2,
                         "停售要打到所有账号（别留下还在卖的）")

    def test_every_account_rejecting_the_write_is_an_error(self):
        self.a.fail.add("set_ask")
        self.b.fail.add("set_ask")
        with self.assertRaises(ApiError):
            self.hub.set_ask("cc", "u1", 61.0)

    def test_partial_success_still_counts_as_done(self):
        self.b.fail.add("set_ask")
        self.assertTrue(self.hub.set_ask("cc", "u1", 61.0))
        self.assertEqual(self.a.ask_writes, [("cc", "u1", 61.0)])


class TestMultiKeyConfig(unittest.TestCase):
    def test_example_config_matches_specs(self):
        self.assertIn("api_keys", params.defaults())
        self.assertEqual(params.defaults()["api_keys"], [])

    def test_masked_list_is_not_written_back(self):
        r = params.validate_patch({"api_keys": ["sk-****abcd", "sk-real-2"]})
        self.assertNotIn("api_keys", r.errors)
        self.assertEqual(r.applied["api_keys"], ["sk-real-2"])

    def test_multiline_string_is_split(self):
        r = params.validate_patch({"api_keys": "k-1\nk-2\n\nk-3"})
        self.assertEqual(r.applied["api_keys"], ["k-1", "k-2", "k-3"])

    def test_list_is_a_secret_in_the_schema(self):
        fields = {f["key"]: f for f in params.schema()["fields"]}
        self.assertTrue(fields["api_keys"]["secret"])


if __name__ == "__main__":
    unittest.main()
