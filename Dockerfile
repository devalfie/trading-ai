# ============================================================
# Trading AI — Dockerfile
# Multi-stage build for lean production image
# ============================================================

# ── Stage 1: Builder ─────────────────────────────────────────
FROM python:3.12-slim AS builder

WORKDIR /build

# System deps for native extensions (numpy, scipy, ta-lib)
RUN apt-get update && apt-get install -y --no-install-recommends \
    build-essential \
    gcc \
    g++ \
    libgomp1 \
    && rm -rf /var/lib/apt/lists/*

# Copy only dependency files first (cache layer)
COPY pyproject.toml ./
COPY src/ ./src/

# Install into a prefix directory for easy copying
RUN pip install --no-cache-dir --prefix=/install ".[all]" 2>/dev/null || \
    pip install --no-cache-dir --prefix=/install . 

# ── Stage 2: Runtime ─────────────────────────────────────────
FROM python:3.12-slim AS runtime

# Runtime system libraries only
RUN apt-get update && apt-get install -y --no-install-recommends \
    libgomp1 \
    curl \
    && rm -rf /var/lib/apt/lists/*

# Non-root user for security
RUN groupadd -r trader && useradd -r -g trader -d /app -s /sbin/nologin trader

WORKDIR /app

# Copy installed packages
COPY --from=builder /install /usr/local

# Copy application source
COPY src/ ./src/
COPY config/ ./config/
COPY scripts/ ./scripts/

# Create necessary directories
RUN mkdir -p logs models/saved data && \
    chown -R trader:trader /app

USER trader

# Health check — verify the package imports cleanly
HEALTHCHECK --interval=30s --timeout=10s --start-period=5s --retries=3 \
    CMD python -c "from trading_ai.core.models import Bar; print('OK')" || exit 1

EXPOSE 8050

ENV PYTHONPATH=/app/src \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

# Default: start dashboard; override for backtest / live
# Listens on all interfaces *inside* the container; publish with -p 127.0.0.1:8050:8050
CMD ["python", "-m", "trading_ai.main", "dashboard", "--host", "0.0.0.0"]
