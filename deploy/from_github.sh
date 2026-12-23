#!/usr/bin/env bash
# Runs deploy/update.sh inside GitHub Actions (.github/workflows/deploy.yml).
#
# The repository is public, so everybody can read what this prints. It shows how far the update got,
# but never the server's name, its address or its own log. To see everything, run deploy/update.sh
# from your own computer.
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.."

export VM_NAME="${VM_NAME//[[:space:]]/}" # a space comes along easily when a secret is pasted
export CLOUDSDK_CORE_DISABLE_PROMPTS=1

# The SSH key is made for this run. Without an end date, the server would accept it forever.
SSH_KEY="${HOME}/.ssh/google_compute_engine" # where gcloud looks for it
if [ ! -f "${SSH_KEY}" ]; then
  install -d -m 700 "${HOME}/.ssh"
  ssh-keygen -q -t rsa -b 3072 -N "" -f "${SSH_KEY}"
fi
SSH_KEY_EXPIRATION="$(date -u -d '+30 minutes' +%Y-%m-%dT%H:%M:%SZ)"
export SSH_KEY_EXPIRATION

HIDE_NAMES="s/${VM_NAME}/the server/g; s/${CLOUDSDK_CORE_PROJECT:-no project}/the project/g"

echo "==> Connecting to the server..."
if ! CONNECT_LOG="$(gcloud compute ssh "${VM_NAME}" --zone="${VM_ZONE:-us-central1-a}" \
  --ssh-key-expiration="${SSH_KEY_EXPIRATION}" --command=true 2>&1)"; then
  # Only gcloud has spoken so far, so its message can be shown, without names and addresses.
  sed -E "${HIDE_NAMES}; s/([0-9]{1,3}\.){3}[0-9]{1,3}/its address/g" <<<"${CONNECT_LOG}"
  echo "::error::Could not reach the server. Nothing was changed."
  exit 1
fi

if ! ./deploy/update.sh 2>&1 | sed -u -n "${HIDE_NAMES}; /^==> /p; /^ERROR: New release/p"; then
  echo "::error::The update failed; the last lines above show how far it got. Run deploy/update.sh from your own computer to see why."
  exit 1
fi
