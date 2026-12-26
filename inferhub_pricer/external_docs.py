# -*- coding: utf-8 -*-
"""外部程序 API 的公开文档（HTML + OpenAPI 3.1）。

这两个页面**不需要任何认证**（不需要网关 Basic Auth，也不需要外部 API Key），
因为文档本身不含凭据；真正的接口仍然由后端校验 `X-API-Key`。
"""
from __future__ import annotations

from typing import Any, Dict

from .__about__ import __version__ as VERSION

PUBLIC_DOC_PATHS = ("/api/ext/docs", "/api/ext/docs/", "/api/ext/openapi.json")


def openapi_document() -> Dict[str, Any]:
    """返回外部 API 的 OpenAPI 3.1 描述（纯数据，无 IO）。"""
    return {
        "openapi": "3.1.0",
        "info": {
            "title": "InferHub Pricer 外部账号 API",
            "version": VERSION,
            "description": (
                "用 API Key 添加 / 查询账号、管理账号代理与触发重新检查。"
                "除文档本身外，所有接口都需要 `X-API-Key` 请求头"
                "（或 `Authorization: Bearer <key>`）。"
            ),
        },
        "servers": [{"url": "/"}],
        "security": [{"ApiKeyAuth": []}, {"BearerAuth": []}],
        "tags": [{"name": "账号"}, {"name": "查询"}, {"name": "运维"}],
        "paths": {
            "/api/ext/status": {
                "get": {
                    "tags": ["查询"],
                    "summary": "版本与账号池摘要",
                    "parameters": [_force_param()],
                    "responses": _responses(200, "版本、运行模式与账号池摘要"),
                }
            },
            "/api/ext/accounts": {
                "get": {
                    "tags": ["查询"],
                    "summary": "查询账号列表（可按在售等状态过滤）",
                    "parameters": [
                        {"name": "slug", "in": "query", "schema": {"type": "string"},
                         "description": "平台 slug，例如 codebuddy-cn"},
                        {"name": "status", "in": "query",
                         "schema": {"type": "string",
                                    "enum": ["all", "onsale", "cooling", "drained",
                                             "invalid", "valid"]},
                         "description": "账号状态过滤；onsale = 当前在售"},
                        _force_param(),
                    ],
                    "responses": _responses(200, "账号列表；含在售状态、剩余/总积分与代理"),
                }
            },
            "/api/ext/pool": {
                "get": {
                    "tags": ["查询"],
                    "summary": "查询账号池汇总（在售 / 冷却 / 失效 / 耗尽 与积分合计）",
                    "parameters": [
                        {"name": "slug", "in": "query", "schema": {"type": "string"},
                         "description": "只返回这个平台的细分；不传 = 全部平台"},
                        _force_param(),
                    ],
                    "responses": _responses(200, "账号池计数与积分合计"),
                }
            },
            "/api/ext/accounts/add": {
                "post": {
                    "tags": ["账号"],
                    "summary": "添加单个 / 批量账号（支持代理池轮换）",
                    "requestBody": {
                        "required": True,
                        "content": {"application/json": {"schema": {
                            "type": "object",
                            "required": ["slug", "keys"],
                            "properties": {
                                "slug": {"type": "string",
                                         "description": "平台 slug（也认 upstreamSlug）"},
                                "keys": {"oneOf": [{"type": "string"}, {"type": "array",
                                         "items": {"type": "string"}}],
                                         "description": "key / token；字符串按换行分隔，或数组"},
                                "labelPrefix": {"type": "string"},
                                "proxy": {"type": "string",
                                          "description": "单个代理（旧入口，不能含换行）；"
                                                         "传空串 = 这一批不用代理"},
                                "proxies": {"type": "array", "items": {"type": "string"},
                                            "description": "代理池；按账号轮换，覆盖默认池且不推进默认游标；"
                                                           "传 [] = 不用代理"},
                                "proxyFallback": {"type": "boolean",
                                                  "description": "代理不可达时是否走 InferHub 网络"},
                                "probeModel": {"type": "string"},
                                "monthlySpendCapUsdc": {"type": "number",
                                                        "description": "仅 bedrock 用"},
                            },
                        }}},
                    },
                    "responses": _responses(200, "添加结果（created / failed / results 等）"),
                }
            },
            "/api/ext/accounts/proxy": {
                "post": {
                    "tags": ["账号"],
                    "summary": "给已有账号设 / 改 / 清代理（单个或批量轮换代理池）",
                    "requestBody": {
                        "required": True,
                        "content": {"application/json": {"schema": {
                            "type": "object",
                            "properties": {
                                "id": {"type": "string", "description": "单个账号 id"},
                                "ids": {"type": "array", "items": {"type": "string"},
                                        "description": "批量账号 id（也认 providerIds）"},
                                "proxyUrl": {"type": "string", "description": "单账号代理"},
                                "proxy": {"type": "string", "description": "单账号代理别名"},
                                "proxies": {"type": "array", "items": {"type": "string"},
                                            "description": "代理池；按账号轮换"},
                                "proxyUrls": {"type": "array", "items": {"type": "string"},
                                              "description": "proxies 的别名"},
                                "fallback": {"type": "boolean",
                                             "description": "代理不可达时是否走 InferHub 网络"},
                                "clear": {"type": "boolean",
                                          "description": "单账号：清除自己的代理"},
                            },
                        }}},
                    },
                    "responses": _responses(200, "设置结果（results / unchanged 等）"),
                }
            },
            "/api/ext/recheck": {
                "post": {
                    "tags": ["运维"],
                    "summary": "让平台重新检查账号",
                    "requestBody": {
                        "required": False,
                        "content": {"application/json": {"schema": {
                            "type": "object",
                            "properties": {
                                "slug": {"type": "string"},
                                "target": {"type": "string",
                                           "description": "默认 recoverable"},
                            },
                        }}},
                    },
                    "responses": _responses(200, "重新检查结果"),
                }
            },
        },
        "components": {
            "securitySchemes": {
                "ApiKeyAuth": {"type": "apiKey", "in": "header", "name": "X-API-Key"},
                "BearerAuth": {"type": "http", "scheme": "bearer"},
            },
            "schemas": {
                "Error": {
                    "type": "object",
                    "properties": {"error": {"type": "string"}},
                    "required": ["error"],
                },
            },
        },
    }


