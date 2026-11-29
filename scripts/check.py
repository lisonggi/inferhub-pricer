#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""一条命令跑完本地所有检查（CI 那三步的本地镜像）。

    python scripts/check.py            # 语法检查 + 单元测试 + 决策自检
    python scripts/check.py --web      # 再加上前端构建（改了 web/ 时用）
    python scripts/check.py --verbose  # 实时打印每个子进程的输出

为什么要有这个脚本：`.github/workflows/ci.yml` 里跑的是同样三件事，但它分散在几个
step 里，本地容易漏一步（"我测试过了"其实只跑了 unittest）。这里把顺序固定下来，
失败就立刻停下并打印那段输出 —— 提交前跑通它，CI 基本不会再红。

零第三方依赖，Windows / macOS / Linux 都能跑。退出码：0 = 全绿，1 = 有失败。
"""
from __future__ import annotations

import argparse
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PY = sys.executable or "python"
RAN = re.compile(r"^Ran (\d+) tests?", re.M)


def _utf8_stdout() -> None:
    """Windows 的 cp936 控制台会把中文输出变成问号 / 抛 UnicodeEncodeError。"""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure:
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except (OSError, ValueError):
                pass


def run(command: str, cwd: Path = ROOT, verbose: bool = False,
        timeout: float = 1800) -> tuple[bool, str, float]:
    """跑一条命令。返回 (成功?, 输出, 耗时秒)。"""
    started = time.perf_counter()
    if verbose:
        print(f"  $ {command}")
    proc = subprocess.run(                              # noqa: S602 - 命令是本文件写死的
        command,
        cwd=str(cwd),
        shell=True,
        stdout=None if verbose else subprocess.PIPE,
        stderr=None if verbose else subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )
    output = "" if verbose else (proc.stdout or "")
    return proc.returncode == 0, output, time.perf_counter() - started


def tail(output: str, lines: int = 40) -> str:
    rows = [ln for ln in (output or "").splitlines() if ln.strip()]
    return "\n".join(rows[-lines:])


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="跑完这个仓库的本地检查")
    parser.add_argument("--web", action="store_true", help="顺带构建前端（npm run build）")
    parser.add_argument("--verbose", "-v", action="store_true", help="实时打印子进程输出")
    args = parser.parse_args(argv)
    _utf8_stdout()

    if sys.version_info < (3, 10):
        print(f"需要 Python 3.10+，当前是 {sys.version.split()[0]}")
        return 1

    steps: list[tuple[str, str, Path]] = [
        ("语法检查", f'"{PY}" -m compileall -q inferhub_pricer tests scripts', ROOT),
        ("单元测试", f'"{PY}" -m unittest discover -s tests -t .', ROOT),
        ("决策自检", f'"{PY}" -m inferhub_pricer.cli --selftest', ROOT),
    ]
    if args.web:
        npm = shutil.which("npm")
        if not npm:
            print("找不到 npm：装了 Node 20+ 再跑 --web（不加 --web 时前端不参与检查）")
            return 1
        steps.append(("前端构建", f'"{npm}" run build', ROOT / "web"))

    print(f"仓库：{ROOT}")
    print(f"解释器：{PY}（Python {sys.version.split()[0]}）\n")

    total = 0.0
    for index, (name, command, cwd) in enumerate(steps, 1):
        label = f"[{index}/{len(steps)}] {name}"
        print(f"{label} ...", end="", flush=True)
        ok, output, cost = run(command, cwd=cwd, verbose=args.verbose)
        total += cost
        if not ok:
            print(f" 失败（{cost:.1f}s）\n")
            if output:
                print(f"--- {name} 输出（最后 40 行）---")
                print(tail(output))
            return 1
        detail = ""
        match = RAN.search(output or "")
        if match:
            detail = f"，{match.group(1)} 条"
        print(f" ok（{cost:.1f}s{detail}）")

    if args.web and not (ROOT / "web" / "dist" / "index.html").is_file():
        print("\n前端构建没有产出 web/dist/index.html —— 控制台会没有界面")
        return 1

    print(f"\n全绿（{total:.1f}s）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
