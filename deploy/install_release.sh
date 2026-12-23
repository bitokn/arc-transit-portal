#!/usr/bin/env bash
# Atomic side-by-side release installer with pre-flight .env validation,
# SQLite VACUUM INTO backup, /health verification, and automatic rollback.
#
# Run on the VM (normally invoked by deploy/update.sh):
#   sudo bash /path/to/stage/deploy/install_release.sh /path/to/stage
#
# Environment overrides (useful for testing without systemd/root):
#   APP_DIR            Target install root (default: /opt/bus-tracker)
#   SERVICE_NAME       systemd service name (default: bus-tracker)
#   SERVICE_USER       Runtime user (default: busbot)
#   UNIT_DEST          systemd unit destination (default: /etc/systemd/system/bus-tracker.service)
#   ENV_INCOMING       Optional staged .env file to validate and install
#   HEALTH_URL         Health endpoint to verify (default: http://127.0.0.1:8080/health)
#   HEALTH_TIMEOUT_SEC Seconds to wait for /health (default: 20)
#   KEEP_RELEASES      Number of recent releases to retain (default: 3)
#   KEEP_BACKUPS       Number of pre-deploy DB backups to retain (default: 5)
#   KEEP_BACKUP_DAYS   Also retain every backup younger than this many days (default: 30)
#   PYTHON_BIN         Base python3 interpreter for creating venv (default: python3)
#   VENV_SOURCE        Optional existing venv path to reuse instead of running pip (for offline tests)
#   SKIP_CHOWN         If "1", skip chown/sudo user switching (for non-root tests)
#   SYSTEMCTL_CMD      Override systemctl binary (default: systemctl)
#   JOURNALCTL_CMD     Override journalctl binary (default: journalctl)
set -euo pipefail

STAGE_DIR="${1:?Usage: install_release.sh <stage_dir>}"
APP_DIR="${APP_DIR:-/opt/bus-tracker}"
DATA_DIR="${APP_DIR}/data"
RELEASES_DIR="${APP_DIR}/releases"
BACKUPS_DIR="${DATA_DIR}/backups"
CURRENT_LINK="${APP_DIR}/current"
ENV_FILE="${APP_DIR}/.env"
ENV_INCOMING="${ENV_INCOMING:-}"
SERVICE_NAME="${SERVICE_NAME:-bus-tracker}"
SERVICE_USER="${SERVICE_USER:-busbot}"
UNIT_DEST="${UNIT_DEST:-/etc/systemd/system/${SERVICE_NAME}.service}"
HEALTH_URL="${HEALTH_URL:-http://127.0.0.1:8080/health}"
HEALTH_TIMEOUT_SEC="${HEALTH_TIMEOUT_SEC:-20}"
KEEP_RELEASES="${KEEP_RELEASES:-3}"
KEEP_BACKUPS="${KEEP_BACKUPS:-5}"
KEEP_BACKUP_DAYS="${KEEP_BACKUP_DAYS:-30}"
PYTHON_BIN="${PYTHON_BIN:-python3}"
VENV_SOURCE="${VENV_SOURCE:-}"
SKIP_CHOWN="${SKIP_CHOWN:-0}"
SYSTEMCTL_CMD="${SYSTEMCTL_CMD:-systemctl}"
JOURNALCTL_CMD="${JOURNALCTL_CMD:-journalctl}"

RELEASE_ID="$(date -u +%Y%m%dT%H%M%SZ)-$$"
RELEASE_DIR="${RELEASES_DIR}/${RELEASE_ID}"
PREV_CURRENT=""
PREV_UNIT_BACKUP=""
PREV_ENV_BACKUP=""
BACKUP_PATH=""
BACKUP_SCHEMA_VERSION=""
SWITCHED=false
INSTALLED_OK=false

