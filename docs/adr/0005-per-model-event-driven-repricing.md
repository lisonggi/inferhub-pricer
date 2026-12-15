# 0005 逐模型事件驱动改价：共享数据源 + 每 tick 重算 + 写去重

- 状态：**提案（待对抗评审）**
- 日期：2026-11-28
- 关联：`docs/realtime-repricing.md`（PRD）、`docs/core-logic.md`（决策链唯一权威）
- 影响版本：5.10.0

---

## 背景

用户要求（原话）：

> 「现在数据刷新频率极高，数据都是最新的，每个模型自己管自己的价格是否符合策略，
> 自己负责同步时机，这样只要模型价格一变动就能立刻响应并改价」

已拍板的四个决定：

| # | 决定 |
|---|---|
| Q1 | 触发源 = **撮合簿变化 + 我的价变化 + 手动锁到期 + 停售恢复 + 成交** |
| Q2 | catalog 轮询**保持 3 秒**，不提到 1 秒 |
| Q3 | **完全删掉 60 秒整轮**（不保留"5 分钟对账轮"） |
| Q4 | 熔断改为「**10 分钟内 12 次同向抬价**」 |

测量基线（线上 5.9.3，798 轮日志）：决策输入 ≤8 秒，决策周期 60 秒，改价 0~1 个/轮（占 1.7%），
每分钟请求 ~68/90。详见 PRD §1。

---

## 决策摘要

> **不再有"一轮"。** 一个共享数据源（3~4 秒一拍）驱动「对每个模型重算一次」；
> 写由写队列去重后下发；统计层与决策层分离；安全层只在真正下发前记账一次。

---

## 候选路线（为什么是这一条）

| # | 路线 | 请求/分钟 | 决策等价 | 判定 |
|---|---|---|---|---|
| **A** | 把整轮提速：`interval_seconds` 60 → 5 | 采 6.3 + 写 ≈ **80~95**（超 90） | ✅ 完全一致 | ❌ 直接打满预算，多改几个价就 429 |
| **B** | 每个模型自己的采集线程 | 采 6.3 × 51 ≈ **320** | ✅ | ❌ 超预算 3.5 倍，物理不可行 |
| **C** | **共享 feed（复用现有 desk 读）+ 每拍全量重算 + 写去重** | **~64**（比现在**少**） | ✅ 同一份 `_handle_row` | ✅ **采用** |
| **D** | 共享 feed + dirty 标记，只重算变了的模型 | ~64 | ⚠️ 要定义"什么算变了"，漏判 = 该改没改 | ❌ 复杂度换来的只是省 10ms CPU |
| **E** | 只把"写"事件化，决策仍 60 秒 | ~68 | ✅ | ❌ P1 没解决（还是等 60 秒） |

**选 C 的关键论据**：51 个模型的 `sensing.build + control.decide` 是**纯计算**（整轮实测 1.4~2.6s 里
绝大部分是网络 IO）。全量重算的成本 < 15ms，而"漏判一次变化"的代价是**该改没改**。
用复杂度换 CPU 是不划算的交易。

---

## 架构

```
webapp.py（装配 + 生命周期）
│
├── Feed            共享数据源（唯一读入口）
│     catalog   3~4s    1 请求   对手簿（pricePointsIn）
│     mine      8s      4 请求   余额 + 我的价（3 upstream asks）
│     ledger    30s     1 请求   成交流水 —— Q1 的"成交"触发源
│     （停售判定并入 catalog 拍，不再单独 20s 轮询）
│
├── Engine          决策（**不新增第二份决策链**）
│     tick(snapshot)  对每个模型调同一个 _handle_row → 决策/写意图
│     run()           保留：刷新 / 试算 / 手动跑一轮（显式操作）
│
├── Writer          写队列（唯一写入口）
│     合并（同模型只保最新目标）
│     in-flight 门（未确认前不写第二次）
│     并发 8 + 回读校验合并
│
├── RowBook         行表（self.last 的唯一 owner）
│     增量维护：市场字段 / 决策字段 / 我的价 / 停售
│
└── Housekeeper     低频杂务（不读 catalog/asks）
      prune 过期记录 / recheck 账号（30 分钟）/ 数据过期检测 / 收入读数
```

