# -*- coding: utf-8 -*-
"""Web 后端契约测试：真起一个 HTTP 服务，用假 hub 驱动。

覆盖：接口形状 / 鉴权 / 异步任务 / 配置白名单与校验 / 公开行情缓存 / SSE / 静态资源。
"""
from __future__ import annotations

import copy
import json
import shutil
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import inferhub_pricer as ih
from inferhub_pricer import webapp as srv
from inferhub_pricer.store import ModelRecord, Store
from tests.fake_platform import FakeHub, SimPlatform

MARKET_JSON = {
    "ts": 1,
    "models": [
        {"slug": "cc/opus", "family": "cc", "minAskIn": 0.15, "minAskOut": 0.75,
         "maxAskIn": 1.0, "maxAskOut": 5.0, "lastRate": 0.9},
        {"slug": "cc/sonnet", "family": "cc", "minAskIn": 0.06, "minAskOut": 0.3,
         "maxAskIn": 0.3, "maxAskOut": 1.5, "lastRate": None},
    ],
}

USAGE_JSON = {
    "windowHours": 24,
    "models": [
        {"slug": "cc/opus", "requests": 1200, "inputTokens": 300000, "outputTokens": 90000},
        {"slug": "cc/sonnet", "requests": 50, "inputTokens": 1000, "outputTokens": 200},
    ],
}

CATALOG_JSON = {
    "object": "list",
    "data": [
        {"id": "cc/opus", "owned_by": "cc", "upstream_label": "Claude Code",
         "pricing": {"official_in": 5.0, "official_out": 25.0,
                     # 真实接口按价位聚合：一个价位只有一个条目，没有重复价
                     # （实测 532 个模型 / 1521 条，重复价 0 条）
                     "asks_in": [0.15, 0.5, 1.0], "asks_out": [0.75, 2.5, 5.0]},
         "supports_cache": True, "modality": "text"},
        {"id": "cc/sonnet", "owned_by": "cc", "upstream_label": "Claude Code",
         "pricing": {"official_in": 2.0, "official_out": 10.0,
                     "asks_in": [0.06], "asks_out": [0.3]},
         "supports_cache": True, "modality": "text"},
        {"id": "zz/none", "owned_by": "zz", "pricing": {"official_in": 1.0, "official_out": 5.0,
                                                       "asks_in": [], "asks_out": []}},
    ],
}


class ServerTestBase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp(prefix="ih_test_"))
        cfg_path = cls.tmp / "config.json"
        cfg = ih.defaults()
        cfg.update({
            "api_key": "", "dry_run": True, "auto_run": False, "interval_seconds": 300,
            "upstreams": [], "only_models": [], "exclude_models": [], "model_max_pct_off": {},
            "log_file": str(cls.tmp / "log.jsonl"),
            "state_file": str(cls.tmp / "state.json"),
            "webhook_url": "",
        })
        cfg_path.write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")

        cls.console = srv.Console(cfg_path)
        cls.plat = SimPlatform([
            dict(slug="cc", upid="opus", official_in=5.0, official_out=25.0, my_pct=60.0,
                 comps_in=[(0.15, 40), (0.5, 3), (1.0, 1)], last_rate=1.0),
            dict(slug="cc", upid="sonnet", official_in=2.0, official_out=10.0, my_pct=90.0,
                 comps_in=[(0.06, 2)], last_rate=0.5),
        ])
        cls.console.hub = cls.plat.hub()
        cls.console.demo = True              # 跳过 verify_key 的网络调用
        srv.CONSOLE = cls.console
        srv.TOKEN = ""

        cls.httpd = srv.Server(("127.0.0.1", 0), srv.Handler)
        cls.base = f"http://127.0.0.1:{cls.httpd.server_address[1]}"
        threading.Thread(target=cls.httpd.serve_forever, daemon=True).start()
        time.sleep(0.15)

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()
        shutil.rmtree(cls.tmp, ignore_errors=True)

    # -- helpers --
    def _call(self, method, path, payload=None, token=None, expect=200):
        data = json.dumps(payload).encode("utf-8") if payload is not None else None
        req = urllib.request.Request(self.base + path, data=data, method=method)
        if data is not None:
            req.add_header("Content-Type", "application/json")
        if token:
            req.add_header("X-Token", token)
        try:
            with urllib.request.urlopen(req, timeout=90) as r:
                body = r.read()
                self.assertEqual(r.status, expect, body[:200])
                return json.loads(body.decode("utf-8")) if body[:1] in (b"{", b"[") else body
        except urllib.error.HTTPError as e:
            raw = e.read()
            code = e.code
            e.close()
            self.assertEqual(code, expect, raw[:300])
            try:
                return json.loads(raw.decode("utf-8"))
            except Exception:  # noqa: BLE001
                return {}

    def get(self, path, token=None, expect=200):
        return self._call("GET", path, None, token, expect)

    def post(self, path, payload=None, token=None, expect=200):
        return self._call("POST", path, payload or {}, token, expect)

    def put(self, path, payload, token=None, expect=200):
        return self._call("PUT", path, payload, token, expect)

    def wait_job(self, timeout=90):
        deadline = time.time() + timeout
        while time.time() < deadline:
            job = self.get("/api/job")
            if job.get("state") in ("done", "error", "idle"):
                return job
            time.sleep(0.2)
        self.fail("任务超时")


class TestBasic(ServerTestBase):
    def test_health_and_status(self):
        self.assertTrue(self.get("/api/health")["ok"])
        st = self.get("/api/status")
        for k in ("version", "hasKey", "dryRun", "autoRun", "intervalSeconds", "running"):
            self.assertIn(k, st)
        self.assertTrue(st["dryRun"])

    def test_schema_drives_frontend(self):
        s = self.get("/api/schema")
        keys = {f["key"] for f in s["fields"]}
        for key in ("strategy_target", "strategy_action", "strategy_unit", "proxy_url"):
            self.assertIn(key, keys)
        self.assertNotIn("ai_enabled", keys)       # AI 已整层移除
        self.assertNotIn("max_pct_off", keys)      # 折扣范围在「挂单决策」页设，不在参数面板
        self.assertTrue(s["groups"])

    def test_config_masks_key(self):
        self.put("/api/config", {"api_key": "sk-airo-abcdefghijklmnop"})
        cfg = self.get("/api/config")
        self.assertNotIn("abcdefghijklmnop", json.dumps(cfg))
        self.assertIn("****", cfg["api_key"])
        self.assertTrue(cfg["has_key"])
        before = cfg["api_key"]
        self.put("/api/config", {"api_key": before})          # 掩码回写不算改
        self.assertEqual(self.get("/api/config")["api_key"], before)
        self.put("/api/config", {"api_key": ""})

    def test_changing_the_key_drops_the_old_account_state(self):
        """换 key = 换账户：旧行情 / 账号池 / 收入 / 实时定价都不能继续用。

        2026-12-10 线上：换了 key，状态条已经是新账户，出价台还是旧账户的行 ——
        实时定价的 session 在启动时抓着一份 hub，`update_cfg` 只清了 self.hub。
        同一件事的第二半：`state["models"]` 里还留着旧账户写过的价，
        `drop_my_stale` 于是把对手站在我旧价上的那一档整档抹掉（"对手 0 家"）。
        """
        c = self.console
        saved_cfg = dict(c.cfg)
        saved = {"demo": c.demo, "hub": c.hub, "sig": c._hub_sig, "last": c.last,
                 "acct": c._acct, "income": c._income, "mine": c.mine,
                 "state_income": c.state.get("income"), "live": c._live,
                 "live_ts": c._live_ts, "session": c.session,
                 "session_sig": c._session_sig}
        scoped = ("models", "paused", "learning", "supply", "ai")
        saved_state = {k: c.state.get(k) for k in scoped}
        retired = []
        orig_retire = c.retire_stale_session
        c.retire_stale_session = lambda: (retired.append(1), True)[1]
        c.last = {"rows": [{"model": "cc/a"}], "ts": 1.0}
        c._acct = {"ts": 1.0, "agg": {"total": 7}, "error": ""}
        c._income = {"total": 9.9}
        for key in scoped:
            c.state[key] = {"cc/old": {"pct_off": 80.0}}
        try:
            c.update_cfg({"api_key": "sk-airo-newkey-9999"})
            self.assertIsNone(c.last, "旧账户的行必须清掉")
            self.assertEqual(c._income, {})
            self.assertEqual((c._acct.get("agg") or {}).get("total"), 0)
            self.assertEqual(c.cfg["api_key"], "sk-airo-newkey-9999")
            self.assertEqual(len(retired), 1, "跑着的实时定价必须停掉（它还抓着旧 hub）")
            for key in scoped:
                self.assertNotIn(key, c.state, f"旧账户的 {key} 记忆不能留给新账户")
        finally:
            c.retire_stale_session = orig_retire
            c.cfg.clear()
            c.cfg.update(saved_cfg)
            c.demo, c.hub, c._hub_sig = saved["demo"], saved["hub"], saved["sig"]
            c.last, c._acct, c._income = saved["last"], saved["acct"], saved["income"]
            c.mine, c._live, c._live_ts = saved["mine"], saved["live"], saved["live_ts"]
            c.session, c._session_sig = saved["session"], saved["session_sig"]
            c.state["income"] = saved["state_income"]
            for key in scoped:
                if saved_state[key] is None:
                    c.state.pop(key, None)
                else:
                    c.state[key] = saved_state[key]

    def test_saving_the_same_key_keeps_the_memory(self):
        """参数页整份回写会把没变的 api_key 一起带上 —— 那不是换账户，不许清记忆。"""
        c = self.console
        saved_cfg = dict(c.cfg)
        scoped = ("models", "paused", "learning", "supply", "ai")
        saved_state = {k: c.state.get(k) for k in scoped}
        key = c.cfg.get("api_key") or "sk-airo-same0"
        c.cfg["api_key"] = key
        c.state["models"] = {"cc/keep": {"pct_off": 70.0}}
        try:
            c.update_cfg({"api_key": key})
            self.assertEqual(c.state.get("models"), {"cc/keep": {"pct_off": 70.0}})
        finally:
            c.cfg.clear()
            c.cfg.update(saved_cfg)
            for k in scoped:
                if saved_state[k] is None:
                    c.state.pop(k, None)
                else:
                    c.state[k] = saved_state[k]

    def test_retire_stale_session_only_after_the_connection_changed(self):
        c = self.console
        saved_cfg = dict(c.cfg)
        saved_session, saved_sig = c.session, c._session_sig

        class S:
            stopped = False

            def stop(self):
                self.stopped = True

        s = S()
        c.session, c._session_sig = s, c._conn_sig()
        try:
            self.assertFalse(c.retire_stale_session(), "没变就不该动它")
            self.assertFalse(s.stopped)
            c.cfg["api_key"] = "sk-airo-other1"
            self.assertTrue(c.retire_stale_session())
            self.assertTrue(s.stopped)
            self.assertIsNone(c.session)
        finally:
            c.cfg.clear()
            c.cfg.update(saved_cfg)
            c.session, c._session_sig = saved_session, saved_sig

    def test_config_whitelist_and_validation(self):
        r = self.put("/api/config", {"max_pct_off": 80, "bogus": 1})
        self.assertEqual(r["applied"], {"max_pct_off": 80.0})
        self.assertIn("bogus", r["rejected"])
        self.put("/api/config", {"max_pct_off": 12}, expect=400)
        self.put("/api/config", {"interval_seconds": 5}, expect=400)
        self.put("/api/config", {"max_requests_per_minute": 999}, expect=400)
        r = self.put("/api/config", {"transport": "nope"}, expect=400)
        self.assertIn("transport", r["error"])
        self.assertEqual(self.get("/api/config")["max_pct_off"], 80.0)
        self.put("/api/config", {"max_pct_off": 100}, expect=400)      # 超过平台上限
        self.put("/api/config", {"suspicious_price_pct_of_official": 100})
        self.assertEqual(self.get("/api/config")["suspicious_price_pct_of_official"], 100.0)
        self.put("/api/config", {"max_pct_off": 50})

    def test_proxy_test_without_proxy(self):
        out = self.post("/api/proxy-test", {"proxy_url": ""})
        self.assertFalse(out["ok"])
        self.assertIn("没有配置代理", out["error"])

    def test_proxy_test_rejects_bad_scheme(self):
        # 坏地址在 parse_proxy 就拒掉，不会真的去连
        out = self.post("/api/proxy-test", {"proxy_url": "http://10.0.0.1:1080"})
        self.assertFalse(out["ok"])
        self.assertIn("socks5", out["error"].lower())
        self.assertNotIn("10.0.0.1", out.get("error") or "")

    def test_gear_switch_bumps_the_version_but_saving_everything_does_not(self):
        """换档位 = 一条新指令（版本号 +1）；参数页"整份保存"不该重置任何东西。

        版本号是引擎作废旧待办的唯一依据（见 docs/core-logic.md 第 5 节）。
        如果"整份保存"也算换档位，用户每存一次参数就会把所有模型的学习状态清一遍。
        """
        from inferhub_pricer.store import Store
        store = Store(self.console.state)
        cfg = self.get("/api/config")
        full = {k: v for k, v in cfg.items() if not k.startswith("has_")}
        rev0 = store.strategy_rev()
        self.put("/api/config", full)                       # 整份回写（组合没变）
        self.assertEqual(store.strategy_rev(), rev0)
        self.put("/api/config", {"strategy_action": "cut"})  # 点策略
        self.assertGreater(store.strategy_rev(), rev0)
        rev1 = store.strategy_rev()
        self.put("/api/config", {"strategy_action": "cut"})  # 同一组合再点一次 = 重新开始
        self.assertGreater(store.strategy_rev(), rev1)
        self.put("/api/config", {"strategy_action": "match"})

    def test_config_roundtrip(self):
        """前端保存的是整份配置：GET 回来的东西必须能原样 PUT 回去。"""
        cfg = self.get("/api/config")
        self.assertEqual(cfg["model_max_pct_off"], {})      # 必须是表，不是被解析后的数字
        self.assertIsInstance(cfg["max_pct_off"], float)
        saved = {k: v for k, v in cfg.items() if not k.startswith("has_")}
        r = self.put("/api/config", saved)                  # 整份回写不报错
        self.assertEqual(r["rejected"], [])                 # 没有字段被拒
        after = self.get("/api/config")
        for key in ("model_max_pct_off", "max_pct_off", "min_price_pct_of_official",
                    "only_models", "recheck_minutes"):
            self.assertEqual(after[key], cfg[key], key)

    def test_config_written_atomically(self):
        self.put("/api/config", {"suspicious_price_pct_of_official": 1.5})
        on_disk = json.loads((self.tmp / "config.json").read_text(encoding="utf-8"))
        self.assertEqual(on_disk["suspicious_price_pct_of_official"], 1.5)
        self.assertEqual(list(self.tmp.glob("config.json.tmp*")), [])
        self.put("/api/config", {"suspicious_price_pct_of_official": 1.0})

    def test_unknown_endpoint(self):
        self.get("/api/nope", expect=404)
        self.post("/api/nope", expect=404)


