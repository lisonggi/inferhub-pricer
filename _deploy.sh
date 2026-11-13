#!/bin/sh
# 在服务器上执行：备份 -> 解包 -> 重建镜像 -> 重启 -> 自检
set -e

TS=$(date +%Y%m%d-%H%M%S)
echo "=== 1) 备份数据 + 旧镜像 ==="
cp -a /opt/inferhub-pricer/data "/opt/inferhub-pricer/data.bak.$TS"
docker tag inferhub-pricer:latest inferhub-pricer:prev 2>/dev/null || true
echo "backup: /opt/inferhub-pricer/data.bak.$TS"

echo "=== 2) 解包（不覆盖 data 与 Dockerfile.deploy）==="
tar -xzf /tmp/pricer.tgz -C /opt/inferhub-pricer --strip-components=1 \
    --exclude=data --exclude=Dockerfile.deploy
grep -n '__version__' /opt/inferhub-pricer/inferhub_pricer/__about__.py

echo "=== 3) 重建镜像 ==="
cd /opt/inferhub-pricer
docker compose build 2>&1 | tail -6

echo "=== 4) 重启 ==="
docker compose up -d
sleep 8
docker ps --filter name=inferhub-pricer --format '{{.Names}} {{.Status}} {{.Image}}'
