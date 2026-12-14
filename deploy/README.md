# deploy/ —— 线上那套部署文件的**备份**

服务器 `/opt/inferhub-pricer` 上有四个文件**不在仓库的构建流程里**，但它们决定了线上怎么跑。
这里放一份原样拷贝，免得哪天服务器挂了要重搭时缺东西。

| 这里的备份 | 线上真正生效的位置 | 作用 |
|---|---|---|
| `Dockerfile.deploy` | `/opt/inferhub-pricer/Dockerfile.deploy` | `docker compose build` 用的 Dockerfile（前端在镜像里 build） |
| `_deploy.sh` | `/opt/inferhub-pricer/_deploy.sh` | 发版脚本：备份 data → tag prev → **清旧源码** → 解包 → build → up -d → 自检（tar 不删旧文件，残留的 .tsx 会被 tsc 编译）|
| `docker-compose.yml` | `/opt/inferhub-pricer/docker-compose.yml` | 只用于 `build`（host 网络、`./data:/data`、健康检查）。**线上运行由 `/root/mig/stack` 的 project `prod` 管理**（service `inferhub-pricer`）；`_deploy.sh` 会按容器标签自动找对项目再 `up -d` |
| `gateway-30-ihub.conf` | `gateway-nginx` 容器内 `/etc/nginx/conf.d/30-ihub.conf` | 公网入口：443 + Basic Auth + SSE 不缓冲 |

**权威永远是线上那份。** 这里只是快照：

- 改了线上文件 → 记得同步回这里（`scp srv:/opt/inferhub-pricer/_deploy.sh deploy/`）
- 要用这里的东西重建服务器 → 拷回对应位置，再按 `AGENTS.md` §10 走一遍

## 为什么 `Dockerfile.deploy` 不在仓库根目录

`_deploy.sh` 解包时带 `--exclude=data --exclude=Dockerfile.deploy`，目的是**不让发版覆盖线上
的部署文件**（部署形态和发版包解耦）。所以它只存在于服务器上；这里的副本是备份，不是构建输入。

## 重建一台服务器（最简）

```sh
# 1) 装 docker + compose
# 2) 建目录，放这四个文件
mkdir -p /opt/inferhub-pricer/data
# Dockerfile.deploy / _deploy.sh / docker-compose.yml 放到 /opt/inferhub-pricer/
# 3) 首次要把代码也放进去（_deploy.sh 只解包，不 clone）
#    本地：git archive --format=tar.gz --prefix=pricer/ -o pricer.tgz HEAD
#    scp pricer.tgz srv:/tmp/pricer.tgz && ssh srv "tar -xzf /tmp/pricer.tgz -C /opt/inferhub-pricer --strip-components=1 --exclude=data"
# 4) 放配置：/opt/inferhub-pricer/data/config.json（至少要有 api_key；照 config.example.json 抄）
# 5) cd /opt/inferhub-pricer && docker compose build && docker compose up -d
# 6) 网关那层：把 gateway-30-ihub.conf 放进 nginx 的 conf.d，补证书与 htpasswd，reload
```