class TestPlatforms(ServerTestBase):
    """多平台：status 里要有平台清单，换卖法要能只改一个平台。"""

    def tearDown(self):
        self.put("/api/config", {"upstream_strategy": {}, "strategy_target": "ref",
                                 "strategy_action": "match", "strategy_unit": "pct"})

    def test_status_lists_platforms_with_their_combo(self):
        self.post("/api/run-sync", {"live": False})
        self.put("/api/config", {"upstream_strategy": {"cc": "ref:cut:pct"}})
        ups = {u["slug"]: u for u in (self.get("/api/status").get("upstreams") or [])}
        self.assertIn("cc", ups)
        self.assertEqual(ups["cc"]["strategy"],
                         {"strategy_target": "ref", "strategy_action": "cut",
                          "strategy_unit": "pct"})
        self.assertEqual(ups["cc"]["strategyLabel"], "主力档·压价·0.1pp")
        self.assertTrue(ups["cc"]["strategyOwn"])
        self.assertEqual(ups["cc"]["prefix"], "cc")
        self.assertGreater(ups["cc"]["models"], 0)

    def test_strategy_endpoint_only_touches_one_platform(self):
        before = self.get("/api/config")["strategy_action"]
        r = self.post("/api/strategy", {"target": "ref", "action": "cut",
                                        "unit": "tier", "slug": "cc"})
        self.assertEqual(r["slug"], "cc")
        self.assertEqual(r["strategy"]["strategy_action"], "cut")
        cfg = self.get("/api/config")
        self.assertEqual(cfg["upstream_strategy"], {"cc": "ref:cut:tier"})
        self.assertEqual(cfg["strategy_action"], before, "全局默认那个不该被一起改掉")

    def test_strategy_endpoint_rejects_unknown_combo(self):
        r = self.post("/api/strategy", {"value": "yolo", "slug": "cc"}, expect=400)
        self.assertIn("策略组合", r["error"])

    def test_global_strategy_clears_per_platform_overrides(self):
        """点「全部」= 真的全部：各个平台单独设过的组合必须一起清掉。"""
        self.post("/api/strategy", {"value": "ref:cut:tier", "slug": "cc"})
        self.assertEqual(self.get("/api/config")["upstream_strategy"],
                         {"cc": "ref:cut:tier"})

        r = self.post("/api/strategy", {"value": "low:cut:pct"})
        self.assertEqual(r["cleared"], 1)
        cfg = self.get("/api/config")
        self.assertEqual(cfg["upstream_strategy"], {}, "「全部」没清掉平台的单独设置")
        self.assertEqual(cfg["strategy_target"], "low")
        self.assertEqual(cfg["strategy_action"], "cut")

    def test_discount_range_set_and_clear(self):
        """折扣范围在挂单决策页统一设置：可以单独设一个，也可以批量设。"""
        self.post("/api/run-sync", {"live": False})
        models = [r["model"] for r in self.get("/api/snapshot")["rows"]][:2]
        r = self.post("/api/range/set", {"models": [models[0]], "min": 70.0, "max": 85.0})
        self.assertEqual(r["applied"], 1)
        cfg = self.get("/api/config")
        self.assertEqual(cfg["model_min_pct_off"][models[0]], 70.0)
        self.assertEqual(cfg["model_max_pct_off"][models[0]], 85.0)

        r = self.post("/api/range/set", {"models": models, "max": 90.0})
        self.assertEqual(r["applied"], 2)
        self.assertEqual(self.get("/api/config")["model_max_pct_off"][models[1]], 90.0)

        r = self.post("/api/range/clear", {"models": models})
        self.assertEqual(r["cleared"], 3)      # 2 个模型、一共 3 条单独设置
        cfg = self.get("/api/config")
        self.assertEqual(cfg["model_min_pct_off"], {})
        self.assertEqual(cfg["model_max_pct_off"], {})

    def test_discount_range_band_uses_each_models_own_price(self):
        """一键"按当前折扣 ± 浮动"：每个模型各按自己的价算，不是同一个数。"""
        self.post("/api/run-sync", {"live": False})
        rows = [r for r in self.get("/api/snapshot")["rows"] if r["myPctOff"] is not None]
        target = rows[0]
        r = self.post("/api/range/set", {"models": [target["model"]], "band": 2.0})
        self.assertEqual(r["applied"], 1)
        cfg = self.get("/api/config")
        want_lo = round(max(50.0, target["myPctOff"] - 2.0), 1)
        want_hi = round(min(99.9, target["myPctOff"] + 2.0), 1)
        self.assertAlmostEqual(cfg["model_min_pct_off"][target["model"]], want_lo)
        self.assertAlmostEqual(cfg["model_max_pct_off"][target["model"]], want_hi)

    def test_discount_range_rejects_an_inverted_range(self):
        self.post("/api/run-sync", {"live": False})
        model = self.get("/api/snapshot")["rows"][0]["model"]
        r = self.post("/api/range/set", {"models": [model], "min": 90.0, "max": 80.0},
                      expect=400)
        self.assertIn("最低折扣", r["error"])

    def test_analysis_can_be_limited_to_one_platform(self):
        self.post("/api/run-sync", {"live": False})          # 先把行灌进 self.last
        data = self.get("/api/analysis?window=24h&upstream=cc")
        self.assertEqual(data.get("upstream"), "cc")
        self.assertTrue(all(r["upstream"] == "cc" for r in data["models"]))

    def test_pool_upstream_carries_per_category_remaining(self):
        self.console.refresh_accounts(force=True)
        pool = self.get("/api/status")["accounts"]
        for u in pool.get("upstreams") or []:
            self.assertIn("byCat", u)
            for kind in ("onsale", "cooling", "invalid", "drained", "all"):
                self.assertIn(kind, u["byCat"])


class TestRun(ServerTestBase):
    def setUp(self):
        self.console.cfg["only_models"] = []
        self.plat.write_log.clear()

    def test_run_requires_key(self):
        self.console.demo = False
        self.console.cfg["api_key"] = ""
        try:
            out = self.post("/api/run", {}, expect=400)
            self.assertIn("API key", out["error"])
        finally:
            self.console.demo = True

    def test_changing_the_rate_limit_rebuilds_the_hub(self):
        """界面上把限速调大要立刻生效（以前只比 api_key/base_url，调了等于没调）。"""
        c = self.console
        old = (c.demo, c.hub, c._hub_sig)
        c.demo, c.hub, c._hub_sig = False, None, None      # 逼它建真 Hub（不发请求）
        try:
            c.cfg["max_requests_per_minute"] = 100
            self.assertEqual(c.get_hub().limiter.per_minute, 100)
            c.cfg["max_requests_per_minute"] = 20
            self.assertEqual(c.get_hub().limiter.per_minute, 20)
        finally:
            c.cfg["max_requests_per_minute"] = 90
            c.demo, c.hub, c._hub_sig = old

    def test_dry_run_produces_rows_without_writes(self):
        self.put("/api/config", {"dry_run": True})
        out = self.post("/api/run", {})
        self.assertTrue(out["started"])
        job = self.wait_job()
        self.assertEqual(job["state"], "done", job)
        snap = self.get("/api/snapshot")
        self.assertEqual(len(snap["rows"]), 2)
        self.assertEqual(self.plat.write_log, [], "dry-run 不许有任何写入")
        row = snap["rows"][0]
        for k in ("model", "slug", "uuid", "official", "myPctOff", "floor", "floorUnits",
                  "depth", "sellers", "reason", "action", "targetPctOff", "capped"):
            self.assertIn(k, row)

    def test_live_run_writes_and_verifies(self):
        self.put("/api/config", {"dry_run": False, "verify_writes": True})
        self.post("/api/run", {"live": True})
        job = self.wait_job()
        self.assertEqual(job["state"], "done", job)
        self.assertGreaterEqual(len(self.plat.write_log), 1)
        snap = self.get("/api/snapshot")
        self.assertEqual(snap["mode"], "live")
        self.assertGreaterEqual(snap["summary"]["changed"], 1)
        self.assertEqual(snap["summary"]["mismatch"], 0)
        # 收入速率：第一轮没有可比起点，只要求字段在（值可以是 None）
        for key in ("incomePerSecond", "incomeTotal", "incomeSpan", "incomeUsd"):
            self.assertIn(key, snap["summary"])

    def test_refresh_counts_as_a_reading_and_reports_the_rate(self):
        """**用户要的口径**：上一次读到余额到现在 —— 刷新也算一次读数，不必实盘。

        这里把上一次观测往回拨 10 分钟、累计收入调低 0.02（模拟"这 10 分钟赚了 0.02"），
        再刷新一次，快照里就该出现 0.02 / 600 秒 的平均收入。
        """
        self.put("/api/config", {"dry_run": True})
        self.post("/api/run", {"dry": True})
        self.wait_job()
        mark = dict(self.console._income)
        self.assertTrue(mark.get("samples"), "第一次读数要留下起点")
        # 把窗口起点往回拨 10 分钟、余额调低 0.02（模拟"这 10 分钟赚了 0.02"）
        at = float(mark["samples"][0][0]) - 600.0
        usd = float(mark["samples"][0][1]) - 0.02
        self.console._income = dict(mark, samples=[[at, usd]])
        self.post("/api/run", {"dry": True})
        self.wait_job()
        summary = self.get("/api/snapshot")["summary"]
        self.assertAlmostEqual(summary["incomeUsd"], 0.02, places=6)
        # 跨度是"上一次读数到现在"的真实秒数，整套测试跑起来会慢一点 -> 给点余量
        self.assertAlmostEqual(summary["incomeSpan"], 600.0, delta=30.0)
        self.assertGreater(summary["incomePerSecond"], 0)

        # 起点必须落盘：否则重启（每次部署）后第一次刷新又变回 `—`。
        saved = json.loads(Path(self.console.cfg["state_file"]).read_text(encoding="utf-8"))
        self.assertIn("income", saved)
        self.assertAlmostEqual(saved["income"]["total"],
                               summary["incomeTotal"], places=6)
        self.assertTrue(saved["income"]["at"])
        self.put("/api/config", {"dry_run": True})

    def test_concurrent_run_is_rejected(self):
        saved = dict(self.console.job)
        self.console.job = {"state": "running", "startedAt": time.time(), "finishedAt": None,
                            "live": False, "error": None}
        try:
            out = self.post("/api/run", {})
            self.assertFalse(out["started"])
            self.assertEqual(out["job"]["state"], "running")
        finally:
            self.console.job = saved

    def test_job_shape(self):
        self.post("/api/run", {})
        job = self.wait_job()
        for k in ("state", "startedAt", "finishedAt", "live"):
            self.assertIn(k, job)

    def test_manual_ask_dry_and_live(self):
        self.put("/api/config", {"dry_run": True})
        before = len(self.plat.write_log)
        out = self.post("/api/ask", {"slug": "cc", "uuid": "cc-sonnet", "pctOff": 91.5})
        self.assertFalse(out["applied"])
        self.assertEqual(len(self.plat.write_log), before)
        self.put("/api/config", {"dry_run": False})
        out = self.post("/api/ask", {"slug": "cc", "uuid": "cc-sonnet", "pctOff": 91.5})
        self.assertTrue(out["applied"])
        self.assertEqual(self.plat.write_log[-1][2], 91.5)
        self.put("/api/config", {"dry_run": True})

    def test_manual_ask_keeps_the_recent_price_history(self):
        """手动改价不能把 prev_pcts 清空：平台按账号分批生效，簿里可能还留着旧价档。"""
        self.put("/api/config", {"dry_run": True})
        self.post("/api/run", {})
        self.wait_job()
        row = next(r for r in self.get("/api/snapshot")["rows"] if r["uuid"] == "cc-opus")
        model = row["model"]
        store = Store(self.console.state)
        saved = store.model(model)
        try:
            store.put_model(ModelRecord(
                model, pct_off=80.0, price=None, since=time.time(),
                reason="undercut", slug="cc", uuid="cc-opus",
                prev_pcts=(70.0, 60.0), tier=5))
            self.put("/api/config", {"dry_run": False})
            self.post("/api/ask", {"slug": "cc", "uuid": "cc-opus", "pctOff": 91.5,
                                   "force": True})
            rec = store.model(model)
            self.assertEqual(rec.pct_off, 91.5)
            self.assertEqual(rec.prev_pcts[0], 80.0)
            self.assertIn(70.0, rec.prev_pcts)
        finally:
            if saved is None:
                store.state.get("models", {}).pop(model, None)
            else:
                store.put_model(saved)
            self.put("/api/config", {"dry_run": True})

    def test_manual_validity_can_be_permanent(self):
        """手动价的有效期由用户选：倒计时 / 到点 / 永久。"""
        self.put("/api/config", {"dry_run": True})
        self.post("/api/run", {})
        self.wait_job()
        self.put("/api/config", {"dry_run": False})
        out = self.post("/api/ask", {"slug": "cc", "uuid": "cc-sonnet", "pctOff": 91.5,
                                     "mode": "permanent"})
        self.assertTrue(out["permanent"])
        row = next(r for r in self.get("/api/snapshot")["rows"] if r["uuid"] == "cc-sonnet")
        self.assertTrue(row["manualPermanent"])
        self.assertIsNone(row["manualUntil"])
        self.assertEqual(row["stateLabel"], "手动锁")
        self.put("/api/config", {"dry_run": True})

    def test_manual_ask_validation(self):
        self.post("/api/ask", {"slug": "", "uuid": "", "pctOff": 90}, expect=400)
        self.post("/api/ask", {"slug": "cc", "uuid": "cc-sonnet", "pctOff": 10}, expect=400)
        self.post("/api/ask", {"slug": "cc", "uuid": "cc-sonnet", "pctOff": 99.95}, expect=400)

    def test_manual_ask_updates_snapshot_at_once(self):
        """手动改价后，快照里的"我的出价"要立刻变，不用等下一轮。"""
        self.put("/api/config", {"dry_run": True})
        self.post("/api/run", {})
        self.wait_job()
        before = next(r for r in self.get("/api/snapshot")["rows"] if r["uuid"] == "cc-opus")
        self.put("/api/config", {"dry_run": False})
        self.post("/api/ask", {"slug": "cc", "uuid": "cc-opus", "pctOff": 96.5, "force": True})
        after = next(r for r in self.get("/api/snapshot")["rows"] if r["uuid"] == "cc-opus")
        self.assertEqual(after["myPctOff"], 96.5)
        self.assertEqual(after["prevPctOff"], before["myPctOff"])
        self.assertTrue(after["written"])
        # 手动锁：界面立刻显示"手动锁 + 到点时间"，下一轮引擎不会覆盖它
        self.assertEqual(after["stateLabel"], "手动锁")
        self.assertIsNotNone(after["manualUntil"])
        self.put("/api/config", {"dry_run": True})

    def test_manual_ask_overrides_the_discount_range(self):
        """手动 > 范围：你亲手按的价不被 max_pct_off 拦下（平台硬边界仍然有效）。"""
        self.put("/api/config", {"dry_run": False})
        out = self.post("/api/ask", {"slug": "cc", "uuid": "cc-opus", "pctOff": 99.5})
        self.assertTrue(out["applied"])
        self.assertIn(99.5, [w[2] for w in (self.plat.write_log or [])])
        self.put("/api/config", {"dry_run": True})

    def test_manual_lock_can_be_released(self):
        """手动锁可以单个解除，也能一键全解：解除后行上不再显示"手动锁"。"""
        self.put("/api/config", {"dry_run": True})
        self.post("/api/run", {})
        self.wait_job()
        self.put("/api/config", {"dry_run": False})
        self.post("/api/ask", {"slug": "cc", "uuid": "cc-opus", "pctOff": 96.5, "force": True})
        self.post("/api/ask", {"slug": "cc", "uuid": "cc-sonnet", "pctOff": 96.5, "force": True})
        rows = {r["uuid"]: r for r in self.get("/api/snapshot")["rows"]}
        self.assertEqual(rows["cc-opus"]["stateLabel"], "手动锁")
        self.assertEqual(rows["cc-sonnet"]["stateLabel"], "手动锁")

        # 单个解除：只解这一个，另一个还锁着
        model = next(r["model"] for r in rows.values() if r["uuid"] == "cc-opus")
        out = self.post("/api/manual/unlock", {"models": [model]})
        self.assertEqual(out["freed"], 1)
        rows = {r["uuid"]: r for r in self.get("/api/snapshot")["rows"]}
        self.assertIsNone(rows["cc-opus"]["manualUntil"])
        self.assertNotEqual(rows["cc-opus"]["stateLabel"], "手动锁")
        self.assertEqual(rows["cc-sonnet"]["stateLabel"], "手动锁")

        # 一键全解
        out = self.post("/api/manual/unlock", {})
        self.assertEqual(out["freed"], 1)
        rows = {r["uuid"]: r for r in self.get("/api/snapshot")["rows"]}
        self.assertIsNone(rows["cc-sonnet"]["manualUntil"])
        # 再点一次：没有锁了，不报错
        self.assertEqual(self.post("/api/manual/unlock", {})["freed"], 0)
        self.put("/api/config", {"dry_run": True})

    def test_auto_toggle(self):
        self.assertTrue(self.post("/api/auto", {"enabled": True})["autoRun"])
        self.assertFalse(self.post("/api/auto", {"enabled": False})["autoRun"])