### 数据流

```
 catalog tick (3~4s)
        │  Snapshot{cards, asks, pool, sales, at}
        ▼
   Engine.tick(snapshot)
        │  逐模型：sensing.build → control.decide
        │           ↓ 只读 estimate（不写）
        │  写意图 (model, target, result)
        ▼
   Writer.offer(intent)  ──合并去重──▶  实际下发（并发 8）
        │                                   │
        │                              回读校验（合并，5s/upstream）
        ▼                                   ▼
   RowBook.update(...)  ◀──────────   ModelRecord 落盘
        │
        ▼
      bump() → 前端 rev 变化
```

### 每模型状态

| 字段 | 含义 |
|---|---|
| `facts` / `result` | 最近一次感知与决策（行表直接投影它） |
| `desired` | 最近一次决策的目标 pctOff |
| `written` | 最近一次**成功写入**的 pctOff + 时刻 |
| `inflight` | 已下发但平台还没在 `/asks` 里体现的目标（用于 in-flight 门） |
| `next_eligible_at` | 冷却 / 熔断 / 合并窗口 / 手动锁的解禁时刻（本地定时器） |
| `seq` | 决策序号，用于丢弃过期结果（写队列并发时的唯一性） |

状态转换：

```
 idle ──(feed 变化 / 定时器到期)──▶ decided(hold)  ──▶ idle
                                 └─(SET 且目标≠当前)─▶ want
 want ──(in-flight 门 / 冷却 / 熔断 拦住)──▶ blocked(有解禁时刻) ──▶ idle
 want ──(safety.screen 放行)──▶ inflight ──(PUT ok)──▶ written ──▶ idle
                                        └─(PUT fail)──▶ want(退避 1 次)
 written ──(回读不一致)──▶ want（清冷却，立刻重试一次）
```

### 触发矩阵（含预算）

| 触发 | 来源 | 判定 | 频率 | 新增请求 |
|---|---|---|---|---|
| 撮合簿变化 | catalog 拍 | 每拍全量重算（不判 dirty） | 3~4s | **0**（复用） |
| 我的价变化 | mine 拍 | `asks` 与内存不同 | 8s | **0**（复用） |
| 手动锁到期 | 本地定时器 | `manual.until <= now` | 到期时刻 | **0** |
| 停售恢复 | catalog 拍 | `pause.should_resume()` 为真 | 3~4s | **0**（原来 20s 单独一读，删掉） |
| 成交 | ledger 拍 | 有新行 → 该模型重算 + `estimate.update` | 30s | **+2** |
| 冷却/熔断到期 | 本地定时器 | `next_eligible_at <= now` | 到期时刻 | **0** |

### 写去重与 in-flight 门（关键设计）

三道门，按顺序：

1. **目标没变不写**：`desired == written` → 连写队列都不进（幂等）。
2. **同一模型只保最新目标**：3 秒内目标从 94.0 → 94.1 → 94.2，只发 94.2。
3. **in-flight 门**：距上一次**成功写入**不足 `ROUTE_SETTLE_SECONDS = 30` → 不写第二次；
   但如果回读校验判定"没生效"，**立刻解禁**（那是失败，不是等待）。

> **为什么第 3 道不是"冷却"**：平台要约 30 秒才把新价路由进**撮合簿**，这段时间里 `/catalog`
> 里还是我的旧价。如果这期间按"客户看到的簿"再决策一次，就会在我自己没落地的价上再推一格 ——
> 正是历史上「每 5 分钟漂 0.1pp（85.3 ↔ 85.2）」那个来回跳的成因。
> 所以它是**正确性门**，与 `cooldown_seconds_per_model` 无关：`cooldown=0` 依然成立。

> ⚠️ **评审纠正（S3 第 2 条）**：第一版写的是"用 `/asks` 确认平台收下了才放行"——**错的**。
> `/asks` 是**我自己的报价**，PUT 之后几乎立刻反映，它证明的是"平台收下了"，
> 不是"已经路由给买家"。用它会退化成 ~0.3 秒放行，门形同虚设。
> 正确做法就是上面这条：**纯时间窗**，只有"校验失败"才提前解禁。

