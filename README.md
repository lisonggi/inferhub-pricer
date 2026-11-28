# InferHub 自动比价 / 调价机器人 v4.7（Web 控制台 + CLI）

[![CI](https://github.com/lisonggi/inferhub-pricer/actions/workflows/ci.yml/badge.svg)](https://github.com/lisonggi/inferhub-pricer/actions/workflows/ci.yml)
[![Release](https://github.com/lisonggi/inferhub-pricer/actions/workflows/release.yml/badge.svg)](https://github.com/lisonggi/inferhub-pricer/actions/workflows/release.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Python](https://img.shields.io/badge/python-3.10%2B-blue.svg)](pyproject.toml)

> 本项目与 InferHub 官方无关，是第三方工具。请自行评估调价风险，**先用 DRY-RUN 演练**。
>
> **改这个仓库之前先读 [`AGENTS.md`](AGENTS.md)**：里面是硬约定（平台字段哪些是骗人的、
> 为什么要从撮合簿里剔除自己、提交流程、测试要求）。

根据**市场主力价**自动调整你在 InferHub 上挂单的 `pctOff`：挂价落在哪一格由你选的**卖法档位**决定，
其余全是护栏 —— 把"抢单"和"利润"这两件事同时做到最好。

- 后端：纯 Python 标准库（`inferhub_pricer/` 分层包 + `server.py` 控制台），零第三方依赖
- 前端：Vite + React + TS + Tailwind（`web/`），**白天 / 黑夜 / 跟随系统**三档主题
- 界面以**折扣百分比**为主视角：对手 95.1% / 我 95.2% → 我便宜 0.1pp，一眼看懂

---

## 一、先记住三件事（平台机制）

1. **唯一报价旋钮是 `pctOff`**：相对官方价的折扣百分比，`0.1` 步进，范围 `50.0 ~ 99.9`，
   **同时作用于 input 和 output**（永远等比例）。

   ```
   挂单价 = 官方价 × (1 − pctOff/100)        # pctOff 越大 = 卖得越便宜
   ```

2. **平台规则**（实测）：`ask ≤ 官方价 × 50%`（所以 pctOff ≥ 50）、平台抽成 20%、
   管理 API 限流 **30 次/分钟/账号**（与 MCP 共享一个桶，本项目默认按 25 跑）。

3. **"数量"口径 = 撮合簿里的卖家数**：目录卡里的 `pricePointsIn = [[价位, 卖家数], ...]`。
   平台把**我的每一个账号**也算一家，所以算市场主力价之前先要把自己扣掉
   （按"在架账号数"扣，还要覆盖上一次写入的价，见 `AGENTS.md` §2.1）。
   实测：`routable = 44` 时，我这个价位的家数正好是 44 —— 两个数是同一个东西。
   **"我有几个账号"不决定挂多少钱**：它只出现在这一处减法里，界面不显示、参数里没有。

---

## 二、决策规则

**价格只有一个来源：卖法档位。** 档位决定挂价落在市场主力价的哪一格：

| 档位 | 落点 | 想干什么 |
|---|---|---|
| 惜售 `shy` | 主力价 − 0.3pp（更贵） | 宁可不出单，也不贱卖 |
| 稳价 `steady` | 主力价（并列） | 一定能卖，但不抢量（默认） |
| 抢单 `fast` | 主力价 + 0.1pp | 优先接单 |
| 压价 `push` | 主力价 + 0.3pp | 明显低于主力，抢量 |
| 清仓 `clear` | 全场最低价 + 0.1pp | 永远最便宜，卖光为止 |

> **三个"更便宜"的档位（抢单 / 压价 / 清仓）只在市场已经比我先动了时才落到那一格。**
> 如果市场最低价就在我这个价上（= 我已经是最便宜的），任何档位都不会再往下让 ——
> 那是「不领跌」。档位决定"跟到多深"，不决定"要不要带头降"。

护栏（六道门，顺序不能改；完整状态表见 `docs/core-logic.md`）：

| # | 门 | 条件 | 结论 | 原因码 |
|---|---|---|---|---|
| 1 | 缺官方价 | 算不出折扣 | 跳过 | `skip_no_official_price` |
| 2 | 没上架 | `ask = 0` | 跳过，**永不主动上架** | `skip_not_listed` |
| 3 | 整本簿砸价 | 对手簿空、且整本低于砸价线 | 不跟 | `hold_suspicious_floor` |
| 4 | 没对手 | 对手簿空了 | 不动 | `hold_no_competition` |
| 5 | 手动锁 | 你 15 分钟内手动定过价 | 不动（你的价优先） | `hold_manual` |
| 6 | 档位锚点 | — | 对齐 / 已对齐 / **不领跌** | `undercut` / `match` / `raise_market` / `hold_at_target` / `hold_leading` |

> 账号有没有额度**不在这张表里**：额度是平台侧的事，与"该挂多少钱"无关。

- **不领跌**：市场最低价（已扣掉我）就在我这个价上或更贵 → 这一轮不再往下让。
  让价只在"市场已经比我先动了"时发生。边际成本≈0、体量不对称，
  跟着小体量对手降价是不对称亏损。
- **抬价永远放行**（熔断 / 额度 / 不领跌都只拦让价）。
- **参照价是市场主力价**，不是最低挂单价：几个散户的最低价不该把定价钉死。

---

## 三、架构（依赖只能向下）

```
inferhub_pricer/params.py      参数唯一真源：一张 SPECS 表 -> 默认值 / 校验 / 前端表单 schema
inferhub_pricer/price.py       价格 <-> pctOff 换算、0.1pp 网格取整
inferhub_pricer/bounds.py      价格护栏唯一真源：可行区间 + clamp/fits/explain
inferhub_pricer/ladder.py      把挂单数据整理成 [(价位, 卖家数)] 并剔除我自己
inferhub_pricer/market.py      市场视图：同价容差 / 零星档剔除 / 市场主力价 / 砸价判定
inferhub_pricer/sensing.py     感知层：平台行 -> ModelFacts（只读、只算事实）
inferhub_pricer/estimate.py    估计层：成交速率 / 变化点（只解释行情）
inferhub_pricer/control.py     控制层：纯函数，六道门 -> 改到哪 / 不动 + 为什么
inferhub_pricer/safety.py      安全层：动作屏蔽 + 熔断（只拦让价）
inferhub_pricer/pause.py       停售：记录 + 恢复判定（「回升一格就恢复」只此一份）
inferhub_pricer/store.py       跨轮记忆的类型化记录 + 过期清理
inferhub_pricer/transport.py   HTTP（urllib -> 自动回退系统 curl）、限速
inferhub_pricer/api.py         平台端点（管理 API + 公开目录 /v1/models）
inferhub_pricer/engine.py      一轮完整流程：采集 -> 决策 -> 下发 -> 回读校验
inferhub_pricer/log.py         结构化日志（文件轮转 + 内存接收器，供 SSE）
inferhub_pricer/fsutil.py      JSON 原子读写
inferhub_pricer/demo.py        内置假市场（--demo）
inferhub_pricer/webapp.py      Web 控制台后端（REST + SSE + 异步任务）
inferhub_pricer/cli.py         命令行入口
server.py                      兼容壳（等价于 python -m inferhub_pricer.webapp）
web/                           React 前端（主题 / 折扣优先的表格 / schema 驱动的参数面板）
```

设计约束：

- 参数只在 `inferhub_pricer/params.py` 定义一次，前端表单由 `/api/schema` 动态生成（**没有第二份 schema**）。
- `control.decide()` 是纯函数：不联网、不看时间，无 IO，便于自检、回测与闭环仿真。
- 引擎只对"我确实有账号"的 upstream 发请求（`/publisher/pool` 探测），否则会打爆限流桶。

---

## 四、Web 控制台

```bash
python -m inferhub_pricer.webapp                 # http://127.0.0.1:8787
python -m inferhub_pricer.webapp --open          # 顺便打开浏览器
python -m inferhub_pricer.webapp --demo          # 假市场数据（不碰真实账号，先熟悉界面）
python -m inferhub_pricer.webapp --host 0.0.0.0  # 监听非本机地址 -> 自动生成访问 token
```

界面：

- **我的挂单 & 决策**：市场主力价 / 我的折扣 / **差额（便宜几 pp）** / **最低档对手数 + 对手总数** / 次低 / 决策 / 目标折扣 / 锚点
- **全市场行情**：所有模型的最低价折扣、对手家数、价差、最近成交（不需要 key；扣我和剔恶意竞价走同一套算法）
- **分析**：按模型看**时间线**（来自决策日志）—— 成交量（30 分钟滚动）+ 对手家数、我的挂单价 vs 市场最低价，
  配「窗口内成交 / 收入 / 单价」；结论分七种（有成交 / 需求差 / 价贵了 / 几乎持平 / 无在售 / 停售中 / 无数据）。
  平台不提供别人的成交量，所以没有「市场销量」这条线（见 `inferhub_pricer/timeline.py` 与 `analysis.py` 顶部口径）
- **参数**：核心 7 项（演练 / 自动跑 / 间隔 / 卖法 / 最高折扣 / 绝对底价 / 砸价线），其余收在「高级」；由 `/api/schema` 驱动
- **运行日志**：SSE 实时推送，一行一个决策
- 右上角切换 **白天 / 黑夜 / 跟随系统**；首屏有内联脚本防闪白

**界面实时性**：状态不用轮询 —— SSE 除了推日志，还推状态版本号 `rev`；任务开始/结束、
参数保存、改价下发、新快照就绪都会立刻推到前端（实测 3~30ms），前端收到就重新拉
`/api/status` + `/api/snapshot`。顶栏倒计时用 `nextRunAt` 本地每秒走秒；另有 30s 兜底轮询
和「窗口重新聚焦时刷新」，防漏事件。

接口：`/api/status`、`/api/job`、`/api/schema`、`/api/config`(GET/PUT)、`/api/verify`、
`/api/market?force=1`、`/api/snapshot`、`/api/analysis?window=24h`、`/api/analysis/timeline?hours=6`、
`/api/run`、`/api/run-sync`、`/api/ask`、`/api/auto`、
`/api/logs?since=`、`/api/events`(SSE)、`/api/health`

---

## 五、安装 & 跑起来

```bash
# 1) 配置
copy config.example.json config.json      # 填入 api_key（kind=config）

# 2) 只读演练（强烈建议先跑）
python -m inferhub_pricer.cli --selftest               # 离线自检决策逻辑，不联网
python -m inferhub_pricer.cli --once --dump            # 看一轮：阶梯 + 决策 + 目标折扣

# 3) 真改价（把 config 里的 dry_run 改成 false，或显式加 --live）
python -m inferhub_pricer.cli --once --live

# 4) 常驻（按 interval_seconds 轮询）
python -m inferhub_pricer.cli
```

前端：

```bash
cd web
npm install
npm run build      # 产物在 web/dist，由控制台后端托管
npm run dev        # 开发模式（端口 5273，已代理 /api 到 8787）
```

Windows 双击版：`run-web.bat`（控制台）、`run-web-demo.bat`（假数据）、`run.bat`（命令行一轮）。

> 从 [Releases](https://github.com/lisonggi/inferhub-pricer/releases) 下载 `inferhub-pricer-<版本>.zip`
> 就是**解压即用**的完整包（源码 + 已构建前端 + 示例配置 + 启动脚本），只需本机有 Python 3.10+。
> 解压后先双击 `run-web-demo.bat` 熟悉界面，详见包内 `QUICKSTART.txt`。

也可以用 pip 装成一个命令：

```bash
pip install .
inferhub-pricer --selftest          # 命令行
inferhub-pricer-web --open          # Web 控制台
```

自建发布物：

```bash
cd web && npm ci && npm run build && cd ..   # 先构建前端
python -m build --sdist                      # 源码包
python -m build --wheel                      # wheel（构建钩子会把 web/dist 打进包里）
```

> 别用 `python -m build` 一把梭：它会先做 sdist、再从 sdist 重建 wheel，
> 此时源码目录里的 `web/dist` 已不在，wheel 就会**丢掉前端界面**。

### Docker

```bash
docker build -t inferhub-pricer .
docker run -d --name ih-pricer -p 8787:8787 \
  -v "$PWD/data:/data" \
  -e INFERHUB_API_KEY=sk-airo-xxxx \
  inferhub-pricer
```

- 配置/状态/日志都在 `/data`（卷），`/data/config.example.json` 首次启动会自动复制成 `config.json`。
- 镜像默认非 root（uid 10001）；对公网暴露请自行加 `--token` 并套 HTTPS 反代。
- 打 tag 会自动发布到 `ghcr.io/lisonggi/inferhub-pricer`。

---

## 六、参数（核心 7 项，其余都收在「高级」里）

### 核心（默认面板）
| 参数 | 默认 | 说明 |
|---|---|---|
| `dry_run` | `true` | 演练模式：只算不下发 |
| `auto_run` | `false` | 自动按轮询间隔跑 |
| `interval_seconds` | `300` | 轮询间隔（≥60） |
| **`strategy`** | `steady` | **卖法档位**：`shy` 惜售 / `steady` 稳价 / `fast` 抢单 / `push` 压价 / `clear` 清仓 |
| `max_pct_off` | `98` | **最高折扣（护城河）**：98 = 不低于官方价 2% |
| `min_price_pct_of_official` | `0.1` | 绝对底价：不低于官方价的 0.1% |
| `suspicious_price_pct_of_official` | `0.5` | 低于官方价这个比例 → 判恶意砸价，不跟（0=关） |

卖法档位怎么读（市场主力价 94.3% 时）：

| 档位 | 我的折扣 | 含义 |
|---|---|---|
| 惜售 | 94.0% | 比主力贵 0.3pp，宁可不出单 |
| 稳价 | 94.3% | 与主力并列，一定能卖 |
| 抢单 | 94.4% | 比主力便宜一格 |
| 压价 | 94.6% | 比主力便宜三格 |
| 清仓 | 全场最低 + 0.1pp | 永远最便宜，卖光为止 |

> **没有"什么时候让价 / 让多少"这类旋钮了。** 便宜多少只由档位说话（想快就选抢单/压价/清仓，
> 想守就选稳价/惜售），这样才不会每轮被"卖不动就自动试一格"推着往下滑。
> 旧版本（≤4.6.1）的 `rival_over_pct` / `undercut_pct` / `manage_unlisted` / `dump_outlier_ratio` /
> `tie_band_pct` / `deadband_pct` / `max_step_pp` / `min_price_abs` 等键**已经删除**，
> 启动时会被自动忽略（日志会列出来）。
>
> 关于"我到底有几个号在卖"：**系统不再去测它**。算市场主力价时按
> `min(这一档家数, 能接单账号数)` 把自己剔掉，多剔只会导致抬价（不亏钱），
> 少剔会把自己当成市场（永远不动或一路下滑）。细节见 `AGENTS.md` §2.1。

### 高级（不确定就别动）
| 参数 | 默认 | 说明 |
|---|---|---|
| `api_key` | `""` | 平台密钥（建议 kind=config） |
| `base_url` | `https://inferhub.dev/api` | 管理 API 地址 |
| `model_max_pct_off` | `{}` | 单模型最高折扣，如 `{"cbcn/glm-5.3": 99.9}`（支持通配符） |
| `cooldown_seconds_per_model` | `180` | 同一模型两次改价的最小间隔 |
| `max_requests_per_minute` | `25` | 平台硬上限 30（与 MCP 共享） |
| `verify_writes` | `true` | 改价后回读校验 |
| `recheck_minutes` | `30` | 每这么久让平台重新探测一次账号/额度 |
| `transport` / `insecure_tls` | `auto` / `false` | 网络传输与证书校验 |
| `only_models` / `exclude_models` / `upstreams` | 空 | 范围白名单 |
| `webhook_url` | `""` | 疑似砸价时推送告警 |

---

## 七、请求预算（避免限流）

管理 API 限流 **30 次/分钟**（与 MCP 共享一个桶，本工具默认按 25 跑）。平台**没有**批量改价接口，
只有 `PUT /publisher/upstreams/{slug}/asks/{modelId}` 单个模型，所以这样安排：

| 阶段 | 请求 | 说明 |
|---|---|---|
| 采集 | `/market` 1 + `/catalog` 1 + `/publisher/pool` 1 + `upstreams/{slug}/asks` 1/upstream | **与模型数无关**：19 个模型也是 4 次；`/catalog` 一次就带回所有模型的 `pricePointsIn` |
| 写入 | 每个要改的模型 1 次 | 平台没得选 |
| 回读 | 每个写过的 upstream 1 次 | 一次校验该 upstream 的全部模型 |

**本轮要改几个价完全由决策决定，没有"这一轮最多改 N 个"的闸门。** 平台限流由
`RateLimiter.wait()` 自己阻塞等到有额度再发 —— 算好的决策一律当轮下发，绝不顺延
（曾经加过一层"按剩余额度砍改价数量"，结果是决策明明算对了却晚 5 分钟才落地，
界面上还冒出"本轮预算满 · 顺延"，纯属自找麻烦，已彻底删除）。
日志会写清楚：`API 调用 12 次（读 5 + 写 7）`。

界面侧：一轮在跑时，每处理完一个模型就推一次快照（0.4s 节流），
`我的出价` 在下发成功的一瞬间就变成新价，并显示「已下发（97.7% → 97.1%）」。

---

## 八、踩过的坑（都在代码里修掉了）

1. **`pricePointsIn` 字段改名**：老代码读 `asksIn`（不存在）→ 供给全是假的（永远 1 家）。
   现在读 `[[价位, 卖家数]]` 并兼容老数组。
2. **无竞品时按平台默认折扣降价**：`defaultDiscountPct` 实测是 `100`（= 白送）。现在默认**不动**。
3. **0.1pp 与同价带单位不一致** → 96.0 ↔ 96.1 无限抖动。现在容差换算到格点（`≥1.5 格`）。
4. **涨价落在最低价上** → 下一轮判成"并列"又让价。现在涨价目标必须落在同价带之外。
5. **限幅后吸附越界 / 越出 0.1 网格** → `price.finalize_pct()` 统一处理。
6. **把 30+ 个 upstream 各请求一次** → 打爆 30 次/分钟限流。现在只碰自己有账号的。
7. **`/api/market`、`/v1/models` 慢（6~25s）且有 TLS 握手失败** → 后台刷新 + stale-while-revalidate
   + urllib→curl 自动回退；一轮跑不完也不会让前端请求超时（异步 job + 轮询）。
8. **改价不生效却以为成功** → 回读校验，不一致就告警。
9. **Windows 启动脚本乱码 + `ModuleNotFoundError`**（v2.0.0 事故）：`.bat` 存成 UTF-8 还带 BOM，
   又在中文行之前 `chcp 65001` → cmd 的文件指针按旧代码页错位，后面的中文行被当成命令执行，
   `cd /d "%~dp0"` 也失效，于是找不到包。现在 bat **纯 ASCII + CRLF + 无 BOM + 不切代码页**，
   中文提示交给 Python 打印，`tests/test_bats.py` 盯着这条不变量。
10. **发布 zip 里没有源码树** → 双击 bat 必定失败。现在 zip = 源码 + 已构建前端 + 配置模板 +
    启动脚本，CI 会解压后跑冒烟测试。

---

## 九、测试

```bash
python -m unittest discover -s tests -t .      # 397 条测试
python -m inferhub_pricer.cli --selftest       # 决策分支离线自检（22 个用例）
```

覆盖：价格网格与限幅、阶梯解析（权重 / 剔除自己 / 老字段）、决策全部分支、
随机 fuzz 不变量（永远在网格内、不越界、不跌破底价、不白让）、
闭环收敛仿真（静态市场 / 低供给 / 内卷赛 / 随机市场）、引擎降级（行情 / 目录 / 池子 / 报价失败）、
传输层回退、日志轮转、HTTP 契约（鉴权 / 白名单 / 异步任务 / 行情缓存 / SSE）、CLI。

CI（`.github/workflows/ci.yml`）：Python 3.10–3.13 跑测试与自检、前端 `tsc + vite` 构建、打包校验。
发布（`.github/workflows/release.yml`）：打 `v*` tag 自动产出 wheel/sdist + 一体化 zip + `ghcr.io` 镜像。

```bash
git tag v4.7.0 && git push origin v4.7.0
```

---

## 十、上线前 checklist

1. `python -m inferhub_pricer.cli --selftest` 与单元测试全绿。
2. 先 `dry_run: true` 跑几轮，逐行核对**市场主力价 / 我的折扣 / 锚点 / 目标折扣**是否合理。
3. 设好卖法 `strategy`、`max_pct_off`（最高折扣）、`min_price_pct_of_official`（绝对底价）。
4. 用 `only_models` 白名单先小范围试（例如 `cbcn/*`）。
5. 确认无误后再切 LIVE；开 `verify_writes`；观察日志里的"回读不一致"告警。
6. 记得管理 API 是 30 次/分钟：`interval_seconds` 不要低于 300。
7. 确认 `config.json` 没被提交（见 `SECURITY.md`）。

---

## 十一、仓库结构

```
.
├── inferhub_pricer/          # 核心包（无第三方依赖）
│   ├── params.py             # 参数唯一真源（默认值 / 校验 / 前端 schema）
│   ├── price.py              # pctOff <-> 价格、0.1pp 网格
│   ├── ladder.py             # 挂单阶梯解析（剔除自己）
│   ├── market.py / bounds.py # 市场主力价 / 价格护栏（各自唯一真源）
│   ├── sensing.py / estimate.py / safety.py / pause.py / store.py
│   ├── control.py            # 纯函数决策（六道门）
│   ├── engine.py             # 一轮：采集 -> 决策 -> 下发 -> 回读
│   ├── transport.py          # urllib + curl 回退、限速
│   ├── api.py                # 平台端点
│   ├── log.py / fsutil.py    # 日志 / 原子写
│   ├── demo.py               # 内置假市场
│   ├── webapp.py             # Web 控制台后端（REST + SSE）
│   ├── cli.py                # 命令行
│   └── __about__.py          # 版本号（单一真源）
├── web/                      # React + Vite + Tailwind 前端
├── tests/                    # 397 个测试 + fake_platform.py（闭环仿真）
├── docs/                     # 平台 API 规范（openapi）
├── .github/workflows/        # CI / Release
├── Dockerfile
├── hatch_build.py            # 打包钩子：把 web/dist 塞进 wheel
├── pyproject.toml
├── config.example.json
├── QUICKSTART.txt            # 解压即用包里的中文上手指南
├── server.py                 # 兼容壳（= python -m inferhub_pricer.webapp）
└── run*.bat                  # Windows 双击启动（纯 ASCII，见 tests/test_bats.py）
```

| 文件 | 说明 |
|---|---|
| `inferhub_pricer/` | 核心引擎 + Web 控制台 + CLI |
| `web/` | React 前端（主题、折扣优先的表格、schema 驱动参数面板） |
| `tests/` | 测试 + `fake_platform.py`（假平台与闭环仿真） |
| `docs/inferhub-openapi.json` | 平台官方 API 规范（参考用） |
| `config.example.json` | 配置模板（**真实 `config.json` 不进仓库**） |
| `Dockerfile` / `.github/workflows/` | 部署与自动发布 |