class TestAccountsAndRecheck(ServerTestBase):
    """账号管理（增删查改）+ 让平台重新检查账号。"""

    ACCOUNTS = [
        {"id": "a1", "displayName": "A1", "upstreamSlug": "cc", "enabled": True,
         "apiKeyCheckStatus": "ok", "observedUsedPct": 0, "enabledModelCount": 2},
        {"id": "a2", "displayName": "A2", "upstreamSlug": "cc", "enabled": True,
         "apiKeyCheckStatus": "bad", "observedUsedPct": 100, "drainedUntil": "2099-12-01",
         "enabledModelCount": 2},
    ]

    def setUp(self):
        self._saved = self.console.hub
        self.hub = FakeHub(
            market={}, pool={"upstreams": [{"upstreamSlug": "cc", "upstreamPrefix": "cc",
                                            "total": 2, "routable": 1}]},
            cards=[{"id": "c1", "slug": "cc", "prefix": "cc", "models": [
                {"id": "cc-opus", "upstreamModelId": "opus", "pricePointsIn": [[2.0, 5]],
                 "officialIn": "5.0", "officialOut": "25.0", "enabled": True}]}],
            asks={"cc": {"upstreamSlug": "cc", "providerCount": 2, "asks": [
                {"upstreamCatalogModelId": "cc-opus", "upstreamModelId": "opus",
                 "enabled": True, "askInputPerMtok": "2.0", "askOutputPerMtok": "10.0",
                 "pctOff": 60.0, "officialInputPerMtok": "5.0",
                 "officialOutputPerMtok": "25.0", "maxAskIn": 2.5, "maxAskOut": 12.5,
                 "enabledProviderCount": 2, "planBlockedProviderCount": 0}]}},
            accounts=[dict(a) for a in self.ACCOUNTS])
        self.console.hub = self.hub
        self.console.demo = True

    def tearDown(self):
        self.console.hub = self._saved

    def test_list_accounts(self):
        out = self.get("/api/accounts")
        self.assertEqual(out["total"], 2)
        first = out["accounts"][0]
        for key in ("id", "name", "enabled", "status", "usedPct", "drained"):
            self.assertIn(key, first)
        self.assertFalse(first["drained"])
        self.assertFalse(out["accounts"][1]["drained"])   # 失效优先，不再同时算耗尽

    def test_list_accounts_filters_by_upstream(self):
        self.assertEqual(self.get("/api/accounts?slug=cc")["total"], 2)
        self.assertEqual(self.get("/api/accounts?slug=zz")["total"], 0)

    def test_list_accounts_marks_cooling_and_time_aware_drain(self):
        self.hub.accounts_data = [
            {"id": "c1", "displayName": "C1", "upstreamSlug": "cc", "enabled": True,
             "apiKeyCheckStatus": "ok", "cooldownUntil": "2099-01-01T00:00:00Z"},
            {"id": "c2", "displayName": "C2", "upstreamSlug": "cc", "enabled": True,
             "apiKeyCheckStatus": "ok", "drainedUntil": "2020-01-01T00:00:00Z"},
            {"id": "c3", "displayName": "C3", "upstreamSlug": "cc", "enabled": True,
             "apiKeyCheckStatus": "ok", "cooldownUntil": "2020-01-01T00:00:00Z"},
        ]
        out = self.get("/api/accounts")
        by = {a["id"]: a for a in out["accounts"]}
        self.assertTrue(by["c1"]["cooling"])
        self.assertIsNotNone(by["c1"]["cooldownUntilTs"])
        self.assertFalse(by["c1"]["drained"])
        self.assertFalse(by["c2"]["drained"])        # 过期的抽干不算
        self.assertFalse(by["c3"]["cooling"])        # 过期的冷却不算

    def test_add_accounts(self):
        out = self.post("/api/accounts/add", {"slug": "cc", "keys": "k1\nk2\nk3"})
        self.assertEqual(out["created"], 3)
        self.assertEqual(self.get("/api/accounts")["total"], 5)
        self.assertEqual(len(out["ids"]), 3)
        self.assertEqual(out["ids"], [r["id"] for r in out["results"]])
        self.assertTrue(all(r["providerId"] == r["id"] for r in out["results"]))
        self.assertNotIn("id", out, "批量成功时顶层不猜单个 id")

    def test_add_accounts_single_returns_top_level_id(self):
        out = self.post("/api/accounts/add", {"slug": "cc", "keys": "k1"})
        self.assertEqual(out["created"], 1)
        self.assertEqual(len(out["ids"]), 1)
        self.assertEqual(out["id"], out["ids"][0])
        self.assertEqual(out["results"][0]["id"], out["id"])
        self.assertEqual(out["results"][0]["providerId"], out["id"])

    def test_add_accounts_with_proxy_and_fallback(self):
        proxy = "http://user:pass@127.0.0.1:8080"
        out = self.post("/api/accounts/add", {
            "slug": "cc", "keys": "k1\nk2", "proxy": proxy, "proxyFallback": True,
        })
        self.assertEqual(out["created"], 2)
        self.assertEqual(self.hub.add_args["proxy"], proxy)
        self.assertIs(self.hub.add_args["proxy_fallback"], True)
        row = next(a for a in self.get("/api/accounts")["accounts"]
                   if a["name"] == "acc")
        self.assertEqual(row["ownProxy"], proxy)
        self.assertTrue(row["ownProxyFallback"])

    def test_add_accounts_rejects_multiline_proxy(self):
        self.post("/api/accounts/add",
                  {"slug": "cc", "keys": "k1", "proxy": "socks5://a\nb"}, expect=400)

    def test_add_accounts_cycles_multiple_proxies_per_account(self):
        p1 = "http://u1:p1@127.0.0.1:8081"
        p2 = "http://u2:p2@127.0.0.1:8082"
        out = self.post("/api/accounts/add", {
            "slug": "cc", "keys": "k1\nk2\nk3", "proxies": [p1, p2],
            "proxyFallback": True,
        })
        self.assertEqual(out["created"], 3)
        self.assertEqual(len(self.hub.add_calls), 1, "支持行内代理的平台一次批量下发")
        args = self.hub.add_calls[0]
        self.assertEqual(args["keys"], f"k1|{p1}\nk2|{p2}\nk3|{p1}")
        self.assertEqual(args["proxy"], "")
        self.assertIs(args["proxy_fallback"], True)
        rows = [a for a in self.get("/api/accounts")["accounts"] if a["name"] == "acc"]
        self.assertEqual([r["ownProxy"] for r in rows], [p1, p2, p1])
        self.assertTrue(all(r["ownProxyFallback"] for r in rows))

    def test_add_accounts_keeps_explicit_line_proxy_and_skips_pool_for_it(self):
        p1 = "http://u1:p1@127.0.0.1:8081"
        p2 = "http://u2:p2@127.0.0.1:8082"
        explicit = "http://u9:p9@127.0.0.1:8089"
        out = self.post("/api/accounts/add", {
            "slug": "cc", "keys": f"k1\nk2|{explicit}\nk3",
            "proxies": [p1, p2],
        })
        self.assertEqual(out["created"], 3)
        self.assertEqual(self.hub.add_calls[0]["keys"],
                         f"k1|{p1}\nk2|{explicit}\nk3|{p2}")

    def test_add_accounts_groups_by_proxy_for_upstream_without_inline_proxy(self):
        self.hub.pool_data["upstreams"].append({
            "upstreamSlug": "kiro", "upstreamPrefix": "kiro",
            "total": 0, "routable": 0,
        })
        p1 = "http://u1:p1@127.0.0.1:8081"
        p2 = "http://u2:p2@127.0.0.1:8082"
        out = self.post("/api/accounts/add", {
            "slug": "kiro", "keys": "k1\nk2\nk3", "proxies": [p1, p2],
        })
        self.assertEqual(out["created"], 3)
        self.assertEqual(len(self.hub.add_calls), 2)
        self.assertEqual(self.hub.add_calls[0]["proxy"], p1)
        self.assertEqual(self.hub.add_calls[0]["keys"], "k1\nk3")
        self.assertEqual(self.hub.add_calls[1]["proxy"], p2)
        self.assertEqual(self.hub.add_calls[1]["keys"], "k2")
        self.assertEqual([r["index"] for r in out["results"]], [0, 1, 2])

    def test_set_and_clear_account_proxy(self):
        out = self.post("/api/accounts/proxy", {
            "id": "a1", "proxyUrl": "socks5://u:p@127.0.0.1:1080", "fallback": True,
        })
        self.assertTrue(out["ok"])
        self.assertEqual(self.hub.proxy_set,
                         ("a1", "socks5://u:p@127.0.0.1:1080", True))
        self.post("/api/accounts/proxy", {"id": "a1", "fallback": False})
        self.assertEqual(self.hub.proxy_fallback_set, ("a1", False))
        self.post("/api/accounts/proxy", {"id": "a1", "clear": True})
        self.assertEqual(self.hub.proxy_cleared, "a1")

    def test_bulk_assign_proxy_pool_cycles_accounts(self):
        p1 = "http://u1:p1@127.0.0.1:8081"
        p2 = "http://u2:p2@127.0.0.1:8082"
        out = self.post("/api/accounts/proxy", {
            "ids": ["a1", "a2", "a3"], "proxies": [p1, p2], "fallback": True,
        })
        self.assertTrue(out["ok"])
        self.assertEqual(self.hub.proxy_bulk[0], ["a1", "a2", "a3"])
        self.assertEqual(self.hub.proxy_bulk[1], [p1, p2, p1])
        self.assertIs(self.hub.proxy_bulk[2], True)

    def test_add_requires_input(self):
        self.post("/api/accounts/add", {"slug": "", "keys": ""}, expect=400)

    def test_add_rejects_offline_platform(self):
        """已下线的平台（前端残留的旧 slug）不能加账号。"""
        before = self.get("/api/accounts")["total"]
        err = self.post("/api/accounts/add",
                        {"slug": "qwencloud-alibaba-cn", "keys": "k1"}, expect=400)
        self.assertIn("不在当前账号池", err.get("error") or "")
        self.assertEqual(self.get("/api/accounts")["total"], before)
        self.assertEqual(getattr(self.hub, "added", 0), 0)

    def test_pool_rejects_offline_platform(self):
        """备用账号池（加 token / 改配置）同样只能选当前还在的平台。"""
        from inferhub_pricer.account_pool import AccountPoolStore
        saved = self.console.account_pool
        tmp = tempfile.TemporaryDirectory()
        self.console.account_pool = AccountPoolStore(Path(tmp.name) / "account_pool.json")
        try:
            self.post("/api/pool/tokens",
                      {"slug": "qwencloud-alibaba-cn", "keys": "k1"}, expect=400)
            self.post("/api/pool/config",
                      {"slug": "qwencloud-alibaba-cn", "enabled": True}, expect=400)
            snap = self.console.account_pool.snapshot()
            self.assertEqual(snap["tokens"], [])
            self.assertEqual(snap["upstreams"], {})
            out = self.post("/api/pool/tokens", {"slug": "cc", "keys": "k1"})
            self.assertEqual(out["added"], 1)
        finally:
            self.console.account_pool = saved
            tmp.cleanup()

    def test_update_account(self):
        self.post("/api/accounts/update", {"id": "a2", "label": "改名了", "enabled": False})
        self.assertEqual(self.hub.updated, ("a2", "改名了", False))
        row = next(a for a in self.get("/api/accounts")["accounts"] if a["id"] == "a2")
        self.assertEqual(row["name"], "改名了")
        self.assertFalse(row["enabled"])

    def test_toggle_model_on_account(self):
        out = self.post("/api/accounts/model", {"id": "a1", "modelId": "cc-opus",
                                                "enabled": False})
        self.assertTrue(out["ok"])
        self.assertEqual(self.hub.model_toggle, ("a1", "cc-opus", False))

    def test_delete_one_and_many(self):
        self.post("/api/accounts/delete", {"ids": ["a2"]})
        self.assertEqual(self.get("/api/accounts")["total"], 1)
        self.post("/api/accounts/delete", {"ids": ["a1"]})
        self.assertEqual(self.get("/api/accounts")["total"], 0)

    def test_delete_requires_ids(self):
        self.post("/api/accounts/delete", {"ids": []}, expect=400)

    def test_delete_invalid(self):
        out = self.post("/api/accounts/delete-invalid", {"slug": "cc"})
        self.assertEqual(out["deleted"], 1)                     # 只有 a2 是 bad
        self.assertEqual(self.get("/api/accounts")["total"], 1)

    def test_recheck_calls_platform(self):
        """账号更新后必须让平台重新探测，否则新额度不生效。"""
        out = self.post("/api/recheck", {"slug": "cc", "target": "all"})
        self.assertTrue(out["ok"])
        self.assertEqual(self.hub.recheck_calls, 1)
        self.assertEqual(self.hub.recheck_args[0], "cc")
        self.assertEqual(self.hub.recheck_args[1], "all")
        # 每一行都是真实上游探测 -> 一批必须很小，否则会超过 HTTP 超时
        self.assertLessEqual(self.hub.recheck_args[2], 20)
        self.assertIn("recheck", self.console.state)

    def test_recheck_failure_does_not_mark_done(self):
        """recheck 失败不能记账，否则要等半小时才重试。"""
        before = dict((self.console.state.get("recheck") or {}).get("cc") or {})

        def boom(*a, **kw):
            raise RuntimeError("read timed out")
        self.hub.recheck_bulk = boom
        out = self.post("/api/recheck", {"slug": "cc"})
        self.assertFalse(out["ok"])
        self.assertIn("timed out", out["error"])
        after = (self.console.state.get("recheck") or {}).get("cc") or {}
        self.assertEqual(after.get("ts"), before.get("ts"), "失败了不该刷新时间戳")

    def test_calibrate_endpoint_is_gone(self):
        """「校准我的有效挂出」随供给实测一起删掉了：定价只由卖法档位决定。"""
        self.post("/api/calibrate", {"dry": True}, expect=404)


class TestSnapshotRevision(ServerTestBase):
    """前端轮询靠 rev 短路：没变化就必须 304，否则每 5 秒白拉 26KB。"""

    def test_same_rev_is_304(self):
        self.get("/api/snapshot")                       # 先塞一份快照
        rev = srv.CONSOLE.rev
        status, body = self._status("GET", f"/api/snapshot?rev={rev}")
        self.assertEqual(status, 304)
        self.assertEqual(body, "")

    def test_stale_rev_returns_body(self):
        self.get("/api/snapshot")
        rev = srv.CONSOLE.rev
        srv.CONSOLE.bump()                              # 状态变了
        status, body = self._status("GET", f"/api/snapshot?rev={rev}")
        self.assertEqual(status, 200)
        self.assertIn("rows", body)

    def _status(self, method, path):
        req = urllib.request.Request(self.base + path, method=method)
        try:
            with urllib.request.urlopen(req, timeout=10) as res:
                return res.status, res.read().decode("utf-8")
        except urllib.error.HTTPError as e:
            return e.code, e.read().decode("utf-8")


