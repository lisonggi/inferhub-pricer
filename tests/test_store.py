# -*- coding: utf-8 -*-
"""跨轮记录（store）的规格测试。

以前 state.json 是九个无主命名空间：`supply.slots` / `supply.swap` / `supply.zero` /
`supply.nobook` / `models` / `recheck` / `paused` …，形状靠约定、过期规则散在三个文件里
（`NOBOOK_TTL` / `SWAP_TTL` / `SLOT_TTL`），引擎里十几处 `setdefault(...).get(...)`。

现在每条记录都是一个有名字的类型，自己知道：怎么序列化、什么时候过期、怎么读。

接口（seam）：
    Store(state)
        .slot(model, now) / .put_slot(rec) / .drop_slot(model)
        .swap(model, now) / .put_swap(rec) / .drop_swap(model)
        .zero(model) / .bump_zero(model, now) / .drop_zero(model)
        .nobook(model, now) / .put_nobook(rec)
        .model(model) / .put_model(rec) / .verify_ok(model) / .verify_failed(model, now)
        .recheck(slug) / .put_recheck(rec)
        .prune(now) -> 清掉多少条过期记录
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from inferhub_pricer import sensing
from inferhub_pricer.store import (NOBOOK_TTL, Ledger, ModelRecord, NobookRecord,
                                   RecheckRecord, SlotRecord, Store, SwapRecord)

NOW = 1_700_000_000.0


class TestSlotRecord(unittest.TestCase):
    def test_roundtrip(self):
        rec = SlotRecord(model="cc/m1", k=5, tier_units=31, since=NOW, method="swap")
        self.assertEqual(SlotRecord.from_dict("cc/m1", rec.to_dict()), rec)

    def test_fresh_then_stale_then_gone(self):
        rec = SlotRecord(model="cc/m1", k=5, tier_units=31, since=NOW, method="swap")
        self.assertFalse(rec.stale(NOW + 60))
        self.assertTrue(rec.stale(NOW + sensing.SLOT_TTL + 1))     # 陈旧：只标记，继续用
        self.assertFalse(rec.expired(NOW + sensing.SLOT_TTL + 1))
        self.assertTrue(rec.expired(NOW + sensing.SLOT_MAX_TTL + 1))   # 太旧：彻底不采信

    def test_zero_supply_is_a_real_value_not_missing(self):
        rec = SlotRecord(model="cc/m1", k=0, tier_units=0, since=NOW, method="swap-zero")
        self.assertEqual(rec.to_dict()["k"], 0)
        self.assertEqual(SlotRecord.from_dict("cc/m1", rec.to_dict()).k, 0)

    def test_missing_dict_is_none(self):
        self.assertIsNone(SlotRecord.from_dict("cc/m1", None))


class TestSwapRecord(unittest.TestCase):
    def test_roundtrip(self):
        rec = SwapRecord(model="cc/m1", p0=2.0, p1=1.9, c00=5, c10=0, since=NOW)
        self.assertEqual(SwapRecord.from_dict("cc/m1", rec.to_dict()), rec)

    def test_too_early_to_look(self):
        """公开簿要 40~60 秒才刷新 —— 太早读会把自己的改价读成"对手跑了"。"""
        rec = SwapRecord(model="cc/m1", p0=2.0, p1=1.9, c00=5, c10=0, since=NOW)
        self.assertFalse(rec.readable(NOW + 10))

    def test_readable_then_expired(self):
        rec = SwapRecord(model="cc/m1", p0=2.0, p1=1.9, c00=5, c10=0, since=NOW)
        self.assertTrue(rec.readable(NOW + sensing.SWAP_MIN_AGE + 1))
        self.assertFalse(rec.expired(NOW + sensing.SWAP_MIN_AGE + 1))
        self.assertTrue(rec.expired(NOW + sensing.SWAP_TTL + 1))


class TestZeroStrikes(unittest.TestCase):
    def test_needs_three_strikes(self):
        """k=0 与"簿还没刷新"表现一样，所以连续攒够才敢认 0。"""
        z = ZeroStrikesOf()
        self.assertEqual(z.bump(), 1)
        self.assertFalse(z.reached())
        self.assertEqual(z.bump(), 2)
        self.assertEqual(z.bump(), 3)
        self.assertTrue(z.reached())


class ZeroStrikesOf:
    """用一个真 Store 驱动 ZeroStrikes（它就是 store 内部那点记忆）。"""

    def __init__(self):
        self.store = Store({})
        self.now = NOW

    def bump(self):
        self.now += 10
        return self.store.bump_zero("cc/m1", self.now)

    def reached(self):
        return self.store.zero("cc/m1") >= sensing.SLOT_ZERO_STRIKES


class TestNobookRecord(unittest.TestCase):
    def test_roundtrip(self):
        rec = NobookRecord(model="cc/m1", on=True, streak=2, since=NOW)
        self.assertEqual(NobookRecord.from_dict("cc/m1", rec.to_dict()), rec)

    def test_always_returns_a_record_so_callers_need_no_none_checks(self):
        rec = Store({}).nobook("cc/m1", NOW)
        self.assertFalse(rec.on)
        self.assertEqual(rec.streak, 0)

    def test_expires_back_to_normal(self):
        """太久没确认过 -> 退回正常比价（不能永远记着"簿里没我"）。"""
        state = {"supply": {"nobook": {"cc/m1": {"on": True, "streak": 7, "ts": NOW}}}}
        store = Store(state)
        self.assertTrue(store.nobook("cc/m1", NOW + 60).on)
        late = store.nobook("cc/m1", NOW + NOBOOK_TTL + 1)
        self.assertFalse(late.on)
        self.assertEqual(late.streak, 0)


class TestModelRecord(unittest.TestCase):
    def test_roundtrip(self):
        rec = ModelRecord(model="cc/m1", pct_off=94.3, price=0.57, since=NOW,
                          reason="match", slug="cc", uuid="u-1")
        self.assertEqual(ModelRecord.from_dict("cc/m1", rec.to_dict()), rec)

    def test_price_may_be_unknown(self):
        rec = ModelRecord(model="cc/m1", pct_off=94.3, price=None, since=NOW,
                          reason="manual", slug="cc", uuid="u-1")
        self.assertIsNone(ModelRecord.from_dict("cc/m1", rec.to_dict()).price)

    def test_cooldown(self):
        rec = ModelRecord(model="cc/m1", pct_off=94.3, price=0.57, since=NOW,
                          reason="match", slug="cc", uuid="u-1")
        self.assertEqual(rec.cooldown_left(NOW + 10, 60), 50)
        self.assertEqual(rec.cooldown_left(NOW + 70, 60), 0)

    def test_verify_failure_clears_the_cooldown(self):
        """平台没收下这次改价 -> 下一轮别被冷却挡住（ts 归零），并留下标记。"""
        store = Store({"models": {"cc/m1": {"pct_off": 94.3, "price": 0.57, "ts": NOW,
                                           "reason": "match", "slug": "cc", "uuid": "u-1"}}})
        store.verify_failed("cc/m1", NOW + 5)
        rec = store.model("cc/m1")
        self.assertEqual(rec.since, 0.0)
        self.assertEqual(rec.verify_fail, NOW + 5)
        store.verify_ok("cc/m1")
        self.assertIsNone(store.model("cc/m1").verify_fail)


class TestRecheckRecord(unittest.TestCase):
    def test_backoff_doubles_while_idle(self):
        """连续空转就退避：30 分钟 -> 1 小时 -> 2 小时（最多 4 倍）。"""
        self.assertEqual(RecheckRecord("cc", NOW, "recoverable", 0, 0, 0).every(30), 30 * 60)
        self.assertEqual(RecheckRecord("cc", NOW, "recoverable", 0, 0, 1).every(30), 60 * 60)
        self.assertEqual(RecheckRecord("cc", NOW, "recoverable", 0, 0, 2).every(30), 120 * 60)
        self.assertEqual(RecheckRecord("cc", NOW, "recoverable", 0, 0, 9).every(30), 120 * 60)

    def test_idle_increments_when_nothing_recovered(self):
        rec = RecheckRecord("cc", NOW, "recoverable", 10, 0, 2)
        self.assertEqual(rec.next(recovered=0, probed=10, ts=NOW + 1).idle, 3)
        self.assertEqual(rec.next(recovered=3, probed=10, ts=NOW + 1).idle, 0)

    def test_roundtrip(self):
        rec = RecheckRecord("cc", NOW, "recoverable", 10, 3, 0)
        self.assertEqual(RecheckRecord.from_dict("cc", rec.to_dict()), rec)


class TestStore(unittest.TestCase):
    def test_reads_what_it_writes(self):
        store = Store({})
        store.put_slot(SlotRecord("cc/m1", 5, 31, NOW, "swap"))
        store.put_swap(SwapRecord("cc/m1", 2.0, 1.9, 5, 0, NOW))
        self.assertEqual(store.slot("cc/m1", NOW).k, 5)
        self.assertEqual(store.swap("cc/m1", NOW).p0, 2.0)

    def test_expired_swap_is_dropped_on_read(self):
        state = {"supply": {"swap": {"cc/m1": {"p0": 2.0, "p1": 1.9, "c00": 5, "c10": 0,
                                              "ts": NOW}}}}
        store = Store(state)
        self.assertIsNone(store.swap("cc/m1", NOW + sensing.SWAP_TTL + 1))
        self.assertNotIn("cc/m1", state["supply"]["swap"])     # 顺手清掉

    def test_prune_reports_what_it_cleaned(self):
        state = {"supply": {"swap": {"a": {"p0": 1, "p1": 2, "c00": 1, "c10": 0,
                                           "ts": NOW - sensing.SWAP_TTL - 1}},
                            "slots": {"b": {"k": 1, "cnt": 1, "ts": NOW - sensing.SLOT_MAX_TTL - 1}}},
                 "models": {}}
        store = Store(state)
        self.assertEqual(store.prune(NOW), 2)
        self.assertEqual(state["supply"]["swap"], {})
        self.assertEqual(state["supply"]["slots"], {})

    def test_prune_keeps_fresh_records(self):
        state = {"supply": {"swap": {"a": {"p0": 1, "p1": 2, "c00": 1, "c10": 0, "ts": NOW}}}}
        self.assertEqual(Store(state).prune(NOW + 5), 0)

    def test_namespaces_are_created_lazily(self):
        state: dict = {}
        Store(state).put_slot(SlotRecord("cc/m1", 5, 31, NOW, "swap"))
        self.assertEqual(state["supply"]["slots"]["cc/m1"]["k"], 5)

    def test_tolerates_corrupt_state(self):
        """state.json 被手改坏也不能让一轮直接崩。"""
        store = Store({"supply": "oops", "models": [1, 2], "recheck": None})
        self.assertIsNone(store.slot("cc/m1", NOW))
        self.assertIsNone(store.model("cc/m1"))
        self.assertIsNone(store.recheck("cc"))


class TestLedger(unittest.TestCase):
    """成交流水：平台没有"这个模型还能不能卖动"的字段，只有流水。"""

    def test_add_keeps_last_time_per_model_and_counts(self):
        led = Ledger()
        led.add(100.0, "cc/m1")
        led.add(50.0, "cc/m2")
        led.add(120.0, "cc/m1")
        self.assertEqual(led.by_model["cc/m1"], 120.0)     # 最后一次成交（取 max）
        self.assertEqual(led.counts["cc/m1"], 2)
        self.assertEqual(led.counts["cc/m2"], 1)
        self.assertEqual(led.watermark, 120.0)

    def test_trim_keeps_the_newest(self):
        led = Ledger()
        for i in range(10):
            led.add(float(i), "cc/m1")
        led.trim(3)
        self.assertEqual([int(t) for t, _ in led.recent], [7, 8, 9])

    def test_window_counts_only_recent_sales(self):
        led = Ledger()
        led.add(100.0, "cc/m1")
        led.add(190.0, "cc/m1")
        self.assertEqual(led.window(200.0, 60), {"cc/m1": 1})

    def test_keeps_the_historical_key_names(self):
        """换布局会让线上已有的几万条流水作废（水位归零 -> 重复计数）。"""
        # 老的四个键一个没动（线上几万条流水仍在），新加的是：按 id 去重 / 按模型累计收入 / 起点
        self.assertEqual(sorted(Ledger().to_dict()),
                         ["sales", "sales_amounts", "sales_count", "sales_last_id",
                          "sales_recent", "sales_since", "sales_watermark"])

    def test_roundtrip(self):
        led = Ledger()
        led.add(100.0, "cc/m1")
        led.add(120.0, "cc/m2")
        back = Ledger.from_dict(led.to_dict())
        self.assertEqual(back.to_dict(), led.to_dict())

    def test_store_puts_it_alongside_supply_records(self):
        state = {"supply": {"slots": {"cc/m1": {"k": 5, "cnt": 31, "ts": NOW, "method": "swap"}}}}
        store = Store(state)
        led = store.ledger()
        led.add(NOW, "cc/m1")
        store.put_ledger(led)
        self.assertEqual(state["supply"]["slots"]["cc/m1"]["k"], 5)      # 别的记录没被冲掉
        self.assertEqual(Store(state).ledger().counts["cc/m1"], 1)

    def test_corrupt_ledger_degrades_to_empty(self):
        self.assertEqual(Store({"supply": {"sales": "nope"}}).ledger().counts, {})


class TestRound(unittest.TestCase):
    def test_round_counter_increments(self):
        store = Store({})
        self.assertEqual(store.round_no(), 0)
        self.assertEqual(store.bump_round(), 1)
        self.assertEqual(store.bump_round(), 2)

    def test_market_cache_roundtrip(self):
        store = Store({})
        store.put_market_cache({"models": [1]})
        self.assertEqual(Store(store.state).market_cache(), {"models": [1]})
        self.assertEqual(Store({}).market_cache(), {})


if __name__ == "__main__":
    unittest.main(verbosity=2)
