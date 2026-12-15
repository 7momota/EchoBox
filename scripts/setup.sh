#!/usr/bin/env bash
# EchoBox one-click self-hosted setup script (Linux / macOS)
# Safe to re-run: preserves existing .env, secrets, and data/.
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
MODE="docker"
PORT_OVERRIDE=""
PROJECT_NAME=""
CONTAINER_NAME=""
SKIP_PLAYWRIGHT="false"
DRY_RUN="false"
ENV_ONLY="false"

usage() {
  cat <<'EOF'
EchoBox One-Click Setup (Linux / macOS)

Usage:
  ./scripts/setup.sh [options]

Options:
  --mode <docker|local>      Deployment mode (default: docker)
  --port <port>              Override listen port on 127.0.0.1 (default: .env PORT or 8000)
  --project-name <name>      Custom Docker Compose project name (for isolated instances)
  --container-name <name>    Custom Docker container name (default: echobox-backend)
  --skip-playwright          Build Docker image without Playwright/Chromium (lighter footprint)
  --env-only                 Only initialize and validate .env, do not start services
  --dry-run                  Validate prerequisites, .env, and port without starting services
  -h, --help                 Show this help message
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --mode)
      MODE="${2:-}"
      shift 2
      ;;
    --port)
      PORT_OVERRIDE="${2:-}"
      shift 2
      ;;
    --project-name)
      PROJECT_NAME="${2:-}"
      shift 2
      ;;
    --container-name)
      CONTAINER_NAME="${2:-}"
      shift 2
      ;;
    --skip-playwright)
      SKIP_PLAYWRIGHT="true"
      shift
      ;;
    --env-only)
      ENV_ONLY="true"
      shift
      ;;
    --dry-run)
      DRY_RUN="true"
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "[EchoBox] Unknown option: $1" >&2
      usage >&2
      exit 2
      ;;
  esac
done

if [[ "$MODE" != "docker" && "$MODE" != "local" ]]; then
  echo "[EchoBox] Invalid --mode '$MODE'. Expected 'docker' or 'local'." >&2
  exit 2
fi

cd "$ROOT_DIR"

log()  { printf '[EchoBox] %s\n' "$*"; }
warn() { printf '[EchoBox][WARN] %s\n' "$*" >&2; }
fail() { printf '[EchoBox][ERROR] %s\n' "$*" >&2; exit 1; }

generate_secret() {
  if command -v openssl >/dev/null 2>&1; then
    openssl rand -hex 32
  elif command -v python3 >/dev/null 2>&1; then
    python3 -c 'import secrets; print(secrets.token_hex(32))'
  else
    LC_ALL=C tr -dc 'a-f0-9' </dev/urandom | head -c 64
    printf '\n'
  fi
}

read_env_value() {
  local key="$1"
  local file="$2"
  local line
  line="$(grep -E "^${key}=" "$file" | tail -n 1 || true)"
  printf '%s' "${line#*=}" | tr -d '\r'
}

set_env_value() {
  local key="$1"
  local val="$2"
  local file="$3"
  local tmp
  tmp="$(mktemp "${file}.tmp.XXXXXX")"
  chmod 600 "$tmp"
  if grep -qE "^${key}=" "$file"; then
    awk -v k="$key" -v v="$val" '
      BEGIN { done = 0 }
      $0 ~ ("^" k "=") && !done { print k "=" v; done = 1; next }
      { print }
    ' "$file" >"$tmp"
  else
    cat "$file" >"$tmp"
    printf '\n%s=%s\n' "$key" "$val" >>"$tmp"
  fi
  mv "$tmp" "$file"
  chmod 600 "$file"
}

is_placeholder() {
  local val="$1"
  case "$val" in
    ""|"change-me-to-a-strong-random-token"|"change-me-to-a-32-char-random-secret"|"dev-access-token"|"dev-app-secret-change-in-production")
      return 0
      ;;
    *)
      return 1
      ;;
  esac
}

port_in_use() {
  local p="$1"
  if command -v python3 >/dev/null 2>&1; then
    python3 - "$p" <<'PY'
import socket, sys
s = socket.socket()
try:
    s.settimeout(0.5)
    s.connect(("127.0.0.1", int(sys.argv[1])))
    sys.exit(0)
except OSError:
    sys.exit(1)
finally:
    s.close()
PY
    return $?
  elif command -v ss >/dev/null 2>&1; then
    ss -ltn "sport = :$p" 2>/dev/null | grep -q ":$p"
    return $?
  fi
  return 1
}

