# Changelog

本项目遵循 [语义化版本](https://semver.org/lang/zh-CN/)。

## [2.3.0] - 2026-11-12

### 有效供给改用「撮合簿 + 成交流水」两个精确信号（2.2.0 的巡场方案是错的）

2.2.0 用 `/publisher/providers/{id}/asks` 的 `totalTokenRequests` 巡场外推，用户当场指出不对：
`cbcn/deepseek-v4.1-flash` 我已经比市场最低价便宜 0.4pp、513 家在卖，却一单不出，摆明没有账号能卖 ——
而巡场却算出"64 个账号里 52 个有货"。原因是 `totalTokenRequests` 是账号**生命周期累计**值，
卖过 ≠ 现在有额度。这条路彻底废弃。

**找到的精确判据**（21 个模型全量对照，与真实成交完全一致）：

| 信号 | 看法 | 结论 |
|---|---|---|
| `GET /catalog` 的 `pricePointsIn` | 我的挂单价在不在簿里（我在售时我的价 == 公开最低价） | **我比公开最低价还便宜、簿里却没有我这一档 = 平台没挂我的卖单 = 这个模型我没有能接单的账号** |
| `GET /publisher/earnings/ledger` | 最近有没有这个模型的成交 | 有 → 一定是有效供给（覆盖目录延迟） |

实测对照（同一轮）：

```
模型                     我的价     公开最低    我更低?  簿里有我?   最近成交
deepseek-v4-flash       0.01188   0.01188     否      在(35家)    20 笔
glm-5.3-flash           0.00645   0.00645     否      在(35家)    48 笔
deepseek-v4.1-flash     0.0132    0.0138      是      ❌ 没有      0 笔   ← 无效供给
kimi-k3.1-pro           0.194     0.196       是      ❌ 没有      0 笔   ← 无效供给
hy3                     0.0028    0.00168     否      在(35家)     0 笔   ← 只是贵了（价格问题）
```

**不一刀切**（用户强调）：判定没货时**不追价**（让了也抢不到单），但每轮照常维护价位、
照常重新判定；额度刷新或新增账号后簿里立刻又出现我这一档，下一轮自动恢复比价。
只有连续 2 轮都是"簿里没我"才下结论，避免"刚改完价、公开目录还没刷新"的误判。

其它：
- 每轮只多 **1 次请求**（`/publisher/earnings/ledger` 一页 100 行，按时间戳水位去重累积）
- 删掉 2.2.0 的巡场相关代码与参数（`supply_sweep_per_round` 自动被 prune 丢弃）
- 界面供给列：`≈41` 估算 / `41` 最近真成交 / `0（没挂出去）`，悬停写明判据
- 新增/重写 8 个测试（簿内=有货、更便宜但簿外=没货、2 轮确认、有成交优先、
  贵了不算没货、流水水位去重、**额度恢复后自动恢复比价**）

## [2.2.0] - 2026-11-12

### 我的有效供给改成「巡场实证 + 价格/额度归因」

用户指出两件事：
1. `cbcn/deepseek-v4.1-flash` 我已经比最低价便宜 2.4pp 却一单不成交 → 明显没账号能卖，之前算成 54 是错的；
2. 「**有额度不代表这个模型有额度**，每个模型都有自己的额度」，而且额度会刷新，不能写死。

实测确认：平台**没有**任何「按模型剩余额度」字段（`enabledProviderCount` 是 upstream 级，
21 个模型全 175；`usage-windows` 的 `windowKind` 是 `bonus1..bonus23/monthly`，与模型无关）。
唯一能证明「这个账号的额度真能用在某个模型上」的证据是
`GET /publisher/providers/{id}/asks` 里的 `totalTokenRequests` / `totalPromptTokens`。

于是改成**滚动巡场**（不写死、额度刷新后自动跟上）：

```
每轮抽查 supply_sweep_per_round 个账号（按最近巡访时间轮转，跨轮累积、存 state.json）
  某个模型：巡到 n 个账号、其中 m 个真成交过
     m > 0  -> 有效供给 = m / n × 账号总数（封顶当前能接单数）   source=sweep
     m == 0 -> 先判是不是「价格问题」，见下
```

**分清价格问题 / 额度问题**（这是本次的核心）：

| 条件 | 归因 | 有效供给 |
|---|---|---|
| 我比最低价贵 | 价格问题（没成交很正常） | 估算值，`≈` 显示，**不**归因额度 |
| 我已最便宜 + 连续 ≥3 轮零成交 + 巡场 ≥20 个账号全零 + 别人今天 ≥50 家在卖 | 额度问题 | `0` → `hold_no_model_capacity`，不让价 |
| 巡到过真成交 | 按比例外推 | 实证值 |

- 「连续最便宜」计数器存在 `state["supply"]["cheap"]`，一旦我比人贵立刻归零
- 新增高级参数 `supply_sweep_per_round`（默认 8，0=关闭）；每轮多 8 次读，仍是批量接口
- 决策说明写清归因：`… 我已是最便宜仍连续零成交，巡场 21 个账号在这个模型上一个都没卖出去且别人在卖 → 判定是额度问题（不是价格问题）`
- 界面供给列：`≈54` = 估算 / `54` = 实证 / `0（无额度）`，悬停显示巡场了几个、几个真成交过
- 新增 8 个测试（巡场合并、证据门槛、价格问题不归因额度、端到端归因、计数器复位）

## [2.1.2] - 2026-11-12

### 我的「有效供给」按平台能查到的粒度重新定义

用户问「有没有接口能拿到我的有效供给」—— 有，实测三个（都只读）：

| 接口 | 给什么 | 成本 |
|---|---|---|
| `GET /publisher/upstreams/{slug}/asks` | 每个模型：`enabledProviderCount`（本模型启用的账号）、`planBlockedProviderCount`（被套餐挡住）、`totalProviderCount` | **1 次覆盖该 upstream 全部模型** |
| `GET /publisher/pool` | 该 upstream `routable`（当前有额度、能接单的账号数）、`drained`、`withQuota` | 1 次覆盖全部 upstream |
| `GET /publisher/providers/usage-windows` | 每个账号的 `remainingPct`（逐窗口） | 1 次覆盖全部账号 |

平台**没有**「按模型 × 按账号」的额度接口（`/publisher/providers/{id}/asks` 能拿到单账号
× 全部模型，但要 175 次请求，不划算），所以最细粒度就是两层相乘：

```
我的有效供给 = min( 本模型启用的账号数 , 该 upstream 当前能接单的账号数 )
```

- 前一项解决「同一账号 `glm-5.3` 有额度、`deepseek-v4.1-flash` 没额度」
- 后一项解决「账号挂着但已经抽干（drained）」
- 剔除自己仍按「本模型挂着的账号数」剔（那是 `pricePointsIn` 数的东西），不会把自己的号算成对手
- 决策说明里直接写出来源：`对手 540 家 / 我 55 家（本模型启用 175 / 当前能接单 55）= 9.82×`
- 请求数不变：`usage-windows` 不需要调用（用 `pool.routable` 就够），每轮仍是 4~5 次读

## [2.1.1] - 2026-11-12

### 修复：改价后界面不跟着变（要等下一轮才刷新）

- **快照现在反映"刚下发"的结果**：以前 `myPctOff` 是这一轮**读**到的旧价，
  写完要等下一轮才开始显示新价。现在下发成功就把 `myPctOff/myPrice` 改成新价，
  并把旧价放进 `prevPctOff`，界面显示「已下发（97.7% → 97.1%）」
- **一轮进行中就推快照**：`Engine` 每处理完一个模型回调一次（`on_progress`），
  Web 端 0.4s 节流后 `bump()` 一次，表格边跑边更新，标题出现「更新中 N 个」
- **手动改价也立刻生效**：`/api/ask` 下发后直接改快照里那一行（不用等下一轮）

### 请求批量化 + 按限流预算改写价

平台**没有**批量改价接口（只有 `PUT /publisher/upstreams/{slug}/asks/{modelId}` 单个），
但读接口全是批量的，所以"避免限流"这样做：

| 阶段 | 请求数 |
|---|---|
| 采集 | `/market` 1 + `/catalog` 1 + `/publisher/pool` 1 + `/publisher/upstreams/{slug}/asks` 1/upstream —— **与模型数无关**（19 个模型也是 4 次） |
| 写入 | 只能一个模型一次 |
| 回读 | 每个 upstream 1 次（一次覆盖该 upstream 的所有模型） |

- 新增 `RateLimiter.remaining()`：每轮开始先看这一分钟还剩几次，
  **本轮最多改 `剩余 - 预留(回读+余量)` 个**，多出来的顺延下一轮并标 `hold_write_cap`，
  不再硬撞限流、也不再把一轮拖成几十秒
- 日志和摘要分开统计 `读 / 写`：`API 调用 12 次（读 5 + 写 7）`
- 新增 6 个测试：写后快照即刻更新、进度回调逐个增长、限流预算封顶、
  读请求数不随模型数增长、`remaining()` 行为、手动改价立刻反映

## [2.1.0] - 2026-11-12

### 参数简化：6 个核心参数，一个「占比」旋钮决定让不让价

以前判断"要不要让价"用的是绝对数量阈值（`supply_metric` + `match_floor_units_max`
+ `match_supply_max` + `match_depth_max` 四个参数互相组合），既难懂又容易判错。
现在只有一个：

```
对手供给 ÷ 我的有效供给  ≤ 1 + rival_over_pct%   -> 数量差不多 → 同价（一分不让）
对手供给 ÷ 我的有效供给  >  1 + rival_over_pct%   -> 对手明显更多 → 让最小一格
```

- **删掉 6 个参数**：`supply_metric`、`match_floor_units_max`、`match_supply_max`、
  `match_depth_max`、`min_undercut_pct`、`keep_cheapest_edge_pct`
- **新增** `rival_over_pct`（默认 50%）：对手 50 家 / 我 50 家 → 同价；我 40 家 → 1.25× → 同价；
  对手 100 家 / 我 40 家 → 2.5× → 让价
- 前端参数面板从 5 个 Tab 收成**核心 / 高级**两组，核心只有 6 个
- 旧配置里的过时键会被自动忽略，启动日志会列出来

### 供给口径：按模型算，不再拿账号总数冒充

用户反馈的真实情况：平台是按「账号 × 模型」授权额度的——同一个账号
`cbcn/glm-5.3` 有额度，`cbcn/deepseek-v4.1-flash` 可能就没额度。

- **我的有效供给** = `enabledProviderCount − planBlockedProviderCount`
  —— 只算这个模型上我挂着、没被套餐挡住的账号（upstream 的账号总数 175 之类不再参与）
- **剔除自己**按「该模型上我挂着的账号数」剔（`pricePointsIn` 数的就是挂单账号），
  所以不会把自己的号算成对手
- upstream 的 `routable`（当前有额度的账号数）只做展示和"没货就跳过"，**不参与比值**：
  账号被抽干时我本来就卖得掉，把它算小只会得出"该降价"的亏本结论
- UI 列改成 **对手 ÷ 我（倍数）**，鼠标悬停能看到 `有效供给 / 本模型挂着 / upstream 可接单 / upstream 总数`
- 新增原因码 `hold_no_model_capacity`（这个模型我没有能卖的账号 → 让价没意义）

## [2.0.3] - 2026-11-12

### 修复：DEMO 模式会写真实数据文件（差点把你配置写坏）

`--demo` 只是换了假市场，但 `config.json` / `state.json` 还是真的：
在 DEMO 控制台里保存一次参数，就会把**真实配置文件覆盖成内存里的那份**。
（排查时我的 SSE 实测就踩到了这个坑：`config.json` 被写成了模板，key 和 `max_pct_off=98`
一类设置全丢——还好你解压出来的 `inferhub-pricer-2.0.1\config.json` 里有完整副本，已恢复。）

- `Console` 拆出 `persist` 标志：`--demo` 启动时 `persist=False`，
  **配置改动用内存、状态不落盘、缺 config.json 也不会凭空生成**；日志本来就写 `demo.log.jsonl`。
- 在 DEMO 里填入真实 key 时会自动 `demo=False, persist=True`，之后就正常落盘。
- 新增 4 个测试（`TestDemoIsolation`）钉住这条不变量：demo 不写 config、不写 state、
  不创建 config、填真 key 后恢复落盘。

## [2.0.2] - 2026-11-12

### 修复：界面更新不及时

- **SSE 从「日志轮询」升级为事件总线**：后端加了状态版本号 `rev`，任务开始/结束、
  配置保存、手动改价、快照就绪时都会立刻 `notify` 推给所有连接。
  实测延迟：改配置 **30ms**、点「跑一轮」**3ms**、一轮跑完比前端轮询发现还快 **21ms**。
- 之前 SSE 循环是 `sleep(0.7)` + 轮询日志，既费 CPU 又多 0.7s 延迟；现在用
  `threading.Condition` 挂起等待，没事件时 15s 发一次心跳，有事件立刻醒。
- **前端不再靠 5 秒轮询状态**：收到 `rev` 变化立刻拉 `/api/status` + `/api/snapshot`
  （以前只有用户手点「跑一轮」才会刷新表格，**自动轮询跑完界面压根不动**）。
  保留 30s 兜底轮询 + 窗口重新聚焦时刷新，防漏事件。
- **倒计时本地走秒**：`/api/status` 新增 `nextRunAt`（绝对时间），顶栏每秒自己倒数，
  不再 5 秒跳一次、「258s 后」卡住不动。
- **行情页自动跟进**：停在「全市场行情」时每 30s 问一次（后端 stale-while-revalidate
  自己决定要不要真刷新），不再加载完就永远不变。
- SSE 断线重连自己带游标（`since`/`rev`），不再丢日志、不再重复灌整段历史。

## [2.0.1] - 2026-11-12

### 修复：「打包出来的无法运行」

- **Windows 启动脚本彻底重写**（`run.bat` / `run-web.bat` / `run-web-demo.bat`）：
  改为**纯 ASCII + CRLF + 无 BOM**，不再在 bat 里 `chcp 65001`（切代码页会让 cmd
  的文件读取指针错位，后续中文行被当成命令执行，`cd /d "%~dp0"` 也失效，最终报
  `ModuleNotFoundError: No module named 'inferhub_pricer'`）；`run.bat` 原来还带 UTF-8 BOM，
  首行 `@echo off` 直接非法。
- 启动脚本现在会：先 `cd /d "%~dp0"`、探测 `python` / `py -3`、把当前目录塞进
  `PYTHONPATH`、出错时 `pause` 并把真实原因留在窗口里；额外参数可透传
  （`run-web.bat --port 8799`）。
- **发布 zip 改为「解压即用」**：旧包只有 wheel + `web/dist`，没有源码树，双击 bat 必然失败。
  现在包含 `inferhub_pricer/` 源码 + `web/dist` + `config.example.json` + `QUICKSTART.txt`
  + 三个 bat + `README.md`/`LICENSE`，并在 CI 里解压后跑冒烟测试。
- **构建顺序修正**：Release/CI 先 `npm run build` 再 `python -m build`，
  否则 wheel 里没有前端产物；并断言 `web_dist/index.html` 确实在 wheel 内。
- 新增 `tests/test_bats.py`：把「bat 必须纯 ASCII / 无 BOM / CRLF / 不切代码页 /
  先切目录再启动 python」变成回归测试。

## [2.0.0] - 2026-11-12

### 全新的分层架构（不兼容旧版脚本）

- 重写为 `inferhub_pricer` 包：`params / price / ladder / decide / transport / api / engine / log / fsutil / demo / webapp / cli`
- **参数单一真源**：一张 `SPECS` 表同时产出默认值、校验规则和前端表单 schema（前端不再手写第二份参数表）
- `decide()` 是纯函数：不联网、不看时间，可单测 / 回测 / 闭环仿真
- `Decision.capped` 取代旧版 `reason + "+capped_at_threshold"` 字符串拼接

### 决策：利润最大化

- **让价只让最小一格（0.1pp）**：`undercut_pct` 默认 `0.1`
- **涨价贴着同价带上沿**：`keep_cheapest_edge_pct` 默认 `0`（不再白让 0.5%）
- 取整精度：用"严格更便宜的最小格"替代 `+0.05` 再取整（旧算法会多让一格）
- `tie_band` 统一换算到 0.1pp 格点，修掉 `96.0 ↔ 96.1` 无限抖动
- 无竞品时默认**不动**（平台 `defaultDiscountPct` 实测为 100 = 白送）

### 数据

- 适配平台字段改名：`asksIn/asksOut` → **`pricePointsIn/pricePointsOut = [[价位, 卖家数]]`**
- "供给"口径 = **对手**在最低价那一档的家数（**剔除我自己**的账号），并单独显示"我的供给 / 总供给"

### Web 控制台

- 界面以**折扣百分比**为主视角（对手 95.1% / 我 95.2% / 差 0.1pp），价格作辅助
- 白天 / 黑夜 / 跟随系统三档主题，首屏内联脚本防闪白
- 参数面板由 `/api/schema` 驱动
- 原因码更诚实：新增 `hold_at_threshold`（被折扣上限挡住）、`hold_cooldown`、`hold_write_cap`
- DEMO 模式的决策写入独立日志，不再污染真实审计日志

### 工程

- 137 个单元测试 + 闭环收敛仿真 + HTTP 契约测试；`git push` 即触发 CI
- 打 tag 自动发布：wheel/sdist + 前端产物 + 一体化 zip + `ghcr.io` 镜像
- 新增 `Dockerfile`（多阶段构建，非 root 运行，`/data` 持久化）

## [1.x]

旧版单文件脚本（`inferhub_pricing.py` + `server.py`），已被 2.0 取代。
