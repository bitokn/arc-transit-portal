#!/usr/bin/env bash
# First-time setup for /opt/bus-tracker on a Debian 12 VM.
# Run on the VM as a sudo-capable user (e.g. your-ssh-user):
#   sudo bash /path/to/stage/deploy/setup.sh
set -euo pipefail

APP_DIR="${APP_DIR:-/opt/bus-tracker}"
DATA_DIR="${APP_DIR}/data"
SERVICE_USER="${SERVICE_USER:-busbot}"
STAGE_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
ENV_INCOMING="${ENV_INCOMING:-}"

echo "==> Installing system dependencies (python3-venv, fonts-dejavu-core)..."
sudo apt-get update -qq
sudo apt-get install -y -qq python3-venv python3-pip fonts-dejavu-core

if ! id -u "${SERVICE_USER}" >/dev/null 2>&1; then
  echo "==> Creating system user ${SERVICE_USER}..."
  sudo useradd --system --home-dir "${APP_DIR}" --shell /usr/sbin/nologin "${SERVICE_USER}"
fi

echo "==> Creating ${APP_DIR} and mode-700 ${DATA_DIR}..."
sudo mkdir -p "${APP_DIR}" "${DATA_DIR}/gtfs_cache" "${DATA_DIR}/backups"
sudo chmod 700 "${DATA_DIR}" "${DATA_DIR}/gtfs_cache" "${DATA_DIR}/backups"
sudo chown -R "${SERVICE_USER}:${SERVICE_USER}" "${DATA_DIR}"

if [ ! -f "${APP_DIR}/.env" ] && [ -z "${ENV_INCOMING}" ]; then
  if [ -f "${STAGE_DIR}/.env" ]; then
    sudo install -m 600 -o "${SERVICE_USER}" -g "${SERVICE_USER}" "${STAGE_DIR}/.env" "${APP_DIR}/.env"
  else
    sudo install -m 600 -o "${SERVICE_USER}" -g "${SERVICE_USER}" "${STAGE_DIR}/.env.example" "${APP_DIR}/.env"
    APP_SECRET="$(python3 -c 'import secrets; print(secrets.token_urlsafe(48))')"
    sudo sed -i "s|^APP_SECRET_KEY=.*|APP_SECRET_KEY=${APP_SECRET}|" "${APP_DIR}/.env"
    echo "NOTE: Created starter ${APP_DIR}/.env with a fresh APP_SECRET_KEY. Fill in the rest before signing in."
  fi
fi

echo "==> Installing first release via install_release.sh..."
sudo ENV_INCOMING="${ENV_INCOMING}" bash "${STAGE_DIR}/deploy/install_release.sh" "${STAGE_DIR}"

sudo systemctl enable bus-tracker
sudo systemctl status bus-tracker --no-pager -l
