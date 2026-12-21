#!/usr/bin/env bash
# Deploy code updates from your workstation to a GCP VM via gcloud:
#   VM_NAME=your-vm ./deploy/update.sh          # code + requirements only (never touches live .db or .env)
#   VM_NAME=your-vm ./deploy/update.sh --env    # also push local .env to /opt/bus-tracker/.env
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

if [ -z "${VM_NAME:-}" ] && [ -f "${REPO_ROOT}/.env" ]; then
  VM_NAME="$(grep -E '^(DEPLOY_VM_NAME|VM_NAME)=' "${REPO_ROOT}/.env" | tail -n1 | cut -d= -f2- | tr -d '"' | tr -d "'" || true)"
fi
if [ -z "${VM_ZONE:-}" ] && [ -f "${REPO_ROOT}/.env" ]; then
  VM_ZONE="$(grep -E '^(DEPLOY_VM_ZONE|VM_ZONE)=' "${REPO_ROOT}/.env" | tail -n1 | cut -d= -f2- | tr -d '"' | tr -d "'" || true)"
fi

VM_NAME="${VM_NAME:?Set VM_NAME (in environment or local .env) before running deploy/update.sh}"
VM_ZONE="${VM_ZONE:-us-central1-a}"
PUSH_ENV=false

for arg in "$@"; do
  case "$arg" in
    --env) PUSH_ENV=true ;;
    *) echo "Unknown option: $arg" >&2; exit 1 ;;
  esac
done
STAGE_TAR="/tmp/bus-tracker-deploy.tar.gz"
REMOTE_STAGE="/tmp/bus-tracker-stage"

echo "==> Packaging app/ and requirements.txt (excluding .env, .db, data/)..."
tar -czf "${STAGE_TAR}" -C "${REPO_ROOT}" app requirements.txt deploy .env.example

echo "==> Uploading bundle to ${VM_NAME} (${VM_ZONE})..."
gcloud compute ssh "${VM_NAME}" --zone="${VM_ZONE}" --command="rm -rf ${REMOTE_STAGE} && mkdir -p ${REMOTE_STAGE}"
gcloud compute scp --zone="${VM_ZONE}" "${STAGE_TAR}" "${VM_NAME}:/tmp/bus-tracker-deploy.tar.gz"
rm -f "${STAGE_TAR}"

if [ "${PUSH_ENV}" = true ]; then
  if [ ! -f "${REPO_ROOT}/.env" ]; then
    echo "Error: --env passed but local ${REPO_ROOT}/.env does not exist." >&2
    exit 1
  fi
  echo "==> Uploading local .env..."
  gcloud compute scp --zone="${VM_ZONE}" "${REPO_ROOT}/.env" "${VM_NAME}:${REMOTE_STAGE}/.env"
fi

echo "==> Installing onto /opt/bus-tracker and restarting bus-tracker.service..."
gcloud compute ssh "${VM_NAME}" --zone="${VM_ZONE}" --command="
  set -euo pipefail
  tar -xzf /tmp/bus-tracker-deploy.tar.gz -C ${REMOTE_STAGE}
  rm -f /tmp/bus-tracker-deploy.tar.gz

  if [ ! -d /opt/bus-tracker/.venv ]; then
    sudo bash ${REMOTE_STAGE}/deploy/setup.sh
  else
    sudo rm -rf /opt/bus-tracker/app
    sudo cp -r ${REMOTE_STAGE}/app /opt/bus-tracker/app
    sudo cp ${REMOTE_STAGE}/requirements.txt /opt/bus-tracker/requirements.txt
    sudo cp ${REMOTE_STAGE}/deploy/bus-tracker.service /etc/systemd/system/bus-tracker.service
    if [ -f ${REMOTE_STAGE}/.env ]; then
      sudo cp ${REMOTE_STAGE}/.env /opt/bus-tracker/.env
      sudo chmod 600 /opt/bus-tracker/.env
    fi
    sudo chown -R busbot:busbot /opt/bus-tracker/app /opt/bus-tracker/requirements.txt /opt/bus-tracker/.env
    sudo /opt/bus-tracker/.venv/bin/pip install -r /opt/bus-tracker/requirements.txt -q
    sudo systemctl daemon-reload
    sudo systemctl restart bus-tracker
  fi
  rm -rf ${REMOTE_STAGE}
  sudo journalctl -u bus-tracker -n 15 --no-pager
"
