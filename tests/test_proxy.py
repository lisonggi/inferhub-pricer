# -*- coding: utf-8 -*-
"""SOCKS5 代理：解析 / 密码打码 / 连通性探测的前置校验。

真正建隧道要连外网，这里只钉住"不联网就能验证"的部分：
地址格式、密码绝不回传明文、没配代理时给出明确错误。
"""
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from inferhub_pricer.transport import mask_proxy, parse_proxy, probe_proxy  # noqa: E402


class TestParseProxy(unittest.TestCase):
    def test_socks5_with_auth(self):
        self.assertEqual(
            parse_proxy("socks5://user:p%40ss@10.0.0.1:1080"),
            ("10.0.0.1", 1080, "user", "p@ss"),
        )

    def test_socks5h_without_port_uses_1080(self):
        self.assertEqual(parse_proxy("socks5h://proxy.local"), ("proxy.local", 1080, "", ""))

    def test_empty_means_direct(self):
        self.assertIsNone(parse_proxy(""))
        self.assertIsNone(parse_proxy("   "))

    def test_rejects_other_schemes(self):
        with self.assertRaises(ValueError):
            parse_proxy("http://10.0.0.1:8080")
        with self.assertRaises(ValueError):
            parse_proxy("socks4://10.0.0.1:1080")

    def test_requires_host(self):
        with self.assertRaises(ValueError):
            parse_proxy("socks5://:1080")


class TestMaskProxy(unittest.TestCase):
    def test_hides_password_but_keeps_user_and_host(self):
        shown = mask_proxy("socks5://user:secret@10.0.0.1:1080")
        self.assertEqual(shown, "socks5://user:***@10.0.0.1:1080")
        self.assertNotIn("secret", shown)

    def test_no_auth_is_unchanged_shape(self):
        self.assertEqual(mask_proxy("socks5h://10.0.0.1:1080"), "socks5h://10.0.0.1:1080")

    def test_empty(self):
        self.assertEqual(mask_proxy(""), "")


class TestProbeGuard(unittest.TestCase):
    def test_probe_without_proxy_refuses(self):
        with self.assertRaises(RuntimeError):
            probe_proxy("", "inferhub.dev")

    def test_probe_rejects_bad_scheme_before_connecting(self):
        # parse_proxy 在 _socks5_open 里先跑，所以坏地址不会真的去连
        with self.assertRaises(ValueError):
            probe_proxy("http://10.0.0.1:8080", "inferhub.dev")


if __name__ == "__main__":
    unittest.main(verbosity=2)
