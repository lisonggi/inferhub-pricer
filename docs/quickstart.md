# 快速上手

> 只想跑起来看界面？照「一」做就够了，**默认演练模式，不会动你的真实价格**。

---

## 一、Windows：解压即用（最省事）

前提只有一个：**Python 3.10+**（[下载](https://www.python.org/downloads/)，安装时勾选
`Add python.exe to PATH`）。不需要 Node.js，也不需要 `pip install` 任何东西 ——
本项目零第三方运行依赖。

1. 从 [Releases](https://github.com/lisonggi/inferhub-pricer/releases) 下载
   `inferhub-pricer-<版本>.zip`，解压到任意目录（路径别带奇怪字符）。
2. 双击 **`run-web-demo.bat`** —— 浏览器自动打开 `http://127.0.0.1:8787/`。
   这时市场数据是**假的**（DEMO），用来熟悉界面和调参数。关掉黑窗口 = 停止。
3. 觉得界面没问题了，再跑真实账号（见「三」）。

| 脚本 | 干什么 |
|---|---|
| `run-web-demo.bat` | 控制台 + 假数据，不碰真实账号 |
| `run-web.bat` | 控制台 + 真实账号（日常用这个） |
| `run.bat` | 命令行跑一轮并打印决策，不开界面 |

---

## 二、任意平台：从源码或 pip

```bash
# 源码（需要 Node 20+ 才能自己构建前端）
git clone https://github.com/lisonggi/inferhub-pricer.git
cd inferhub-pricer
cd web && npm ci && npm run build && cd ..
python -m inferhub_pricer.cli --selftest      # 离线自检，不联网
python -m inferhub_pricer.webapp --open       # 控制台：http://127.0.0.1:8787

# pip（wheel 里已经带了构建好的前端）
pip install inferhub-pricer
inferhub-pricer --selftest
inferhub-pricer-web --open
```

也可以用 Docker（配置 / 状态 / 日志都在 `/data` 卷里）：

```bash
docker build -t inferhub-pricer .
docker run -d --name ih-pricer -p 8787:8787 -v "$PWD/data:/data" inferhub-pricer
```

---

## 三、接真实账号

1. 首次启动会在**当前目录**生成 `config.json`（模板见 `config.example.json`）。
2. 把 `api_key` 换成你的 InferHub 密钥 —— 建议用 **`kind=config`** 的：
   能读价、能改价，但**不能花钱、不能提现**。
3. 保持 `dry_run: true` 先跑几轮，逐行核对「市场主力价 / 我的折扣 / 目标折扣」是否合理。
   命令行看一轮最直观：

   ```bash
   python -m inferhub_pricer.cli --once --dump
   ```

4. 确认无误后把 `dry_run` 改成 `false`（或临时加 `--live`）：
   这时引擎才会真的 `PUT` 价格。

真正跟钱有关的只有三项：`max_pct_off`（最多让到哪）、`min_price_pct_of_official`
（绝对底价）、`suspicious_price_pct_of_official`（什么价算恶意砸价）。
**便宜多少由「目标 × 策略 × 幅度」这个组合决定**，别去调别的旋钮（也没有别的旋钮）。

---

## 四、四个必须记住的点

- **折扣数字越大越便宜**：`pctOff 95.2` = 按官方价的 95.2% 卖（让 4.8%）。
- **默认策略是「主力价 · 同价 · 折扣」**：跟到市场主力价就停，不带头降价（技术名词：不领跌）。
  想更快出单就把目标换成「最低价」或用「压价」，想守利润就换成「最高价」或用「让价」。
- **手动价优先级最高**：手动改价在有效期内（倒计时 / 到点 / 永久）连折扣范围都不夹它；
  换策略**不会**解锁手动价。
- **`config.json` 里有密钥**：不要发给别人，不要提交到 git（`.gitignore` 已经挡住）。

---

## 五、打不开 / 报错怎么办

| 现象 | 原因与处理 |
|---|---|
| 黑窗口一闪而过 | 出错了。用命令行跑同一个命令能看到完整报错 |
| `Python 3.10+ not found in PATH` | 重装 Python，勾选 `Add python.exe to PATH` |
| 端口被占用 | 换端口：`python -m inferhub_pricer.webapp --port 8799` |
| 界面能开、但没有模型 | `api_key` 没填 / 填错，或账号下没有已上架的模型 |
| 引擎「不动」 | 先看状态词：`不领跌` / `手动锁` / `熔断` / `防砸价` / `停售` 都是**故意不动**，对照 [决策链](core-logic.md) 的状态表 |

更多细节见：

- [README](../README.md) —— 它是什么、怎么算价
- [docs/](README.md) —— 决策链、术语、设计记录、平台 API 参考
