# -*- coding: utf-8 -*-
"""AI 决策测试：**大模型只换锚点，护栏一条都不让**。

守住四件事：

1. 提示词里必须有用户那句话 + 每个模型的市场数（不然模型只能瞎猜）。
2. 返回的东西要能容错（代码块 / 多余文字 / 越界 / 不认识的模型 / 不是数）。
3. 失败必须回落：拿不到目标就按档位跑，绝不能因为模型抽风而停卖。
4. AI 给的价只能当"锚点"：折扣范围、不领跌、手动锁照样管得住它。
"""
from __future__ import annotations

import json
import socket
import sys
import time
import unittest
from unittest import mock
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from inferhub_pricer import ai                                      # noqa: E402
from inferhub_pricer.control import HOLD, SET, Reason, decide       # noqa: E402
from inferhub_pricer.params import resolve                          # noqa: E402
from tests.facts import make_est, make_facts                        # noqa: E402

CFG = {"ai_enabled": True, "ai_api_key": "sk-test", "ai_model": "m",
       "ai_base_url": "https://x/v1",
       "ai_prompt": "尽可能最大化收益的同时保证销量"}


def card(model="cc/m1", my=81.4, ref=81.4, floor=81.4, lo=50.0, hi=99.0,
         ref_units=199, floor_units=199, sellers=254, sales=3, last=120,
         mine=199, per100=1.5):
    return {"model": model, "my": my, "ref": ref, "refUnits": ref_units,
            "floor": floor, "floorUnits": floor_units, "sellers": sellers,
            "lo": lo, "hi": hi, "strategy": "稳价", "sales": sales, "lastSaleAgo": last,
            "mine": mine, "per100": per100}


class TestConfig(unittest.TestCase):
    def test_off_by_default(self):
        self.assertFalse(ai.configured({})[0])
        self.assertFalse(ai.configured({"ai_enabled": False})[0])

    def test_needs_every_piece(self):
        for missing in ("ai_api_key", "ai_model", "ai_base_url"):
            cfg = dict(CFG)
            cfg[missing] = ""
            ok, why = ai.configured(cfg)
            self.assertFalse(ok, missing)
            self.assertTrue(why)

    def test_default_objective_is_a_sentence(self):
        self.assertEqual(ai.objective({}), "尽可能最大化收益的同时保证销量")
        self.assertEqual(ai.objective({"ai_prompt": "  保住利润 "}), "保住利润")

    def test_endpoint_accepts_both_forms(self):
        self.assertEqual(ai.endpoint(CFG), "https://x/v1/chat/completions")
        self.assertEqual(ai.endpoint({**CFG, "ai_base_url": "https://x/v1/"}),
                         "https://x/v1/chat/completions")
        self.assertEqual(ai.endpoint({**CFG, "ai_base_url": "https://x/v1/chat/completions"}),
                         "https://x/v1/chat/completions")


class TestPrompt(unittest.TestCase):
    def test_messages_carry_the_objective_and_the_numbers(self):
        cards = {"cc/m1": card()}
        msgs = ai.build_messages(CFG, cards)
        text = json.dumps(msgs, ensure_ascii=False)
        self.assertIn("尽可能最大化收益的同时保证销量", text)
        self.assertIn("cc/m1", text)
        self.assertIn("81.4", text)
        self.assertIn("199", text)          # 主力档家数
        self.assertIn("不领跌", text)        # 护栏必须写在提示词里
        self.assertEqual(msgs[0]["role"], "system")

    def test_sales_are_scaled_by_my_units(self):
        """3 笔成交 / 241 个号 = 没量。这个比例必须给到模型，否则它会以为卖得动。"""
        cards = {"cc/m1": {**card(), "mine": 241, "per100": 1.2}}
        line = ai.build_messages(CFG, cards)[1]["content"]
        self.assertIn("241个号", line)
        self.assertIn("每100个号1.2笔", line)

    def test_prompt_does_not_treat_any_sale_as_demand(self):
        """线上（2026-12-01）：241 个号只出几单，AI 却写"有成交稳价"不动。

        用户的口径是"卖得动 = 市场销量的第一梯队"：平台的单先给最便宜的价，
        所以只要还有人比我便宜，我就不在第一梯队。
        """
        p = ai.SYSTEM_PROMPT
        self.assertIn("第一梯队", p)
        self.assertIn("压住", p)
        self.assertIn("零星", p)                 # 一两家更便宜的不跟
        self.assertIn("★", p)                    # 我的最好一档要标出来
        self.assertIn("每100个号", p)             # 量/成交折算仍在
        self.assertNotIn("我有成交 → 这个价卖得动", p)
        self.assertNotIn("≥ 3 笔：卖得动", p)     # 旧口径（绝对量）已经废掉

    def test_thin_cheaper_sellers_are_marked_sporadic(self):
        """一两家更便宜只是"零星"，不跟；要到号数的 1/10 才算"压住"（订单被他们吃掉）。"""
        one = ai._row_line({**card(), "below": 1, "pressed": "零星"})
        many = ai._row_line({**card(), "below": 62, "pressed": "压住"})
        self.assertIn("1 家·零星", one)
        self.assertIn("62 家·压住", many)

    def test_step_is_still_capped(self):
        """单次别挪太远（一次 7pp 会来回跳）；只有跟对手最便宜的档时放开。"""
        p = ai.SYSTEM_PROMPT
        self.assertIn("一次最多挪 3 个百分点", p)
        self.assertIn("不受这条限制", p)

    def test_the_users_objective_comes_first(self):
        """用户那句话是最高优先级：必须在系统提示词的开头，而且两处都有。"""
        msgs = ai.build_messages({**CFG, "ai_prompt": "保住利润，别降价"}, {"cc/m1": card()})
        system, user = msgs[0]["content"], msgs[1]["content"]
        self.assertTrue(system.startswith("用户给的目标"), system[:40])
        self.assertIn("保住利润，别降价", system[:80])
        self.assertIn("最高优先级", system[:80])
        self.assertIn("保住利润，别降价", user)
        self.assertLess(system.index("保住利润，别降价"), system.index("pctOff"))