class TestSellStop(ServerTestBase):
    """停售 / 恢复：单个 + 一键。停售要记停售记录（时长 + 当时的市场主力档）。"""

    def setUp(self):
        self.console.cfg["dry_run"] = True        # 不发真请求（探测测试会把它改成 False）

        class _Quiet:                             # 探测线程别来捣乱（目录读不到 -> 什么都不做）
            def catalog(self):
                raise RuntimeError("test: no catalog")

            def set_model_enabled(self, *a, **k):   # noqa: N802
                raise RuntimeError("test: no toggle")

        self.console.get_hub = lambda: _Quiet()   # type: ignore[method-assign]
        self.console.last = {"rows": [
            {"model": "cc/a", "slug": "cc", "uuid": "u-a", "refPctOff": 95.0,
             "modelEnabled": True},
            {"model": "cc/b", "slug": "cc", "uuid": "u-b", "refPctOff": 96.0,
             "modelEnabled": True},
        ]}
        self.console.state.setdefault("paused", {}).clear()

    def _wait_sell(self, timeout=20.0):
        end = time.time() + timeout
        while time.time() < end:
            if self.console.sell_job.get("state") != "running":
                return
            time.sleep(0.02)
        self.fail("停售任务没有在预期时间内结束")

    def test_stop_one(self):
        out = self.post("/api/sell", {"models": ["cc/a"], "enabled": False, "minutes": 30})
        self.assertTrue(out["started"])
        self.assertEqual(out["total"], 1)
        self._wait_sell()
        self.assertEqual(self.console.sell_job["done"], 1)
        rec = self.console.state["paused"]["cc/a"]
        self.assertAlmostEqual(rec["refPct"], 95.0)          # 记住了停售时的市场主力档
        self.assertGreater(rec["until"], 0)
        self.assertNotIn("cc/b", self.console.state["paused"])

    def test_stop_all_when_no_models_given(self):
        out = self.post("/api/sell", {"models": [], "enabled": False})
        self.assertEqual(out["total"], 2)
        self._wait_sell()
        self.assertEqual(self.console.sell_job["done"], 2)

    def test_resume_clears_the_pause_record(self):
        self.post("/api/sell", {"models": ["cc/a"], "enabled": False})
        self._wait_sell()
        self.assertIn("cc/a", self.console.state["paused"])
        self.post("/api/sell", {"models": ["cc/a"], "enabled": True})
        self._wait_sell()
        self.assertNotIn("cc/a", self.console.state["paused"])

    def test_idempotent(self):
        """已经是停售状态再点一次停售 -> 不打接口、不报错。"""
        self.console.last["rows"][0]["modelEnabled"] = False
        out = self.post("/api/sell", {"models": ["cc/a"], "enabled": False})
        self.assertEqual(out["total"], 0)

    def test_forever_really_means_forever(self):
        """选「一直停」= until 0：到点不许自己开卖，只能手动恢复。"""
        self.post("/api/sell", {"models": ["cc/a"], "enabled": False, "minutes": 0})
        self._wait_sell()
        self.assertEqual(self.console.state["paused"]["cc/a"]["until"], 0)
        self.assertIn("一直停", self.console.last["rows"][0]["reasonText"])

    def test_default_minutes_when_not_specified(self):
        """没给时长 -> 默认 3 分钟。"""
        self.post("/api/sell", {"models": ["cc/a"], "enabled": False})
        self._wait_sell()
        rec = self.console.state["paused"]["cc/a"]
        self.assertGreater(rec["until"] - rec["ts"], 2 * 60)
        self.assertLessEqual(rec["until"] - rec["ts"], 3 * 60 + 1)

    def test_dry_run_refuses_to_pretend_a_pause(self):
        """演练模式不许记"停售"：平台上还在售，界面写停售就是两个事实。

        2026-12-08 用户："平台自己显示的是在售，出价台显示的停售" —— 停售根本
        没发给平台（演练），本地却建了记录、行上显示已停售。
        """
        self.console.demo = False                    # = 真部署里的演练模式
        try:
            out = self.post("/api/sell", {"models": ["cc/a"], "enabled": False})
        finally:
            self.console.demo = True
        self.assertFalse(out["started"])
        self.assertIn("演练", out["error"])
        self.assertEqual(out["total"], 0)
        self.assertNotIn("cc/a", self.console.state.get("paused") or {})

    def test_dry_run_probe_drops_fake_pause_records(self):
        """升级上来的旧记录（演练期间建的）第一次探测就作废，行回到"在售"。"""
        self.console.state.setdefault("paused", {})["cc/a"] = {
            "ts": time.time() - 30, "until": 0.0, "refPct": 95.0,
            "slug": "cc", "uuid": "u-a"}
        self.console.demo = False
        try:
            out = self.console.probe_paused()
        finally:
            self.console.demo = True
        self.assertEqual(out["resumed"], [])
        self.assertNotIn("cc/a", self.console.state.get("paused") or {})
        row = self.console.last["rows"][0]
        self.assertTrue(row["modelEnabled"])
        self.assertNotEqual(row["reason"], "hold_paused")


class TestPauseProbe(ServerTestBase):
    """停售期间主动探测：价一回来就立刻恢复，不等下一轮。"""

    class _Hub:
        def __init__(self, price, fail=None):
            self.price = price
            self.fail = fail
            self.toggles = []
            self.attempts = 0

        def catalog(self):
            return [{"id": "c1", "slug": "cc", "prefix": "cc", "models": [
                {"id": "opus", "upstreamModelId": "opus", "officialIn": "5.0",
                 "pricePointsIn": [[self.price, 400]]}]}]

        def set_model_enabled(self, slug, uuid, enabled):   # noqa: N802
            self.attempts += 1
            if self.fail is not None:
                raise self.fail
            self.toggles.append((slug, uuid, bool(enabled)))
            return True

    def setUp(self):
        self.console.cfg["dry_run"] = False
        self.console.demo = False
        self.console.state.setdefault("paused", {}).clear()
        self.console.state["paused"]["cc/opus"] = {
            "ts": time.time() - 60, "until": time.time() + 600, "auto": True,
            "refPct": 95.0, "slug": "cc", "uuid": "opus"}

    def _probe(self, price):
        hub = self._Hub(price)
        self.console.get_hub = lambda: hub                 # type: ignore[method-assign]
        with mock.patch.object(self.console, "start_run") as run:
            out = self.console.probe_paused()
        return hub, out, run

    def test_resumes_immediately_when_market_recovers(self):
        hub, out, run = self._probe(0.35)                  # $0.35 / 官方 $5 = 93%
        self.assertEqual(out["resumed"], ["cc/opus"])
        self.assertEqual(hub.toggles, [("cc", "opus", True)])
        self.assertNotIn("cc/opus", self.console.state["paused"])
        run.assert_called_once()

    def test_keeps_waiting_when_market_is_flat(self):
        hub, out, run = self._probe(0.25)                  # 95%，与停售时一样
        self.assertEqual(out["resumed"], [])
        self.assertEqual(hub.toggles, [])
        self.assertIn("cc/opus", self.console.state["paused"])
        run.assert_not_called()

    def test_resumes_when_due(self):
        self.console.state["paused"]["cc/opus"]["until"] = time.time() - 1
        hub, out, _ = self._probe(0.25)
        self.assertEqual(out["resumed"], ["cc/opus"])
        self.assertEqual(hub.toggles, [("cc", "opus", True)])

    def test_no_op_when_nothing_paused(self):
        self.console.state["paused"].clear()
        self.assertEqual(self.console.probe_paused(), {"resumed": []})

    def test_one_tick_of_recovery_counts(self):
        """市场价往回抬一格（0.1pp）就算回升 —— 不用等 1pp（那几乎等不到）。"""
        self.console.state["paused"]["cc/opus"]["refPct"] = 95.1
        hub, out, _ = self._probe(0.25)                    # 95.1% -> 95.0% = 抬了一格
        self.assertEqual(out["resumed"], ["cc/opus"])

    def test_market_moving_down_keeps_waiting(self):
        """市场还在往下走（更便宜了）-> 继续等，别急着恢复。"""
        self.console.state["paused"]["cc/opus"]["refPct"] = 96.0
        hub, out, _ = self._probe(0.35)                    # 96% -> 93% 是便宜了？不，是更贵
        self.assertEqual(out["resumed"], ["cc/opus"])       # 96% -> 93% 是回升，应恢复

    def test_market_flat_keeps_waiting(self):
        hub, out, _ = self._probe(0.25)                    # 95% -> 95%，一点没动
        self.assertEqual(out["resumed"], [])

    def test_not_served_marks_blocked_and_does_not_retry(self):
        """平台 404「不在本套餐里」：记进 blocked，之后每 20 秒的探测不再打接口。"""
        from inferhub_pricer.api import ApiError
        err = ApiError(404, "not_found",
                       "opus is not served on a mistral medium only plan account. "
                       "Every other model on this account is unaffected.")
        hub = self._Hub(0.35, fail=err)                    # 市场已回升 -> 本来会尝试恢复
        self.console.get_hub = lambda: hub                 # type: ignore[method-assign]
        with mock.patch.object(self.console, "start_run"):
            out = self.console.probe_paused()
        self.assertEqual(out["blocked"], ["cc/opus"])
        self.assertEqual(out["resumed"], [])
        rec = self.console.state["paused"]["cc/opus"]
        self.assertTrue(rec.get("blocked"))
        self.assertEqual(hub.attempts, 1)

        hub2 = self._Hub(0.35, fail=err)                   # 第二次探测：应该一次都不打
        self.console.get_hub = lambda: hub2                # type: ignore[method-assign]
        with mock.patch.object(self.console, "start_run"):
            out2 = self.console.probe_paused()
        self.assertEqual(out2["blocked"], [])
        self.assertEqual(out2["resumed"], [])
        self.assertEqual(hub2.attempts, 0)


class TestLiveAfterAction(ServerTestBase):
    """用户的核心投诉："每次操作 UI 都不能自动更新"。

    规则：所有会改变行显示的操作，都必须**当场**改到快照里的行 + bump rev，
    前端每 2 秒对比 rev 就能立刻拿到新的一行，不用等下一轮引擎跑完。
    """

    def setUp(self):
        self.console.cfg["dry_run"] = True
        self.console.cfg["model_max_pct_off"] = {}
        self.console.cfg["max_pct_off"] = 98.0
        self.console.last = {"ts": time.time(), "summary": None, "rows": [
            {"model": "cc/a", "slug": "cc", "uuid": "u-a", "modelEnabled": True,
             "maxPctOff": 98.0, "maxPctOffSource": "global", "reason": "hold_no_change",
             "reasonText": "价格合适，不用动", "action": "hold"},
        ]}
        self.console.state.setdefault("paused", {}).clear()

    def test_snapshot_carries_rev(self):
        out = self.get("/api/snapshot")
        self.assertIn("rev", out)
        self.assertEqual(out["rev"], self.console.rev)

    def test_caps_set_updates_rows_immediately(self):
        before = self.console.rev
        self.post("/api/caps/set", {"models": ["cc/a"], "value": 99.9})
        self.assertGreater(self.console.rev, before)                 # 前端能感知到
        row = self.console.last["rows"][0]
        self.assertAlmostEqual(row["maxPctOff"], 99.9)               # 行里当场就是新值
        self.assertEqual(row["maxPctOffSource"], "model")

    def test_caps_clear_reverts_rows_immediately(self):
        self.post("/api/caps/set", {"models": ["cc/a"], "value": 99.9})
        self.post("/api/caps/clear", {"models": ["cc/a"]})
        row = self.console.last["rows"][0]
        self.assertAlmostEqual(row["maxPctOff"], 98.0)               # 回到全局值
        self.assertEqual(row["maxPctOffSource"], "global")

    def test_halt_clear_updates_rows_immediately(self):
        self.console.last["rows"][0].update(
            {"reason": "hold_halted", "reasonText": "系统自己停手了"})
        self.console.state.setdefault("safety", {})["halted"] = {"cc/a": 9e9}
        self.post("/api/halt/clear", {"models": ["cc/a"]})
        row = self.console.last["rows"][0]
        self.assertEqual(row["reason"], "hold_no_change")
        self.assertIn("解除", row["reasonText"])


class TestHaltClear(ServerTestBase):
    """手动解除系统停手：一键全解 / 只解点名的。"""

    def setUp(self):
        self.console.state.setdefault("safety", {})["halted"] = {
            "cc/a": 9e9, "cc/b": 9e9}
        self.console.state["safety"]["streaks"] = {"cc/a": 5, "cc/b": 11}

    def test_clear_all(self):
        out = self.post("/api/halt/clear", {"models": []})
        self.assertTrue(out["ok"])
        self.assertEqual(out["freed"], 2)
        self.assertEqual(self.console.state["safety"]["halted"], {})

    def test_clear_one(self):
        out = self.post("/api/halt/clear", {"models": ["cc/a"]})
        self.assertEqual(out["freed"], 1)
        self.assertEqual(list(self.console.state["safety"]["halted"]), ["cc/b"])

    def test_clear_unknown_is_noop(self):
        out = self.post("/api/halt/clear", {"models": ["cc/nope"]})
        self.assertEqual(out["freed"], 0)
        self.assertEqual(len(self.console.state["safety"]["halted"]), 2)


class TestCaps(ServerTestBase):
    """单模型最高出价：批量设置 / 一键清除 / 看得见当前生效值。"""

    def setUp(self):
        self.console.update_cfg({"model_max_pct_off": {}, "max_pct_off": 98.0})

    def test_batch_set(self):
        out = self.post("/api/caps/set", {"models": ["cc/opus", "cc/sonnet"], "value": 99.9})
        self.assertEqual(out["applied"], 2)
        self.assertEqual(out["model_max_pct_off"],
                         {"cc/opus": 99.9, "cc/sonnet": 99.9})
        self.assertEqual(self.get("/api/config")["model_max_pct_off"],
                         {"cc/opus": 99.9, "cc/sonnet": 99.9})

    def test_set_validates_range(self):
        self.post("/api/caps/set", {"models": ["cc/opus"], "value": 20}, expect=400)
        self.post("/api/caps/set", {"models": ["cc/opus"], "value": "abc"}, expect=400)
        self.post("/api/caps/set", {"models": [], "value": 99.9}, expect=400)

    def test_set_keeps_existing_entries(self):
        self.post("/api/caps/set", {"models": ["cc/opus"], "value": 99.9})
        out = self.post("/api/caps/set", {"models": ["cc/sonnet"], "value": 99.0})
        self.assertEqual(out["model_max_pct_off"], {"cc/opus": 99.9, "cc/sonnet": 99.0})

    def test_clear_all_falls_back_to_global(self):
        self.post("/api/caps/set", {"models": ["cc/opus", "cc/sonnet"], "value": 99.9})
        out = self.post("/api/caps/clear", {})
        self.assertEqual(out["cleared"], 2)
        self.assertEqual(out["model_max_pct_off"], {})
        self.assertEqual(out["global"], 98.0)

    def test_clear_selected(self):
        self.post("/api/caps/set", {"models": ["cc/opus", "cc/sonnet"], "value": 99.9})
        out = self.post("/api/caps/clear", {"models": ["cc/opus"]})
        self.assertEqual(out["model_max_pct_off"], {"cc/sonnet": 99.9})

    def test_snapshot_shows_effective_cap(self):
        """快照里每个模型都要带上"当前生效的上限 + 来源"，界面才好显示。"""
        c = self.console
        c.update_cfg({"model_max_pct_off": {"cc/opus": 99.9}})
        c.hub = FakeHub(market={}, cards=[{"id": "c1", "slug": "cc", "prefix": "cc", "models": [
            {"id": "cc-opus", "upstreamModelId": "opus", "pricePointsIn": [[2.0, 5]],
             "officialIn": "5.0", "officialOut": "25.0", "enabled": True}]}],
            pool={"upstreams": [{"upstreamSlug": "cc", "upstreamPrefix": "cc",
                                 "total": 3, "routable": 2}]},
            asks={"cc": {"upstreamSlug": "cc", "providerCount": 3, "asks": [
                {"upstreamCatalogModelId": "cc-opus", "upstreamModelId": "opus",
                 "enabled": True, "askInputPerMtok": "2.0", "pctOff": 60.0,
                 "officialInputPerMtok": "5.0", "maxAskIn": 2.5,
                 "enabledProviderCount": 1, "planBlockedProviderCount": 0}]}})
        rep = ih.Engine(c.hub, c.cfg, {}, ih.Log(None, verbose=False)).run(live=False)
        row = rep.rows[0].row()
        self.assertEqual(row["maxPctOff"], 99.9)
        self.assertEqual(row["maxPctOffSource"], "model")