cleanup() {
  if [ "${SWITCHED}" = true ] && [ "${INSTALLED_OK}" != true ]; then
    # Stopped halfway, for example because the connection broke. Then nothing can be printed either.
    trap '' PIPE
    echo "==> Stopped before the new release was checked." >&2 2>/dev/null || exec >/dev/null 2>&1
    rollback
  fi
  if [ -n "${ENV_INCOMING}" ] && [ -e "${ENV_INCOMING}" ]; then
    rm -f "${ENV_INCOMING}"
  fi
  if [ -n "${PREV_UNIT_BACKUP}" ] && [ -e "${PREV_UNIT_BACKUP}" ]; then
    rm -f "${PREV_UNIT_BACKUP}"
  fi
  if [ -n "${PREV_ENV_BACKUP}" ] && [ -e "${PREV_ENV_BACKUP}" ]; then
    rm -f "${PREV_ENV_BACKUP}"
  fi
  if [ "${INSTALLED_OK}" != true ] && [ "${SWITCHED}" != true ] && [ -d "${RELEASE_DIR}" ]; then
    rm -rf "${RELEASE_DIR}"
  fi
}
trap cleanup EXIT

own_path() {
  if [ "${SKIP_CHOWN}" != "1" ]; then
    chown -R "${SERVICE_USER}:${SERVICE_USER}" "$@"
  fi
}

run_as_service_user() {
  if [ "${SKIP_CHOWN}" = "1" ]; then
    "$@"
  else
    runuser -u "${SERVICE_USER}" -- "$@"
  fi
}

mkdir -p "${APP_DIR}" "${DATA_DIR}/gtfs_cache" "${BACKUPS_DIR}" "${RELEASES_DIR}"
chmod 700 "${DATA_DIR}" "${DATA_DIR}/gtfs_cache" "${BACKUPS_DIR}"
own_path "${DATA_DIR}"

echo "==> Staging new release at ${RELEASE_DIR}..."
mkdir -p "${RELEASE_DIR}"
cp -r "${STAGE_DIR}/app" "${RELEASE_DIR}/app"
cp "${STAGE_DIR}/requirements.txt" "${RELEASE_DIR}/requirements.txt"
REQ_INSTALL="${RELEASE_DIR}/requirements.txt"
if [ -f "${STAGE_DIR}/requirements.lock" ]; then
  cp "${STAGE_DIR}/requirements.lock" "${RELEASE_DIR}/requirements.lock"
  REQ_INSTALL="${RELEASE_DIR}/requirements.lock"
fi
cp -r "${STAGE_DIR}/deploy" "${RELEASE_DIR}/deploy"

if [ -n "${VENV_SOURCE}" ]; then
  ln -sfn "${VENV_SOURCE}" "${RELEASE_DIR}/.venv"
else
  echo "==> Building isolated virtualenv for ${RELEASE_ID}..."
  "${PYTHON_BIN}" -m venv "${RELEASE_DIR}/.venv"
  "${RELEASE_DIR}/.venv/bin/pip" install -q -r "${REQ_INSTALL}"
fi

CANDIDATE_ENV="${ENV_FILE}"
if [ -n "${ENV_INCOMING}" ] && [ -f "${ENV_INCOMING}" ]; then
  CANDIDATE_ENV="${ENV_INCOMING}"
fi

if [ ! -f "${CANDIDATE_ENV}" ]; then
  echo "ERROR: ${CANDIDATE_ENV} does not exist. Run deploy/setup.sh or pass --env." >&2
  exit 1
fi

echo "==> Validating server configuration against the new code..."
DB_PATH="$(
  cd "${APP_DIR}"
  env -i \
    PATH="${PATH}" \
    PYTHONPATH="${RELEASE_DIR}" \
    CANDIDATE_ENV="${CANDIDATE_ENV}" \
    "${RELEASE_DIR}/.venv/bin/python" -P -c '
import os, sys
from pathlib import Path
from app.config import ConfigError, load_settings
try:
    cfg = load_settings(Path(os.environ["CANDIDATE_ENV"]))
except ConfigError as exc:
    print(f"Configuration check failed: {exc}", file=sys.stderr)
    sys.exit(2)
print(cfg.db_path)
'
)"
DB_PATH="${DB_PATH:-${DATA_DIR}/bus_tracker.db}"

own_path "${RELEASE_DIR}"

