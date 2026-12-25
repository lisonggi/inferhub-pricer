# AGENTS.md —— 给「改这个仓库的人 / AI」的约定 + 交接手册

> 这份文件是**硬约定**，也是**交接文档**（换机 / 重装系统 / 新会话都从这里开始）。
> 改代码前先读完，尤其是「铁律」和「提交流程」。
> 与其相信直觉，不如相信这里记录的**实测结论**：这个平台的很多字段名是骗人的。

---

## 0. 交接：重装系统 / 换机之后怎么恢复（先读这一节）

这个项目只有**三样东西**不能丢：

| 东西 | 内容 | 丢了会怎样 |
|---|---|---|
| **GitHub 仓库**（可见性会变：2026-11-29 起一度 public，2026-11-30 实测又是 private） | `git@github.com:lisonggi/inferhub-pricer.git`，`main`，最新 tag 见 `CHANGELOG.md` 顶部 | 代码全丢（本机唯一副本） |
| **服务器** | 本机 ssh 别名 `srv`（真实 IP 只写在 `~/.ssh/config`，**不进仓库**），`/opt/inferhub-pricer` | 线上停摆（但容器 `restart=unless-stopped`，服务器自己重启会回来） |
| **两把钥匙** | ① SSH 私钥 `~/.ssh/id_rsa` ② 平台 API key（在服务器 `/data/config.json`） | 进不去服务器 / 引擎改不了价 |

**线上不需要重装**：配置与状态都在服务器的 `/opt/inferhub-pricer/data`（见 §10）。
重装本机只是恢复「改代码 + 发版」的能力。

### 恢复步骤（约 15 分钟）

```powershell
# 1) 装：Python >=3.10、Node >=20、Git、OpenCode
python --version; node --version; git --version

# 2) 造 SSH key，公钥加两处：GitHub → Settings → SSH and GPG keys；服务器的 /root/.ssh/authorized_keys
ssh-keygen -t ed25519 -C "song"
ssh srv         # 进不去就看下面的"进不去服务器"兜底

# 3) 在 ~/.ssh/config 里加 §10.1 那段（Host srv），否则 ssh srv 不认

# 4) 克隆 + 构建 + 自检
git clone git@github.com:lisonggi/inferhub-pricer.git
cd inferhub-pricer/web; npm ci; npm run build; cd ..
python scripts/check.py --web                 # 语法 + 单测（708 条）+ 决策自检 + 前端构建
```

**本机还要重建的东西（脚本已经备份在 `deploy/local/`，见那里的 README）**：

- `~/.config/opencode/bin/cmdwrap.ps1` —— 本机铁律「**所有命令一律走 cmdwrap**」用的包装器。
  仓库里有一份拷贝：`deploy/local/cmdwrap.ps1`，拷回那个路径即可。
  **不恢复它，长命令会把 AI 会话卡死**（输出完但管道不 EOF）；全局规则那段文字也照 README 抄回去。
- 想在本机跑一份自己的控制台：`cp config.example.json config.json`，填 API key，
  `python -m inferhub_pricer.webapp --port 8787`（**默认演练模式**，不会动真价）。

**进不去服务器时的兜底**：用 VPS 服务商的网页控制台 / VNC 登进去，
把新公钥追加到 `/root/.ssh/authorized_keys`；旧机器上的私钥随重装一起没了，这是唯一入口。
控制台密码和 API key 都是**可重置**的，不用找回（见 §10.4）。

---

## 1. 这是什么

InferHub（inferhub.dev）的**自动比价 / 调价系统**：

- **Python 引擎**：每轮读取公开市场 + 我的报价 → 决定要不要动价 → 通过管理 API 下发
- **React 控制台**：以「折扣百分比（pctOff）」为主视角，实时 SSE 推送
- 唯一写入动作：`PUT /publisher/upstreams/{slug}/asks/{modelId}`，body 只有一个 `pctOff`

```
挂单价 = 官方价 × (1 − pctOff / 100)          # pctOff 越大 = 越便宜
pctOff ∈ [50.0, 99.9]，步进 0.1（平台最小格）
```

当前线上（2026-11-30）：**v6.1.0**，51 个模型 / 2 个平台（`codebuddy-cn` 23、`opencode-go` 28），
策略=主力档·同价·折扣，实盘，实时定价（3~4 秒一拍），自动跑。细节见 §11。

---

## 2. 铁律（违反会亏钱或泄露凭据）

### 2.1 撮合簿里"我"的处理：只做一个减法，绝不参与定价

**"我有几个账号"不决定挂多少钱。** 决定挂多少钱的只有两样：用户的手动价 / 策略组合 + 对手簿。
但平台把**我的每个在架账号都算一个卖家**，所以算主力档之前必须把我从簿里扣掉 ——
否则主力档就是我自己（→ 永远"已对齐"，或压价档追着自己的影子一路下滑）。

| 字段 / 接口 | 真相（实测） | 能不能用 |
|---|---|---|
| `enabledProviderCount` | **upstream 级**：25 个模型全返回同一个数，连图像模型都一样 | ❌ 不能当"这个模型有几个账号" |
| `totalProviderCount` | 同上，upstream 级 | ❌ 同上 |
| `/publisher/providers/{id}/asks` 的 `totalTokenRequests` | 账号**生命周期累计**值，卖过 ≠ 现在有额度 | ❌ 不能当有效供给 |
| **`/publisher/pool` 的 `routable`** | 此刻能接单的我的账号数（实时） | ✅ **只用于一个减法**：把我从簿里扣掉；界面上显示成「账号池 · 在售」（展示，不参与定价） |
| `/publisher/providers` 的账号行 | 每个账号的 key 状态 / 额度读数 / 冷却与耗尽时间 | ✅ **只做展示**（账号池信息条：总共/在售/冷却/失效/耗尽 的剩余积分与解冻时间） |
| `/catalog` 的 `pricePointsIn` | `[[价位, 卖家数]]`，平台把**我的每个账号**也算一家 | ✅ 市场阶梯（不能去重） |
| `/market` 的 `minAskIn` / `asks` 行的 `cheapestActivePct` | 全市场最便宜的挂单 —— 实测**就是我自己** | ❌ 自指，不能当参照 |
| `asks` 行的 `avgPriceIn` | 跨 upstream 的成交均价（折算 pctOff 73~97） | ❌ 与同 upstream 的挂单簇差 5~20pp |

**扣自己的规则（唯一实现：`market.minus_me`）**：

```
对手簿 = 簿 − 一整份挂单，k = **在售账号数**（`/publisher/pool` 的 `routable`，界面「在售」）
        **只扣一档**：现价那一档装得下 k 家才算我的整块，多出来的是同价对手。
        现价那一档的家数 < k（这个模型只挂出去一部分号）→ 拆不开，**整档当成我的扣**
        （方向是主力档往上移 = 抬价，不亏钱；反过来就跟着自己的影子往下让）
        `mine_published=False`（刚写完 ≤90 秒、那一档没涨）→ 先扣旧价那一档，现价那档一家不动
        （这个"涨了没有"的判据**只在 settle 窗口里用**：隔久了档位人数被对手进出磨平，
        在售只有 1~2 个号时任何档都"装得下我"，会去扣对手的聚集档）
        settle（刚改完价 ≤90 秒）只加一条：**现价那一档已经装得下我**、另一档家数在
        [k, 1.5×k] 时补扣一份（那才是"同一块挂单被平台挂了两份"）
读不到在售数 -> 按 pool.total；两个都不知道才扣 1 家（宁可多扣，也不能把自己的挂单当对手）
在售 = 0 但簿里却有"我现价"那一档 -> 那不可能是我（一个号都接不了单），只扣 1 家
        （否则会拿账号总数把对手的聚集档整档抹掉：2026-12-04 主力档 88% -> 50%）
额度抽干时平台不发布新价 -> 簿里那一档是我上一轮的价：按"最近写过的价 + 家数≤我的账号总数
+ 家数≥我整块的一半 + 最多只丢最接近的一档"认出来剔掉（`market.drop_my_stale`），否则主力档就是我自己的旧价。
⚠ 不能只按"≤我的账号总数"就把 recent 里**所有**匹配档都删掉：对手站在我的历史价上很常见，
2026-12-15 线上 `deepseek-v4.1-flash` 就把 85%（97 家）误删了，主力掉到 71.3%
⚠ 在售数 k 与簿里我这一档的家数会差一两家（账号池 10 秒刷、撮合簿 40~60 秒刷）：差 2% 以内
仍算我的块（`sensing.MY_BLOCK_TOLERANCE_PCT`）。否则刚写完价时认不出自己 -> 主力档=我的价
->「压价」每拍 -0.1（2026-12-15 线上 k=359、簿里 358）
⚠ 现价那一档在簿里但 `minus_me` 没扣到我（`removed==0`）时，它可能只是同价对手；我的旧块
可能还在别的价位 —— `drop_my_stale` 要继续找旧块，但**现价那一档永远不删**
   ⚠ 只在 `minus_me` **一档都没认出来**（`removed == 0`）时才猜。它已经把我这一块扣掉了
   时，剩下的就是对手 —— 对手站在我上一轮的价上很常见（跟价机器人），再剔一档就把对手
   整档抹掉（2026-12-10 线上 `cbcn/glm-5.2`：135 − 85(我) − 50(对手) = 0，界面"对手 0 家"，
   判据 `tests/test_book.py::TestStaleMemoryNeverEatsOpponents`）
```

