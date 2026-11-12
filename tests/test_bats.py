# -*- coding: utf-8 -*-
"""防回归：Windows 启动脚本必须是纯 ASCII + CRLF + 无 BOM。

v2.0.0 的线上事故：
  · `run.bat` 存成了 UTF-8 with BOM -> 首行变成 "\\ufeff@echo off"，第一条命令就非法；
  · 三个 .bat 都在中文行之前 `chcp 65001` -> cmd 的文件读取指针按旧代码页算，
    后续行被拆成乱码命令（'控制台' 不是内部或外部命令），`cd /d "%~dp0"` 也没生效，
    于是 `python -m inferhub_pricer.webapp` 报 ModuleNotFoundError。
"""
from __future__ import annotations

import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BATS = ["run.bat", "run-web.bat", "run-web-demo.bat"]


class TestWindowsLaunchers(unittest.TestCase):
    def test_files_exist(self):
        for name in BATS:
            self.assertTrue((ROOT / name).is_file(), f"{name} 缺失")

    def test_ascii_only(self):
        for name in BATS:
            data = (ROOT / name).read_bytes()
            try:
                data.decode("ascii")
            except UnicodeDecodeError as e:
                self.fail(f"{name} 含非 ASCII 字节（cmd 在 cp936 下会解析成乱码命令）: {e}")

    def test_no_bom(self):
        for name in BATS:
            self.assertFalse((ROOT / name).read_bytes().startswith(b"\xef\xbb\xbf"),
                             f"{name} 带 UTF-8 BOM，首行 @echo off 会失效")

    def test_crlf_only(self):
        for name in BATS:
            data = (ROOT / name).read_bytes()
            self.assertNotIn(b"\n", data.replace(b"\r\n", b""), f"{name} 有裸 LF，需统一 CRLF")

    def test_no_codepage_switch(self):
        for name in BATS:
            text = (ROOT / name).read_text(encoding="ascii").lower()
            self.assertNotIn("chcp", text, f"{name} 里切代码页会让 cmd 解析指针错位")

    def test_cd_to_script_dir_before_python(self):
        for name in BATS:
            text = (ROOT / name).read_text(encoding="ascii")
            self.assertIn('cd /d "%~dp0"', text, f"{name} 必须先切到脚本所在目录")
            self.assertLess(text.index('cd /d "%~dp0"'), text.index("-m inferhub_pricer"),
                            f"{name} 必须在启动 Python 之前切目录")

    def test_python_found_before_use(self):
        for name in BATS:
            text = (ROOT / name).read_text(encoding="ascii")
            self.assertIn("where python", text, f"{name} 应先探测 python")
            self.assertIn("pause", text, f"{name} 出错时要 pause，否则窗口一闪而过")


if __name__ == "__main__":
    unittest.main()
