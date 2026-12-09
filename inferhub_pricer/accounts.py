# -*- coding: utf-8 -*-
"""多账号：把 N 把 config 类型 API Key（= N 个平台账号）当成**一个**来用。

为什么是"一个账号"而不是"N 套引擎"：
    两个账号卖同一个模型时，各自算价会互相压价 —— 我这边几百个号、对手几家，
    每让 0.1pp 是我自己亏几份（AGENTS §2.2 的不对称亏损）。所以：
    **一条决策，同时下发到所有账号**。

为什么不能每把 key 各跑一遍引擎：
    `/market`、`/catalog` 里的公开撮合簿是**全市场同一份**，跑 N 遍就是重复读
    （用户明确要求"获取市场数据之类的操作不要重复获取"）。所以：
    · 市场类（market / catalog）只读主账号一份；
    · 账号自己的数据（pool / asks / ledger / providers / analytics）各读一次再合并。

`MultiHub` 就是这一层"合并 / 分发"：`Engine` / `PricingSession` / `writer` / `feed`
完全不用改，它们看到的仍然是一个 hub。写入按模型分发到**有这个模型的账号**，
回读校验看合并后的报价。
"""
from __future__ import annotations

import re
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from .log import Log


# ---------------------------------------------------------------------------
# 配置 -> 账号列表
# ---------------------------------------------------------------------------
def keys_of(cfg: Optional[dict]) -> List[str]:
    """配置里的所有平台 key：`api_key` 是主账号，`api_keys` 是其余的。

    去重（同一把 key 写两遍只算一个账号）、去空白。
    """
    cfg = cfg or {}
    out: List[str] = []
    for value in [cfg.get("api_key")] + list(cfg.get("api_keys") or []):
        key = str(value or "").strip()
        if key and key not in out:
            out.append(key)
    return out


def account_id(key: str, taken: Iterable[str] = ()) -> str:
    """给一把 key 一个稳定短 id（界面上区分账号用，不含完整 key）。

    取 key 尾部的字母数字（`sk-airo-2X…26wy` -> `X26wy` 之类）；撞车就往前多取几位。
    同一个 key 永远是同一个 id —— 用户重排顺序、增删别的 key 都不会变。
    """
    body = re.sub(r"[^A-Za-z0-9]", "", str(key or "")) or "key"
    used = set(taken or ())
    for n in (6, 8, 10, len(body)):
        cand = body[-n:]
        if cand not in used:
            return cand
    return body[-12:]


def accounts(cfg: Optional[dict]) -> List[Tuple[str, str]]:
    """[(账号 id, key)]，主账号在最前（= `api_key`）。"""
    out: List[Tuple[str, str]] = []
    for key in keys_of(cfg):
        out.append((account_id(key, [i for i, _ in out]), key))
    return out


# ---------------------------------------------------------------------------
# 合并小工具
# ---------------------------------------------------------------------------
def _i(v) -> int:
    try:
        return int(float(v))
    except (TypeError, ValueError):
        return 0


def _f(v) -> Optional[float]:
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f


def _sum_nums(a: dict, b: dict, skip: Sequence[str] = ()) -> dict:
    """把 b 里所有数字加到 a 上（只动数字；字符串/结构保持 a 的）。

    平台有些金额是字符串（`"231.47"`），所以数字字符串也按数字相加；
    非数字字符串（标签、计划名）不会被拼起来。
    """
    out = dict(a or {})
    for k, v in (b or {}).items():
        if k in skip:
            continue
        if isinstance(v, bool):
            continue
        if isinstance(v, (int, float)):
            out[k] = (_f(out.get(k)) or 0.0) + float(v)
        elif isinstance(v, str):
            num = _f(v)
            if num is None:
                if k not in out:
                    out[k] = v
            else:
                out[k] = (_f(out.get(k)) or 0.0) + num
        elif isinstance(v, dict):
            out[k] = _sum_nums(out.get(k) or {}, v, skip)
        elif k not in out:
            out[k] = v
    return out