**为什么 k 就是在售数，不再按模型实测**（2026-12-04 用户拍板）：

平台确实没有按模型的账号数字段（`enabledProviderCount` 是 upstream 级的，所有模型同一个数；
逐账号 `/publisher/providers/{id}/asks` 全部 `available`）。2026-12-02 试过"搬到空价位数一遍"
（22 个模型 = 在售数，`kimi-k3.1-pro` 只有 248/297，每个模型都不同），但那个测量
**不准确也不实时**：搬家是分批上簿、账号天天变、还要真的改价两次。用户结论：
**去掉实测，用在售数** —— 宁可少算几家对手（抬价方向），也不用一个会漂的数。

在售数（`routable`）是平台自己算的"这个号此刻能接单"，**10 秒读一次**（`session.POOL_EVERY`）：
它是扣自己用的 k，也是界面「在售」—— 决策与界面同一份读数。
（2026-12-07 线上教训：**每拍**读 = 20 次/分钟，把账号的共享桶顶满，平台回 429、
传输层退避几十秒，数据反而旧 16~20 秒 —— 宁可 10 秒一次。）
若某个模型只挂出去一部分号，`那一档 < 在售数`，此时**整档当我的**（`sensing.build`），
界面上「同价对手」显示「—」（拆不开就不编数）。

⚠ **"装得下我"≠"就是我"**（2026-12-02 线上：主力档 67.8% ↔ 50.1% 16 秒一个来回）。
现价那一档本来就可能有一批同价对手、人数正好比我的号数多一点：实测
`67.8%×301`（全是对手）而我 299 个号还在 `50.1%×444` 里 —— 簿没刷新，301 被当成我的扣掉
299 家，主力档就跳到旧价上。判据是**写之前那一档有几家**（`ModelRecord.tier`，写价时记下）：
涨了 ≈ 一个整块 = 挂上了；没涨 = 还是那批对手。`minus_me(mine_published=False)` 先看旧价、
现价那档一家不动。判据：`tests/test_book.py::TestBookLagOneStep`。

⚠ **"每档都扣"是错的**（2026-11-30 线上事故）：我 199 个号在 86.3%，而旧价 50.0%
那一档其实**全是对手**（364 家）。旧实现给两档各扣一份（removed=398），把 199 个对手
抹掉，主力档从 86.3% 跳到 50.0%，引擎"抬价"到平台允许的最贵价，下一拍再让回来 ——
两分钟一个 36pp 的来回，用户看到的就是"价格乱跳"。判据：`tests/test_book.py::
TestSettleWindowDoesNotFlip::test_a_fat_opponent_cluster_is_never_deducted`。

⚠ **`cheapestActivePct` 只能剔"零星死挂单"**：它的单位是"官方价的百分之几"（86.3% 折扣
= 13.7），字段本身会抽风（2026-11-30 从 14 跳到 50）。所以 `market.drop_stale` 只剔
最便宜那几档里**累计不超过全簿 5%** 的，而且 `sensing.build` 还有一道闸：剔之前后
主力档如果挪了 2.5pp 以上，整份剔掉的结果作废（字段说的不是这本簿）。

⚠ **现价优先**（2026-11-29 事故）：稳定状态下旧价那几档其实**全是对手**，
按旧价扣会把额度吃光、我自己现价那一档一个没扣 —— 界面"主力 71 家"里 53 家是我。
现在只扣**现价那一档**（装得下 k 家时），旧价那几档只在刚写完 ≤90 秒的 settle 窗口里看一眼。
判据：`sensing.build(mine_age=...)`，`pricing` 用 `now - prev_rec.since` 算；
停售行（`market_snapshot`）也必须扣我。

实测校验（2026-11-22 03:50 UTC，`codebuddy-cn`）：`routable = 44`，而 20 多个模型里
"我这一档"的家数正好是 44（`glm-5.3` 只有 1 个号在架所以是 1）→ 两个数是同一个东西，
在售数就是我在簿里的家数。

**三种扣法都试过，只有一种能用**（`tests/test_book.py` 钉着）：

| 做法 | 结果 |
|---|---|
| 扣 `k` 家 | ✅ 五档一轮收敛 |
| 扣 1 家（"我在簿里算一个卖家"） | ❌ 我当最便宜时主力档 = 我的价 → 永远不动 |
| 整档删掉 | ❌ 与别人同价时整档消失 → 每轮 0.1pp 来回（85.3 ↔ 85.2） |

`state["supply"]` 这个键名**保留**（成交流水住在这里，改名字会让水位归零重复计数），
`Store.prune()` 会把老版本留下的 `slots/swap/zero/nobook` 一并清掉。

### 2.2 定价规则（用户定的，别自作聪明改）

> 用户明确要求：**不要搞那么多策略**，要**全自动、智能精准**，而且**设置越少越好**。
> 所以策略写死在 `control.py`（只负责拿到的组合怎么算锚点），参数里不许再出现
> "要不要压价 / 让多少 / 同价容差 / 防抖死区 / 目标利用率 / 观察窗口 / 额度不足不压价"
> 这类旋钮。条件策略是另一份显式规则表（`strategy_rules.py`，界面弹窗管理），不是参数旋钮。
> 判据一律是**两个实测数比大小**。

分层（v3 起，依赖只能向下，禁止跨层反向调用）：

```
sensing   平台数据 -> ModelFacts      只读、只算事实（扣掉我 + 剔恶意竞价后的对手簿）
estimate  事实 -> 在线统计量          分桶 EWMA / Page-Hinkley（只解释行情，不决定价格）
control   事实+估计 -> 结论           纯函数，六道门，先护栏后赚钱
safety    结论 -> 允许/拦下           动作屏蔽 + 熔断（我们自己的 bug 的最后一道闸）
```

> `safety` 的「价格异常」只拦**算错**：**抬价**不算（不亏钱）、被你自己设的折扣范围
> 夹到边界的价（`capped` / `range_clamped`）也不算 —— 那是人的配置。
> 2026-12-01 线上：范围设成 90~99、平台价 83.3，引擎把它收进区间到 90，
> 90 比最便宜档深 6.7pp，被判成异常，价格永远收不进区间。
>
> 两个标记别混：`capped`（「封顶」）**只表示顶到最高折扣 / 绝对底价那一端**；
> 顶到最低折扣（最贵那一端）是 `range_clamped`，界面文案写「已经是你允许的最贵价」，
> 不能写"已经到最高折扣"（不然用户去放宽最高折扣，怎么点都没用）。


决策规则是一条**六道门**的链（**顺序不能改**，完整版 + 状态表见 `docs/core-logic.md`）：

```
1  缺官方价   算不出折扣                                  -> skip
2  没上架     ask=0（我没定价）                            -> skip，永不主动上架
3  整本簿砸价 对手簿空、且整本低于砸价线                    -> 不跟
4  没对手     对手簿是空的                                 -> 设到该模型生效的最低折扣（全局/单模型/平台最贵取最贵，不是固定 50）
5  手动价     用户手动定过价，且还在有效期内              -> 不动（你的价最高优先）
6  策略组合   条件策略命中哪条 / 没命中用默认「基准 × 动作 × 幅度」 -> 改价 / 已对齐
```

> v5 删掉了原来的第 4 道「我没额度（routable<=0）-> 不动」：账号有没有额度是平台侧的事，
> 与"该挂多少钱"无关；额度回来时价格已经是对的。
>
> v7 删掉了 AI 决策整层（`ai.py` / `ai_*` 参数 / Planner）：定价只有手动价和策略组合两个来源。

**优先级（用户定死）：手动 > 范围 > 策略。** 手动价在有效期内覆盖一切（连折扣范围都不夹它）；
折扣范围只夹策略算出来的落点；策略只决定"该往哪个真实档位对齐"。
其余全是护栏（绝对底价 / 防砸价 / 熔断 / 数据新鲜度）。

**策略组合 = 基准 × 动作 × 幅度**（`strategy_target` / `strategy_action` / `strategy_unit`）：

```
基准  high = 最贵档（对手价格最高、折扣最小）  ref = 主力档  low = 最便宜档（对手价格最低、折扣最大）
动作  raise = 抬价（更贵一格，折扣 −0.1）      match = 同价  cut = 压价（更便宜一格，折扣 +0.1）
幅度  pct = 0.1pp（固定 0.1 个百分点）          tier = 相邻档（市场相邻真实档位；隔 >5pp 退回 0.1pp）
```

⚠ **方向一律按价格说并标出折扣方向**：抬价 = 更贵（折扣变小）；压价 = 更便宜（折扣变大）。
旧词「让价 / 最高价 / 最低价 / 挡位」已淘汰（`tests/test_terms.py` 的 BANNED 钉着，界面/后端文案/注释里都不许出现）。
⚠ **压价** 按设置便宜一格；即使市场最便宜档就在我的价上也照样压（2026-12-14 用户拍板，
不再有「不领跌」拦着）。"别拿自己当影子"由 `market.minus_me` 保证。
档距由市场决定（线上同一天：cbcn 相邻档 0.2~1pp，ocg 能差 15pp），`tier` 落在真实档上；
没有相邻档、或最近的档位隔着超过 `TIER_MAX_GAP_PP`(5pp) 时退回 0.1pp。僵尸档不算真实档（`_ladder` 用 `facts.clean_book`）。

