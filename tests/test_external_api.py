# -*- coding: utf-8 -*-
"""外部 API 设置（external_api.json）的规格测试：key 生成 / 鉴权 / 默认代理 / 校验。"""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from inferhub_pricer.external_api import ExternalApiStore, clean_proxy  # noqa: E402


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

    def test_demo_mode_never_writes_a_file(self):
        store = ExternalApiStore(self.path, persist=False)
        store.rotate_key()
        store.update(proxy="http://127.0.0.1:8080", proxy_fallback=True)
        self.assertFalse(self.path.exists())
        self.assertTrue(store.snapshot()["hasKey"])
        self.assertEqual(store.defaults()["proxy"], "http://127.0.0.1:8080")


if __name__ == "__main__":
    unittest.main()