class _LimiterShim:
    """状态条 / 调度要的 `hub.limiter` —— 多账号时是各账号之和。

    ⚠ 接口要和 `transport.RateLimiter` 对齐：`session.py` 会调 `blocked_for()` 和
    `remaining()`（漏一个就整拍失败 —— 2026-12-09 线上：`_LimiterShim` 没有
    `remaining`，多账号时实时定价每一拍都抛 AttributeError，界面一行都没有）。
    """

    def __init__(self, hubs: Sequence[Any]):
        self.hubs = list(hubs)

    @property
    def per_minute(self) -> int:
        return sum(int(getattr(getattr(h, "limiter", None), "per_minute", 0) or 0)
                   for h in self.hubs)

    def used(self) -> int:
        total = 0
        for h in self.hubs:
            lim = getattr(h, "limiter", None)
            used = getattr(lim, "used", None)
            if callable(used):
                try:
                    total += int(used())
                except Exception:            # noqa: BLE001
                    pass
        return total

    def remaining(self) -> int:
        """这一分钟还能打几次（各账号之和）—— 调度用它判断"额度紧张"。"""
        total = 0
        for h in self.hubs:
            lim = getattr(h, "limiter", None)
            fn = getattr(lim, "remaining", None)
            if callable(fn):
                try:
                    total += int(fn())
                except Exception:            # noqa: BLE001
                    pass
        return total

    def blocked_for(self) -> float:
        worst = 0.0
        for h in self.hubs:
            lim = getattr(h, "limiter", None)
            fn = getattr(lim, "blocked_for", None)
            if callable(fn):
                try:
                    worst = max(worst, float(fn()))
                except Exception:            # noqa: BLE001
                    pass
        return worst


