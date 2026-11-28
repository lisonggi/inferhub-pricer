# -*- coding: utf-8 -*-
"""HTTP 传输层 + 限速。

企业网 / 安全软件常见 TLS 拦截：Python 内置 CA 链不认、或者握手直接被掐，
但系统自带的 curl 往往能通（用系统证书库 + 不同 TLS 指纹）。所以：

    transport="auto"（默认）= 先 urllib，遇到 TLS 层错误自动回退 curl
    transport="urllib" / "curl" = 只用其中一种
    insecure_tls=True 会关闭证书校验（仅在确认被拦截、且信任链路时使用）

只用标准库 + 系统 curl。
"""
from __future__ import annotations

import http.client
import json
import random
import shutil
import ssl
import subprocess
import threading
import time
import urllib.error
import urllib.request
from urllib.parse import urlsplit

HTTP_TIMEOUT = 30.0
CURL_BIN = shutil.which("curl") or shutil.which("curl.exe")

Result = tuple   # (status:int, body:bytes, headers:dict, error:Exception|None)


def is_tls_error(err) -> bool:
    if err is None:
        return False
    msg = str(err).lower()
    return any(k in msg for k in ("ssl", "handshake", "certificate", "tls"))


def _urllib_context(insecure: bool):
    if not insecure:
        return None
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    return ctx


def _via_urllib(method, url, headers, data, timeout, insecure) -> Result:
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=_urllib_context(insecure)) as r:
            return r.status, r.read(), dict(r.headers), None
    except urllib.error.HTTPError as e:
        try:
            body = e.read()
        except Exception:  # noqa: BLE001
            body = b""
        hdrs = dict(e.headers or {})
        code = e.code
        try:
            e.close()
        except Exception:  # noqa: BLE001
            pass
        return code, body, hdrs, None
    except Exception as e:  # noqa: BLE001  URLError / TimeoutError / ssl / reset …
        return 0, b"", {}, e


class _Sessions:
    """每个线程一条 HTTPS keep-alive 连接（http.client 不是线程安全的）。

    为什么要这一层：同一台机器到 inferhub.dev 实测

        每次新建 TLS 连接   0.30 ~ 0.35s      <- urllib 每次都是这样
        复用已有连接        0.19s

    一轮要读 4~6 次、写 N 次价，光握手就白扔 1.5~3 秒。更关键的是**并发**：
    8 条改价串行 1.54s，8 条并发（各自 keep-alive）0.22s —— 差 7 倍。

    线程本地连接 = 每个工作线程自己一条，不需要锁，也不会把两个请求挤在一条
    连接上（HTTP/1.1 一条连接同一时刻只能跑一个请求）。
    """

    def __init__(self) -> None:
        self._local = threading.local()

    def _box(self) -> dict:
        box = getattr(self._local, "conns", None)
        if box is None:
            box = self._local.conns = {}
        return box

    def get(self, host: str, port: int, insecure: bool, timeout: float):
        key = (host, int(port), bool(insecure))
        box = self._box()
        conn = box.get(key)
        if conn is None:
            conn = http.client.HTTPSConnection(
                host, int(port), timeout=timeout, context=_urllib_context(insecure))
            box[key] = conn
        else:
            conn.timeout = timeout
            if conn.sock is not None:
                try:
                    conn.sock.settimeout(timeout)
                except OSError:
                    pass
        return key, conn

    def drop(self, key) -> None:
        conn = self._box().pop(key, None)
        if conn is not None:
            try:
                conn.close()
            except Exception:  # noqa: BLE001
                pass

    def close(self) -> None:
        """关掉本线程手里的所有连接（切传输方式 / 退出时用）。"""
        for key in list(self._box()):
            self.drop(key)


SESSIONS = _Sessions()


def _via_session(method, url, headers, data, timeout, insecure) -> Result:
    """keep-alive 走一遍。失败时抛异常，由 http_request 决定要不要退回一次性请求。"""
    parts = urlsplit(url)
    if parts.scheme != "https" or not parts.hostname:
        raise RuntimeError("keep-alive 只支持 https")
    target = (parts.path or "/") + (("?" + parts.query) if parts.query else "")
    last = None
    for attempt in (0, 1):
        key, conn = SESSIONS.get(parts.hostname, parts.port or 443, insecure, timeout)
        try:
            conn.request(method, target, body=data, headers=headers)
            r = conn.getresponse()
            body = r.read()
            return r.status, body, dict(r.getheaders()), None
        except Exception as e:  # noqa: BLE001
            # 连接被服务端关了 / 空闲超时 / 半开：换一条新连接再试一次
            SESSIONS.drop(key)
            last = e
            if is_tls_error(e) or attempt:
                break
    raise last if last is not None else RuntimeError("keep-alive failed")


def _via_curl(method, url, headers, data, timeout, insecure) -> Result:
    if not CURL_BIN:
        return 0, b"", {}, RuntimeError("curl 不可用")
    cmd = [CURL_BIN, "-sS", "-X", method, "--max-time", str(max(1, int(timeout))),
           "-w", "\n%{http_code}", url]
    if insecure:
        cmd.insert(1, "-k")
    for k, v in (headers or {}).items():
        if k.lower() == "content-length":
            continue
        cmd += ["-H", f"{k}: {v}"]
    try:
        proc = subprocess.run(cmd, input=data or b"", capture_output=True, timeout=timeout + 10)
    except Exception as e:  # noqa: BLE001
        return 0, b"", {}, e
    out = proc.stdout or b""
    idx = out.rfind(b"\n")
    code, body = 0, out
    if idx >= 0:
        body = out[:idx]
        try:
            code = int(out[idx + 1:].strip())
        except ValueError:
            code = 0
    if code == 0 and proc.returncode != 0:
        detail = (proc.stderr or b"").decode("utf-8", "replace")[:300]
        return 0, b"", {}, RuntimeError(detail or f"curl exit {proc.returncode}")
    return code, body, {}, None