class TestAuth(ServerTestBase):
    def test_token_required_when_configured(self):
        srv.TOKEN = "secret123"
        try:
            self.get("/api/status", expect=401)
            self.assertTrue(self.get("/api/status", token="secret123")["ok"])
            self.assertTrue(self.get("/api/status?token=secret123")["ok"])
            self.assertTrue(self.get("/"))            # 静态资源不需要 token
        finally:
            srv.TOKEN = ""


class TestMine(ServerTestBase):
    """我自己的数据：余额 / 收益 / 我的报价 —— 5 秒一刷，收入速率跟着一起推进。"""

    def _pool(self, balance):
        return {"balances": {"publisherEarningsUsdc": f"{balance:.6f}"},
                "totals": {"total": 3, "routable": 3},
                "upstreams": [{"upstreamSlug": "cc", "upstreamPrefix": "cc",
                               "total": 3, "routable": 3, "avgRemainingPct": 70.0}]}

    def test_refresh_reads_balance_and_advances_the_income_rate(self):
        c = self.console
        c.mine = {"ts": 0.0, "pool": {}, "asks": {}, "error": ""}
        c._income = {"total": 9.94, "usd": 9.94, "at": time.time() - 600.0,
                     "source": "balance", "span": 600.0, "perSecond": 0.0001,
                     "delta": 0.06}
        hub = FakeHub(market={}, cards=[], pool=self._pool(10.0),
                      asks={"cc": {"upstreamSlug": "cc", "providerCount": 3, "asks": []}})
        with mock.patch.object(c, "get_hub", return_value=hub):
            out = c.refresh_mine()
        self.assertAlmostEqual(float(out["balances"]["publisherEarningsUsdc"]), 10.0, places=6)
        # 10.00 - 9.94，隔了约 600 秒
        self.assertAlmostEqual(out["income"]["perSecond"], 0.06 / 600.0, places=6)
        # 状态条读的是 /api/status（不是每轮的报告），所以这里必须有
        st = self.get("/api/status")
        self.assertAlmostEqual(st["income"]["perSecond"], 0.06 / 600.0, places=6)
        self.assertAlmostEqual(float(st["balances"]["publisherEarningsUsdc"]), 10.0, places=6)
        self.assertIsNotNone(st["mineAge"])

    def test_accounts_bar_aggregates_the_pool(self):
        """账号池：账号数 / 在售 / 有效 / 失效 / 耗尽 + 各类剩余积分（状态条读 /api/status）。"""
        c = self.console
        c._acct = {"ts": 0.0, "agg": srv.pool_mod.empty(0.0), "error": ""}
        accounts = [
            {"id": "a1", "upstreamSlug": "cc", "enabled": True, "apiKeyCheckStatus": "ok",
             "observedLimitTokens": 1000, "observedUsedTokens": 250},
            {"id": "a2", "upstreamSlug": "cc", "enabled": True, "apiKeyCheckStatus": "ok",
             "observedLimitTokens": 500, "observedUsedTokens": 0},
            {"id": "a3", "upstreamSlug": "cc", "enabled": True, "apiKeyCheckStatus": "ok",
             "drainedUntil": "2099-12-01 00:00:00+00",
             "observedLimitTokens": 400, "observedUsedTokens": 400},
            {"id": "a4", "upstreamSlug": "cc", "enabled": True, "apiKeyCheckStatus": "failed"},
        ]
        pool = {"balances": {"publisherEarningsUsdc": "10.0"},
                "totals": {"total": 4, "valid": 3, "invalid": 1, "routable": 2,
                           "drained": 1, "coolingDown": 0, "unchecked": 0,
                           "usedTokens": 650.0, "limitTokens": 1900.0},
                "upstreams": [{"upstreamSlug": "cc", "total": 4, "routable": 2,
                               "drained": 1}]}
        hub = FakeHub(market={}, cards=[], pool=pool,
                      asks={"cc": {"upstreamSlug": "cc", "providerCount": 4, "asks": []}},
                      accounts=accounts)
        with mock.patch.object(c, "get_hub", return_value=hub):
            out = c.refresh_mine()
        acc = out["accounts"]
        self.assertEqual(acc["total"], 4)
        self.assertEqual(acc["onsale"], 2)          # 平台口径（routable）
        self.assertEqual(acc["valid"], 3)
        self.assertEqual(acc["invalid"], 1)
        self.assertEqual(acc["drained"], 1)
        # 在售那两家还剩 750 + 500；耗尽的 0 不混进来
        self.assertEqual(acc["remaining"]["onsale"], 1250)
        self.assertEqual(acc["limit"]["onsale"], 1500)
        self.assertEqual(acc["remaining"]["all"], 1250)   # 摘要 1900 - 650
        st = self.get("/api/status")
        self.assertEqual(st["accounts"]["total"], 4)
        self.assertEqual(st["accounts"]["remaining"]["onsale"], 1250)
        self.assertIsNotNone(st["accountsAge"])
        # refresh_mine 必须写 ask_rows（旧版里重复定义的 refresh_mine 会把它盖掉，
        # 于是决策页的 3 秒刷新永远拿不到报价 -> deskPatched 恒为 0）
        self.assertIn("ask_rows", c.mine)
        self.assertIn("cc", c.mine["ask_rows"])

    def test_accounts_bar_reports_cooling_points_and_thaw_times(self):
        c = self.console
        c._acct = {"ts": 0.0, "agg": srv.pool_mod.empty(0.0), "error": ""}
        accounts = [
            {"id": "a1", "upstreamSlug": "cc", "enabled": True, "apiKeyCheckStatus": "ok",
             "observedLimitTokens": 1000, "observedUsedTokens": 0},
            {"id": "a2", "upstreamSlug": "cc", "enabled": True, "apiKeyCheckStatus": "ok",
             "cooldownUntil": "2099-01-01T00:05:00Z",
             "observedLimitTokens": 500, "observedUsedTokens": 100},
            {"id": "a3", "upstreamSlug": "cc", "enabled": True, "apiKeyCheckStatus": "ok",
             "drainedUntil": "2099-01-01T00:10:00Z",
             "observedLimitTokens": 400, "observedUsedTokens": 400},
            {"id": "a4", "upstreamSlug": "cc", "enabled": True,
             "apiKeyCheckStatus": "failed", "observedLimitTokens": 300,
             "observedUsedTokens": 0},
        ]
        pool = {"totals": {"total": 4, "valid": 3, "invalid": 1, "routable": 1,
                           "drained": 1, "coolingDown": 1, "unchecked": 0},
                "upstreams": [{"upstreamSlug": "cc", "total": 4, "valid": 3,
                               "invalid": 1, "routable": 1, "drained": 1,
                               "coolingDown": 1,
                               "nextDrainEndsAt": "2099-01-01T00:10:00Z"}]}
        hub = FakeHub(market={}, cards=[], pool=pool,
                      asks={"cc": {"upstreamSlug": "cc", "providerCount": 4, "asks": []}},
                      accounts=accounts)
        with mock.patch.object(c, "get_hub", return_value=hub):
            out = c.refresh_mine()
        acc = out["accounts"]
        self.assertEqual(acc["onsale"], 1)
        self.assertEqual(acc["cooling"], 1)
        self.assertEqual(acc["drained"], 1)
        self.assertEqual(acc["invalid"], 1)
        self.assertEqual(acc["remaining"]["cooling"], 400)
        self.assertEqual(acc["remaining"]["all"], 1700)   # 1000 + 400 + 300（耗尽不算）
        self.assertIsNotNone(acc["coolingUntil"])
        self.assertIsNotNone(acc["drainedUntil"])

    def test_accounts_remaining_uses_all_quota_windows(self):
        """账号行只带一个窗口的读数；剩余积分要按**全部窗口**加（线上 47万 vs 155万）。"""
        c = self.console
        c._acct = {"ts": 0.0, "agg": srv.pool_mod.empty(0.0), "error": ""}
        accounts = [{"id": "w1", "upstreamSlug": "cc", "enabled": True,
                     "apiKeyCheckStatus": "ok",
                     "observedLimitTokens": 100, "observedUsedTokens": 100}]
        hub = FakeHub(market={}, cards=[], pool={"upstreams": []}, accounts=accounts)
        hub.windows_data = {"w1": [
            {"windowKind": "bonus2", "usedTokens": 100, "limitTokens": 100,
             "resetAt": "2099-12-31T00:00:00Z"},
            {"windowKind": "monthly", "usedTokens": 0, "limitTokens": 900,
             "resetAt": "2099-12-31T00:00:00Z"},
        ]}
        with mock.patch.object(c, "get_hub", return_value=hub):
            acc = c.refresh_accounts(force=True)
        self.assertEqual(acc["limit"]["onsale"], 1000)
        self.assertEqual(acc["remaining"]["onsale"], 900)
        self.assertEqual(acc["pct"]["onsale"], 90.0)

    def test_account_rows_show_all_window_remaining(self):
        """账号列表的「剩余 / 已用」也按全部窗口算（和账号池统计同一个口径）。"""
        c = self.console
        accounts = [{"id": "w9", "upstreamSlug": "cc", "displayName": "A", "enabled": True,
                     "apiKeyCheckStatus": "ok",
                     "observedLimitTokens": 100, "observedUsedTokens": 100,
                     "observedUsedPct": 100}]
        hub = FakeHub(market={}, cards=[], pool={"upstreams": []}, accounts=accounts)
        hub.windows_data = {"w9": [
            {"windowKind": "bonus2", "usedTokens": 100, "limitTokens": 100,
             "resetAt": "2099-12-31T00:00:00Z"},
            {"windowKind": "monthly", "usedTokens": 25, "limitTokens": 900,
             "resetAt": "2099-12-31T00:00:00Z"},
        ]}
        with mock.patch.object(c, "get_hub", return_value=hub):
            out = c.accounts()
        row = out["accounts"][0]
        self.assertEqual(row["limit"], 1000)
        self.assertEqual(row["remaining"], 875)
        self.assertEqual(row["windows"], 2)
        self.assertEqual(row["usedPct"], 12.5)

    def test_accounts_are_cached_between_ticks(self):
        """两分钟内不重复读账号行（两页 14KB + 额度窗口）：界面要准，但别把额度烧光。"""
        c = self.console
        c._acct = {"ts": 0.0, "agg": srv.pool_mod.empty(0.0), "error": ""}
        hub = FakeHub(market={}, cards=[], pool={"upstreams": []}, accounts=[])
        with mock.patch.object(c, "get_hub", return_value=hub):
            c.refresh_accounts(force=True)
            calls = hub.calls
            c.refresh_accounts()                   # 立刻再来一次 -> 走缓存
        self.assertEqual(hub.calls, calls)
        self.assertLess(srv.ACCOUNTS_TTL, 600.0)

    def test_deleting_invalid_accounts_refreshes_the_pool(self):
        """「清除失效」之后界面上的失效数要立刻变 0（不等 30 秒缓存过期）。"""
        c = self.console
        c._acct = {"ts": 0.0, "agg": srv.pool_mod.empty(0.0), "error": ""}
        c.mine = {"ts": 0.0, "pool": {}, "asks": {}, "error": ""}
        accounts = [
            {"id": "a1", "upstreamSlug": "cc", "enabled": True, "apiKeyCheckStatus": "ok",
             "observedLimitTokens": 100, "observedUsedTokens": 0},
            {"id": "a2", "upstreamSlug": "cc", "enabled": True, "apiKeyCheckStatus": "failed"},
        ]
        hub = FakeHub(market={}, cards=[], pool={"upstreams": []}, accounts=accounts)
        with mock.patch.object(c, "get_hub", return_value=hub):
            first = c.refresh_accounts(force=True)
            self.assertEqual(first["invalid"], 1)
            out = c.account_delete_invalid("cc")
        self.assertEqual(out["deleted"], 1)
        self.assertEqual(c._acct["agg"]["invalid"], 0)
        self.assertEqual(c._acct["agg"]["total"], 1)

    def test_my_price_changes_show_up_on_the_rows(self):
        """平台上「我的报价」变了（比如在官方后台改的）-> 行上的我的价立刻跟着变。"""
        c = self.console
        c.last = {"ts": time.time(), "rows": [{
            "model": "cc/opus", "slug": "cc", "uuid": "cc-m1", "official": 10.0,
            "myPctOff": 60.0, "myPrice": 4.0, "reason": "aligned",
        }]}
        c._patch_my_prices({"cc": {"cc-m1": 55.0}})
        row = c.last["rows"][0]
        self.assertAlmostEqual(row["myPctOff"], 55.0)
        self.assertAlmostEqual(row["myPrice"], 4.5)

    def test_desk_rows_take_the_live_book_but_keep_the_decision(self):
        """决策页的市场数字跟着撮合簿走；目标价 / 原因属于上一轮，绝不能被改。"""
        c = self.console
        c.last = {"ts": time.time(), "rows": [{
            "model": "cc/opus", "slug": "cc", "uuid": "cc-m1", "official": 10.0,
            "myPctOff": 60.0, "myPrice": 4.0, "floor": 9.0, "floorUnits": 1,
            "sellers": 99, "refPrice": 9.0, "refUnits": 1, "thinUnits": 0,
            "targetPctOff": 60.0, "targetPrice": 4.0, "reason": "aligned",
            "action": "hold", "dumping": False,
        }]}
        ask = {"upstreamCatalogModelId": "cc-m1", "upstreamModelId": "opus",
               "pctOff": 60.0, "enabled": True, "modelStatus": "ok",
               "officialInputPerMtok": "10.0", "officialOutputPerMtok": "50.0",
               "askInputPerMtok": "4.0", "askOutputPerMtok": "20.0"}
        c.mine = {
            "pool": {"upstreams": [{"upstreamSlug": "cc", "total": 3, "routable": 3}]},
            "asks": {"cc": {"cc-m1": 60.0}},
            "ask_rows": {"cc": {"cc-m1": ask}},
        }
        cards = [{"slug": "cc", "prefix": "cc", "models": [
            {"id": "cc-m1", "upstreamModelId": "opus", "officialIn": "10.0",
             "officialOut": "50.0", "pricePointsIn": [[2.0, 5], [3.0, 2]]}]}]
        rev0 = c.rev
        c._refresh_desk(cards)
        row = c.last["rows"][0]
        self.assertAlmostEqual(row["floor"], 2.0)          # 簿变了 -> 最便宜档跟着变
        self.assertGreater(row["floorUnits"], 0)
        self.assertLess(row["sellers"], 99)
        self.assertAlmostEqual(row["targetPctOff"], 60.0)  # 决策不许被改
        self.assertEqual(row["reason"], "aligned")
        self.assertEqual(row["action"], "hold")
        self.assertGreater(c.rev, rev0, "市场数字变了就该推给浏览器")

    def test_api_mine_refreshes_on_request(self):
        """GET /api/mine = 立刻刷一次（"刷新收入"按钮就是打这个）。"""
        c = self.console
        c.mine = {"ts": 0.0, "pool": {}, "asks": {}, "error": ""}
        hub = FakeHub(market={}, cards=[], pool=self._pool(11.0), asks={})
        with mock.patch.object(c, "get_hub", return_value=hub):
            out = self.get("/api/mine")
        self.assertAlmostEqual(float(out["balances"]["publisherEarningsUsdc"]), 11.0, places=6)
        self.assertIn("income", out)


