# InferHub 自动比价 / 调价机器人 v2.0（Web 控制台 + CLI）

[![CI](https://github.com/lisonggi/inferhub-pricer/actions/workflows/ci.yml/badge.svg)](https://github.com/lisonggi/inferhub-pricer/actions/workflows/ci.yml)
[![Release](https://github.com/lisonggi/inferhub-pricer/actions/workflows/release.yml/badge.svg)](https://github.com/lisonggi/inferhub-pricer/actions/workflows/release.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Python](https://img.shields.io/badge/python-3.10%2B-blue.svg)](pyproject.toml)

> 本项目与 InferHub 官方无关，是第三方工具。请自行评估调价风险，**先用 DRY-RUN 演练**。

根据**真实市场最低价**自动调整你在 InferHub 上挂单的 `pctOff`，把"抢单"和"利润"这两件事同时做到最好。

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

3. **"数量"口径 = 对手供给**：目录卡里的 `pricePointsIn = [[价位, 卖家数], ...]`。
   我们要的不是"有几个价位"，而是**最低价那一档上到底有几个对手在卖**（已剔除自己的账号）。
   实测：`cbcn/deepseek-v4-flash` 最低价 0.01056 上有 **675 家**，而自己的 107 个账号在 0.01078 上。

---

## 二、决策规则（利润最大化优先）

按优先级：

| # | 情况 | 动作 | 原因码 |
|---|------|------|--------|
| 0 | 没有其他卖家 | **不动**（平台默认折扣是 100 = 白送，绝不能拿来当目标） | `hold_no_competition` |
| 1 | 最低价低得离谱（< 官方价 0.05% 或比次低便宜 4 倍） | 不跟，只告警 | `hold_suspicious_floor` |
| 2 | 我还没上架 | 跳过（或按 `manage_unlisted` 跟价上架） | `skip_not_listed` |
| 3 | 我已明显最便宜 | **涨价**到"仍然严格最便宜"的最高价 | `already_cheapest_raise` |
| 4 | 我比最低价贵，且**对手供给 ≤ N** | **跟价**（同价，不白让） | `match_floor_low_supply` |
| 5 | 我比最低价贵，且**对手供给 > N** | **让一格**（只让 0.1pp） | `undercut_floor_deep_supply` |
| 6 | 我并列最低，货少 / 货多 | 跟价 / 让一格 | `match_floor_tie_low_supply` / `undercut_tie_deep_supply` |

护栏（任何情况下都生效）：

- **让价只让最小一格（0.1pp）**：`undercut_pct` 默认 `0.1`。够抢单，又不多让利润。
- **涨价贴着同价带上沿**：目标 = 最低价 − 同价带 − 一格；`keep_cheapest_edge_pct` 默认 `0`，
  一分钱都不额外让。
- **单轮限幅** `max_step_pp`（默认 5pp）、**防抖** `deadband_pct`、**单模型冷却**、
  **单轮最多改价数**、**额度不足不让价**、**绝对底价** `min_price_pct_of_official` / `min_price_abs`、
  **恶意砸价不跟**。

> 比较容差统一换算到 0.1pp 格点上：`band = max(最低价 × tie_band_pct%, 1.5 × 一格)`。
> 否则在低价模型上"一格"比 `tie_band_pct` 还小，"并列让价 / 最便宜涨价"会互相触发形成抖动。

---

## 三、架构（依赖只能向下）

```
inferhub_pricer/params.py      参数唯一真源：一张 SPECS 表 -> 默认值 / 校验 / 前端表单 schema
inferhub_pricer/price.py       价格 <-> pctOff 换算、0.1pp 网格取整、单轮限幅
inferhub_pricer/ladder.py      纯粹把挂单数据整理成 [(价位, 卖家数)] 并剔除我自己
inferhub_pricer/decide.py      纯函数：上下文 + 参数 -> 决策（不做任何 IO）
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
- `decide()` 是纯函数：不联网、不看时间，便于自检、回测与闭环仿真。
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

- **我的挂单 & 决策**：对手折扣 / 我的出价 / **差额（便宜几 pp）** / **对手 ÷ 我（供给倍数）** / 总供给 / 次低 / 决策 / 目标折扣
- **全市场行情**：所有模型的最低价折扣、对手供给、总供给、价差、最近成交（不需要 key）
- **参数**：只有 6 个核心参数（什么时候让价 / 让多少 / 最多便宜到哪），其余收在「高级」；由 `/api/schema` 驱动
- **运行日志**：SSE 实时推送，一行一个决策
- 右上角切换 **白天 / 黑夜 / 跟随系统**；首屏有内联脚本防闪白

**界面实时性**：状态不用轮询 —— SSE 除了推日志，还推状态版本号 `rev`；任务开始/结束、
参数保存、改价下发、新快照就绪都会立刻推到前端（实测 3~30ms），前端收到就重新拉
`/api/status` + `/api/snapshot`。顶栏倒计时用 `nextRunAt` 本地每秒走秒；另有 30s 兜底轮询
和「窗口重新聚焦时刷新」，防漏事件。

接口：`/api/status`、`/api/job`、`/api/schema`、`/api/config`(GET/PUT)、`/api/verify`、
`/api/market?force=1`、`/api/snapshot`、`/api/run`、`/api/run-sync`、`/api/ask`、`/api/auto`、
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

## 六、参数（就 6 个，其余都收在「高级」里）

### 核心（默认面板）
| 参数 | 默认 | 说明 |
|---|---|---|
| `dry_run` | `true` | 演练模式：只算不下发 |
| `auto_run` | `false` | 自动按轮询间隔跑 |
| `interval_seconds` | `300` | 轮询间隔（≥60） |
| **`rival_over_pct`** | `50` | **对手比我多多少 % 才让价**。对手供给 ÷ 我的有效供给 > `1 + 该值%` → 让价，否则**同价** |
| `undercut_pct` | `0.1` | 让价幅度：只让最小一格（利润最大化） |
| `max_pct_off` | `98` | **折扣上限（护城河）**：98 = 不低于官方价 2% |

`rival_over_pct` 怎么读（默认 50%，即 1.5 倍）：

| 对手 | 我 | 比值 | 结果 |
|---|---|---|---|
| 50 家 | 50 家 | 1.00× | 同价（一分不让） |
| 50 家 | 40 家 | 1.25× | 同价（数量差不多） |
| 100 家 | 40 家 | 2.50× | 让一格 |

> 供给侧的数只看**这个模型**，而且用两个平台自己给出的**精确**信号判断：
>
> 1. **撮合簿里有没有我这一档** —— `GET /catalog` 的 `pricePointsIn` 是「价位 → 卖家数」。
>    只要平台认为我这条卖单能接单，簿里就一定有我这个价位（我的价 == 公开最低价）。
>    反过来：**我比公开最低价还便宜、簿里却根本没有我这一档 → 平台没把我的卖单挂出去**
>    → 这个模型我没有能接单的账号（真实案例：`cbcn/deepseek-v4.1-flash` 便宜 0.4pp、
>    513 家在卖、我一单不出，簿里根本没有我）。
> 2. **我自己的成交流水** —— `GET /publisher/earnings/ledger` 里最近有没有这个模型的成交。
>    有 → 一定是有效供给（覆盖目录延迟等意外）。
>
> 不能用 `/publisher/providers/{id}/asks` 的 `totalTokenRequests`：那是账号**生命周期累计**
> 值，卖过 ≠ 现在有额度（实测会把我算成「64 个账号里 52 个有货」，完全是错的）。
>
> | 情形 | 判定 | 我的有效供给 | 动作 |
> |---|---|---|---|
> | 簿里有我这一档 / 最近真成交过 | 供给有效 | 名义值（`≈`） | 正常比价（该让就让） |
> | 我比公开最低价还便宜、簿里没我（连续 ≥2 轮） | 平台没挂我的单 | `0（没挂出去）` | **不追价**，停在最低价下方一格 |
> | 我比市场贵 | 价格问题 | 名义值（`≈`） | 正常跟价，**绝不**归因“没货” |
>
> **不是一刀切、也不是一次性硬判定**：判定是带记忆的状态机，每轮自校准 ——
> - 没货时价格停在**最低价下方一格**（那一档保证只有我可能占），所以每轮都还能继续判
>   "挂出去了没有"，不会因为把价格收到"同价"而把自己弄瞎；
> - 一旦平台重新挂出我的单（簿里最低价 = 我的价）或我最近又有成交 → **下一轮立刻恢复比价**；
> - `/catalog` 与 `/market` 两份公开数据对不上 = 目录还没刷新 → 本轮不下结论；
>   连续 2 轮确认才下结论；6 小时都无法确认则兜底退回正常比价（绝不永久冻结）。
>
> 你自己挂在最低价那一档的账号会从「对手供给」里**剔除**，不会被当成对手。

### 高级（不确定就别动）
| 参数 | 默认 | 说明 |
|---|---|---|
| `min_price_pct_of_official` | `0.1` | 绝对底价：不低于官方价的 0.1% |
| `min_price_abs` | `{}` | 单模型绝对底价（$/Mtok input），如 `{"cbcn/glm-5.3": 0.01}` |
| `suspicious_price_pct_of_official` | `0.05` | 竞品低于官方价 0.05% → 判恶意，只告警不跟（0=关） |
| `dump_outlier_ratio` | `4.0` | 最低价比次低便宜 N 倍 → 僵尸挂单，不跟（0=关） |
| `no_competitor_pct_off` | `null` | 无竞品时用哪个折扣；`null` = 保持不动 |
| `low_quota_pct` | `15.0` | 剩余额度低于该值 → 禁止让价，只许涨价 |
| `tie_band_pct` / `deadband_pct` / `max_step_pp` | `0.5` / `0.3` / `5.0` | 同价带容差 / 防抖 / 单轮限幅 |
| `min_pct_off` | `50` | 平台固定的最贵上限 |
| `cooldown_seconds_per_model` | `180` | 同一模型两次改价的最小间隔 |
| `max_writes_per_cycle` | `6` | 单轮最多改几个（保护限速桶） |
| `max_requests_per_minute` | `25` | 平台硬上限 30（与 MCP 共享） |
| `price_basis` | `input` | `input` / `output` / `blended` |
| `verify_writes` | `true` | 改价后回读校验 |
| `manage_unlisted` / `skip_when_no_capacity` | `false` / `true` | 未上架模型是否预设价 / 无路由账号是否跳过 |
| `transport` / `insecure_tls` | `auto` / `false` | 网络传输与证书校验 |
| `only_models` / `exclude_models` / `upstreams` / `model_overrides` | 空 | 范围白名单与单模型覆盖 |
| `webhook_url` | `""` | 疑似砸价时推送告警 |

> 2.0.x 里的 `supply_metric` / `match_floor_units_max` / `match_supply_max` / `match_depth_max` /
> `min_undercut_pct` / `keep_cheapest_edge_pct` 已经合并成 `rival_over_pct` 一个旋钮；
> 旧配置里的这些键会被自动忽略（启动日志会列出来）。

---

## 七、请求预算（避免限流）

管理 API 限流 **30 次/分钟**（与 MCP 共享一个桶，本工具默认按 25 跑）。平台**没有**批量改价接口，
只有 `PUT /publisher/upstreams/{slug}/asks/{modelId}` 单个模型，所以这样安排：

| 阶段 | 请求 | 说明 |
|---|---|---|
| 采集 | `/market` 1 + `/catalog` 1 + `/publisher/pool` 1 + `upstreams/{slug}/asks` 1/upstream | **与模型数无关**：19 个模型也是 4 次；`/catalog` 一次就带回所有模型的 `pricePointsIn` |
| 写入 | 每个要改的模型 1 次 | 平台没得选 |
| 回读 | 每个写过的 upstream 1 次 | 一次校验该 upstream 的全部模型 |

每轮开始先查这个桶还剩几次，**本轮最多改 `剩余 − 预留` 个**（预留给回读和余量），
多出来的顺延下一轮并标 `hold_write_cap` —— 不会硬撞 429，也不会把一轮拖成几十秒。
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
5. **限幅后吸附越界 / 越出 0.1 网格** → `clamp_step()` 统一处理。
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
python -m unittest discover -s tests -t .      # 166 个测试
python -m inferhub_pricer.cli --selftest       # 决策分支离线自检
```

覆盖：价格网格与限幅、阶梯解析（权重 / 剔除自己 / 老字段）、决策全部分支、
随机 fuzz 不变量（永远在网格内、不越界、不跌破底价、不白让）、
闭环收敛仿真（静态市场 / 低供给 / 内卷赛 / 随机市场）、引擎降级（行情 / 目录 / 池子 / 报价失败）、
传输层回退、日志轮转、HTTP 契约（鉴权 / 白名单 / 异步任务 / 行情缓存 / SSE）、CLI。

CI（`.github/workflows/ci.yml`）：Python 3.10–3.13 跑测试与自检、前端 `tsc + vite` 构建、打包校验。
发布（`.github/workflows/release.yml`）：打 `v*` tag 自动产出 wheel/sdist + 一体化 zip + `ghcr.io` 镜像。

```bash
git tag v2.0.0 && git push origin v2.0.0
```

---

## 十、上线前 checklist

1. `python -m inferhub_pricer.cli --selftest` 与单元测试全绿。
2. 先 `dry_run: true` 跑几轮，逐行核对**对手折扣 / 我的折扣 / 目标折扣**是否合理。
3. 设好 `max_pct_off`（阈值）、`min_price_pct_of_official`、必要时 `min_price_abs`。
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
│   ├── decide.py             # 纯函数决策
│   ├── engine.py             # 一轮：采集 -> 决策 -> 下发 -> 回读
│   ├── transport.py          # urllib + curl 回退、限速
│   ├── api.py                # 平台端点
│   ├── log.py / fsutil.py    # 日志 / 原子写
│   ├── demo.py               # 内置假市场
│   ├── webapp.py             # Web 控制台后端（REST + SSE）
│   ├── cli.py                # 命令行
│   └── __about__.py          # 版本号（单一真源）
├── web/                      # React + Vite + Tailwind 前端
├── tests/                    # 166 个测试 + fake_platform.py（闭环仿真）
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
