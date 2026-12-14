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

import gzip
import http.client
import json
import random
import shutil
import socket
import ssl
import subprocess
import threading
import time
import urllib.error
import urllib.request
from urllib.parse import unquote, urlsplit

HTTP_TIMEOUT = 30.0
CURL_BIN = shutil.which("curl") or shutil.which("curl.exe")

Result = tuple   # (status:int, body:bytes, headers:dict, error:Exception|None)


def is_tls_error(err) -> bool:
    if err is None:
        return False
    msg = str(err).lower()
    return any(k in msg for k in ("ssl", "handshake", "certificate", "tls"))


def _ungzip(body: bytes, headers) -> bytes:
    """响应体是 gzip 就解开。

    为什么值得：/catalog 原始 252KB、/v1/models 164KB，JSON 压完只剩几十分之一。
    行情要"细粒度高频率轮询"，流量是唯一的约束 —— 不开 gzip 就只能把轮询调粗。
    """
    if not body or len(body) < 2 or body[:2] != b"\x1f\x8b":
        return body
    enc = ""
    for k, v in (headers or {}).items():
        if str(k).lower() == "content-encoding":
            enc = str(v).lower()
    if "gzip" not in enc:
        return body
    try:
        return gzip.decompress(body)
    except Exception:  # noqa: BLE001  坏数据就按原样返回，别让解压把整轮弄挂
        return body


def _urllib_context(insecure: bool):
    if not insecure:
        return None
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    return ctx


def parse_proxy(proxy: str):
    """socks5://user:pass@host:port -> (host, port, user, password)；空 = 不用代理。"""
    text = str(proxy or "").strip()
    if not text:
        return None
    parts = urlsplit(text)
    if parts.scheme.lower() not in ("socks5", "socks5h"):
        raise ValueError("代理地址必须是 socks5:// 或 socks5h://")
    if not parts.hostname:
        raise ValueError("代理地址缺少 host")
    return (parts.hostname, int(parts.port or 1080),
            unquote(parts.username or ""), unquote(parts.password or ""))


def _recv_exact(sock: socket.socket, n: int) -> bytes:
    out = b""
    while len(out) < n:
        chunk = sock.recv(n - len(out))
        if not chunk:
            raise RuntimeError("SOCKS 代理提前断开")
        out += chunk
    return out


def _socks5_open(proxy: str, target_host: str, target_port: int,
                 timeout: float) -> socket.socket:
    """通过 SOCKS5 代理建立到 target 的 TCP 隧道（域名交给代理解析，= socks5h）。"""
    cfg = parse_proxy(proxy)
    if cfg is None:
        raise RuntimeError("没有代理地址")
    phost, pport, user, password = cfg
    sock = socket.create_connection((phost, pport), timeout=timeout)
    try:
        # 握手：支持无认证 + 用户名/密码
        methods = b"\x00\x02" if user else b"\x00"
        sock.sendall(bytes([5, len(methods)]) + methods)
        head = _recv_exact(sock, 2)
        if head[0] != 5:
            raise RuntimeError("不是 SOCKS5 代理")
        method = head[1]
        if method == 0xFF:
            raise RuntimeError("SOCKS5 代理不接受任何认证方式")
        if method == 0x02:
            if not user:
                raise RuntimeError("SOCKS5 代理要求用户名密码")
            ub, pb = user.encode("utf-8"), password.encode("utf-8")
            sock.sendall(bytes([1, len(ub)]) + ub + bytes([len(pb)]) + pb)
            auth = _recv_exact(sock, 2)
            if auth[1] != 0:
                raise RuntimeError("SOCKS5 用户名/密码认证失败")
        elif method != 0x00:
            raise RuntimeError(f"SOCKS5 认证方式不支持: {method}")
        # CONNECT（ATYP=3 域名）
        host_b = target_host.encode("idna")
        sock.sendall(bytes([5, 1, 0, 3, len(host_b)]) + host_b
                     + int(target_port).to_bytes(2, "big"))
        rep = _recv_exact(sock, 4)
        if rep[1] != 0:
            raise RuntimeError(f"SOCKS5 CONNECT 失败（code={rep[1]}）")
        atyp = rep[3]
        if atyp == 1:
            _recv_exact(sock, 4)
        elif atyp == 3:
            _recv_exact(sock, _recv_exact(sock, 1)[0])
        elif atyp == 4:
            _recv_exact(sock, 16)
        _recv_exact(sock, 2)                     # 绑定端口
        return sock
    except Exception:
        try:
            sock.close()
        except Exception:                        # noqa: BLE001
            pass
        raise


