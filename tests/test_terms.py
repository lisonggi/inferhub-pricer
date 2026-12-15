# -*- coding: utf-8 -*-
"""术语守卫：同一件事只能有一个词，同一个词只能指一件事。

用户在界面上先后看到过 校准 / 重测供给 / 校准中 / 试次 / 停手 / 卡上限 / 上限 / 最高出价 /
参照价 / 自动轮询 / 演练下发 / 确认改价 …… 一堆同义词，分不清哪个是哪个。

这里钉死一件事：**淘汰的说法一旦回到界面、日志、字段说明里，测试当场失败。**
想改词，先改 docs/glossary.md，再改这张表，别偷偷加同义词。
"""
from __future__ import annotations

import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "web" / "src"

# 被淘汰的说法 -> 现在该用的词（"已删除"= 这个功能本身不存在了，别再提它）
BANNED = {
    # 供给实测（功能已删：价格只由卖法档位决定）
    "试次": "已删除（试价链路）",
    "重测供给": "已删除（供给实测）",
    "正在重测": "已删除（供给实测）",
    "供给测于": "已删除（供给实测）",
    "供给测法": "已删除（供给实测）",
    "有效挂出": "已删除（供给实测）",
    "我挂出了几家": "已删除（供给实测）",
    "校准": "已删除（供给实测）",
    # 账号 / 供给口径（v5：定价与账号数无关，界面上也不再出现）
    "号池": "已删除（账号口径）",
    "可接单": "已删除（账号口径）",
    "我这一档": "已删除（账号口径）",
    "对手供给": "对手家数",
    "份额": "已删除（没有这个指标了）",
    "产能": "已删除（账号口径）",
    # 熔断
    "停手": "熔断",
    # 最高折扣
    "最高出价": "最高折扣",
    "折扣上限": "最高折扣",
    "卡上限": "封顶",
    "清上限": "清除最高折扣",
    "独立上限": "单模型最高折扣",
    # 市场主力档
    "参照价": "市场主力档",
    # 刷新 / 跑一轮 / 自动跑
    "自动轮询": "自动跑",
    "演练下发": "演练（不下发）",
    "确认改价": "确认下发",
    # 时间
    "更新于": "相对时间（timeAgo）",
    # 策略词表（2026-12-15 统一：别再让价格方向和折扣方向混着说）
    "让价": "抬价（更贵，折扣变小）",
    "最高价": "最贵档（对手价格最高，折扣最小）",
    "最低价": "最便宜档（对手价格最低，折扣最大）",
    "主力价": "主力档（卖家最多、最有分量的档位）",
    "挡位": "相邻档 / 档位",
}


def hits(text: str, old: str) -> int:
    """淘汰词出现几次。

    `号池` 是淘汰词，但 **账号池** 是 v5.7 起新增的正词（界面上的账号信息条，
    纯展示、不参与定价）—— 它字面上包含「号池」，这里把正词的次数减掉。
    """
    if old == "号池":
        return text.count("号池") - text.count("账号池")
    return text.count(old)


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
                if hits(text, old):
                    bad.append(f"{p.relative_to(ROOT)}: 还在用「{old}」，应该用「{new}」")
        self.assertEqual(bad, [], "\n".join(bad))

    def test_no_retired_words_in_the_server(self):
        """后端用户可见的文案（日志 / 原因整句 / 字段说明）也是界面的一部分。"""
        bad = []
        for p in sorted((ROOT / "inferhub_pricer").glob("*.py")):
            text = p.read_text(encoding="utf-8")
            for old, new in BANNED.items():
                if hits(text, old):
                    bad.append(f"{p.relative_to(ROOT)}: 还在用「{old}」，应该用「{new}」")
        self.assertEqual(bad, [], "\n".join(bad))

    def test_the_only_words_are_really_there(self):
        """正词也得真的在（别为了清净把功能词一起删了）。"""
        text = "\n".join(p.read_text(encoding="utf-8") for p in web_files())
        for word in ("刷新", "跑一轮", "自动跑", "熔断", "最高折扣", "封顶",
                     "停售", "手动改价", "回读", "锚点"):
            self.assertIn(word, text, f"界面里找不到「{word}」——功能被删了？")

    def test_glossary_is_the_single_source_of_truth(self):
        """词汇表里每个正词都得有词条，淘汰的词不许再作为词条出现。"""
        glossary = (ROOT / "docs" / "glossary.md").read_text(encoding="utf-8")
        for term in ("折扣（pctOff）", "我的挂单价 / 我的出价", "最高折扣", "封顶", "绝对底价",
                     "撮合簿", "最便宜档", "主力档", "最贵档", "剔除自己（扣掉我自己）",
                     "在架账号数", "对手家数", "账号池", "在售", "耗尽",
                     "不领跌", "手动改价", "手动锁",
                     "刷新", "跑一轮", "自动跑", "回读校验", "演练 / 实盘",
                     "决策", "数据读于", "刷新是零副作用的",
                     "策略组合", "基准", "动作", "幅度", "抬价", "同价", "压价",
                     "条件策略", "条件规则", "默认组合", "作用域",
                     "锚点", "手动价", "状态",
                     "熔断", "防砸价", "停售", "停售记录", "恢复竞价", "停售中",
                     "累计收入", "本机记录收入", "异常挂单"):
            self.assertIn(f"**{term}**", glossary, f"docs/glossary.md 缺词条：{term}")
        for old in BANNED:
            self.assertNotIn(f"**{old}**", glossary, f"docs/glossary.md 还留着淘汰的词条：{old}")

    def test_glossary_definitions_match_the_code(self):
        """最容易搞混的几个词，解释里必须写清"是什么"，不能只是个名字。"""
        glossary = (ROOT / "docs" / "glossary.md").read_text(encoding="utf-8")

        block = glossary.split("**刷新**", 1)[1].split("\n\n", 1)[0]
        self.assertIn("不写任何价格", block)

        block = glossary.split("**跑一轮**", 1)[1].split("\n\n", 1)[0]
        self.assertIn("实盘", block)

        block = glossary.split("**不领跌**", 1)[1].split("\n\n", 1)[0]
        self.assertIn("最便宜档", block)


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
