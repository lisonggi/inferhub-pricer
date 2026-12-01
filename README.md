# InferHub 自动比价 / 调价机器人

[![CI](https://github.com/lisonggi/inferhub-pricer/actions/workflows/ci.yml/badge.svg)](https://github.com/lisonggi/inferhub-pricer/actions/workflows/ci.yml)
[![Release](https://github.com/lisonggi/inferhub-pricer/actions/workflows/release.yml/badge.svg)](https://github.com/lisonggi/inferhub-pricer/actions/workflows/release.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Python](https://img.shields.io/badge/python-3.10%2B-blue.svg)](pyproject.toml)

> 第三方工具，与 InferHub 官方无关。**默认演练模式（`dry_run: true`），不会动真实价格。**
>
> - 第一次装 → [`docs/quickstart.md`](docs/quickstart.md)
> - 改代码之前 → [`AGENTS.md`](AGENTS.md)（硬约定 + 实测结论 + 提交流程）

按**市场主力价**自动调整你在 InferHub 上挂单的折扣 `pctOff`：挂到哪一格由你选的**卖法档位**决定，
其余全是护栏。整个程序只有一个写入动作：`PUT /publisher/upstreams/{slug}/asks/{modelId}`，
body 里只有一个字段 `pctOff`。

- **Python 引擎**：纯标准库、零第三方依赖；分层 `sensing → estimate → control → safety`，依赖只能向下
- **React 控制台**：以**折扣百分比**为主视角（对手 95.1% / 我 95.2% = 我便宜 0.1pp），SSE 实时推送
- **多平台**：每个 upstream 各自的对手簿、各自的卖法、各自的账号池；切到哪个平台就只看那一个

---

## 30 秒上手

```bash
# 从源码（需要 Node 20+ 构建前端）
git clone https://github.com/lisonggi/inferhub-pricer.git && cd inferhub-pricer
cd web && npm ci && npm run build && cd ..
cp config.example.json config.json         # 填 api_key（kind=config）
python -m inferhub_pricer.webapp --demo --open

# 或者 pip（wheel 里已带构建好的前端）
pip install inferhub-pricer && inferhub-pricer-web --open
```

Windows 用户可以直接下 [Releases](https://github.com/lisonggi/inferhub-pricer/releases) 里的
`inferhub-pricer-<版本>.zip`，解压后双击 `run-web-demo.bat` —— 只要本机有 Python 3.10+。

---

## 一、三条钉死的事实

1. **唯一的价格旋钮是 `pctOff`**：相对官方价的折扣百分比，`0.1` 步进，范围 `50.0 ~ 99.9`
   （平台规则：挂单价不得高于官方价的 50%），**同时作用于 input 和 output**。

   ```
   挂单价 = 官方价 × (1 − pctOff / 100)          # pctOff 越大 = 卖得越便宜
   ```

2. **平台的真实节拍**（实测，会变）：管理 API **100 次/分钟/账号**（与 MCP 共用一个桶，
   本项目默认 90 留余量）；平台抽成 20%；公开撮合簿 **40~60 秒**才刷新一次；
   **没有批量改价接口**、**没有推送**（`/market/stream` 比 REST 还旧 12~30 秒）。

3. **撮合簿里的"卖家数"包含我自己，而且是每一个账号算一家**。所以算市场主力价之前必须先把
   自己扣掉（`market.minus_me`，按 `/publisher/pool` 的 `routable` 扣，并且要扣掉我上次写过的价）。
   不扣的后果很具体：主力价变成我自己的价 → 永远"已对齐"，或者一路追着自己的影子降价。
   **"我有几个账号"只出现在这一处减法里**，不参与定价、界面上只做展示。

---

## 二、价格怎么定

**价格只有一个来源：卖法档位。** 档位决定挂价落在市场主力价的哪一格（例：主力价 94.3%）：

| 档位 | 落点 | 想干什么 |
|---|---|---|
| 惜售 `shy` | 主力价 − 0.3pp（= 94.0%） | 宁可不出单，也不贱卖 |
| 稳价 `steady` | 主力价（= 94.3%，默认） | 一定能卖，但不抢量 |
| 抢单 `fast` | 主力价 + 0.1pp（= 94.4%） | 优先接单 |
| 压价 `push` | 主力价 + 0.3pp（= 94.6%） | 明显低于主力，抢量 |
| 清仓 `clear` | 全场最低价 + 0.1pp | 永远最便宜，卖光为止 |

**三个"更便宜"的档位只在市场已经比我先动了时才落到那一格**：如果市场最低价（已扣掉我）
就在我这个价上，任何档位都不会再往下让（`hold_leading`，界面上的「不领跌」）。
让价只在"对手先动"时发生 —— 体量不对称时带头降价是不对称亏损。

六道门（顺序不能改，完整状态表见 [`docs/core-logic.md`](docs/core-logic.md)）：

| # | 门 | 条件 | 结论 |
|---|---|---|---|
| 1 | 缺官方价 | 算不出折扣 | 跳过 |
| 2 | 没上架 | `ask = 0` | 跳过，**永不主动上架** |
| 3 | 整本簿砸价 | 对手簿空、且整本低于砸价线 | 不跟 |
| 4 | 没对手 | 对手簿是空的 | 不动 |
| 5 | 手动锁 | 你 15 分钟内手动定过价 | 不动（你的价优先） |
| 6 | 档位锚点 | 对齐到「主力价 ± 档位偏移」 | 改价 / 已对齐 / 不领跌 |

> 账号有没有额度**不在这张表里**：额度是平台侧的事，与"该挂多少钱"无关。
> 抬价永远放行，护栏只拦让价。

**也可以让大模型来定锚点**（`ai_enabled`）：它按你写的一句话目标（如
「尽可能最大化收益的同时保证销量」）给每个模型一个目标折扣 —— 只替换第 6 道门里的
"锚点"，前 5 道门和所有护栏照旧。它超时 / 报错 / 给不出合法数时**自动回落档位**，
不会停卖。它看到的是一整列真实价位（谁在我下面、几家）、我这一档挂了几个号、
**每 100 个号 30 分钟成交几笔**、我挂了多少秒、我卖了多少，以及
**我自己在每个价位的小时成交**（`learning.py`：挂了几小时、出了几单，24 小时半衰期，
★ = 我卖出过的最好一档）。"卖得动"按**市场销量的第一梯队**判断：当前速率掉到
★ 的一半以下、又有人比我便宜，就说明我不在第一梯队，跟到最便宜的那一档。
决策台上可以按行「立即决策」或「全部立即决策」，不等定时刷新。
每一行的原因都会写明**是谁定的**：`AI 目标 81.4% 已经挂上了…` / `「稳价」档已对齐…`，
被护栏挡住时也直说（`AI 想降到 79.4%，但市场最低价就在我这个价上：不领跌`）。

---

## 三、控制台

| 页面 | 看什么 |
|---|---|
| 我的挂单 & 决策 | 市场主力价 / 我的折扣 / 差额（便宜几 pp）/ 对手家数 / 决策 / 目标折扣 / 锚点 |
| 全市场行情 | 所有模型的最低价折扣、档位数、价差（不需要 key；扣我和剔恶意竞价走同一套算法） |
| 分析 | 单个模型的时间线：成交量（30 分钟滚动）+ 对手家数 + 我的价 vs 市场最低价 + 七种结论 |
| 参数 | 核心 7 项默认可见，其余收在「高级」；表单由 `/api/schema` 驱动（**没有第二份 schema**） |
| 日志 | SSE 实时推送，一行一个决策；切平台只看那个平台的日志 |

接口（全部走 `/api/*`）：`status` · `snapshot` · `schema` · `config`(GET/PUT) · `verify` ·
`market` · `analysis` · `analysis/timeline` · `run` · `run-sync` · `ask` · `auto` ·
`logs` · `events`(SSE) · `health`，另有停售 / 恢复 / 账号池 / 清失效等运维端点。

实时性没有轮询风暴：SSE 除了推日志还推状态版本号 `rev`，任务开始结束、参数保存、改价下发
都会立刻推到前端（实测 3~30ms），前端收到再拉一次 `status` + `snapshot`。

---

## 四、安装与运行

### 命令行

```bash
python -m inferhub_pricer.cli --selftest        # 离线自检决策链，不联网
python -m inferhub_pricer.cli --once --dump     # 看一轮：阶梯 + 决策 + 目标折扣
python -m inferhub_pricer.cli --once --live     # 真的下发（或在 config 里 dry_run=false）
python -m inferhub_pricer.cli                   # 常驻：按 interval_seconds 跑
```

### Web 控制台

```bash
python -m inferhub_pricer.webapp                # http://127.0.0.1:8787
python -m inferhub_pricer.webapp --open         # 顺便打开浏览器
python -m inferhub_pricer.webapp --demo         # 假市场（不碰真实账号）
python -m inferhub_pricer.webapp --host 0.0.0.0 # 监听非本机地址 -> 强制生成访问 token
```

前端（改界面时才需要）：

```bash
cd web
npm ci
npm run build      # 产物 web/dist，由控制台后端直接托管
npm run dev        # 开发模式（端口 5273，已把 /api 代理到 8787）
```

### Docker

```bash
docker build -t inferhub-pricer .
docker run -d --name ih-pricer -p 8787:8787 -v "$PWD/data:/data" inferhub-pricer
```

配置 / 状态 / 日志都在 `/data` 卷里；首次启动会把 `/data/config.example.json` 复制成
`config.json`。镜像默认非 root（uid 10001）；对公网暴露时请加 `--token` 并套 HTTPS 反代。

---

## 五、配置

参数的唯一真源是 [`inferhub_pricer/params.py`](inferhub_pricer/params.py) 的 `SPECS`
（核默认值 / 校验 / 前端表单 / 文档全从这一张表来）。模板见 `config.example.json`。

### 核心（默认面板，只有这些跟钱有关）

| 参数 | 默认 | 说明 |
|---|---|---|
| `dry_run` | `true` | 演练模式：只算不下发 |
| `auto_run` | `false` | 自动按间隔跑 |
| `interval_seconds` | `300` | 整轮间隔（最小 60） |
| `strategy` | `steady` | 卖法档位：`shy` / `steady` / `fast` / `push` / `clear` |
| `max_pct_off` | `98` | 最高折扣（护城河）：98 = 不低于官方价 2% |
| `min_price_pct_of_official` | `0.1` | 绝对底价（占官方价的百分比） |
| `suspicious_price_pct_of_official` | `0.5` | 低于官方价这个比例判为恶意砸价，不跟（0 = 关） |
| `ai_enabled` | `false` | **AI 决策**：由大模型按下面那句话给每个模型定目标折扣；它失效就回落卖法档位 |
| `ai_prompt` | `尽可能最大化收益的同时保证销量` | 写给大模型的一句话目标 |

### 高级（不确定就别动）

| 参数 | 默认 | 说明 |
|---|---|---|
| `realtime_repricing` | `false` | 按模型事件驱动（撮合簿 3 秒一读，变了就重算），不再等整分钟 |
| `upstream_strategy` | `{}` | 每个平台各自的卖法，如 `{"codebuddy-cn": "steady", "opencode-go": "fast"}` |
| `api_key` / `base_url` | `""` / 官方地址 | 平台密钥（建议 `kind=config`）与管理 API 地址 |
| `model_max_pct_off` | `{}` | 单模型最高折扣，支持通配符：`{"cbcn/*": 99}` |
| `cooldown_seconds_per_model` | `180` | 同一模型两次改价的最小间隔（**`0` = 不冷却**，平台本身没有这个冷却） |
| `max_requests_per_minute` | `90` | 平台硬上限 100/分钟（与 MCP 共用）；调小只会让自己排队 |
| `verify_writes` | `true` | 写后回读校验，不一致立刻告警 |
| `recheck_minutes` | `30` | 每这么久让平台重新探测账号 / 额度 |
| `only_models` / `exclude_models` / `upstreams` | 空 | 范围白名单（支持通配符） |
| `transport` / `insecure_tls` | `auto` / `false` | urllib → 遇 TLS 问题自动回退系统 curl |
| `webhook_url` | `""` | 恶意砸价 / 回读不一致时推一条告警 |
| `ai_model` / `ai_base_url` / `ai_api_key` | `deepseek-chat` / DeepSeek 官方 / `""` | AI 决策用的模型；任意 OpenAI 兼容接口都行，控制台有「测一下」 |
| `ai_thinking` | `default` | 思考等级：`off`（发 `thinking.type=disabled`，最快最省）/ `low` / `medium` / `high`；接口不认就自动去掉重试 |

> **没有"什么时候让价 / 让多少 / 同价容差 / 防抖死区"这类旋钮**，也不需要。
> 想换价位就换档位 —— 那是唯一的价格意图。历史上"卖不动就自动试一格 / 回撤 / 同步市场价"
> 这类第二个价格来源已经整层删掉（线上表现为 20 分钟一次的极限环）。

---

## 六、实时只做"挂单与决策"

| 什么 | 节拍 | 说明 |
|---|---|---|
| 撮合簿 `/catalog` | 3 秒（gzip，约十几 KB） | 只更新市场侧那几个数（最低价 / 档数 / 主力价） |
| 我的数据（`pool` + 我的 `asks`） | 6 秒 | 余额、收益、我的报价 |
| 账号池 `/publisher/providers` | 30 秒 | 只做展示，绝不参与定价 |
| 跑一轮（目标价 / 原因 / 动作） | 只听 `interval_seconds` | 或 `realtime_repricing` 下的按模型事件 |
| 全市场 / 分析页 | 进页面或点刷新 | 不在后台轮询（平台自己也有 2 分钟缓存） |

请求预算是**与模型数无关**的：一轮固定是 `/market` + `/catalog` + `/publisher/pool` +
`/asks`（每个 upstream 一次）+ 每个要改的模型一次写。**算出来的决策一律当轮下发**，
没有"这一轮最多改 N 个"的闸门（平台限流由 `RateLimiter.wait()` 自己阻塞等待）。
实测：一轮演练 ~0.9 秒，24 个模型全量改价 ~1 秒。

---

## 七、项目结构

```
.
├── inferhub_pricer/            # 引擎 + 控制台后端 + CLI（纯标准库，零第三方依赖）
│   ├── params.py               # 参数唯一真源（默认值 / 校验 / 前端 schema）
│   ├── price.py  bounds.py     # pctOff ↔ 价格、0.1 网格、价格护栏
│   ├── ladder.py market.py     # 撮合簿解析、扣自己、剔恶意竞价、市场主力价
│   ├── sensing.py              # 平台数据 -> ModelFacts（只读、只算事实）
│   ├── estimate.py             # 在线统计量（EWMA / Page-Hinkley），只解释行情
│   ├── control.py              # 决策链：纯函数，六道门
│   ├── safety.py               # 动作屏蔽 + 熔断（只拦让价）
│   ├── pause.py  store.py      # 停售 / 跨轮记忆（含过期清理）
│   ├── feed.py writer.py       # 读（三条节拍不同）/ 写（并发下发 + 回读）
│   ├── pricing.py session.py   # 单模型决策 / 实时调度（整轮与实时共用同一份决策）
│   ├── engine.py               # 一轮的门面：采集 -> 决策 -> 下发 -> 回读
│   ├── analysis.py timeline.py # 分析面板口径 / 时间线（只读日志）
│   ├── rowview.py              # 行字段契约（前端 types.ts 由测试对账）
│   ├── api.py transport.py     # 平台端点 / keep-alive + 限速 + curl 回退
│   ├── webapp.py cli.py demo.py log.py fsutil.py pool.py
│   └── __about__.py            # 版本号（单一真源）
├── web/                        # React 前端（Vite + TS + Tailwind）
├── tests/                      # 离线单元 / 契约 / 闭环仿真（fake_platform.py）
├── docs/                       # 使用文档（索引：docs/README.md）
│   ├── core-logic.md           # 决策链 + 状态机的唯一权威
│   ├── adr/                    # 架构决策记录
│   └── reference/              # 第三方原文（平台 API 规范）
├── scripts/check.py            # 本地一条命令跑完全部检查（= CI 那三步）
├── deploy/                     # 线上部署文件备份（见 deploy/README.md）
├── .github/workflows/          # CI / Release
├── config.example.json         # 配置模板（真实 config.json 不进仓库）
├── Dockerfile  hatch_build.py  # 镜像 / 打包钩子（把 web/dist 塞进 wheel）
└── run*.bat                    # Windows 双击启动（纯 ASCII + CRLF，见 tests/test_bats.py）
```

---

## 八、开发与测试

```bash
python scripts/check.py          # 语法检查 + 全部单元测试 + 决策自检
python scripts/check.py --web    # 再加上前端构建
```

- 680 条测试全部**离线**：`tests/fake_platform.py` 提供 `FakeHub`（静态 / 可注入失败）
  与 `SimPlatform`（会响应改价，用于闭环收敛仿真）。
- 契约类测试：`test_rowview.py`（字段表 ↔ `types.ts` ↔ golden）、`test_terms.py`
  （一个词一个意思）、`test_reason_kind.py`（原因码必须分类）、`test_secrets.py`
  （凭据 / 公网 IP / 邮箱不许入库）、`test_layout.py`（结构 / 打包清单 / 示例配置不许漂移）。
- CI（`.github/workflows/ci.yml`）：Python 3.10–3.13 跑测试与自检、前端 `tsc + vite`、
  打包校验。发布（`release.yml`）：打 `v*` tag → wheel / sdist / 「解压即用」zip /
  `ghcr.io` 镜像 + Release。

改动前请先读 [`CONTRIBUTING.md`](CONTRIBUTING.md)（流程）与
[`AGENTS.md`](AGENTS.md)（硬约定：平台字段哪些是骗人的、为什么不能加第二个价格来源）。

---

## 九、踩过的坑（都修掉了，别再踩回去）

1. **`pricePointsIn` 字段改名**：老代码读不存在的 `asksIn` → 供给永远 1 家。现在读
   `[[价位, 卖家数]]` 并兼容老数组，**不能去重**（最低价那档的家数才是"货多不多"）。
2. **`defaultDiscountPct` 实测是 100（= 白送）**：无竞品时拿它当目标价 → 送钱。现在不动。
3. **不扣自己**：市场主力价变成我自己的价 → 永远"已对齐"或一路下滑。
4. **拿最低挂单价当参照**：会被 3 个散户钉死在市场价的 43% 上。参照价必须是**市场主力价**。
5. **第二个价格来源**（试价 / 回撤 / 同步市场）：43 小时里 43% 的改价由它发出，表现为极限环。
   已整层删除。
6. **限幅后越出 0.1 网格 / 吸附越界**：统一走 `price.finalize_pct()`。
7. **每模型一次读接口** → 直接打爆限流。读接口全是批量的，互不依赖的读一律并发。
8. **改价不生效却以为成功** → 写后回读校验，不一致立刻告警并清冷却重试。
9. **`.bat` 存成 UTF-8（带 BOM）+ `chcp 65001`** → v2.0.0 线上事故：中文行被当成命令执行，
   `cd /d "%~dp0"` 失效，报 `ModuleNotFoundError`。现在纯 ASCII + CRLF + 无 BOM，测试钉着。
10. **发布 zip 里没有源码树** → 双击 bat 必定失败。现在 zip = 源码 + 已构建前端 + 文档 + 脚本，
    CI 会解压后跑冒烟测试。

更多实测记录见 [`AGENTS.md`](AGENTS.md) §8 与 [`docs/core-logic.md`](docs/core-logic.md) 的"踩过的坑"。

---

## 十、许可

[MIT](LICENSE)。用它对真实账号改价的风险由你自己承担 —— 关掉 `dry_run` 之前，先确认
`max_pct_off`（最高折扣）和 `min_price_pct_of_official`（绝对底价）是你真的能接受的下限。
