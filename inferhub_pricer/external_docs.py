# -*- coding: utf-8 -*-
"""外部程序 API 的公开文档（HTML + OpenAPI 3.1）。

这两个页面**不需要任何认证**（不需要网关 Basic Auth，也不需要外部 API Key），
因为文档本身不含凭据；真正的接口仍然由后端校验 `X-API-Key`。
"""
from __future__ import annotations

from typing import Any, Dict

from .__about__ import __version__ as VERSION

PUBLIC_DOC_PATHS = ("/api/ext/docs", "/api/ext/docs/", "/api/ext/openapi.json")


def _force_param() -> Dict[str, Any]:
    return {"name": "force", "in": "query",
            "schema": {"type": "string", "enum": ["0", "1"]},
            "description": "1 = 跳过本地 10 秒缓存，立刻重读平台"}


def _err_responses() -> Dict[str, Any]:
    err = {"content": {"application/json": {"schema": {"$ref": "#/components/schemas/Error"}}}}
    return {
        "400": {"description": "参数错误", **err},
        "401": {"description": "缺少或错误的 API Key", **err},
        "404": {"description": "未知接口", **err},
        "500": {"description": "内部错误", **err},
        "502": {"description": "上游平台错误", **err},
    }


def _ok(schema: str, desc: str) -> Dict[str, Any]:
    return {"description": desc,
            "content": {"application/json": {"schema": {"$ref": f"#/components/schemas/{schema}"}}}}


