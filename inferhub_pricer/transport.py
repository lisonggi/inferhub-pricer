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

import json
import random
import shutil
import ssl
import subprocess
import time
import urllib.error
import urllib.request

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
                 transport: str = "auto", insecure_tls: bool = False) -> Result:
    """返回 (status, body, headers, error)。status=0 表示传输层失败。"""
    headers = dict(headers or {})
    transport = (transport or "auto").lower()
    first = None
    if transport in ("auto", "urllib"):
        first = _via_urllib(method, url, headers, data, timeout, insecure_tls)
        if first[0] or transport == "urllib" or not is_tls_error(first[3]):
            return first
    if transport in ("auto", "curl"):
        got = _via_curl(method, url, headers, data, timeout, insecure_tls)
        if got[0] or transport == "curl" or first is None:
            return got
    return first if first is not None else (0, b"", {}, RuntimeError("no transport"))


def http_json(method: str, url: str, headers=None, data=None, timeout: float = HTTP_TIMEOUT,
              transport: str = "auto", insecure_tls: bool = False):
    status, body, _hdrs, err = http_request(method, url, headers=headers, data=data,
                                            timeout=timeout, transport=transport,
                                            insecure_tls=insecure_tls)
    if status == 0:
        raise err or RuntimeError("transport error")
    text = body.decode("utf-8", "replace") if body else ""
    if not text.strip():
        return None
    return json.loads(text)


class RateLimiter:
    """管理 API 是 30 请求/分钟/账号（和 MCP 共享一个桶），默认按 25 保守跑。"""

    def __init__(self, per_minute: int = 25):
        self.per_minute = max(1, int(per_minute))
        self.stamps: list = []

    def _prune(self, now: float) -> None:
        self.stamps = [t for t in self.stamps if now - t < 60.0]

    def remaining(self) -> int:
        """当前这一分钟窗口里还能打几次（可以拿它来决定本轮敢改几个价）。"""
        self._prune(time.monotonic())
        return max(0, self.per_minute - len(self.stamps))

    def wait(self) -> None:
        while True:
            now = time.monotonic()
            self._prune(now)
            if len(self.stamps) < self.per_minute:
                self.stamps.append(now)
                return
            time.sleep(max(0.05, 60.0 - (now - self.stamps[0]) + random.uniform(0.05, 0.4)))
