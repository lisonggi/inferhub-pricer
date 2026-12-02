# -*- coding: utf-8 -*-
"""跨轮记录（store）的规格测试。

每条记录都是一个有名字的类型，自己知道：怎么序列化、什么时候过期、怎么读。

接口（seam）：
    Store(state)
        .model(model) / .put_model(rec) / .verify_ok(model) / .verify_failed(model, now)
        .manual(model, now) / .put_manual(rec) / .drop_manual(model) / .drop_all_manual()
        .recheck(slug) / .put_recheck(rec)
        .ledger() / .put_ledger(led)
        .prune(now) -> 清掉多少条过期记录（含老版本供给实测残留）
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from inferhub_pricer.store import (Ledger, MANUAL_LOCK_SECONDS, ManualRecord,   # noqa: E402
                                   ModelRecord, RecheckRecord, Store)

NOW = 1_700_000_000.0


class TestModelRecord(unittest.TestCase):
    def test_roundtrip(self):
        rec = ModelRecord(model="cc/m1", pct_off=94.3, price=0.57, since=NOW,
                          reason="match", slug="cc", uuid="u-1")
        self.assertEqual(ModelRecord.from_dict("cc/m1", rec.to_dict()), rec)

    def test_price_may_be_unknown(self):
        rec = ModelRecord(model="cc/m1", pct_off=94.3, price=None, since=NOW,
                          reason="manual", slug="cc", uuid="u-1")
        self.assertIsNone(ModelRecord.from_dict("cc/m1", rec.to_dict()).price)

    def test_recent_prices_survive_a_roundtrip(self):
        """额度抽干时簿里还是我上一轮的价 —— 要记住最近几个价才认得出那一档。"""
        rec = ModelRecord(model="cc/m1", pct_off=94.3, price=0.57, since=NOW,
                          reason="match", slug="cc", uuid="u-1",
                          prev_pcts=(81.4, 81.1))
        back = ModelRecord.from_dict("cc/m1", rec.to_dict())
        self.assertEqual(back.prev_pcts, (81.4, 81.1))
        self.assertEqual(back, rec)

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


class TestManualRecord(unittest.TestCase):
    def test_roundtrip_and_expiry(self):
        rec = ManualRecord(model="cc/m1", pct_off=94.3, since=NOW,
                           until=NOW + MANUAL_LOCK_SECONDS)
        self.assertEqual(ManualRecord.from_dict("cc/m1", rec.to_dict()), rec)
        self.assertFalse(rec.expired(NOW + 60))
        self.assertTrue(rec.expired(NOW + MANUAL_LOCK_SECONDS + 1))

    def test_store_drops_it_when_expired(self):
        state = {"manual": {"cc/m1": {"pct": 94.3, "ts": NOW, "until": NOW + 60}}}
        store = Store(state)
        self.assertIsNotNone(store.manual("cc/m1", NOW + 10))
        self.assertIsNone(store.manual("cc/m1", NOW + 61))
        self.assertNotIn("cc/m1", state["manual"], "过期就顺手清掉")

    def test_drop_all(self):
        store = Store({"manual": {"a": {"pct": 1.0}, "b": {"pct": 2.0}}})
        self.assertEqual(store.drop_all_manual(), 2)
        self.assertEqual(store.state["manual"], {})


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
    def test_prune_cleans_legacy_supply_records(self):
        state = {"supply": {"slots": {"a": {"k": 1}}, "swap": {"a": {"p0": 1}},
                            "zero": {"a": {"n": 1}}, "nobook": {"a": {"on": True}},
                            "sales": {"cc/m1": 1.0}}}
        store = Store(state)
        self.assertEqual(store.prune(NOW), 4)
        self.assertEqual(sorted(state["supply"]), ["sales"], "成交流水必须留着")

    def test_prune_drops_expired_manual_locks(self):
        state = {"manual": {"a": {"pct": 1.0, "ts": NOW, "until": NOW + 10}}}
        self.assertEqual(Store(state).prune(NOW + 60), 1)
        self.assertEqual(state["manual"], {})

    def test_namespaces_are_created_lazily(self):
        state: dict = {}
        Store(state).put_model(ModelRecord("cc/m1", pct_off=94.3, since=NOW))
        self.assertEqual(state["models"]["cc/m1"]["pct_off"], 94.3)

    def test_tolerates_corrupt_state(self):
        """state.json 被手改坏也不能让一轮直接崩。"""
        store = Store({"supply": "oops", "models": [1, 2], "recheck": None, "manual": "x"})
        self.assertIsNone(store.model("cc/m1"))
        self.assertIsNone(store.recheck("cc"))
        self.assertIsNone(store.manual("cc/m1", NOW))
        self.assertEqual(store.ledger().counts, {})


class TestLedger(unittest.TestCase):
    """成交流水：平台没有"这个模型最近卖得怎么样"的字段，只有流水。"""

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
        self.assertEqual(sorted(Ledger().to_dict()),
                         ["sales", "sales_amounts", "sales_count", "sales_last_id",
                          "sales_recent", "sales_since", "sales_watermark"])

    def test_roundtrip(self):
        led = Ledger()
        led.add(100.0, "cc/m1")
        led.add(120.0, "cc/m2")
        back = Ledger.from_dict(led.to_dict())
        self.assertEqual(back.to_dict(), led.to_dict())

    def test_store_puts_it_alongside_other_records(self):
        state = {"models": {"cc/m1": {"pct_off": 94.3, "ts": NOW}}}
        store = Store(state)
        led = store.ledger()
        led.add(NOW, "cc/m1")
        store.put_ledger(led)
        self.assertEqual(state["models"]["cc/m1"]["pct_off"], 94.3)      # 别的记录没被冲掉
        self.assertEqual(Store(state).ledger().counts["cc/m1"], 1)

    def test_corrupt_ledger_degrades_to_empty(self):
        self.assertEqual(Store({"supply": {"sales": "nope"}}).ledger().counts, {})


class TestListed(unittest.TestCase):
    """每个模型"真被平台挂出去几个号"是一个**按模型的测量值**（2026-12-02 实测：
    同一个上游 305 个在售号，deepseek-v4.1-flash 挂 305 家、kimi-k3.1-pro 只挂 214 家）。
    平台没有这个字段，只能量；量到了就记在这里，下一拍扣自己用它当 k。"""

    def test_note_listed_builds_a_record_when_there_is_none(self):
        store = Store({})
        store.note_listed("cc/m1", 214, NOW, slug="cc", uuid="u-1")
        rec = store.model("cc/m1")
        self.assertIsNotNone(rec)
        self.assertEqual(rec.listed, 214)
        self.assertEqual(rec.listed_at, NOW)
        self.assertIsNone(rec.pct_off, "测量值不是写价记录，别伪造一个价")

    def test_note_listed_keeps_the_price_record(self):
        store = Store({})
        store.put_model(ModelRecord(model="cc/m1", pct_off=67.8, price=0.05, since=NOW,
                                    reason="match", slug="cc", uuid="u-1"))
        store.note_listed("cc/m1", 305, NOW + 5)
        rec = store.model("cc/m1")
        self.assertEqual((rec.pct_off, rec.listed), (67.8, 305))
        self.assertEqual(rec.since, NOW, "不许动手动价记的时间戳（冷却靠它）")

    def test_listed_survives_a_state_roundtrip(self):
        store = Store({})
        store.note_listed("cc/m1", 305, NOW)
        again = Store(store.state).model("cc/m1")
        self.assertEqual(again.listed, 305)
        self.assertEqual(again.listed_at, NOW)

    def test_negative_or_missing_measurement_is_ignored(self):
        store = Store({})
        store.note_listed("cc/m1", None, NOW)
        store.note_listed("cc/m1", -3, NOW)
        self.assertIsNone(store.model("cc/m1"))

    def test_writing_a_price_does_not_wipe_the_measurement(self):
        """最容易踩的坑：改一次价就把好不容易量到的数清零。

        `writer.apply` 和手动改价都是**整条重写** ModelRecord，里面不带 `listed`。
        没有这条保护，改一次价界面上的「挂出去」就全变回「还没量到」。
        """
        store = Store({})
        store.note_listed("cc/m1", 248, NOW, live=302)
        # writer.apply 的那条路：全新记录、不含 listed
        store.put_model(ModelRecord(model="cc/m1", pct_off=67.8, price=0.05, since=NOW,
                                    reason="match", slug="cc", uuid="u-1", tier=226))
        rec = store.model("cc/m1")
        self.assertEqual((rec.pct_off, rec.listed, rec.listed_live), (67.8, 248, 302))
        self.assertEqual(rec.tier, 226, "新写入的 tier 还是要落下")

    def test_measurement_remembers_how_many_were_on_sale(self):
        """账号增减要能看出来（新号也会挂上去），所以连在售数一起记。"""
        store = Store({})
        store.note_listed("cc/m1", 248, NOW, live=302)
        self.assertEqual(store.model("cc/m1").listed_live, 302)

    def test_forget_tier_keeps_the_measurement(self):
        store = Store({})
        store.note_listed("cc/m1", 248, NOW, live=302)
        store.put_model(ModelRecord(model="cc/m1", pct_off=67.8, since=NOW, tier=226))
        store.forget_tier("cc/m1")
        rec = store.model("cc/m1")
        self.assertIsNone(rec.tier)
        self.assertEqual(rec.listed, 248)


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
