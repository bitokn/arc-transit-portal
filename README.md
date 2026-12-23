# Arc Transit Portal

A clean-slate rewrite of `bus-tracking-manual` built as a single-user web portal for a lightweight Linux VM (Debian 12, Python 3.11+), plus a zero-backend client-side public demo (`demo/`) for GitHub Pages.

Access it from any device where you are signed into Google to run `transit` syncs against `myarc.ca`, disambiguate overlapping ETS routes, fix bad Arc tap data permanently, and browse or export monthly commute calendars (interactive web view + headless PNG + CSV + plain-text output).

---

## Key Improvements Over `bus-tracking-manual`

- **One unified SQLite database (`WAL` mode)** instead of append-only per-month CSVs, `corrections.csv`, and expiring `route_choices.json`. Months are sliced dynamically on the frontend/API.
- **Rides keyed on immutable raw Arc taps:**
  - In-progress rides (entry tap with no exit yet) upgrade **in-place** on the next sync instead of creating duplicates.
  - Manual edits and soft-deletes are permanently protected against future overlapping fetches.
- **myarc.ca ±1h time-shift protection:** blocks and warns if an export's timestamps are shifted ±60 minutes relative to your saved history so shifted duplicates are never written.
- **Strict route matching:**
  - Uses Arc's `Service Type` (`ETS LRT` vs `ETS Local`) to prevent bus/LRT cross-matches.
  - Rejects `entry == exit`, handles loop routes across all stop occurrences, and asks you about `RSFS Default Location` taps and impossible durations instead of guessing.
- **Guesses that stay guesses:** candidate routes are ranked by your own past rides (stop pair, hour, weekday). The public page also guesses a missing exit from where you got on next, however long the gap. A guess counts as likely only if one route fits or your past rides clearly favour one (at least 3 rides, and 4 of 5). Nothing is filled in until you accept it, accepted guesses stay marked, a real exit tap replaces them, and no guess is ever used as history for the next one.
- **Low-RAM PNG calendar renderer:** renders monthly calendar PNGs with **Pillow** (~10 MB RAM) instead of Matplotlib (~154 MB RAM), preserving the exact per-month color palette, route sort order, and +40% direction shading from `visualize_calendar.py`.
- **Google OAuth2 (PKCE) with strict email allowlist:** locked to `ALLOWED_GOOGLE_EMAILS`, with a `users` table and `user_id` foreign keys ready for multi-user support later.
- **Explicit `America/Edmonton` timezone:** fetch windows and month boundaries never drift on a UTC Linux VM.

---