check_health() {
  local p="$1"
  local url="http://127.0.0.1:${p}/health"
  if command -v curl >/dev/null 2>&1; then
    curl -fsS --max-time 3 "$url" 2>/dev/null | grep -q '"status":"ok"'
  elif command -v python3 >/dev/null 2>&1; then
    python3 - "$url" <<'PY'
import json, sys, urllib.request
try:
    with urllib.request.urlopen(sys.argv[1], timeout=3) as r:
        data = json.loads(r.read().decode("utf-8"))
        sys.exit(0 if data.get("status") == "ok" else 1)
except Exception:
    sys.exit(1)
PY
  else
    return 1
  fi
}

ENV_FILE="$ROOT_DIR/.env"
DATA_DIR="$ROOT_DIR/data"
GENERATED_NEW_ENV="false"
NEW_TOKEN=""

if [[ -f "$ENV_FILE" ]]; then
  log "Existing .env detected; preserving current secrets and configuration."
  chmod 600 "$ENV_FILE" 2>/dev/null || true
else
  [[ -f "$ROOT_DIR/.env.example" ]] || fail "Missing .env.example in $ROOT_DIR"
  umask 077
  cp "$ROOT_DIR/.env.example" "$ENV_FILE"
  chmod 600 "$ENV_FILE"
  NEW_TOKEN="$(generate_secret)"
  NEW_SECRET="$(generate_secret)"
  set_env_value "ACCESS_TOKEN" "$NEW_TOKEN" "$ENV_FILE"
  set_env_value "APP_SECRET" "$NEW_SECRET" "$ENV_FILE"
  if [[ -n "$PORT_OVERRIDE" ]]; then
    set_env_value "PORT" "$PORT_OVERRIDE" "$ENV_FILE"
  fi
  GENERATED_NEW_ENV="true"
  log "Created .env with freshly generated random credentials (mode 600)."
fi

CUR_TOKEN="$(read_env_value "ACCESS_TOKEN" "$ENV_FILE")"
CUR_SECRET="$(read_env_value "APP_SECRET" "$ENV_FILE")"
if is_placeholder "$CUR_TOKEN" || is_placeholder "$CUR_SECRET"; then
  fail "ACCESS_TOKEN or APP_SECRET in .env still uses a template/default value. Replace both with strong random values before starting."
fi

EFFECTIVE_PORT="${PORT_OVERRIDE:-$(read_env_value "PORT" "$ENV_FILE")}"
EFFECTIVE_PORT="${EFFECTIVE_PORT:-8000}"
if ! [[ "$EFFECTIVE_PORT" =~ ^[0-9]+$ ]] || (( EFFECTIVE_PORT < 1 || EFFECTIVE_PORT > 65535 )); then
  fail "Invalid port: $EFFECTIVE_PORT"
fi

# Match a regular Linux caller on bind mounts. Preserve explicit deployment overrides.
if [[ "$MODE" == "docker" && "$(uname -s)" == Linux ]]; then
  RUN_UID="${ECHOBOX_UID:-$(read_env_value ECHOBOX_UID "$ENV_FILE")}"
  RUN_GID="${ECHOBOX_GID:-$(read_env_value ECHOBOX_GID "$ENV_FILE")}"
  if [[ -z "$RUN_UID" || -z "$RUN_GID" ]]; then
    if [[ "$(id -u)" == 0 ]]; then
      RUN_UID="${RUN_UID:-10001}"
      RUN_GID="${RUN_GID:-10001}"
    else
      RUN_UID="${RUN_UID:-$(id -u)}"
      RUN_GID="${RUN_GID:-$(id -g)}"
    fi
  fi
  [[ "$RUN_UID" =~ ^[1-9][0-9]*$ && "$RUN_GID" =~ ^[1-9][0-9]*$ ]] || fail "Choose non-root numeric ECHOBOX_UID/GID."
  export ECHOBOX_UID="$RUN_UID" ECHOBOX_GID="$RUN_GID"
  if [[ "$GENERATED_NEW_ENV" == true ]]; then
    set_env_value ECHOBOX_UID "$RUN_UID" "$ENV_FILE"
    set_env_value ECHOBOX_GID "$RUN_GID" "$ENV_FILE"
  fi
  if [[ ! -e "$DATA_DIR" && "$(id -u)" == 0 ]]; then
    install -d -m 0700 -o "$RUN_UID" -g "$RUN_GID" "$DATA_DIR" "$DATA_DIR/media" "$DATA_DIR/releases"
  fi