def _force_param() -> Dict[str, Any]:
    return {"name": "force", "in": "query",
            "schema": {"type": "string", "enum": ["0", "1"]},
            "description": "1 = 跳过本地 10 秒缓存，立刻重读平台"}


def _responses(code: int, desc: str) -> Dict[str, Any]:
    return {
        str(code): {"description": desc,
                    "content": {"application/json": {"schema": {"type": "object"}}}},
        "400": {"description": "参数错误",
                "content": {"application/json": {"schema": {"$ref": "#/components/schemas/Error"}}}},
        "401": {"description": "缺少或错误的 API Key",
                "content": {"application/json": {"schema": {"$ref": "#/components/schemas/Error"}}}},
        "404": {"description": "未知接口",
                "content": {"application/json": {"schema": {"$ref": "#/components/schemas/Error"}}}},
    }


_HTML = r"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>InferHub Pricer 外部账号 API 文档</title>
<style>
  :root {
    --bg: #f7f8fa; --fg: #1b1f24; --muted: #5b6470; --card: #ffffff;
    --border: #d8dee6; --accent: #1f6feb; --code-bg: #eef2f7; --warn: #9a6700;
  }
  @media (prefers-color-scheme: dark) {
    :root {
      --bg: #0f1216; --fg: #e6edf3; --muted: #9aa4b2; --card: #161b22;
      --border: #30363d; --accent: #58a6ff; --code-bg: #0b0f14; --warn: #d29922;
    }
  }
  * { box-sizing: border-box; }
  body {
    margin: 0; background: var(--bg); color: var(--fg);
    font: 14px/1.65 -apple-system, BlinkMacSystemFont, "Segoe UI", "PingFang SC",
          "Microsoft YaHei", sans-serif;
  }
  .wrap { max-width: 1080px; margin: 0 auto; padding: 28px 20px 64px; }
  header { border-bottom: 1px solid var(--border); padding-bottom: 18px; margin-bottom: 22px; }
  h1 { font-size: 24px; margin: 0 0 8px; }
  h2 { font-size: 18px; margin: 30px 0 10px; }
  h3 { font-size: 15px; margin: 18px 0 6px; }
  p { margin: 6px 0; }
  a { color: var(--accent); text-decoration: none; }
  a:hover { text-decoration: underline; }
  code, pre { font-family: ui-monospace, SFMono-Regular, Consolas, monospace; }
  code { background: var(--code-bg); padding: 1px 5px; border-radius: 4px; font-size: 12px; }
  pre {
    background: var(--code-bg); border: 1px solid var(--border); border-radius: 8px;
    padding: 12px 14px; overflow: auto; font-size: 12px; line-height: 1.55;
  }
  pre code { background: transparent; padding: 0; }
  .card {
    background: var(--card); border: 1px solid var(--border); border-radius: 10px;
    padding: 14px 16px; margin: 12px 0;
  }
  .muted { color: var(--muted); }
  .warn { color: var(--warn); }
  .tag {
    display: inline-block; font-size: 11px; font-weight: 600; padding: 1px 7px;
    border-radius: 999px; border: 1px solid var(--border); margin-right: 6px;
    vertical-align: middle;
  }
  .get { color: #1a7f37; border-color: #1a7f37; }
  .post { color: #9a6700; border-color: #9a6700; }
  @media (prefers-color-scheme: dark) {
    .get { color: #3fb950; border-color: #3fb950; }
    .post { color: #d29922; border-color: #d29922; }
  }
  .endpoint { display: flex; flex-wrap: wrap; align-items: baseline; gap: 8px; margin: 4px 0 8px; }
  .endpoint code { font-size: 13px; font-weight: 600; }
  table { border-collapse: collapse; width: 100%; margin: 8px 0 12px; font-size: 12.5px; }
  th, td { border: 1px solid var(--border); padding: 6px 8px; text-align: left; vertical-align: top; }
  th { background: var(--code-bg); font-weight: 600; }
  nav { margin: 12px 0 4px; display: flex; flex-wrap: wrap; gap: 6px 14px; font-size: 13px; }
  .copy-row { display: flex; flex-wrap: wrap; gap: 6px; align-items: center; margin: 6px 0; }
  button.copy {
    cursor: pointer; border: 1px solid var(--border); background: var(--card);
    color: var(--fg); border-radius: 6px; padding: 3px 9px; font-size: 12px;
  }
  button.copy:hover { border-color: var(--accent); color: var(--accent); }
  @media (max-width: 640px) {
    .wrap { padding: 18px 12px 48px; }
    table { display: block; overflow-x: auto; }
  }
</style>
</head>
<body>
<div class="wrap">
<header>
  <h1>InferHub Pricer 外部账号 API</h1>
  <p class="muted">版本 <code>{{VERSION}}</code> · 用 API Key 添加 / 查询账号、管理代理、触发重新检查。</p>
  <p class="muted">本页与 <a href="/api/ext/openapi.json"><code>/api/ext/openapi.json</code></a>
  可以匿名访问；真正的业务接口需要请求头 <code>X-API-Key</code>。</p>
</header>

<nav>
  <a href="#auth">认证</a>
  <a href="#add">添加账号</a>
  <a href="#query">查询在售与积分</a>
  <a href="#proxy">账号代理</a>
  <a href="#recheck">重新检查</a>
  <a href="#errors">错误与限制</a>
  <a href="/api/ext/openapi.json">OpenAPI JSON</a>
</nav>

<section id="auth" class="card">
  <h2>认证</h2>
  <p>在控制台「账号管理 → 外部程序 API」里生成 API Key。之后每个业务请求带下面任意一种请求头：</p>
  <pre><code>X-API-Key: &lt;你的 API Key&gt;
Authorization: Bearer &lt;你的 API Key&gt;</code></pre>
  <p>API 地址前缀就是当前页面的地址：<code><span data-origin>https://你的控制台域名</span>/api/ext</code>。</p>
  <p class="warn">没有生成 Key 时所有业务接口返回 401；重新生成 Key 后旧 Key 立刻失效。Key 不要拼在 URL 查询串里，也不要发给不可信的程序。</p>
</section>

<section id="add">
  <h2><span class="tag post">POST</span><code>/api/ext/accounts/add</code></h2>
  <p>添加单个或批量账号。请求体是 JSON；<code>keys</code> 可以是换行分隔的字符串，也可以是字符串数组。</p>
  <div class="copy-row">
    <code id="curl-add">curl -X POST "<span data-origin>https://你的控制台域名</span>/api/ext/accounts/add" \
  -H "Content-Type: application/json" \
  -H "X-API-Key: &lt;你的 API Key&gt;" \
  -d '{"slug":"codebuddy-cn","keys":["key1","key2"],"labelPrefix":"batch-1"}'</code>
    <button class="copy" data-copy="curl-add">复制</button>
  </div>
  <table>
    <tr><th>字段</th><th>必填</th><th>说明</th></tr>
    <tr><td><code>slug</code> / <code>upstreamSlug</code></td><td>是</td><td>平台 slug，例如 <code>codebuddy-cn</code>、<code>opencode-go</code>；必须是当前账号池里存在的平台。</td></tr>
    <tr><td><code>keys</code></td><td>是</td><td>换行分隔的字符串或字符串数组；单个账号就是只有一行/一个元素。</td></tr>
    <tr><td><code>labelPrefix</code></td><td>否</td><td>账号名前缀。</td></tr>
    <tr><td><code>proxy</code></td><td>否</td><td>单个代理（旧入口，不能含换行）。不传 = 用控制台设置的默认代理池；传 <code>""</code> = 这一批不用代理。</td></tr>
    <tr><td><code>proxies</code></td><td>否</td><td>代理池（数组或换行分隔字符串）。传了就覆盖默认代理池：这一批按账号依次轮换，从第 1 个代理开始，不推进默认游标；传 <code>[]</code> = 这一批不用代理。</td></tr>
    <tr><td><code>proxyFallback</code> / <code>proxy_fallback</code></td><td>否</td><td>代理不可达时是否走 InferHub 自己的网络；不传 = 用控制台默认兜底开关。</td></tr>
    <tr><td><code>probeModel</code></td><td>否</td><td>API-key 平台的探测模型。</td></tr>
    <tr><td><code>monthlySpendCapUsdc</code></td><td>否</td><td>仅 <code>bedrock</code> 用。</td></tr>
  </table>
  <h3>代理池怎么轮换</h3>
  <p>默认代理池带持久化游标：例如池里是 <code>[A, B, C]</code>，第一次调用加 2 个号 → 第 1 个用 A、第 2 个用 B；下一次调用加 1 个号 → 用 C；再下一次 → 回到 A。游标按实际从池中分配的账号数推进，重启后仍接着走。</p>
  <p><code>keys</code> 某一行写成 <code>credential|proxy</code> 时该行自带代理优先，且不消耗代理池；平台不支持行内代理的 <code>azure / bedrock / devin / grok-build / kiro</code> 除外，会按代理分组用请求级 <code>proxy</code> 分批下发。超过平台限制（一次最多 50 个不同代理、代理不同时最多 100 个账号）会自动拆批。</p>
  <p>返回包含 <code>created</code>、<code>failed</code>、<code>results</code>，以及 <code>proxyApplied</code>、<code>proxyPoolSize</code>、<code>proxyFallback</code>、<code>usedDefaultProxy</code>、<code>usedDefaultFallback</code>。平台会先测试代理，测试失败的账号不会加入。</p>
  <div class="copy-row">
    <code id="curl-add-pool">curl -X POST "<span data-origin>https://你的控制台域名</span>/api/ext/accounts/add" \
  -H "Content-Type: application/json" \
  -H "X-API-Key: &lt;你的 API Key&gt;" \
  -d '{"slug":"codebuddy-cn","keys":["k1","k2","k3"],"proxies":["http://u1:p1@127.0.0.1:8081","socks5://u2:p2@127.0.0.1:1082"]}'</code>
    <button class="copy" data-copy="curl-add-pool">复制</button>
  </div>
</section>

<section id="query">
  <h2><span class="tag get">GET</span><code>/api/ext/accounts</code></h2>
  <p>查询账号列表。查询参数：</p>
  <table>
    <tr><th>参数</th><th>说明</th></tr>
    <tr><td><code>slug</code></td><td>只返回这个平台的账号。</td></tr>
    <tr><td><code>status</code></td><td><code>all</code>（默认）、<code>onsale</code>（当前在售）、<code>cooling</code>（冷却）、<code>drained</code>（耗尽）、<code>invalid</code>（失效）、<code>valid</code>（有效）。</td></tr>
    <tr><td><code>force</code></td><td><code>1</code> = 跳过本地 10 秒缓存，立刻重读平台。</td></tr>
  </table>
  <p>每个账号返回 <code>id</code>、<code>name</code>、<code>upstreamSlug</code>、<code>status</code>、<code>enabled</code>、<code>onsale</code>、<code>drained</code>、<code>cooling</code>、<code>remaining</code>、<code>limit</code>、<code>remainingPct</code>、<code>usedPct</code>、<code>windows</code>、<code>drainedUntil</code>、<code>cooldownUntil</code>、<code>ownProxy</code>、<code>ownProxyAvailable</code>、<code>ownProxyFallback</code> 等。积分口径是<strong>全部额度窗口相加</strong>。</p>
  <div class="copy-row">
    <code id="curl-accounts">curl "<span data-origin>https://你的控制台域名</span>/api/ext/accounts?status=onsale" \
  -H "X-API-Key: &lt;你的 API Key&gt;"</code>
    <button class="copy" data-copy="curl-accounts">复制</button>
  </div>

  <h2><span class="tag get">GET</span><code>/api/ext/pool</code></h2>
  <p>查询账号池汇总：<code>total / onsale / valid / invalid / drained / cooling</code> 计数，以及 <code>remaining / limit / pct</code>（按 <code>onsale / cooling / invalid / all</code> 分类）和冷却/耗尽解冻时间。传 <code>slug=</code> 返回该平台细分，不传返回全部平台。</p>
  <div class="copy-row">
    <code id="curl-pool">curl "<span data-origin>https://你的控制台域名</span>/api/ext/pool?slug=codebuddy-cn" \
  -H "X-API-Key: &lt;你的 API Key&gt;"</code>
    <button class="copy" data-copy="curl-pool">复制</button>
  </div>

  <h2><span class="tag get">GET</span><code>/api/ext/status</code></h2>
  <p>返回版本、运行模式（<code>dryRun</code> / <code>autoRun</code>）与账号池摘要；支持 <code>force=1</code>。</p>
</section>

<section id="proxy">
  <h2><span class="tag post">POST</span><code>/api/ext/accounts/proxy</code></h2>
  <p>给已有账号设 / 改 / 清代理。单账号用 <code>id</code>，批量用 <code>ids</code>（也认 <code>providerIds</code>）。</p>
  <table>
    <tr><th>字段</th><th>说明</th></tr>
    <tr><td><code>id</code></td><td>单个账号 id。</td></tr>
    <tr><td><code>ids</code></td><td>批量账号 id 数组。</td></tr>
    <tr><td><code>proxyUrl</code> / <code>proxy</code></td><td>单账号代理。</td></tr>
    <tr><td><code>proxies</code> / <code>proxyUrls</code></td><td>批量代理池：按账号顺序轮换分配（不足时循环）；超过 50 个账号自动拆批。</td></tr>
    <tr><td><code>fallback</code></td><td>代理不可达时是否走 InferHub 自己的网络。</td></tr>
    <tr><td><code>clear</code></td><td>单账号：<code>true</code> = 清除自己的代理。</td></tr>
  </table>
  <p>批量不传代理池时使用默认代理池，并推进默认游标；单账号不传代理且不传 <code>fallback</code> 时也会从默认代理池取下一个。</p>
  <div class="copy-row">
    <code id="curl-proxy">curl -X POST "<span data-origin>https://你的控制台域名</span>/api/ext/accounts/proxy" \
  -H "Content-Type: application/json" \
  -H "X-API-Key: &lt;你的 API Key&gt;" \
  -d '{"ids":["id1","id2","id3"],"proxies":["http://u1:p1@127.0.0.1:8081","socks5://u2:p2@127.0.0.1:1082"],"fallback":true}'</code>
    <button class="copy" data-copy="curl-proxy">复制</button>
  </div>
</section>

<section id="recheck">
  <h2><span class="tag post">POST</span><code>/api/ext/recheck</code></h2>
  <p>让平台重新检查账号（账号 token / 额度更新后，平台不会自己重新探测）。请求体可选：<code>{"slug":"codebuddy-cn","target":"recoverable"}</code>。</p>
  <div class="copy-row">
    <code id="curl-recheck">curl -X POST "<span data-origin>https://你的控制台域名</span>/api/ext/recheck" \
  -H "Content-Type: application/json" \
  -H "X-API-Key: &lt;你的 API Key&gt;" \
  -d '{"slug":"codebuddy-cn"}'</code>
    <button class="copy" data-copy="curl-recheck">复制</button>
  </div>
</section>

<section id="errors" class="card">
  <h2>错误与限制</h2>
  <p>错误响应统一是 JSON：<code>{"error": "说明"}</code>。常见状态码：<code>400</code> 参数错误、<code>401</code> 缺少或错误的 API Key、<code>404</code> 未知接口、<code>500</code> 内部错误、<code>502</code> 上游平台错误。</p>
  <p>外部接口不修改价格，只负责账号与代理。平台自身对账号池的写入有限流，批量操作请合理控制频率。</p>
  <p class="muted">OpenAPI 3.1 描述：<a href="/api/ext/openapi.json"><code>/api/ext/openapi.json</code></a></p>
</section>

</div>
<script>
(function () {
  var origin = location.origin;
  document.querySelectorAll("[data-origin]").forEach(function (el) {
    el.textContent = origin;
  });
  document.querySelectorAll("button.copy").forEach(function (btn) {
    btn.addEventListener("click", function () {
      var el = document.getElementById(btn.getAttribute("data-copy"));
      if (!el) return;
      var text = el.innerText;
      if (navigator.clipboard && navigator.clipboard.writeText) {
        navigator.clipboard.writeText(text).then(function () {
          btn.textContent = "已复制";
          setTimeout(function () { btn.textContent = "复制"; }, 1200);
        });
      }
    });
  });
})();
</script>
</body>
</html>
"""


def docs_html() -> str:
    """返回公开 API 文档 HTML（无外部资源，亮/暗主题跟随系统）。"""
    return _HTML.replace("{{VERSION}}", VERSION)
