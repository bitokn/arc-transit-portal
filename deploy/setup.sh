#!/usr/bin/env bash
# First-time setup for /opt/bus-tracker on a Debian 12 VM.
# Run on the VM as a sudo-capable user (e.g. your-ssh-user):
#   sudo bash /tmp/bus-tracker-stage/deploy/setup.sh
set -euo pipefail

APP_DIR="/opt/bus-tracker"
DATA_DIR="${APP_DIR}/data"
SERVICE_USER="busbot"
STAGE_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

echo "==> Installing system dependencies (python3-venv, fonts-dejavu-core)..."
sudo apt-get update -qq
sudo apt-get install -y -qq python3-venv python3-pip fonts-dejavu-core

if ! id -u "${SERVICE_USER}" >/dev/null 2>&1; then
  echo "==> Creating system user ${SERVICE_USER}..."
  sudo useradd --system --home-dir "${APP_DIR}" --shell /usr/sbin/nologin "${SERVICE_USER}"
fi

echo "==> Creating ${APP_DIR} and ${DATA_DIR}..."
sudo mkdir -p "${APP_DIR}" "${DATA_DIR}/gtfs_cache"

echo "==> Copying application files (never touches live data/ or .db)..."
sudo rm -rf "${APP_DIR}/app"
sudo cp -r "${STAGE_DIR}/app" "${APP_DIR}/app"
sudo cp "${STAGE_DIR}/requirements.txt" "${APP_DIR}/requirements.txt"

if [ ! -f "${APP_DIR}/.env" ]; then
  if [ -f "${STAGE_DIR}/.env" ]; then
    sudo cp "${STAGE_DIR}/.env" "${APP_DIR}/.env"
  else
    sudo cp "${STAGE_DIR}/.env.example" "${APP_DIR}/.env"
    APP_SECRET="$(python3 -c 'import secrets; print(secrets.token_urlsafe(48))')"
    sudo sed -i "s|^APP_SECRET_KEY=.*|APP_SECRET_KEY=${APP_SECRET}|" "${APP_DIR}/.env"
    echo "NOTE: Created starter ${APP_DIR}/.env with a fresh APP_SECRET_KEY. Fill in the rest before signing in."
  fi
  sudo chmod 600 "${APP_DIR}/.env"
fi

echo "==> Creating Python virtual environment and installing dependencies..."
if [ ! -d "${APP_DIR}/.venv" ]; then
  sudo python3 -m venv "${APP_DIR}/.venv"
fi
sudo "${APP_DIR}/.venv/bin/pip" install --upgrade pip -q
sudo "${APP_DIR}/.venv/bin/pip" install -r "${APP_DIR}/requirements.txt" -q

sudo chown -R "${SERVICE_USER}:${SERVICE_USER}" "${APP_DIR}"
sudo chmod 600 "${APP_DIR}/.env"

echo "==> Installing systemd unit..."
sudo cp "${STAGE_DIR}/deploy/bus-tracker.service" /etc/systemd/system/bus-tracker.service
sudo systemctl daemon-reload
sudo systemctl enable bus-tracker
sudo systemctl restart bus-tracker
sudo systemctl status bus-tracker --no-pager -l
