# 外部程序 API：用 API Key 添加 / 查询账号

## 在线文档（公开，无需认证）

- HTML 文档：`https://<你的控制台域名>/api/ext/docs`
- OpenAPI 3.1：`https://<你的控制台域名>/api/ext/openapi.json`

这两个地址**不需要网关 Basic Auth，也不需要外部 API Key**，浏览器直接打开即可；
控制台「账号管理 → 外部程序 API」里也能复制或一键打开「API 文档」地址。
文档本身不含任何凭据，真正的业务接口仍然必须带 `X-API-Key`。

## 认证与设置

控制台「账号管理」里有一个「外部程序 API」区块：

- **API 地址**：`https://<你的控制台域名>/api/ext/accounts/add`（页面上一键复制）
- **API Key**：点「生成 API Key」；重新生成后旧 Key 立刻失效
- **默认代理池**：每行一个代理（`http://user:pass@host:port`、
  `socks5://user:pass@host:port` 或平台支持的 `host:port:user:password`）；
  留空 = 外部添加时默认不用代理。多个代理会**按账号依次轮换**：下一批从上次停下的
  位置继续（游标存在 `external_api.json`，重启后仍接着轮换）
- **代理兜底**：`Use InferHub's network if a proxy can't be reached later`
  （代理不可达时改走 InferHub 自己的网络，平台会每 5 分钟重试代理）

这些设置存在服务器 `data/external_api.json`（权限 0600，不入库）。
外部接口只认 `X-API-Key`（或 `Authorization: Bearer`），不认控制台访问 token，
也不需要网关 Basic Auth（网关只对 `/api/ext/` 放行，由后端校验 API Key）。
**没有生成 Key 时所有外部接口一律 401。**

## 添加账号（单个 / 批量）

```bash
curl -X POST "https://<你的控制台域名>/api/ext/accounts/add" \
  -H "Content-Type: application/json" \
  -H "X-API-Key: <你的外部 API Key>" \
  -d '{
    "slug": "codebuddy-cn",
    "keys": "key1\nkey2",
    "labelPrefix": "batch-1"
  }'
```

请求字段：

| 字段 | 说明 |
|---|---|
| `slug`（或 `upstreamSlug`） | 平台 slug，例如 `codebuddy-cn`、`opencode-go`；必须是当前账号池里存在的平台 |
| `keys` | 字符串（换行分隔）或数组；单个账号就是只有一行 |
| `labelPrefix` | 可选，账号名前缀 |
| `proxy` | 可选；单个代理（旧入口，不能含换行）；不传 = 用控制台设置的**默认代理池**；传 `""` = 这次不用代理 |
| `proxies` | 可选；代理池（数组或多行字符串）。传了就覆盖默认代理池：这一批按账号依次轮换，从第 1 个代理开始（不推进默认游标）；传 `[]` = 这次不用代理 |
| `proxyFallback`（或 `proxy_fallback`） | 可选；不传 = 用控制台默认兜底开关 |
| `probeModel` | 可选，API-key 平台的探测模型 |
| `monthlySpendCapUsdc` | 可选，仅 bedrock 用 |

- **默认代理池轮换**：例如默认代理池是 `[A, B, C]`，第一次调用加 2 个号 →
  第 1 个用 A、第 2 个用 B；下一次调用加 1 个号 → 用 C；再下一次 → 回到 A。
  游标按实际分配出去的账号数推进（写了 `key|proxy` 的行不消耗代理池）。
- `keys` 里某一行也可以写成 `credential|proxy` 单独指定该账号的代理（该行优先，
  平台不支持行内代理的 `azure / bedrock / devin / grok-build / kiro` 除外）。
- 支持行内代理的平台会把代理池按账号轮换写成 `key|proxy` 批量下发；超过平台限制
  （一次最多 50 个不同代理、代理不同时最多 100 个账号）会自动拆批。
  不支持行内代理的平台会按代理分组、用请求级 `proxy` 分批下发。
- 平台会先测试代理；代理测试失败的账号不会加入。
- 返回平台原始结果（`created` / `failed` / `results`）以及 `proxyApplied`、
  `proxyPoolSize`、`proxyFallback`、`usedDefaultProxy`、`usedDefaultFallback`。

### 代理池示例

```bash
# 在控制台「默认代理池」里保存了 [A, B, C] 后：
curl -X POST "https://<域名>/api/ext/accounts/add" \
  -H "Content-Type: application/json" \
  -H "X-API-Key: <key>" \
  -d '{"slug":"codebuddy-cn","keys":["k1","k2"]}'
# -> k1 用 A，k2 用 B；下次调用从 C 开始

# 这一批临时用另一组代理（不改变默认游标）
curl -X POST "https://<域名>/api/ext/accounts/add" \
  -H "Content-Type: application/json" \
  -H "X-API-Key: <key>" \
  -d '{"slug":"codebuddy-cn","keys":["k3","k4"],"proxies":["http://u1:p1@127.0.0.1:8081","socks5://u2:p2@127.0.0.1:1082"]}'
```

## 查询在售账号与积分

```bash
# 只看当前在售（能接单）的账号，带各自剩余/总积分
curl "https://<域名>/api/ext/accounts?status=onsale" -H "X-API-Key: <key>"

# 账号池合计：在售 / 冷却 / 失效 / 耗尽 计数 + 各类剩余积分
curl "https://<域名>/api/ext/pool?slug=codebuddy-cn" -H "X-API-Key: <key>"

# 版本 + 账号池摘要
curl "https://<域名>/api/ext/status" -H "X-API-Key: <key>"
```

- `GET /api/ext/accounts` 支持 `slug=` 过滤、`status=onsale|cooling|drained|invalid|valid`
  过滤、`force=1` 跳过 10 秒缓存。每个账号返回 `onsale`、`remaining`、`limit`、
  `remainingPct`、`usedPct`、`windows`、`status`、`drained`、`cooling`、
  `ownProxy`、`ownProxyFallback` 等。
- 积分口径与界面一致：**所有额度窗口相加**（平台账号行只带一个窗口，不能直接用）。
- `GET /api/ext/pool` 返回 `total / onsale / cooling / invalid / drained` 和
  `remaining / limit / pct`（含 `onsale / cooling / invalid / all` 分类），
  `slug=` 时返回该平台的细分（`byCat`、`thaws`、解冻时间）。

## 其他运维接口

| 接口 | 作用 |
|---|---|
| `POST /api/ext/accounts/proxy` | 给已有账号设 / 改 / 清代理：`{id, proxyUrl, fallback}`、`{id, clear:true}`、`{id, fallback}`；批量 `{ids:[...], proxies:[...], fallback}` 会按账号轮换代理池（`proxies` 不足时循环；超过 50 个账号自动拆批）；批量不传代理池则用默认代理池并推进游标。`proxyUrls` 也可作为 `proxies` 的别名 |
| `POST /api/ext/recheck` | 让平台重新检查账号：`{slug?, target?}`（账号/额度更新后需要） |

## 安全建议

- 外部 API Key 等同于"能往你的账号池加号 / 改代理"的权限，只发给可信程序；
  泄露后在「账号管理」点「重新生成 API Key」即可立刻作废旧 Key。
- 只通过 HTTPS 访问；不要把 Key 拼在 URL 查询串里。
