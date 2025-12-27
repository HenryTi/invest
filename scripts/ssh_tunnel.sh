#!/usr/bin/env bash
set -euo pipefail

HOSTNAME="${1:-xq.jjol.cn}"
DB_SSH_USER="${2:-root}"
LOCAL_PORT="${3:-5433}"
REMOTE_PORT="${4:-5432}"

if command -v powershell.exe >/dev/null 2>&1; then
	# If the port is occupied, show the owning process to help users resolve quickly.
	if powershell.exe -NoProfile -Command "if(Get-NetTCPConnection -LocalPort ${LOCAL_PORT} -State Listen -ErrorAction SilentlyContinue){exit 0}else{exit 1}"; then
		echo "Local port ${LOCAL_PORT} is already in use. Stop the process or pick another port (e.g. 5434)." >&2
		powershell.exe -NoProfile -Command "Get-NetTCPConnection -LocalPort ${LOCAL_PORT} -State Listen -ErrorAction SilentlyContinue | Select-Object -First 1 -ExpandProperty OwningProcess" 2>/dev/null \
			| while read -r pid; do
					if [ -n "${pid:-}" ]; then
						powershell.exe -NoProfile -Command "Get-Process -Id ${pid} | Select-Object Id,ProcessName | Format-List" 2>/dev/null || true
					fi
				done
		exit 1
	fi
fi

echo "Starting SSH tunnel: 127.0.0.1:${LOCAL_PORT} -> ${HOSTNAME}:127.0.0.1:${REMOTE_PORT}"
exec ssh -N -L "${LOCAL_PORT}:127.0.0.1:${REMOTE_PORT}" "${DB_SSH_USER}@${HOSTNAME}"
