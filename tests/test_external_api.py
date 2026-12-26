# -*- coding: utf-8 -*-
"""外部 API 设置（external_api.json）的规格测试：key 生成 / 鉴权 / 默认代理 / 校验。"""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from inferhub_pricer.external_api import (  # noqa: E402
    ExternalApiStore,
    clean_proxy,
    parse_proxy_list,
)
from inferhub_pricer.external_docs import docs_html, openapi_document  # noqa: E402


class TestExternalApiStore(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "external_api.json"

    def tearDown(self):
        self.tmp.cleanup()

    def test_no_key_means_nothing_is_authorized(self):
        store = ExternalApiStore(self.path)
        self.assertFalse(store.authorized(""))
        self.assertFalse(store.authorized("anything"))
        self.assertFalse(store.snapshot()["hasKey"])

    def test_rotate_key_and_persist(self):
        store = ExternalApiStore(self.path)
        snap = store.rotate_key()
        key = snap["api_key"]
        self.assertTrue(key.startswith("iha_"))
        self.assertTrue(store.authorized(key))
        self.assertFalse(store.authorized(key + "x"))
        self.assertFalse(store.authorized(""))
        back = ExternalApiStore(self.path)
        self.assertEqual(back.snapshot()["api_key"], key)
        self.assertTrue(back.authorized(key))
        new = store.rotate_key()["api_key"]
        self.assertNotEqual(new, key)
        self.assertFalse(store.authorized(key), "重新生成后旧 key 立刻失效")
        self.assertTrue(store.authorized(new))

    def test_default_proxy_and_fallback(self):
        store = ExternalApiStore(self.path)
        store.update(proxy="http://user:pass@127.0.0.1:8080", proxy_fallback=True)
        d = store.defaults()
        self.assertEqual(d["proxy"], "http://user:pass@127.0.0.1:8080")
        self.assertTrue(d["proxyFallback"])
        back = ExternalApiStore(self.path)
        self.assertEqual(back.defaults(), d)
        back.update(proxy="")
        self.assertEqual(back.defaults()["proxy"], "")
        self.assertTrue(back.defaults()["proxyFallback"], "不传的项不变")

    def test_proxy_validation(self):
        self.assertEqual(clean_proxy("  socks5://u:p@127.0.0.1:1080  "),
                         "socks5://u:p@127.0.0.1:1080")
        self.assertEqual(clean_proxy(None), "")
        for bad in ("socks5://a\nb", "http://x\ty", "a" * 1025):
            with self.assertRaises(ValueError):
                clean_proxy(bad)

    def test_proxy_pool_cycles_and_persists_cursor(self):
        store = ExternalApiStore(self.path)
        pool = [
            "http://u1:p1@127.0.0.1:8081",
            "http://u2:p2@127.0.0.1:8082",
            "socks5://u3:p3@127.0.0.1:1083",
        ]
        snap = store.update(proxies=pool, proxy_fallback=True)
        self.assertEqual(snap["proxies"], pool)
        self.assertEqual(snap["proxy"], pool[0])
        self.assertEqual(snap["proxyCount"], 3)
        self.assertEqual(store.take_proxies(2), pool[:2])
        self.assertEqual(store.take_proxies(2), [pool[2], pool[0]])
        self.assertEqual(store.snapshot()["proxyCursor"], 1)
        back = ExternalApiStore(self.path)
        self.assertEqual(back.snapshot()["proxyCursor"], 1)
        self.assertEqual(back.take_proxies(1), [pool[1]], "重启后接着上次游标继续")
        self.assertEqual(back.take_proxies(4), [pool[2], pool[0], pool[1], pool[2]])

    def test_proxy_pool_accepts_multiline_dedupes_and_clears(self):
        store = ExternalApiStore(self.path)
        snap = store.update(proxies="http://a:1\n\nhttp://b:2\nhttp://a:1\n")
        self.assertEqual(snap["proxies"], ["http://a:1", "http://b:2"])
        self.assertEqual(snap["proxyCursor"], 0)
        # 修改代理池会重置游标
        store.take_proxies(1)
        self.assertEqual(store.snapshot()["proxyCursor"], 1)
        snap = store.update(proxies=["http://c:3", "http://d:4"])
        self.assertEqual(snap["proxies"], ["http://c:3", "http://d:4"])
        self.assertEqual(snap["proxyCursor"], 0)
        snap = store.update(proxies=[])
        self.assertEqual(snap["proxies"], [])
        self.assertEqual(store.take_proxies(3), [])

    def test_legacy_single_proxy_file_is_migrated_to_pool(self):
        import json

        self.path.write_text(json.dumps({
            "api_key": "iha_old", "proxy": "socks5://u:p@127.0.0.1:1080",
            "proxy_fallback": True, "updated_at": 123,
        }), encoding="utf-8")
        store = ExternalApiStore(self.path)
        snap = store.snapshot()
        self.assertEqual(snap["proxies"], ["socks5://u:p@127.0.0.1:1080"])
        self.assertEqual(snap["proxy"], "socks5://u:p@127.0.0.1:1080")
        self.assertTrue(snap["proxyFallback"])
        self.assertEqual(store.take_proxies(2),
                         ["socks5://u:p@127.0.0.1:1080"] * 2)

    def test_parse_proxy_list(self):
        self.assertEqual(parse_proxy_list(None), [])
        self.assertEqual(parse_proxy_list("  http://a:1 \n\n socks5://b:2 "),
                         ["http://a:1", "socks5://b:2"])
        self.assertEqual(parse_proxy_list(["http://a:1", "http://a:1", ""]),
                         ["http://a:1"])
        with self.assertRaises(ValueError):
            parse_proxy_list(["http://a:1", "bad\nproxy"])

    def test_public_docs_and_openapi_cover_all_endpoints(self):
        html = docs_html()
        spec = openapi_document()
        self.assertEqual(spec["openapi"], "3.1.0")
        paths = (
            "/api/ext/status",
            "/api/ext/accounts",
            "/api/ext/pool",
            "/api/ext/accounts/add",
            "/api/ext/accounts/delete",
            "/api/ext/accounts/delete-invalid",
            "/api/ext/accounts/replace",
            "/api/ext/accounts/update",
            "/api/ext/accounts/proxy",
            "/api/ext/recheck",
        )
        for path in paths:
            self.assertIn(path, spec["paths"])
            self.assertIn(path, html)
        for path, item in spec["paths"].items():
            for method, op in item.items():
                if method in ("get", "post"):
                    self.assertTrue(op.get("operationId"), f"{method} {path} 缺 operationId")
        self.assertIn("X-API-Key", html)
        self.assertIn("Authorization", html)
        self.assertNotIn("{{VERSION}}", html)
        self.assertIn("ids", spec["components"]["schemas"]["AddResult"]["properties"])
        self.assertIn("ids", spec["components"]["schemas"]["ReplaceResult"]["properties"])

    def test_demo_mode_never_writes_a_file(self):
        store = ExternalApiStore(self.path, persist=False)
        store.rotate_key()
        store.update(proxy="http://127.0.0.1:8080", proxy_fallback=True)
        self.assertFalse(self.path.exists())
        self.assertTrue(store.snapshot()["hasKey"])
        self.assertEqual(store.defaults()["proxy"], "http://127.0.0.1:8080")


if __name__ == "__main__":
    unittest.main()
