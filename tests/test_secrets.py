# -*- coding: utf-8 -*-
"""仓库守卫：**公开仓库里不许出现凭据、个人邮箱、公网地址**。

这个仓库 2026-11-29 起是 public。凭据一旦进了 Git 历史就等于永久泄露
（GitHub 的 fork / 缓存 / 搜索引擎都会留一份），所以宁可让构建失败，也不要悄悄提交。

扫的是**工作区**（不是历史）：历史由 `git log -p` 人工复核，见 SECURITY.md。
规则只认能机械判定的东西，不做"看起来可疑"的猜测：

    1. `sk-…` 形态的真实 key（测试里的假 key 在 ALLOW_FAKE_KEYS 里白名单）
    2. 真实 key 的**掩码片段**（`sk-厂商-AB****cd` 这种：露头露尾也不能进仓库）
    3. 私钥头（`-----BEGIN … PRIVATE KEY-----`）
    4. **公网 IPv4**（回环 / 私有网段 / 0 / 组播 都放过；图标里的假数字不算 IP）
    5. 个人邮箱（GitHub noreply / 厂商公开邮箱 / example.com 放过）
    6. `password: 明文`（`${{ secrets.… }}` 不算）
    7. `Authorization: Bearer <长串>`

真正的 `config.json` / `state.json` / 日志**本来就不该在工作区里被扫到**（它们在
`.gitignore` 里），这里也按文件名跳过 —— 否则这条测试会去读真 key。
"""
from __future__ import annotations

import os
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

SKIP_DIRS = {".git", "node_modules", "dist", "build", "__pycache__", ".venv", "venv",
             ".pytest_cache", ".ruff_cache", "htmlcov", ".opencode-memory", "data",
             ".vite", ".idea", ".vscode"}
SKIP_NAMES = {"config.json", "state.json", "account_pool.json", "external_api.json",
              "package-lock.json", "pricer.tgz"}
SKIP_SUFFIX = (".log.jsonl", ".log.jsonl.1", ".bak", ".pyc", ".png", ".jpg", ".jpeg",
               ".gif", ".ico", ".woff", ".woff2", ".zip", ".gz", ".whl")
MAX_BYTES = 800_000

# 测试用的假 key（故意长得像真的，用来钉"掩码回写不算改"这类行为）
ALLOW_FAKE_KEYS = {
    "sk-airo-abcdefghijklmnop",
    "sk-airo-realkey-not-to-be-touched",
    "sk-airo-newkey-1234",
}

FULL_KEY = re.compile(r"\bsk-[A-Za-z][A-Za-z0-9_\-]*-[A-Za-z0-9_\-]{12,}\b")
MASKED_KEY = re.compile(r"\bsk-[A-Za-z][A-Za-z0-9_\-]*-[A-Za-z0-9]{2,}\*{2,}[A-Za-z0-9]{2,}\b")
PRIVATE_KEY = re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")
IPV4 = re.compile(r"\b(\d{1,3})\.(\d{1,3})\.(\d{1,3})\.(\d{1,3})\b")
EMAIL = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}")
PWD_ASSIGN = re.compile(r"(?i)\b(passw(or)?d|pwd)\b\s*[:=]\s*\S{6,}")
AUTH_HEADER = re.compile(r"(?i)\bauthorization\s*:\s*bearer\s+[A-Za-z0-9._\-]{20,}")

OK_EMAIL_DOMAINS = ("users.noreply.github.com", "inferhub.dev", "github.com",
                    "example.com", "example.org", "noreply.")

# 127/8、10/8、172.16/12、192.168/16、169.254/16、0、组播/保留 —— 这些是"本机/内网"
_LOOPBACK, _PRIVATE, _LINK = (127,), (10,), (169,)


def _is_public_ip(text: str) -> bool:
    a, b, c, d = (int(x) for x in text.split("."))
    if max(a, b, c, d) > 255:
        return False                    # 图标里的假数字，不是 IP
    if a in (0, 127, 10) or a >= 224:
        return False
    if a == 192 and b == 168:
        return False
    if a == 172 and 16 <= b <= 31:
        return False
    if a == 169 and b == 254:
        return False
    return True


