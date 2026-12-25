# -*- coding: utf-8 -*-
"""InferHub 平台端点封装（管理 API + 公开目录）。

管理 API 一律 `{base_url}` = https://inferhub.dev/api ：
    GET  /market                                     公开：每个模型的最便宜档/最贵档 + 最近成交价
    GET  /catalog                                    我的目录卡：每个模型的 pricePointsIn/Out
    GET  /publisher/pool                             我的账号健康度 / 剩余额度
    GET  /publisher/upstreams/{slug}/asks            我自己的报价（pctOff）/ 平台硬限制
    PUT  /publisher/upstreams/{slug}/asks/{modelId}  改报价（只接受 pctOff）
    GET  /publisher/earnings/ledger                  我的成交流水（按模型）—— 唯一能证明"我现在真卖得掉"的证据
    GET  /me                                         账号信息

推理域名 https://api.inferhub.dev 单独一个 surface，只用来读免鉴权的 /v1/models。
"""
from __future__ import annotations

import json
import random
import threading
import time
from typing import Any, Optional

from .__about__ import __version__ as VERSION
from .log import Log
from .transport import RateLimiter, http_json, http_request

USER_AGENT = f"inferhub-pricing-bot/{VERSION}"
PUBLIC_CATALOG_URL = "https://api.inferhub.dev/v1/models"


class ApiError(Exception):
    def __init__(self, status: int, code: str, message: str, body: Any = None):
        super().__init__(f"HTTP {status} {code}: {message}")
        self.status = status
        self.code = code
        self.message = message
        self.body = body


def is_not_served(err: BaseException) -> bool:
    """平台明确说「这个模型不在你的套餐里」吗？

    `PATCH /publisher/upstreams/{slug}/models/{uuid}/enabled` 对不在套餐里的模型回：

        404 not_found: <model> is not served on a <plan> only plan account.
        Every other model on this account is unaffected.

    这是**永久**条件（换套餐才变）。当成临时错误每轮重试的实测后果：
    4 个模型每 20 秒刷 4 条 error、停售记录永远删不掉（模型一直卡在「停售 · 0:00」）。
    所以调用方要把它记成「不再自动恢复」，只留手动恢复这一条路。
    """
    if not isinstance(err, ApiError) or err.status != 404:
        return False
    return "not served" in str(err.message or "").lower()


