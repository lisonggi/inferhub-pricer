# AGENTS.md —— 给「改这个仓库的人 / AI」的约定

> 这份文件是**硬约定**。改代码前先读完，尤其是「铁律」和「提交流程」两节。
> 与其相信直觉，不如相信这里记录的**实测结论**：这个平台的很多字段名是骗人的。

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

---

## 2. 铁律（违反会亏钱或泄露凭据）

### 2.1 供给侧：只认实测，禁止拿 upstream 级的数字冒充按模型口径

| 字段 / 接口 | 真相（实测） | 能不能用 |
|---|---|---|
| `enabledProviderCount` | **upstream 级**：21 个模型全返回 175，连图像模型都一样 | ❌ 不能当"这个模型有几个账号"，**也不能用来往阶梯里剔自己**（会剔光整档） |
| `totalProviderCount` | 同上，upstream 级 | 仅展示 |
| `/publisher/providers/{id}/asks` 的 `totalTokenRequests` | 账号**生命周期累计**值，卖过 ≠ 现在有额度 | ❌ 不能当有效供给 |
| `usage-windows` 的 `windowKind` | `bonus1..bonus23 / monthly`，与模型无关 | ❌ 与模型无关 |
| **`/catalog` 的 `pricePointsIn`** | **我在售时，我的价就是最低价那一档；那一档的卖家数 = 我这个模型真能接单的账号数** | ✅ **唯一可信的按模型供给** |
| **`/publisher/earnings/ledger`** | 我自己的真实成交（带 `model` + `created_at`） | ✅ 正向证据（最近有成交 = 一定有效） |

实测对照（同一轮，21 个模型全量）：

```
模型                     我的价     公开最低    我更低?  簿里有我?       最近成交
deepseek-v4-flash       0.01188   0.01188     否      在(12 家)      20 笔
glm-5.3                 0.042     0.0434      是      在(2 家)       有
deepseek-v4.1-flash     0.0132    0.0138      是      ❌ 没有        0 笔   ← 无效供给
```

改价前后对照（把 pctOff 挪一格观察簿的变化）：

```
glm-5.3           旧档 2  → 0     新档 2      ⇒ 平台把我记成 2 个卖家
deepseek-v4-flash 旧档 12 → 0     新档 9~12   ⇒ 平台把我记成 ~12 个卖家
```

**结论：槽位是「量」出来的，不是猜的。** `engine._book_state` + `state.supply.slots` 负责校准；
没校准过时**只剔 1 家**（至少留一个"可能是别人"），同价阶段会主动下探一格量一次（`probe_slot`）。

### 2.2 决策规则（用户定的，别自作聪明改）

```
对手供给 ÷ 我的有效供给 > 1 + rival_over_pct%  -> 让最小一格（0.1pp）
否则                                           -> 同价（一分不让）
我已是最便宜                                   -> 涨到"仍然最便宜"的最高价
```

- 让价只为抢单、只让**最小一格**（利润最大化）；平台没有其它旋钮
- **无效供给（我 0 家）时：不追价**（让了也抢不到单），但**不冻价、也不一刀切** ——
  每轮照常判定，额度/账号一恢复就自动恢复比价
- 区分「价格问题」与「没货」：我比市场**贵**绝不归因"没货"

### 2.3 平台限制（写代码时必须尊重）

- 管理 API **30 次/分钟/账号**（与 MCP 共享一个桶），默认按 `max_requests_per_minute=25` 跑
- **没有批量改价接口**：写只能一个一个 PUT；读接口全是批量的
- 读预算：`/market` 1 + `/catalog` 1 + `/publisher/pool` 1 + `ledger` 1~3 + `asks` 1/upstream
  —— **与模型数无关**，不要写出"每个模型一次读"的代码
- 写按限流预算封顶（`RateLimiter.remaining() − 预留`），超出的顺延下一轮并标 `hold_write_cap`

### 2.4 凭据与数据

- `config.json`（含真实 API key）、`state.json`、`*.log.jsonl` **绝不入库**（见 `.gitignore`）
- 一次性的探测/调试脚本**用完就删**，不要 `git add`
- 日志/接口返回里**不要**打印 key、email、cookie
- 控制台默认只绑 `127.0.0.1`；绑非本机地址时强制 token

### 2.5 不写死判断

任何形如"某模型没额度 / 某模型有额度"的常量、白名单、注释结论**都是错的**：
额度会刷新、账号会新增。所有判断都必须是**每轮从平台数据重新推导**。

---

## 3. 代码地图（改哪里）

| 文件 | 职责 | 注意 |
|---|---|---|
| `inferhub_pricer/params.py` | **参数单一真源** `SPECS`、`prune()`、`fill_defaults()`、`schema()`、`validate_patch()` | 加/删参数只在这里改；前端参数面板由 `/api/schema` 驱动 |
| `inferhub_pricer/decide.py` | 纯决策函数 `decide()`、`Context`、`Decision`、`Reason` | **不许有 IO**；所有原因码都在 `Reason` 里 |
| `inferhub_pricer/engine.py` | 一轮流程：采集 → 决策 → 下发 → 回读；供给槽位/流水校准 | 状态只放 `state`，引擎本身无状态 |
| `inferhub_pricer/api.py` | 管理 API 封装（限速/重试/传输回退） | 端点语义写在 docstring，别凭字段名猜 |
| `inferhub_pricer/transport.py` | urllib/curl 双通道 + `RateLimiter` | `remaining()` 用来算本轮能改几个 |
| `inferhub_pricer/ladder.py` | 撮合簿 `[(价位, 卖家数)]`、剔自己 | **不能去重**：最低价那档的家数才是"货多不多" |
| `inferhub_pricer/price.py` | pctOff ↔ 价格、0.1 格取整、`clamp_step` | 所有价格必须落回 0.1 网格 |
| `inferhub_pricer/webapp.py` | 控制台后端（`Console`、SSE、`/api/*`） | `--demo` 必须 `persist=False`，绝不碰真实 config/state |
| `inferhub_pricer/log.py` | 结构化日志 + 轮转 + SSE sink | 接收器抛异常不能影响调价 |
| `web/src/**` | 前端（Vite + React + shadcn） | 折扣为主、价格为辅；`types.ts` 与 `row()` 字段一一对应 |
| `tests/**` | 单元 + 契约测试（`FakeHub` / `SimPlatform`） | 新增行为必须带测试 |