def _files():
    for base, dirs, names in os.walk(ROOT):
        dirs[:] = [d for d in dirs if d not in SKIP_DIRS]
        for name in names:
            if name in SKIP_NAMES or name.endswith(SKIP_SUFFIX):
                continue
            path = Path(base) / name
            try:
                if path.stat().st_size > MAX_BYTES:
                    continue
            except OSError:
                continue
            yield path


def _text(path: Path):
    try:
        raw = path.read_bytes()
    except OSError:
        return None
    if b"\x00" in raw[:4096]:
        return None                     # 二进制（图片 / 压缩包）不扫
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return None


class TestNoSecretsInTheRepo(unittest.TestCase):
    def _scan(self, rule) -> list:
        """rule(line, path) -> 一句原因 或 None。返回所有命中（最多 20 条）。"""
        out = []
        for path in _files():
            text = _text(path)
            if not text:
                continue
            for i, line in enumerate(text.splitlines(), 1):
                why = rule(line)
                if why:
                    out.append(f"{path.relative_to(ROOT)}:{i}: {why}（{line.strip()[:90]}）")
                    if len(out) >= 20:
                        return out
        return out

    def test_no_api_key_of_any_kind(self):
        """真实 key / 掩码片段都不许进仓库（假 key 白名单除外）。"""
        def rule(line: str):
            for m in FULL_KEY.finditer(line):
                if m.group(0) not in ALLOW_FAKE_KEYS:
                    return f"疑似真实 API key {m.group(0)[:12]}…"
            for m in MASKED_KEY.finditer(line):
                return f"真实 key 的掩码片段 {m.group(0)[:14]}…"
            return None

        self.assertEqual(self._scan(rule), [])

    def test_no_private_keys_or_db_dumps(self):
        def rule(line: str):
            if PRIVATE_KEY.search(line):
                return "私钥头"
            return None

        self.assertEqual(self._scan(rule), [])

    def test_no_public_ip_literals(self):
        """服务器 IP 不进仓库（域名可以 —— 它本来就靠 DNS 能查到）。"""
        def rule(line: str):
            for m in IPV4.finditer(line):
                if _is_public_ip(m.group(0)):
                    return f"公网 IPv4 {m.group(0)}"
            return None

        self.assertEqual(self._scan(rule), [])

    def test_no_personal_email(self):
        def rule(line: str):
            for m in EMAIL.finditer(line):
                addr = m.group(0)
                if not addr.endswith(OK_EMAIL_DOMAINS):
                    return f"个人邮箱 {addr}"
            return None

        self.assertEqual(self._scan(rule), [])

    def test_no_plaintext_password_or_bearer(self):
        def rule(line: str):
            if "${{" in line or "secrets." in line:
                return None                  # GitHub Actions 的 secret 引用，不是明文
            if PWD_ASSIGN.search(line):
                return "password 明文赋值"
            if AUTH_HEADER.search(line):
                return "Authorization: Bearer 长串"
            return None

        self.assertEqual(self._scan(rule), [])

    def test_the_guard_itself_works(self):
        """守卫自己也要被钉一下：真的 key / 真 IP / 真邮箱都要能抓到。

        字符串故意用拼接写：把"长得像真 key"的东西整段写进这个文件，
        它自己就会被上面几条规则扫出来（这也是这套规则有效的证明）。
        """
        fake = "sk-" + "airo-" + "0123456789abcdefXYZ"
        self.assertIsNotNone(FULL_KEY.search(fake))
        self.assertTrue(_is_public_ip(".".join(["8"] * 4)))
        self.assertFalse(_is_public_ip("127.0.0.1"))
        self.assertFalse(_is_public_ip("192.168.1.10"))
        self.assertFalse(_is_public_ip("183.152.372.294"))     # 不是合法 IP
        masked = "sk-" + "test-" + "AB" + "*" * 4 + "cd"
        self.assertIsNotNone(MASKED_KEY.search(masked))
        self.assertIsNotNone(EMAIL.search("someone" + "@" + "gmail.com"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