**条件策略（`cfg.strategy_rules`，v7.4）**：按对手行情自动切换策略组合。
每条规则 = `when{market: low|ref|high, op: gt|gte|lt|lte|eq|between, value|min|max}` +
`then{target, action, unit}`；阈值是**折扣 %**（pctOff，数值越大越便宜，50.0~99.9）。
- **规则按列表从上到下，第一条命中生效**；都没命中用**默认组合**；同档位区间重叠只提示优先级，不报错；
- **作用域优先级：模型 > 平台 > 全局**。默认组合：`strategy_rules.model_default[模型]` >
  `upstream_strategy[slug]` > `strategy_target/action/unit`；规则：`strategy_rules.models[模型]` >
  `upstreams[slug]` > `global`（某一层写了 key 哪怕 `[]` 就不继承上级规则）；
- 解析唯一实现 `strategy.resolve_for(cfg, slug, model_key, control.market_pcts(facts))`；
  `pricing.evaluate` 先解析组合再 `p.update(combo)` 交给 `control.decide`（控制层不知道规则）；
- 决策行带 `strategySource`（model/upstream/global）与 `strategyRule`（命中的第几条，空=默认）；
- 界面：状态条「条件策略」弹窗（`StrategyDialog.tsx`），按 全局 / 平台 / 模型 编辑；
  接口 `GET /api/strategies`、`POST /api/strategies/save`（`inherit=true` 清除这一层单独设置）。
- 改规则/改默认组合也 bump `strategy_rev`，但**不解锁手动价**。

**只有这一个自动价格来源。** 历史包袱（试价 → 回撤 / 恢复到合理价 / 同步市场价）
**整层删除**：它是第二个价格来源，和策略锚点互相覆盖，线上表现为 20 分钟一次的极限环。
**想换价位就换组合**，别再加"卖不动就自动试一格 / 回撤 / 同步市场"这类规则。

**换策略 = 一条新指令（但不动手动价）**：`state.meta.strategy_rev` +1。
用版本号而不是比字符串：切走再切回来、同一组合再点一次，都是"重新开始"的意思。
**换策略不会解锁手动价** —— 手动 > 范围 > 策略；要提前恢复策略，行上点「解锁」。

**每个平台 / 模型可以各设各的策略**（默认组合：`cfg.upstream_strategy = {slug: "基准:动作:幅度"}`、
`strategy_rules.model_default`；条件规则：`strategy_rules.upstreams` / `.models`，界面顶部
切平台就只改那个平台的默认组合，规则在「条件策略」弹窗里按作用域设）。我是多平台账号（`codebuddy-cn` 156 个号、
`opencode-go` 1 个号），两边的对手簿和体量完全不同 —— 一个平台设成「压价」不该把另一个也带下去。规则只有一份：
`strategy.resolve_for`（定价）+ `strategy.adopt`（记录默认组合变化）。

⚠ **「全部」= 真的全部**：不选平台点组合时，除了改全局三个值，还要**清空
`upstream_strategy`**。否则单独设过组合的平台会继续按自己的跑。

⚠ **最高折扣是护栏，不是价格指令**：它只会把价格**往贵的方向夹**（`max_pct_off` 是
"最多让到哪"，越小越贵）。两个坑都在 `control.decide` 第 6 道门里：

- 锚点等于我的价时也必须过一遍护栏。以前直接 `hold_at_target`，于是"一收紧最高折扣，
  价格一动不动，直到市场变了才突然跳一格"，取消后也不会自己回去。
- 夹住的目标要标 `capped=True`（界面「封顶」），别让人以为这是策略组合算出来的价。

**为什么"降价"要穿过整条链、抬价却默认放行**：边际成本≈0，降价只有在产能闲置时才有
意义；而体量不对称（用户实测：我 71 家 vs 对手 4 家）时，每让 0.1pp 我损失 71 份利润率、
对手只损失 4 份 —— 价格战对我是**不对称亏损**。主导厂商模型说得很清楚：大供给方是
价格制定者。跟着小体量对手降价，是把利润白送。

**「不领跌」已整层移除（2026-12-14 用户拍板）。** 实测过它为什么曾经存在：我一压价，
同价档里上千个对手（很多是跟价机器人）一分钟内就同步跟下来 —— 订单没多一笔，毛利永久少
0.1pp。但用户明确要求"设置了压价就要真的压"，所以这道拦截删掉：
`control.decide` 不再有 `hold_leading` 分支，`Reason.HOLD_LEADING` / `LEAD_TOLERANCE` 一并删除。
"别拿自己当参照"仍由 `market.minus_me` 负责；恶意砸价由 `market.legit` 负责。
代价是可能变成价格战 —— 想保守就把策略设成「同价」或「抬价」。

**停售是策略，不是关机。** 对手都是自动化程序，跟我互相压价只会双输；
停售一段时间（默认 3 分钟，可设 1 / 3 / 5 分钟或"一直停"）等它们的程序把价抬回去，
再恢复竞价 —— 这才是不打无意义机器战争的打法。实现约定：

- 平台层真的关掉模型：`PATCH /publisher/upstreams/{slug}/models/{uuid}/enabled`
  （`uuid` 必须是 **upstreamCatalogModelId**，传 upstreamModelId 会 422，已实测；
  一个请求打到整条 upstream 的所有账号）
- 停售期间引擎**照样读行情、绝不写价**，并且给这个模型留一行（reason `hold_paused`），
  否则界面上它凭空消失，用户连"恢复"都没地方点
- 自动恢复两条判据：①市场主力档比停售时贵了 `pause.RECOVER_PP`(0.1pp，一格) 以上
  （对手抬回去了）；②停售时长到了。恢复时同一轮就按当前市场重新定价，不用手工设价。
  **「一直停」（`until=0`）只认手动恢复** —— ①和②都不认，市场回升也不自动开
  （2026-12-02 线上：设了一直停，25 秒后"市场回升 0.3pp"就自己解开，用户再设一次
  又解开，看起来就是"总是自动解开"；界面文案写的就是"一直停（你手动恢复）"）。
  **这条规则只有一份实现**：`inferhub_pricer/pause.py`（引擎与控制台都只调它，
  阈值随行下发给前端，前端不许自己比 0.1）
- **「不在本套餐里」是永久条件，不许每轮重试**：平台对不在套餐里的模型回
  `404 not_found: <model> is not served on a <plan> only plan account`（实测 mistral
  medium 账号上的 4 个模型）。以前引擎每轮、控制台每 20 秒各打一次接口 —— 每轮刷 4 条
  error，停售记录永远删不掉，行上一直显示「停售 · 0:00」，看起来就是卡住了。
  现在第一次失败就用 `pause.mark_not_served()` 记进 `rec.blocked`（落盘），
  `should_resume()` 之后永远返回 False，只留「立即恢复」手动那条路。
  判定认的是 **404 + "not served"**（`api.is_not_served`），不是所有 404。

**参照价必须是「市场主力档」，不是最低挂单价。** 实测踩过的坑：`cbcn/deepseek-v4-pro`
上只有 3 个散户跟我同价，而市场主力在 94.3%（178 家）/93.5%（1180 家）。拿 min() 当参照
会被这几个散户钉死在市场价的 43% 上。实现见 `market.view()`（跳过零星小档），
别改回 `min()`。

**AI 决策已整层删除（v7）。** 大模型定价（`ai_enabled` / `ai_prompt` / `ai_*` 参数 /
`ai.py` / `Planner` / `/api/ai*` 接口 / 前端 AI 开关）**全部移除**。定价只有三个来源，
按优先级：**手动价 > 折扣范围 > 策略组合**。历史教训留在这一节，但别再把它加回来：
它是第二个价格来源，会和策略锚点互相覆盖（"定了又被拉回来"）。

⚠ **"卖得动" = 市场销量的第一梯队**（用户 2026-12-01 的口径）。平台的单先给最便宜的价，
所以"位置"比"有没有出单"更重要。判据只用**我自己的实测**（`learning.py`，★ = 我卖出过的
最高小时速率）：

```
当前速率 ≥ ½ ★  → 我还在第一梯队 → 保价；量好就往更贵的真实档位抬
当前速率 << ★ 且"比我便宜"标着 压住 → 不在第一梯队 → 跟到簿里最便宜的真实档（不算领跌，可越过 3pp）
"比我便宜"标 零星（< 我号数的 1/10，或不到 3 家）→ 不跟：他们吃不下需求，跟着压价只丢利润
没人比我便宜且成交为 0 → 市场本来就没人买 → 别降价
```

⚠ **不能用平台公开的"最近成交价"判断销量在哪一档**：`/market` 的 `lastRate` 实测对不上
（同一个模型读出 97.6%，而挂单只到 82.8%；别的模型还有负折扣），`avgPriceIn` 也一样
（见 §2.1）。唯一可靠的口径是我自己的成交（`learning.py` / ledger）。