---

## 4. 提交流程（每次都要走完）

```powershell
# 1) 改完先自检（缺一不可）
python -m unittest discover -s tests -t .        # 必须全绿
python -m inferhub_pricer.cli --selftest         # 必须"全部通过"

# 2) 动了前端就重新构建（wheel 会把 web/dist 打进去）
cd web; npm run build; cd ..

# 3) 起服务实盘/演练验证一轮，确认真实数据下的行为
python -m inferhub_pricer.webapp --port 8787     # 打开 http://127.0.0.1:8787

# 4) 升版本（两处都要）
#    inferhub_pricer/__about__.py  +  CHANGELOG.md 顶部加一节（写清"为什么"）
# 5) 提交 + 打 tag（tag 会触发 GitHub Actions 自动发布 wheel/zip/镜像）
git add -A
git -c core.safecrlf=false commit -q -F "$env:TEMP\ih_msg.txt"
git tag -a v2.4.0 -m "v2.4.0 - 一句话"
$env:GIT_SSH_COMMAND="ssh -o BatchMode=yes -o StrictHostKeyChecking=accept-new"
git push origin main; git push origin v2.4.0
```

> 提交信息用 `git commit -F 文件`（消息放 `%TEMP%`），**不要把消息文件 `git add` 进仓库**。
> 推送走 SSH（443 被拦，22 可用）：`git@github.com:lisonggi/inferhub-pricer.git`。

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

---

## 6. 测试约定

- 全部离线：`tests/fake_platform.py` 的 `FakeHub`（静态/可注入失败）与 `SimPlatform`（会响应改价）
- `FakeHub` 必须实现：`market / catalog / pool / upstream_asks / set_ask / ledger / providers / provider_asks`
- 涉及"改价后行为"的测试，`set_ask` 要**真的把新价写回去**（模拟平台），否则回读校验会判不一致
- 关键不变量：`0.1` 网格、不越 `max_pct_off` / 绝对底价、单轮限幅、冷却、写上限、限流预算
- 改 `decide()` 必看 `tests/test_decide.py`；改流程必看 `tests/test_engine.py`；改接口必看 `tests/test_server.py`

---

## 7. 本机踩过的坑（Windows / PowerShell）

- `curl` 是 `Invoke-WebRequest` 的别名 → 用 `curl.exe`
- `Set-Content -Encoding UTF8` 会带 BOM → 用 `python -c` 或 `[IO.File]::WriteAllText`
- 多行 `python -c` + 中文引号极易被扫描器破坏 → 写成临时 `.py` 文件执行后删除
- `SO_REUSEADDR` 会让多个实例同时绑 8787 → 排查"读到旧代码"先查
  `Get-CimInstance Win32_Process -Filter "name='python.exe'" | ? { $_.CommandLine -like "*inferhub*" }`
- 关停：`Get-NetTCPConnection -LocalPort 8787 -State Listen | % { Stop-Process -Id $_.OwningProcess -Force }`
- `.bat` 必须是纯 ASCII + CRLF + 无 BOM（`tests/test_bats.py` 会检查）

---

## 8. 平台行为备忘（实测，会变，变了就更新这里）

- 公开撮合簿**每 40~60 秒**才刷新一次：改完价后 `/catalog` 可能还是旧价
  → 判定"簿里没我"必须**连续 2 轮**确认，并用 `/market.minAskIn` 与 `/catalog` 交叉校验
- 我在售时我的价**就是**公开最低价；比最低价还便宜却不在簿里 = 平台没挂我的单
- 账号被抽干时 `routable=0`、`drained=175`：此时**不下发**改价，但行要照常显示（否则界面空表像坏了）
- `pricePointsIn` 是 `[[价位, 卖家数], …]`，**不能去重**；`asksIn` 老字段按每元素 1 家兼容
- 平台抽成 20%；`defaultDiscountPct` 实测 100（= 白送），**绝不能**拿它当目标价

---

## 9. 术语

| 词 | 含义 |
|---|---|
| **pctOff** | 折扣百分比，唯一旋钮，0.1 步进 |
| **撮合簿** | `/catalog` 的 `pricePointsIn`：价位 → 卖家数 |
| **槽位（slot）** | 我在某模型某一档被平台记成几家 = 该模型的有效供给 |
| **no-book** | 我比公开最低价还便宜、簿里却没有我这一档 = 平台没挂我的单 = 我有货 0 |
| **park** | 没货时把价格停在"最低价下方一格"（保证只有我能占），让判定每轮都还有效 |
| **probe_slot** | 还没校准槽位时主动下探一格量一次（代价 0.1pp / 一轮） |
| **名义值 / upstream 口径** | 不能用来自证的数（`enabledProviderCount` 之类），只在展示时标注 |