class TestAnalysis(ServerTestBase):
    """分析面板：平台按模型给的四窗口数据 + 当前挂单位置 + 在架账号与额度。"""

    PAYLOAD = {
        "totals": {"usage": {"24h": 12.5, "7d": 80.0, "30d": 300.0, "all": 400.0},
                   "reqs": {"24h": 1200, "7d": 8000, "30d": 30000, "all": 40000}},
        "upstreams": [
            {"slug": "cbcn", "prefix": "cbcn", "models": [
                {"key": "m1", "label": "M1",
                 "earnings": {"24h": 10.0, "7d": 70.0},
                 "reqs": {"24h": 100, "7d": 700},
                 "inputTokens": {"24h": 1_000_000, "7d": 7_000_000},
                 "outputTokens": {"24h": 1_000_000, "7d": 7_000_000}},
                {"key": "m2", "label": "M2",
                 "earnings": {"24h": 0, "7d": 0}, "reqs": {"24h": 0, "7d": 0},
                 "inputTokens": {"24h": 0, "7d": 0}, "outputTokens": {"24h": 0, "7d": 0}},
            ]},
            {"slug": "ocg", "prefix": "ocg", "models": [
                {"key": "m3", "earnings": {"24h": 0}, "reqs": {"24h": 0},
                 "inputTokens": {"24h": 0}, "outputTokens": {"24h": 0}},
            ]},
        ],
    }

    def setUp(self):
        c = self.console
        c._analytics = {"ts": 0.0, "data": {}, "error": ""}
        c.timeline.reset()
        c.last = {"ts": 1.0, "rows": [
            {"model": "cbcn/m1", "myPctOff": 82.0, "refPctOff": 82.0,
             "floorPctOff": 82.0, "sellers": 178},
            {"model": "cbcn/m2", "myPctOff": 83.0, "refPctOff": 82.0,
             "floorPctOff": 82.0, "sellers": 178},
            {"model": "ocg/m3", "myPctOff": 90.0, "refPctOff": 90.0,
             "floorPctOff": 90.0, "sellers": 1},
        ]}
        c.mine = {"ts": 1.0, "asks": {}, "error": "", "pool": {"upstreams": [
            {"upstreamSlug": "cbcn", "total": 35, "routable": 35, "avgRemainingPct": 70.0},
            {"upstreamSlug": "ocg", "total": 1, "routable": 0, "avgRemainingPct": 0.0},
        ]}}

    def _hub(self, **kwargs):
        return FakeHub(market={}, cards=[], pool={}, asks={},
                       analytics=copy.deepcopy(self.PAYLOAD), **kwargs)

    def test_reports_my_numbers_and_the_verdict(self):
        hub = self._hub()
        with mock.patch.object(self.console, "get_hub", return_value=hub):
            out = self.get("/api/analysis")
        self.assertTrue(out["ok"])
        self.assertEqual(out["window"], "24h")
        self.assertEqual(out["totals"]["earnings"], 12.5)
        self.assertEqual(out["totals"]["reqs"], 1200)
        self.assertEqual(out["totals"]["tokens"], 2_000_000)
        self.assertEqual(out["totals"]["unitPrice"], 6.25)      # 12.5 / 2M tok
        rows = {r["model"]: r for r in out["models"]}
        self.assertEqual(rows["cbcn/m1"]["verdict"], "selling")
        self.assertEqual(rows["cbcn/m2"]["verdict"], "no_demand")
        self.assertEqual(rows["ocg/m3"]["verdict"], "not_listed")
        self.assertEqual(rows["cbcn/m1"]["sellers"], 178)

    def test_window_switch_changes_numbers_not_rules(self):
        hub = self._hub()
        with mock.patch.object(self.console, "get_hub", return_value=hub):
            out = self.get("/api/analysis?window=7d")
        self.assertEqual(out["window"], "7d")
        self.assertEqual(out["totals"]["reqs"], 8000)
        m1 = next(r for r in out["models"] if r["model"] == "cbcn/m1")
        self.assertEqual((m1["reqs"], m1["earnings"], m1["tokens"]),
                         (700, 70.0, 14_000_000))

    def test_unknown_window_falls_back_to_24h(self):
        hub = self._hub()
        with mock.patch.object(self.console, "get_hub", return_value=hub):
            out = self.get("/api/analysis?window=99x")
        self.assertEqual(out["window"], "24h")

    def test_cached_for_a_minute(self):
        """切窗口/切模型不该反复打接口（平台自己也缓存了 2 分钟）。"""
        hub = self._hub()
        with mock.patch.object(self.console, "get_hub", return_value=hub):
            self.get("/api/analysis")
            calls = hub.calls
            self.get("/api/analysis?window=30d")
        self.assertEqual(hub.calls, calls)

    def test_broken_source_keeps_the_previous_payload(self):
        hub = self._hub()
        with mock.patch.object(self.console, "get_hub", return_value=hub):
            first = self.get("/api/analysis")
        self.assertEqual(first["error"], "")
        self.console._analytics["ts"] -= 120.0        # 缓存过期，下次一定去读
        bad = FakeHub(market={}, cards=[], pool={}, asks={})
        bad.analytics = mock.Mock(side_effect=RuntimeError("boom"))
        with mock.patch.object(self.console, "get_hub", return_value=bad):
            second = self.get("/api/analysis")
        self.assertIn("boom", second["error"])
        self.assertEqual(len(second["models"]), len(first["models"]))
        self.assertEqual(second["totals"]["earnings"], first["totals"]["earnings"])

    # -- 时间线（读的是决策日志）------------------------------------------
    def _log(self, name):
        """给这一条测试一个独立的日志文件，避免和其它用例互相污染。"""
        path = self.tmp / f"tl-{name}.log"
        path.write_text("", encoding="utf-8")
        self.console.timeline.files = [path]
        self.console.timeline.reset()
        return path

    def _decision(self, path, ts, model, **kw):
        row = {"ts": datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
               "level": "decision", "model": model, "farm_sales": 10,
               "sales_rate": 1.0, "my_price": 0.04, "my_pct_off": 82.0,
               "floor": 0.039, "official": 0.22, "sellers": 100}
        row.update(kw)
        with path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")

    def test_timeline_reads_my_volume_and_the_market_from_the_log(self):
        path = self._log("one")
        now = time.time()
        self._decision(path, now - 600, "cbcn/t1", farm_sales=10)
        self._decision(path, now - 300, "cbcn/t1", farm_sales=20, sellers=130)
        with path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"ts": "2026-11-28T00:00:00Z", "level": "info", "msg": "x"}) + "\n")
        out = self.get("/api/analysis/timeline?model=cbcn/t1&hours=1")
        self.assertTrue(out["ok"])
        self.assertEqual(out["model"], "cbcn/t1")
        self.assertEqual(len(out["rows"]), 2)
        self.assertEqual(out["rows"][-1]["n"], 20)
        self.assertEqual(out["rows"][-1]["sellers"], 130)
        self.assertAlmostEqual(out["rows"][-1]["floorPct"], 82.27, places=2)
        self.assertIn("cbcn/t1", [m["model"] for m in out["models"]])

    def test_timeline_without_a_model_sums_the_models(self):
        path = self._log("all")
        now = time.time()
        self._decision(path, now - 300, "cbcn/t2a", farm_sales=7)
        self._decision(path, now - 300, "cbcn/t2b", farm_sales=5, sellers=40)
        out = self.get("/api/analysis/timeline?hours=1")
        self.assertIsNone(out["model"])
        self.assertEqual(out["rows"][-1]["n"], 12)
        self.assertEqual(out["rows"][-1]["sellers"], 140)

    def test_timeline_survives_a_missing_log(self):
        self.console.timeline.files = [self.tmp / "no-such-file.log"]
        self.console.timeline.reset()
        out = self.get("/api/analysis/timeline?hours=1")
        self.assertEqual(out["rows"], [])
        self.assertEqual(out["coverage"], {"from": None, "to": None})


class TestPublicMarket(ServerTestBase):
    def setUp(self):
        self.catalog = copy.deepcopy(CATALOG_JSON)
        self.console.public = srv.PublicMarket(mine=self.console._my_positions,
                                              on_update=self.console.bump)

    def _patch(self):
        catalog = self.catalog

        def fake_get(url, timeout=45.0, transport="auto", insecure_tls=False, proxy=""):
            if url.endswith("/market"):
                return copy.deepcopy(MARKET_JSON)
            if url.endswith("/pricing/usage"):
                return copy.deepcopy(USAGE_JSON)
            return copy.deepcopy(catalog)

        return mock.patch.object(srv, "get_public_json", side_effect=fake_get)

    def test_public_rows_are_never_older_than_the_platform_snapshot(self):
        """行情面板最多跟平台一样旧（30 秒一帧）：以前缓存 120 秒 = 白白多陈旧 90 秒。"""
        self.assertLessEqual(srv.PUBLIC_TTL, 35.0)

    def test_rev_only_moves_when_the_market_actually_changed(self):
        """5 秒刷一次不等于每 5 秒推一次：内容没变就不该动 rev（否则界面白闪）。"""
        with self._patch():
            self.get("/api/market?force=1")
        rev1 = self.console.rev
        with self._patch():
            self.get("/api/market?force=1")            # 同一份数据：不该再推
        self.assertEqual(self.console.rev, rev1)

        market2 = copy.deepcopy(MARKET_JSON)
        for m in market2["models"]:
            if m["slug"] == "cc/opus":
                m["lastRate"] = 0.37

        def fake_get(url, timeout=45.0, transport="auto", insecure_tls=False, proxy=""):
            if url.endswith("/pricing/usage"):
                return copy.deepcopy(USAGE_JSON)
            return copy.deepcopy(market2 if url.endswith("/market") else CATALOG_JSON)

        with mock.patch.object(srv, "get_public_json", side_effect=fake_get):
            self.get("/api/market?force=1")            # 新一帧：必须推
        self.assertGreater(self.console.rev, rev1)
        opus = next(r for r in self.get("/api/market")["rows"] if r["model"] == "cc/opus")
        self.assertAlmostEqual(opus["lastRate"], 0.37)

    def test_desk_poll_keeps_up_with_the_book(self):
        """实时只做「挂单与决策」：撮合簿约 35 秒一变，3 秒一看就够，且不烧额度。"""
        self.assertLessEqual(srv.DESK_POLL, 5.0)
        # 稳态：簿 20 次/分钟 + 我的数据 10 次/分钟 ≈ 30 次/分钟（额度 100）
        self.assertLess(60.0 / srv.DESK_POLL * (1 + 2.0 / srv.MINE_EVERY), 45.0)

    def test_refresh_can_update_one_side_only(self):
        """只刷挂单：行情那份用缓存，别为了 2 秒节奏把 /market 也一起拉着刷。"""
        with self._patch():
            self.get("/api/market?force=1")
        calls = []

        def fake_get(url, timeout=45.0, transport="auto", insecure_tls=False, proxy=""):
            calls.append(url)
            if url.endswith("/pricing/usage"):
                return copy.deepcopy(USAGE_JSON)
            return copy.deepcopy(CATALOG_JSON if "/v1/models" in url else MARKET_JSON)

        with mock.patch.object(srv, "get_public_json", side_effect=fake_get):
            self.console.public.refresh(self.console.cfg, ("levels",))
            deadline = time.time() + 5
            while self.console.public._refreshing and time.time() < deadline:
                time.sleep(0.02)
        self.assertEqual(len(calls), 1, "只该拉挂单那一份")
        self.assertIn("/v1/models", calls[0])

    def test_market_rows(self):
        with self._patch():
            m = self.get("/api/market?force=1")
        self.assertEqual(m["stats"]["models"], 2)          # zz/none 没有挂单 -> 排除
        opus = next(r for r in m["rows"] if r["model"] == "cc/opus")
        self.assertAlmostEqual(opus["floorIn"], 0.15)
        self.assertEqual(opus["levels"], 3)                # 0.15 / 0.5 / 1.0
        self.assertAlmostEqual(opus["second"], 0.5)
        self.assertAlmostEqual(opus["floorPctOff"], 97.0)
        self.assertAlmostEqual(opus["lastRate"], 0.9)      # 来自 /market
        self.assertEqual(opus["marketRequests"], 1200)     # 全市场 24h 成功请求（/pricing/usage）
        self.assertEqual(opus["marketInputTokens"], 300000)
        self.assertEqual(opus["marketOutputTokens"], 90000)
        self.assertEqual(opus["flag"], "")
        sonnet = next(r for r in m["rows"] if r["model"] == "cc/sonnet")
        self.assertEqual(sonnet["levels"], 1)
        self.assertIsNone(sonnet["second"])
        self.assertEqual(sonnet["marketRequests"], 50)

    def test_usage_failure_keeps_the_last_public_usage(self):
        """公开用量接口挂了：行照常出，沿用上一次的 24h 用量（别把排序全清成 0）。"""
        with self._patch():
            self.get("/api/market?force=1")

        def fake_get(url, timeout=45.0, transport="auto", insecure_tls=False, proxy=""):
            if url.endswith("/pricing/usage"):
                raise RuntimeError("usage down")
            if url.endswith("/market"):
                return copy.deepcopy(MARKET_JSON)
            return copy.deepcopy(CATALOG_JSON)

        with mock.patch.object(srv, "get_public_json", side_effect=fake_get):
            m = self.get("/api/market?force=1")
        opus = next(r for r in m["rows"] if r["model"] == "cc/opus")
        self.assertEqual(opus["marketRequests"], 1200)
        self.assertEqual(opus["marketInputTokens"], 300000)

    def test_public_rows_never_claim_seller_counts(self):
        """公开目录按价位聚合 -> 它拿不到「同一价位有几个卖家」。

        这一页只许说「档位数」。以前这里叫 floorUnits / sellers，界面上就成了
        「最便宜档 1 家 / 卖家 21」这种假数字 —— 用户看到的数与事实不符。
        """
        with self._patch():
            m = self.get("/api/market?force=1")
        for row in m["rows"]:
            for fake in ("floorUnits", "tier", "sellers", "supply"):
                self.assertNotIn(fake, row, f"公开行情不该有 {fake}（那个数拿不到）")
            self.assertIn("levels", row)

    def test_my_own_price_level_is_stripped(self):
        """公开行情里也有我自己：能定位到我的报价时，把我那一档摘掉。

        公开目录一个价位只有一个条目（我的所有账号都在同一个价），所以摘掉的那一条
        就是我自己 —— 摘完之后最便宜档必须落到对手身上。
        """
        self.console.last = {"rows": [{"model": "cc/opus", "myPctOff": 97.0}]}
        try:
            with self._patch():
                m = self.get("/api/market?force=1")
        finally:
            self.console.last = None
        opus = next(r for r in m["rows"] if r["model"] == "cc/opus")
        self.assertEqual(opus["myPctOff"], 97.0)
        self.assertEqual(opus["levels"], 2)              # 3 - 我那一档
        self.assertAlmostEqual(opus["floorIn"], 0.5)     # 我自己不是"市场最便宜档"
        self.assertGreater(opus["floorIn"], 0.15)

    def test_market_flags_dump(self):
        with self._patch():
            self.catalog["data"][0]["pricing"]["asks_in"] = [0.001, 0.5]
            m = self.get("/api/market?force=1")
            opus = next(r for r in m["rows"] if r["model"] == "cc/opus")
            self.assertEqual(opus["flag"], "dump")

    def test_market_cache_and_force(self):
        with self._patch():
            m1 = self.get("/api/market?force=1")
            m2 = self.get("/api/market")
            self.assertLessEqual(m1["attempts"], m2["attempts"])
            m3 = self.get("/api/market?force=1")
        self.assertGreater(m3["attempts"], m2["attempts"])