def http_request(method: str, url: str, headers=None, data=None, timeout: float = HTTP_TIMEOUT,
                 transport: str = "auto", insecure_tls: bool = False,
                 session: bool = False) -> Result:
    """返回 (status, body, headers, error)。status=0 表示传输层失败。

    session=True 时优先走 keep-alive 连接（Hub 用）；失败自动退回下面原有的
    urllib / curl 两条通道，行为与以前完全一致。
    """
    headers = dict(headers or {})
    transport = (transport or "auto").lower()
    first = None
    if session and transport in ("auto", "urllib"):
        try:
            return _via_session(method, url, headers, data, timeout, insecure_tls)
        except Exception:  # noqa: BLE001  复用失败 / TLS 被拦 -> 走一次性请求
            pass
    if transport in ("auto", "urllib"):
        first = _via_urllib(method, url, headers, data, timeout, insecure_tls)
        if first[0] or transport == "urllib" or not is_tls_error(first[3]):
            return first
    if transport in ("auto", "curl"):
        got = _via_curl(method, url, headers, data, timeout, insecure_tls)
        if got[0] or transport == "curl" or first is None:
            return got
    return first if first is not None else (0, b"", {}, RuntimeError("no transport"))


def sse_json(url: str, headers=None, idle_timeout: float = 180.0, insecure_tls: bool = False):
    """读服务端推送（text/event-stream），每凑满一帧就 yield 解析好的 JSON。

    为什么单独一条连接：行情推送（`/market/stream`）是一条长连接，平台每次发布
    新快照就推一帧（实测 30~60 秒一帧）。轮询只能"过期了才知道"，推送是"它一有
    我们就有"—— 面板的滞后从"最多 30 秒"变成"一次往返"。

    连接断了就正常 return（调用方重连）；`idle_timeout` 是空闲多久算死掉。
    """
    parts = urlsplit(url)
    if parts.scheme != "https" or not parts.hostname:
        raise RuntimeError("SSE 只支持 https")
    target = (parts.path or "/") + (("?" + parts.query) if parts.query else "")
    hdrs = {"Accept": "text/event-stream"}
    hdrs.update({k: v for k, v in (headers or {}).items() if k.lower() != "accept"})
    conn = http.client.HTTPSConnection(parts.hostname, parts.port or 443,
                                       timeout=max(5.0, float(idle_timeout)),
                                       context=_urllib_context(insecure_tls))
    try:
        conn.request("GET", target, headers=hdrs)
        r = conn.getresponse()
        if r.status != 200:
            detail = (r.read() or b"")[:300].decode("utf-8", "replace")
            raise RuntimeError(f"HTTP {r.status}: {detail}")
        buf = []
        while True:
            line = r.readline()
            if not line:
                return                       # 服务端关了这条流
            line = line.rstrip(b"\r\n")
            if not line:
                if buf:
                    raw = "\n".join(buf)
                    buf = []
                    try:
                        yield json.loads(raw)
                    except json.JSONDecodeError:
                        yield raw
                continue
            if line.startswith(b"data:"):
                buf.append(line[5:].lstrip().decode("utf-8", "replace"))
            # ":" 开头是心跳注释；event: / id: 这里用不上
    finally:
        try:
            conn.close()
        except Exception:  # noqa: BLE001
            pass


def http_json(method: str, url: str, headers=None, data=None, timeout: float = HTTP_TIMEOUT,
              transport: str = "auto", insecure_tls: bool = False, session: bool = False):
    status, body, _hdrs, err = http_request(method, url, headers=headers, data=data,
                                            timeout=timeout, transport=transport,
                                            insecure_tls=insecure_tls, session=session)
    if status == 0:
        raise err or RuntimeError("transport error")
    text = body.decode("utf-8", "replace") if body else ""
    if not text.strip():
        return None
    return json.loads(text)


class RateLimiter:
    """管理 API 的限流闸门。

    平台口径（/openapi.json）：**100 请求/分钟/账号**，和 MCP 共用一个桶，超了回
    429 + Retry-After。以前这里按 30/分钟（更早的文档）保守到 25，结果一轮里多改
    几个价就把自己卡在窗口里干等 —— 这才是"操作很慢"的主因之一。

    默认 90：给控制台的手动操作 / MCP 留一点余量，又不至于把 100 用满后被人抢先。

    并发注意：并行读 / 并行写会同时进来，所以计数与窗口都用锁保护；`wait(n)` 可以
    一次预留 n 个名额，避免 n 个线程各自等待、互相挤成串行。
    """

    def __init__(self, per_minute: int = 90):
        self.per_minute = max(1, int(per_minute))
        self.stamps: list = []
        self._lock = threading.Lock()

    def _prune(self, now: float) -> None:
        self.stamps = [t for t in self.stamps if now - t < 60.0]

    def remaining(self) -> int:
        """当前这一分钟窗口里还能打几次（只用于展示，不用来砍改价数量）。"""
        with self._lock:
            self._prune(time.monotonic())
            return max(0, self.per_minute - len(self.stamps))

    def wait(self, n: int = 1) -> None:
        """等到能一次拿到 n 个名额再放行（n 个并发请求一起等，不互相排队）。"""
        n = max(1, int(n))
        while True:
            with self._lock:
                now = time.monotonic()
                self._prune(now)
                if len(self.stamps) + n <= self.per_minute:
                    self.stamps.extend([now] * n)
                    return
                sleep = max(0.05, 60.0 - (now - self.stamps[0]) + random.uniform(0.05, 0.4))
            time.sleep(sleep)
