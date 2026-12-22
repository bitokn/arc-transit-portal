"""CLI utilities for headless VM operations (legacy import, PNG rendering, sync)."""

from __future__ import annotations

import argparse
import datetime as dt
import sys
from pathlib import Path

from app.calendar_render import build_month_calendar_payload, render_calendar_png
from app.config import load_settings
from app.db import Database
from app.legacy_import import (
    import_corrections_csv,
    import_legacy_bundle_json,
    import_legacy_month_csv,
)
from app.sync_service import run_arc_fetch_sync


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m app.cli",
        description="CLI helpers for arc-transit-portal",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_imp = sub.add_parser(
        "import-legacy", help="Import legacy JSON bundle, month CSV, or corrections.csv"
    )
    p_imp.add_argument("file", type=Path, help="Path to legacy JSON or CSV file")
    p_imp.add_argument("--email", required=True, help="Owner Google email for the DB user")
    p_imp.add_argument(
        "--kind",
        choices=["auto", "json", "csv", "corrections"],
        default="auto",
        help="Input file type",
    )

    p_png = sub.add_parser("render-png", help="Render a month calendar PNG from SQLite")
    p_png.add_argument("--email", required=True, help="Owner Google email")
    p_png.add_argument("--year", type=int, required=True)
    p_png.add_argument("--month", type=int, required=True)
    p_png.add_argument("-o", "--output", type=Path, required=True)

    p_sync = sub.add_parser("sync", help="Run a headless myarc.ca fetch sync")
    p_sync.add_argument("--email", required=True, help="Owner Google email")
    p_sync.add_argument("--from", dest="date_from", type=dt.date.fromisoformat, default=None)
    p_sync.add_argument("--to", dest="date_to", type=dt.date.fromisoformat, default=None)
    p_sync.add_argument("--refresh-gtfs", action="store_true")
    p_sync.add_argument(
        "--auto-pick",
        action="store_true",
        help="pick a route when past rides clearly favour one, and mark it as guessed",
    )

    args = parser.parse_args(argv)
    settings = load_settings()
    norm_email = args.email.strip().lower()
    allowed = set(settings.allowed_google_emails)
    if settings.allow_dev_auth and settings.dev_auth_email:
        allowed.add(settings.dev_auth_email)
    if not norm_email or norm_email not in allowed:
        print(
            f"Error: '{args.email}' is not in ALLOWED_GOOGLE_EMAILS. "
            "Check for a typo or add the address to ALLOWED_GOOGLE_EMAILS in .env.",
            file=sys.stderr,
        )
        return 1

    db = Database(settings.db_path)
    user = db.upsert_user(norm_email)

    if args.command == "import-legacy":
        raw = args.file.read_bytes()
        name = args.file.name.lower()
        if args.kind == "json" or (args.kind == "auto" and name.endswith(".json")):
            stats = import_legacy_bundle_json(db, user["id"], raw)
        elif args.kind == "corrections" or (args.kind == "auto" and "correction" in name):
            stats = import_corrections_csv(db, user["id"], raw)
        else:
            stats = import_legacy_month_csv(db, user["id"], raw)
        print(
            f"Imported {stats.imported} rides from {args.file.name} "
            f"({stats.skipped_duplicates} skipped, {stats.flagged_incomplete} incomplete, "
            f"{stats.flagged_review} review, {stats.corrections_applied} corrections)."
        )
        for error in stats.errors:
            print(f"Skipped: {error}")
        return 1 if stats.errors else 0

    if args.command == "render-png":
        payload = build_month_calendar_payload(db, user["id"], args.year, args.month)
        png = render_calendar_png(payload)
        args.output.write_bytes(png)
        print(f"Wrote {args.output} ({len(png):,} bytes, {payload['total_rides']} rides)")
        return 0

    if args.command == "sync":
        run = run_arc_fetch_sync(
            db,
            settings,
            user["id"],
            date_from=args.date_from,
            date_to=args.date_to,
            refresh_gtfs=args.refresh_gtfs,
            auto_pick_first=args.auto_pick,
        )
        print(run["summary_text"])
        return 0 if run["status"] == "ok" else 1

    return 1


if __name__ == "__main__":
    sys.exit(main())