# ---------------------------------------------------------------------------
# MultiHub
# ---------------------------------------------------------------------------
class MultiHub:
    """N 个 `Hub` 的门面：市场只读一份，账号数据合并，写入按模型分发。"""

    def __init__(self, hubs: Sequence[Any], ids: Optional[Sequence[str]] = None,
                 log: Optional[Log] = None):
        self.hubs = list(hubs)
        if not self.hubs:
            raise ValueError("MultiHub 至少需要一个账号")
        self.ids = list(ids or [str(i) for i in range(len(self.hubs))])
        self.log = log or Log(None, verbose=False)
        self.limiter = _LimiterShim(self.hubs)
        self._pool_slugs: Dict[int, set] = {}
        self._on: Dict[Tuple[str, str], List[int]] = {}      # (slug, uuid) -> 要写的账号
        self._ask_hubs: Dict[str, List[int]] = {}            # slug -> 有这条 upstream 的账号
        self._owner: Dict[str, int] = {}                     # providerId -> 账号下标
        self._cards: List[dict] = []                         # 主账号目录 + 补读的 upstream
        # 每个账号**最近一次**读到的 /publisher/pool（不额外发请求）：
        # 界面要"总量 + 点开看每个账号"时直接用它。
        self.last_pools: Dict[int, dict] = {}
        # 收入口径：几个账号加起来，换账号集合就是换口径（余额没有可比性）
        self.income_sig = "+".join(self.ids)

    # -- 状态条要的几个数 --------------------------------------------------
    @property
    def calls(self) -> int:
        return sum(int(getattr(h, "calls", 0) or 0) for h in self.hubs)

    @property
    def rate_limited(self) -> int:
        return sum(int(getattr(h, "rate_limited", 0) or 0) for h in self.hubs)

    @property
    def read_workers(self) -> int:
        return max(int(getattr(h, "read_workers", 1) or 1) for h in self.hubs)

    @property
    def write_workers(self) -> int:
        return max(int(getattr(h, "write_workers", 1) or 1) for h in self.hubs)

    @property
    def key(self) -> str:
        return str(getattr(self.hubs[0], "key", "") or "")

    def account_index(self, acct: Optional[str]) -> int:
        """账号 id -> 下标；不认识就给 0（主账号）。"""
        try:
            return self.ids.index(str(acct))
        except ValueError:
            return 0

    def account_pools(self) -> List[Dict[str, Any]]:
        """每个账号最近一次读到的账号池（`pool()` 里顺手存的，不额外发请求）。

        界面「点击看每个账户」用它拆出 余额 / 账号数 / 成交 —— 总量就是它们之和。
        """
        return [{"id": self.ids[i], "pool": self.last_pools.get(i) or {}}
                for i in range(len(self.hubs))]

    # -- 市场类：只读主账号（全市场同一份）--------------------------------
    def market(self) -> dict:
        return self.hubs[0].market() or {}

    def catalog(self) -> list:
        cards = self.hubs[0].catalog() or []
        have = {c.get("slug") for c in cards if isinstance(c, dict)}
        # 别的账号有、主账号没有的 upstream：补读一次（只在新增平台时才发生）
        for idx, hub in enumerate(self.hubs[1:], 1):
            missing = set(self._pool_slugs.get(idx) or ()) - have
            if not missing:
                continue
            try:
                more = hub.catalog() or []
            except Exception as e:           # noqa: BLE001
                self.log.warn(f"读第 {idx + 1} 个账号的目录失败: {e}")
                continue
            for card in more:
                slug = card.get("slug") if isinstance(card, dict) else None
                if slug and slug in missing:
                    cards.append(card)
                    have.add(slug)
        self._cards = cards
        return cards

    # -- 账号池：合并（在售/账号数相加、余额相加）--------------------------
    def pool(self) -> dict:
        merged: Dict[str, Any] = {"upstreams": [], "balances": {}, "totals": {}}
        by_slug: Dict[str, dict] = {}
        quota: Dict[str, Tuple[float, float]] = {}   # slug -> (quota*total 之和, total 之和)
        ok = 0
        for idx, hub in enumerate(self.hubs):
            try:
                pool = hub.pool() or {}
            except Exception as e:           # noqa: BLE001
                self.log.warn(f"读第 {idx + 1} 个账号的账号池失败: {e}")
                continue
            ok += 1
            self.last_pools[idx] = pool
            slugs = set()
            for u in (pool.get("upstreams") or []):
                slug = u.get("upstreamSlug")
                if not slug:
                    continue
                slugs.add(slug)
                total = _i(u.get("total"))
                pct = _f(u.get("avgRemainingPct")) or 0.0
                q_sum, q_w = quota.get(slug, (0.0, 0.0))
                quota[slug] = (q_sum + pct * total, q_w + total)
                cur = by_slug.get(slug)
                if cur is None:
                    by_slug[slug] = dict(u)
                    continue
                for k, v in u.items():
                    if isinstance(v, bool) or not isinstance(v, (int, float)):
                        continue
                    cur[k] = (_f(cur.get(k)) or 0.0) + float(v)
            self._pool_slugs[idx] = slugs
            merged["balances"] = _sum_nums(merged.get("balances") or {},
                                           pool.get("balances") or {})
            merged["totals"] = _sum_nums(merged.get("totals") or {},
                                         pool.get("totals") or {})
            if not merged.get("generatedAt"):
                merged["generatedAt"] = pool.get("generatedAt")
        if not ok:
            raise RuntimeError("读不到任何一个账号的账号池")
        # 剩余额度是百分比：按账号数加权，不能相加
        for slug, cur in by_slug.items():
            q_sum, q_w = quota.get(slug, (0.0, 0.0))
            if q_w > 0:
                cur["avgRemainingPct"] = round(q_sum / q_w, 2)
        merged["upstreams"] = [by_slug[s] for s in sorted(by_slug)]
        return merged

    # -- 我的报价：合并（enabled 取"任一个账号开着"，家数相加）------------
    def upstream_asks(self, slug: str) -> dict:
        idxs = self._ask_hubs.get(slug)
        if not idxs:
            idxs = list(range(len(self.hubs)))
        tabs: List[Tuple[int, dict]] = []
        errors: List[Exception] = []
        for idx in idxs:
            try:
                tab = self.hubs[idx].upstream_asks(slug) or {}
            except Exception as e:           # noqa: BLE001
                if idx == 0:
                    errors.append(e)
                continue                     # 这个账号没有这条 upstream，正常
            tabs.append((idx, tab))
        if not tabs:
            if errors:
                raise errors[0]
            return {"upstreamSlug": slug, "providerCount": 0, "asks": []}
        self._ask_hubs[slug] = [i for i, _ in tabs]
        return self._merge_asks(slug, tabs)

    def _merge_asks(self, slug: str, tabs: Sequence[Tuple[int, dict]]) -> dict:
        out: Dict[str, Any] = {"upstreamSlug": slug, "providerCount": 0, "asks": []}
        rows: Dict[str, dict] = {}
        order: List[str] = []
        for idx, tab in tabs:
            out["providerCount"] = _i(out.get("providerCount")) + _i(tab.get("providerCount"))
            for row in (tab.get("asks") or []):
                if not isinstance(row, dict):
                    continue
                uuid = row.get("upstreamCatalogModelId")
                if not uuid:
                    continue
                enabled = bool(row.get("enabled"))
                cur = rows.get(uuid)
                if cur is None:
                    cur = dict(row)
                    cur["_acct_on"] = {idx: enabled}
                    cur["_pct_from_on"] = enabled
                    rows[uuid] = cur
                    order.append(uuid)
                    continue
                cur["_acct_on"][idx] = enabled
                cur["enabledProviderCount"] = (_i(cur.get("enabledProviderCount"))
                                               + _i(row.get("enabledProviderCount")))
                cur["totalProviderCount"] = (_i(cur.get("totalProviderCount"))
                                             + _i(row.get("totalProviderCount")))
                cur["activeProviderCount"] = (_i(cur.get("activeProviderCount"))
                                              + _i(row.get("activeProviderCount")))
                cur["enabled"] = bool(cur.get("enabled")) or enabled
                # 价：优先取"开着"的那个账号的价；都一样时结果不变
                if enabled and row.get("pctOff") is not None \
                        and not cur.get("_pct_from_on"):
                    cur["pctOff"] = row.get("pctOff")
                    for k in ("askInputPerMtok", "askOutputPerMtok", "modelStatus"):
                        if row.get(k) is not None:
                            cur[k] = row.get(k)
                    cur["_pct_from_on"] = True
        merged_rows: List[dict] = []
        for uuid in order:
            cur = rows[uuid]
            on = [i for i, v in (cur.pop("_acct_on", {}) or {}).items() if v]
            cur.pop("_pct_from_on", None)
            # 写入目标：这个模型开着的账号；一个都没开就不写（平台停售，没人要卖）
            self._on[(slug, uuid)] = on
            merged_rows.append(cur)
        out["asks"] = merged_rows
        return out

    # -- 写：按模型分发 ----------------------------------------------------
    def _write_idxs(self, slug: str, uuid: str) -> Optional[List[int]]:
        """要写的账号；None = 没读到过（调用方自己决定退不退到"全部账号"）。"""
        idxs = self._on.get((slug, uuid))
        return None if idxs is None else list(idxs)

    def set_ask(self, slug: str, model_uuid: str, pct_off: float) -> bool:
        idxs = self._write_idxs(slug, model_uuid)
        if idxs is None:
            # 没读到过这条 upstream（比如刚启动）：退回所有账号
            idxs = list(range(len(self.hubs)))
        if not idxs:
            # 所有账号都关着这个模型：没有要写的地方（不是失败）
            return True
        ok, first_err = 0, None
        for idx in idxs:
            try:
                self.hubs[idx].set_ask(slug, model_uuid, pct_off)
                ok += 1
            except Exception as e:           # noqa: BLE001
                first_err = first_err or e
                self.log.warn(f"改价失败（账号 {self.ids[idx]} / {slug} / {model_uuid}）: {e}")
        if not ok and first_err is not None:
            raise first_err
        return True

    def set_model_enabled(self, slug: str, model_uuid: str, enabled: bool) -> bool:
        idxs = self._write_idxs(slug, model_uuid) or []
        if not enabled or not idxs:
            # 停售要打到所有账号；恢复时如果"一个都没开着"，也得打到所有账号
            idxs = list(range(len(self.hubs)))
        ok, first_err = 0, None
        for idx in idxs:
            try:
                self.hubs[idx].set_model_enabled(slug, model_uuid, enabled)
                ok += 1
            except Exception as e:           # noqa: BLE001
                first_err = first_err or e
                self.log.warn(f"停售/恢复失败（账号 {self.ids[idx]} / {slug}）: {e}")
        if not ok and first_err is not None:
            raise first_err
        return True

    # -- 成交流水：合并（各账号自己的水位，同一份 state 里分开记）----------
    def ledger(self, page: int = 1, page_size: int = 100) -> dict:
        rows: List[dict] = []
        more = False
        seen = set()
        for idx, hub in enumerate(self.hubs):
            try:
                data = hub.ledger(page=page, page_size=page_size) or {}
            except Exception as e:           # noqa: BLE001
                self.log.warn(f"读第 {idx + 1} 个账号的成交流水失败: {e}")
                continue
            more = more or bool(data.get("hasMore"))
            for r in (data.get("rows") or []):
                if not isinstance(r, dict):
                    continue
                rid = str(r.get("id") or "")
                if rid and rid in seen:
                    continue
                if rid:
                    seen.add(rid)
                r = dict(r)
                r.setdefault("_acct", self.ids[idx])
                rows.append(r)
        rows.sort(key=lambda r: str(r.get("created_at") or ""), reverse=True)
        return {"rows": rows, "hasMore": more, "total": len(rows)}

    # -- 账号管理：合并列表，按 id 路由操作 --------------------------------
    def providers(self, page: int = 1, page_size: int = 100) -> dict:
        rows: List[dict] = []
        total = 0
        for idx, hub in enumerate(self.hubs):
            try:
                data = hub.providers(page=page, page_size=page_size) or {}
            except Exception as e:           # noqa: BLE001
                self.log.warn(f"读第 {idx + 1} 个账号的账号列表失败: {e}")
                continue
            total += _i(data.get("total"))
            for r in (data.get("rows") or []):
                if not isinstance(r, dict):
                    continue
                r = dict(r)
                r["_acct"] = self.ids[idx]
                pid = str(r.get("id") or "")
                if pid:
                    self._owner[pid] = idx
                rows.append(r)
        return {"rows": rows, "total": total or len(rows)}

    def providers_all(self, max_pages: int = 40) -> list:
        out: List[dict] = []
        page = 1
        while page <= max_pages:
            data = self.providers(page=page, page_size=100)
            rows = data.get("rows") or []
            out.extend(rows)
            if not rows or len(out) >= _i(data.get("total")):
                break
            page += 1
        return out

    def usage_windows(self, ids, chunk: int = 100) -> dict:
        ids = [str(i) for i in (ids or [])]
        if not ids:
            return {}
        groups: Dict[int, List[str]] = {}
        for pid in ids:
            groups.setdefault(self._owner.get(pid, 0), []).append(pid)
        out: Dict[str, Any] = {}
        for idx, part in groups.items():
            try:
                out.update(self.hubs[idx].usage_windows(part, chunk=chunk) or {})
            except Exception as e:           # noqa: BLE001
                self.log.warn(f"读第 {idx + 1} 个账号的额度窗口失败: {e}")
        return out

    def _hub_for(self, provider_id: str):
        return self.hubs[self._owner.get(str(provider_id), 0)]

    def provider_asks(self, provider_id: str) -> list:
        return self._hub_for(provider_id).provider_asks(provider_id) or []

    def update_provider(self, provider_id: str, **kw) -> dict:
        return self._hub_for(provider_id).update_provider(provider_id, **kw) or {}

    def set_provider_model(self, provider_id: str, model_id: str, enabled: bool) -> dict:
        return self._hub_for(provider_id).set_provider_model(provider_id, model_id, enabled) or {}

    def delete_provider(self, provider_id: str) -> dict:
        return self._hub_for(provider_id).delete_provider(provider_id) or {}

    def delete_providers(self, provider_ids: Iterable[str]) -> dict:
        out: Dict[str, Any] = {}
        groups: Dict[int, List[str]] = {}
        for pid in provider_ids or []:
            groups.setdefault(self._owner.get(str(pid), 0), []).append(str(pid))
        for idx, part in groups.items():
            got = self.hubs[idx].delete_providers(part) or {}
            out = _sum_nums(out, got, skip=("ids",))
        return out

    def delete_invalid_providers(self, slug: str) -> dict:
        out: Dict[str, Any] = {}
        for idx, hub in enumerate(self.hubs):
            try:
                got = hub.delete_invalid_providers(slug) or {}
            except Exception as e:           # noqa: BLE001
                self.log.warn(f"清理失效账号失败（账号 {self.ids[idx]}）: {e}")
                continue
            out = _sum_nums(out, got, skip=("ids",))
        return out

    def add_providers(self, slug: str, keys: str, label_prefix: str = "",
                      acct: Optional[str] = None) -> dict:
        idx = self.account_index(acct)
        return self.hubs[idx].add_providers(slug, keys, label_prefix) or {}

    def recheck_bulk(self, slug: str, target: str = "recoverable", **kw) -> dict:
        out: Dict[str, Any] = {"checked": 0, "recovered": 0, "more": False}
        for idx, hub in enumerate(self.hubs):
            try:
                got = hub.recheck_bulk(slug, target=target, **kw) or {}
            except Exception as e:           # noqa: BLE001
                if idx == 0:
                    raise
                self.log.warn(f"重新检查账号失败（账号 {self.ids[idx]}）: {e}")
                continue
            out = _sum_nums(out, got, skip=("more", "nextCursor"))
            out["more"] = False             # 每个账号各自一轮，不跨账号递游标
        return out

    def recheck_provider(self, provider_id: str) -> dict:
        return self._hub_for(provider_id).recheck_provider(provider_id) or {}

    # -- 分析：各账号同一结构，数字相加 ------------------------------------
    def analytics(self, time_zone: Optional[str] = None) -> dict:
        merged: Dict[str, Any] = {"upstreams": [], "totals": {}, "daily": []}
        by_slug: Dict[str, dict] = {}
        by_day: Dict[str, dict] = {}
        for idx, hub in enumerate(self.hubs):
            try:
                data = hub.analytics(time_zone) or {}
            except Exception as e:           # noqa: BLE001
                if idx == 0:
                    raise
                self.log.warn(f"读第 {idx + 1} 个账号的分析失败: {e}")
                continue
            merged["totals"] = _sum_nums(merged.get("totals") or {}, data.get("totals") or {})
            for up in (data.get("upstreams") or []):
                slug = str(up.get("slug") or "")
                cur = by_slug.get(slug)
                if cur is None:
                    cur = dict(up)
                    cur["models"] = [dict(m) for m in (up.get("models") or [])]
                    by_slug[slug] = cur
                    continue
                cur.update({k: v for k, v in up.items() if k not in ("models",)})
                by_model = {str(m.get("key")): m for m in cur.get("models") or []}
                for m in (up.get("models") or []):
                    key = str(m.get("key") or "")
                    if key in by_model:
                        by_model[key].update(_sum_nums(by_model[key], m,
                                                       skip=("key", "label")))
                    else:
                        cur["models"].append(dict(m))
            for day in (data.get("daily") or []):
                d = str(day.get("date") or day.get("day") or "")
                if d in by_day:
                    by_day[d].update(_sum_nums(by_day[d], day, skip=("date", "day")))
                else:
                    by_day[d] = dict(day)
        merged["upstreams"] = list(by_slug.values())
        merged["daily"] = list(by_day.values())
        return merged

    # -- 单账号接口 --------------------------------------------------------
    def me(self) -> dict:
        return self.hubs[0].me() or {}

    def pricing_config(self) -> dict:
        return self.hubs[0].pricing_config() or {}

    def public_models(self, *a, **kw):
        return self.hubs[0].public_models(*a, **kw)


__all__ = ["MultiHub", "accounts", "account_id", "keys_of"]
