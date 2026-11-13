# -*- coding: utf-8 -*-
"""钉死"行高亮不被粘左列盖住"这件事。

背景（4.0.6 / 4.0.7 反复踩的坑）：模型名那一格是 `position: sticky; left: 0`，
横向滚动时必须不透明，所以它一旦自己画背景色，就会：

* 画不透明色 -> 整行高亮到这一格就断了（选中的黄铜竖线也看不见）；
* 画半透明色 -> 和 `<tr>` 的半透明底叠成两层，这一块比整行更深，看着像被盖住。

唯一的正解：这一格只画不透明的 `--background`，行状态（悬停/选中）用**同 alpha 的渐变**
叠上去（`.desk-pin`，见 `web/src/index.css`）。所以：

1. `.desk-pin` 必须在样式里定义，且三个状态都来自同一份 token；
2. `DeskTable.tsx` 里那一格**不许**再出现 `bg-*` 类（否则又盖住）；
3. 行选择用的 `<button>` 也不许有背景色（Tailwind preflight 已把它设成透明）。
"""
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class TestPinnedCellNeverPaintsOverRowHighlight(unittest.TestCase):
    def test_css_defines_desk_pin_for_every_row_state(self):
        css = (ROOT / "web" / "src" / "index.css").read_text(encoding="utf-8")
        self.assertIn(".desk-pin {", css, "index.css 里没有 .desk-pin")
        # 底色必须是不透明的 background token（不是半透明色）
        base = re.search(r"\.desk-pin \{([^}]*)\}", css)
        self.assertIsNotNone(base)
        body = base.group(1)
        self.assertIn("background-color: hsl(var(--background))", body)
        self.assertNotIn("/ 0.", body, "底色不许带 alpha —— 带 alpha 就会和 <tr> 叠两层")
        # 悬停：和 tr 的 hover:bg-accent/50 同 alpha
        hover = re.search(r"\.group:hover \.desk-pin \{([^}]*)\}", css)
        self.assertIsNotNone(hover, "缺少悬停态（.group:hover .desk-pin）")
        self.assertIn("var(--accent) / 0.5", hover.group(1))
        # 选中：和 .desk-row-selected 同 alpha；黄铜竖线只画在整行最左那一格
        sel = re.search(r"\.desk-row-selected \.desk-pin \{([^}]*)\}", css)
        self.assertIsNotNone(sel, "缺少选中态（.desk-row-selected .desk-pin）")
        self.assertIn("var(--primary) / 0.1", sel.group(1))
        bar = re.search(r"\.desk-row-selected \.desk-pin:first-of-type \{([^}]*)\}", css)
        self.assertIsNotNone(bar, "左侧黄铜竖线应该只画在最左那一格（:first-of-type）")
        self.assertIn("inset 2px 0 0 hsl(var(--primary))", bar.group(1))

    def test_pinned_cells_have_no_background_class(self):
        """粘左的两格（复选框列、模型列）都不许自己写 bg-*，否则又盖住行高亮。"""
        src = (ROOT / "web" / "src" / "components" / "DeskTable.tsx").read_text(encoding="utf-8")
        cells = [ln.strip() for ln in src.splitlines() if "<td" in ln and "desk-pin" in ln]
        self.assertEqual(len(cells), 2, f"应该有复选框列与模型列两格挂 .desk-pin，实际 {len(cells)}")
        for cell in cells:
            self.assertNotRegex(cell, r"\bbg-[a-z]", f"粘左格又写了背景类：{cell}")
        # 两列各自钉在有序的位置上：复选框 left-0，模型 left-7（28px）
        self.assertIn("left-0", cells[0], cells[0])
        self.assertIn("left-7", cells[1], cells[1])

    def test_row_select_button_has_no_background_class(self):
        src = (ROOT / "web" / "src" / "components" / "DeskTable.tsx").read_text(encoding="utf-8")
        m = re.search(r"查看 \$\{r\.model\} 的决策依据", src)
        self.assertIsNotNone(m, "找不到行选择按钮（aria-label 查看 … 的决策依据）")
        block = src[max(0, m.start() - 900):m.start()]
        cls = re.findall(r'className="([^"]*)"', block)
        self.assertTrue(cls, "行选择按钮没有 className？")
        self.assertNotRegex(cls[-1], r"\bbg-[a-z]", f"行选择按钮被加了背景色：{cls[-1]}")

    def test_row_highlight_is_on_the_tr(self):
        """行高亮只有一处真源（<tr>），格子不许各画各的。"""
        src = (ROOT / "web" / "src" / "components" / "DeskTable.tsx").read_text(encoding="utf-8")
        self.assertIn('isSel && "desk-row-selected"', src)


if __name__ == "__main__":
    unittest.main()
