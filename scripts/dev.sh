#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PID_DIR="$ROOT_DIR/.pids"
mkdir -p "$PID_DIR"

DB_SSH_HOST="${DB_SSH_HOST:-xq.jjol.cn}"
USER="${USER:-root}"
LOCAL_DB_PORT="${LOCAL_DB_PORT:-5433}"
REMOTE_DB_PORT="${REMOTE_DB_PORT:-5432}"

PYTHON_EXE="${PYTHON_EXE:-C:/invest/.venv/Scripts/python.exe}"
BACKEND_PORT="${BACKEND_PORT:-8000}"

TUNNEL_PID_FILE="$PID_DIR/ssh_tunnel.pid"
BACKEND_PID_FILE="$PID_DIR/backend.pid"

port_in_use() {
  local port="$1"
  # Windows netstat via cmd.exe; returns 0 if there is a LISTENING entry.
  cmd.exe /c "netstat -ano | findstr LISTENING | findstr :${port}" >/dev/null 2>&1
}

pick_free_port() {
  local start="$1"
  local end="$2"
  local p
  for p in $(seq "$start" "$end"); do
    if ! port_in_use "$p"; then
      echo "$p"
      return 0
    fi
  done
  return 1
}

cleanup() {
  set +e
  if [ -f "$BACKEND_PID_FILE" ]; then
    BPID=$(cat "$BACKEND_PID_FILE" 2>/dev/null)
    if [ -n "${BPID:-}" ]; then
      taskkill //PID "$BPID" //F >/dev/null 2>&1 || true
    fi
    rm -f "$BACKEND_PID_FILE"
  fi

  if [ -f "$TUNNEL_PID_FILE" ]; then
    TPID=$(cat "$TUNNEL_PID_FILE" 2>/dev/null)
    if [ -n "${TPID:-}" ]; then
      taskkill //PID "$TPID" //F >/dev/null 2>&1 || true
    fi
    rm -f "$TUNNEL_PID_FILE"
  fi
}
trap cleanup EXIT

cd "$ROOT_DIR"

# Pick a free local port for the SSH tunnel.
if port_in_use "$LOCAL_DB_PORT"; then
  echo "Local port ${LOCAL_DB_PORT} is already in use; searching for a free port..."
  FREE_PORT=$(pick_free_port 5433 5440 || true)
  if [ -z "${FREE_PORT:-}" ]; then
    echo "No free port found in range 5433-5440."
    echo "Close the process using 5433 or set LOCAL_DB_PORT to an available port."
    exit 1
  fi
  LOCAL_DB_PORT="$FREE_PORT"
  echo "Using LOCAL_DB_PORT=${LOCAL_DB_PORT}"
fi

# Generate/refresh backend/.env so DATABASE_URL uses the selected tunnel port.
if [ -f "$ROOT_DIR/backend/invest_db_credentials.txt" ]; then
  echo "Refreshing backend/.env for tunnel (port ${LOCAL_DB_PORT})..."
  LOCAL_DB_PORT="$LOCAL_DB_PORT" bash "$ROOT_DIR/scripts/config_local_env.sh" >/dev/null
fi

# Ensure backend deps are installed
"$PYTHON_EXE" -c "import fastapi, sqlalchemy, psycopg" >/dev/null 2>&1 || {
  echo "Installing backend dependencies..."
  "$PYTHON_EXE" -m pip install -e "$ROOT_DIR/backend" >/dev/null
}

# Ensure frontend deps are installed
if [ ! -d "$ROOT_DIR/frontend/node_modules" ]; then
  echo "Installing frontend dependencies..."
  (cd "$ROOT_DIR/frontend" && npm install --no-fund --no-audit >/dev/null)
fi

echo "[1/3] Starting SSH tunnel (localhost:${LOCAL_DB_PORT} -> ${DB_SSH_HOST}:127.0.0.1:${REMOTE_DB_PORT})"
ssh -N \
  -o ExitOnForwardFailure=yes \
  -L "${LOCAL_DB_PORT}:127.0.0.1:${REMOTE_DB_PORT}" \
  "${USER}@${DB_SSH_HOST}" &
TUNNEL_PID=$!
# On Git Bash, $! is a POSIX PID but taskkill needs the Windows PID.
# Fortunately for ssh.exe it is usually the same; if not, use scripts/stop.sh.
echo "$TUNNEL_PID" > "$TUNNEL_PID_FILE"

sleep 1

# Fail fast if tunnel did not start (e.g. port bind error).
if ! kill -0 "$TUNNEL_PID" >/dev/null 2>&1; then
  echo "SSH tunnel failed to start."
  echo "Tip: check port conflicts or SSH auth; try setting LOCAL_DB_PORT=5434."
  exit 1
fi

echo "[2/3] Starting backend (FastAPI) on :${BACKEND_PORT}"
cd "$ROOT_DIR"
"$PYTHON_EXE" -m uvicorn app.main:app --app-dir backend --reload --host 127.0.0.1 --port "$BACKEND_PORT" &
BACKEND_PID=$!
echo "$BACKEND_PID" > "$BACKEND_PID_FILE"

sleep 1

echo "[3/3] Starting frontend (Vite)"
cd "$ROOT_DIR/frontend"
npm run dev