if [ -f "${DB_PATH}" ]; then
  BACKUP_PATH="${BACKUPS_DIR}/bus_tracker-${RELEASE_ID}.db"
  echo "==> Backing up SQLite database with VACUUM INTO -> ${BACKUP_PATH}..."
  BACKUP_SCHEMA_VERSION="$(
    run_as_service_user "${RELEASE_DIR}/.venv/bin/python" -c '
import sqlite3, sys
src, dst = sys.argv[1], sys.argv[2]
conn = sqlite3.connect(src, timeout=30.0)
try:
    conn.execute("VACUUM INTO ?", [dst])
finally:
    conn.close()
bconn = sqlite3.connect(dst, timeout=30.0)
try:
    print(int(bconn.execute("PRAGMA user_version").fetchone()[0]))
finally:
    bconn.close()
' "${DB_PATH}" "${BACKUP_PATH}"
  )"
  chmod 600 "${BACKUP_PATH}"
fi

# Capture rollback state before modifying any live pointer, unit, or .env
if [ -L "${CURRENT_LINK}" ]; then
  PREV_CURRENT="$(readlink "${CURRENT_LINK}")"
fi
if [ -f "${UNIT_DEST}" ]; then
  PREV_UNIT_BACKUP="$(mktemp "${APP_DIR}/.unit.prev.XXXXXX")"
  chmod 600 "${PREV_UNIT_BACKUP}"
  cp "${UNIT_DEST}" "${PREV_UNIT_BACKUP}"
fi
if [ -n "${ENV_INCOMING}" ] && [ -f "${ENV_INCOMING}" ] && [ -f "${ENV_FILE}" ]; then
  PREV_ENV_BACKUP="$(mktemp "${APP_DIR}/.env.prev.XXXXXX")"
  chmod 600 "${PREV_ENV_BACKUP}"
  cp "${ENV_FILE}" "${PREV_ENV_BACKUP}"
fi

answers() {
  "${RELEASE_DIR}/.venv/bin/python" -c '
import sys, time, urllib.request
url = sys.argv[1]
deadline = time.monotonic() + float(sys.argv[2])
last_err = ""
while time.monotonic() < deadline:
    try:
        with urllib.request.urlopen(url, timeout=2.0) as resp:
            body = resp.read().decode("utf-8", errors="replace")
            if resp.status == 200 and "\"ok\"" in body:
                sys.exit(0)
            last_err = f"HTTP {resp.status}: {body[:120]}"
    except Exception as exc:
        last_err = str(exc)
    time.sleep(0.25)
print(f"Health check failed for {url}: {last_err}", file=sys.stderr)
sys.exit(1)
' "${HEALTH_URL}" "${HEALTH_TIMEOUT_SEC}"
}

