#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
LOCAL_DB_PORT="${LOCAL_DB_PORT:-5433}"

CRED_FILE="$ROOT_DIR/backend/invest_db_credentials.txt"
ENV_FILE="$ROOT_DIR/backend/.env"

if [ ! -f "$CRED_FILE" ]; then
  echo "Missing $CRED_FILE"
  echo "Copy credentials from server first, or create backend/.env manually."
  exit 1
fi

URL_LINE=$(grep -E '^DATABASE_URL=' "$CRED_FILE" | head -n 1 || true)
if [ -z "$URL_LINE" ]; then
  echo "DATABASE_URL not found in $CRED_FILE"
  exit 1
fi

DATABASE_URL="${URL_LINE#DATABASE_URL=}"
# Force to go through local SSH tunnel
DATABASE_URL=$(echo "$DATABASE_URL" | sed -E "s|@[^/]+/|@127.0.0.1:${LOCAL_DB_PORT}/|")

{
  echo "DATABASE_URL=${DATABASE_URL}"
  echo "CORS_ORIGINS=http://localhost:5173"
} > "$ENV_FILE"

echo "Wrote backend/.env (tunnel port ${LOCAL_DB_PORT})."
