#!/bin/sh
# 增量部署：解包 -> 重建 -> 重启 -> 自检（数据目录不动）
set -e
TS=$(date +%Y%m%d-%H%M%S)
cp -a /opt/inferhub-pricer/data "/opt/inferhub-pricer/data.bak.$TS"
docker tag inferhub-pricer:latest inferhub-pricer:prev 2>/dev/null || true
echo "backup=/opt/inferhub-pricer/data.bak.$TS"

tar -xzf /tmp/pricer.tgz -C /opt/inferhub-pricer --strip-components=1 \
    --exclude=data --exclude=Dockerfile.deploy
grep -n '__version__' /opt/inferhub-pricer/inferhub_pricer/__about__.py

cd /opt/inferhub-pricer
docker compose build 2>&1 | tail -3
docker compose up -d 2>&1 | tail -3
sleep 10
docker ps --filter name=inferhub-pricer --format '{{.Names}} {{.Status}}'
curl -s --max-time 20 http://127.0.0.1:8787/api/status | head -c 200
echo