class TestCard(unittest.TestCase):
    """喂给 AI 的那一行：位置、量、以及"压住/零星"（一两家更便宜的不跟）。"""

    def card(self, cheaper_units, my_units=240):
        from inferhub_pricer.pricing import Pricing
        book = ((2.0, my_units),) if cheaper_units <= 0 else (
            (1.5, cheaper_units), (2.0, my_units))
        facts = make_facts(official=10.0, my_pct=80.0, book=book, my_live=my_units)
        return Pricing(None, {})._ai_card(facts, {"strategy": "steady"})

    def test_a_crowd_cheaper_is_pressing(self):
        c = self.card(30)
        self.assertEqual(c["pressed"], "压住")
        self.assertEqual(c["mine"], 240)
        self.assertEqual(c["below"], 30)

    def test_one_or_two_cheaper_sellers_are_sporadic(self):
        self.assertEqual(self.card(2)["pressed"], "零星")

    def test_press_label_threshold(self):
        """压住 = 比我便宜的家数到我号数的 1/10 且不少于 3 家；否则只是零星。"""
        self.assertEqual(ai.press_label(0, 240), "")
        self.assertEqual(ai.press_label(2, 240), "零星")
        self.assertEqual(ai.press_label(23, 240), "零星")
        self.assertEqual(ai.press_label(24, 240), "压住")
        self.assertEqual(ai.press_label(1, 0), "零星")      # 号数未知：按 3 家
        self.assertEqual(ai.press_label(3, 0), "压住")

    def test_nobody_cheaper_has_no_mark(self):
        self.assertEqual(self.card(0)["pressed"], "")


class TestFingerprint(unittest.TestCase):
    """指纹只按"价位的形状 + 家数的量级"：撮合簿里家数每秒都在抖，抖一下就重问等于没缓存。"""

    def test_count_noise_does_not_change_the_fingerprint(self):
        a = {**card(), "below": 61, "sellers": 1375, "refUnits": 177,
             "book": "82.8×61 > 71.0×177"}
        b = {**card(), "below": 62, "sellers": 1380, "refUnits": 179,
             "book": "82.8×63 > 71.0×180"}
        self.assertEqual(ai._fp(a), ai._fp(b))

    def test_a_new_price_level_does_change_it(self):
        a = {**card(), "book": "82.8×61 > 71.0×177"}
        b = {**card(), "book": "83.5×61 > 71.0×177"}
        self.assertNotEqual(ai._fp(a), ai._fp(b))

    def test_a_count_regime_change_does_change_it(self):
        self.assertNotEqual(ai._fp({**card(), "below": 9}),
                            ai._fp({**card(), "below": 11}))

    def test_my_age_does_not_change_the_fingerprint(self):
        """`myAge`（我挂了多久）每秒都在涨，跟行情无关 —— 进指纹等于永远"有变化"。"""
        self.assertEqual(ai._fp({**card(), "myAge": 42}),
                         ai._fp({**card(), "myAge": 43}))

    def test_bucket_boundaries(self):
        self.assertEqual(ai._bucket(0), 0)
        self.assertEqual(ai._bucket(1), 1)
        self.assertEqual(ai._bucket(2), 1)
        self.assertEqual(ai._bucket(3), 2)
        self.assertEqual(ai._bucket(61), 4)
        self.assertEqual(ai._bucket(100), 4)
        self.assertEqual(ai._bucket(101), 5)
        self.assertEqual(ai._bucket(5000), 8)


