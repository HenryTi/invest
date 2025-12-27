#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PYTHON_EXE="${PYTHON_EXE:-C:/invest/.venv/Scripts/python.exe}"

cd "$ROOT_DIR"

echo "[1/3] Backend deps (pip install -e backend)"
"$PYTHON_EXE" -m pip install -e backend

echo "[2/3] Frontend deps (npm install)"
cd "$ROOT_DIR/frontend"
npm install --no-fund --no-audit

cd "$ROOT_DIR"

echo "[3/3] Backend env (generate backend/.env for SSH tunnel)"
if [ -f "$ROOT_DIR/backend/invest_db_credentials.txt" ]; then
  LOCAL_DB_PORT="${LOCAL_DB_PORT:-5433}" bash "$ROOT_DIR/scripts/config_local_env.sh"
else
  echo "backend/invest_db_credentials.txt not found; skipping env generation."
  echo "Create backend/.env by copying backend/.env.example and filling password."
fi

echo "Setup done. Run: bash scripts/dev.sh"
