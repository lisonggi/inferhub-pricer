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


class TestSse(unittest.TestCase):
    """SSE（`/market/stream`）：按空行分帧，多行 data 拼起来。"""

    def _patch(self, lines, status=200):
        class FakeResp:
            def __init__(self):
                self.status = status
                self._lines = list(lines)

            def readline(self):
                return self._lines.pop(0) if self._lines else b""

            def read(self):
                return b'{"error":"boom"}'

            def getheaders(self):
                return []

        class FakeConn:
            def request(self, *a, **kw):
                pass

            def getresponse(self):
                return FakeResp()

            def close(self):
                pass

        return mock.patch.object(transport.http.client, "HTTPSConnection",
                                 return_value=FakeConn())

    def test_parses_frames_and_skips_heartbeats(self):
        lines = [b'data: {"a": 1}\n', b"\n",
                 b": keep-alive\n", b"\n",
                 b"data: {\"b\":\n", b"data: 2}\n", b"\n",
                 b""]
        with self._patch(lines):
            got = list(transport.sse_json("https://x.test/api/market/stream"))
        self.assertEqual(got, [{"a": 1}, {"b": 2}])

    def test_non_200_raises_so_the_caller_can_fall_back(self):
        with self._patch([b""], status=403):
            with self.assertRaises(RuntimeError) as ctx:
                list(transport.sse_json("https://x.test/api/market/stream"))
        self.assertIn("403", str(ctx.exception))

    def test_sends_the_event_stream_accept_header(self):
        seen = {}

        class FakeResp:
            status = 200

            def readline(self):
                return b""

            def read(self):
                return b""

        class FakeConn:
            def request(self, method, target, headers=None, body=None):
                seen.update(method=method, target=target, headers=headers or {})

            def getresponse(self):
                return FakeResp()

            def close(self):
                pass

        with mock.patch.object(transport.http.client, "HTTPSConnection",
                               return_value=FakeConn()):
            list(transport.sse_json("https://x.test/api/market/stream?x=1",
                                    headers={"Authorization": "Bearer k"}))
        self.assertEqual(seen["method"], "GET")
        self.assertEqual(seen["target"], "/api/market/stream?x=1")
        self.assertEqual(seen["headers"].get("Accept"), "text/event-stream")
        self.assertEqual(seen["headers"].get("Authorization"), "Bearer k")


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


if __name__ == "__main__":
    unittest.main(verbosity=2)
