# syntax=docker/dockerfile:1

# ---- Stage 1: build the React SPA
FROM node:22-alpine AS web
WORKDIR /web
COPY frontend/package.json frontend/package-lock.json ./
RUN npm ci --no-audit --no-fund
COPY frontend/ ./
RUN npm run build

# ---- Stage 2: Litestream, which copies the database to the backup server's bucket (README "Backup server").
# Built from its v0.5.19 source with the fixed dependencies in docker/litestream/go.mod (its release binary
# carries a HIGH go-jose CVE). Every module is checked against go.sum and Go's checksum database.
FROM --platform=$BUILDPLATFORM golang:1.26.11-alpine AS litestream
ARG TARGETOS
ARG TARGETARCH
ARG LITESTREAM_VERSION=v0.5.19
ENV CGO_ENABLED=0 GOTOOLCHAIN=local GOFLAGS=-trimpath
WORKDIR /build
COPY docker/litestream/ ./
RUN go mod download \
 && GOOS=${TARGETOS:-linux} GOARCH=${TARGETARCH:-amd64} go build -ldflags "-s -w -X main.Version=${LITESTREAM_VERSION}" \
      -o /usr/local/bin/litestream github.com/benbjohnson/litestream/cmd/litestream

# ---- Stage 3: Python runtime
FROM python:3.15-slim
ARG APP_UID=568
ARG APP_GID=568
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    DATA_PATH=/data \
    STATIC_DIR=/app/static \
    XDG_CACHE_HOME=/tmp/cache \
    FORWARDED_ALLOW_IPS=127.0.0.1
WORKDIR /app

# Debian security fixes the published python:3.13-slim doesn't carry yet (zlib, OpenSSL, zstd so far):
# upgrade the installed packages at build time so the image scan doesn't wait for a new base image.
RUN apt-get update \
 && apt-get upgrade -y --no-install-recommends \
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

# The request gives up after 2 s, well inside --timeout, so Docker never has to kill a hung check.
# Run with an init process (compose `init: true`) so exited checks are reaped.
HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
  CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/api/health', timeout=2).status == 200 else 1)"

# Single worker on purpose: rotation timers and WebSocket rooms live in this process.
# X-Forwarded-For is only believed from FORWARDED_ALLOW_IPS (your reverse proxy or tunnel), never from anyone:
# otherwise a client could fake its address and slip past the login and search rate limits.
CMD ["uvicorn", "--factory", "app.main:create_app", "--host", "0.0.0.0", "--port", "8000", \
     "--proxy-headers", "--no-server-header"]