### 统计层分离（避免 EWMA 被高频调用）

`sensing` 只读平台数据，`estimate.update()` 是**有状态的 EWMA**（`BUCKET_ALPHA/MODEL_ALPHA/PH_VAR_ALPHA`），
对同一份 `window_sales` 反复加权会让 `rate` / `ph_var` 失真。

**决策**：

- `estimate.update()` **只在 `new_sales > 0`（或该模型第一次出现）时调用**；
- 决策路径只**读** `est.rate`，不写；
- 成交拍（30s）就是"有新成交"的唯一来源 → 与 Q1 的"成交触发"天然合并成同一个事件。

### 安全层：`screen()` 只在下发前调用一次（**这是本次最危险的改动**）

现状（`engine.py:732`）在**冷却判断之前**调 `safety.screen()`，而 `screen()` 每次调用都会：

- 按 `depth` 扣当天压价额度（`cut_ticks`）；
- `streaks[model] += 1`。

在 60 秒节奏下：被冷却挡住的决策也会扣额度、涨连击 —— 是瑕疵。
在 3 秒节奏下：**同一份决策每秒算一次、额度每秒扣一次、连击每秒涨一次** →
`MAX_DIRECTION_STREAK=12` 会在 **~40 秒**触发熔断，日额度 **20 倍速**烧完。

**决策**：

1. `screen()` 移到「确定要写」之后、`PUT` 之前；**一次真实写入记一次账**。
2. `MAX_DIRECTION_STREAK` 改成时间窗：**最近 10 分钟内 12 次同向抬价** → 熔断 30 分钟。
   （即 Q4 的决定；实现是给每个模型存写入时间戳序列，而不是一个计数器。）
3. 日额度语义不变（按"格"累计），但只在真写时扣。
4. `control.decide()` 一行都不改 —— 它是纯函数，这次不动它。

### 行表（RowBook）

现在 `self.last` 由 `run()` 整体重建；删掉整轮后必须改成**持续维护**：

| 时机 | 更新哪些字段 |
|---|---|
| 启动第一次 | 跑一次 `Engine.run(live=False)`（只读、零副作用）拿全量行 |
| catalog 拍 | 市场字段（沿用现有 `_refresh_desk`） |
| mine 拍 | `myPctOff` / `myPrice`（沿用现有 `_patch_my_prices`） |
| 决策 | 决策字段 / 原因 / 目标价 / 动作 |
| 写入成功 | `myPctOff` / `myPrice` / `prevPctOff` / `written` |
| 停售恢复 | `modelEnabled` / 清空停售字段 |

**同一份投影**：仍然是 `rowview.project(result)`，行契约不变（`pauseBlocked` 已在 5.9.3 加上）。

### 被删掉的东西（删干净，不留两条路）

| 删除 | 原因 |
|---|---|
| `_auto_loop()` | 60 秒周期的载体 |
| `_pause_loop()` + `PAUSE_PROBE=20s` | 停售判定并入 catalog 拍 |
| 整轮里的 `catalog` / `pool` / `asks` 读 | desk 已经读了，重复 |
| `interval_seconds` 驱动行为 | 保留字段做兼容，不再决定节奏 |

**保留**：`Engine.run()`（刷新 / 试算 / 手动跑一轮，用户显式操作）、全部决策代码、`safety`、`pause`、`rowview`。

---

## 预算重算

| 项 | 改造前 | 改造后 |
|---|---|---|
| catalog（desk） | 15~17 | 15~17 |
| mine（pool + 3 asks） | 30~34 | 30~34 |
| accounts | 4 | 4 |
| 整轮读 | 11~17 | **0** |
| 停售探测 | 3 | **0** |
| ledger（新） | 0（并在整轮里） | **2** |
| 回读校验 | 0~1 | 0~1（合并后不变） |
| **合计** | **63~75（~68）** | **51~58（~54）** |
| **写价余量** | ~22 | **~36** |

> 结论：改造后**每分钟还少用 ~14 次请求**，写价余量从 22 涨到 36 —— 足够支撑"事件驱动"的写入频率。

---

## 不变式