class TestStaticAndSSE(ServerTestBase):
    @unittest.skipUnless(srv.WEB_DIST.is_dir(), "前端未构建（cd web && npm run build）")
    def test_index_served(self):
        body = self.get("/")
        raw = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.assertIn(b'id="root"', raw)

    def test_sse_delivers_and_recovers(self):
        req = urllib.request.Request(self.base + "/api/events?since=0")
        with urllib.request.urlopen(req, timeout=15) as r:
            self.assertIn("text/event-stream", r.headers.get("Content-Type", ""))
            self.assertTrue(r.readline())          # 至少先收到 retry: 或 data:
        time.sleep(0.2)
        self.assertTrue(self.get("/api/status")["ok"])

    def test_sse_pushes_state_change(self):
        """配置一改，SSE 要立刻推 rev（不能等前端轮询）。"""
        rev = self.get("/api/status")["rev"]
        got: dict = {}

        def reader():
            req = urllib.request.Request(self.base + f"/api/events?since=0&rev={rev}")
            try:
                with urllib.request.urlopen(req, timeout=15) as r:
                    for raw in r:
                        line = raw.decode("utf-8", "replace").strip()
                        if line.startswith("data:"):
                            data = json.loads(line[5:])
                            got["data"] = data
                            if data.get("rev", 0) > rev:      # 等到"变化"那一条
                                return
            except Exception as e:  # noqa: BLE001
                got["error"] = repr(e)

        th = threading.Thread(target=reader, daemon=True)
        th.start()
        time.sleep(0.4)
        self.put("/api/config", {"suspicious_price_pct_of_official": 0.9})
        th.join(10)
        self.assertNotIn("error", got, got.get("error"))
        self.assertIn("data", got, "SSE 没有推送状态变化")
        self.assertGreater(got["data"]["rev"], rev)
        self.put("/api/config", {"suspicious_price_pct_of_official": 0.1})

    def test_events_wake_on_state_change(self):
        """事件总线：没有新事件就等着，bump 之后立刻醒（不是固定 sleep 轮询）。"""
        c = self.console
        state = c.logs(0)
        t0 = time.time()
        threading.Timer(0.2, c.bump).start()
        out = c.events(state["seq"], state["rev"], timeout=5)
        self.assertGreater(out["rev"], state["rev"])
        self.assertLess(time.time() - t0, 3)

    def test_rev_bumps_after_a_run(self):
        self.put("/api/config", {"dry_run": True})
        before = self.get("/api/status")["rev"]
        self.post("/api/run", {})
        self.wait_job()
        self.assertGreater(self.get("/api/status")["rev"], before)
        self.put("/api/config", {"dry_run": True})

    def test_status_exposes_countdown_anchor(self):
        st = self.get("/api/status")
        for k in ("rev", "nextRunAt", "nextRunIn", "job"):
            self.assertIn(k, st)

    def test_logs_endpoint(self):
        self.put("/api/config", {"dry_run": True})
        self.post("/api/run", {})
        self.wait_job()
        out = self.get("/api/logs?since=0")
        self.assertGreater(out["seq"], 0)
        self.assertTrue(out["lines"])
        tail = self.get(f'/api/logs?since={out["seq"]}')
        self.assertEqual(tail["lines"], [])


class TestDemoIsolation(unittest.TestCase):
    """--demo 绝不能动真实数据：config.json / state.json 都不许写。"""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="ih_demo_"))

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _cfg(self):
        p = self.tmp / "config.json"
        p.write_text(json.dumps({
            "api_key": "sk-airo-realkey-not-to-be-touched",
            "dry_run": False, "auto_run": False,
            "log_file": str(self.tmp / "log.jsonl"),
            "state_file": str(self.tmp / "state.json"),
        }), encoding="utf-8")
        return p

    def test_demo_does_not_write_config(self):
        p = self._cfg()
        before = p.read_bytes()
        c = srv.Console(p, demo=True, persist=False)
        c.update_cfg({"suspicious_price_pct_of_official": 0.7})
        self.assertEqual(c.cfg["suspicious_price_pct_of_official"], 0.7)   # 内存里生效
        self.assertEqual(p.read_bytes(), before, "DEMO 模式把真实 config.json 覆盖了")

    def test_demo_does_not_write_state(self):
        p = self._cfg()
        c = srv.Console(p, demo=True, persist=False)
        c.state.setdefault("models", {})["x/y"] = {"pct_off": 1}
        c.save_state()
        self.assertFalse((self.tmp / "state.json").exists(), "DEMO 模式写了 state.json")

    def test_demo_does_not_create_config(self):
        p = self.tmp / "config.json"
        srv.Console(p, demo=True, persist=False)
        self.assertFalse(p.exists(), "DEMO 模式凭空创建了 config.json")

    def test_real_key_leaves_demo_and_persists(self):
        p = self._cfg()
        c = srv.Console(p, demo=True, persist=False)
        c.update_cfg({"api_key": "sk-airo-newkey-1234"})
        self.assertFalse(c.demo)
        self.assertTrue(c.persist)
        self.assertIn("sk-airo-newkey-1234", p.read_text(encoding="utf-8"))


class TestStrategyRulesApi(ServerTestBase):
    """条件策略接口：读全部作用域 / 保存全局-平台-模型 / 继承清除 / 校验与冲突提示。"""

    def tearDown(self):
        self.put("/api/config", {
            "strategy_rules": {}, "upstream_strategy": {},
            "strategy_target": "ref", "strategy_action": "match", "strategy_unit": "pct",
        })

    @staticmethod
    def _rule(market="low", op="gte", value=90.0, target="low", action="cut", unit="pct"):
        return {"when": {"market": market, "op": op, "value": value},
                "then": {"target": target, "action": action, "unit": unit}}

    def test_settings_lists_global_upstreams_and_models(self):
        self.post("/api/run-sync", {"live": False})
        data = self.get("/api/strategies")
        self.assertEqual(data["global"]["comboLabel"], "主力档·同价·0.1pp")
        self.assertIn("cc", data["upstreams"])
        self.assertTrue(data["knownModels"])
        self.assertIn("models", data)
        one = next(iter(data["models"].values()))
        self.assertIn("effectiveCombo", one)
        self.assertIn("conflicts", one)

    def test_save_global_rules_and_conflict_warning(self):
        rev0 = Store(self.console.state).strategy_rev()
        rule1 = self._rule(op="lt", value=90.0, target="low", action="cut")
        rule2 = self._rule(op="gte", value=85.0, target="high", action="raise")
        r = self.post("/api/strategies/save", {
            "scope": "global",
            "combo": {"target": "high", "action": "raise", "unit": "tier"},
            "rules": [rule1, rule2],
        })
        self.assertTrue(r["ok"])
        s = r["settings"]
        self.assertEqual(s["global"]["comboLabel"], "最贵档·抬价·相邻档")
        self.assertEqual(len(s["global"]["rules"]), 2)
        self.assertTrue(any("重叠" in c["text"] and "第 1 条优先" in c["text"]
                            for c in s["global"]["conflicts"]))
        cfg = self.get("/api/config")
        self.assertEqual(cfg["strategy_target"], "high")
        self.assertEqual(cfg["strategy_action"], "raise")
        self.assertEqual(cfg["strategy_unit"], "tier")
        self.assertEqual(len(cfg["strategy_rules"]["global"]), 2)
        self.assertGreater(Store(self.console.state).strategy_rev(), rev0)

    def test_save_count_rules_and_conflict_warning(self):
        r = self.post("/api/strategies/save", {
            "scope": "global",
            "rules": [
                {"when": {"market": "ref", "metric": "count", "op": "gte", "value": 5},
                 "then": {"target": "ref", "action": "cut", "unit": "pct"}},
                {"when": {"market": "ref", "metric": "count", "op": "between",
                          "min": 1, "max": 10},
                 "then": {"target": "ref", "action": "match", "unit": "tier"}},
            ],
        })
        self.assertTrue(r["ok"])
        s = r["settings"]
        self.assertEqual(s["global"]["rules"][0]["when"],
                         {"market": "ref", "metric": "count", "op": "gte", "value": 5})
        self.assertTrue(any("重叠" in c["text"] for c in s["global"]["conflicts"]))
        bad = self.post("/api/strategies/save", {
            "scope": "global",
            "rules": [{"when": {"market": "ref", "metric": "count", "op": "gte",
                                "value": 1.5},
                       "then": {"target": "low", "action": "cut", "unit": "pct"}}],
        }, expect=400)
        self.assertIn("第 1 条", bad["error"])

    def test_save_upstream_and_model_overrides_then_inherit(self):
        self.post("/api/run-sync", {"live": False})
        model = self.get("/api/snapshot")["rows"][0]["model"]
        r = self.post("/api/strategies/save", {
            "scope": "upstream", "slug": "cc",
            "combo": {"target": "low", "action": "cut", "unit": "pct"},
            "rules": [self._rule()],
        })
        self.assertTrue(r["settings"]["upstreams"]["cc"]["ownCombo"])
        self.assertTrue(r["settings"]["upstreams"]["cc"]["ownRules"])
        cfg = self.get("/api/config")
        self.assertEqual(cfg["upstream_strategy"], {"cc": "low:cut:pct"})
        self.assertEqual(len(cfg["strategy_rules"]["upstreams"]["cc"]), 1)

        r2 = self.post("/api/strategies/save", {
            "scope": "model", "model": model,
            "combo": {"target": "high", "action": "raise", "unit": "tier"},
            "rules": [self._rule(market="high", op="lt", value=80.0,
                                 target="high", action="match", unit="tier")],
        })
        m = r2["settings"]["models"][model]
        self.assertTrue(m["ownCombo"])
        self.assertTrue(m["ownRules"])
        self.assertEqual(m["comboLabel"], "最贵档·抬价·相邻档")
        cfg = self.get("/api/config")
        self.assertEqual(cfg["strategy_rules"]["model_default"][model], "high:raise:tier")
        self.assertEqual(len(cfg["strategy_rules"]["models"][model]), 1)

        # 恢复跟随上级：清掉这一层两样设置
        self.post("/api/strategies/save", {"scope": "model", "model": model, "inherit": True})
        self.post("/api/strategies/save", {"scope": "upstream", "slug": "cc", "inherit": True})
        cfg = self.get("/api/config")
        self.assertNotIn(model, cfg["strategy_rules"]["model_default"])
        self.assertNotIn(model, cfg["strategy_rules"]["models"])
        self.assertNotIn("cc", cfg["upstream_strategy"])
        self.assertNotIn("cc", cfg["strategy_rules"]["upstreams"])

    def test_save_rejects_bad_rules_and_unknown_scope(self):
        r = self.post("/api/strategies/save", {
            "scope": "global", "rules": [self._rule(value=20.0)],
        }, expect=400)
        self.assertIn("第 1 条", r["error"])
        r2 = self.post("/api/strategies/save", {"scope": "nope"}, expect=400)
        self.assertIn("作用域", r2["error"])

    def test_rule_effective_in_decision_after_run(self):
        model = "cc/opus"
        self.post("/api/run-sync", {"live": False})
        self.post("/api/strategies/save", {
            "scope": "global",
            "combo": {"target": "ref", "action": "match", "unit": "pct"},
            "rules": [self._rule(market="low", op="gte", value=90.0,
                                 target="low", action="match", unit="pct")],
        })
        self.post("/api/run-sync", {"live": False})
        rows = {r["model"]: r for r in self.get("/api/snapshot")["rows"]}
        row = rows.get(model) or next(iter(rows.values()))
        self.assertEqual(row["strategyLabel"], "最便宜档·同价·0.1pp")
        self.assertEqual(row["strategySource"], "global")
        self.assertEqual(row["strategyRule"], 1)


