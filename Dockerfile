# syntax=docker/dockerfile:1

# ==============================================================================
# Stage 1 — Builder: compile self-contained virtualenv with uv
# ==============================================================================
FROM ghcr.io/astral-sh/uv:python3.13-bookworm-slim AS builder

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=0

WORKDIR /app

# Cache third-party dependencies before copying application source
COPY pyproject.toml uv.lock VERSION README.md ./
RUN uv sync --frozen --no-install-project --no-dev

# Copy package modules and install non-editable wheel into /app/.venv
COPY schemas ./schemas
COPY validator ./validator
COPY indexer ./indexer
COPY gateway ./gateway
COPY contacts ./contacts
COPY proposer ./proposer
COPY digest ./digest
COPY staging_ai ./staging_ai
COPY whatsapp ./whatsapp
RUN uv sync --frozen --no-dev --no-editable

# ==============================================================================
# Stage 2 — Runtime: minimal non-root image with git for webhook fast-forwards
# ==============================================================================
FROM python:3.13-slim AS runtime

LABEL org.opencontainers.image.title="company-brain-for-asso" \
      org.opencontainers.image.description="Multi-level secure MCP knowledge base (Git + SQLite FTS5 + FastMCP) for associations" \
      org.opencontainers.image.source="https://github.com/aristidewafo/company-brain-for-asso" \
      org.opencontainers.image.licenses="MIT"

# Runtime-only dependency: git + ca-certificates for `brain-indexer` (`git pull --ff-only`) and `proposer` (`local_git`)
RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        ca-certificates \
        git \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --gid 10001 brain \
    && useradd --uid 10001 --gid 10001 --create-home --home-dir /home/brain --shell /usr/sbin/nologin brain \
    && install -d -o brain -g brain -m 0750 \
        /app \
        /data \
        /data/db \
        /data/repos \
        /data/audit \
        /data/contacts \
        /data/staging \
        /data/whatsapp

WORKDIR /app

COPY --from=builder --chown=brain:brain /app/.venv /app/.venv
COPY --from=builder --chown=brain:brain /app/VERSION /app/VERSION

ENV PATH="/app/.venv/bin:$PATH" \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    BRAIN_DB_DIR="/data/db" \
    BRAIN_AUDIT_LOG="/data/audit/audit.jsonl" \
    BRAIN_CONTACTS_DB="/data/contacts/contacts.db" \
    BRAIN_STAGING_DIR="/data/staging" \
    WHATSAPP_LEDGER_DB="/data/whatsapp/ledger.db" \
    BRAIN_PORT="8000"

USER brain

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD ["python", "-c", "import os, sys, urllib.request; port = os.environ.get('BRAIN_PORT', '8000'); resp = urllib.request.urlopen(f'http://127.0.0.1:{port}/healthz', timeout=3); sys.exit(0 if resp.status == 200 else 1)"]

CMD ["brain-gateway", "serve", "--transport", "http", "--host", "0.0.0.0", "--port", "8000"]