**自我学习（`learning.py`）只记事实**：我在折扣 X 上挂了多久、期间出了几单（累计差分，
重复读数不重复计数），24 小时半衰期衰减，每模型最多 12 档。它解决的是
"没成交"的分不清：市场没人买 / 我被压住 / 我太贵。**它绝不产生价格** ——
价格仍然只由手动价 / 策略组合决定。

**SOCKS5 代理**（v7）：参数 `proxy_url`（`socks5://user:pass@host:port`，也认 `socks5h://`）。
填了之后 `transport` 的所有请求（平台管理 API / 公开行情）都走它；留空 = 直连。
它只改变"怎么连"，**绝不改变定价**。

其余硬约定：

- 单模型最高出价 `model_max_pct_off`（`{"cbcn/glm-5.3": 99.9}`，支持通配符）不能删：
  有的模型本来就该打到 99.9，全局一刀切会把它卡死卖不出去
- 只有四个折扣/底价参数直接管"钱"：`max_pct_off` / `min_pct_off`（折扣范围的两端，**默认值，不在参数面板**
  —— 按模型的真实设置走「挂单决策」页的 `model_max_pct_off` / `model_min_pct_off`）、
  `min_price_pct_of_official`、`suspicious_price_pct_of_official`
- 其余算法常数（EWMA 折扣、Page-Hinkley 阈值、压价预算）都是**内部常数**，不暴露给用户；
  例外是熔断阈值 `halt_streak`（用户要求自己设：0 = 不熔断，默认 12 次 / 10 分钟窗口）

⚠ **"我占多数的档"不当主力档**（2026-11-30 用户拍板，6.2.0；门槛可配）：扣完自己以后，如果某一档
剩下的对手不够分量（默认 **不到我这份挂单的 33.3%**=`ref_min_pct_of_mine`，或 ≥`ref_min_units` 家二者其一），
这一档就不算市场
—— 拿它当主力档等于拿我自己的价当市场价，「主力·同价」永远"已对齐"，价格被自己钉在最便宜的位置。
两个门槛都在参数页可设（0 = 关闭对应条件；都为 0 = 不做这条过滤）。

线上实测（cbcn，k=199）：我 199 家 + 跟价 55 家 → 55 < 199/3 → **跳过**，主力档落到
81.4% 那一档（73 家）；而 81.4% 那一档 73 ≥ 199/3 → 算市场，我们抬上去之后**就停住**
（不会一路跳到最贵的 50.0%）。只有 1 个号的 opencode-go 完全不受影响。

这条规则是**稳定**的（不是棘轮）：落点那一档必须"对手够分量"，所以抬一次就收敛。
别把它改成"跳过我现在站的这一档"——那样每次都能再找到理由往上跳一档，一路跳到平台允许的
最贵价。

### 2.3 平台限制（写代码时必须尊重）

- 管理 API **100 次/分钟/账号**（与 MCP 共享一个桶，`/openapi.json` 口径），
  默认 `max_requests_per_minute=90`（留一点余量给控制台 / MCP）。
  **不要再用早年的 30/25**：那只是把自己卡在窗口里干等，平台并不会因此更快
- **没有批量改价接口**：写只能一个一个 PUT；但各条写入互相独立 -> **并发下发**
  （`engine._flush_writes`，默认 8 条线程）；读接口全是批量的，互不依赖的读一律并发
- 连接必须复用：`Hub` 的每个请求都走 keep-alive（`transport._via_session`，
  线程本地连接）。实测新建 TLS 0.30~0.35s、复用 0.19s；一轮十几次请求光握手就是 2 秒
- 读预算：`/market` 1 + `/catalog` 1 + `/publisher/pool` 1 + `ledger` 1~3 + `asks` 1/upstream
  —— **与模型数无关**，不要写出"每个模型一次读"的代码
- **写入不设本轮上限**：算出来的决策一律当轮下发。平台限流由 `RateLimiter.wait(n)` 自己阻塞等待，
  绝不允许写"这一轮最多改 N 个"、"剩余预算不足就顺延"这类逻辑（用户明确否掉过，见 `hold_write_cap` 已删除）
- 平台侧的天花板（改不了，别在这上面优化）：新报价 ~30 秒才被路由；公开撮合簿 40~60 秒刷新一次。
  平台**没有**每模型改价冷却（`PUT .../asks/{modelId}` 只校验 0.1 步进与 50~99.9 区间，见 `/openapi.json`）；
  **我们也不再有每模型冷却**（`cooldown_seconds_per_model` 已删除）。目标与上次写成功的价相同就不发
  （`dedupe_writes`），跟时间无关；撮合簿滞后靠"把我最近写过的价一起从簿里扣掉"处理。
- **429 是硬约束**：平台 100/分钟/账号，我们自留 90、实际跑到 ~40；一超就 `Retry-After`
  退避（`RateLimiter.penalize` 让整条管道一起退避，并临时把上限 -5、最低 30）。
  **加任何轮询前先算这笔账**，2026-12-07 就是"在售每拍读"把总量顶满，整晚退避、
  数据旧 16~20 秒。
- **平台不收的价别每拍重发**：回读不一致**第一次**允许立刻改回（平台把价重置的情况），
  连续两次就 `hold_write_rejected` 停 2 分钟（`WRITE_REJECT_BACKOFF`）——
  以前每拍重发同一个被拒的价，空写一整天还把额度顶满。
- **演练 / 实盘必须一眼可见**：启动时和每次改配置都写日志（实盘是 warn）。用户设置过
  演练，数据一迁移（`config.json` 可能是旧备份）就悄悄回到实盘 —— 2026-12-07 就这样
  自动改了一晚价；`state` / 配置变动都要能从日志事后对账。
- **平台没有推送**（`/openapi.json` 无 webhook / 无 WebSocket）。唯一的 `/market/stream`
  实测**比 REST 旧 12~30 秒**、还会重复推同一帧 —— 别用它做实时，用轮询（见下）
- **实时只做「挂单与决策」**：`/catalog`（决策用的撮合簿）**3 秒一读**，只 `rowview.patch`
  市场侧那几个键（最便宜档/档数/卖家数/主力档）；**目标价/原因/动作只由跑一轮决定**。
  全市场那页（`/v1/models`）**不后台轮询**，进页面 / 点刷新才拉。
  **分析那页**（`/api/analysis`）也不进 SSE：平台 `/publisher/analytics` 自己就缓存 ~2 分钟，
  本地再缓存 60 秒，页面只在进入 / 切窗口 / 点刷新时读（`force=1` 才绕过本地缓存）。
  它的**时间线**（`/api/analysis/timeline`）读的是决策日志（`timeline.py`，增量读当前 + `.1`），
  所以「历史」不额外打接口；日志轮转时整份重读一次，不改任何状态
  **跑一轮的节奏只由 `interval_seconds` 决定**（用户设，最低 60 秒；别在后台悄悄抢跑）
- **必须开 gzip**：`/catalog` 252KB、`/v1/models` 164KB，压完十几 KB；不开 gzip 就只能
  把轮询节奏调粗（`transport._ungzip` + 请求头 `Accept-Encoding: gzip`）
- **在售数 10 秒一刷**（`session.POOL_EVERY`；控制台 `desk-tick` 也是 10 秒一条），
  它是扣自己用的 k，也是界面上「在售」—— 决策与界面**同一份读数**。
  ⚠ 别改回"每拍读"：20 次/分钟会把账号的共享桶顶满，429 退避几十秒，数据更旧。
- **我自己的数据 15 秒一刷**（`session.ASK_EVERY`：余额 + 我的 `/asks`；控制台 `desk-tick`
  每 2 拍），余额 / 收益 / 我的报价都直接反映到状态条与行上；收入速率由同一份余额读数推进
- **账号池 5 分钟一刷**（`/publisher/providers` 逐页，一页 100 个；再按 100 个一批读
  `/publisher/providers/usage-windows`），
  聚合口径只在 `pool.py`：计数用平台 `pool` 摘要（`valid`/`routable`/`drained`），
  **剩余积分按每个账号的全部额度窗口加起来**（`usage-windows`），没读数显示 `—`，**不能当 0**。
  ⚠ 别用账号行的 `observedLimitTokens - observedUsedTokens`：那一行只带**一个**窗口
  （`observedWindow`），一个 CodeBuddy 账号实测有 19 个窗口 —— 只算一个 = 少算一大半
  （2026-12-02 线上：47 万 vs 实际 155 万，用户报的就是这个）。`/publisher/pool` 的
  `limitTokens`/`usedTokens` 是同一个偏小口径，只能当兜底。
- **挂单（ask）是 upstream 级的**：`PUT /publisher/upstreams/{slug}/asks/{modelId}`
  一次作用于这条上游的**全部账号**（抽干的账号也挂着价，只是平台不派单）。所以
  「这个模型挂了多少个号」= 上游账号数（界面「挂单 / 在售」）；`myUnits` 是决策时从撮合簿
  扣掉的家数（估计值，按在售账号数扣、受那一档家数限制），**不是**挂单账号数。
