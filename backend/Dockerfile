FROM python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016

ARG INSTALL_PLAYWRIGHT=true
ARG PIP_INDEX_URL=""

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PYTHONPATH=/app \
    DATA_DIR=/app/data

WORKDIR /app

# 1. System dependencies (including libatomic1 required by modern Playwright Node driver)
RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates \
    curl \
    libxml2 \
    libxslt1.1 \
    libatomic1 \
    && rm -rf /var/lib/apt/lists/*

# Install the exact lock before copying frequently edited code.
ARG PLAYWRIGHT_DOWNLOAD_HOST=""
ENV UV_PROJECT_ENVIRONMENT=/opt/venv \
    UV_LINK_MODE=copy \
    PATH=/opt/venv/bin:$PATH \
    PLAYWRIGHT_BROWSERS_PATH=/opt/browsers
COPY pyproject.toml uv.lock ./
RUN set -eu; \
    python -m pip install --no-cache-dir uv==0.13.15; \
    set -- --frozen --no-dev --no-install-project --no-cache; \
    if [ "$INSTALL_PLAYWRIGHT" = true ]; then set -- "$@" --extra playwright; fi; \
    uv sync "$@"; \
    if [ "$INSTALL_PLAYWRIGHT" = true ]; then \
      [ -n "$PLAYWRIGHT_DOWNLOAD_HOST" ] || unset PLAYWRIGHT_DOWNLOAD_HOST; \
      python -m playwright install --with-deps chromium; \
      rm -rf /var/lib/apt/lists/*; \
    fi

COPY app /app/app
RUN groupadd --gid 10001 echobox && useradd -M --uid 10001 --gid 10001 echobox && \
    install -d -m 0700 -o echobox -g echobox /app/data /app/data/media
ENV HOME=/tmp
USER 10001:10001

EXPOSE 8000

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--no-proxy-headers", "--no-access-log"]
