# MailVerdict Dockerfile
# Multi-stage build: base -> dev (hot-reload) -> prod (baked source)

# =============================================================================
# Base stage: Python runtime + uv
# =============================================================================
FROM python:3.15-slim AS base

RUN apt-get update && apt-get install -y --no-install-recommends \
    curl \
    gosu \
    libpq-dev \
    tesseract-ocr \
    tesseract-ocr-deu \
    tesseract-ocr-eng \
    tesseract-ocr-nld \
    && rm -rf /var/lib/apt/lists/*

RUN useradd -m -u 1000 appuser

WORKDIR /app

# Nobody injects code into a running interpreter that holds people's keys.
ENV PYTHON_DISABLE_REMOTE_DEBUG=1

COPY --from=ghcr.io/astral-sh/uv:latest /uv /usr/local/bin/uv

# =============================================================================
# Dev stage: deps cached in image, source mounted at runtime
# =============================================================================
FROM base AS dev

COPY pyproject.toml README.md ./
COPY keeper/pyproject.toml ./keeper/
COPY keeper/src ./keeper/src
RUN mkdir -p src/mail_verdict && touch src/mail_verdict/__init__.py
RUN uv pip install --system --no-cache-dir -e ".[dev]"

# Make site-packages writable for uid 1000 (userns_mode: keep-id compatibility)
RUN SITE_PKG=$(python3 -c "import sysconfig; print(sysconfig.get_path('purelib'))") && \
    chmod -R a+rw "$SITE_PKG/_mail_verdict.pth" "$SITE_PKG/mail_verdict.egg-info" 2>/dev/null || true && \
    chown -R 1000:1000 /app

# --max-time bounds curl itself rather than relying on --timeout to kill
# it -- --reload keeps the listening socket open across a worker crash
# (see compose.dev.yaml), so a plain curl -sf can hang on a connection
# that will never get a response instead of failing outright.
HEALTHCHECK --interval=5s --timeout=5s --retries=6 --start-period=30s \
    CMD curl -sf --max-time 3 http://localhost:8080/api/health || exit 1

COPY docker/entrypoint-dev.sh /entrypoint.sh
RUN chmod +x /entrypoint.sh
ENTRYPOINT ["/entrypoint.sh"]

# =============================================================================
# UI build stage: Next.js static export
# =============================================================================
FROM node:26-slim AS ui-build

WORKDIR /ui
COPY ui/package.json ui/package-lock.json ./
RUN npm ci --ignore-scripts
COPY ui/ ./
RUN npm run build

# =============================================================================
# Prod stage: source baked in, minimal image
# =============================================================================
FROM base AS prod

COPY pyproject.toml README.md ./
COPY keeper/pyproject.toml ./keeper/
COPY keeper/src ./keeper/src
RUN mkdir -p src/mail_verdict && touch src/mail_verdict/__init__.py \
    && uv pip install --system --no-cache-dir .

COPY src/ ./src/
COPY config/ ./config/
COPY alembic/ ./alembic/
COPY alembic.ini ./
COPY --from=ui-build /ui/build ./ui/build

RUN uv pip install --system --no-cache-dir --no-deps .

# No HEALTHCHECK: it would run a program in this container every few seconds, which the server
# reports as a stranger. Ask GET /api/health from outside.

COPY docker/entrypoint-prod.sh /entrypoint.sh
RUN chmod +x /entrypoint.sh && mkdir -p /app/data && chown appuser /app/data
USER appuser
ENTRYPOINT ["/entrypoint.sh"]
