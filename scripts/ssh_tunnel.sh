#!/usr/bin/env bash
set -euo pipefail

HOSTNAME="${1:-xq.jjol.cn}"
USER="${2:-root}"
LOCAL_PORT="${3:-5433}"
REMOTE_PORT="${4:-5432}"

echo "Starting SSH tunnel: 127.0.0.1:${LOCAL_PORT} -> ${HOSTNAME}:127.0.0.1:${REMOTE_PORT}"
exec ssh -N -L "${LOCAL_PORT}:127.0.0.1:${REMOTE_PORT}" "${USER}@${HOSTNAME}"