def mask_proxy(proxy: str) -> str:
    """把密码打码后再给界面 / 日志看（绝不回传明文）。"""
    text = str(proxy or "").strip()
    try:
        p = urlsplit(text)
    except Exception:  # noqa: BLE001
        return text
    if not p.hostname:
        return text
    hostport = p.hostname + (f":{p.port}" if p.port else "")
    user = unquote(p.username or "")
    auth = f"{user}:***@" if user else ""
    return f"{p.scheme}://{auth}{hostport}"


def probe_proxy(proxy: str, host: str, port: int = 443, timeout: float = 10.0) -> dict:
    """测一下 SOCKS5：连代理 -> CONNECT 目标域名 -> TLS 握手。

    只做连通性探测，不发业务请求（不占平台的 100 次/分钟额度）。
    失败时抛异常，错误信息直接给界面看（"SOCKS5 用户名/密码认证失败" 之类）。
    """
    if not str(proxy or "").strip():
        raise RuntimeError("没有配置代理（留空 = 直连）")
    started = time.time()
    sock = _socks5_open(proxy, host, int(port), timeout)
    try:
        ctx = ssl.create_default_context()
        sock = ctx.wrap_socket(sock, server_hostname=host)
        return {"ok": True, "host": host, "port": int(port),
                "ms": int((time.time() - started) * 1000)}
    finally:
        try:
            sock.close()
        except Exception:  # noqa: BLE001
            pass


class _SocksHTTPSConnection(http.client.HTTPSConnection):
    """走 SOCKS5 的 HTTPS keep-alive 连接（标准库没有，自己接一层）。"""

    def __init__(self, host: str, port: int, proxy: str, timeout: float, context):
        super().__init__(host, port, timeout=timeout, context=context)
        self._proxy = proxy

    def connect(self) -> None:                    # noqa: D401 - 标准库钩子
        sock = _socks5_open(self._proxy, self.host, self.port, self.timeout)
        try:
            self.sock = self._context.wrap_socket(sock, server_hostname=self.host)
        except Exception:
            try:
                sock.close()
            except Exception:                     # noqa: BLE001
                pass
            raise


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

    def get(self, host: str, port: int, insecure: bool, timeout: float, proxy: str = ""):
        key = (host, int(port), bool(insecure), str(proxy or ""))
        box = self._box()
        conn = box.get(key)
        if conn is None:
            context = _urllib_context(insecure)
            if proxy:
                conn = _SocksHTTPSConnection(host, int(port), proxy, timeout, context)
            else:
                conn = http.client.HTTPSConnection(
                    host, int(port), timeout=timeout, context=context)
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


def _via_session(method, url, headers, data, timeout, insecure,
                 proxy: str = "") -> Result:
    """keep-alive 走一遍。失败时抛异常，由 http_request 决定要不要退回一次性请求。"""
    parts = urlsplit(url)
    if parts.scheme != "https" or not parts.hostname:
        raise RuntimeError("keep-alive 只支持 https")
    target = (parts.path or "/") + (("?" + parts.query) if parts.query else "")
    last = None
    for attempt in (0, 1):
        if proxy:
            key, conn = SESSIONS.get(parts.hostname, parts.port or 443, insecure,
                                     timeout, proxy)
        else:                                # 保持老调用方式（测试 / 第三方可能替换 SESSIONS）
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


def _via_curl(method, url, headers, data, timeout, insecure,
              proxy: str = "") -> Result:
    if not CURL_BIN:
        return 0, b"", {}, RuntimeError("curl 不可用")
    cmd = [CURL_BIN, "-sS", "-X", method, "--max-time", str(max(1, int(timeout))),
           "-w", "\n%{http_code}", url]
    if insecure:
        cmd.insert(1, "-k")
    if proxy:
        cmd[1:1] = ["--proxy", str(proxy)]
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
                 session: bool = False, proxy: str = "") -> Result:
    """返回 (status, body, headers, error)。status=0 表示传输层失败。

    session=True 时优先走 keep-alive 连接（Hub 用）；失败自动退回下面原有的
    urllib / curl 两条通道。`proxy` 非空时走 SOCKS5（socks5://user:pass@host:port），
    此时**不会**退回 urllib（直连会绕过代理），只走 keep-alive 或 curl。
    """
    headers = dict(headers or {})
    transport = (transport or "auto").lower()
    proxy = str(proxy or "").strip()
    def done(res: Result) -> Result:
        return res[0], _ungzip(res[1], res[2]), res[2], res[3]

    first = None
    if session and transport in ("auto", "urllib"):
        try:
            return done(_via_session(method, url, headers, data, timeout, insecure_tls, proxy))
        except Exception:  # noqa: BLE001  复用失败 / TLS 被拦 / 代理失败 -> 走一次性请求
            pass
    if proxy:
        # 有代理时**绝不**用 urllib 直连（那会绕过代理）。
        got = _via_curl(method, url, headers, data, timeout, insecure_tls, proxy)
        return done(got)
    if transport in ("auto", "urllib"):
        first = _via_urllib(method, url, headers, data, timeout, insecure_tls)
        if first[0] or transport == "urllib" or not is_tls_error(first[3]):
            return done(first)
    if transport in ("auto", "curl"):
        got = _via_curl(method, url, headers, data, timeout, insecure_tls)
        if got[0] or transport == "curl" or first is None:
            return done(got)
    return done(first) if first is not None else (0, b"", {}, RuntimeError("no transport"))


