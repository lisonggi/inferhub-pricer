# 安全说明

## 凭据

本项目需要一个 InferHub **config 类型**的 API Key（能读价、能改价，但不能花钱 / 提现）。

- `config.json` **已在 `.gitignore` 中**，永远不要提交它。
- 提交前自查：

  ```bash
  git ls-files | findstr config.json     # Windows
  git ls-files | grep config.json        # macOS / Linux
  ```

  只应该看到 `config.example.json`。
- 一旦误提交：立刻在 dashboard **吊销该 key** 并重新生成，然后 `git filter-repo` 清理历史。

## 部署

- 默认只监听 `127.0.0.1`。
- 绑定非本机地址（`--host 0.0.0.0`）时会**强制生成访问 token**，所有 `/api` 请求必须携带；也可以用 `--token` 指定。
- 放在公网时请再套一层 HTTPS 反代（Caddy / Nginx），不要把明文 8787 直接暴露。
- 容器镜像默认以非 root（uid 10001）运行。

## 报告问题

发现安全问题请通过 GitHub Security Advisory 私下报告，不要开公开 issue。