沿用 `core-logic.md` §9 全部，本次新增/强调：

| # | 不变量 | 谁来保证 |
|---|---|---|
| **I-A** | 决策只吃当拍数据；超 60 秒不动 | `DECISION_FRESH_SECONDS` 闸（保留） |
| **I-B** | 价格只由档位锚点决定；`control.decide()` 是唯一决策入口 | 只有 `Engine._handle_row` 调用它 |
| **I-C** | 市场主力档里没有我（含最近写过的价） | `also_mine` + `market.drop_my_stale`（保留），且 in-flight 门限制写入频率 |
| **I-D** | 抬价只过 `safety.screen()` | Writer 是唯一写入口 |
| **I-E** | 演练/刷新零副作用 | 现有 `test_freshness.py` |
| **I-F** | 请求总数 ≤ `max_requests_per_minute` | `RateLimiter.wait()`（不按 `remaining()` 砍） |
| **I-G** | 停售模型不写价；`blocked` 不自动重试 | `pause.py` |
| **I-H** | 开关关闭时走**原来的代码路径** | 两条路都保留，默认关 |
| **I-I** | `screen()` 只在真写前调用，一次写入记一次账 | Writer |
| **I-J** | `estimate.update()` 只在有新成交时调用 | Feed/Engine |
| **I-K** | 写入幂等：目标 == 当前价 → 不发请求 | Writer |

---

## 影响面（文件级）

| 文件 | 改动 | 风险 |
|---|---|---|
| `inferhub_pricer/feed.py`（新） | 快照装配 + 变更集 + ledger 脉冲 | 低（纯逻辑，可单测） |
| `inferhub_pricer/writer.py`（新） | 写队列：合并 / in-flight 门 / 并发 / 校验合并 | **中**（并发 + 状态落盘） |
| `inferhub_pricer/rows.py`（新） | RowBook：行表增量维护 | 中（契约一致性） |
| `inferhub_pricer/engine.py` | 拆出 `tick(snapshot)`；`run()` 复用它；`screen()` 移到写前 | **高** |
| `inferhub_pricer/safety.py` | streak 改时间窗；暴露"只在下发前记账"的接口 | **高**（钱相关） |
| `inferhub_pricer/webapp.py` | 删 `_auto_loop`/`_pause_loop`；接 feed+engine+writer；`status` 字段 | 中 |
| `inferhub_pricer/params.py` | 新增 `realtime_repricing`（bool，默认 false） | 低 |
| `web/src/...` | 状态条：`nextRunIn` → 「实时 · 最近决策 X 秒前」 | 低（必须改，否则倒计时永远 0） |
| `docs/core-logic.md` | §1 改成"一拍"流程；§9 加 I-I/I-J/I-K | 必做 |
| `tests/` | 见下 | — |

---

## 分步落地（每步独立可上线、可回滚）

| 步 | 内容 | 为什么先做它 | 验收 |
|---|---|---|---|
| **S1** | 抽 `RowBook`，`run()` 用它重建行表 | 纯搬家，行为不变 | 481 项全绿（逐字节比行快照） |
| **S2** | 抽 `Writer`（合并 + in-flight + 校验合并），仍由 `run()` 驱动 | 把"写"从 `_flush_writes` 里独立出来 | 481 + 新增写队列单测；线上行为不变 |
| **S3** | `screen()` 移到写前 + 估算层分离 | **修的是一个既有缺陷**（冷却中仍扣额度/涨连击），与节奏无关 | 新增 safety 测试：被冷却挡住的决策不扣额度 |
| **S4** | `Engine.tick(snapshot)`（用 feed 快照驱动），开关默认关 | 决策等价性的验证点 | 回放测试：与 `run()` 逐模型一致 |
| **S5** | 开关打开：desk 拍驱动 tick；停 `_auto_loop` / `_pause_loop`；上 ledger 脉冲 | 真正的切换 | 线上 dry-run 观察 30 分钟 → 实盘 |
| **S6** | 删死代码 + 文档 + CHANGELOG | 收尾 | 全绿 + `architecture` 检查 |

