#!/bin/sh
set -e

mkdir -p /root/.config/rclone
mkdir -p "$(dirname "${DB_PATH:-/app/data/app_licenses.db}")"

if [ -n "${RCLONE_CONFIG_BASE64:-}" ]; then
  echo "$RCLONE_CONFIG_BASE64" | base64 -d > /root/.config/rclone/rclone.conf
  chmod 600 /root/.config/rclone/rclone.conf
  echo "[entrypoint] Decoded rclone.conf from RCLONE_CONFIG_BASE64"
fi

cd /app/backend
exec python3 -m uvicorn app:app --host 0.0.0.0 --port "${PORT:-8000}"
