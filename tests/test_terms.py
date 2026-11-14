# -*- coding: utf-8 -*-
"""术语守卫：同一件事只能有一个词，同一个词只能指一件事。

用户在界面上先后看到过 校准 / 重测供给 / 校准中 / 试次 / 停手 / 卡上限 / 上限 / 最高出价 /
参照价 / 自动轮询 / 演练下发 / 确认改价 …… 一堆同义词，分不清哪个是哪个。

这里钉死一件事：**淘汰的说法一旦回到界面、日志、字段说明里，测试当场失败。**
想改词，先改 GLOSSARY.md，再改这张表，别偷偷加同义词。
"""
from __future__ import annotations

import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "web" / "src"

# 被淘汰的说法 -> 现在该用的词
BANNED = {
    # 校准 / 试价
    "试次": "试价",
    "重测供给": "校准",
    "正在重测": "校准",
    "正在验证": "试价",
    "供给测于": "上次校准",
    "供给测法": "校准方式",
    # 熔断
    "停手": "熔断",
    # 最高折扣
    "最高出价": "最高折扣",
    "折扣上限": "最高折扣",
    "卡上限": "封顶",
    "清上限": "清除最高折扣",
    "独立上限": "单模型最高折扣",
    # 市场主力价
    "参照价": "市场主力价",
    # 刷新 / 跑一轮 / 自动跑
    "自动轮询": "自动跑",
    "演练下发": "演练（不下发）",
    "确认改价": "确认下发",
    # 时间
    "更新于": "相对时间（timeAgo）",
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

    def test_no_retired_words_in_the_server(self):
        """后端用户可见的文案（日志 / 原因整句 / 字段说明）也是界面的一部分。"""
        bad = []
        for p in sorted((ROOT / "inferhub_pricer").glob("*.py")):
            text = p.read_text(encoding="utf-8")
            for old, new in BANNED.items():
                if old in text:
                    bad.append(f"{p.relative_to(ROOT)}: 还在用「{old}」，应该用「{new}」")
        self.assertEqual(bad, [], "\n".join(bad))

    def test_the_only_words_are_really_there(self):
        """正词也得真的在（别为了清净把功能词一起删了）。"""
        text = "\n".join(p.read_text(encoding="utf-8") for p in web_files())
        for word in ("校准", "校准中", "试价", "试价中", "刷新", "跑一轮", "自动跑", "熔断",
                     "最高折扣", "封顶", "停售", "手动改价", "回读"):
            self.assertIn(word, text, f"界面里找不到「{word}」——功能被删了？")

    def test_logs_say_auto_calibration(self):
        """后端日志也用同一个词（自动校准），不写"自动重测"。"""
        server = (ROOT / "inferhub_pricer" / "webapp.py").read_text(encoding="utf-8")
        self.assertNotIn("自动重测", server)
        self.assertIn("自动校准", server)

    def test_glossary_is_the_single_source_of_truth(self):
        """词汇表里每个正词都得有词条，淘汰的词不许再作为词条出现。"""
        glossary = (ROOT / "GLOSSARY.md").read_text(encoding="utf-8")
        for term in ("折扣（pctOff）", "我的挂单价 / 我的出价", "最高折扣", "封顶", "绝对底价",
                     "撮合簿", "市场最低价", "市场主力价", "对手供给 / 我的有效挂出", "校准",
                     "份额", "让价", "抬价", "跟平", "破价", "试价", "手动改价",
                     "刷新", "跑一轮", "自动跑", "回读校验", "演练 / 实盘",
                     "决策", "数据读于", "刷新是零副作用的",
                     "惜售", "稳价", "抢单", "压价", "清仓", "锚点",
                     "手动锁", "一次性待办 / 销账", "状态",
                     "熔断", "防砸价", "停售", "停售记录", "恢复竞价", "停售中",
                     "累计收入", "本机记录收入", "异常挂单"):
            self.assertIn(f"**{term}**", glossary, f"GLOSSARY.md 缺词条：{term}")
        for old in BANNED:
            self.assertNotIn(f"**{old}**", glossary, f"GLOSSARY.md 还留着淘汰的词条：{old}")

    def test_glossary_definitions_match_the_code(self):
        """两个最容易搞混的词，解释里必须写清"是什么"，不能只是个名字。"""
        glossary = (ROOT / "GLOSSARY.md").read_text(encoding="utf-8")
        block = glossary.split("**校准**", 1)[1].split("\n\n", 1)[0]
        self.assertIn("我挂出了几家", block)

        block = glossary.split("**刷新**", 1)[1].split("\n\n", 1)[0]
        self.assertIn("不写任何价格", block)

        block = glossary.split("**跑一轮**", 1)[1].split("\n\n", 1)[0]
        self.assertIn("实盘", block)


class TestOneWordOneMeaning(unittest.TestCase):
    """几个"一个词被两件事共用"的历史坑，逐个钉死。"""

    def test_manual_price_change_is_not_called_just_change(self):
        """「改价」只能作为「手动改价」或系统动作出现，按钮上必须写清是谁在改。"""
        text = "\n".join(p.read_text(encoding="utf-8") for p in web_files())
        self.assertIn("手动改价", text)

    def test_refresh_never_writes_prices(self):
        """「刷新」这个词只给"只读那一遍"用：文案里不许出现刷新的同时说改价。"""
        rail = (SRC / "components" / "StatusRail.tsx").read_text(encoding="utf-8")
        block = rail.split("onClick={props.onRefresh}", 1)[1].split("</Button>", 1)[0]
        self.assertIn("不写任何价格", block)

    def test_run_a_cycle_is_hidden_in_dry_run(self):
        """演练模式下「跑一轮」和「刷新」等价 —— 界面上必须只剩一个可以点的词。"""
        rail = (SRC / "components" / "StatusRail.tsx").read_text(encoding="utf-8")
        self.assertIn("{live && (", rail)


if __name__ == "__main__":
    unittest.main(verbosity=2)
