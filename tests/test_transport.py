# -*- coding: utf-8 -*-
"""传输层（urllib -> curl 回退）、日志、限速的测试。"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from inferhub_pricer import transport
from inferhub_pricer.api import Hub
from inferhub_pricer.log import Log


class TestFallback(unittest.TestCase):
    def test_falls_back_to_curl_on_tls_error(self):
        tls = (0, b"", {}, RuntimeError("SSL: CERTIFICATE_VERIFY_FAILED certificate verify failed"))
        ok = (200, b'{"ok":1}', {}, None)
        with mock.patch.object(transport, "_via_urllib", return_value=tls) as u, \
                mock.patch.object(transport, "_via_curl", return_value=ok) as c:
            self.assertEqual(transport.http_request("GET", "https://x/y")[0], 200)
            self.assertEqual(u.call_count, 1)
            self.assertEqual(c.call_count, 1)

    def test_no_fallback_for_non_tls_error(self):
        err = (0, b"", {}, RuntimeError("connection refused"))
        with mock.patch.object(transport, "_via_urllib", return_value=err), \
                mock.patch.object(transport, "_via_curl") as c:
            self.assertEqual(transport.http_request("GET", "https://x/y")[0], 0)
            c.assert_not_called()

    def test_pinned_urllib_does_not_fall_back(self):
        tls = (0, b"", {}, RuntimeError("ssl handshake failed"))
        with mock.patch.object(transport, "_via_urllib", return_value=tls), \
                mock.patch.object(transport, "_via_curl") as c:
            self.assertEqual(transport.http_request("GET", "https://x/y", transport="urllib")[0], 0)
            c.assert_not_called()

    def test_pinned_curl(self):
        ok = (200, b"{}", {}, None)
        with mock.patch.object(transport, "_via_urllib") as u, \
                mock.patch.object(transport, "_via_curl", return_value=ok):
            self.assertEqual(transport.http_request("GET", "https://x/y", transport="curl")[0], 200)
            u.assert_not_called()

    def test_is_tls_error(self):
        self.assertTrue(transport.is_tls_error(RuntimeError("SSL error")))
        self.assertTrue(transport.is_tls_error(RuntimeError("certificate verify failed")))
        self.assertFalse(transport.is_tls_error(RuntimeError("timeout")))
        self.assertFalse(transport.is_tls_error(None))

    def test_http_json(self):
        with mock.patch.object(transport, "http_request", return_value=(200, b'{"a":1}', {}, None)):
            self.assertEqual(transport.http_json("GET", "u"), {"a": 1})
        with mock.patch.object(transport, "http_request", return_value=(204, b"", {}, None)):
            self.assertIsNone(transport.http_json("GET", "u"))
        with mock.patch.object(transport, "http_request", return_value=(0, b"", {}, RuntimeError("x"))):
            with self.assertRaises(RuntimeError):
                transport.http_json("GET", "u")
        with mock.patch.object(transport, "http_request", return_value=(200, b"{oops", {}, None)):
            with self.assertRaises(json.JSONDecodeError):
                transport.http_json("GET", "u")

    def test_hub_uses_configured_transport(self):
        from inferhub_pricer import api as api_mod

        hub = Hub("https://inferhub.dev/api", "k", transport="curl", insecure_tls=True)
        with mock.patch.object(api_mod, "http_request",
                               return_value=(200, b'{"ok":1}', {}, None)) as r:
            self.assertEqual(hub.request("GET", "/me"), {"ok": 1})
            kw = r.call_args.kwargs
            self.assertEqual(kw["transport"], "curl")
            self.assertTrue(kw["insecure_tls"])
            self.assertEqual(r.call_args.args[0], "GET")
            self.assertTrue(r.call_args.args[1].endswith("/api/me"))


class TestLog(unittest.TestCase):
    def test_rotates_when_too_big(self):
        d = Path(tempfile.mkdtemp())
        p = d / "log.jsonl"
        p.write_text("x" * 100, encoding="utf-8")
        log = Log(str(p), verbose=False, max_bytes=10)
        log.info("hello")
        log.close()
        self.assertTrue((d / "log.jsonl.1").exists())
        lines = p.read_text(encoding="utf-8").splitlines()
        self.assertEqual(json.loads(lines[-1])["msg"], "hello")

    def test_sink_receives_records(self):
        got = []
        log = Log(None, verbose=False, sink=got.append)
        log.info("a")
        log.warn("b")
        log.decision({"action": "set"})
        self.assertEqual([r["level"] for r in got], ["info", "warn", "decision"])

    def test_broken_sink_is_ignored(self):
        def boom(_rec):
            raise RuntimeError("sink down")

        log = Log(None, verbose=False, sink=boom)
        log.info("still fine")      # 不抛


class TestRateLimiter(unittest.TestCase):
    def test_allows_burst_up_to_limit(self):
        lim = transport.RateLimiter(per_minute=3)
        for _ in range(3):
            lim.wait()
        self.assertEqual(len(lim.stamps), 3)

    def test_remaining_tells_how_many_left(self):
        """remaining() 让引擎能提前算"这一分钟还敢改几个价"，而不是硬撞限流。"""
        lim = transport.RateLimiter(per_minute=5)
        self.assertEqual(lim.remaining(), 5)
        lim.wait()
        lim.wait()
        self.assertEqual(lim.remaining(), 3)

    def test_remaining_expires_old_stamps(self):
        lim = transport.RateLimiter(per_minute=2)
        lim.wait()
        lim.wait()
        self.assertEqual(lim.remaining(), 0)
        lim.stamps = [t - 61.0 for t in lim.stamps]        # 假装过了一分钟
        self.assertEqual(lim.remaining(), 2)


if __name__ == "__main__":
    unittest.main(verbosity=2)
