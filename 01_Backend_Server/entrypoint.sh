#!/bin/sh
set -e

DB_FILE="${DB_PATH:-/app/data/app_licenses.db}"
REMOTE_NAME="${RCLONE_REMOTE:-drive}"
DRIVE_DB_PATH="${DRIVE_DB_REMOTE_PATH:-${REMOTE_NAME}:APP_LIBRARY_ROOT/_system_backup/app_licenses.db}"

mkdir -p /root/.config/rclone
mkdir -p "$(dirname "$DB_FILE")"

if [ -n "${RCLONE_CONFIG_BASE64:-}" ]; then
  echo "$RCLONE_CONFIG_BASE64" | base64 -d > /root/.config/rclone/rclone.conf
  chmod 600 /root/.config/rclone/rclone.conf
  echo "[entrypoint] Decoded rclone.conf from RCLONE_CONFIG_BASE64"
fi

if [ "${DRIVE_DB_SYNC:-1}" = "1" ] && [ -f /root/.config/rclone/rclone.conf ]; then
  echo "[entrypoint] Checking Google Drive backup: $DRIVE_DB_PATH"
  TMP_DB="${DB_FILE}.restore_tmp"
  rm -f "$TMP_DB"
  if rclone copyto "$DRIVE_DB_PATH" "$TMP_DB" --retries 2 --low-level-retries 3 2>/tmp/rclone_restore.log && [ -s "$TMP_DB" ]; then
    mv "$TMP_DB" "$DB_FILE"
    rm -f "${DB_FILE}-wal" "${DB_FILE}-shm"
    echo "[entrypoint] Restored app_licenses.db from Google Drive ($(wc -c < "$DB_FILE") bytes)"
  else
    rm -f "$TMP_DB"
    echo "[entrypoint] No existing Drive backup found (starting fresh or will create on first write)"
  fi
fi

cd /app/backend
exec python3 -m uvicorn app:app --host 0.0.0.0 --port "${PORT:-8000}"