class TestParse(unittest.TestCase):
    def test_plain_json(self):
        text = json.dumps({"decisions": [{"model": "cc/m1", "pctOff": 84.3,
                                          "why": "对手多"}]})
        got = ai.parse(text, {"cc/m1": card()})
        self.assertEqual(got["cc/m1"][0], 84.3)
        self.assertEqual(got["cc/m1"][1], "对手多")

    def test_code_fence_and_chatter(self):
        text = '好吧，结果如下：\n```json\n{"decisions":[{"model":"cc/m1","pctOff":90}]}\n```\n完'
        self.assertEqual(ai.parse(text, {"cc/m1": card()})["cc/m1"][0], 90.0)

    def test_out_of_range_is_clamped_not_obeyed(self):
        text = json.dumps({"decisions": [{"model": "cc/m1", "pctOff": 20}]})
        self.assertEqual(ai.parse(text, {"cc/m1": card(lo=70.0)})["cc/m1"][0], 70.0)
        text = json.dumps({"decisions": [{"model": "cc/m1", "pctOff": 150}]})
        self.assertEqual(ai.parse(text, {"cc/m1": card(hi=88.0)})["cc/m1"][0], 88.0)

    def test_garbage_is_dropped(self):
        cards = {"cc/m1": card()}
        self.assertEqual(ai.parse("", cards), {})
        self.assertEqual(ai.parse("不是 JSON", cards), {})
        self.assertEqual(ai.parse('{"decisions":"nope"}', cards), {})
        self.assertEqual(ai.parse('{"decisions":[{"model":"cc/m1","pctOff":"abc"}]}', cards), {})
        self.assertEqual(ai.parse('{"decisions":[{"model":"zz/z9","pctOff":90}]}', cards), {})

    def test_map_form_is_accepted(self):
        self.assertEqual(ai.parse('{"cc/m1": 85.5}', {"cc/m1": card()})["cc/m1"][0], 85.5)

    def test_reasoning_text_with_json_at_the_end(self):
        """思考型模型：正文里全是推理，最后才给 JSON（线上 6.5.0 就是被这种情况打回的）。"""
        text = ('先想一下：比如 {"decisions":[{"model":"sample/nope","pctOff":50}]} 这样答。\n'
                '好了，最终答案：{"decisions":[{"model":"cc/m1","pctOff":86.2,"why":"保利润"}]}')
        got = ai.parse(text, {"cc/m1": card()})
        self.assertEqual(got["cc/m1"][0], 86.2)
        self.assertEqual(got["cc/m1"][1], "保利润")

    def test_broken_braces_do_not_kill_a_later_good_object(self):
        text = '半截 {"decisions":[{"model":"cc/m1","pctOff":85\n然后我给正确答案：{"cc/m1": 84.4}'
        self.assertEqual(ai.parse(text, {"cc/m1": card()})["cc/m1"][0], 84.4)

    def test_suffix_model_name_is_matched(self):
        """模型常常只写模型名不写平台前缀 —— 后缀唯一时就认。"""
        got = ai.parse('{"decisions":[{"model":"m1","pctOff":85}]}', {"cc/m1": card()})
        self.assertEqual(got["cc/m1"][0], 85.0)

    def test_a_bare_array_with_chinese_keys_is_understood(self):
        """线上 2026-12-02：deepseek-flash 回的是**数组 + 中文键**，旧解析一条都没认出来。

        原文：`[{"model":"cbcn/deepseek-v4-flash","建议挂价":91.0,"卖法":"稳价","说明":"…"}]`
        —— 于是「立即决策」一直报「大模型没有给出决策」。
        """
        text = ('[{"model": "cc/m1", "建议挂价": 91.0, "卖法": "稳价", '
                '"说明": "实测91.0销量峰值"}]')
        got = ai.parse(text, {"cc/m1": card()})
        self.assertEqual(got["cc/m1"][0], 91.0)
        self.assertIn("91.0", got["cc/m1"][1])

    def test_percent_sign_and_ratio_forms(self):
        got = ai.parse('{"decisions":[{"model":"cc/m1","pctOff":"84.3%"}]}',
                       {"cc/m1": card()})
        self.assertEqual(got["cc/m1"][0], 84.3)
        got = ai.parse('[{"model":"cc/m1","discount":0.843}]', {"cc/m1": card()})
        self.assertEqual(got["cc/m1"][0], 84.3, "0.843 = 84.3%")

    def test_a_single_decision_object_is_understood(self):
        got = ai.parse('{"model":"cc/m1","pctOff":86.2,"reason":"保利润"}',
                       {"cc/m1": card()})
        self.assertEqual(got["cc/m1"], (86.2, "保利润"))


class TestThinkingModels(unittest.TestCase):
    """思考型模型：content 是空的，答案在 reasoning_content 里。"""

    def test_reasoning_content_is_used(self):
        msg = {"role": "assistant", "content": "",
               "reasoning_content": '想完了。{"decisions":[{"model":"cc/m1","pctOff":83}]}'}
        self.assertIn("decisions", ai._text_of(msg))

    def test_content_blocks(self):
        msg = {"content": [{"type": "text", "text": '{"cc/m1": 81}'}]}
        self.assertEqual(ai._text_of(msg), '{"cc/m1": 81}')

    def test_empty_message_yields_empty_text(self):
        self.assertEqual(ai._text_of({"content": "", "reasoning_content": ""}), "")


