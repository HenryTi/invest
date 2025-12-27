#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PID_DIR="$ROOT_DIR/.pids"

stop_pid_file() {
  local name="$1"
  local file="$PID_DIR/$2"
  if [ -f "$file" ]; then
    local pid
    pid=$(cat "$file" 2>/dev/null || true)
    if [ -n "${pid:-}" ]; then
      echo "Stopping $name (PID $pid)"
      taskkill //PID "$pid" //F >/dev/null 2>&1 || true
    fi
    rm -f "$file"
  fi
}

stop_pid_file "backend" "backend.pid"
stop_pid_file "ssh tunnel" "ssh_tunnel.pid"

echo "Done."