**每步都要求**：`python -m unittest discover -s tests -t .` 全绿 + `python -m inferhub_pricer.cli --selftest` 全通过
+ 动了前端就 `npm run build`。

---

## 回滚

```powershell
# 开关关掉 = 回到 60 秒整轮（代码两条路都在，不是"降级模式"）
# 配置里 realtime_repricing=false → _auto_loop 启动，Engine.tick 不被调用
```

镜像级回滚仍是标准三步：`docker tag inferhub-pricer:prev inferhub-pricer:latest && docker compose up -d`。

---

## 后果与代价（如实记录）

| 项 | 代价 | 是否可以接受 |
|---|---|---|
| 每拍全量重算 51 个模型 | CPU ~5~15ms/拍（3s 一拍） | 可以（<0.5% 单核） |
| 决策日志量 | 若每拍都记 = 6 万行/小时 | **必须只在"结果变化"时记 decision**，否则日志爆炸 |
| 状态落盘 | 每拍都 `save_state()` 会锁竞争 | 只在真写/新成交/停售变化时落盘 |
| 前端 | `nextRunIn` 失去意义 | 改成「实时 · 最近决策 X 秒前」 |
| 观测 | 需要新增"触发→写入"延迟埋点 | 必做（AC1） |

---

## 评审结论（S3，红队逐条）

### 结论一句话

**架构方向成立，但 8 个问题里 1 个是设计错误（in-flight 门）、5 处必须收紧，否则上线当天就会出事故。**

### 逐条

| # | 问题 | 结论 | 处理 |
|---|---|---|---|
| **1** | `_handle_row` 的副作用在 3 秒节奏下会怎样 | **5 处会失控**，见下表 | 必须逐条收紧（列为 S4 前置） |
| **2** | in-flight 30 秒与 35 秒节拍冲突吗 | **不冲突，但原设计是错的**：`/asks` 立即反映，不能当确认信号 | 改为**纯时间窗 + 校验失败提前解禁**（已改 ADR） |
| **3** | 停售模型每拍重算会不会刷屏 | 主体安全（纯读）；但 `_resume_decision()` 失败路径会**每拍重试一次恢复请求** | 恢复失败加退避（1 → 2 → 4 拍，最多 8 拍），`blocked` 仍然永久停止 |
| **4** | 成交 30 秒够不够 | **够**。`sales_rate` 是 30 分钟窗口的统计量，15 秒与 30 秒的差别不影响定价 | 保持 30s（+2/分钟）；预算有余量，真需要再降到 15s |
| **5** | 8 条并发写 + `save_state()` 的锁 | **不能"每线程各自写状态"** | **HTTP 并发、状态串行**：worker 只负责 PUT，结果回到 writer 线程统一改 state / 落盘（零锁） |
| **6** | 开关切换时的在途写 | 会丢/重 | **先 drain 再交接**：`realtime_repricing` 变更在**拍边界**生效；writer 把队列写完才交回 `_auto_loop` |
| **7** | 校验合并 5 秒会不会多写一次 | 不会多写（in-flight 门挡着），但**可能反复重试** | 每模型 **60 秒内最多重试 2 次**；第 3 次置 `verify_fail` 等人工 |
| **8** | 埋点放哪 | 必须放在 **feed 侧**，不能放"决策→请求" | 每模型记 `facts_changed_at`（决策相关签名变化的时刻）；AC1 = `write_at - facts_changed_at` |

### 第 1 条的副作用清单（这是本次最容易漏的地方）

| 调用 | 现在的行为 | 3 秒节奏下的后果 | 处理 |
|---|---|---|---|
| `log.decision()` | 每模型每轮 1 行 | 51 × 20 = **~6 万行/小时**（今天 3 千） | 只在**决策结果变化**时记（签名：action + reason + target + myPctOff + halted） |
| `_webhook()` | **真发 HTTP POST** | 持续砸价的模型会**每 3 秒发一条** | 只在签名变化时发；同一模型 10 分钟内最多 1 条 |
| `store.put_estimate()` | 每模型每轮 1 次 | 同一份 `window_sales` 被反复 EWMA → `rate` / `ph_var` 失真 | **只在 `new_sales > 0` 或首次出现时调用**（I-J） |
| `safety.screen()` | 每模型每轮 1 次，**每次扣额度 + 涨连击** | 40 秒触发熔断、日额度 20 倍速烧完 | **移到写入前**，一次真写记一次账（I-I） |
| `store.prune()` | 只在 `run()` 里 | 实时模式下**手动锁永不过期** | 搬到 Housekeeper（每 5 分钟） |

