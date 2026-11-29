# 参与开发

这是个**单人为主的工具**（自己给自己用），但代码是公开的。改之前先读
[`AGENTS.md`](AGENTS.md) —— 那里是硬约定（平台哪些字段是骗人的、为什么必须把自己从
撮合簿里扣掉、哪些"聪明策略"已经被证明会亏钱）。本文只讲**怎么把环境跑起来、怎么交作业**。

---

## 1. 环境

| 需要 | 版本 | 用途 |
|---|---|---|
| Python | 3.10+ | 引擎 / 控制台后端（**零第三方运行依赖**） |
| Node.js | 20 或 22 | 只用来构建前端（`web/`） |
| Git | 任意 | —— |

```bash
git clone https://github.com/lisonggi/inferhub-pricer.git
cd inferhub-pricer
cd web && npm ci && npm run build && cd ..    # 产物 web/dist，由后端直接托管
```

配置：`cp config.example.json config.json`，填 `api_key`。**`config.json` 永不入库**
（`.gitignore` 已挡）。

---

## 2. 跑起来

```bash
python -m inferhub_pricer.cli --selftest          # 离线自检：决策链 22 个用例
python -m inferhub_pricer.cli --once --dump       # 看一轮：阶梯 + 决策 + 目标折扣
python -m inferhub_pricer.webapp --demo --open    # 控制台 + 假市场（不碰真实账号）
python -m inferhub_pricer.webapp --open           # 控制台 + 真实账号

# 前端开发模式（改 React 时用，热更新；已把 /api 代理到 8787）
cd web && npm run dev
```

---

## 3. 提交之前必须全绿

```bash
python scripts/check.py          # 语法检查 + 全部单元测试 + 决策自检
python scripts/check.py --web    # 顺手把前端也构建一遍（改了 web/ 时用）
```

`check.py` 就是 CI 那三步的本地镜像（`.github/workflows/ci.yml`）。
**不许"测试挂了但先提交"**：这个仓库的价格决策是靠测试守住的，不是靠人盯。

改了定价相关的东西，至少看一遍：

- `tests/test_control.py`（六道门、不领跌、档位锚点）
- `tests/test_sensing.py` / `tests/test_book.py`（扣自己 / 剔恶意竞价）
- `tests/test_state_machine.py`（手动锁、停售、冷却、熔断）
- `tests/test_engine.py`（一轮流程）、`tests/test_server.py`（HTTP 契约）

测试全离线：`tests/fake_platform.py` 的 `FakeHub`（静态 / 可注入失败）与
`SimPlatform`（会响应改价，用于闭环仿真）。**新增行为必须带测试。**

---

## 4. 代码约定（摘要，完整版见 AGENTS.md §3）

```
sensing   -> estimate -> control -> safety      依赖只能向下，禁止反向调用
```

- **参数只在 `inferhub_pricer/params.py` 的 `SPECS` 里加一行**，前端表单由 `/api/schema`
  驱动，不要在前端再写一份 schema。
- **决策是纯函数**：`control.decide()` 不联网、不看时间、无 IO，才能自检和仿真。
- **价格只有一个来源：卖法档位**。不要加"卖不动就自动试一格 / 回撤 / 同步市场"这类
  第二个价格来源（历史上这么干过，线上表现为 20 分钟一次的极限环）。
- **行字段只有一份**：`inferhub_pricer/rowview.py` 的 `FIELDS`；`web/src/types.ts`
  与 `tests/golden/row_contract.json` 由测试对账。
- **原因码不许在前端写字面量**（`tests/test_reason_kind.py` 会扫）。
- 日志 / 接口返回里不打印 key、email、cookie。

---

## 5. 提交信息

```
<type>: <一句话说清改了什么>

为什么（现象 / 实测证据）      <- 必须写，别只写"优化"
怎么做（关键取舍、代价）
影响（参数 / 字段 / 接口 / 测试数量）
```

`type`：`feat`（功能）· `fix`（修 bug）· `fix!` / `feat!`（行为不兼容）· `chore`（杂项）

消息里有中文时**用文件提交**（PowerShell 会把 `-m` 里的中文当成路径）：

```bash
git -c core.safecrlf=false commit -F %TEMP%\msg.txt
```

---

## 6. 发版

1. 两处改版本号：`inferhub_pricer/__about__.py`、`CHANGELOG.md` 顶部加一节（写清"为什么"）。
2. `python scripts/check.py --web` 全绿。
3. 提交 → 打 tag → 推送：

   ```bash
   git tag -a v6.0.0 -m "一句话"
   git push origin main && git push origin v6.0.0
   ```

4. tag 会触发 `.github/workflows/release.yml`：wheel / sdist / 「解压即用」zip /
   `ghcr.io` 镜像，并自动建 Release。

---

## 7. 别做的事

- 别把 `config.json`、`state.json`、`*.log.jsonl` 提交进库（`.gitignore` 已挡）。
- 别在仓库里写服务器 IP / 控制台用户名 / 真实 key（`tests/test_secrets.py` 会扫，CI 会红）。
- 别改 `.bat` 的编码：必须 **纯 ASCII + CRLF + 无 BOM**，也不许 `chcp`
  （v2.0.0 的事故现场，`tests/test_bats.py` 盯着）。
