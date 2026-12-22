"""Tests for CLI email validation, startup recovery, and side-effect-free imports (Q4, Q5)."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from app import cli
from app.db import Database
from tests.helpers import OWNER, make_settings, signed_in_client


def test_Q4_a_mistyped_email_is_an_error_not_a_new_account(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
    settings = make_settings(tmp_path)  # allows OWNER, who has not signed in yet
    monkeypatch.setattr(cli, "load_settings", lambda: settings)
    month = tmp_path / "2030_01.csv"
    month.write_text(
        "Route,Direction,Entry Stop,Exit Stop,Start Time,End Time,Duration,Is Guessed\n",
        encoding="utf-8",
    )

    def import_for(email: str) -> int:
        try:
            return cli.main(["import-legacy", str(month), "--email", email])
        except SystemExit as exc:
            return int(exc.code) if isinstance(exc.code, int) else 1

    assert import_for(OWNER) == 0  # the README lets you import before the first sign-in
    assert import_for("ownr@example.com") != 0
    assert "ALLOWED_GOOGLE_EMAILS" in capsys.readouterr().err
    assert Database(settings.db_path).get_user_by_email("ownr@example.com") is None


def test_Q4_a_run_that_died_is_not_shown_as_running_forever(tmp_path: Path):
    client = signed_in_client(tmp_path)
    db: Database = client.app.state.db
    db.create_sync_run(db.get_user_by_email(OWNER)["id"], trigger_type="arc_fetch")

    restarted = signed_in_client(tmp_path)
    (run,) = restarted.get("/api/runs").json()["runs"]
    assert run["status"] == "error"
    assert run["finished_at"] is not None
    assert "restarted" in (run["error_message"] or "").lower()


def test_Q5_importing_the_app_has_no_side_effects(tmp_path: Path):
    """`app = create_app()` at import time creates a database in whatever folder this runs in."""
    repo_root = Path(__file__).resolve().parent.parent
    env = {**os.environ, "PYTHONPATH": str(repo_root), "PYTHONDONTWRITEBYTECODE": "1"}
    env.pop("DATA_DIR", None)
    subprocess.run([sys.executable, "-c", "import app.main"], cwd=tmp_path, env=env, check=True)
    assert list(tmp_path.iterdir()) == []

