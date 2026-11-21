#!/bin/sh
# 增量部署：清理旧源码 -> 解包 -> 重建 -> 重启 -> 自检（数据目录不动）
set -e
TS=$(date +%Y%m%d-%H%M%S)
cp -a /opt/inferhub-pricer/data "/opt/inferhub-pricer/data.bak.$TS"
docker tag inferhub-pricer:latest inferhub-pricer:prev 2>/dev/null || true
echo "backup=/opt/inferhub-pricer/data.bak.$TS"

# 解包前先把"这次会被覆盖的顶层路径"删掉。
# 为什么必须这么做：tar 只覆盖同名文件，**不会删除仓库里已经删掉的文件**。
# 服务器上残留的旧 .tsx 会被 Docker 里的 tsc 一起编译 —— 2026-11-22 发 v4.7.0
# 就是这么炸的（服务器里还留着 MarketTable.tsx / ModelTable.tsx / PriceDialog.tsx，
# 它们引用早已删除的 myUnits / follow，`npm run build` 直接 TS2339）。
# 只删"这次档案里会提供的顶层名字"；data / Dockerfile.deploy / docker-compose.yml
# 是线上权威文件，永远不动。
tar -tzf /tmp/pricer.tgz | sed -e 's#^pricer/##' -e 's#/.*##' | sort -u | while IFS= read -r name; do
    case "$name" in
        ""|data|Dockerfile.deploy|docker-compose.yml) continue ;;
    esac
    rm -rf "/opt/inferhub-pricer/$name"
done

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
