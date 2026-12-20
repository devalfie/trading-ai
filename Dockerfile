# ============================================================
# Trading AI — container image
# Engine + private phone API (`trading-ai run --with-api`) and the backup tool.
# See docs/deployment.md. Build:  docker compose build
# ============================================================

# ── Stage 1: build wheels ────────────────────────────────────
FROM python:3.12-slim AS builder

RUN apt-get update && apt-get install -y --no-install-recommends \
        build-essential \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /build
COPY pyproject.toml README.md ./
COPY src/ ./src/

# Extras baked into the image. torch/rl are large and optional; add them with
#   docker compose build --build-arg EXTRAS=alpaca,api,postgres,torch
ARG EXTRAS=alpaca,api,postgres
RUN python -m venv /opt/venv \
    && /opt/venv/bin/pip install --no-cache-dir --upgrade pip \
    && /opt/venv/bin/pip install --no-cache-dir ".[${EXTRAS}]"

# ── Stage 2: runtime ─────────────────────────────────────────
FROM python:3.12-slim AS runtime

# libgomp1: xgboost/lightgbm.  postgresql-client: pg_dump/pg_restore for backups.
RUN apt-get update && apt-get install -y --no-install-recommends \
        libgomp1 \
        postgresql-client \
    && rm -rf /var/lib/apt/lists/*

# Fixed UID/GID so files in the bind-mounted ./data and ./logs belong to your
# host user. Match them to `id -u` / `id -g` if yours aren't 1000.
ARG APP_UID=1000
ARG APP_GID=1000
RUN groupadd -g "${APP_GID}" trader \
    && useradd -u "${APP_UID}" -g trader -d /app -s /usr/sbin/nologin trader

COPY --from=builder /opt/venv /opt/venv

WORKDIR /app
COPY config/ ./config/
COPY scripts/backup.py ./scripts/backup.py
COPY scripts/dr_drill.py ./scripts/dr_drill.py
COPY deploy/run-engine.sh /usr/local/bin/run-engine
RUN mkdir -p data/backups logs models/saved \
    && chown -R trader:trader /app \
    && chmod 0755 /usr/local/bin/run-engine

ENV PATH=/opt/venv/bin:$PATH \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    TRADING_API_HOST=127.0.0.1 \
    TRADING_API_PORT=8765

USER trader

# The API answers /healthz without a token, but only to loopback/Tailscale.
HEALTHCHECK --interval=30s --timeout=5s --start-period=60s --retries=3 \
    CMD ["python", "-c", "import os, urllib.request; urllib.request.urlopen('http://127.0.0.1:%s/healthz' % os.environ.get('TRADING_API_PORT', '8765'), timeout=4)"]

# SIGTERM stops the engine gracefully: history is flushed and open positions
# are left alone (add --flatten-on-exit to the command to close them instead).
STOPSIGNAL SIGTERM

ENTRYPOINT ["run-engine"]