def openapi_document() -> Dict[str, Any]:
    """返回外部 API 的 OpenAPI 3.1 描述（纯数据，无 IO）。"""
    paths: Dict[str, Any] = {
        "/api/ext/docs": {
            "get": {
                "tags": ["文档"],
                "operationId": "getDocs",
                "summary": "公开 HTML API 文档（无需认证）",
                "security": [],
                "responses": {
                    "200": {"description": "HTML 文档",
                            "content": {"text/html": {"schema": {"type": "string"}}}},
                },
            }
        },
        "/api/ext/openapi.json": {
            "get": {
                "tags": ["文档"],
                "operationId": "getOpenApi",
                "summary": "公开 OpenAPI 3.1 描述（无需认证）",
                "security": [],
                "responses": {
                    "200": {"description": "OpenAPI JSON",
                            "content": {"application/json": {"schema": {"type": "object"}}}},
                },
            }
        },
        "/api/ext/status": {
            "get": {
                "tags": ["查询"],
                "operationId": "getStatus",
                "summary": "版本与账号池摘要",
                "parameters": [_force_param()],
                "responses": {"200": _ok("StatusResult", "版本、运行模式与账号池摘要"),
                              **_err_responses()},
            }
        },
        "/api/ext/accounts": {
            "get": {
                "tags": ["查询"],
                "operationId": "listAccounts",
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
                "responses": {"200": _ok("AccountList", "账号列表；含在售状态、剩余/总积分与代理"),
                              **_err_responses()},
            }
        },
        "/api/ext/pool": {
            "get": {
                "tags": ["查询"],
                "operationId": "getPool",
                "summary": "查询账号池汇总（在售 / 冷却 / 失效 / 耗尽 与积分合计）",
                "parameters": [
                    {"name": "slug", "in": "query", "schema": {"type": "string"},
                     "description": "只返回这个平台的细分；不传 = 全部平台"},
                    _force_param(),
                ],
                "responses": {"200": _ok("PoolSummary", "账号池计数与积分合计"),
                              **_err_responses()},
            }
        },
        "/api/ext/accounts/add": {
            "post": {
                "tags": ["账号"],
                "operationId": "addAccounts",
                "summary": "添加单个 / 批量账号（支持代理池轮换）",
                "description": (
                    "keys 可以是换行分隔字符串或数组。默认代理池带持久化游标，"
                    "按账号依次轮换、跨调用继续；传 proxies 覆盖这一批且不推进默认游标。"
                    "支持行内代理的平台会写成 credential|proxy 批量下发；"
                    "azure / bedrock / devin / grok-build / kiro 会按代理分组下发。"
                ),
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
                            "labelPrefix": {"type": "string", "description": "账号名前缀"},
                            "proxy": {"type": "string",
                                      "description": "单个代理（旧入口，不能含换行）；"
                                                     "传空串 = 这一批不用代理"},
                            "proxies": {"type": "array", "items": {"type": "string"},
                                        "description": "代理池；按账号轮换，覆盖默认池且不推进默认游标；"
                                                       "传 [] = 不用代理"},
                            "proxyFallback": {"type": "boolean",
                                              "description": "代理不可达时是否走 InferHub 网络"},
                            "proxy_fallback": {"type": "boolean",
                                               "description": "proxyFallback 的别名"},
                            "probeModel": {"type": "string"},
                            "monthlySpendCapUsdc": {"type": "number",
                                                    "description": "仅 bedrock 用"},
                        },
                        "example": {"slug": "codebuddy-cn",
                                    "keys": ["key1", "key2"],
                                    "labelPrefix": "batch-1"},
                    }}},
                },
                "responses": {"200": _ok("AddResult", "添加结果（created / failed / results 等）"),
                              **_err_responses()},
            }
        },
        "/api/ext/accounts/delete": {
            "post": {
                "tags": ["账号"],
                "operationId": "deleteAccounts",
                "summary": "删除单个 / 批量账号（按账号 id）",
                "description": "用 id 或 ids 指定要删的账号；删除前先用 GET /api/ext/accounts 查询。",
                "requestBody": {
                    "required": True,
                    "content": {"application/json": {"schema": {
                        "type": "object",
                        "properties": {
                            "id": {"type": "string", "description": "单个账号 id"},
                            "ids": {"type": "array", "items": {"type": "string"},
                                    "description": "要删除的账号 id 列表"},
                            "providerIds": {"type": "array", "items": {"type": "string"},
                                            "description": "ids 的别名"},
                        },
                        "example": {"ids": ["id1", "id2"]},
                    }}},
                },
                "responses": {"200": _ok("DeleteResult", "删除结果"),
                              **_err_responses()},
            }
        },
        "/api/ext/accounts/delete-invalid": {
            "post": {
                "tags": ["账号"],
                "operationId": "deleteInvalidAccounts",
                "summary": "删除某个平台下所有失效账号",
                "requestBody": {
                    "required": True,
                    "content": {"application/json": {"schema": {
                        "type": "object",
                        "required": ["slug"],
                        "properties": {
                            "slug": {"type": "string",
                                     "description": "平台 slug（也认 upstreamSlug）"},
                        },
                        "example": {"slug": "codebuddy-cn"},
                    }}},
                },
                "responses": {"200": _ok("DeleteResult", "删除失效账号结果"),
                              **_err_responses()},
            }
        },
        "/api/ext/accounts/replace": {
            "post": {
                "tags": ["账号"],
                "operationId": "replaceAccounts",
                "summary": "删除旧账号并用新凭据添加新账号入池（二次跑号后替换）",
                "description": (
                    "用于「账号无效 → 外部程序二次跑号拿到新凭据 → 删旧重新添加」的流程。"
                    "先删除 ids / oldIds 指定的旧账号，再用 keys / newKeys 添加新账号"
                    "（代理池、兜底、labelPrefix 等字段与 /accounts/add 相同）。"
                    "注意顺序是先删后加；如果旧账号删除成功但新账号添加失败，"
                    "旧账号已经删除，错误信息会说明。"
                ),
                "requestBody": {
                    "required": True,
                    "content": {"application/json": {"schema": {
                        "type": "object",
                        "required": ["slug", "keys"],
                        "properties": {
                            "slug": {"type": "string",
                                     "description": "平台 slug（也认 upstreamSlug）"},
                            "ids": {"type": "array", "items": {"type": "string"},
                                    "description": "要删除的旧账号 id 列表"},
                            "oldIds": {"type": "array", "items": {"type": "string"},
                                       "description": "ids 的别名"},
                            "id": {"type": "string", "description": "单个旧账号 id"},
                            "keys": {"oneOf": [{"type": "string"}, {"type": "array",
                                     "items": {"type": "string"}}],
                                     "description": "二次跑号后拿到的新凭据；字符串按换行分隔或数组"},
                            "newKeys": {"oneOf": [{"type": "string"}, {"type": "array",
                                        "items": {"type": "string"}}],
                                        "description": "keys 的别名"},
                            "labelPrefix": {"type": "string"},
                            "proxy": {"type": "string",
                                      "description": "单个代理（旧入口）；传空串 = 不用代理"},
                            "proxies": {"type": "array", "items": {"type": "string"},
                                        "description": "代理池；按账号轮换"},
                            "proxyFallback": {"type": "boolean"},
                            "probeModel": {"type": "string"},
                            "monthlySpendCapUsdc": {"type": "number"},
                        },
                        "example": {"slug": "codebuddy-cn", "ids": ["old-id"],
                                    "keys": ["new-key"]},
                    }}},
                },
                "responses": {"200": _ok("ReplaceResult", "替换结果（deleted + created 等）"),
                              **_err_responses()},
            }
        },
        "/api/ext/accounts/update": {
            "post": {
                "tags": ["账号"],
                "operationId": "updateAccounts",
                "summary": "启用 / 停用或改名账号（单个 / 批量）",
                "description": "至少给 enabled 或 label 之一；用 id 或 ids 指定账号。",
                "requestBody": {
                    "required": True,
                    "content": {"application/json": {"schema": {
                        "type": "object",
                        "properties": {
                            "id": {"type": "string"},
                            "ids": {"type": "array", "items": {"type": "string"}},
                            "providerIds": {"type": "array", "items": {"type": "string"},
                                            "description": "ids 的别名"},
                            "enabled": {"type": "boolean",
                                        "description": "true = 启用，false = 停用"},
                            "label": {"type": "string", "description": "账号名"},
                        },
                        "example": {"ids": ["id1", "id2"], "enabled": False},
                    }}},
                },
                "responses": {"200": _ok("UpdateResult", "更新结果"),
                              **_err_responses()},
            }
        },
        "/api/ext/accounts/proxy": {
            "post": {
                "tags": ["账号"],
                "operationId": "setAccountProxy",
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
                        "example": {"ids": ["id1", "id2"],
                                    "proxies": ["http://u1:p1@127.0.0.1:8081",
                                                "socks5://u2:p2@127.0.0.1:1082"],
                                    "fallback": True},
                    }}},
                },
                "responses": {"200": _ok("ProxyResult", "设置结果（results / unchanged 等）"),
                              **_err_responses()},
            }
        },
        "/api/ext/recheck": {
            "post": {
                "tags": ["运维"],
                "operationId": "recheckAccounts",
                "summary": "让平台重新检查账号",
                "requestBody": {
                    "required": False,
                    "content": {"application/json": {"schema": {
                        "type": "object",
                        "properties": {
                            "slug": {"type": "string", "description": "平台 slug"},
                            "target": {"type": "string",
                                       "description": "默认 recoverable"},
                        },
                        "example": {"slug": "codebuddy-cn"},
                    }}},
                },
                "responses": {"200": _ok("RecheckResult", "重新检查结果"),
                              **_err_responses()},
            }
        },
    }

    return {
        "openapi": "3.1.0",
        "info": {
            "title": "InferHub Pricer 外部账号 API",
            "version": VERSION,
            "description": (
                "用 API Key 添加 / 删除 / 更新 / 查询账号、管理代理与触发重新检查。"
                "除 `/api/ext/docs` 与 `/api/ext/openapi.json` 外，所有接口都需要 "
                "`X-API-Key` 请求头（或 `Authorization: Bearer <key>`）。"
                "自动补号参考流程：轮询 `GET /api/ext/pool?slug=...` 的 `onsale`，"
                "低于阈值时 `POST /api/ext/accounts/add`；账号无效时可按自己的条件"
                "先尝试 `POST /api/ext/recheck`，仍无效则二次跑号拿到新凭据后调用 "
                "`POST /api/ext/accounts/replace`（删旧加新）；需要清理时先查询账号，"
                "再调用 `POST /api/ext/accounts/delete` 或 `delete-invalid`。"
            ),
        },
        "servers": [{"url": "/"}],
        "security": [{"ApiKeyAuth": []}, {"BearerAuth": []}],
        "tags": [
            {"name": "账号", "description": "添加、删除、更新账号与代理"},
            {"name": "查询", "description": "账号列表、账号池汇总与状态"},
            {"name": "运维", "description": "重新检查账号"},
            {"name": "文档", "description": "公开文档（无需认证）"},
        ],
        "paths": paths,
        "components": {
            "securitySchemes": {
                "ApiKeyAuth": {"type": "apiKey", "in": "header", "name": "X-API-Key"},
                "BearerAuth": {"type": "http", "scheme": "bearer"},
            },
            "schemas": {
                "Error": {
                    "type": "object",
                    "required": ["error"],
                    "properties": {"error": {"type": "string"}},
                },
                "Account": {
                    "type": "object",
                    "description": "账号行（字段随平台返回；积分按全部额度窗口相加）",
                    "properties": {
                        "id": {"type": "string"},
                        "name": {"type": "string"},
                        "upstreamSlug": {"type": "string"},
                        "enabled": {"type": "boolean"},
                        "status": {"type": ["string", "null"],
                                   "description": "平台 key 检查状态，ok = 有效"},
                        "onsale": {"type": "boolean", "description": "当前在售"},
                        "drained": {"type": "boolean"},
                        "cooling": {"type": "boolean"},
                        "remaining": {"type": ["integer", "null"],
                                      "description": "所有额度窗口剩余之和；null = 没读数"},
                        "limit": {"type": ["integer", "null"],
                                  "description": "所有额度窗口总额度之和"},
                        "remainingPct": {"type": ["number", "null"]},
                        "usedPct": {"type": ["number", "null"]},
                        "windows": {"type": "integer",
                                    "description": "参与合计的额度窗口个数"},
                        "drainedUntil": {"type": ["string", "null"]},
                        "cooldownUntil": {"type": ["string", "null"]},
                        "drainedUntilTs": {"type": ["number", "null"]},
                        "cooldownUntilTs": {"type": ["number", "null"]},
                        "ownProxy": {"type": ["string", "null"],
                                     "description": "账号自己的代理（scheme://host:port）；null = InferHub 网络"},
                        "ownProxyAvailable": {"type": "boolean"},
                        "ownProxyFallback": {"type": "boolean",
                                             "description": "代理不可达时是否走 InferHub 网络"},
                    },
                    "additionalProperties": True,
                },
                "AccountList": {
                    "type": "object",
                    "properties": {
                        "ok": {"type": "boolean"},
                        "ts": {"type": "number"},
                        "slug": {"type": ["string", "null"]},
                        "status": {"type": "string"},
                        "total": {"type": "integer"},
                        "filtered": {"type": "integer"},
                        "accounts": {"type": "array",
                                     "items": {"$ref": "#/components/schemas/Account"}},
                    },
                    "additionalProperties": True,
                },
                "PoolSummary": {
                    "type": "object",
                    "properties": {
                        "ok": {"type": "boolean"},
                        "slug": {"type": ["string", "null"]},
                        "ts": {"type": "number"},
                        "total": {"type": "integer"},
                        "onsale": {"type": "integer", "description": "当前在售账号数"},
                        "valid": {"type": "integer"},
                        "invalid": {"type": "integer"},
                        "drained": {"type": "integer"},
                        "cooling": {"type": "integer"},
                        "remaining": {"type": "object",
                                      "description": "按 onsale / cooling / invalid / all 分类的剩余积分合计"},
                        "limit": {"type": "object"},
                        "pct": {"type": "object"},
                        "byCat": {"type": "object"},
                        "thaws": {"type": "array", "items": {"type": "object"},
                                  "description": "冷却/耗尽解冻时间列表"},
                        "upstreams": {"type": "array", "items": {"type": "object"},
                                      "description": "不传 slug 时按平台分开的明细"},
                    },
                    "additionalProperties": True,
                },
                "StatusResult": {
                    "type": "object",
                    "properties": {
                        "ok": {"type": "boolean"},
                        "version": {"type": "string"},
                        "ts": {"type": "number"},
                        "dryRun": {"type": "boolean"},
                        "autoRun": {"type": "boolean"},
                        "accounts": {"$ref": "#/components/schemas/PoolSummary"},
                    },
                    "additionalProperties": True,
                },
                "AddResult": {
                    "type": "object",
                    "properties": {
                        "ok": {"type": "boolean"},
                        "slug": {"type": "string"},
                        "created": {"type": "integer"},
                        "failed": {"type": "integer"},
                        "id": {"type": ["string", "null"],
                               "description": "只成功添加 1 个账号时的账号 id"},
                        "ids": {"type": "array", "items": {"type": "string"},
                                "description": "成功添加的账号 id 列表（顺序与成功结果一致）"},
                        "results": {"type": "array", "items": {
                            "type": "object",
                            "properties": {
                                "index": {"type": "integer"},
                                "keyHint": {"type": "string"},
                                "ok": {"type": "boolean"},
                                "id": {"type": "string",
                                       "description": "成功时的新账号 id"},
                                "providerId": {"type": "string",
                                               "description": "平台原始字段，等于 id"},
                                "error": {"type": ["string", "null"]},
                            },
                            "additionalProperties": True,
                        }, "description": "每个 key 的平台返回结果（成功行带 id / providerId）"},
                        "proxyApplied": {"type": "boolean"},
                        "proxyPoolSize": {"type": "integer"},
                        "proxyFallback": {"type": "boolean"},
                        "usedDefaultProxy": {"type": "boolean"},
                        "usedDefaultFallback": {"type": "boolean"},
                    },
                    "additionalProperties": True,
                },
                "DeleteResult": {
                    "type": "object",
                    "properties": {
                        "ok": {"type": "boolean"},
                        "slug": {"type": "string"},
                        "requested": {"type": "integer"},
                        "deleted": {"type": ["integer", "null"]},
                        "deletedIds": {"type": "array", "items": {"type": "string"},
                                       "description": "请求删除的账号 id 列表"},
                        "result": {"type": "object",
                                   "description": "平台原始返回"},
                    },
                    "additionalProperties": True,
                },
                "ReplaceResult": {
                    "type": "object",
                    "properties": {
                        "ok": {"type": "boolean"},
                        "slug": {"type": "string"},
                        "deleted": {"type": ["integer", "null"]},
                        "deletedIds": {"type": "array", "items": {"type": "string"},
                                       "description": "被删除的旧账号 id 列表"},
                        "created": {"type": "integer"},
                        "failed": {"type": "integer"},
                        "id": {"type": ["string", "null"],
                               "description": "只成功添加 1 个新账号时的账号 id"},
                        "ids": {"type": "array", "items": {"type": "string"},
                                "description": "新添加账号的 id 列表"},
                        "results": {"type": "array", "items": {"type": "object"},
                                    "description": "新账号添加结果（成功行带 id / providerId）"},
                        "proxyApplied": {"type": "boolean"},
                        "proxyPoolSize": {"type": "integer"},
                        "proxyFallback": {"type": "boolean"},
                        "usedDefaultProxy": {"type": "boolean"},
                        "usedDefaultFallback": {"type": "boolean"},
                    },
                    "additionalProperties": True,
                },
                "UpdateResult": {
                    "type": "object",
                    "properties": {
                        "ok": {"type": "boolean"},
                        "requested": {"type": "integer"},
                        "updated": {"type": "integer"},
                        "results": {"type": "array", "items": {"type": "object"},
                                    "description": "每个账号的更新结果（ok / result / error）"},
                    },
                    "additionalProperties": True,
                },
                "ProxyResult": {
                    "type": "object",
                    "properties": {
                        "ok": {"type": "boolean"},
                        "id": {"type": "string"},
                        "proxy": {"type": "string"},
                        "fallback": {"type": "boolean"},
                        "results": {"type": "array", "items": {"type": "object"}},
                        "unchanged": {"type": "array", "items": {"type": "string"}},
                        "usedDefaultProxy": {"type": "boolean"},
                        "proxyPoolSize": {"type": "integer"},
                    },
                    "additionalProperties": True,
                },
                "RecheckResult": {
                    "type": "object",
                    "properties": {
                        "ok": {"type": "boolean"},
                        "probed": {"type": "integer"},
                        "batches": {"type": "integer"},
                    },
                    "additionalProperties": True,
                },
            },
        },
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
  .copy-row code { flex: 1; min-width: 260px; white-space: pre-wrap; }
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
  <p class="muted">版本 <code>{{VERSION}}</code> · 用 API Key 添加 / 删除 / 更新 / 查询账号、管理代理、触发重新检查。</p>
  <p class="muted">本页与 <a href="/api/ext/openapi.json"><code>/api/ext/openapi.json</code></a>
  可以匿名访问；真正的业务接口需要请求头 <code>X-API-Key</code>。</p>
</header>

<nav>
  <a href="#auth">认证</a>
  <a href="#add">添加账号</a>
  <a href="#query">查询在售与积分</a>
  <a href="#delete">删除与更新</a>
  <a href="#replace">无效替换</a>
  <a href="#proxy">账号代理</a>
  <a href="#recheck">重新检查</a>
  <a href="#auto">自动补号</a>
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
  <p><strong>新账号 id</strong>：成功添加后，顶层 <code>ids</code> 是成功账号 id 列表，<code>results</code> 里每个成功行也带 <code>id</code>（以及平台字段 <code>providerId</code>）；只成功添加 1 个账号时顶层还会直接给 <code>id</code>。后续删除 / 替换 / 查询都用这个 id。</p>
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

<section id="delete">
  <h2><span class="tag post">POST</span><code>/api/ext/accounts/delete</code></h2>
  <p>按账号 id 删除单个或批量账号。用 <code>id</code> 指定一个，或 <code>ids</code>（也认 <code>providerIds</code>）指定多个；先用 <code>GET /api/ext/accounts</code> 查到要删的 id。</p>
  <div class="copy-row">
    <code id="curl-delete">curl -X POST "<span data-origin>https://你的控制台域名</span>/api/ext/accounts/delete" \
  -H "Content-Type: application/json" \
  -H "X-API-Key: &lt;你的 API Key&gt;" \
  -d '{"ids":["id1","id2"]}'</code>
    <button class="copy" data-copy="curl-delete">复制</button>
  </div>
  <p>返回 <code>requested</code>（请求删除数量）、<code>deleted</code>（平台返回的删除数量）、<code>deletedIds</code>（请求删除的账号 id 列表）和平台原始返回 <code>result</code>。</p>

  <h2><span class="tag post">POST</span><code>/api/ext/accounts/delete-invalid</code></h2>
  <p>删除某个平台下所有 key 检查失效的账号（<code>status</code> 不是 <code>ok</code> 的账号）。</p>
  <div class="copy-row">
    <code id="curl-delete-invalid">curl -X POST "<span data-origin>https://你的控制台域名</span>/api/ext/accounts/delete-invalid" \
  -H "Content-Type: application/json" \
  -H "X-API-Key: &lt;你的 API Key&gt;" \
  -d '{"slug":"codebuddy-cn"}'</code>
    <button class="copy" data-copy="curl-delete-invalid">复制</button>
  </div>

  <h2><span class="tag post">POST</span><code>/api/ext/accounts/update</code></h2>
  <p>启用 / 停用账号（<code>enabled</code>）或改账号名（<code>label</code>），支持单个 <code>id</code> 或批量 <code>ids</code>。至少给 <code>enabled</code> 或 <code>label</code> 之一。</p>
  <div class="copy-row">
    <code id="curl-update">curl -X POST "<span data-origin>https://你的控制台域名</span>/api/ext/accounts/update" \
  -H "Content-Type: application/json" \
  -H "X-API-Key: &lt;你的 API Key&gt;" \
  -d '{"ids":["id1","id2"],"enabled":false}'</code>
    <button class="copy" data-copy="curl-update">复制</button>
  </div>
  <p>返回 <code>requested</code>、<code>updated</code> 和每个账号的 <code>results</code>（含 <code>ok</code> / <code>result</code> / <code>error</code>）。</p>
</section>

<section id="replace">
  <h2><span class="tag post">POST</span><code>/api/ext/accounts/replace</code></h2>
  <p>账号无效时，外部自动化程序可以在自己的条件合适时进行<strong>二次跑号</strong>（拿到新凭据），然后调用这个接口<strong>删除旧账号并添加新账号入池</strong>。也可以分两步分别调 <code>/accounts/delete</code> 和 <code>/accounts/add</code>。</p>
  <table>
    <tr><th>字段</th><th>说明</th></tr>
    <tr><td><code>slug</code> / <code>upstreamSlug</code></td><td>平台 slug。</td></tr>
    <tr><td><code>ids</code> / <code>oldIds</code> / <code>id</code></td><td>要删除的旧账号 id（单个或数组）。</td></tr>
    <tr><td><code>keys</code> / <code>newKeys</code></td><td>二次跑号后拿到的新凭据；换行分隔字符串或数组。</td></tr>
    <tr><td><code>labelPrefix</code>、<code>proxy</code>、<code>proxies</code>、<code>proxyFallback</code>、<code>probeModel</code>、<code>monthlySpendCapUsdc</code></td><td>与 <code>/accounts/add</code> 相同；默认代理池照常轮换。</td></tr>
  </table>
  <p>返回 <code>deleted</code>（删掉的旧账号数）、<code>deletedIds</code>、<code>created</code> / <code>failed</code> / <code>results</code>（新账号添加结果，成功行带 <code>id</code>）、顶层 <code>ids</code>（新账号 id 列表；单个成功时还有 <code>id</code>）以及代理相关字段。</p>
  <p class="warn">顺序是先删后加：如果旧账号删除成功但新账号添加失败，旧账号已经删除，错误信息会说明；请在自己的程序里记录重试。</p>
  <div class="copy-row">
    <code id="curl-replace">curl -X POST "<span data-origin>https://你的控制台域名</span>/api/ext/accounts/replace" \
  -H "Content-Type: application/json" \
  -H "X-API-Key: &lt;你的 API Key&gt;" \
  -d '{"slug":"codebuddy-cn","ids":["old-id"],"keys":["new-key"]}'</code>
    <button class="copy" data-copy="curl-replace">复制</button>
  </div>
  <h3>无效账号处理建议</h3>
  <ol>
    <li><code>GET /api/ext/accounts?slug=&lt;平台&gt;&amp;status=invalid</code> 找到失效账号；是否重试、间隔多久、最多几次由你的程序判断（条件合适再跑号，避免无限重试）。</li>
    <li>可以先调 <code>POST /api/ext/recheck</code> 让平台重新检查（有些临时问题会恢复）；仍然无效再二次跑号拿新凭据。</li>
    <li>调 <code>POST /api/ext/accounts/replace</code>（或先 delete 再 add）把新凭据加入账号池。</li>
  </ol>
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

<section id="auto" class="card">
  <h2>自动补号参考流程（由另一个程序驱动）</h2>
  <p>另一个程序可以按下面的循环管理账号池：</p>
  <ol>
    <li><code>GET /api/ext/pool?slug=&lt;平台&gt;</code> 读 <code>onsale</code>（当前在售账号数）；低于阈值时 <code>POST /api/ext/accounts/add</code> 用新的 key 补号（默认代理池会自动轮换）。</li>
    <li>账号无效时：<code>GET /api/ext/accounts?slug=&lt;平台&gt;&amp;status=invalid</code> 拿 id；按你的条件先尝试 <code>POST /api/ext/recheck</code>，仍无效则外部程序二次跑号拿到新凭据，再 <code>POST /api/ext/accounts/replace</code> 删旧加新（或分别调 delete + add）。</li>
    <li>需要批量清理时也可以直接 <code>POST /api/ext/accounts/delete-invalid</code> 清掉失效账号。</li>
    <li>账号 token / 额度更新后调用 <code>POST /api/ext/recheck</code>，再继续轮询。</li>
  </ol>
  <pre><code>import json, urllib.request

BASE = "<span data-origin>https://你的控制台域名</span>/api/ext"
KEY = "&lt;你的 API Key&gt;"

def call(method, path, body=None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(BASE + path, data=data, method=method)
    req.add_header("X-API-Key", KEY)
    if data is not None:
        req.add_header("Content-Type", "application/json")
    with urllib.request.urlopen(req, timeout=60) as r:
        return json.loads(r.read().decode())

slug = "codebuddy-cn"
pool = call("GET", f"/pool?slug={slug}")
if pool["onsale"] &lt; 3:                     # 在售不足，自动添加
    call("POST", "/accounts/add", {"slug": slug, "keys": ["key1", "key2"]})

bad = call("GET", f"/accounts?slug={slug}&amp;status=invalid")
for a in bad["accounts"]:                   # 条件合适时二次跑号并替换
    new_key = run_account_again(a)          # 由你的程序实现：用账号资料跑号拿新凭据
    if new_key:
        call("POST", "/accounts/replace",
             {"slug": slug, "ids": [a["id"]], "keys": [new_key]})</code></pre>
  <p class="muted">外部接口不修改价格，只负责账号与代理；具体阈值、key 来源和清理策略由你的程序决定。</p>
</section>

<section id="errors" class="card">
  <h2>错误与限制</h2>
  <p>错误响应统一是 JSON：<code>{"error": "说明"}</code>。常见状态码：<code>400</code> 参数错误、<code>401</code> 缺少或错误的 API Key、<code>404</code> 未知接口、<code>500</code> 内部错误、<code>502</code> 上游平台错误。</p>
  <p>平台自身对账号池的写入有限流，批量操作请合理控制频率。删除账号不可撤销，请先确认 id。</p>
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
