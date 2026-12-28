# InferHub 自动比价 / 调价机器人

[![CI](https://github.com/lisonggi/inferhub-pricer/actions/workflows/ci.yml/badge.svg)](https://github.com/lisonggi/inferhub-pricer/actions/workflows/ci.yml)
[![Release](https://github.com/lisonggi/inferhub-pricer/actions/workflows/release.yml/badge.svg)](https://github.com/lisonggi/inferhub-pricer/actions/workflows/release.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Python](https://img.shields.io/badge/python-3.10%2B-blue.svg)](pyproject.toml)

> 第三方工具，与 InferHub 官方无关。**默认演练模式（`dry_run: true`），不会动真实价格。**
>
> - 第一次装 → [`docs/quickstart.md`](docs/quickstart.md)
> - 改代码之前 → [`AGENTS.md`](AGENTS.md)（硬约定 + 实测结论 + 提交流程）

按**市场主力档**自动调整你在 InferHub 上挂单的折扣 `pctOff`：挂到哪一格由你选的
**策略组合（目标 × 策略 × 幅度）**决定，其余全是护栏。整个程序只有一个写入动作：
`PUT /publisher/upstreams/{slug}/asks/{modelId}`，body 里只有一个字段 `pctOff`。

- **Python 引擎**：纯标准库、零第三方依赖；分层 `sensing → estimate → control → safety`，依赖只能向下
- **React 控制台**：以**折扣百分比**为主视角（对手 95.1% / 我 95.2% = 我便宜 0.1pp），SSE 实时推送
- **多平台**：每个 upstream 各自的对手簿、各自的策略组合、各自的账号池；切到哪个平台就只看那一个
- **条件策略**：按对手档位（最便宜档 / 主力档 / 最贵档）的折扣条件或对手数量
  （上了多少个号，按每个模型分别算）自动切换策略组合，
  支持 **全局 / 平台 / 单个模型** 三级作用域；按列表顺序第一条命中生效，没命中用默认组合
- **备用账号池（自动补号）**：本地保存待用 token，只频繁检查**当前监控的少量账号**；
  用**百分比**判断（二选一：已用达到阈值 或 剩余降到阈值）就自动加新号，不同总积分的账号
  可按档位配不同百分比（上下限相同 = 只匹配这个总积分），没匹配到用默认阈值；
  **只加不停**（默认目标每条 upstream 1 个）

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

3. **撮合簿里的"卖家数"包含我自己，而且是每一个账号算一家**。所以算市场主力档之前必须先把
   自己扣掉（`market.minus_me`，按 `/publisher/pool` 的 `routable` 扣，并且要扣掉我上次写过的价）。
   不扣的后果很具体：主力档变成我自己的价 → 永远"已对齐"，或者一路追着自己的影子降价。
   **"我有几个账号"只出现在这一处减法里**，不参与定价、界面上只做展示。

---

## 二、价格怎么定

**优先级（用户定死）：手动 > 范围 > 策略。** 手动价在有效期内覆盖一切（连折扣范围都不夹它）；
折扣范围只夹策略算出来的落点；策略只决定"该往哪个真实档位对齐"。

**策略组合 = 基准 × 动作 × 幅度：**

| 维度 | 取值 | 含义 |
|---|---|---|
| 基准 | `high` / `ref` / `low` | 最贵档（对手价格最高、折扣最小）/ 主力档 / 最便宜档（对手价格最低、折扣最大） |
| 动作 | `raise` / `match` / `cut` | 抬价（更贵一格）/ 同价 / 压价（更便宜一格） |
| 幅度 | `pct` / `tier` | `0.1pp`（固定 0.1 个百分点）/ `相邻档`（市场相邻的真实档位；没有邻居或隔 >5pp 时退回 0.1pp） |

⚠ 方向一律按**价格**说并同时标出折扣方向：**抬价 = 更贵（折扣变小）**，**压价 = 更便宜（折扣变大）**。
压价按设置直接执行：即使市场最便宜档就在我的价上也照样压（2026-12-14 用户拍板，不再有「不领跌」拦着）。
旧说法「让价 / 最高价 / 最低价 / 挡位」已淘汰，词表见 [`docs/glossary.md`](docs/glossary.md)。

**条件策略（规则表）**：每个作用域可配多条规则，每条 = 条件（对手档位 `low/ref/high` +
判断维度 `pct` 折扣 % / `count` 该档位上了多少个号 + 比较方式 `> >= < <= = 区间` + 阈值；
数量按每个模型自己的对手簿、所选档位分别算）+ 结果（一个策略组合）。规则按列表从上到下
**第一条命中生效**，都没命中用**默认组合**；同档位重叠时界面会提示优先级。
作用域优先级 **模型 > 平台 > 全局**（某一层写了自己的规则或默认组合就不继承上级对应项）。
界面入口：状态条「条件策略」。典型用法：对手总压你 0.1pp 时，在 `max_pct_off` 范围内跟着压，
到上限就停（封顶）让对手去卖。

**手动价**：你亲手按的价，有效期内引擎不覆盖。有效期三种 —— 倒计时（如 15 分钟）/ 到某个时刻 / 永久。
换策略**不会**解锁手动价，只能到期或点「解锁」。

六道门（顺序不能改，完整状态表见 [`docs/core-logic.md`](docs/core-logic.md)）：

| # | 门 | 条件 | 结论 |
|---|---|---|---|
| 1 | 缺官方价 | 算不出折扣 | 跳过 |
| 2 | 没上架 | `ask = 0` | 跳过，**永不主动上架** |
| 3 | 整本簿砸价 | 对手簿空、且整本低于砸价线 | 不跟 |
| 4 | 没对手 | 对手簿是空的 | 设到该模型生效的最低折扣（全局/单模型 `min_pct_off` 与平台最贵价取最贵，不是固定 50）；手动价仍然优先 |
| 5 | 手动价 | 你手动定过价，且还在有效期内 | 不动（你的价最高优先） |
| 6 | 策略锚点 | 条件策略命中 / 没命中用默认组合，对齐到算出的那一格 | 改价 / 已对齐 |

> 账号有没有额度**不在这张表里**：额度是平台侧的事，与"该挂多少钱"无关。
> 抬价永远放行，护栏只拦压价。

**自我学习（`learning.py`）只记事实**：我在每个价位挂了多久、出了几单（24 小时半衰期）。
它只用于判断"卖不卖得动"，**绝不产生价格**。平台公开的"最近成交价"对不上真实挂单，不能当销量证据。

---

## 三、控制台

| 页面 | 看什么 |
|---|---|
| 我的挂单 & 决策 | 市场主力档 / 我的折扣 / 差额（便宜几 pp）/ 对手家数 / 决策 / 目标折扣 / 锚点；默认按全市场 24h 卖得最多排序，停售/未上架排最后 |
| 全市场行情 | 所有模型的最便宜档折扣、档位数、价差（不需要 key；扣我和剔恶意竞价走同一套算法） |
| 分析 | 单个模型的时间线：成交量（30 分钟滚动）+ 对手家数 + 我的价 vs 市场最便宜档 + 七种结论 |
| 参数 | 核心项默认可见，其余收在「高级」；表单由 `/api/schema` 驱动（**没有第二份 schema**） |
| 日志 | SSE 实时推送，一行一个决策；切平台只看那个平台的日志 |

接口（全部走 `/api/*`）：`status` · `snapshot` · `schema` · `config`(GET/PUT) · `verify` ·
`market` · `analysis` · `analysis/timeline` · `run` · `run-sync` · `ask` · `auto` ·
`logs` · `events`(SSE) · `health`，另有停售 / 恢复 / 账号池 / 清失效 / 条件策略
（`strategies`、`strategies/save`）等运维端点。

**账号管理与外部 API**：新增账号支持平台代理池（多个代理按账号依次轮换，整批单个代理
或每行 `key|proxy` 也可用）和「代理不可达时走 InferHub 网络」兜底；账号表显示每个号
用的代理与兜底状态，也可给选中账号轮换分配代理池。「账号管理」里的「外部程序 API」可以
复制 API 地址、复制 / 打开公开 API 文档（`/api/ext/docs`、`/api/ext/openapi.json`，
无需任何认证）、生成 / 重置 API Key、设置默认代理池与兜底开关，其他程序带 `X-API-Key`
调 `/api/ext/*` 即可添加单个/批量账号（默认代理池按持久化游标轮换）、删除单个/批量账号、
清失效账号、二次跑号后删旧加新（`replace`）、启用/停用或改名、查询当前在售账号与积分合计、
给已有账号设代理、让平台重新检查。
另一个程序可轮询 `/api/ext/pool` 的 `onsale`，不足时自动添加、清理失效账号。详见
[`docs/external-api.md`](docs/external-api.md)。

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
| `strategy_target` | `ref` | 基准：`high` 最贵档 / `ref` 主力档 / `low` 最便宜档 |
| `strategy_action` | `match` | 动作：`raise` 抬价（更贵）/ `match` 同价 / `cut` 压价（更便宜） |
| `strategy_unit` | `pct` | 幅度：`pct` 0.1pp / `tier` 相邻档 |
| `halt_streak` | `12` | 熔断阈值（连续压价次数）：0 = 不熔断 |
| `ref_min_pct_of_mine` | `33.3` | 主力档门槛：对手 ≥ 我的在售数 × 这个比例（%）；0 = 关闭占比条件；设了门槛后不受全市场 1% 零星门槛限制（至少 3 家） |
| `ref_min_units` | `0` | 主力档门槛：或者对手 ≥ 这么多家就算有分量；0 = 关闭（两条满足其一，同样至少 3 家） |
| `max_pct_off` | `98` | 最高折扣（护城河）：98 = 不低于官方价 2% |
| `min_pct_off` | `50` | 最低折扣（最贵那一端） |
| `min_price_pct_of_official` | `0.1` | 绝对底价（占官方价的百分比） |
| `suspicious_price_pct_of_official` | `0.5` | 低于官方价这个比例判为恶意砸价，不跟（0 = 关） |

### 高级（不确定就别动）

| 参数 | 默认 | 说明 |
|---|---|---|
| `realtime_repricing` | `false` | 按模型事件驱动（撮合簿 3 秒一读，变了就重算），不再等整分钟 |
| `upstream_strategy` | `{}` | 每个平台各自的默认组合，如 `{"codebuddy-cn": "ref:match:pct"}` |
| `strategy_rules` | `{}` | 条件策略：`{global, upstreams, models, model_default}`（界面「条件策略」里设置） |
| `api_key` / `base_url` | `""` / 官方地址 | 平台密钥（建议 `kind=config`）与管理 API 地址 |
| `model_max_pct_off` | `{}` | 单模型最高折扣，支持通配符：`{"cbcn/*": 99}` |
| `max_requests_per_minute` | `90` | 平台硬上限 100/分钟（与 MCP 共用）；调小只会让自己排队 |
| `verify_writes` | `true` | 写后回读校验，不一致立刻告警 |
| `recheck_minutes` | `30` | 每这么久让平台重新探测账号 / 额度 |
| `only_models` / `exclude_models` / `upstreams` | 空 | 范围白名单（支持通配符） |
| `transport` / `insecure_tls` | `auto` / `false` | urllib → 遇 TLS 问题自动回退系统 curl |
| `proxy_url` | `""` | SOCKS5 代理：`socks5://用户名:密码@host:port`（也认 `socks5h://`）；留空 = 直连 |
| `webhook_url` | `""` | 恶意砸价 / 回读不一致时推一条告警 |

> **没有"什么时候压价 / 让多少 / 同价容差 / 防抖死区"这类旋钮**，也不需要 ——
> 条件策略在界面的「条件策略」弹窗里配，不是参数面板的旋钮。
> 想换价位就换策略组合 —— 那是唯一的价格意图。历史上"卖不动就自动试一格 / 回撤 / 同步市场价"
> 这类第二个价格来源已经整层删掉（线上表现为 20 分钟一次的极限环）。

---

## 六、实时只做"挂单与决策"

| 什么 | 节拍 | 说明 |
|---|---|---|
| 撮合簿 `/catalog` | 3 秒（gzip，约十几 KB） | 只更新市场侧那几个数（最便宜档 / 档数 / 主力档） |
| 我的数据（`pool` + 我的 `asks`） | 6 秒 | 余额、收益、我的报价 |
| 账号池 `/publisher/providers` | 10 秒 | 只做展示，绝不参与定价；总共 / 在售 / 冷却 / 失效 / 耗尽 + 解冻时间 |
| 备用账号池额度（只查监控中的少量号） | 15 秒（可配 5~300） | `account_pool.json`；按百分比（已用达到 / 剩余降到二选一，可按总积分档位）补号，只加不停 |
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
│   ├── ladder.py market.py     # 撮合簿解析、扣自己、剔恶意竞价、市场主力档
│   ├── sensing.py              # 平台数据 -> ModelFacts（只读、只算事实）
│   ├── estimate.py             # 在线统计量（EWMA / Page-Hinkley），只解释行情
│   ├── control.py              # 决策链：纯函数，六道门
│   ├── strategy.py rules.py   # 默认组合 / 跨作用域解析、条件规则校验与匹配
│   ├── safety.py               # 动作屏蔽 + 熔断（只拦压价）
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

- 744 条测试全部**离线**：`tests/fake_platform.py` 提供 `FakeHub`（静态 / 可注入失败）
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
   `[[价位, 卖家数]]` 并兼容老数组，**不能去重**（最便宜档那档的家数才是"货多不多"）。
2. **`defaultDiscountPct` 实测是 100（= 白送）**：无竞品时拿它当目标价 → 送钱。现在不动。
3. **不扣自己**：市场主力档变成我自己的价 → 永远"已对齐"或一路下滑。
4. **拿最低挂单价当参照**：会被 3 个散户钉死在市场价的 43% 上。参照价必须是**市场主力档**。
5. **第二个价格来源**（试价 / 回撤 / 同步市场）：43 小时里 43% 的改价由它发出，表现为极限环。
   已整层删除。
6. **限幅后越出 0.1 网格 / 吸附越界**：统一走 `price.finalize_pct()`。
7. **每模型一次读接口** → 直接打爆限流。读接口全是批量的，互不依赖的读一律并发。
8. **改价不生效却以为成功** → 写后回读校验，不一致立刻告警并清"刚写过"的标记重试。
9. **`.bat` 存成 UTF-8（带 BOM）+ `chcp 65001`** → v2.0.0 线上事故：中文行被当成命令执行，
   `cd /d "%~dp0"` 失效，报 `ModuleNotFoundError`。现在纯 ASCII + CRLF + 无 BOM，测试钉着。
10. **发布 zip 里没有源码树** → 双击 bat 必定失败。现在 zip = 源码 + 已构建前端 + 文档 + 脚本，
    CI 会解压后跑冒烟测试。

更多实测记录见 [`AGENTS.md`](AGENTS.md) §8 与 [`docs/core-logic.md`](docs/core-logic.md) 的"踩过的坑"。

---

## 十、许可

[MIT](LICENSE)。用它对真实账号改价的风险由你自己承担 —— 关掉 `dry_run` 之前，先确认
`max_pct_off`（最高折扣）和 `min_price_pct_of_official`（绝对底价）是你真的能接受的下限。