def http_json(method: str, url: str, headers=None, data=None, timeout: float = HTTP_TIMEOUT,
              transport: str = "auto", insecure_tls: bool = False, session: bool = False,
              proxy: str = ""):
    status, body, _hdrs, err = http_request(method, url, headers=headers, data=data,
                                            timeout=timeout, transport=transport,
                                            insecure_tls=insecure_tls, session=session,
                                            proxy=proxy)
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
        self.configured = self.per_minute        # 你设的上限（429 之后临时降，恢复时回到它）
        self.stamps: list = []
        self._lock = threading.Lock()
        self._block_until = 0.0
        self._recover_at = 0.0

    def _prune(self, now: float) -> None:
        self.stamps = [t for t in self.stamps if now - t < 60.0]

    def penalize(self, seconds: float) -> None:
        """平台回了 429：整条管道一起退避，并且**把上限临时降下来**。

        以前只有撞上的那个线程 `sleep(Retry-After)`，其余并发读照旧往外发 ——
        结果是每一分钟都有一批请求在睡 30~40 秒，撮合簿/在售数永远旧十几秒。
        429 说明"我们估的可用额度仍然偏大"（平台的窗口/突发计数和我们的不一样），
        所以不只是睡，还把上限 -5（最低 30），之后每分钟恢复 1。
        退避本身最多 5 秒：平台的桶是**按账号**共享的（同一把 key 的别的工具也在用），
        睡满 Retry-After（20~40 秒）会把我们自己的撮合簿饿到旧 40 秒 —— 比再撞一次更糟。
        """
        now = time.monotonic()
        with self._lock:
            self._block_until = max(self._block_until,
                                    now + max(0.5, min(5.0, float(seconds))))
            self.per_minute = max(30, self.per_minute - 5)
            self._recover_at = now + 60.0

    def _recover(self, now: float) -> None:
        if self.per_minute >= self.configured or now < self._recover_at:
            return
        steps = int((now - self._recover_at) // 60.0) + 1
        self.per_minute = min(self.configured, self.per_minute + steps)
        self._recover_at = now + 60.0

    def blocked_for(self) -> float:
        """还在 429 退避里就返回剩余秒数（调用方据此**跳过这一拍**，别把整拍卡住）。"""
        with self._lock:
            return max(0.0, self._block_until - time.monotonic())

    def remaining(self) -> int:
        """当前这一分钟窗口里还能打几次（只用于展示 / 跳过非关键读，不用来砍改价数量）。"""
        with self._lock:
            now = time.monotonic()
            self._prune(now)
            self._recover(now)
            return max(0, self.per_minute - len(self.stamps))

    def used(self) -> int:
        """这一分钟已经打了几次（排查"实时性变慢"用）。"""
        with self._lock:
            self._prune(time.monotonic())
            return len(self.stamps)

    def wait(self, n: int = 1) -> None:
        """等到能一次拿到 n 个名额再放行（n 个并发请求一起等，不互相排队）。"""
        n = max(1, int(n))
        while True:
            with self._lock:
                now = time.monotonic()
                blocked = self._block_until - now
                if blocked > 0:
                    sleep = min(blocked, 2.0)
                else:
                    self._prune(now)
                    self._recover(now)
                    if len(self.stamps) + n <= self.per_minute:
                        self.stamps.extend([now] * n)
                        return
                    sleep = max(0.05, 60.0 - (now - self.stamps[0]) + random.uniform(0.05, 0.4))
            time.sleep(sleep)