- **额度只有"账号 × 窗口"这一个口径**（`/publisher/providers/usage-windows`）：平台
  **没有**"每个账号 × 每个模型还剩多少"（额度与模型无关，per-model 只有累计已用量
  `totalPromptTokens`），也**没有**"某个模型有几个账号可用"的批量接口（`enabled` 是
  per(账号,模型)，批量接口只给账号级的 `modelCount`/`enabledModelCount`）。按模型统计
  只能逐账号调 `/publisher/providers/{id}/asks`（574 个账号 ≈ 6.5 分钟），不做实时数字 ——
  现在用「在售账号数 + `allModelsOn`」代替（实测所有账号都开着全部模型）。
  它**只是展示**（`/api/status.accounts`），绝不参与定价；**多平台必须分开显示**
  （`accounts.upstreams[]`：额度不是同一种单位，加在一起既没意义又会误导；
  决策一直按 upstream 各算各的 `routable`，`feed.upstreams` 就是这么发的）
- **收入速率只有一份实现**：`income.py` 的 `advance()`（**最近 5 分钟的滑动窗口**，每次读数都重算，
  所以点「刷新收入」一定能看到数字更新）。引擎每轮调它、`desk-tick` 每 6 秒也调它 ——
  绝不允许再写第二份公式（否则状态条和"刷新收入"会给出两个数）。
  **提现会让累计余额变小**（实测 231.47 → 1.76）：那不是"负收入"，`advance()` 会丢掉旧读数、
  从提现那一笔重开窗口（速率显示 `—`，30 秒后按新余额重算），绝不会出现 `-$0.78/秒`。
- 稳态请求量约 40 次/分钟（撮合簿 15 + 在售 6 + 我的报价 ~8 + 成交流水 ~6 +
  账号池 ~2 + 行情 2）。平台是 **100/分钟/账号、与 MCP / 同一把 key 的其它工具共用**：
  2026-12-07 我们把"在售"改成每拍读（+10/min）就撞出整晚的 429，退避期间撮合簿旧 16~20 秒。
  **加任何轮询前先算这笔账**；429 时 `RateLimiter` 会自动把上限再降 5（最低 30）。
- 实测延迟基线（同一台服务器，2026-11-28）：一轮演练 **0.9s**（旧版 3.2s），
  24 个模型全量改价 **~1s**（旧版 ~6s）。改完这一块务必重新量，别让本地 CPU 空转回来
  （踩过的坑：演练逐行 `copy.deepcopy(整份 state)`，一行 67ms，24 行就是 1.5 秒）

### 2.4 凭据与数据

- `config.json`（含真实 API key）、`state.json`、`*.log.jsonl`、`account_pool.json`、`external_api.json`（外部 API Key / 默认代理，权限 0600）**绝不入库**（见 `.gitignore`）
- 一次性的探测/调试脚本**用完就删**，不要 `git add`（`.gitignore` 已挡 `_*.py` / `_*.sh` / `_*.txt`）
- 日志/接口返回里**不要**打印 key、email、cookie
- 控制台默认只绑 `127.0.0.1`；绑非本机地址时强制 token
- 这个仓库**公开过一次**（2026-11-29），2026-11-30 实测又是 private —— **可见性随时会变，
  规则不跟着变**：「服务器 IP / 凭据 / 控制台用户名」一律不写进仓库
  （`tests/test_secrets.py` 会扫：公网 IPv4、个人邮箱、`sk-…` 形态、私钥头、密码赋值）。
  凭据都是**可重置**的，写「怎么重置」比写「值是什么」安全（见 §10.4）
- **换 key = 换账户**：`state["models"] / paused / learning / supply(成交流水水位)` 全是
  上一家的，必须清掉（`Console._forget_old_account`）；策略组合 / 折扣范围 / 手动价是你的意图，保留。
  不清的后果（2026-12-10 线上）：对手站在我旧价上的那一档被当成"我的陈旧挂单"整档抹掉
  （`cbcn/glm-5.2` 显示"对手 0 家"），回读校验把平台上的新价判成"被改回去了"、
  按旧账户的价重新下发。判据 `tests/test_server.py::TestBasic::
  test_changing_the_key_drops_the_old_account_state`

### 2.5 不写死判断

任何形如"某模型没额度 / 某模型有额度"的常量、白名单、注释结论**都是错的**：
额度会刷新、账号会新增。所有判断都必须是**每轮从平台数据重新推导**。

---

## 3. 代码地图（改哪里）

| 文件 | 职责 | 注意 |
|---|---|---|
| `docs/core-logic.md` | **决策链 + 状态机的唯一权威**：六道门、市场算法（扣自己/剔恶意）、状态表、矩阵、不变量、踩过的坑 | 改决策顺序/状态语义先改这里，再改代码 |
| `docs/README.md` | 文档索引（`quickstart.md` / `glossary.md` / `adr/` / `reference/` 各是什么、什么时候读） | 新增文档要在这里登记（`tests/test_layout.py` 会对账） |
| `docs/glossary.md` | **业务词的唯一权威**：一个词一个意思，淘汰的说法不许回到界面 | 改界面文案前先看；`tests/test_terms.py` 钉着词条 |
| `scripts/check.py` | **本地一条命令跑完检查**（= CI 那三步：语法 / 单测 / 决策自检；`--web` 加前端构建） | 提交前必须跑通；它就是 CI 的本地镜像 |
| `inferhub_pricer/params.py` | **参数单一真源** `SPECS`、`prune()`、`fill_defaults()`、`schema()`、`validate_patch()` | 加/删参数只在这里改；前端参数面板由 `/api/schema` 驱动 |
| `inferhub_pricer/control.py` | **决策链** `decide()`（六道门）、`Reason`（原因码＝状态词）、策略组合 `anchor_pct()`（目标 × 策略 × 幅度，落在市场真实档位上） | **不许有 IO**；加分支必须排在正确的门上；价格意图只能来自策略组合 |
| `inferhub_pricer/engine.py` | **整轮门面**：刷新 / 试算 / 手动跑一轮（`feed.collect` → `pricing` → `writer` → 回读） | 只是编排；决策在 `pricing.py`，写在 `writer.py`，读在 `feed.py` |
| `inferhub_pricer/analysis.py` | **分析面板口径**：`/publisher/analytics` + 撮合簿行 + 账号池 → 一张表 + 七种结论 | 纯投影（零 IO / 零状态）；「为什么没成交」的判定只在这里，前端不许再算一遍 |
| `inferhub_pricer/timeline.py` | **时间线的唯一来源**：增量读决策日志（当前 + `.1`），按模型存点 → 成交 / 价 / 对手历史 | 只读日志；不补零不插值；轮转时整份重读；读写都过同一把锁 |
| `inferhub_pricer/pricing.py` | **单模型决策的唯一实现**：感知→估计→控制→门槛→安全→写意图；`ModelResult`/`Policy`/`Context` | 整轮与实时**共用**它；`safety.screen()` 只在这里、且只在大约要写时调用 |
| `inferhub_pricer/learning.py` | **自我学习**：每拍记「我在这个价挂了多久、出了几单」→ 各价位的实测成交速率（24 小时半衰期） | 纯事实、**不产生价格**；只记自己的成交；有上限（12 档/模型、14 天未见的整条丢掉） |
| `inferhub_pricer/feed.py` | 读：撮合簿 / 我的报价 / 成交流水（`collect` 一次性 + 三个独立入口） | 三条读节拍不同（3s / 7s / 30s）；成交扫描只在这里 |
| `inferhub_pricer/writer.py` | 写：合并 / HTTP 并发 / **状态串行**记账 / 回读校验（5 秒合并、同模型 60 秒最多重试 2 次） | 唯一写入口；`manual_ask` 也应走它 |
| `inferhub_pricer/session.py` | 实时调度：一拍一拍地跑（`PricingSession`），`REALTIME` 策略在这里 | 没有"轮"；`Policy` 是两条路唯一的差异点 |
| `inferhub_pricer/concurrent.py` | `gather()`：互不依赖的读一次并发打完 | 单个读失败只影响自己 |
| `inferhub_pricer/intent.py` | `WriteIntent`：一条待下发的改价（不含网络/状态） | 决策与下发之间的唯一数据形状 |
| `inferhub_pricer/api.py` | 管理 API 封装（限速/重试/传输回退） | 端点语义写在 docstring，别凭字段名猜 |
| `inferhub_pricer/transport.py` | keep-alive 会话池（`_via_session`，每线程一条）+ urllib/curl 回退 + `RateLimiter` | `wait(n)` 自己阻塞等额度；**不许**用 `remaining()` 去砍本轮改价数量；被 TLS 拦截时自动退回一次性请求 |
| `inferhub_pricer/ladder.py` | 撮合簿解析 `[(价位, 卖家数)]`（`build_ladder` 只是 `market.minus_me` 的包装） | **不能去重**：最便宜档那档的家数才是"货多不多" |
| `inferhub_pricer/price.py` | pctOff ↔ 价格、0.1 格取整、`finalize_pct`（夹进区间 + 吸附） | 所有价格必须落回 0.1 网格 |
| `inferhub_pricer/pool.py` | **账号池唯一口径**：`aggregate(rows, summary, now, windows)` -> 总共 / 在售 / 冷却 / 失效 / 耗尽 + 各类剩余积分 + 解冻时间（`coolingUntil`/`drainedUntil`） | 纯函数无 IO；分类互斥且按时间判断过期；计数用平台摘要，剩余积分按**每个账号的全部额度窗口**算（`usage-windows`）；总共积分 = 在售+冷却+失效（耗尽按 0）；只做展示 |
| `inferhub_pricer/account_pool.py` | **备用账号池**：本地 token（`account_pool.json`，不入库）+ 只查监控中的少量号 + 按百分比阈值（二选一：已用达到/剩余降到；可按账号总积分档位，没匹配用默认）自动补号 | 只加不停；演练不补号；换 key 清监控 id |
| `inferhub_pricer/pause.py` | 停售：`PauseRecord`/`PauseStore`/`should_resume`/`status_text`/`row_fields` | **「回升一格就恢复」只此一份**；引擎与控制台都只调它 |
| `inferhub_pricer/store.py` | **跨轮记忆的记录**：`ModelRecord`/`ManualRecord`/`RecheckRecord`/`Ledger` + `Store(state)` + `prune()`（顺手清老版本残留）+ 策略版本号 | 记录形状与过期规则只在这里；引擎里不许再 `setdefault(...)` 摸 state |
| `inferhub_pricer/strategy.py` | **策略落地**：`resolve_for()` 按 模型 > 平台 > 全局 选默认组合 + 匹配条件规则；`adopt()` 记录默认组合变化；`settings()` 给界面 | 规则匹配不许在定价/控制里再写第二份 |
| `inferhub_pricer/strategy_rules.py` | **条件规则唯一实现**：校验/规范化、`rule_matches()`、`match_rules()`（第一条命中）、`conflicts()`（重叠提示） | 纯函数无 IO；阈值按 pctOff 0.1 网格；改规则口径先改 `docs/core-logic.md` |
| `inferhub_pricer/bounds.py` | **价格护栏唯一真源**：`bounds()` → `Bounds.lo/.hi` + `clamp`/`fits`/`explain` | 决策与手动改价共用；前端网格读 `/api/schema` 的 `grid` |
| `inferhub_pricer/rowview.py` | **行契约单一真源**：`FIELDS` 字段表、`project()`、`patch()`、契约文件 | 加一列只改这张表；`tests/golden/row_contract.json` 与 `types.ts` 都被测试对账 |
| `inferhub_pricer/market.py` | **市场唯一算法**：`collapse`/`minus_me`（扣自己）/`legit`（剔恶意竞价）/`view`（最便宜档/主力档） | 撮合簿与公开挂单两条管线都走它；**不许**再各写一份 |
| `inferhub_pricer/webapp.py` | 控制台后端（`Console`、SSE、`/api/*`） | `--demo` 必须 `persist=False`，绝不碰真实 config/state |
| `inferhub_pricer/log.py` | 结构化日志 + 轮转 + SSE sink | 接收器抛异常不能影响调价 |
| `web/src/**` | 前端「出价台」（Vite + React + 少量 shadcn 原语） | 折扣为主、价格为辅；**颜色/字号/间距只用 `index.css` 里的 token**；数字用 `AnimatedNumber` 平滑滚动（钱包 / 收入）；**涨跌色 = 涨红跌绿**（`.text-rise`/`.text-fall`，只给收入；`.text-up`/`.text-down` 是「好/坏」语义，别混用；收益不染涨跌色）；`types.ts` 的 `Row` 由 `tests/test_rowview.py` 与字段表逐键对账；不许出现原因码字面量（`tests/test_reason_kind.py` 会扫）；**参数页保存只发改过的键**（`App.tsx` 的 `changedCfg`）—— 整份回写会把策略组合 / 折扣范围 / 平台设置这些「别处改过的设置」悄悄覆盖掉 |
| `deploy/**` | **服务器上那套部署文件的备份**（`Dockerfile.deploy` / `_deploy.sh` / `docker-compose.yml` / 网关 nginx conf），以及本机 `cmdwrap.ps1`（`deploy/local/`） | 只读备份，线上/本机那份才是权威；见 §10.5 |
| `tests/**` | 单元 + 契约测试（`FakeHub` / `SimPlatform`） | 新增行为必须带测试；`test_layout.py` 会校验 sdist 清单 / release `cp` 行 / 示例配置 / 文档链接 |

