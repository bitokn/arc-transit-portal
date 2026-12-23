#!/usr/bin/env bash
# Deploy code updates from your workstation to a GCP VM via gcloud:
#   VM_NAME=your-vm ./deploy/update.sh          # code + requirements only (never touches live .db or .env)
#   VM_NAME=your-vm ./deploy/update.sh --env    # also validate and push local .env to /opt/bus-tracker/.env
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
SSH_KEY_EXPIRATION="${SSH_KEY_EXPIRATION:-}" # set by deploy/from_github.sh, whose key is for one run
PUSH_ENV=false

for arg in "$@"; do
  case "$arg" in
    --env) PUSH_ENV=true ;;
    *) echo "Unknown option: $arg" >&2; exit 1 ;;
  esac
done

if [ "${PUSH_ENV}" = true ] && [ ! -f "${REPO_ROOT}/.env" ]; then
  echo "Error: --env passed but local ${REPO_ROOT}/.env does not exist." >&2
  exit 1
fi

STAGE_TAR="$(mktemp -t bus-tracker-deploy.XXXXXX.tar.gz)"
trap 'rm -f "${STAGE_TAR}"' EXIT

echo "==> Packaging app/, requirements.lock, requirements.txt, and deploy/ (excluding .env, .db, data/)..."
tar -czf "${STAGE_TAR}" -C "${REPO_ROOT}" app requirements.lock requirements.txt deploy .env.example

REMOTE_ENV_INCOMING=""
if [ "${PUSH_ENV}" = true ]; then
  echo "==> Streaming local .env over stdin into a root-only file on ${VM_NAME}..."
  REMOTE_ENV_INCOMING="/opt/bus-tracker/.env.incoming"
  gcloud compute ssh "${VM_NAME}" --zone="${VM_ZONE}" \
    ${SSH_KEY_EXPIRATION:+--ssh-key-expiration="${SSH_KEY_EXPIRATION}"} --command="
    set -euo pipefail
    sudo mkdir -p /opt/bus-tracker
    sudo install -m 600 -o root -g root /dev/null '${REMOTE_ENV_INCOMING}'
    sudo tee '${REMOTE_ENV_INCOMING}' >/dev/null
  " < "${REPO_ROOT}/.env"
fi

echo "==> Streaming release bundle to ${VM_NAME} (${VM_ZONE}) and installing..."
gcloud compute ssh "${VM_NAME}" --zone="${VM_ZONE}" \
  ${SSH_KEY_EXPIRATION:+--ssh-key-expiration="${SSH_KEY_EXPIRATION}"} --command="
  set -euo pipefail
  REMOTE_STAGE=\"\$(mktemp -d)\"
  cleanup_remote() {
    rm -rf \"\${REMOTE_STAGE}\"
    if [ -n '${REMOTE_ENV_INCOMING}' ]; then
      sudo rm -f '${REMOTE_ENV_INCOMING}'
    fi
  }
  trap cleanup_remote EXIT

  tar -xzf - -C \"\${REMOTE_STAGE}\"
  if [ ! -d /opt/bus-tracker/.venv ] && [ ! -L /opt/bus-tracker/current ]; then
    ENV_INCOMING='${REMOTE_ENV_INCOMING}' sudo -E bash \"\${REMOTE_STAGE}/deploy/setup.sh\"
  else
    ENV_INCOMING='${REMOTE_ENV_INCOMING}' sudo -E bash \"\${REMOTE_STAGE}/deploy/install_release.sh\" \"\${REMOTE_STAGE}\"
  fi
  sudo journalctl -u bus-tracker -n 15 --no-pager
" < "${STAGE_TAR}"