fi

if [[ -d "$DATA_DIR" && -f "$DATA_DIR/echobox.db" ]]; then
  log "Existing database detected at $DATA_DIR/echobox.db; existing data will be preserved."
else
  mkdir -p "$DATA_DIR/media" "$DATA_DIR/releases"
fi

if [[ "$ENV_ONLY" == "true" ]]; then
  log "Environment initialized and validated (.env)."
  if [[ "$GENERATED_NEW_ENV" == "true" ]]; then
    printf '\n============================================================\n'
    printf ' First-time admin ACCESS_TOKEN (save now; not logged):\n'
    printf ' %s\n' "$NEW_TOKEN"
    printf '============================================================\n\n'
  fi
  exit 0
fi

if [[ "$MODE" == "docker" ]]; then
  command -v docker >/dev/null 2>&1 || fail "Docker is not installed. Install Docker Engine / Docker Desktop first, or run with --mode local."
  docker compose version >/dev/null 2>&1 || fail "Docker Compose v2 ('docker compose') is required."
  docker info >/dev/null 2>&1 || fail "Docker daemon is not running. Start Docker and retry."

  COMPOSE_ARGS=()
  if [[ -n "$PROJECT_NAME" ]]; then
    COMPOSE_ARGS+=(-p "$PROJECT_NAME")
  fi

  export PORT="$EFFECTIVE_PORT"
  if [[ -n "$CONTAINER_NAME" ]]; then
    export ECHOBOX_CONTAINER_NAME="$CONTAINER_NAME"
  fi
  if [[ "$SKIP_PLAYWRIGHT" == "true" ]]; then
    export INSTALL_PLAYWRIGHT="false"
  fi

  EXISTING_CONTAINER_ID="$(docker compose "${COMPOSE_ARGS[@]}" ps -q echobox 2>/dev/null || true)"
  if [[ -z "$EXISTING_CONTAINER_ID" ]] && port_in_use "$EFFECTIVE_PORT"; then
    fail "127.0.0.1:${EFFECTIVE_PORT} is already in use by another process. Free the port or pass --port <free-port>."
  fi

  docker compose "${COMPOSE_ARGS[@]}" config -q || fail "docker-compose.yml validation failed."
  if [[ "$DRY_RUN" == "true" ]]; then
    log "Dry run passed (mode=docker, port=${EFFECTIVE_PORT}, container=${ECHOBOX_CONTAINER_NAME:-echobox-backend})."
    exit 0
  fi

  log "Building and starting EchoBox via Docker Compose on 127.0.0.1:${EFFECTIVE_PORT}..."
  docker compose "${COMPOSE_ARGS[@]}" build echobox
  # A failed preflight must not replace the running container or chown an existing volume.
  docker compose "${COMPOSE_ARGS[@]}" run --no-deps --rm -T echobox sh -ec '
    test "$(id -u)" -ne 0
    for f in /app/data /app/data/echobox.db* /app/data/media /app/data/releases /app/data/backups; do
      if [ -e "$f" ]; then test -r "$f" && test -w "$f" || exit 1; fi
    done
  ' || fail "Check data/ permissions and ECHOBOX_UID/GID. Back up before migrating legacy root-owned files. See SECURITY.md."
  docker compose "${COMPOSE_ARGS[@]}" up -d --no-build