---

## 4. 提交流程（每次都要走完）

```powershell
# 1) 改完先自检（缺一不可）
python scripts/check.py                          # = 语法检查 + 全部单测 + 决策自检（CI 那三步）
python scripts/check.py --web                    # 动了 web/ 时再加前端构建（会检查 web/dist/index.html）

# 2) 动了前端就重新构建（部署时容器里也会 build，但本地要能跑）
cd web; npm run build; cd ..

# 3) 升版本（两处都要）
#    inferhub_pricer/__about__.py  +  CHANGELOG.md 顶部加一节（写清"为什么"）

# 4) 提交（消息用文件，不要把消息文件 add 进仓库）
#    把提交信息写进 %TEMP%\ih_msg.txt（UTF-8），然后：
git add -A
git -c core.safecrlf=false commit -F "$env:TEMP\ih_msg.txt"

# 5) 打 tag + 推送（tag 会触发 GitHub Actions 发布 wheel/zip/镜像）
git tag -a v4.6.1 -m "一句话"
$env:GIT_SSH_COMMAND="ssh -o BatchMode=yes -o StrictHostKeyChecking=accept-new"
git push origin main; git push origin v4.6.1
```

> 推送走 SSH（443 被拦，22 可用）：`git@github.com:lisonggi/inferhub-pricer.git`。
> 发到线上见 §10.2（`git archive` → `scp` → `ssh srv "sh _deploy.sh"`）。

### 提交信息格式

```
<type>: <一句话说清改了什么>

为什么（现象 / 实测证据）                     <- 必须写，别只写"优化"
怎么做（关键取舍、代价）
影响（参数/字段/接口/测试数量）
```

`type`：`feat`（功能）· `fix`（修 bug）· `fix!` / `feat!`（行为不兼容）· `chore`（杂项）

---

## 5. 加/改参数的规矩

1. 只在 `params.py` 的 `SPECS` 里加一行（`kind` / 分组 / 范围 / 默认值 / 提示）
2. 前端不用改：参数面板由 `/api/schema` 驱动
3. 删参数：从 `SPECS` 删掉即可，老 `config.json` 里的键由 `prune()` 自动丢弃并记日志
4. 老配置缺新键由 `fill_defaults()` 补默认值（CLI 与 Console 都会走）
5. 参数是用户的钱包：**默认值必须保守**（默认 `dry_run=true`）
6. 核心参数只该跟"钱"有关，`tests/test_params.py` 钉着上限（现在 13 个：dry_run /
   auto_run / interval_seconds / strategy_target / strategy_action / strategy_unit /
   halt_streak / ref_min_pct_of_mine / ref_min_units /
   max_pct_off / min_pct_off / min_price_pct_of_official /
   suspicious_price_pct_of_official）
7. 想在参数面板里藏掉某个键（只留内部默认值）：`Spec(..., hidden=True)` ——
   折扣范围就是这么处理的（`max_pct_off` / `min_pct_off` / 两张单模型表都 hidden，
   用户在「挂单决策」页按模型设，见 §12）

---

## 6. 测试约定

- 全部离线：`tests/fake_platform.py` 的 `FakeHub`（静态/可注入失败）与 `SimPlatform`（会响应改价）
- `FakeHub` 必须实现：`market / catalog / pool / upstream_asks / set_ask / ledger / providers / provider_asks`
- 涉及"改价后行为"的测试，`set_ask` 要**真的把新价写回去**（模拟平台），否则回读校验会判不一致
  （回读不一致会清"刚写过"标记并让下一轮立刻重试 —— 那是另一条路径，别混着测）
- 关键不变量：`0.1` 网格、不越 `max_pct_off` / 绝对底价、**决策不漏发**、
  **价格只由策略组合决定**、**压价按策略执行**、**换策略不解锁手动价**
- 改定价判定必看 `tests/test_control.py` / `tests/test_sensing.py` / `tests/test_estimate.py`；
  改状态交互必看 `tests/test_state_machine.py`；改流程必看 `tests/test_engine.py`；
  改接口必看 `tests/test_server.py`
- 契约类：`tests/test_rowview.py`（字段表 ↔ `types.ts` ↔ golden）、`tests/test_terms.py`（一个词一个意思）、
  `tests/test_reason_kind.py`（原因码必须分类 + 前端不许写原因码字面量）

---

## 7. 本机踩过的坑（Windows / PowerShell）

- `curl` 是 `Invoke-WebRequest` 的别名 → 用 `curl.exe`
- `Set-Content -Encoding UTF8` 会带 BOM → 用 `python -c` 或 `[IO.File]::WriteAllText`
- **所有命令走 cmdwrap**（本机铁律，见 §0）。cmdwrap 的 `-Command` 用**外层双引号**，
  里面不要出现 `$` 和双引号：
  - 需要字面 `$` → 写 `\$`；需要双引号 → 改用单引号或重构命令
  - 多行 `python -c` + 中文引号**必炸**（扫描器会拆词）→ 用 `write` 工具写临时 `.py`，跑完删掉
  - `git commit -m "docs: 中文"` 会被当成路径 → **消息一律用 `git commit -F 文件`**
  - `chcp 65001` / `$env:PYTHONIOENCODING` 在 `-Command` 里会被 PowerShell 展开 → 别用；
    要读中文报告就让脚本自己写 UTF-8 文件，再用读文件工具看