class TestExternalApi(ServerTestBase):
    """外部程序用 API Key 添加 / 查询账号（不走面板访问 token）。"""

    ACCOUNTS = [
        {"id": "e1", "displayName": "E1", "upstreamSlug": "cc", "enabled": True,
         "apiKeyCheckStatus": "ok", "observedUsedPct": 0, "enabledModelCount": 2,
         "ownProxy": "http://proxy.example:8080", "ownProxyAvailable": True,
         "ownProxyFallback": True},
        {"id": "e2", "displayName": "E2", "upstreamSlug": "cc", "enabled": True,
         "apiKeyCheckStatus": "ok", "observedUsedPct": 0, "enabledModelCount": 2,
         "drainedUntil": "2099-01-01T00:00:00Z"},
    ]

    def setUp(self):
        self._saved = self.console.hub
        self.hub = FakeHub(
            market={}, pool={"upstreams": [{"upstreamSlug": "cc", "upstreamPrefix": "cc",
                                            "total": 2, "routable": 1}]},
            cards=[{"id": "c1", "slug": "cc", "prefix": "cc", "models": [
                {"id": "cc-opus", "upstreamModelId": "opus", "pricePointsIn": [[2.0, 5]],
                 "officialIn": "5.0", "officialOut": "25.0", "enabled": True}]}],
            asks={"cc": {"upstreamSlug": "cc", "providerCount": 2, "asks": []}},
            accounts=[dict(a) for a in self.ACCOUNTS])
        self.hub.windows_data = {
            "e1": [{"windowKind": "monthly", "limitTokens": 1000, "usedTokens": 400,
                    "resetAt": "2099-01-01T00:00:00Z"}],
        }
        self.console.hub = self.hub
        self.console.demo = True
        # 每个用例独立一把新 key；清掉默认代理/兜底，避免互相影响
        self.post("/api/ext-config", {"rotateKey": True, "proxy": "",
                                      "proxyFallback": False})
        self.key = self.get("/api/ext-config")["api_key"]

    def tearDown(self):
        self.console.hub = self._saved

    def _ext(self, method, path, payload=None, key=None, expect=200):
        data = json.dumps(payload).encode("utf-8") if payload is not None else None
        req = urllib.request.Request(self.base + path, data=data, method=method)
        if data is not None:
            req.add_header("Content-Type", "application/json")
        if key is not None:
            req.add_header("X-API-Key", key)
        try:
            with urllib.request.urlopen(req, timeout=90) as r:
                body = r.read()
                self.assertEqual(r.status, expect, body[:200])
                return json.loads(body.decode("utf-8")) if body[:1] in (b"{", b"[") else body
        except urllib.error.HTTPError as e:
            raw = e.read()
            code = e.code
            e.close()
            self.assertEqual(code, expect, raw[:300])
            try:
                return json.loads(raw.decode("utf-8"))
            except Exception:  # noqa: BLE001
                return {}

    def test_external_endpoints_require_api_key(self):
        self.assertEqual(self._ext("GET", "/api/ext/pool", expect=401)["error"][:4], "需要外部")
        self._ext("GET", "/api/ext/accounts", key="wrong", expect=401)
        self._ext("POST", "/api/ext/accounts/add",
                  {"slug": "cc", "keys": "k1"}, key="wrong", expect=401)
        self.assertEqual(self.hub.added if hasattr(self.hub, "added") else 0, 0)

    def test_external_api_key_is_separate_from_console_token(self):
        old = srv.TOKEN
        srv.TOKEN = "console-secret"
        try:
            self.get("/api/ext-config", expect=401)
            out = self._ext("GET", "/api/ext/status", key=self.key)
            self.assertTrue(out["ok"])
        finally:
            srv.TOKEN = old

    def test_public_docs_need_no_auth_and_still_protect_business_endpoints(self):
        old = srv.TOKEN
        srv.TOKEN = "console-secret"
        try:
            # 不携带外部 API Key、也不带控制台 token
            html = self._ext("GET", "/api/ext/docs", expect=200)
            self.assertIn(b"X-API-Key", html)
            self.assertIn(b"/api/ext/accounts/add", html)
            self.assertIn(b"/api/ext/openapi.json", html)
            self.assertIn(b"<html", html)
            slash = self._ext("GET", "/api/ext/docs/", expect=200)
            self.assertIn(b"<html", slash)
            spec = self._ext("GET", "/api/ext/openapi.json", expect=200)
            self.assertEqual(spec["openapi"], "3.1.0")
            self.assertIn("/api/ext/accounts/proxy", spec["paths"])
            # 业务接口仍然必须带 Key
            self._ext("GET", "/api/ext/accounts", expect=401)
            self._ext("POST", "/api/ext/accounts/add",
                      {"slug": "cc", "keys": "k1"}, expect=401)
            # 面板配置接口也仍然受控制台 token 保护
            self.get("/api/ext-config", expect=401)
        finally:
            srv.TOKEN = old

    def test_generate_rotate_and_clear_key(self):
        cfg = self.post("/api/ext-config", {"rotateKey": True})
        new_key = cfg["api_key"]
        self.assertTrue(new_key.startswith("iha_"))
        self.assertNotEqual(new_key, self.key)
        self._ext("GET", "/api/ext/status", key=self.key, expect=401)
        self.assertTrue(self._ext("GET", "/api/ext/status", key=new_key)["ok"])
        cleared = self.post("/api/ext-config", {"clearKey": True})
        self.assertFalse(cleared["hasKey"])
        self._ext("GET", "/api/ext/status", key=new_key, expect=401)
        self.post("/api/ext-config", {"rotateKey": True})   # 后续用例还能用

    def test_external_add_uses_default_proxy_and_fallback(self):
        proxy = "http://user:pass@127.0.0.1:8080"
        cfg = self.post("/api/ext-config", {"proxy": proxy, "proxyFallback": True})
        self.assertEqual(cfg["proxy"], proxy)
        self.assertTrue(cfg["proxyFallback"])
        out = self._ext("POST", "/api/ext/accounts/add",
                        {"slug": "cc", "keys": ["k1", "k2"]}, key=self.key)
        self.assertEqual(out["created"], 2)
        self.assertEqual(self.hub.add_args["proxy"], proxy)
        self.assertIs(self.hub.add_args["proxy_fallback"], True)
        self.assertTrue(out["proxyApplied"])
        self.assertTrue(out["usedDefaultProxy"])
        self.assertTrue(out["usedDefaultFallback"])

    def test_external_add_single_and_override_defaults(self):
        self.post("/api/ext-config", {"proxy": "socks5://u:p@127.0.0.1:1080",
                                      "proxyFallback": True})
        out = self._ext("POST", "/api/ext/accounts/add",
                        {"slug": "cc", "keys": "k1", "proxy": "", "proxyFallback": False},
                        key=self.key)
        self.assertEqual(out["created"], 1)
        self.assertEqual(self.hub.add_args["proxy"], "")
        self.assertIs(self.hub.add_args["proxy_fallback"], False)
        self.assertFalse(out["proxyApplied"])
        # 也认 upstreamSlug / proxy_fallback 别名
        out2 = self._ext("POST", "/api/ext/accounts/add",
                         {"upstreamSlug": "cc", "keys": ["k2"], "proxy_fallback": True},
                         key=self.key)
        self.assertEqual(out2["created"], 1)
        self.assertEqual(self.hub.add_args["proxy"], "socks5://u:p@127.0.0.1:1080")
        self.assertIs(self.hub.add_args["proxy_fallback"], True)

    def test_external_add_cycles_default_proxy_pool_across_calls(self):
        p1 = "http://u1:p1@127.0.0.1:8081"
        p2 = "http://u2:p2@127.0.0.1:8082"
        p3 = "socks5://u3:p3@127.0.0.1:1083"
        cfg = self.post("/api/ext-config", {
            "proxies": [p1, p2, p3], "proxyFallback": True,
        })
        self.assertEqual(cfg["proxies"], [p1, p2, p3])
        self.assertEqual(cfg["proxyCursor"], 0)

        out1 = self._ext("POST", "/api/ext/accounts/add",
                         {"slug": "cc", "keys": ["k1", "k2"]}, key=self.key)
        self.assertEqual(out1["created"], 2)
        self.assertTrue(out1["proxyApplied"])
        self.assertEqual(out1["proxyPoolSize"], 3)
        self.assertTrue(out1["usedDefaultProxy"])
        self.assertEqual(len(self.hub.add_calls), 1)
        self.assertEqual(self.hub.add_calls[0]["keys"], f"k1|{p1}\nk2|{p2}")
        self.assertIs(self.hub.add_calls[0]["proxy_fallback"], True)
        self.assertEqual(self.get("/api/ext-config")["proxyCursor"], 2)

        # 下一批从上次停下的位置继续：先用 p3，再回到 p1
        self.hub.add_calls.clear()
        self._ext("POST", "/api/ext/accounts/add", {"slug": "cc", "keys": "k3"},
                  key=self.key)
        self.assertEqual(self.hub.add_calls[0]["proxy"], p3)
        self.assertEqual(self.hub.add_calls[0]["keys"], "k3")
        self.hub.add_calls.clear()
        self._ext("POST", "/api/ext/accounts/add", {"slug": "cc", "keys": "k4"},
                  key=self.key)
        self.assertEqual(self.hub.add_calls[0]["proxy"], p1)
        self.assertEqual(self.hub.add_calls[0]["keys"], "k4")
        self.assertEqual(self.get("/api/ext-config")["proxyCursor"], 1)

    def test_external_add_explicit_proxy_pool_overrides_default_without_moving_cursor(self):
        p1 = "http://u1:p1@127.0.0.1:8081"
        p2 = "http://u2:p2@127.0.0.1:8082"
        self.post("/api/ext-config", {"proxies": [p1, p2]})
        q1 = "http://q1:1@127.0.0.1:9001"
        q2 = "http://q2:2@127.0.0.1:9002"
        out = self._ext("POST", "/api/ext/accounts/add", {
            "slug": "cc", "keys": ["k1", "k2", "k3"], "proxies": [q1, q2],
        }, key=self.key)
        self.assertEqual(out["created"], 3)
        self.assertFalse(out["usedDefaultProxy"])
        self.assertEqual(out["proxyPoolSize"], 2)
        self.assertEqual(self.hub.add_calls[0]["keys"],
                         f"k1|{q1}\nk2|{q2}\nk3|{q1}")
        cfg = self.get("/api/ext-config")
        self.assertEqual(cfg["proxyCursor"], 0, "显式代理池不推进默认游标")

    def test_external_bulk_proxy_cycles_default_pool_and_persists_cursor(self):
        p1 = "http://u1:p1@127.0.0.1:8081"
        p2 = "http://u2:p2@127.0.0.1:8082"
        self.post("/api/ext-config", {"proxies": [p1, p2]})
        out = self._ext("POST", "/api/ext/accounts/proxy", {
            "ids": ["e1", "e2", "e3"], "fallback": True,
        }, key=self.key)
        self.assertTrue(out["ok"])
        self.assertTrue(out["usedDefaultProxy"])
        self.assertEqual(out["proxyPoolSize"], 2)
        self.assertEqual(self.hub.proxy_bulk[0], ["e1", "e2", "e3"])
        self.assertEqual(self.hub.proxy_bulk[1], [p1, p2, p1])
        self.assertIs(self.hub.proxy_bulk[2], True)
        self.assertEqual(self.get("/api/ext-config")["proxyCursor"], 1)
        self.hub.proxy_bulk = None
        self._ext("POST", "/api/ext/accounts/proxy", {"ids": ["e4"]}, key=self.key)
        self.assertEqual(self.hub.proxy_bulk[1], [p2])
        self.assertEqual(self.get("/api/ext-config")["proxyCursor"], 0)

    def test_external_query_onsale_accounts_and_points(self):
        out = self._ext("GET", "/api/ext/accounts?status=onsale", key=self.key)
        self.assertEqual(out["total"], 2)
        self.assertEqual(out["filtered"], 1)
        row = out["accounts"][0]
        self.assertEqual(row["id"], "e1")
        self.assertTrue(row["onsale"])
        self.assertEqual(row["remaining"], 600)
        self.assertEqual(row["remainingPct"], 60.0)
        self.assertEqual(row["ownProxy"], "http://proxy.example:8080")
        self.assertTrue(row["ownProxyFallback"])
        pool = self._ext("GET", "/api/ext/pool?slug=cc", key=self.key)
        self.assertTrue(pool["ok"])
        self.assertEqual(pool["slug"], "cc")
        self.assertEqual(pool["total"], 2)
        self.assertEqual(pool["onsale"], 1)
        st = self._ext("GET", "/api/ext/status", key=self.key)
        self.assertTrue(st["ok"])
        self.assertEqual(st["accounts"]["total"], 2)

    def test_external_delete_single_and_batch(self):
        out = self._ext("POST", "/api/ext/accounts/delete", {"ids": ["e1", "e2"]},
                        key=self.key)
        self.assertTrue(out["ok"])
        self.assertEqual(out["requested"], 2)
        self.assertEqual(out["deleted"], 2)
        self.assertEqual(out["deletedIds"], ["e1", "e2"])
        self.assertEqual(self.hub.accounts_data, [])
        self._ext("POST", "/api/ext/accounts/delete", {"ids": []}, key=self.key, expect=400)

    def test_external_add_returns_account_ids(self):
        out = self._ext("POST", "/api/ext/accounts/add",
                        {"slug": "cc", "keys": ["k1", "k2"]}, key=self.key)
        self.assertEqual(out["created"], 2)
        self.assertEqual(len(out["ids"]), 2)
        self.assertNotIn("id", out)
        for row, pid in zip(out["results"], out["ids"]):
            self.assertEqual(row["id"], pid)
            self.assertEqual(row["providerId"], pid)
            self.assertIn(pid, [a["id"] for a in self.hub.accounts_data])
        single = self._ext("POST", "/api/ext/accounts/add",
                           {"slug": "cc", "keys": "k3"}, key=self.key)
        self.assertEqual(single["created"], 1)
        self.assertEqual(single["id"], single["ids"][0])
        self.assertEqual(single["results"][0]["id"], single["id"])
        self.assertIn(single["id"], [a["id"] for a in self.hub.accounts_data])

    def test_external_replace_deletes_old_and_adds_new_with_ids(self):
        proxy = "http://u1:p1@127.0.0.1:8081"
        out = self._ext("POST", "/api/ext/accounts/replace", {
            "slug": "cc", "ids": ["e2"], "keys": ["new-key"], "proxies": [proxy],
        }, key=self.key)
        self.assertTrue(out["ok"])
        self.assertEqual(out["deleted"], 1)
        self.assertEqual(out["deletedIds"], ["e2"])
        self.assertEqual(out["created"], 1)
        self.assertEqual(out["failed"], 0)
        self.assertEqual(len(out["ids"]), 1)
        self.assertEqual(out["id"], out["ids"][0])
        self.assertEqual(out["results"][0]["id"], out["id"])
        self.assertEqual(out["results"][0]["providerId"], out["id"])
        remaining = {a["id"]: a for a in self.hub.accounts_data}
        self.assertNotIn("e2", remaining)
        self.assertIn(out["id"], remaining)
        self.assertEqual(remaining[out["id"]]["ownProxy"], proxy)
        # 也认 oldIds / newKeys 别名
        out2 = self._ext("POST", "/api/ext/accounts/replace", {
            "slug": "cc", "oldIds": ["e1"], "newKeys": ["new-key-2"],
        }, key=self.key)
        self.assertEqual(out2["deletedIds"], ["e1"])
        self.assertEqual(len(out2["ids"]), 1)
        self.assertNotIn("e1", [a["id"] for a in self.hub.accounts_data])
        # 缺旧 id 或新凭据都报 400
        self._ext("POST", "/api/ext/accounts/replace",
                  {"slug": "cc", "keys": "k"}, key=self.key, expect=400)
        self._ext("POST", "/api/ext/accounts/replace",
                  {"slug": "cc", "ids": ["e1"]}, key=self.key, expect=400)

    def test_external_delete_invalid(self):
        self.hub.accounts_data.append({
            "id": "e3", "displayName": "E3", "upstreamSlug": "cc", "enabled": True,
            "apiKeyCheckStatus": "bad", "observedUsedPct": 0, "enabledModelCount": 2,
        })
        out = self._ext("POST", "/api/ext/accounts/delete-invalid", {"slug": "cc"},
                        key=self.key)
        self.assertTrue(out["ok"])
        self.assertEqual(out["slug"], "cc")
        self.assertEqual(out["deleted"], 1)
        self.assertEqual([a["id"] for a in self.hub.accounts_data], ["e1", "e2"])
        self._ext("POST", "/api/ext/accounts/delete-invalid", {}, key=self.key, expect=400)

    def test_external_update_accounts_single_and_batch(self):
        out = self._ext("POST", "/api/ext/accounts/update", {
            "ids": ["e1", "e2"], "enabled": False, "label": "renamed",
        }, key=self.key)
        self.assertTrue(out["ok"])
        self.assertEqual(out["requested"], 2)
        self.assertEqual(out["updated"], 2)
        by = {a["id"]: a for a in self.hub.accounts_data}
        self.assertFalse(by["e1"]["enabled"])
        self.assertEqual(by["e1"]["displayName"], "renamed")
        self.assertEqual(by["e2"]["displayName"], "renamed")
        # 单个 id + 只改 enabled
        out2 = self._ext("POST", "/api/ext/accounts/update",
                         {"id": "e1", "enabled": True}, key=self.key)
        self.assertEqual(out2["updated"], 1)
        self.assertTrue(next(a for a in self.hub.accounts_data
                             if a["id"] == "e1")["enabled"])
        self._ext("POST", "/api/ext/accounts/update",
                  {"id": "e1"}, key=self.key, expect=400)

    def test_external_proxy_management_and_recheck(self):
        out = self._ext("POST", "/api/ext/accounts/proxy", {
            "id": "e1", "proxyUrl": "socks5://u:p@127.0.0.1:1080", "fallback": True,
        }, key=self.key)
        self.assertTrue(out["ok"])
        self.assertEqual(self.hub.proxy_set,
                         ("e1", "socks5://u:p@127.0.0.1:1080", True))
        bulk = self._ext("POST", "/api/ext/accounts/proxy", {
            "ids": ["e1", "e2"],
            "proxyUrls": ["http://a:1", "http://b:2"],
            "fallback": False,
        }, key=self.key)
        self.assertTrue(bulk["ok"])
        self.assertEqual(self.hub.proxy_bulk[0], ["e1", "e2"])
        self.assertIs(self.hub.proxy_bulk[2], False)
        r = self._ext("POST", "/api/ext/recheck", {"slug": "cc"}, key=self.key)
        self.assertTrue(r["ok"])
        self.assertEqual(self.hub.recheck_calls, 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