else
  PYTHON_BIN=""
  if [[ -x "$ROOT_DIR/backend/.venv/bin/python" ]]; then
    PYTHON_BIN="$ROOT_DIR/backend/.venv/bin/python"
  elif command -v python3 >/dev/null 2>&1; then
    PYTHON_BIN="$(command -v python3)"
  else
    fail "Python 3.12+ is required for --mode local."
  fi

  "$PYTHON_BIN" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 12) else 1)' || \
    fail "Python 3.12+ is required (found $("$PYTHON_BIN" --version 2>&1))."

  PID_FILE="$DATA_DIR/echobox.pid"
  OLD_PID=""
  if [[ -f "$PID_FILE" ]]; then
    OLD_PID="$(cat "$PID_FILE")"
    [[ "$OLD_PID" =~ ^[1-9][0-9]*$ && "$OLD_PID" != 1 ]] || fail "Invalid echobox.pid; check the local service."
    if ! kill -0 "$OLD_PID" 2>/dev/null; then
      OLD_PID=""
    else
      OLD_CMD="$(ps -p "$OLD_PID" -o args=)"
      [[ "$OLD_CMD" == *"$ROOT_DIR/backend/.venv/bin/python -m uvicorn app.main:app "* ]] || fail "PID does not belong to this EchoBox."
    fi
  fi
  if [[ -z "$OLD_PID" ]] && port_in_use "$EFFECTIVE_PORT"; then
    fail "127.0.0.1:${EFFECTIVE_PORT} is already in use by another process."
  fi

  if [[ "$DRY_RUN" == "true" ]]; then
    log "Dry run passed (mode=local, port=${EFFECTIVE_PORT})."
    exit 0
  fi

  if [[ ! -x "$ROOT_DIR/backend/.venv/bin/python" ]]; then
    log "Creating Python virtual environment at backend/.venv..."
    "$PYTHON_BIN" -m venv "$ROOT_DIR/backend/.venv"
  fi
  if [[ -n "$OLD_PID" ]]; then
    log "Stopping previous local EchoBox process (PID $OLD_PID)..."
    kill "$OLD_PID"
    for _ in {1..30}; do
      if ! kill -0 "$OLD_PID" 2>/dev/null; then break; fi
      sleep 1
    done
    if kill -0 "$OLD_PID" 2>/dev/null; then fail "Previous EchoBox process is still stopping."; fi
  fi
  "$ROOT_DIR/backend/.venv/bin/python" -m pip install uv==0.13.15
  UV_PROJECT_ENVIRONMENT="$ROOT_DIR/backend/.venv" "$ROOT_DIR/backend/.venv/bin/python" -m uv sync \
    --project "$ROOT_DIR/backend" --frozen --inexact --no-install-project

  log "Starting EchoBox locally on 127.0.0.1:${EFFECTIVE_PORT}..."
  export DATA_DIR="$DATA_DIR"
  export PORT="$EFFECTIVE_PORT"
  export PYTHONPATH="$ROOT_DIR/backend"
  nohup "$ROOT_DIR/backend/.venv/bin/python" -m uvicorn app.main:app \
    --host 127.0.0.1 --port "$EFFECTIVE_PORT" --no-access-log --no-proxy-headers \
    >"$DATA_DIR/echobox-stdout.log" 2>&1 &
  echo $! >"$PID_FILE"
fi

log "Waiting for http://127.0.0.1:${EFFECTIVE_PORT}/health ..."
HEALTH_OK="false"
for _ in $(seq 1 90); do
  if check_health "$EFFECTIVE_PORT"; then
    HEALTH_OK="true"
    break
  fi
  sleep 1
done

if [[ "$HEALTH_OK" != "true" ]]; then
  warn "Health check timed out on http://127.0.0.1:${EFFECTIVE_PORT}/health."
  if [[ "$MODE" == "docker" ]]; then
    warn "Inspect logs: docker compose logs --tail=60 echobox"
    warn "Check disk space (df -h) and port conflicts (ss -ltnp | grep ${EFFECTIVE_PORT})."
  else
    warn "Inspect logs: tail -n 60 $DATA_DIR/echobox-stdout.log"
  fi
  exit 1
fi

log "EchoBox is healthy and ready!"
printf '\n%s\n' '------------------------------------------------------------'
printf ' Web Console (local):  http://127.0.0.1:%s/\n' "$EFFECTIVE_PORT"
printf ' Health Check:         http://127.0.0.1:%s/health\n' "$EFFECTIVE_PORT"
printf ' Data Directory:       %s\n' "$DATA_DIR"
if [[ "$GENERATED_NEW_ENV" == "true" ]]; then
  printf '\n First-time ACCESS_TOKEN (copy now; stored only in .env):\n'
  printf '   %s\n' "$NEW_TOKEN"
else
  printf '\n Existing .env credentials were preserved (not printed).\n'
fi
printf '\n Android tip: 127.0.0.1 on a phone points to the phone itself.\n'
printf ' Configure a trusted HTTPS reverse proxy (Caddy/Nginx) before\n'
printf ' connecting the Android app. See docs/DEPLOYMENT.md.\n'
printf '%s\n' '------------------------------------------------------------'