- `SO_REUSEADDR` 会让多个实例同时绑 8787 → 排查"读到旧代码"先查
  `Get-CimInstance Win32_Process -Filter "name='python.exe'" | ? { $_.CommandLine -like "*inferhub*" }`
- 关停：`Get-NetTCPConnection -LocalPort 8787 -State Listen | % { Stop-Process -Id $_.OwningProcess -Force }`
- `.bat` 必须是纯 ASCII + CRLF + 无 BOM（`tests/test_bats.py` 会检查）

---

## 8. 平台行为备忘（实测，会变，变了就更新这里）

- 公开撮合簿**每 40~60 秒**才刷新一次：改完价后 `/catalog` 可能还是旧价
  → 决策只认当轮读数；数据超过 60 秒宁可不动（`DECISION_FRESH_SECONDS`）
- 平台把**我的每一个账号**都算成一个卖家：决策前先把自己从簿里扣掉（`market.minus_me`，
  按 `pool.routable` 扣，含上次写入的价），否则市场主力档就是我自己
- 账号被抽干时 `routable=0`：**照常定价、照常下发**（额度问题 ≠ 价格问题，v5 起不再阻断）；
  它只影响「把我从撮合簿里扣掉几家」，行照常显示
- `pricePointsIn` 是 `[[价位, 卖家数], …]`，**不能去重**；`asksIn` 老字段按每元素 1 家兼容
- 平台抽成 20%；`defaultDiscountPct` 实测 100（= 白送），**绝不能**拿它当目标价
- 停售/恢复用的 `uuid` 必须是 `upstreamCatalogModelId`（传 `upstreamModelId` → 422）

---

## 9. 术语

术语的唯一权威是 **`docs/glossary.md`**（业务词）。下表只是历史遗留的快速索引，
冲突时以 `docs/glossary.md` 为准，并顺手把这里对齐。

| 词 | 含义 |
|---|---|
| **pctOff** | 折扣百分比，唯一旋钮，0.1 步进 |
| **策略组合 / 基准 × 动作 × 幅度** | 基准（最贵档 / 主力档 / 最便宜档）× 动作（抬价 / 同价 / 压价）× 幅度（0.1pp / 相邻档）；旧词「让价 / 最高价 / 最低价 / 挡位」已淘汰 |
| **条件策略** | `strategy_rules`：规则表，条件看对手三个档位的折扣 %（`< > = 区间`），按顺序第一条命中生效；作用域 模型 > 平台 > 全局；未命中用默认组合 |
| **锚点** | 这个组合算出来的落点（折扣 %）；决策就是往它对不齐就抬/让 |
| **撮合簿** | `/catalog` 的 `pricePointsIn`：价位 → 卖家数（含我自己） |
| **剔除自己** | 算主力档前把我从簿里扣掉：按**在架账号数**（`pool.routable`）扣，含上次写入的价 |
| **不领跌** | 已移除（2026-12-14）：压价不再被拦；"别拿自己当影子"由 `market.minus_me` 保证 |
| **手动价** | 手动改价后，有效期内（倒计时 / 到点 / 永久）引擎不覆盖，连范围都不夹；换策略也不解锁 |
| **状态词** | 已对齐 / 手动锁 / 熔断 / 停售 / 防砸价 / 额度用完 / 未上架（`control.STATE_LABEL`） |
| **名义值 / upstream 口径** | 不能用来自证的数（`enabledProviderCount` 之类），只在展示时标注 |

---

## 10. 线上：拓扑、部署、回滚、凭据

### 10.1 拓扑与路径

```
https://ihub.iioooo.cn     ← 公网，HTTP Basic Auth（/api/ext/ 例外，由后端校验 X-API-Key）
  └─ gateway-nginx 容器（443；conf: /etc/nginx/conf.d/30-ihub.conf；
     证书 /etc/nginx/certs/；密码文件 /etc/nginx/conf.d/htpasswd）
      └─ proxy_pass 127.0.0.1:8787
          └─ inferhub-pricer 容器（network_mode: host）
```

| 东西 | 位置 |
|---|---|
| 编排 | **线上实际跑的那套在 `/root/mig/stack/docker-compose.yml`**（project `prod`，service `inferhub-pricer`）；`/opt/inferhub-pricer/docker-compose.yml` 只用于 `build`。`_deploy.sh` 会读容器标签自动找对项目再 `up -d`（别再直接在 /opt 里 `up`：container_name 冲突会失败且被 `| tail` 吞掉） |
| 部署脚本 | `/opt/inferhub-pricer/_deploy.sh`（部署前会 `cp -a data` 到 `data.bak.<时间戳>`） |
| 部署用 Dockerfile | `/opt/inferhub-pricer/Dockerfile.deploy`（**不在仓库里**，见 §10.5） |
| 配置 / 状态 / 日志 | `/opt/inferhub-pricer/data/` → 容器内 `/data/`（`config.json` / `state.json` / `pricing.log.jsonl` / `account_pool.json`） |
| 数据备份 | `/opt/inferhub-pricer/data.bak.<时间戳>`（每次部署自动一份，**已经有 40+ 份，定期清最老的**） |
| 镜像 | `inferhub-pricer:latest`（上一版留 `inferhub-pricer:prev`） |
| 容器环境 | `TZ=Asia/Shanghai`、`INFERHUB_DATA_DIR=/data`、`INFERHUB_WEB_DIST=/app/web/dist` |
| 健康检查 | 容器自带 `GET /api/health`（30s 一次，`docker ps` 里看 `(healthy)`） |

**本机 `~/.ssh/config`**（重装后要重建，否则 `ssh srv` 不认）：

```
Host srv
    HostName <服务器 IP>        # 真实值只在本机这份文件里（仓库公开过，绝不写进来）
    Port 22
    User root
    IdentityFile ~/.ssh/id_rsa
    IdentitiesOnly yes
    ServerAliveInterval 30
    ServerAliveCountMax 3
    StrictHostKeyChecking accept-new
```

⚠ 仓库的可见性**不可依赖**（公开过一次，现在又是 private）：**服务器 IP / 凭据 /
控制台用户名**都不写进仓库
（`tests/test_secrets.py` 会扫出公网 IP / 个人邮箱 / 凭据形态）。
控制台域名是公开入口（本来就靠 DNS 能查到），可以写；要换机时从服务商后台或本机
`~/.ssh/config` 取地址。

同机还有几个**与本项目无关**的容器（newapi-proxy / wbrc-console / workbuddy2api / nimbus），
别动它们。

### 10.2 发到线上（三步）

```powershell
git archive --format=tar.gz --prefix=pricer/ -o pricer.tgz HEAD
scp -o ConnectTimeout=20 pricer.tgz srv:/tmp/pricer.tgz
ssh srv "sh /opt/inferhub-pricer/_deploy.sh"
```

`_deploy.sh` 做的四件事：备份 `data` → `docker tag` 上一版为 `prev` → 解包
（`--exclude=data --exclude=Dockerfile.deploy`，不覆盖线上数据和线上 Dockerfile）→
`docker compose build && up -d` → 等 10 秒打一次 `/api/status`。
最后那行 `{"ok": true, "version": ...}` 就是验收依据。

⚠ **迁移 / 换机后，必须把旧机上的容器停掉**（`ssh root@旧IP docker stop inferhub-pricer`）：
平台的管理 API 是 **100 次/分钟/账号共享桶**，两个实例各跑一份就互相 429（各自被退避
20~40 秒，数据全变旧）；而且旧机拿着另一份 `state.json`，实盘模式下**会继续改价**、
覆盖你在新机上设的手动锁 —— 2026-12-07 线上就是这样"以为在演练，其实旧机在自动调价"。
`RateLimiter` 在"本机发得很少却 429"时会打印上面这条提醒，看到就该查旧实例 / MCP。

### 10.3 回滚

```powershell
# 只回滚代码（镜像）
ssh srv "docker tag inferhub-pricer:prev inferhub-pricer:latest && cd /opt/inferhub-pricer && docker compose up -d"

# 连数据一起回滚（谨慎：会丢掉这期间的学习状态与手动锁）
ssh srv "ls -d /opt/inferhub-pricer/data.bak.* | tail -1"
ssh srv "cp -a /opt/inferhub-pricer/data.bak.<时间戳>/. /opt/inferhub-pricer/data/ && docker restart inferhub-pricer"
```

### 10.4 凭据（**故意不写在这里**）

| 凭据 | 在哪 | 丢了怎么办 |
|---|---|---|
| 平台 API key | 服务器 `/opt/inferhub-pricer/data/config.json`（本机 `config.json` 也有一份） | 去 inferhub.dev 后台**重新生成**一把，粘到控制台参数页（`api_key`），保存即生效（会 `verify_key`） |
| 控制台 Basic Auth | 服务器 `gateway-nginx` 容器内 `/etc/nginx/conf.d/htpasswd`（用户名见你的密码管理器，仓库里不写） | **直接重置**（不需要找回旧密码）：`docker exec gateway-nginx htpasswd -b /etc/nginx/conf.d/htpasswd <用户名> '新密码'` 然后 `docker exec gateway-nginx nginx -s reload` |
| SSH 私钥 | 本机 `~/.ssh/id_rsa` | 重新 `ssh-keygen`，公钥追加到服务器 `/root/.ssh/authorized_keys`（进不去就用服务商 VNC） |