rollback() {
  SWITCHED=false
  echo "ERROR: New release failed verification — rolling back..." >&2
  "${SYSTEMCTL_CMD}" stop "${SERVICE_NAME}" || true
  if [ -n "${BACKUP_PATH}" ] && [ -f "${BACKUP_PATH}" ] && [ -n "${BACKUP_SCHEMA_VERSION}" ]; then
    LIVE_SCHEMA_VERSION="$(
      "${RELEASE_DIR}/.venv/bin/python" -c '
import sqlite3, sys
try:
    conn = sqlite3.connect(sys.argv[1], timeout=10.0)
    try:
        print(int(conn.execute("PRAGMA user_version").fetchone()[0]))
    finally:
        conn.close()
except Exception:
    print(-1)
' "${DB_PATH}" 2>/dev/null || echo -1
    )"
    if [ "${LIVE_SCHEMA_VERSION}" -lt 0 ] || [ "${LIVE_SCHEMA_VERSION}" -gt "${BACKUP_SCHEMA_VERSION}" ]; then
      echo "==> Database schema changed during failed release (${LIVE_SCHEMA_VERSION} vs backup ${BACKUP_SCHEMA_VERSION}); restoring pre-deploy backup..." >&2
      rm -f "${DB_PATH}-wal" "${DB_PATH}-shm"
      install -m 600 "${BACKUP_PATH}" "${DB_PATH}.rollback"
      own_path "${DB_PATH}.rollback"
      mv -f "${DB_PATH}.rollback" "${DB_PATH}"
    fi
  fi
  if [ -n "${PREV_CURRENT}" ]; then
    ln -sfn "${PREV_CURRENT}" "${CURRENT_LINK}.rollback"
    mv -Tf "${CURRENT_LINK}.rollback" "${CURRENT_LINK}"
  else
    rm -f "${CURRENT_LINK}"
  fi
  if [ -n "${PREV_UNIT_BACKUP}" ] && [ -f "${PREV_UNIT_BACKUP}" ]; then
    cp "${PREV_UNIT_BACKUP}" "${UNIT_DEST}"
  fi
  if [ -n "${PREV_ENV_BACKUP}" ] && [ -f "${PREV_ENV_BACKUP}" ]; then
    install -m 600 "${PREV_ENV_BACKUP}" "${ENV_FILE}"
    own_path "${ENV_FILE}"
  fi
  "${SYSTEMCTL_CMD}" daemon-reload || true
  "${SYSTEMCTL_CMD}" restart "${SERVICE_NAME}" || true
  if answers; then
    echo "==> The earlier release is running again." >&2
  else
    echo "==> No release answers now. The server needs a look." >&2
  fi
  rm -rf "${RELEASE_DIR}"
}

echo "==> Switching ${CURRENT_LINK} -> ${RELEASE_DIR} and restarting ${SERVICE_NAME}..."
SWITCHED=true
ln -sfn "${RELEASE_DIR}" "${CURRENT_LINK}.next"
mv -Tf "${CURRENT_LINK}.next" "${CURRENT_LINK}"

if [ -n "${ENV_INCOMING}" ] && [ -f "${ENV_INCOMING}" ]; then
  install -m 600 "${ENV_INCOMING}" "${ENV_FILE}"
  own_path "${ENV_FILE}"
  rm -f "${ENV_INCOMING}"
fi

mkdir -p "$(dirname "${UNIT_DEST}")"
cp "${RELEASE_DIR}/deploy/bus-tracker.service" "${UNIT_DEST}"

if ! "${SYSTEMCTL_CMD}" daemon-reload || ! "${SYSTEMCTL_CMD}" restart "${SERVICE_NAME}"; then
  "${JOURNALCTL_CMD}" -u "${SERVICE_NAME}" -n 25 --no-pager >&2 || true
  rollback
  exit 1
fi

echo "==> Probing ${HEALTH_URL} (timeout ${HEALTH_TIMEOUT_SEC}s)..."
if ! answers; then
  "${JOURNALCTL_CMD}" -u "${SERVICE_NAME}" -n 25 --no-pager >&2 || true
  rollback
  exit 1
fi

INSTALLED_OK=true
echo "==> Release ${RELEASE_ID} is live and healthy."

# Prune old releases (keeping active + KEEP_RELEASES newest)
ACTIVE_TARGET="$(readlink -f "${CURRENT_LINK}")"
mapfile -t ALL_RELEASES < <(ls -1dt "${RELEASES_DIR}"/* 2>/dev/null || true)
if [ "${#ALL_RELEASES[@]}" -gt "${KEEP_RELEASES}" ]; then
  for old in "${ALL_RELEASES[@]:KEEP_RELEASES}"; do
    if [ "$(readlink -f "${old}")" != "${ACTIVE_TARGET}" ]; then
      rm -rf "${old}"
    fi
  done
fi

# Prune old pre-deploy DB backups. The KEEP_BACKUPS newest can all be from one afternoon when every
# merge deploys, so younger ones stay as well.
mapfile -t ALL_BACKUPS < <(ls -1t "${BACKUPS_DIR}"/bus_tracker-*.db 2>/dev/null || true)
if [ "${#ALL_BACKUPS[@]}" -gt "${KEEP_BACKUPS}" ]; then
  find "${ALL_BACKUPS[@]:KEEP_BACKUPS}" -mtime "+${KEEP_BACKUP_DAYS}" -delete
fi
