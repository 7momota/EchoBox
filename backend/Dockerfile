FROM python:3.12-slim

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

# 2. Configure optional PyPI mirror and install Playwright + Chromium FIRST
#    so future Python package additions in pyproject.toml never re-download Chromium!
ARG PLAYWRIGHT_DOWNLOAD_HOST=""
RUN if [ -n "$PIP_INDEX_URL" ]; then \
      pip config set global.index-url "$PIP_INDEX_URL"; \
    fi && \
    pip install --upgrade pip && \
    if [ "$INSTALL_PLAYWRIGHT" = "true" ]; then \
      pip install playwright && \
      ( [ -n "$PLAYWRIGHT_DOWNLOAD_HOST" ] || unset PLAYWRIGHT_DOWNLOAD_HOST; playwright install --with-deps chromium ) && \
      rm -rf /var/lib/apt/lists/*; \
    fi

# 3. Install Python dependencies from pyproject.toml BEFORE copying app source
COPY pyproject.toml /app/pyproject.toml
RUN mkdir -p /app/app && touch /app/app/__init__.py && \
    pip install --config-settings editable_mode=compat -e .

# 4. Copy application source last so code edits rebuild in ~1 second
COPY app /app/app
RUN mkdir -p /app/data/media

EXPOSE 8000

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--no-proxy-headers", "--no-access-log"]