**为什么这里没有密码明文**：这个仓库**公开过一次**（以后还可能再公开），凭据进了 Git
历史就等于永久泄露（转 public、加协作者、备份泄露都算）。上面三样**全是可重置的**，
写清"怎么重置"比写"值是什么"更安全，也不会被重装弄丢。

### 10.5 `deploy/` 是线上那套文件 + 本机 cmdwrap 的备份

服务器上有四个文件**不在仓库的构建流程里**（历史原因：解包时会排除 `Dockerfile.deploy`）：
`Dockerfile.deploy`、`_deploy.sh`、`docker-compose.yml`、网关的 `30-ihub.conf`。
它们都拷了一份到 `deploy/`（只读备份，**线上那份才是权威**）；用法与重建步骤见 `deploy/README.md`。

另外 `deploy/local/` 放着本机用的 `cmdwrap.ps1`（见 §0）—— 它不是项目代码，但重装后没有它
AI 会话会被长命令卡死，所以一起备份。

改了线上部署文件，记得同步回 `deploy/`，否则哪天服务器挂了要重搭会缺东西。

### 10.6 排障速查

```powershell
ssh srv "docker ps"                                        # 看 (healthy)
ssh srv "docker logs --tail 80 inferhub-pricer"            # 容器日志（= pricing.log.jsonl 的实时版）
ssh srv "curl -s http://127.0.0.1:8787/api/status"         # 容器内部自检（绕过 nginx）
ssh srv "curl -sI https://ihub.iioooo.cn"                  # 网关与证书
ssh srv "df -h /"                                          # 磁盘（data.bak.* 攒多了会满）
```

- 容器 `unhealthy` → 先 `docker logs`；常见是配置写坏（`config.json` 不是合法 JSON）或端口被占
- 网页打不开但容器健康 → 看 `gateway-nginx`（证书过期 / htpasswd 改坏）
- 引擎"不动"先看界面上的**状态词**：`手动锁`/`熔断`/`防砸价`/`停售`/`封顶`
  各自都有明确原因（对照 `docs/core-logic.md` 的状态表），不要先怀疑代码

---

## 11. 当前线上状态快照（v7 之后）

> 权威值永远在服务器的 `data/config.json`；这里只是让你一眼知道"现在是什么姿势"。

```
strategy_target = ref           # 基准：主力档（high 最贵档 / ref 主力档 / low 最便宜档）
strategy_action = match         # 动作：同价（raise 抬价 / match 同价 / cut 压价）
strategy_unit   = pct           # 幅度：0.1pp（固定 0.1pp；tier 取相邻档）
upstream_strategy = {"codebuddy-cn": "ref:match:pct"}   # 每个平台各一份默认组合；「全部」换策略会清空这张表
strategy_rules = {}             # 条件策略规则 + 单模型默认组合（由「条件策略」弹窗管理）
dry_run = false                 # 实盘
auto_run = true                 # 自动跑
realtime_repricing = true       # 实时定价（每 3~4 秒一拍），这是线上真正在跑的形态
interval_seconds = 60           # 整轮模式的节奏（用户设，最低 60 秒）；数据刷新不受它影响
max_pct_off = 99.0              # 最高折扣（折扣范围：最便宜那一端）
min_pct_off = 50.0              # 最低折扣（折扣范围：最贵那一端；50 = 平台下限）
min_price_pct_of_official = 0.1 # 绝对底价（官方价的 0.1%）
suspicious_price_pct_of_official = 0.05   # 恶意砸价线（很低 = 只挡真正的僵尸挂单）
model_max_pct_off = {}          # 没有单模型覆盖
cooldown_seconds_per_model 已删除     # 平台没有每模型改价冷却；我们也不再有
max_requests_per_minute = 90    # 平台上限 100/分钟
recheck_minutes = 30            # 每 30 分钟让平台重新探测账号
verify_writes = true
base_url = "https://inferhub.dev/api"
transport = "auto"
proxy_url = ""                  # SOCKS5 代理；留空 = 直连
```

> 旧配置里的五档 `strategy = steady` 会在加载时**自动迁移**成
> `ref:match:pct`（见 `params.LEGACY_STRATEGY`），`ai_*` 老键由 `prune()` 丢弃。

51 行模型，两个平台分开算（`codebuddy-cn` 23 + `opencode-go` 28），全部在比价。
账号池（2026-11-30 22:20 本地时间，现在界面 10 秒一刷）：`codebuddy-cn` 共 `342` 个账号、
**在售 199**（= `pool.routable`）、**失效 0**、**耗尽 143**；界面按
「总共 / 在售 / 冷却 / 失效 / 耗尽」五项展示（各带积分，冷却/耗尽带解冻时间；总共积分 =
在售+冷却+失效，耗尽按 0）。在售那 199 个
还剩约 `25 万` 积分（占它们额度 85%）。`opencode-go` 只有 1 个号，平台不给额度读数
（界面显示 `—`，**不能当 0**）。账号数会随时变，别把这里的数字当常量。

**价格位置（主力·同价，v7 之后）**：`codebuddy-cn` 上我经常是全场最便宜的
（折扣 81.4%~93.1%，比下一个卖家便宜 4~13pp），而"主力档"落在我自己那一档
（我 199 家 + 55 家跟价的对手）—— 所以「主力·同价」不抬也不让，价格是**停住**的。
想抬价：目标换「最贵档」或用「抬价」；想更便宜：目标换「最便宜档」或用「压价」。

`opencode-go` 上是一次小幅抬价（92.1% → 91.4% → 90.7% → 90.0%，每 5 分钟一格），
对手里有一家每次抬 0.7pp，「主力·同价」跟着抬 —— 单平台 1 个号，`minus_me` 只扣 1 家。
**一轮耗时 0.7~0.9s**，端到端「刷新」约 1.0s。

典型状态分布：`改价 / 已对齐 / 封顶 / 防砸价 / 停售`。

---

## 12. 常见任务速查

| 想干什么 | 在哪做 |
|---|---|
| 换策略（目标 × 策略 × 幅度） | 状态条中间那排三个下拉（目标 / 策略 / 幅度）；**先在左边选平台 = 只改那个平台**（「全部」= 改全局默认）；**同一组合再选一次 = 重新开始** |
| 只看某个平台 | 状态条平台切换器（全部 / cbcn / ocg）：决策表、分析页、账号栏、账号管理、**日志流**都只显示那个平台（全局行仍保留） |
| 停售某个模型 / 一直停 | 行工具条「停售选中」或决策台「停售」（时长可选 1/3/5 分钟或一直停） |
| 恢复竞价 | 行内「立即恢复」/「恢复选中」/「全部恢复」 |
| 手动改某个模型的价 | 行右侧「手动改价」→ 选有效期（倒计时 / 到点 / 永久）；有效期内覆盖一切 |
| 提前解掉手动价 | 行内「解锁」（单个）或工具条「解除手动价 N」（全部）；下一轮就按策略重新定价 |
| 解除熔断 | 工具条「解除熔断 N」（**只对熔断有效**；防砸价/额度用完/价格异常当轮重判） |
| 设某个 / 一批模型的折扣范围 | 决策台工具条「折扣范围」→ 最低/最高折扣（选中几个就设几个，没选 = 全部）；也可以「按各自当前价 ± 浮动」一键铺开，或一键「清除」回到默认 |
| 让某个模型更便宜 / 更贵 | 改默认策略组合（基准 最贵档/最便宜档，或 抬价/压价 挪方向），或在「条件策略」里给这个模型单独设默认组合 / 条件规则 |
| 按对手行情自动切换策略 | 状态条「条件策略」→ 全局/平台/模型 → 加条件规则（对手档位 最便宜档/主力档/最贵档 + 大于/小于/等于/区间 + 折扣阈值 % → 策略组合）；按顺序第一条命中生效，可 ↑/↓ 调优先级，重叠会提示 |
| 让所有模型立刻重算 | 状态条「跑一轮」（实盘）/「刷新」（演练）；不再有 AI「立即决策」 |
| 看自己的实测成交 | 决策台右栏「实测成交」：这个模型在每个价位挂了几小时、出了几单（只记自己的成交） |
| 封顶的模型想再便宜一点 | 工具条「封顶的 N 个 → 放到 99.9%」（= 把它们的最高折扣放开） |
| 看账号池 / 清掉失效账号 | 账号栏左侧「总共 / 在售 / 冷却 / 失效 / 耗尽」（各带积分，冷却/耗尽带最近解冻时间）+「清除失效」按钮 |
| 用最少的号保持「一直有货」 | 「账号管理」→「备用账号池」：粘 token（只存本机 `data/account_pool.json`）、设目标（大多 1）和**百分比**阈值（二选一：已用达到 / 剩余降到；不同总积分账号可按档位配不同百分比，上下限相同=只匹配这个总积分，没匹配到用默认阈值）；引擎只频繁查监控中的少量号，低了就加新号，只加不停 |
| 只读看一遍（不改价、不写状态） | 状态条「刷新」 |
| 真的跑一轮 | 状态条「跑一轮」（只在实盘模式出现） |
| 命令行跑一轮 | `python -m inferhub_pricer.cli --once`（加 `--live` 才真下发） |
| 命令行自检 | `python -m inferhub_pricer.cli --selftest` |