## Local Development

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements-dev.lock
cp .env.example .env
```

For quick local testing without Google OAuth, edit `.env`:

```env
ALLOW_DEV_AUTH=true
DEV_AUTH_EMAIL=you@example.com
BASE_URL=http://127.0.0.1:8080
```

Run the server, linter, type checker, and tests:

```bash
.venv/bin/uvicorn --factory app.main:create_app --reload --port 8080
.venv/bin/ruff check app scripts tests
.venv/bin/mypy
.venv/bin/pytest
```

Run the public static demo (`demo/`) locally (no backend required):

```bash
python3 -m http.server 8000 --directory demo
node --test demo/tests/*.test.mjs
```

---

## Deploying the Self-Hosted Instance (GCP `e2-micro`)

### 1. Create Google OAuth2 Credentials

1. In [Google Cloud Console](https://console.cloud.google.com/), go to **APIs & Services → Credentials → Create Credentials → OAuth client ID** (`Web application`).
2. Add Authorized Redirect URI:
   ```
   https://<your-portal-hostname>/auth/callback
   ```
3. Copy the Client ID and Client Secret into your local `.env` (never commit `.env`):
   ```env
   APP_SECRET_KEY=<run: python3 -c "import secrets; print(secrets.token_urlsafe(48))">
   BASE_URL=https://<your-portal-hostname>
   GOOGLE_CLIENT_ID=<client-id>
   GOOGLE_CLIENT_SECRET=<client-secret>
   ALLOWED_GOOGLE_EMAILS=you@example.com
   MYARC_OWNER_EMAILS=you@example.com
   MYARC_EMAIL=<your myarc email>
   MYARC_PASSWORD=<your myarc password>
   ALLOW_DEV_AUTH=false
   VM_NAME=<your-gcp-vm-name>
   ```

### 2. Expose HTTPS to `127.0.0.1:8080` on the VM

Because Google OAuth2 requires an HTTPS hostname (bare IPs like `203.0.113.10` are rejected), pick **one** of these lightweight options:

- **Option A — Tailscale Funnel (easiest, free `*.ts.net` HTTPS, zero GCP firewall changes):**
  ```bash
  # On the VM:
  curl -fsSL https://tailscale.com/install.sh | sh
  sudo tailscale up
  sudo tailscale funnel --bg 8080
  # Your URL is https://<machine>.<tailnet>.ts.net (works from any device, no Tailscale needed on clients)
  ```
- **Option B — Cloudflare Tunnel (zero GCP firewall changes, survives ephemeral IP changes, uses your own domain):**
  Install `cloudflared` on the VM and route `transit.yourdomain.com` → `http://127.0.0.1:8080`.
- **Option C — Caddy directly on the VM (uses your own domain or DuckDNS):**
  Open GCP firewall ports `tcp:80` and `tcp:443`, install Caddy, and use `deploy/Caddyfile.example`.

### 3. Deploy the App

From your workstation:

```bash
chmod +x deploy/setup.sh deploy/update.sh deploy/install_release.sh
VM_NAME=your-vm ./deploy/update.sh --env   # first deploy or .env update (streamed via stdin, never /tmp)
VM_NAME=your-vm ./deploy/update.sh         # code-only side-by-side deploy with pre-flight checks & rollback
```

Useful VM commands:

```bash
gcloud compute ssh <your-vm> --zone=us-central1-a --command='sudo systemctl status bus-tracker --no-pager'
gcloud compute ssh <your-vm> --zone=us-central1-a --command='sudo journalctl -u bus-tracker -n 50 --no-pager'

# Take a consistent online backup with VACUUM INTO (safe with WAL mode, never touches /tmp)
gcloud compute ssh <your-vm> --zone=us-central1-a --command='
sudo chmod 700 /opt/bus-tracker/data
sudo -u busbot /opt/bus-tracker/current/.venv/bin/python -c "
import sqlite3
live = sqlite3.connect(\"/opt/bus-tracker/data/bus_tracker.db\", timeout=30.0)
live.execute(\"VACUUM INTO ?\", [\"/opt/bus-tracker/data/bus_tracker.backup.db\"])
live.close()"
sudo chmod 600 /opt/bus-tracker/data/bus_tracker.backup.db'
gcloud compute ssh <your-vm> --zone=us-central1-a \
  --command='sudo cat /opt/bus-tracker/data/bus_tracker.backup.db && sudo rm -f /opt/bus-tracker/data/bus_tracker.backup.db' \
  > ./bus_tracker.backup.db
```

### 4. Deploy Automatically From `main` (Optional)

`.github/workflows/deploy.yml` runs `deploy/update.sh` whenever a merge to `main` changes what is on the server. It tests the code first. If the new version does not answer, the server goes back to the old one and the run fails. You can also start it by hand: **Actions → Deploy Server → Run workflow**.

It does nothing until the repository has these secrets (**Settings → Secrets and variables → Actions**). Use secrets, not variables: everybody can read the logs of a public repository.

| Secret | Value |
| --- | --- |
| `VM_NAME` | Name of the VM |
| `GCP_SERVICE_ACCOUNT` | Email of a Google service account that is only for these deploys |
| `GCP_WIF_PROVIDER` | Full name of a Workload Identity Federation provider: `projects/…/providers/…` |

The provider lets GitHub sign in without a stored key. Let it accept this one workflow and nothing else:

```
assertion.repository_owner_id == '<your GitHub user number>' && assertion.workflow_ref == '<owner>/<repo>/.github/workflows/deploy.yml@refs/heads/main'
```

The service account must be usable through that provider (`roles/iam.workloadIdentityUser`) and needs three roles: `roles/compute.viewer` on the project, `roles/compute.instanceAdmin.v1` on the VM, and `roles/iam.serviceAccountUser` on the VM's own service account. It has sudo on the VM, so whoever can merge to `main` controls the server.

---

## Importing Your Legacy History

You can import `bus-tracking-legacy-month-data.json` (or individual `YYYY_MM*.csv` files and `corrections.csv`) either:

1. **In the Web Portal:** click **Options & Import → Import Legacy Data** and upload `bus-tracking-legacy-month-data.json`.
2. **Via CLI on the VM:**
   ```bash
   cd /opt/bus-tracker && sudo -u busbot PYTHONPATH=/opt/bus-tracker/current /opt/bus-tracker/current/.venv/bin/python -P -m app.cli import-legacy \
     /tmp/bus-tracking-legacy-month-data.json --email you@example.com
   ```

The importer is idempotent (re-uploading skips already-imported rides) and aligns its raw tap keys with future `myarc.ca` syncs.