class TestPlanner(unittest.TestCase):
    def test_a_busy_round_says_so_instead_of_no_decision(self):
        """「立即决策」撞上定时那一轮还在问：文案必须是"还在问"，不是"没给出决策"。

        线上 2026-12-02 16:53 连点四次，四次都报「大模型没有给出决策」，
        其实那一轮 30 秒后就给出了目标。
        """
        p = ai.Planner(dict(CFG), send=lambda c, m: '{"cc/m1": 84.5}')
        p._busy = True
        p._busy_since = time.time()
        self.assertFalse(p.refresh({"cc/m1": card()}, time.time(), wait=False, force=True))
        st = p.status()
        self.assertEqual(st["error"], "")
        self.assertIn("还在问", st["note"])

    def test_refresh_stores_targets(self):
        sent = []

        def send(cfg, messages):
            sent.append(messages)
            return json.dumps({"decisions": [{"model": "cc/m1", "pctOff": 84.5,
                                              "why": "稳一点"}]})

        p = ai.Planner(dict(CFG), send=send)
        now = 1000.0
        self.assertTrue(p.refresh({"cc/m1": card()}, now, wait=True))
        self.assertEqual(len(sent), 1)
        t = p.target("cc/m1", now)
        self.assertIsNotNone(t)
        self.assertEqual((t.pct_off, t.why), (84.5, "稳一点"))

    def test_expired_target_is_rooted_out(self):
        p = ai.Planner(dict(CFG), send=lambda c, m: '{"cc/m1": 84.5}')
        now = 1000.0
        p.refresh({"cc/m1": card()}, now, wait=True)
        self.assertIsNotNone(p.target("cc/m1", now + 1))
        self.assertIsNone(p.target("cc/m1", now + ai.TTL_SECONDS + 1))

    def test_refresh_is_rate_limited(self):
        calls = []

        def send(cfg, messages):
            calls.append(1)
            return '{"cc/m1": 84.5}'

        p = ai.Planner(dict(CFG), send=send)
        now = 1000.0
        p.refresh({"cc/m1": card()}, now, wait=True)
        p.refresh({"cc/m1": card()}, now + 5, wait=True)          # 太近，不问
        self.assertEqual(len(calls), 1)
        # 市场变了才会重问（"我的价"变了不算：那是 AI 自己刚改的）
        p.refresh({"cc/m1": card(ref=83.0)}, now + ai.REFRESH_SECONDS + 1, wait=True)
        self.assertEqual(len(calls), 2)

    def test_sales_noise_does_not_cause_a_new_question(self):
        """成交笔数 / 挂了几小时每拍都在涨：照它们重问，AI 会在两个价之间来回跳。

        2026-12-01 线上实测：同一个模型十分钟里 80% → 73% → 80% —— 每次"重问"
        都只是拿到了新的成交数字，市场其实一动没动。
        """
        calls = []

        def send(cfg, messages):
            calls.append(1)
            return '{"cc/m1": 84.5}'

        p = ai.Planner(dict(CFG), send=send)
        now = 1000.0
        p.refresh({"cc/m1": card(sales=3, per100=12.9)}, now, wait=True)
        p.refresh({"cc/m1": {**card(sales=9, per100=13.4), "hist": "80.0:9单/0.9h"}},
                  now + ai.REFRESH_SECONDS + 1, wait=True)
        self.assertEqual(len(calls), 1)                # 量级没变 -> 不重问
        # 从"有量"掉到"没量"：这才是新信息
        p.refresh({"cc/m1": card(sales=0, per100=0.0)},
                  now + 2 * (ai.REFRESH_SECONDS + 1), wait=True)
        self.assertEqual(len(calls), 2)

    def test_a_stuck_background_round_restarts_itself(self):
        """线上实测：后台那一轮卡死后 `busy` 一直是 true，四个小时再没问过一次。

        结果是所有行都回落到卖法档位（「AI 没有这一行的目标 · 按卖法」）。
        卡太久就要当成死了、重开一轮 —— 否则 AI 永远不会恢复。
        """
        calls = []

        def send(cfg, messages):
            calls.append(1)
            return '{"cc/m1": 84.5}'

        p = ai.Planner(dict(CFG), send=send)
        p._busy = True
        p._busy_since = 1000.0
        self.assertFalse(p.refresh({"cc/m1": card()}, 1000.0 + 60))       # 还没到点
        self.assertTrue(p.refresh({"cc/m1": card()},
                                  1000.0 + ai.STUCK_SECONDS + 1))         # 卡死了：重开

    def test_a_stale_round_is_discarded_after_the_watchdog_reopens(self):
        """看门狗重开新一轮之后，旧线程带回来的旧行情不能覆盖新目标。"""
        p = ai.Planner(dict(CFG))

        def send(cfg, messages):
            p._gen += 1                    # 模拟：这一轮期间看门狗把轮次号 +1
            return '{"cc/m1": 84.5}'

        p._send = send
        self.assertFalse(p.refresh({"cc/m1": card()}, 1000.0, wait=True))
        self.assertEqual(p.targets(1000.0), {})

    def test_unchanged_market_costs_nothing(self):
        calls = []

        def send(cfg, messages):
            calls.append(1)
            return '{"cc/m1": 84.5}'

        p = ai.Planner(dict(CFG), send=send)
        now = 1000.0
        p.refresh({"cc/m1": card()}, now, wait=True)
        for k in range(1, 6):                                     # 行情没变：只续期，不问
            self.assertTrue(p.refresh({"cc/m1": card()},
                                      now + k * (ai.REFRESH_SECONDS + 1), wait=True))
        self.assertEqual(len(calls), 1)
        self.assertIsNotNone(p.target("cc/m1", now + 5 * (ai.REFRESH_SECONDS + 1)))

    def test_failure_keeps_the_old_targets_and_backs_off(self):
        state = {"fail": False}

        def send(cfg, messages):
            if state["fail"]:
                raise RuntimeError("503")
            return '{"cc/m1": 84.5}'

        cards = {"cc/m1": card()}
        p = ai.Planner(dict(CFG), send=send)
        now = 1000.0
        p.refresh(cards, now, wait=True)
        state["fail"] = True
        cards["cc/m1"] = card(ref=83.0)          # 市场变了 -> 会重问 -> 这次失败
        self.assertFalse(p.refresh(cards, now + 200, wait=True))
        # 老目标还在（没到期就能继续用），错误被记下来
        self.assertIsNotNone(p.target("cc/m1", now + 200))
        self.assertIn("503", p.status()["error"])
        # 后退避：不会每拍都去打一个挂掉的接口
        self.assertFalse(p.due(now + 201))

    def test_no_usable_decision_counts_as_failure(self):
        p = ai.Planner(dict(CFG), send=lambda c, m: "我觉得还行")
        self.assertFalse(p.refresh({"cc/m1": card()}, 1000.0, wait=True))
        self.assertTrue(p.status()["error"])

    def test_disabled_never_calls_out(self):
        called = []
        p = ai.Planner({**CFG, "ai_enabled": False}, send=lambda c, m: called.append(1) or "")
        self.assertFalse(p.refresh({"cc/m1": card()}, 1000.0, wait=True))
        self.assertEqual(called, [])

    def test_large_round_is_split_into_batches(self):
        """51 个模型一次问会被输出长度截断（线上实测 finish_reason=length）—— 分批问。"""
        cards = {f"cc/m{i}": card(model=f"cc/m{i}") for i in range(20)}
        calls = []

        def send(cfg, messages):
            calls.append(1)
            text = messages[1]["content"]
            hit = [k for k in cards if k in text]
            return json.dumps({"decisions": [{"model": k, "pctOff": 80.0} for k in hit]})

        p = ai.Planner(dict(CFG), send=send)
        self.assertTrue(p.refresh(cards, 1000.0, wait=True))
        want = -(-len(cards) // ai.BATCH_SIZE)              # 分批数
        self.assertEqual(len(calls), want)
        self.assertEqual(len(p.targets(1000.0)), 20)

    def test_one_failed_batch_does_not_discard_the_others(self):
        """某一批超时，不该把前面几批已经拿到的目标一起丢掉。"""
        cards = {f"cc/m{i}": card(model=f"cc/m{i}") for i in range(20)}
        state = {"n": 0}

        def send(cfg, messages):
            state["n"] += 1
            if state["n"] == 1:
                raise RuntimeError("The read operation timed out")
            text = messages[1]["content"]
            hit = [k for k in cards if k in text]
            return json.dumps({"decisions": [{"model": k, "pctOff": 80.0} for k in hit]})

        p = ai.Planner(dict(CFG), send=send)
        self.assertTrue(p.refresh(cards, 1000.0, wait=True))
        self.assertEqual(len(p.targets(1000.0)), 20 - ai.BATCH_SIZE)
        self.assertIn("timed out", p.status()["error"])

    def test_missing_models_keep_their_previous_target(self):
        """模型这次漏答了几个：那些行保留上一次的目标，别在 AI 价 / 档位价之间来回跳。"""
        state = {"full": True}

        def send(cfg, messages):
            if state["full"]:
                return json.dumps({"decisions": [{"model": "cc/m1", "pctOff": 84.0},
                                                 {"model": "cc/m2", "pctOff": 86.0}]})
            return json.dumps({"decisions": [{"model": "cc/m1", "pctOff": 85.0}]})

        cards = {"cc/m1": card(), "cc/m2": card("cc/m2")}
        p = ai.Planner(dict(CFG), send=send)
        p.refresh(cards, 1000.0, wait=True)
        state["full"] = False
        # m1 的市场变了 -> 会重问（但它这次只答 m1）；m2 没变 -> 直接续期
        cards["cc/m1"] = card(ref=83.0)
        p.refresh(cards, 1000.0 + ai.REFRESH_SECONDS + 1, wait=True)
        self.assertEqual(p.target("cc/m1", 1200.0).pct_off, 85.0)
        self.assertEqual(p.target("cc/m2", 1200.0).pct_off, 86.0)

    def test_force_bypasses_interval_and_fingerprint(self):
        """「立即决策」：行情没变、刚问过，也要现在再问一次。"""
        calls = []

        def send(cfg, messages):
            calls.append(1)
            return '{"cc/m1": 84.5}'

        p = ai.Planner(dict(CFG), send=send)
        now = 1000.0
        p.refresh({"cc/m1": card()}, now, wait=True)
        p.refresh({"cc/m1": card()}, now + 1, wait=True)          # 太近 + 没变 -> 不问
        self.assertEqual(len(calls), 1)
        self.assertTrue(p.refresh({"cc/m1": card()}, now + 2, wait=True, force=True))
        self.assertEqual(len(calls), 2)                            # 强制就再问

    def test_panel_roundtrips_through_json(self):
        p = ai.Planner(dict(CFG), send=lambda c, m: '{"cc/m1": 84.5}')
        p.refresh({"cc/m1": card()}, 1000.0, wait=True)
        panel = json.loads(json.dumps(p.panel()))
        q = ai.Planner(dict(CFG))
        q.load(panel)
        self.assertEqual(q.target("cc/m1", 1001.0).pct_off, 84.5)


class TestThinking(unittest.TestCase):
    """思考等级：关闭发 thinking.type=disabled，低/中/高发 reasoning_effort。"""

    def test_mapping(self):
        self.assertEqual(ai.thinking_fields({}), {})
        self.assertEqual(ai.thinking_fields({"ai_thinking": "default"}), {})
        self.assertEqual(ai.thinking_fields({"ai_thinking": "off"}),
                         {"thinking": {"type": "disabled"}})
        self.assertEqual(ai.thinking_fields({"ai_thinking": "low"}), {"reasoning_effort": "low"})
        self.assertEqual(ai.thinking_fields({"ai_thinking": "HIGH"}), {"reasoning_effort": "high"})

    def test_payload_carries_the_level(self):
        seen = []

        def fake(method, url, headers=None, data=None, **kw):
            seen.append(json.loads(data))
            return 200, json.dumps({"choices": [{"message": {"content": '{"cc/m1": 84}'}}]}).encode(), {}, None

        with mock.patch.object(ai, "http_request", fake):
            ai.call({**CFG, "ai_thinking": "off"}, [{"role": "user", "content": "x"}])
            ai.call({**CFG, "ai_thinking": "medium"}, [{"role": "user", "content": "x"}])
        self.assertEqual(seen[0]["thinking"], {"type": "disabled"})
        self.assertEqual(seen[1]["reasoning_effort"], "medium")

    def test_a_timeout_says_how_long_it_waited(self):
        """线上告警里只有一句 The read operation timed out，看不出等了多久、该怎么调。"""
        def fake(method, url, headers=None, data=None, **kw):
            return 0, b"", {}, socket.timeout("The read operation timed out")

        with mock.patch.object(ai, "http_request", fake):
            with self.assertRaises(RuntimeError) as ctx:
                ai.call({**CFG, "ai_thinking": "off"}, [{"role": "user", "content": "x"}])
        msg = str(ctx.exception)
        self.assertIn("超时", msg)
        self.assertIn(str(ai.TIMEOUT_SECONDS), msg)

    def test_unsupported_field_is_dropped_and_retried(self):
        """接口不认 thinking 字段会 400 —— 去掉再试一次，绝不能因此用不了 AI。"""
        bodies = []

        def fake(method, url, headers=None, data=None, **kw):
            body = json.loads(data)
            bodies.append(body)
            if "thinking" in body:
                return 400, b'{"error":"unknown field thinking"}', {}, None
            return 200, json.dumps({"choices": [{"message": {"content": '{"cc/m1": 84}'}}]}).encode(), {}, None

        with mock.patch.object(ai, "http_request", fake):
            out = ai.call({**CFG, "ai_thinking": "off"}, [{"role": "user", "content": "x"}])
        self.assertIn("cc/m1", out)
        self.assertEqual(len(bodies), 2)
        self.assertNotIn("thinking", bodies[1])


    def test_truncated_thinking_is_retried_without_thinking(self):
        """思考把输出预算吃光（finish=length，正文里没有 JSON）-> 关掉思考重问一次。

        线上实测（2026-12-01 09:11）：thinking=high 时一整批的思考就能超 4096 token，
        正文一个字还没写，用户看到的就是"返回里没有可用的决策"。
        """
        bodies = []

        def fake(method, url, headers=None, data=None, **kw):
            body = json.loads(data)
            bodies.append(body)
            if (body.get("thinking") or {}).get("type") == "disabled":
                return 200, json.dumps({"choices": [{
                    "finish_reason": "stop",
                    "message": {"content": '{"decisions":[{"model":"cc/m1","pctOff":84}]}'},
                }]}).encode(), {}, None
            return 200, json.dumps({"choices": [{
                "finish_reason": "length",
                "message": {"content": "",
                            "reasoning_content": "We need answer JSON only. Need reason carefully..."},
            }]}).encode(), {}, None

        with mock.patch.object(ai, "http_request", fake):
            out = ai.call({**CFG, "ai_thinking": "high"}, [{"role": "user", "content": "x"}])
        self.assertIn("decisions", out)
        self.assertEqual(len(bodies), 2)
        self.assertEqual(bodies[1]["thinking"], {"type": "disabled"})

    def test_thinking_already_off_is_not_retried(self):
        bodies = []

        def fake(method, url, headers=None, data=None, **kw):
            bodies.append(json.loads(data))
            return 200, json.dumps({"choices": [{
                "finish_reason": "stop", "message": {"content": "没有 JSON"}}]}).encode(), {}, None

        with mock.patch.object(ai, "http_request", fake):
            out = ai.call({**CFG, "ai_thinking": "off"}, [{"role": "user", "content": "x"}])
        self.assertEqual(out, "没有 JSON")
        self.assertEqual(len(bodies), 1)                 # 已经关着思考了，不再重试

    def test_unusable_detection(self):
        self.assertTrue(ai._unusable("", "stop"))
        self.assertTrue(ai._unusable("We need answer JSON only…", "length"))
        self.assertTrue(ai._unusable("好的，这就给", "stop"))
        self.assertFalse(ai._unusable('{"cc/m1": 84}', "stop"))
        self.assertFalse(ai._unusable('{"decisions":[{"model":"a","pctOff":84}]}', "length"))


class TestNoFighting(unittest.TestCase):
    """两条价格来源不能对着拉：AI 的目标说了算，直到它真的失效。"""

    def planner(self, calls=None):
        def send(cfg, messages):
            if calls is not None:
                calls.append(messages)
            return '{"cc/m1": 84.5}'
        return ai.Planner(dict(CFG), send=send)

    def test_my_own_price_does_not_trigger_a_new_ask(self):
        """AI 把价定到 84.5 之后，"我的价"变了 —— 市场没变就不该再问一次。"""
        calls = []
        p = self.planner(calls)
        now = 1000.0
        p.refresh({"cc/m1": card(my=81.4)}, now, wait=True)
        p.refresh({"cc/m1": card(my=84.5)}, now + ai.REFRESH_SECONDS + 1, wait=True)
        self.assertEqual(len(calls), 1)

    def test_market_change_still_triggers_a_new_ask(self):
        calls = []
        p = self.planner(calls)
        now = 1000.0
        p.refresh({"cc/m1": card()}, now, wait=True)
        p.refresh({"cc/m1": card(ref=83.0, ref_units=120)},
                  now + ai.REFRESH_SECONDS + 1, wait=True)
        self.assertEqual(len(calls), 2)

    def test_target_outlives_a_couple_of_failed_rounds(self):
        """问失败一两次不该让价格立刻跳回档位（那正是"定了又被拉回来"）。"""
        p = self.planner()
        now = 1000.0
        p.refresh({"cc/m1": card()}, now, wait=True)
        self.assertIsNotNone(p.target("cc/m1", now + 5 * ai.REFRESH_SECONDS))

    def test_degraded_flag_says_the_ai_is_unreachable(self):
        p = self.planner()
        now = 1000.0
        p.refresh({"cc/m1": card()}, now, wait=True)
        self.assertFalse(p.status(now + ai.DEGRADE_SECONDS - 1)["degraded"])
        self.assertTrue(p.status(now + ai.DEGRADE_SECONDS + 1)["degraded"])
        # 但目标本身还在（价格不会立刻回到档位）
        self.assertIsNotNone(p.target("cc/m1", now + ai.DEGRADE_SECONDS + 1))


class TestControlUsesAI(unittest.TestCase):
    """AI 只换锚点。护栏（折扣范围 / 不领跌 / 手动锁）必须照样管得住。"""

    def go(self, facts=None, params=None, ai_target=None):
        facts = facts or make_facts(official=10.0, my_pct=80.0,
                                    book=((2.0, 5), (1.8, 20), (1.6, 3)), my_live=1)
        return decide(facts, make_est(facts.model),
                      params or resolve({"strategy": "steady"}, "cc/m1"), ai=ai_target)

    def test_ai_sets_the_anchor(self):
        d = self.go(ai_target=(92.0, "对手多"))
        self.assertEqual(d.action, SET)
        self.assertEqual(d.target_pct_off, 92.0)
        self.assertEqual(d.ai_pct_off, 92.0)
        self.assertEqual(d.ai_note, "对手多")

    def test_without_ai_the_ladder_decides(self):
        d = self.go()
        self.assertIsNone(d.ai_pct_off)
        self.assertNotEqual(d.target_pct_off, 92.0)

    def test_ai_cannot_break_the_discount_range(self):
        d = self.go(params=resolve({"max_pct_off": 90.0}, "cc/m1"), ai_target=(99.9, "更便宜"))
        self.assertLessEqual(d.target_pct_off, 90.0)
        self.assertEqual(d.ai_pct_off, 90.0)     # 夹到上限，但仍然是"用了 AI"

    def test_ai_cannot_lead_a_price_drop(self):
        """市场最低价就在我这个价上时，AI 也不能领着往下让（不领跌是硬规则）。"""
        facts = make_facts(official=10.0, my_pct=80.0, book=((2.0, 8),), my_live=1)
        d = decide(facts, make_est(facts.model), resolve({"strategy": "steady"}, "cc/m1"),
                   ai=(92.0, "想多卖点"))
        self.assertEqual(d.action, HOLD)
        self.assertEqual(d.reason, Reason.HOLD_LEADING)

    def test_ai_cannot_override_a_manual_lock(self):
        facts = make_facts(official=10.0, my_pct=80.0, book=((2.0, 5), (1.8, 20)), my_live=1)
        facts.manual_pct = 80.0
        facts.manual_until = time.time() + 600
        d = decide(facts, make_est(facts.model), resolve({}, "cc/m1"), ai=(70.0, "抬价"))
        self.assertEqual(d.action, HOLD)
        self.assertEqual(d.reason, Reason.HOLD_MANUAL)

    def test_no_competition_still_holds(self):
        facts = make_facts(official=10.0, my_pct=80.0, book=((2.0, 1),), my_live=1)
        d = decide(facts, make_est(facts.model), resolve({}, "cc/m1"), ai=(90.0, "x"))
        self.assertEqual(d.action, HOLD)
        self.assertEqual(d.reason, Reason.HOLD_NO_COMPETITION)

    def test_reason_says_whose_decision_it_is(self):
        """AI 有目标时，原因不能再说成「「稳价」档已对齐」—— 用户会以为档位还在生效。

        2026-12-01 线上：行里同时显示「「稳价」档已对齐：81.4% 就是锚点」和
        「（AI：有成交）」，用户问「到底谁的决策说了算」。
        """
        d = self.go(ai_target=(80.0, "有成交"))
        self.assertEqual(d.reason, Reason.HOLD_AT_TARGET)
        self.assertIn("AI 目标 80%", d.reason_text)
        self.assertNotIn("稳价", d.reason_text)

    def test_reason_without_ai_names_the_strategy(self):
        facts = make_facts(official=10.0, my_pct=80.0, book=((2.0, 8),), my_live=1)
        d = decide(facts, make_est(facts.model), resolve({"strategy": "steady"}, "cc/m1"))
        self.assertEqual(d.reason, Reason.HOLD_AT_TARGET)
        self.assertIn("「稳价」档", d.reason_text)
        self.assertNotIn("AI", d.reason_text)

    def test_blocked_ai_target_says_what_blocked_it(self):
        """被护栏拦下时要直说：AI 想降到哪、被哪条护栏挡住。"""
        facts = make_facts(official=10.0, my_pct=80.0, book=((2.0, 8),), my_live=1)
        d = decide(facts, make_est(facts.model), resolve({"strategy": "steady"}, "cc/m1"),
                   ai=(92.0, "想多卖点"))
        self.assertEqual(d.reason, Reason.HOLD_LEADING)
        self.assertIn("AI 想降到", d.reason_text)
        self.assertIn("不领跌", d.reason_text)

    def test_action_reason_names_the_ai_target_too(self):
        """真正改价那一行也必须说是 AI 定的，不能又变回「按档位抬价」。"""
        facts = make_facts(official=10.0, my_pct=85.0, book=((2.0, 30),), my_live=1)
        d = decide(facts, make_est(facts.model), resolve({"strategy": "steady"}, "cc/m1"),
                   ai=(80.0, "抬回主力"))
        self.assertEqual(d.action, SET)
        self.assertIn("AI 目标 80%", d.reason_text)
        self.assertNotIn("档", d.reason_text)


class TestEngineUsesAI(unittest.TestCase):
    """整轮里：第一拍喂数据、第二拍起用 AI 目标；AI 挂了就按档位跑。"""

    CFG = {"dry_run": True, "cooldown_seconds_per_model": 0, "verify_writes": False,
           "ai_enabled": True, "ai_api_key": "sk-test", "ai_model": "m",
           "ai_base_url": "https://x/v1", "ai_prompt": "保住利润"}

    def make(self, send):
        import inferhub_pricer as ih
        from tests.fake_platform import FakeHub
        from tests.test_engine import asks, card, pool, row
        hub = FakeHub(market={}, cards=[card([[2.0, 1], [1.9, 20]])],
                      pool=pool(), asks=asks(rows=[row(pct=80.0)]))
        eng = ih.Engine(hub, dict(self.CFG), {}, ih.Log(None, verbose=False),
                        planner=ai.Planner(dict(self.CFG), send=send))
        return hub, eng

    def test_second_round_follows_the_ai_target(self):
        seen = []

        def send(cfg, messages):
            seen.append(messages)
            return '{"decisions":[{"model":"cc/m1","pctOff":77.0,"why":"对手多"}]}'

        hub, eng = self.make(send)
        first = eng.run(live=False)
        self.assertEqual(seen, [], "第一拍还没有行情卡片，不该问")
        self.assertIsNone(first.rows[0].ai_pct_off)        # 第一拍还没有目标
        self.assertIn("AI 没有这一行的目标", first.rows[0].reason_text)   # 说清现在按卖法

        second = eng.run(live=False)
        self.assertTrue(seen, "第二拍该把上一拍的行情喂给大模型")
        prompt = json.dumps(seen[0], ensure_ascii=False)
        self.assertIn("个号", prompt)                 # 我这一档挂了多少个号
        self.assertIn("每100个号", prompt)            # 成交按挂单量折算
        row2 = second.rows[0]
        self.assertEqual(row2.ai_pct_off, 77.0)
        self.assertEqual(row2.ai_note, "对手多")
        self.assertEqual(row2.anchor_pct_off, 77.0)
        self.assertIn("AI", row2.reason_text)

    def test_a_dead_model_falls_back_to_the_ladder(self):
        def send(cfg, messages):
            raise RuntimeError("连不上")

        hub, eng = self.make(send)
        eng.run(live=False)
        second = eng.run(live=False)
        row2 = second.rows[0]
        self.assertIsNone(row2.ai_pct_off)                  # 没目标 = 用档位
        self.assertIsNotNone(row2.anchor_pct_off)
        self.assertIn(row2.action, ("set", "hold"))         # 照常跑，没停售


if __name__ == "__main__":
    unittest.main()
