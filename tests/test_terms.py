# -*- coding: utf-8 -*-
"""术语守卫：同一件事只能有一个词。

用户在界面上看到过四种说法（校准 / 重测供给 / 校准中 / 试次），分不清哪个是哪个。
这里钉死两个概念两个词，代码、界面、日志、词汇表都不许再漂回去：

    校准  = 量「我挂出了几家」
    试价  = 一次试探性改价 + 观察窗（用成交验证这次改价有没有用）
"""
from __future__ import annotations

import re
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "web" / "src"

# 被淘汰的说法 -> 现在该用的词
BANNED = {
    "试次": "试价",
    "重测供给": "校准",
    "正在验证": "试价",
    "供给测于": "上次校准",
    "供给测法": "校准方式",
}


def web_files():
    for p in list(SRC.rglob("*.tsx")) + list(SRC.rglob("*.ts")):
        yield p


class TestVocabulary(unittest.TestCase):
    def test_no_retired_words_in_the_ui(self):
        """界面里不许再出现被淘汰的说法（注释里也不行 —— 免得下次又抄回来）。"""
        bad = []
        for p in web_files():
            text = p.read_text(encoding="utf-8")
            for old, new in BANNED.items():
                if old in text:
                    bad.append(f"{p.relative_to(ROOT)}: 还在用「{old}」，应该用「{new}」")
        self.assertEqual(bad, [], "\n".join(bad))

    def test_the_two_words_are_the_only_ones(self):
        """校准 / 试价 这两个词必须在界面上真的出现（别把功能词也删了）。"""
        text = "\n".join(p.read_text(encoding="utf-8") for p in web_files())
        self.assertIn("校准", text)
        self.assertIn("校准中", text)
        self.assertIn("试价", text)

    def test_logs_say_auto_calibration(self):
        """后端日志也用同一个词（自动校准），不写"自动重测"。"""
        server = (ROOT / "inferhub_pricer" / "webapp.py").read_text(encoding="utf-8")
        self.assertNotIn("自动重测", server)
        self.assertIn("自动校准", server)

    def test_glossary_defines_both_words(self):
        """词汇表是唯一真源：两个词都得有，被淘汰的词不许再作为词条出现。"""
        glossary = (ROOT / "GLOSSARY.md").read_text(encoding="utf-8")
        self.assertIn("**校准**", glossary)
        self.assertIn("**试价**", glossary)
        self.assertNotIn("**试次**", glossary)
        # 词汇表里"校准"的解释要写清是"量我挂出了几家"
        block = glossary.split("**校准**", 1)[1].split("\n\n", 1)[0]
        self.assertIn("我挂出了几家", block)


if __name__ == "__main__":
    unittest.main(verbosity=2)
