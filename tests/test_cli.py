# -*- coding: utf-8 -*-
"""命令行冒烟测试。"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PY = sys.executable


def run(args, cwd=ROOT, timeout=120):
    proc = subprocess.run([PY, *args], cwd=str(cwd), capture_output=True, timeout=timeout,
                          env={**os.environ, "PYTHONIOENCODING": "utf-8"})
    return proc.returncode, (proc.stdout or b"").decode("utf-8", "replace") + \
        (proc.stderr or b"").decode("utf-8", "replace")


class TestCli(unittest.TestCase):
    def test_selftest_passes(self):
        rc, out = run(["-m", "inferhub_pricer.cli", "--selftest"])
        self.assertEqual(rc, 0, out)
        self.assertIn("全部通过", out)
        self.assertNotIn("FAIL", out)

    def test_help(self):
        rc, out = run(["-m", "inferhub_pricer.cli", "--help"])
        self.assertEqual(rc, 0, out)
        for flag in ("--once", "--live", "--dump", "--selftest"):
            self.assertIn(flag, out)

    def test_missing_config_is_clear(self):
        with tempfile.TemporaryDirectory() as d:
            rc, out = run(["-m", "inferhub_pricer.cli", "--once", "--config", str(Path(d) / "nope.json")])
            self.assertNotEqual(rc, 0)
            self.assertIn("找不到配置文件", out)

    def test_missing_key_is_clear(self):
        with tempfile.TemporaryDirectory() as d:
            cfg = Path(d) / "config.json"
            cfg.write_text(json.dumps({"dry_run": True, "api_key": ""}), encoding="utf-8")
            rc, out = run(["-m", "inferhub_pricer.cli", "--once", "--config", str(cfg)])
            self.assertNotEqual(rc, 0)
            self.assertIn("缺少 API key", out)


if __name__ == "__main__":
    unittest.main(verbosity=2)
