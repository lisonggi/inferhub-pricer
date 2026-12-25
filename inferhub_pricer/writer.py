# -*- coding: utf-8 -*-
"""改价下发：唯一写入口。

职责边界：

    · 同一个模型一拍只发一条（后到的覆盖先到的）
    · HTTP 并发，**状态串行** —— 只有本线程改 state，因此不需要锁
    · 回读校验按 upstream 合并，避免"写几个模型读几次"

平台没有批量改价接口，但写入彼此独立，并发等价于批量（实测 8 条 0.22s，串行 1.54s）。
"""
from __future__ import annotations

import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from typing import Dict, List, Optional, Tuple

from .intent import WriteIntent
from .log import Log
from .price import fmt
from .sensing import f as _f
from .store import ModelRecord, Store

VERIFY_MIN_SECONDS = 5.0     # 同一个 upstream 两次回读的最小间隔
VERIFY_MAX_PER_MODEL = 2     # 同一个模型 60 秒内最多重试几次（再不过就等人工）


class WriteQueue:
    def __init__(self, hub, cfg: dict, log: Optional[Log] = None, clock=None):
        self.hub = hub
        self.cfg = cfg
        self.log = log or Log(None, verbose=False)
        self.clock = clock or time.time
        self._verified: Dict[str, float] = {}
        self._retries: Dict[str, List[float]] = {}

    # -- 下发 --------------------------------------------------------------
    def apply(self, intents: List[WriteIntent],
              store: Store) -> Dict[str, Dict[str, Tuple[str, float]]]:
        """把一拍里要改的价发出去。返回 {slug: {uuid: (model_key, target)}}。"""
        if not intents:
            return {}
        latest: Dict[str, WriteIntent] = {}
        for item in intents:
            prev = latest.get(item.model_key)
            if prev is None or item.seq >= prev.seq:
                latest[item.model_key] = item
        batch = list(latest.values())

        def one(item: WriteIntent):
            try:
                self.hub.set_ask(item.slug, item.uuid, item.target)
                return True, None
            except Exception as e:           # noqa: BLE001
                return False, e

        workers = max(1, int(getattr(self.hub, "write_workers", 1) or 1))
        if workers <= 1 or len(batch) <= 1:
            outs = [one(item) for item in batch]
        else:
            with ThreadPoolExecutor(max_workers=min(workers, len(batch))) as ex:
                outs = list(ex.map(one, batch))

        written: Dict[str, Dict[str, Tuple[str, float]]] = {}
        for item, (ok, err) in zip(batch, outs):
            if not ok:
                self.log.err(f"  {item.model_key}: 改价失败 {err}")
                item.result.write_error = str(err)
                continue
            item.result.written = True
            item.result.prev_pct_off = item.result.my_pct_off
            item.result.my_pct_off = item.target
            item.result.my_price = item.target_price
            written.setdefault(item.slug, {})[item.uuid] = (item.model_key, item.target)
            old = store.model(item.model_key)
            rec = ModelRecord(item.model_key, pct_off=item.target,
                              price=item.target_price, since=item.at,
                              reason=item.reason, slug=item.slug,
                              uuid=item.uuid, prev_pcts=item.prev_pcts,
                              tier=item.tier)
            if old is not None:
                # 回读失败的计数要跨"重发"保留：成功校验一次才清零（Store.verify_ok）；
                # 这个模型的有效块是模型级的观察值，换价不丢（effective_pct 只在
                # 价格没变时还算"现价档的观察"）。
                same_pct = (old.pct_off is not None
                            and abs(float(old.pct_off) - float(item.target)) < 1e-9)
                rec = replace(rec, verify_fail=old.verify_fail,
                              verify_fails=old.verify_fails,
                              effective_units=old.effective_units,
                              effective_pct=(old.effective_pct if same_pct else None))
            store.put_model(rec)
            self.log.info(item.line + "   [已下发]", sse=False)
        return written

    # -- 回读校验 ----------------------------------------------------------
    def verify(self, written: Dict[str, Dict[str, Tuple[str, float]]],
               store: Store) -> dict:
        out = {"checked": 0, "ok": 0, "mismatch": [], "skipped": True}
        if not written or not self.cfg.get("verify_writes", True):
            return out
        out["skipped"] = False
        now = self.clock()
        due = {}
        for slug in written:
            last = self._verified.get(slug)
            if last is None or now - last >= VERIFY_MIN_SECONDS:
                due[slug] = True
        if not due:
            return out
        workers = max(1, int(getattr(self.hub, "read_workers", 1) or 1))
        from .concurrent import gather
        tabs = gather({s: (lambda s=s: self.hub.upstream_asks(s)) for s in due}, workers)
        for slug in due:
            tab = tabs.get(slug)
            self._verified[slug] = now
            if isinstance(tab, Exception) or tab is None:
                self.log.warn(f"[{slug}] 回读校验失败: {tab}")
                continue
            live_pct = {r.get("upstreamCatalogModelId"): r.get("pctOff")
                        for r in (tab.get("asks") or []) if r.get("upstreamCatalogModelId")}
            for uuid, (model_key, target) in (written.get(slug) or {}).items():
                out["checked"] += 1
                got = _f(live_pct.get(uuid))
                if got is not None and abs(got - round(float(target), 1)) < 0.05:
                    out["ok"] += 1
                    store.verify_ok(model_key)
                    self._retries.pop(model_key, None)
                    continue
                out["mismatch"].append({"model": model_key,
                                        "want": round(float(target), 1), "got": got})
                self.log.warn(f"  ⚠ 回读不一致 {model_key}: 期望 pctOff {fmt(target, 1)}, "
                              f"平台显示 {fmt(got, 1)}")
                # 计数**每次不一致都记**（不受 writer 自己的重试上限限制）：pricing 靠它判断
                # "平台连续不收就别再每拍重发"（2026-12-07 线上空写一整天）。
                store.verify_failed(model_key, now)
                if not self._retry_allowed(model_key, now):
                    self.log.err(f"  {model_key}: 连续回读不一致，已停止自动重试（等人工）")
        if out["checked"] and out["ok"] == out["checked"]:
            self.log.info(f"回读校验通过：{out['ok']}/{out['checked']} 个模型的价格已生效")
        return out

    def _retry_allowed(self, model_key: str, now: float) -> bool:
        hits = [t for t in self._retries.get(model_key, []) if now - t < 60.0]
        if len(hits) >= VERIFY_MAX_PER_MODEL:
            self._retries[model_key] = hits
            return False
        hits.append(now)
        self._retries[model_key] = hits
        return True

    # -- 停售开关（与改价同一个出口，免得两条路各写各的）------------------
    def set_enabled(self, slug: str, uuid: str, enabled: bool) -> bool:
        self.hub.set_model_enabled(slug, uuid, bool(enabled))
        return True
