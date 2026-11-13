# syntax=docker/dockerfile:1

# ---------- 1) 构建前端 ----------
FROM node:22-alpine AS web
WORKDIR /app/web
COPY web/package.json web/package-lock.json ./
RUN npm ci
COPY web/ ./
RUN npm run build

# ---------- 2) 运行环境 ----------
FROM python:3.13-slim AS runtime
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    INFERHUB_DATA_DIR=/data \
    INFERHUB_WEB_DIST=/app/web/dist

WORKDIR /app
COPY pyproject.toml README.md LICENSE hatch_build.py ./
COPY inferhub_pricer ./inferhub_pricer
RUN pip install --no-cache-dir . && rm -rf /app/inferhub_pricer

COPY --from=web /app/web/dist /app/web/dist

# 配置/状态/日志放 /data（挂载卷即可持久化）
RUN useradd --create-home --uid 10001 app \
    && mkdir -p /data \
    && chown -R app:app /app /data
COPY config.example.json /data/config.example.json

USER app
VOLUME ["/data"]
EXPOSE 8787

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
  CMD ["python", "-c", "import urllib.request;urllib.request.urlopen('http://127.0.0.1:8787/api/health',timeout=4)"]

# 默认只监听容器内，通过 -p 映射出去；对公网暴露请自行加 --token
CMD ["inferhub-pricer-web", "--host", "0.0.0.0", "--port", "8787"]