### 评审额外发现（架构里没写的）

| # | 发现 | 影响 | 处理 |
|---|---|---|---|
| **9** | 收入速率有**两个 owner**：`refresh_mine`（`income_mod.advance`）和 `run()`（`_income_delta` + `state["income"]`） | 两边同时推进 → 窗口起点被反复覆盖，速率忽大忽小 | 实时模式下 `refresh_mine` 是唯一 owner；`run()` 只在"手动跑一轮"时用 |
| **10** | `manual_ask()` 直接 PUT + `put_model` + `put_manual`，绕过了 Writer | Writer 的 in-flight 状态与真实不符 → 可能立刻覆盖你手定的价 | **Writer 成为唯一写入口**；`manual_ask` 也走它（带 `force` 标记） |
| **11** | `verify_key()` 每轮调一次 | 实时模式下不需要（也不该）每拍调 | 只在启动与配置变更时调 |
| **12** | 停售"恢复"目前会 `start_run(live=True)` 触发整轮 | 整轮删掉后没有落点 | 改成"标脏 + 下一拍自然定价" |

### 评审给出的 gate（不过不进编码）

1. in-flight 门按"时间窗 + 校验失败解禁"实现（不是 `/asks` 确认）。
2. 5 处副作用各自有确定归属，且有单测（尤其 `screen()` 不再被冷却前的决策调用）。
3. 写入路径**只有一个**（Writer），`manual_ask` 也走它。
4. 收入速率 **只有一个** owner。
5. 开关切换有 drain 语义，且切换点在拍边界。

> 评审的结论改变了实施顺序：**S3（screen 重排 + 估算分离）必须提到 S1 之前**，
> 因为它是既有缺陷，且在旧节奏下就能独立验证（不依赖实时模式），风险最低、收益最直接。
> 修正后的顺序：**S0' screen/估算/副作用收紧 → S1 RowBook → S2 Writer → S3 tick → S4 切换 → S5 删码**。

---

## 实施记录（5.10.0）

按上面的顺序落地，实际拆成五个模块（`feed` / `pricing` / `writer` / `session` / `engine` 门面）。

**与本文档不同的三处（都是实施中发现的、更保守的选择）：**

| # | 原设计 | 实际 | 为什么 |
|---|---|---|---|
| 1 | 「目标==当前价就不发」对所有模式生效 | 只在 `Policy.dedupe_writes` 为真（实时模式）时生效 | 整轮模式必须行为逐字节不变（I-H）；481 项老测试一条没改 |
| 2 | 行表由独立的 `RowBook` 模块托管 | 沿用 `webapp` 的行表，`session` 每拍整体交出投影好的行 | 行表有 6 处调用点、43 项接口测试；为这次变更重写它属于扩大爆炸半径 |
| 3 | `Engine.run()` 与 `session` 各自采集 | 两者都走 `feed`（`collect` / 三个独立入口） | 单一实现 |

**新增的边界（本文档没写但要记住）：**

- `safety.screen()` 现在**只在 `pricing._gate()` 里、且只在"确定要写"之后**被调用。
  这是 I-I 的实现位置，改动它会直接导致熔断提前 / 额度双扣。
- `Pricing.resume()` 对失败退避 60 秒（`RESUME_BACKOFF_SECONDS`）：实时模式一拍 3 秒，
  不退避就是每拍打一次必然失败的请求。
- `session` 的 `lock` 与控制台的「跑一轮」互斥：同一份 `state` 只有一个写者。

**验收（本地，2026-11-28）：**

```
python -m unittest discover -s tests -t .        500 项全绿（481 + 19 新增）
python -m inferhub_pricer.cli --selftest          全部通过
cd web && npm run build                           tsc -b + vite 通过
55 个模型一拍（含决策）                            5.4ms（10 拍中位数）
```

