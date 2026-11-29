# -*- coding: utf-8 -*-
"""结构守卫：目录布局、打包清单、示例配置 —— 三处不许各说各的。

为什么要有这个文件：这些错 CI 自己发现不了，只有真发版/真解压才炸。

  · `pyproject.toml` 的 sdist 清单和实际目录不一致 -> 源码包缺文件；
  · `release.yml` 里 `cp xxx "$OUT/"` 指向已经搬家的文件 -> 发布流水线红；
  · `config.example.json` 和 `params.SPECS` 的默认值不一致 -> 新用户拿到的模板是错的
    （真实发生过：模板里还写着 30 次/分钟，参数早就是 90 了）；
  · 文档里的相对链接指向不存在的文件 -> 点开是 404。

规则只有一条：**写进仓库的路径必须真的存在**。
"""
from __future__ import annotations

import json
import re
import shlex
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

# 构建时才生成、不在仓库里的东西（`npm run build` 的产物）
BUILD_ARTIFACTS = {"web/dist"}

# 文档里这些不是"相对于仓库的链接"
SKIP_LINK_PREFIX = ("http://", "https://", "mailto:", "#", "?")


def _sdist_manifest() -> list[str]:
    """pyproject.toml 里 `[tool.hatch.build.targets.sdist]` 的 include 列表。"""
    text = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    block = text.split("[tool.hatch.build.targets.sdist]", 1)[1]
    block = block.split("\n[", 1)[0]
    return re.findall(r'"([^"]+)"', block)


def _release_sources() -> list[str]:
    """release.yml 里所有 `cp ... "$OUT/..."` 的**源**路径。"""
    text = (ROOT / ".github" / "workflows" / "release.yml").read_text(encoding="utf-8")
    text = text.replace("\\\n", " ")                 # 续行先接起来
    out: list[str] = []
    for line in text.splitlines():
        line = line.strip()
        if not line.startswith("cp "):
            continue
        parts = shlex.split(line)
        index = 1
        while index < len(parts) and parts[index].startswith("-"):
            index += 1
        out.extend(parts[index:-1])                  # 最后一个一定是目的路径
    return out


def _local_links(path: Path) -> list[str]:
    """Markdown 里指向本地文件的链接目标（去掉 #锚点 与 ?查询）。"""
    text = path.read_text(encoding="utf-8")
    links = re.findall(r"\]\(([^)\s]+)\)", text)
    out = []
    for link in links:
        if link.startswith(SKIP_LINK_PREFIX) or "://" in link:
            continue
        target = link.split("#", 1)[0].split("?", 1)[0]
        if target and not target.startswith("<"):
            out.append(target)
    return out


class TestLayout(unittest.TestCase):
    def test_sdist_manifest_paths_exist(self):
        missing = [p for p in _sdist_manifest()
                   if not (ROOT / p.lstrip("/")).exists() and p.lstrip("/") not in BUILD_ARTIFACTS]
        self.assertEqual(missing, [], "pyproject.toml 的 sdist 清单里有不存在的路径")

    def test_sdist_ships_the_docs_and_scripts(self):
        manifest = {p.lstrip("/") for p in _sdist_manifest()}
        for need in ("docs", "scripts", "tests", "inferhub_pricer", "CONTRIBUTING.md"):
            self.assertIn(need, manifest, f"sdist 没有带上 {need}")

    def test_release_zip_sources_exist(self):
        missing = [p for p in _release_sources()
                   if p not in BUILD_ARTIFACTS and not (ROOT / p).exists()]
        self.assertEqual(missing, [], "release.yml 里 cp 的源文件不存在")

    def test_no_legacy_root_shim(self):
        """`server.py` 已经删掉：入口只有 `python -m inferhub_pricer.webapp`。"""
        self.assertFalse((ROOT / "server.py").exists(), "server.py 已经移除，别再放回来")
        self.assertTrue((ROOT / "docs" / "quickstart.md").is_file())

    def test_quickstart_moved_to_docs(self):
        self.assertFalse((ROOT / "QUICKSTART.txt").exists(), "QUICKSTART.txt 已搬到 docs/quickstart.md")

    def test_docs_index_lists_every_doc(self):
        index = (ROOT / "docs" / "README.md").read_text(encoding="utf-8")
        for name in ("quickstart.md", "core-logic.md", "glossary.md",
                     "pricing-design.md", "realtime-repricing.md",
                     "reference/inferhub-openapi.json", "adr/"):
            self.assertIn(name, index, f"docs/README.md 没列 {name}")

    def test_markdown_links_resolve(self):
        """文档里的相对链接必须指向真实文件（搬文件时最容易漏改这里）。"""
        files = [ROOT / "README.md", ROOT / "CONTRIBUTING.md", ROOT / "SECURITY.md",
                 ROOT / "docs" / "README.md", ROOT / "docs" / "quickstart.md"]
        bad = []
        for path in files:
            for target in _local_links(path):
                # 只查带目录分隔符或已知后缀的（"cbcn/*" 这类示例不是链接）
                if not (target.startswith((".", "..")) or "/" in target
                        or target.endswith((".md", ".py", ".json", ".txt"))):
                    continue
                if not (path.parent / target).exists():
                    bad.append(f"{path.relative_to(ROOT)} -> {target}")
        self.assertEqual(bad, [], "文档里有打不开的相对链接")

    def test_example_config_matches_the_defaults(self):
        """config.example.json 里除 `_说明` 外，必须一个不差地等于 params 的默认值。"""
        from inferhub_pricer import params

        example = json.loads((ROOT / "config.example.json").read_text(encoding="utf-8"))
        example.pop("_说明", None)
        defaults = params.defaults()
        self.assertEqual(sorted(example), sorted(defaults), "示例配置的键和参数表不一致")
        for key, value in defaults.items():
            self.assertEqual(example[key], value, f"config.example.json 的 {key} 和默认值不一致")

    def test_check_script_mirrors_ci(self):
        """`scripts/check.py` 要真的跑 CI 那三件事（本地过了 CI 才不会再红）。"""
        text = (ROOT / "scripts" / "check.py").read_text(encoding="utf-8")
        for needle in ("compileall", "unittest discover", "--selftest", "npm"):
            self.assertIn(needle, text, f"scripts/check.py 少了 {needle}")


if __name__ == "__main__":
    unittest.main()
