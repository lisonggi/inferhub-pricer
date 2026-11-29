# 安全说明

## 这个仓库是公开的

2026-11-29 起本仓库为 **public**。因此「凭据 / 服务器 IP / 控制台用户名」一律不写进仓库，
写的是**怎么重置**而不是值本身。

- 提交前自查（任何一条不绿都别提交）：

  ```bash
  python -m unittest tests.test_secrets -v      # 扫公网 IP / 个人邮箱 / sk- 形态 / 私钥头 / 明文密码
  git ls-files | grep -i config.json            # 只应该看到 config.example.json
  ```

- `tests/test_secrets.py` 会在 CI 里跑；它只扫**工作区**（历史要人工看：
  `git log -p --all | grep -Ei "sk-|password|PRIVATE KEY"`）。
- 历史复核结论（2026-11-29）：**完整 API key / 密码 / 私钥 / 个人邮箱从未入库**。
  唯一出现过的是 `tests/test_params.py` 里一处**真实 key 的掩码形式**（头 8 位 + 尾 6 位）
  和 `AGENTS.md` 里的服务器 IP / 控制台用户名 —— **已于 2026-11-29 用 `git filter-repo`
  改写全部历史**（IP / 用户名 → 占位符，掩码片段 → `sk-airo-****`），旧提交哈希不再可达。
- 改写说明：GitHub 的缓存、别人已经克隆/分叉的副本仍可能保留旧对象；要彻底清需要
  联系 GitHub Support，或让所有克隆重新 clone。这些内容都不是凭据（掩码还原不出 key、
  IP 本来就能从域名解析），所以做到改写历史 + 换掉控制台密码就够了。

## 凭据

本项目需要一个 InferHub **config 类型**的 API Key（能读价、能改价，但不能花钱 / 提现）。

- `config.json` **已在 `.gitignore` 中**，永远不要提交它。
- 一旦误提交：立刻在 dashboard **吊销该 key** 并重新生成，然后 `git filter-repo` 清理历史。

## 部署

- 默认只监听 `127.0.0.1`。
- 绑定非本机地址（`--host 0.0.0.0`）时会**强制生成访问 token**，所有 `/api` 请求必须携带；也可以用 `--token` 指定。
- 放在公网时请再套一层 HTTPS 反代（Caddy / Nginx），不要把明文 8787 直接暴露。
- 反代上的 Basic Auth 只是第一层：密码用长随机串，且**不要**在仓库/文档里写用户名。
- 服务器 SSH 只允许密钥登录（`PasswordAuthentication no`）；公网 IP 会进扫描器的名单，
  别把「没被人发现」当安全措施。
- 容器镜像默认以非 root（uid 10001）运行。

## 报告问题

发现安全问题请通过 GitHub Security Advisory 私下报告，不要开公开 issue。
