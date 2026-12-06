# syntax=docker/dockerfile:1

# ---- Stage 1: build the React SPA
FROM node:22-alpine AS web
WORKDIR /web
COPY frontend/package.json frontend/package-lock.json ./
RUN npm ci --no-audit --no-fund
COPY frontend/ ./
RUN npm run build

# ---- Stage 2: Litestream, which copies the database to the backup server's bucket (README "Backup server").
# Fetched on the build machine for the target CPU and checked against the release's published checksums.
FROM --platform=$BUILDPLATFORM node:22-alpine AS litestream
ARG TARGETARCH
ARG LITESTREAM_VERSION=0.5.19
RUN case "${TARGETARCH:-amd64}" in \
      amd64) arch=x86_64; sum=35d6df14ea5462e442a56f819318a6fd305ae7d9f8a5d9b71b27662124c2ec87 ;; \
      arm64) arch=arm64;  sum=031b0929c903a52b3a90177f16c168b837bd01978027237806fdca88bbd970f9 ;; \
      *) echo "No Litestream build for ${TARGETARCH}" >&2; exit 1 ;; \
    esac \
 && wget -qO /tmp/litestream.tar.gz \
      "https://github.com/benbjohnson/litestream/releases/download/v${LITESTREAM_VERSION}/litestream-${LITESTREAM_VERSION}-linux-${arch}.tar.gz" \
 && echo "${sum}  /tmp/litestream.tar.gz" | sha256sum -c - \
 && tar -xzf /tmp/litestream.tar.gz -C /usr/local/bin litestream

# ---- Stage 3: Python runtime
FROM python:3.13-slim
ARG APP_UID=568
ARG APP_GID=568
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    DATA_PATH=/data \
    STATIC_DIR=/app/static \
    XDG_CACHE_HOME=/tmp/cache \
    FORWARDED_ALLOW_IPS=127.0.0.1
WORKDIR /app

# Debian security fix the published python:3.13-slim doesn't carry yet (CVE-2026-85091, zlib heap overflow).
# Drop this once `trivy image python:3.13-slim` stops listing zlib1g.
RUN apt-get update \
 && apt-get install -y --no-install-recommends --only-upgrade zlib1g \
 && rm -rf /var/lib/apt/lists/*

COPY backend/requirements.txt ./
# pip itself isn't needed at run time, and its vendored libraries carry CVEs of their own: remove it.
RUN pip install --no-cache-dir -r requirements.txt \
 && python -m pip uninstall -y pip

COPY VERSION ./VERSION
COPY backend/app ./app
COPY backend/scripts ./scripts
COPY --from=web /web/dist ./static
COPY --from=litestream /usr/local/bin/litestream /usr/local/bin/litestream

# 568 is the TrueNAS "apps" user; override with --build-arg or compose "user:".
RUN groupadd -g ${APP_GID} apps 2>/dev/null || true \
 && useradd -u ${APP_UID} -g ${APP_GID} -M -d /app -s /usr/sbin/nologin apps 2>/dev/null || true \
 && mkdir -p /data && chown ${APP_UID}:${APP_GID} /data
USER ${APP_UID}:${APP_GID}
VOLUME ["/data"]
EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
  CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/api/health', timeout=4).status == 200 else 1)"

# Single worker on purpose: rotation timers and WebSocket rooms live in this process.
# X-Forwarded-For is only believed from FORWARDED_ALLOW_IPS (your reverse proxy or tunnel), never from anyone:
# otherwise a client could fake its address and slip past the login and search rate limits.
CMD ["uvicorn", "--factory", "app.main:create_app", "--host", "0.0.0.0", "--port", "8000", \
     "--proxy-headers", "--no-server-header"]
