#!/usr/bin/env bash
# Online WAL-safe SQLite backup helper for Arc Transit Portal (bus-tracker).
# Safe to run while the app is live (uses SQLite's online .backup API, never cp).
# When run as root, takes the SQLite snapshot as SNAPSHOT_USER (default: busbot)
# inside its own SNAPSHOT_USER-owned directory, then compresses into a separate
# root-only directory so root never writes inside a user-owned folder.
#
# Environment variables (all optional):
#   DB_PATH            Path to the live SQLite DB (default: /opt/bus-tracker/data/bus_tracker.db)
#   SNAPSHOT_USER      User that owns DB_PATH (default: busbot)
#   BACKUP_DIR         Local backup directory (default: /var/backups/bus-tracker; set empty to skip local copy)
#   KEEP_DAYS          Delete local backups older than N days (default: 14; 0 = keep forever)
#   BACKUP_GCS_BUCKET  Optional GCS bucket or gs://bucket/prefix to upload the compressed backup
set -euo pipefail

DB_PATH="${DB_PATH:-/opt/bus-tracker/data/bus_tracker.db}"
SNAPSHOT_USER="${SNAPSHOT_USER:-busbot}"
BACKUP_DIR="${BACKUP_DIR-/var/backups/bus-tracker}"
KEEP_DAYS="${KEEP_DAYS:-14}"
BACKUP_GCS_BUCKET="${BACKUP_GCS_BUCKET:-}"

if ! command -v sqlite3 >/dev/null 2>&1; then
  echo "error: sqlite3 CLI is required for WAL-safe online backups. Install it with: sudo apt-get install -y sqlite3" >&2
  exit 1
fi

if ! command -v gzip >/dev/null 2>&1; then
  echo "error: gzip is required to compress backups." >&2
  exit 1
fi

if [[ ! -f "$DB_PATH" ]]; then
  echo "error: SQLite database not found at '$DB_PATH'" >&2
  exit 1
fi

if [[ -z "$BACKUP_DIR" && -z "$BACKUP_GCS_BUCKET" ]]; then
  echo "error: both BACKUP_DIR and BACKUP_GCS_BUCKET are empty; nothing to write to." >&2
  exit 1
fi

# Keep snapshot dir (possibly owned by SNAPSHOT_USER) strictly separate from
# archive dir (always owned by the caller / root).
snap_dir="$(mktemp -d /tmp/bus-tracker-snap.XXXXXX)"
arch_dir="$(mktemp -d /tmp/bus-tracker-arch.XXXXXX)"
chmod 700 "$snap_dir" "$arch_dir"
cleanup() {
  rm -rf "$snap_dir" "$arch_dir"
}
trap cleanup EXIT

ts="$(date -u +%Y%m%d-%H%M%SZ)"
tmp_db="$snap_dir/bus_tracker.db"
archive_name="bus_tracker-${ts}.db.gz"
archive_tmp="$arch_dir/$archive_name"

if [[ "$(id -u)" -eq 0 && -n "$SNAPSHOT_USER" && "$SNAPSHOT_USER" != "root" ]]; then
  if ! id -u "$SNAPSHOT_USER" >/dev/null 2>&1; then
    echo "error: SNAPSHOT_USER '$SNAPSHOT_USER' does not exist" >&2
    exit 1
  fi
  chown "$SNAPSHOT_USER" "$snap_dir"
  chmod 700 "$snap_dir"
  if command -v runuser >/dev/null 2>&1; then
    runuser -u "$SNAPSHOT_USER" -- sqlite3 -cmd ".timeout 10000" "$DB_PATH" ".backup '$tmp_db'"
  elif command -v sudo >/dev/null 2>&1; then
    sudo -u "$SNAPSHOT_USER" sqlite3 -cmd ".timeout 10000" "$DB_PATH" ".backup '$tmp_db'"
  else
    echo "error: runuser or sudo is required to run sqlite3 as '$SNAPSHOT_USER'" >&2
    exit 1
  fi
else
  sqlite3 -cmd ".timeout 10000" "$DB_PATH" ".backup '$tmp_db'"
fi

if [[ ! -s "$tmp_db" ]]; then
  echo "error: SQLite online backup produced an empty or missing snapshot at '$tmp_db'" >&2
  exit 1
fi

gzip -9 -c "$tmp_db" > "$archive_tmp"
if [[ ! -s "$archive_tmp" ]]; then
  echo "error: gzip produced an empty archive at '$archive_tmp'" >&2
  exit 1
fi

upload_src="$archive_tmp"
if [[ -n "$BACKUP_DIR" ]]; then
  mkdir -p "$BACKUP_DIR"
  chmod 700 "$BACKUP_DIR"
  dest_path="${BACKUP_DIR%/}/${archive_name}"
  mv "$archive_tmp" "$dest_path"
  chmod 600 "$dest_path"
  upload_src="$dest_path"
  echo "Local backup saved: $dest_path"
  if [[ "$KEEP_DAYS" =~ ^[0-9]+$ ]] && [[ "$KEEP_DAYS" -gt 0 ]]; then
    find "$BACKUP_DIR" -maxdepth 1 -type f -name 'bus_tracker-*.db.gz' -mtime +"$KEEP_DAYS" -delete
  fi
fi

if [[ -n "$BACKUP_GCS_BUCKET" ]]; then
  if ! command -v gcloud >/dev/null 2>&1; then
    echo "error: BACKUP_GCS_BUCKET is set, but gcloud CLI is not installed." >&2
    exit 1
  fi
  gcs_path="${BACKUP_GCS_BUCKET#gs://}"
  gcs_uri="gs://${gcs_path%/}/${archive_name}"
  gcloud storage cp "$upload_src" "$gcs_uri"
  echo "GCS backup uploaded: $gcs_uri"
fi
