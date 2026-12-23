# -*- coding: utf-8 -*-
"""传输层（urllib -> curl 回退）、日志、限速的测试。"""
from __future__ import annotations

import gzip
import json
import os
import sys
import tempfile
import time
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


class TestKeepAliveSession(unittest.TestCase):
    """keep-alive：同一线程复用一条连接，断了自动换一条（省掉每次 ~0.3s 握手）。"""

    def _sessions(self, conns):
        """假的会话池：按顺序把 conns 发出去，drop 后发下一条。"""

        class FakeSessions:
            def __init__(self):
                self.made = 0
                self.dropped = 0

            def get(self, host, port, insecure, timeout):
                if self.made >= len(conns):
                    raise AssertionError("连接池被用超了")
                return ("k",), conns[self.made]

            def drop(self, key):
                self.dropped += 1
                self.made += 1

        return FakeSessions()

    def _conn(self, seen, fail_first=False):
        class FakeConn:
            def __init__(self):
                self.sock = None
                self.n = 0

            def request(self, method, target, body=None, headers=None):
                self.n += 1
                if fail_first and self.n == 1:
                    raise ConnectionResetError("peer closed")
                seen.append((method, target))

            def getresponse(self):
                import unittest.mock as m
                return m.Mock(status=200, read=lambda: b'{"ok":1}',
                              getheaders=lambda: [("Content-Type", "application/json")])

            def close(self):
                pass

        return FakeConn()

    def test_reuses_the_same_connection(self):
        seen = []
        conn = self._conn(seen)
        fake = self._sessions([conn])
        with mock.patch.object(transport, "SESSIONS", fake):
            for _ in range(3):
                status, body, _h, err = transport._via_session(
                    "GET", "https://x.test/api/catalog?page=1", {}, None, 5.0, False)
                self.assertEqual(status, 200)
                self.assertIsNone(err)
        self.assertEqual(len(seen), 3, "三次请求应该复用同一条连接（只握手一次）")
        self.assertEqual(seen[0], ("GET", "/api/catalog?page=1"))
        self.assertEqual(fake.dropped, 0)

    def test_reconnects_once_when_the_server_drops_the_connection(self):
        seen = []
        fresh = self._conn(seen)
        dead = self._conn(seen, fail_first=True)
        fake = self._sessions([dead, fresh])
        with mock.patch.object(transport, "SESSIONS", fake):
            status, _body, _h, _err = transport._via_session(
                "PUT", "https://x.test/api/ask", b"{}", {}, 5.0, False)
        self.assertEqual(status, 200)
        self.assertEqual(fake.dropped, 1, "坏连接要被丢掉")
        self.assertEqual(seen, [("PUT", "/api/ask")], "换新连接后重试成功，只写一次")

    def test_tls_failure_falls_back_to_one_shot_request(self):
        """被 TLS 拦截时不能把整轮卡死：退回原来的 urllib 通道。"""

        class Boom:
            sock = None

            def request(self, *a, **kw):
                raise transport.ssl.SSLError("certificate verify failed")

            def close(self):
                pass

        fake = self._sessions([Boom()])
        ok = (200, b'{"a":1}', {}, None)
        with mock.patch.object(transport, "SESSIONS", fake), \
                mock.patch.object(transport, "_via_urllib", return_value=ok):
            self.assertEqual(
                transport.http_request("GET", "https://x.test/api/market", session=True)[0], 200)
        self.assertEqual(fake.dropped, 1)

    def test_session_is_opt_in(self):
        """默认不开 keep-alive：老的调用方（含测试）行为一字不变。"""
        ok = (200, b"{}", {}, None)
        with mock.patch.object(transport, "_via_session") as sess, \
                mock.patch.object(transport, "_via_urllib", return_value=ok):
            transport.http_request("GET", "https://x.test/api/market")
        sess.assert_not_called()


class TestGzip(unittest.TestCase):
    """响应体 gzip：行情要高频轮询，不压就只敢把节奏调粗。"""

    def test_plain_body_is_left_alone(self):
        self.assertEqual(transport._ungzip(b'{"a":1}', {}), b'{"a":1}')

    def test_gzip_body_is_decoded(self):
        body = gzip.compress(b'{"a":1}')
        self.assertEqual(transport._ungzip(body, {"Content-Encoding": "gzip"}), b'{"a":1}')

    def test_gzip_bytes_without_the_header_are_not_touched(self):
        body = gzip.compress(b'{"a":1}')
        self.assertEqual(transport._ungzip(body, {}), body)

    def test_broken_gzip_falls_back_to_raw(self):
        self.assertEqual(transport._ungzip(b"\x1f\x8bgarbage", {"content-encoding": "gzip"}),
                         b"\x1f\x8bgarbage")


class TestRateLimiter(unittest.TestCase):
    def test_wait_reserves_several_slots_at_once(self):
        """并发写要一次预留 n 个名额，不能让 n 个线程各自排队把自己挤成串行。"""
        lim = transport.RateLimiter(per_minute=5)
        lim.wait(3)
        self.assertEqual(lim.remaining(), 2)
        lim.wait(2)
        self.assertEqual(lim.remaining(), 0)

    def test_default_limit_matches_the_platform(self):
        """平台是 100/分钟；默认留一点余量，别再用早年的 25 把自己卡住。"""
        self.assertEqual(transport.RateLimiter().per_minute, 90)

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

    def test_a_429_lowers_the_cap_and_blocks_the_whole_pipe(self):
        """429 说明我们估的额度偏大：整条管道一起退避，上限 -10（最低 40）。

        2026-12-07 线上：只让撞上的线程 sleep，其它并发读继续撞门，整晚每分钟都
        有一批请求在睡 30~40 秒，撮合簿永远旧十几秒。
        """
        lim = transport.RateLimiter(per_minute=90)
        lim.penalize(20.0)
        self.assertEqual(lim.per_minute, 85)
        self.assertGreater(lim.blocked_for(), 0.0)
        self.assertLessEqual(lim.blocked_for(), 5.0)
        for _ in range(12):
            lim.penalize(1.0)
        self.assertEqual(lim.per_minute, 30, "最低只降到 30，不能把自己锁死")

    def test_cap_recovers_after_a_quiet_minute(self):
        lim = transport.RateLimiter(per_minute=60)
        lim.penalize(1.0)
        self.assertEqual(lim.per_minute, 55)
        lim._recover_at = time.monotonic() - 3600.0         # 假装过了很久没再 429（不能写 0：monotonic 可能很小）
        lim._block_until = 0.0
        self.assertEqual(lim.remaining(), 60, "没再 429 就慢慢恢复到你设的上限")


if __name__ == "__main__":
    unittest.main(verbosity=2)