class Hub:
    """一个带限速、带重试、可切换传输方式的客户端。"""

    # 并行度：读 / 写各开几条线程。为什么是 8：实测 8 条改价并发 0.22s，
    # 串行 1.54s；再往上加收益很小（平台侧每条 ~0.2s），而限流桶是 100/分钟。
    read_workers = 8
    write_workers = 8

    def __init__(self, base_url: str = "https://inferhub.dev/api", api_key: Optional[str] = None,
                 limiter: Optional[RateLimiter] = None, log: Optional[Log] = None,
                 timeout: float = 30.0, max_retries: int = 3, transport: str = "auto",
                 insecure_tls: bool = False, proxy: str = ""):
        self.base = (base_url or "https://inferhub.dev/api").rstrip("/")
        self.key = api_key
        self.limiter = limiter or RateLimiter()
        self.log = log or Log(None, verbose=False)
        self.timeout = timeout
        self.max_retries = max_retries
        self.transport = transport
        self.insecure_tls = insecure_tls
        self.proxy = str(proxy or "").strip()
        self.calls = 0
        self.rate_limited = 0                  # 累计 429 次数（排查"实时性变慢"先看它）
        self._last_shared_warn = 0.0           # 上次提醒"同一个 key 还有别的实例"的时刻
        self._lock = threading.Lock()          # 并行请求时保护 calls 计数

    # -- 底层 ---------------------------------------------------------------
    def _raw(self, method: str, url: str, body=None, auth: bool = True):
        headers = {"Accept": "application/json", "User-Agent": USER_AGENT,
                   "Accept-Encoding": "gzip"}
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        if auth and self.key:
            headers["Authorization"] = f"Bearer {self.key}"
        return http_request(method, url, headers=headers, data=data, timeout=self.timeout,
                            transport=self.transport, insecure_tls=self.insecure_tls,
                            session=True, proxy=self.proxy)

    def request(self, method: str, path: str, body=None, auth: bool = True):
        url = self.base + path
        last_err = None
        for attempt in range(self.max_retries + 1):
            self.limiter.wait()
            with self._lock:
                self.calls += 1
            status, raw, headers, exc = self._raw(method, url, body, auth=auth)
            text = raw.decode("utf-8", "replace") if raw else ""
            payload = None
            if text.strip():
                try:
                    payload = json.loads(text)
                except json.JSONDecodeError:
                    payload = text

            if status in (200, 201, 204):
                return payload

            if status == 429:                       # 限速：按 Retry-After 退避
                with self._lock:
                    self.rate_limited += 1
                retry_after = headers.get("Retry-After") or headers.get("retry-after")
                try:
                    delay = float(retry_after)
                except (TypeError, ValueError):
                    delay = min(60.0, 2.0 ** attempt * 2)
                self.log.warn(f"429 rate_limited on {method} {path}, sleep {delay:.1f}s")
                # 整条管道一起退避：别让并发的其它读/写继续撞满这一分钟
                try:
                    self.limiter.penalize(delay)
                except AttributeError:
                    pass
                # 桶是**按账号**共享的：本机发得很少还 429，多半是同一把 key 还有别的实例
                # （2026-12-07 线上：旧机的容器迁移后没停，两个实例各发 ~30/分钟就互相 429）。
                try:
                    used = self.limiter.used()
                except AttributeError:
                    used = -1
                if 0 <= used < 50 and time.time() - self._last_shared_warn > 300:
                    self._last_shared_warn = time.time()
                    self.log.warn(
                        f"429 但本机这一分钟只发了 {used} 次：同一账号的 100/分钟多半被"
                        f"别的实例 / MCP 用掉了（查一下旧机或其它工具是不是还在跑）")
                if attempt >= self.max_retries:
                    last_err = ApiError(429, "rate_limited", "rate limited")
                    break
                time.sleep(max(0.5, delay))
                continue

            if status == 0 or status >= 500:        # 传输层 / 服务端：指数退避重试
                delay = min(30.0, 1.5 ** attempt + random.uniform(0, 0.5))
                self.log.warn(f"HTTP {status} on {method} {path} ({exc or text[:120]}), retry in {delay:.1f}s")
                if attempt >= self.max_retries:
                    last_err = ApiError(status, "transport_error", str(exc or text[:200]))
                    break
                time.sleep(delay)
                continue

            code, msg = "http_error", text
            if isinstance(payload, dict) and isinstance(payload.get("error"), dict):
                code = payload["error"].get("code", code)
                msg = payload["error"].get("message", msg)
            last_err = ApiError(status, str(code), str(msg), payload)
            break
        raise last_err or ApiError(0, "unknown", "request failed")

    # -- 业务端点 -----------------------------------------------------------
    def market(self) -> dict:
        """{modelKey: {minAskIn, minAskOut, maxAskIn, maxAskOut, lastRate}}"""
        data = self.request("GET", "/market", auth=False) or {}
        return {m["slug"]: m for m in (data.get("models") or []) if isinstance(m, dict) and m.get("slug")}

    def catalog(self) -> list:
        """我的目录卡（含每个模型的 pricePointsIn/pricePointsOut）。"""
        return self.request("GET", "/catalog") or []

    def pool(self) -> dict:
        return self.request("GET", "/publisher/pool") or {}

    def upstream_asks(self, slug: str) -> dict:
        """我自己的报价（整个 upstream，按模型）：/publisher/upstreams/{slug}/asks。

        注意：这里的 enabledProviderCount / totalProviderCount 是 **upstream 级**的 ——
        21 个模型都返回同一个数字（连图像模型也是 175），不能当"这个模型的供给"用。
        """
        return self.request("GET", f"/publisher/upstreams/{slug}/asks") or {}

    def provider_asks(self, provider_id: str) -> list:
        """单个账号 × 全部模型的报价与实际用量：/publisher/providers/{id}/asks。

        `totalTokenRequests` / `totalPromptTokens` 是该账号在该模型上的**真实成交**：
        为 0 说明这个账号的额度从来没在该模型上用过（用户说的"每个模型都有自己的额度"）。
        """
        return self.request("GET", f"/publisher/providers/{provider_id}/asks") or []

    def providers(self, page: int = 1, page_size: int = 100) -> dict:
        """我的账号列表（分页）：/publisher/providers。"""
        return self.request("GET", f"/publisher/providers?page={page}&pageSize={page_size}") or {}

    # -- 账号管理：增 / 删 / 查 / 改 ----------------------------------------
    def providers_all(self, max_pages: int = 40) -> list:
        """把账号列表翻完（循环按平台给的 total 停，页数上限只是保险）。

        上限别设太小：账号数是会长到几百上千的（2026-12-02 已有 574 个），
        设成 6 页（600 个）就会在那之后**悄悄截断** —— 界面上的账号池统计开始
        只算前 600 个，而且看不出来。
        """
        out, page = [], 1
        while page <= max_pages:
            data = self.providers(page=page, page_size=100)
            rows = data.get("rows") or []
            out.extend(rows)
            total = int(data.get("total") or 0)
            if not rows or len(out) >= total:
                break
            page += 1
        return out

    def usage_windows(self, ids, chunk: int = 100) -> dict:
        """每个账号的**全部**额度窗口：`{providerId: [{windowKind, usedTokens, limitTokens,
        resetAt, ...}, ...]}`。

        为什么必须用它而不是账号行：`/publisher/providers` 的每一行只带一个窗口
        （`observedWindow`）。一个 CodeBuddy 账号实测有 19 个窗口（bonus1..bonus19 +
        monthly），只算一个 = 剩余积分少算一大半（2026-12-02：47 万 vs 实际 155 万）。

        上面这个接口 `ids` 最多 100 个，所以按 100 一批并发不了（也不同一 URL），
        但每批只 1 次请求：574 个账号 = 6 次。
        """
        wanted = [str(i) for i in (ids or ()) if i]
        out: Dict[str, Any] = {}
        for i in range(0, len(wanted), max(1, int(chunk))):
            part = wanted[i:i + max(1, int(chunk))]
            data = self.request(
                "GET", "/publisher/providers/usage-windows?ids=" + ",".join(part)) or {}
            if isinstance(data, dict):
                out.update(data)
        return out

    def add_providers(self, slug: str, keys: str, label_prefix: str = "",
                      proxy: str = "", proxy_fallback: Optional[bool] = None,
                      probe_model: str = "",
                      monthly_spend_cap_usdc: Optional[float] = None) -> dict:
        """批量加账号（POST /publisher/providers）：keys 是换行分隔的 key/token。

        平台新支持：
          · `proxy`：整批账号默认代理（http:// / socks5:// / host:port:user:password）；
            keys 里某一行也可以写成 `credential|proxy` 单独指定（该行优先）。
          · `proxyFallback`：代理不可达时是否改走 InferHub 自己的网络
            （"Use InferHub's network if a proxy can't be reached later"）。
        """
        body: Dict[str, Any] = {"upstreamSlug": slug, "keys": keys}
        if label_prefix:
            body["labelPrefix"] = label_prefix
        proxy = str(proxy or "").strip()
        if proxy:
            body["proxy"] = proxy
        if proxy_fallback is not None:
            body["proxyFallback"] = bool(proxy_fallback)
        if probe_model:
            body["probeModel"] = str(probe_model)
        if monthly_spend_cap_usdc is not None:
            body["monthlySpendCapUsdc"] = float(monthly_spend_cap_usdc)
        return self.request("POST", "/publisher/providers", body=body) or {}

    def set_provider_proxy(self, provider_id: str, proxy_url: str,
                           fallback: Optional[bool] = None) -> dict:
        """给单个账号设自己的代理（PUT /publisher/providers/{id}/proxy）。"""
        body: Dict[str, Any] = {"proxyUrl": str(proxy_url or "").strip()}
        if fallback is not None:
            body["fallback"] = bool(fallback)
        return self.request("PUT", f"/publisher/providers/{provider_id}/proxy",
                            body=body) or {}

    def update_provider_proxy_fallback(self, provider_id: str, fallback: bool) -> dict:
        """只改"代理不可达时是否走 InferHub 网络"（PATCH .../{id}/proxy）。"""
        return self.request("PATCH", f"/publisher/providers/{provider_id}/proxy",
                            body={"fallback": bool(fallback)}) or {}

    def clear_provider_proxy(self, provider_id: str) -> dict:
        """取消账号自己的代理，回到 InferHub 网络（DELETE .../{id}/proxy）。"""
        return self.request("DELETE", f"/publisher/providers/{provider_id}/proxy") or {}

    def set_provider_proxies_bulk(self, provider_ids: List[str], proxy_urls: List[str],
                                  fallback: Optional[bool] = None) -> dict:
        """一批账号各配一个代理（POST /publisher/providers/proxy-bulk）。"""
        body: Dict[str, Any] = {
            "providerIds": [str(x) for x in (provider_ids or []) if str(x).strip()],
            "proxyUrls": [str(x).strip() for x in (proxy_urls or []) if str(x).strip()],
        }
        if fallback is not None:
            body["fallback"] = bool(fallback)
        return self.request("POST", "/publisher/providers/proxy-bulk", body=body) or {}

    def update_provider(self, provider_id: str, label: Optional[str] = None,
                        enabled: Optional[bool] = None) -> dict:
        """改账号（PATCH /publisher/providers/{id} 改名 / .../enabled 启停）。"""
        out: Dict[str, Any] = {}
        if label is not None:
            out["rename"] = self.request(
                "PATCH", f"/publisher/providers/{provider_id}",
                body={"displayName": str(label)}) or {}
        if enabled is not None:
            out["enabled"] = self.request(
                "PATCH", f"/publisher/providers/{provider_id}/enabled",
                body={"enabled": bool(enabled)}) or {}
        return out

    def set_provider_model(self, provider_id: str, model_id: str, enabled: bool) -> dict:
        """单个账号上开/关某个模型（PATCH /publisher/providers/{id}/models/{modelId}/enabled）。"""
        return self.request(
            "PATCH", f"/publisher/providers/{provider_id}/models/{model_id}/enabled",
            body={"enabled": bool(enabled)}) or {}

    def delete_provider(self, provider_id: str) -> dict:
        """删一个账号（DELETE /publisher/providers/{id}）。"""
        return self.request("DELETE", f"/publisher/providers/{provider_id}") or {}

    def delete_providers(self, provider_ids: List[str]) -> dict:
        """批量删账号（POST /publisher/providers/delete-bulk，字段名是 providerIds）。"""
        return self.request("POST", "/publisher/providers/delete-bulk",
                            body={"providerIds": list(provider_ids)}) or {}

    def delete_invalid_providers(self, slug: str) -> dict:
        """删掉某个 upstream 下所有失效账号（DELETE /publisher/providers/invalid，slug 放 body）。"""
        return self.request("DELETE", "/publisher/providers/invalid",
                            body={"upstreamSlug": slug}) or {}

    def ledger(self, page: int = 1, page_size: int = 100) -> dict:
        """我的成交流水：/publisher/earnings/ledger（平台最多给 100 行/页）。

        每行有 `model` + `created_at` —— 这是**唯一**能证明"这笔单真的是我出的、
        而且这个模型我现在卖得掉"的证据。累计的 totalTokenRequests 是历史值，
        卖过 ≠ 现在有额度，不能当"现在能接单"。
        """
        return self.request("GET",
                            f"/publisher/earnings/ledger?page={page}&pageSize={page_size}") or {}

    def analytics(self, time_zone: Optional[str] = None) -> dict:
        """我的分析数据：/publisher/analytics（平台服务端缓存 ~2 分钟）。

        每个 upstream 下每个模型 × 四个窗口（24h/7d/30d/all）：
        reqs（成交笔数）、inputTokens/outputTokens/cachedTokens、earnings（USDC），
        外加最近 30 天的日收入。**这里没有"别人卖了多少"** —— 平台只给自己的流水。
        """
        path = "/publisher/analytics"
        if time_zone:
            path += "?timeZone=" + str(time_zone)
        return self.request("GET", path) or {}

    def set_model_enabled(self, slug: str, model_uuid: str, enabled: bool) -> bool:
        """在一条 upstream 上开/关一个模型（= 停售 / 恢复）。

        PATCH /publisher/upstreams/{slug}/models/{uuid}/enabled
        平台口径："Enable or disable one model on every account in an upstream" ——
        一个请求就打到整条 upstream 的所有账号，不需要逐个账号改。
        **uuid 必须是 upstreamCatalogModelId**（传 upstreamModelId 会 422）。
        返回 204（无 body）。
        """
        self.request("PATCH", f"/publisher/upstreams/{slug}/models/{model_uuid}/enabled",
                     body={"enabled": bool(enabled)})
        return True

    def set_ask(self, slug: str, model_uuid: str, pct_off: float) -> bool:
        self.request("PUT", f"/publisher/upstreams/{slug}/asks/{model_uuid}",
                     body={"pctOff": round(float(pct_off), 1)})
        return True

    def recheck_bulk(self, slug: str, target: str = "recoverable",
                     limit: int = 100, after_id: Optional[str] = None) -> dict:
        """让平台**重新检查**我的账号（POST /publisher/providers/recheck-bulk）。

        平台的口径（来自 /openapi.json）：
            "Re-probes a bounded, paced batch of your providers on one upstream
             (each row is a real upstream probe)."
        target：
            recoverable（默认）= 被抽干 或 可恢复的失效账号
            drained           = 只看被抽干的
            invalid           = 只看失效的
            all               = 全部
        每次最多 limit（1~200）个，返回里的 nextCursor 传回来翻下一页。

        为什么必须调它：账号额度刷新 / 新增账号 / token 更新之后，平台侧不会自动
        重新探测 —— 不 recheck 的话，新额度就一直不生效，我这边永远显示"没有可路由账号"。
        """
        body = {"upstreamSlug": slug, "target": target, "limit": int(limit)}
        if after_id:
            body["afterId"] = after_id
        return self.request("POST", "/publisher/providers/recheck-bulk", body=body) or {}

    def recheck_provider(self, provider_id: str) -> dict:
        """重新检查单个账号（POST /publisher/providers/{id}/recheck）。"""
        return self.request("POST", f"/publisher/providers/{provider_id}/recheck") or {}

    def me(self) -> dict:
        return self.request("GET", "/me") or {}

    def pricing_config(self) -> dict:
        try:
            return self.request("GET", "/pricing/config", auth=False) or {}
        except ApiError:
            return {}

    # -- 公开目录（免鉴权，另一个域名）--------------------------------------
    @staticmethod
    def public_models(timeout: float = 45.0, transport: str = "auto",
                      insecure_tls: bool = False, proxy: str = "") -> list:
        data = http_json("GET", PUBLIC_CATALOG_URL,
                         headers={"Accept": "application/json", "User-Agent": USER_AGENT,
                                  "Accept-Encoding": "gzip"},
                         timeout=timeout, transport=transport, insecure_tls=insecure_tls,
                         session=True, proxy=proxy) or {}
        return data.get("data") or []


def get_public_json(url: str, timeout: float = 45.0, transport: str = "auto",
                    insecure_tls: bool = False, proxy: str = ""):
    """任意公开 JSON（Web 控制台拉行情用）。"""
    return http_json("GET", url,
                     headers={"Accept": "application/json", "User-Agent": USER_AGENT,
                              "Accept-Encoding": "gzip"},
                     timeout=timeout, transport=transport, insecure_tls=insecure_tls,
                     session=True, proxy=proxy)
