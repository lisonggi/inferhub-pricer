# -*- coding: utf-8 -*-
"""原因码分类（reasonKind）与前端解耦的测试。"""
import io
import re
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from inferhub_pricer import rowview
from inferhub_pricer.control import REASON_KINDS, REASON_TEXT, Reason, kind_for


class TestReasonKind(unittest.TestCase):
    """加一个原因码就必须给它分类，否则界面不知道该上什么色、给什么操作。"""

    def test_every_reason_is_classified(self):
        for reason in Reason:
            self.assertIn(reason.kind, REASON_KINDS, f"{reason.value} 没有分类")

    def test_every_reason_has_chinese_text(self):
        for reason in Reason:
            self.assertTrue(REASON_TEXT.get(reason), f"{reason.value} 没有中文说明")

    def test_safety_and_paused_are_distinguishable(self):
        self.assertEqual(kind_for("hold_halted"), "safety")
        self.assertEqual(kind_for("hold_budget"), "safety")
        self.assertEqual(kind_for("hold_absurd"), "safety")
        self.assertEqual(kind_for("hold_paused"), "paused")

    def test_unknown_code_degrades_to_info(self):
        self.assertEqual(kind_for("something_new"), "info")
        self.assertEqual(kind_for(None), "info")

    def test_row_carries_the_kind(self):
        from inferhub_pricer.engine import ModelResult
        r = ModelResult(model="cc/m1", slug="cc", uuid="u-1", upstream_model="m1",
                        action="hold", reason=Reason.HOLD_HALTED.value, official=10.0)
        self.assertEqual(rowview.project(r)["reasonKind"], "safety")


class TestFrontendDoesNotBranchOnCodes(unittest.TestCase):
    """前端只能读 reasonText / reasonKind，不许再按原因码字面量分支（那是一份会过期的影子表）。"""

    CODE = re.compile(r'["\'](hold_[a-z_]+|skip_[a-z_]+|raise[a-z_]*|match|undercut|'
                      r'cut_trial|park_no_supply|revert_raise|recover_price|'
                      r'rollback_ineffective)["\']')

    def test_no_reason_code_literals_in_web_src(self):
        offenders = []
        for path in sorted((ROOT / "web" / "src").rglob("*.ts*")):
            text = io.open(path, encoding="utf-8").read()
            for i, line in enumerate(text.splitlines(), 1):
                # 策略组合的取值（基准/动作/幅度）不是原因码：它们是参数，不是状态
                if ("strategy_action" in line or 'value="raise"' in line
                        or 'value="match"' in line or 'value="cut"' in line):
                    continue
                if re.search(r'(?:value|action|strategy_action)\s*[:=]\s*["\']'
                             r'(?:raise|match|cut)["\']', line):
                    continue
                if re.search(r'StrategyAction\s*=.*"raise".*"match".*"cut"', line):
                    continue
                if self.CODE.search(line):
                    offenders.append(f"{path.name}:{i}: {line.strip()[:90]}")
        self.assertEqual(offenders, [], "前端还有按原因码分支的代码：\n" + "\n".join(offenders))


if __name__ == "__main__":
    unittest.main(verbosity=2)
