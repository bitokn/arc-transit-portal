"""Tests for O4 safe side-by-side deployment, .env validation, VACUUM INTO backup, and rollback."""

from __future__ import annotations

import http.server
import os
import re
import shutil
import signal
import socket
import sqlite3
import stat
import subprocess
import sys
import threading
import time
from pathlib import Path

from app.db import Database

REPO_ROOT = Path(__file__).resolve().parent.parent
INSTALL_SCRIPT = REPO_ROOT / "deploy" / "install_release.sh"


def _make_stage(tmp_path: Path) -> Path:
    stage = tmp_path / "stage"
    shutil.copytree(REPO_ROOT / "app", stage / "app")
    shutil.copytree(REPO_ROOT / "deploy", stage / "deploy")
    shutil.copy(REPO_ROOT / "requirements.txt", stage / "requirements.txt")
    shutil.copy(REPO_ROOT / "requirements.lock", stage / "requirements.lock")
    return stage


def _make_fake_bin(tmp_path: Path, name: str, script: str) -> Path:
    path = tmp_path / name
    path.write_text("#!/usr/bin/env bash\n" + script, encoding="utf-8")
    path.chmod(0o755)
    return path


def _start_health_server(status_code: int = 200, body: bytes = b'{"status":"ok"}'):
    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(status_code)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format, *args):  # noqa: A002
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, f"http://127.0.0.1:{port}/health"


def _venv_root() -> Path:
    return Path(sys.prefix)


def _base_env(
    tmp_path: Path, app_dir: Path, health_url: str, *, systemctl_log: Path | None = None
) -> dict[str, str]:
    log_line = f'echo "$*" >> "{systemctl_log}"\n' if systemctl_log else ""
    systemctl = _make_fake_bin(tmp_path, "fake-systemctl", f"{log_line}exit 0\n")
    journalctl = _make_fake_bin(tmp_path, "fake-journalctl", "exit 0\n")
    return os.environ | {
        "APP_DIR": str(app_dir),
        "UNIT_DEST": str(tmp_path / "bus-tracker.service"),
        "HEALTH_URL": health_url,
        "HEALTH_TIMEOUT_SEC": "2",
        "VENV_SOURCE": str(_venv_root()),
        "SKIP_CHOWN": "1",
        "SYSTEMCTL_CMD": str(systemctl),
        "JOURNALCTL_CMD": str(journalctl),
    }


def test_install_release_rejects_unsafe_env_before_touching_running_release(tmp_path: Path):
    stage = _make_stage(tmp_path)
    app_dir = tmp_path / "opt"
    prev_release = app_dir / "releases" / "prev-good"
    prev_release.mkdir(parents=True)
    (app_dir / "current").symlink_to(prev_release)
    env_file = app_dir / ".env"
    env_file.write_text(
        "BASE_URL=https://transit.example.com\nAPP_SECRET_KEY=change-me-to-a-long-random-string\n",
        encoding="utf-8",
    )
    systemctl_log = tmp_path / "systemctl.log"

    server, url = _start_health_server()
    try:
        res = subprocess.run(
            ["bash", str(INSTALL_SCRIPT), str(stage)],
            env=_base_env(tmp_path, app_dir, url, systemctl_log=systemctl_log),
            capture_output=True,
            text=True,
        )
    finally:
        server.shutdown()

    assert res.returncode != 0
    assert "Configuration check failed:" in res.stderr
    assert "APP_SECRET_KEY" in res.stderr
    assert not systemctl_log.exists()
    # Previous release pointer is untouched, and no failed release dir was left behind.
    assert (app_dir / "current").resolve() == prev_release.resolve()
    assert [p.name for p in (app_dir / "releases").iterdir()] == ["prev-good"]


def test_install_release_creates_mode_700_data_dir_and_vacuum_backup_with_wal(tmp_path: Path):
    stage = _make_stage(tmp_path)
    app_dir = tmp_path / "opt"
    data_dir = app_dir / "data"
    data_dir.mkdir(parents=True)
    data_dir.chmod(0o755)  # simulate legacy world-readable folder from old setup.sh

    # Populate WAL-mode SQLite DB and keep an open write-ahead transaction's WAL file present
    db_path = data_dir / "bus_tracker.db"
    db = Database(db_path)
    user = db.upsert_user("owner@example.com")
    with db.batch():
        for i in range(25):
            db.set_kv(f"k{i}", f"v{i}")

    env_file = app_dir / ".env"
    env_file.write_text(
        f"BASE_URL=https://transit.example.com\n"
        f"APP_SECRET_KEY={'s' * 48}\n"
        f"ALLOW_DEV_AUTH=false\n"
        f"DATA_DIR={data_dir}\n",
        encoding="utf-8",
    )

    server, url = _start_health_server()
    try:
        res = subprocess.run(
            ["bash", str(INSTALL_SCRIPT), str(stage)],
            env=_base_env(tmp_path, app_dir, url),
            capture_output=True,
            text=True,
        )
    finally:
        server.shutdown()

    assert res.returncode == 0, res.stderr
    assert stat.S_IMODE(data_dir.stat().st_mode) == 0o700
    assert (app_dir / "current").is_symlink()

    backups = list((data_dir / "backups").glob("bus_tracker-*.db"))
    assert len(backups) == 1
    assert stat.S_IMODE(backups[0].stat().st_mode) == 0o600
    conn = sqlite3.connect(backups[0])
    try:
        count = conn.execute("SELECT COUNT(*) FROM kv_state").fetchone()[0]
        email = conn.execute("SELECT email FROM users WHERE id = ?", (user["id"],)).fetchone()[0]
    finally:
        conn.close()
    assert count == 25
    assert email == "owner@example.com"


def test_install_release_rolls_back_current_unit_and_env_when_health_fails(tmp_path: Path):
    stage = _make_stage(tmp_path)
    app_dir = tmp_path / "opt"
    prev_release = app_dir / "releases" / "prev-good"
    prev_release.mkdir(parents=True)
    (app_dir / "current").symlink_to(prev_release)

    unit_dest = tmp_path / "bus-tracker.service"
    unit_dest.write_text("# previous unit\n", encoding="utf-8")

    env_file = app_dir / ".env"
    old_env = f"BASE_URL=https://transit.example.com\nAPP_SECRET_KEY={'a' * 48}\n"
    env_file.write_text(old_env, encoding="utf-8")

    incoming_env = app_dir / ".env.incoming"
    incoming_env.write_text(
        f"BASE_URL=https://transit.example.com\nAPP_SECRET_KEY={'b' * 48}\n",
        encoding="utf-8",
    )
    systemctl_log = tmp_path / "systemctl.log"

    server, url = _start_health_server(status_code=503, body=b'{"status":"bad"}')
    try:
        env = _base_env(tmp_path, app_dir, url, systemctl_log=systemctl_log) | {
            "ENV_INCOMING": str(incoming_env)
        }
        res = subprocess.run(
            ["bash", str(INSTALL_SCRIPT), str(stage)],
            env=env,
            capture_output=True,
            text=True,
        )
    finally:
        server.shutdown()

    assert res.returncode != 0
    assert "Health check failed" in res.stderr
    assert "rolling back" in res.stderr
    assert "No release answers now" in res.stderr
    calls = systemctl_log.read_text(encoding="utf-8").splitlines()
    assert calls.count("restart bus-tracker") == 2
    assert (app_dir / "current").resolve() == prev_release.resolve()
    assert unit_dest.read_text(encoding="utf-8") == "# previous unit\n"
    assert env_file.read_text(encoding="utf-8") == old_env
    assert not incoming_env.exists()
    assert [p.name for p in (app_dir / "releases").iterdir()] == ["prev-good"]


def test_interrupted_update_goes_back_to_the_earlier_release(tmp_path: Path):
    """A cancelled workflow or a lost connection closes the pipe that the script prints to."""
    stage = _make_stage(tmp_path)
    app_dir = tmp_path / "opt"
    prev_release = app_dir / "releases" / "prev-good"
    prev_release.mkdir(parents=True)
    (app_dir / "current").symlink_to(prev_release)
    (app_dir / ".env").write_text(
        f"BASE_URL=https://transit.example.com\nAPP_SECRET_KEY={'a' * 48}\n", encoding="utf-8"
    )
    unit_dest = tmp_path / "bus-tracker.service"
    unit_dest.write_text("# previous unit\n", encoding="utf-8")

    interrupted = tmp_path / "interrupted"
    systemctl_log = tmp_path / "systemctl.log"
    server, url = _start_health_server()
    try:
        env = _base_env(tmp_path, app_dir, url)
        _make_fake_bin(
            tmp_path,
            "fake-systemctl",
            f'echo "$*" >> "{systemctl_log}"\nuntil [ -e "{interrupted}" ]; do sleep 0.02; done\n',
        )
        proc = subprocess.Popen(
            ["bash", str(INSTALL_SCRIPT), str(stage)],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        assert proc.stdout is not None
        for line in proc.stdout:
            if line.startswith("==> Switching"):
                break
        proc.stdout.close()
        interrupted.touch()
        assert proc.wait(timeout=60) != 0
    finally:
        server.shutdown()

    assert (app_dir / "current").resolve() == prev_release.resolve()
    assert unit_dest.read_text(encoding="utf-8") == "# previous unit\n"
    assert systemctl_log.read_text(encoding="utf-8").splitlines() == [
        "daemon-reload",
        "restart bus-tracker",
        "stop bus-tracker",
        "daemon-reload",
        "restart bus-tracker",
    ]
    assert [p.name for p in (app_dir / "releases").iterdir()] == ["prev-good"]


def test_backups_stay_for_a_month_even_when_every_merge_deploys(tmp_path: Path):
    stage = _make_stage(tmp_path)
    app_dir = tmp_path / "opt"
    data_dir = app_dir / "data"
    backups = data_dir / "backups"
    backups.mkdir(parents=True)
    Database(data_dir / "bus_tracker.db")
    (app_dir / ".env").write_text(
        f"BASE_URL=https://transit.example.com\nAPP_SECRET_KEY={'s' * 48}\nDATA_DIR={data_dir}\n",
        encoding="utf-8",
    )

    def deploy_with_backups_of_age(*days: int) -> set[str]:
        """Names of the earlier backups that are left after one more deploy."""
        for path in backups.iterdir():
            path.unlink()
        for age in days:
            path = backups / f"bus_tracker-{age}.db"
            path.touch()
            os.utime(path, (time.time() - age * 86400,) * 2)
        server, url = _start_health_server()
        try:
            res = subprocess.run(
                ["bash", str(INSTALL_SCRIPT), str(stage)],
                env=_base_env(tmp_path, app_dir, url),
                capture_output=True,
                text=True,
            )
        finally:
            server.shutdown()
        assert res.returncode == 0, res.stderr
        left = {p.name.removeprefix("bus_tracker-").removesuffix(".db") for p in backups.iterdir()}
        assert len(left & {str(age) for age in days}) == len(left) - 1  # plus the new one
        return left & {str(age) for age in days}

    # Busy month: everything recent stays, however much it is.
    assert deploy_with_backups_of_age(0, 1, 2, 3, 4, 5, 29, 32, 90) == {
        *("0", "1", "2", "3", "4", "5", "29")
    }
    # Quiet months: the five newest stay, however old they are.
    assert deploy_with_backups_of_age(40, 50, 60, 70, 80, 90) == {"40", "50", "60", "70"}


def test_update_script_never_copies_env_to_tmp():
    text = (REPO_ROOT / "deploy" / "update.sh").read_text(encoding="utf-8")
    assert "scp" not in text
    assert "/tmp" not in text
    assert ".env.incoming" in text


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _make_real_systemctl(
    tmp_path: Path,
    app_dir: Path,
    unit_dest: Path,
    port: int,
    pid_file: Path,
    log_file: Path,
    *,
    readonly_release: bool = False,
) -> Path:
    """Fake systemctl that parses the installed systemd unit and launches the real uvicorn app."""
    py = sys.executable
    ro_flag = "1" if readonly_release else "0"
    runner = tmp_path / "systemd_runner.py"
    runner.write_text(
        f"""
import os, re, shlex, signal, subprocess, sys, time
from pathlib import Path

args = sys.argv[1:]
if not args or args[0] == "daemon-reload":
    sys.exit(0)
if args[0] not in {{"restart", "stop"}}:
    sys.exit(0)

app_dir = Path({str(app_dir)!r})
unit_path = Path({str(unit_dest)!r})
pid_file = Path({str(pid_file)!r})
log_file = Path({str(log_file)!r})
port = {port!r}
readonly_release = {ro_flag!r} == "1"

if pid_file.exists():
    try:
        old_pid = int(pid_file.read_text().strip())
        os.kill(old_pid, signal.SIGTERM)
        for _ in range(40):
            try:
                os.kill(old_pid, 0)
            except ProcessLookupError:
                break
            time.sleep(0.05)
    except Exception:
        pass
    pid_file.unlink(missing_ok=True)

if args[0] == "stop":
    sys.exit(0)

unit = unit_path.read_text(encoding="utf-8")
unit_local = unit.replace("/opt/bus-tracker", str(app_dir)).replace(
    "--port 8080", f"--port {{port}}"
)

def field(name: str) -> str:
    m = re.search(rf"^{{name}}=(.+)$", unit_local, re.MULTILINE)
    assert m, f"Missing {{name}} in unit"
    return m.group(1).strip()

work_dir = Path(field("WorkingDirectory"))
env_file = Path(field("EnvironmentFile"))
exec_start = field("ExecStart")

if readonly_release:
    current_target = (app_dir / "current").resolve()
    current_target.chmod(0o555)

env = {{"PATH": os.environ.get("PATH", ""), "TZ": "America/Edmonton"}}
for line in env_file.read_text(encoding="utf-8").splitlines():
    stripped = line.strip()
    if stripped and not stripped.startswith("#") and "=" in stripped:
        k, v = stripped.split("=", 1)
        env[k.strip()] = v.strip()

cmd = shlex.split(exec_start)
cmd = [{py!r}, "-m", "uvicorn", *cmd[1:]]

with log_file.open("ab") as log_out:
    proc = subprocess.Popen(
        cmd,
        cwd=str(work_dir),
        env=env,
        stdout=log_out,
        stderr=subprocess.STDOUT,
        start_new_session=True,
    )
pid_file.write_text(str(proc.pid), encoding="utf-8")
""",
        encoding="utf-8",
    )
    return _make_fake_bin(tmp_path, "real-systemctl", f'exec "{py}" "{runner}" "$@"\n')


def _stop_pid_file(pid_file: Path) -> None:
    if not pid_file.exists():
        return
    try:
        pid = int(pid_file.read_text(encoding="utf-8").strip())
        os.kill(pid, signal.SIGTERM)
    except Exception:
        pass


def test_install_release_starts_real_app_with_env_example_relative_paths(tmp_path: Path):
    stage = _make_stage(tmp_path)
    app_dir = tmp_path / "opt"
    app_dir.mkdir(parents=True)
    unit_dest = tmp_path / "bus-tracker.service"
    pid_file = tmp_path / "app.pid"
    log_file = tmp_path / "app.log"
    port = _free_port()

    # Use the exact relative paths shipped in .env.example (DATA_DIR=./data, DB_PATH=./data/...)
    example = (REPO_ROOT / ".env.example").read_text(encoding="utf-8")
    env_text = re.sub(r"^APP_SECRET_KEY=.*$", f"APP_SECRET_KEY={'x' * 48}", example, flags=re.M)
    env_text = re.sub(
        r"^BASE_URL=.*$", "BASE_URL=https://transit.example.com", env_text, flags=re.M
    )
    (app_dir / ".env").write_text(env_text, encoding="utf-8")

    systemctl = _make_real_systemctl(
        tmp_path, app_dir, unit_dest, port, pid_file, log_file, readonly_release=True
    )
    journalctl = _make_fake_bin(
        tmp_path, "fake-journalctl", f'cat "{log_file}" 2>/dev/null || true\n'
    )

    env = os.environ | {
        "APP_DIR": str(app_dir),
        "UNIT_DEST": str(unit_dest),
        "HEALTH_URL": f"http://127.0.0.1:{port}/health",
        "HEALTH_TIMEOUT_SEC": "8",
        "VENV_SOURCE": str(_venv_root()),
        "SKIP_CHOWN": "1",
        "SYSTEMCTL_CMD": str(systemctl),
        "JOURNALCTL_CMD": str(journalctl),
    }

    try:
        res = subprocess.run(
            ["bash", str(INSTALL_SCRIPT), str(stage)],
            env=env,
            capture_output=True,
            text=True,
        )
    finally:
        _stop_pid_file(pid_file)
        for p in (app_dir / "releases").glob("*"):
            if p.is_dir():
                p.chmod(0o755)

    assert res.returncode == 0, f"STDOUT:\n{res.stdout}\nSTDERR:\n{res.stderr}"
    assert (app_dir / "data" / "bus_tracker.db").exists()
    assert not ((app_dir / "current").resolve() / "data").exists()

    readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
    assert "cd /opt/bus-tracker &&" in readme


def test_rollback_restores_database_backup_after_failed_migration(tmp_path: Path):
    import urllib.request

    from app.db import CURRENT_SCHEMA_VERSION

    app_dir = tmp_path / "opt"
    app_dir.mkdir(parents=True)
    unit_dest = tmp_path / "bus-tracker.service"
    pid_file = tmp_path / "app.pid"
    log_file = tmp_path / "app.log"
    port = _free_port()

    example = (REPO_ROOT / ".env.example").read_text(encoding="utf-8")
    env_text = re.sub(r"^APP_SECRET_KEY=.*$", f"APP_SECRET_KEY={'x' * 48}", example, flags=re.M)
    env_text = re.sub(
        r"^BASE_URL=.*$", "BASE_URL=https://transit.example.com", env_text, flags=re.M
    )
    (app_dir / ".env").write_text(env_text, encoding="utf-8")

    systemctl = _make_real_systemctl(tmp_path, app_dir, unit_dest, port, pid_file, log_file)
    journalctl = _make_fake_bin(
        tmp_path, "fake-journalctl", f'cat "{log_file}" 2>/dev/null || true\n'
    )
    base_env = os.environ | {
        "APP_DIR": str(app_dir),
        "UNIT_DEST": str(unit_dest),
        "HEALTH_URL": f"http://127.0.0.1:{port}/health",
        "HEALTH_TIMEOUT_SEC": "4",
        "VENV_SOURCE": str(_venv_root()),
        "SKIP_CHOWN": "1",
        "SYSTEMCTL_CMD": str(systemctl),
        "JOURNALCTL_CMD": str(journalctl),
    }

    stage1 = _make_stage(tmp_path / "r1")
    try:
        # 1. Deploy good release v1 and seed a user row in the live database.
        r1 = subprocess.run(
            ["bash", str(INSTALL_SCRIPT), str(stage1)],
            env=base_env,
            capture_output=True,
            text=True,
        )
        assert r1.returncode == 0, f"Release 1 failed:\n{r1.stdout}\n{r1.stderr}"
        prev_release = (app_dir / "current").resolve()

        db_path = app_dir / "data" / "bus_tracker.db"
        Database(db_path).upsert_user("owner@example.com")

        # 2. Build a broken release v2 that migrates the DB to a higher schema version,
        #    then crashes during startup (after migration) so /health fails.
        stage2 = _make_stage(tmp_path / "r2")
        db_py = stage2 / "app" / "db.py"
        db_src = db_py.read_text(encoding="utf-8")
        next_ver = CURRENT_SCHEMA_VERSION + 1
        db_src = db_src.replace(
            "CURRENT_SCHEMA_VERSION: int = MIGRATIONS[-1][0]",
            f"def _migrate_v{next_ver}(conn: sqlite3.Connection) -> None:\n"
            f'    conn.execute("CREATE TABLE v{next_ver}_marker (id INTEGER PRIMARY KEY)")\n\n'
            f"MIGRATIONS = (*MIGRATIONS, ({next_ver}, _migrate_v{next_ver}))\n"
            "CURRENT_SCHEMA_VERSION: int = MIGRATIONS[-1][0]",
        )
        db_py.write_text(db_src, encoding="utf-8")

        main_py = stage2 / "app" / "main.py"
        main_src = main_py.read_text(encoding="utf-8")
        main_src = main_src.replace(
            "    auth = AuthManager(cfg, db)",
            '    raise RuntimeError("boom after DB migration")',
        )
        main_py.write_text(main_src, encoding="utf-8")

        # 3. Attempt deploying broken release v2; it must fail and roll back cleanly.
        r2 = subprocess.run(
            ["bash", str(INSTALL_SCRIPT), str(stage2)],
            env=base_env,
            capture_output=True,
            text=True,
        )
        assert r2.returncode != 0
        assert "The earlier release is running again" in r2.stderr
        assert (app_dir / "current").resolve() == prev_release

        # 4. After rollback, the DB must be restored to CURRENT_SCHEMA_VERSION and
        #    Release 1 must actually be healthy again (not crashed on a newer user_version).
        conn = sqlite3.connect(db_path)
        try:
            ver = conn.execute("PRAGMA user_version").fetchone()[0]
            email = conn.execute("SELECT email FROM users").fetchone()[0]
        finally:
            conn.close()
        assert ver == CURRENT_SCHEMA_VERSION
        assert email == "owner@example.com"

        healthy = False
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=1.0) as resp:
                    if resp.status == 200:
                        healthy = True
                        break
            except Exception:
                time.sleep(0.15)
        assert healthy, f"Old release failed to restart after rollback:\n{log_file.read_text()}"
    finally:
        _stop_pid_file(pid_file)


def test_install_release_ignores_legacy_app_dir_in_app_root(tmp_path: Path):
    stage = _make_stage(tmp_path)
    app_dir = tmp_path / "opt"
    app_dir.mkdir(parents=True)

    # Simulate an old-layout VM that still has /opt/bus-tracker/app without ConfigError.
    legacy_app = app_dir / "app"
    legacy_app.mkdir()
    (legacy_app / "__init__.py").write_text("", encoding="utf-8")
    (legacy_app / "config.py").write_text(
        "def load_settings(*_a, **_kw):\n    raise RuntimeError('old app.config imported')\n",
        encoding="utf-8",
    )
    (legacy_app / "main.py").write_text(
        "def create_app():\n    raise RuntimeError('old app.main imported')\n",
        encoding="utf-8",
    )

    unit_dest = tmp_path / "bus-tracker.service"
    pid_file = tmp_path / "app.pid"
    log_file = tmp_path / "app.log"
    port = _free_port()

    example = (REPO_ROOT / ".env.example").read_text(encoding="utf-8")
    env_text = re.sub(r"^APP_SECRET_KEY=.*$", f"APP_SECRET_KEY={'x' * 48}", example, flags=re.M)
    env_text = re.sub(
        r"^BASE_URL=.*$", "BASE_URL=https://transit.example.com", env_text, flags=re.M
    )
    (app_dir / ".env").write_text(env_text, encoding="utf-8")

    systemctl = _make_real_systemctl(tmp_path, app_dir, unit_dest, port, pid_file, log_file)
    journalctl = _make_fake_bin(
        tmp_path, "fake-journalctl", f'cat "{log_file}" 2>/dev/null || true\n'
    )
    env = os.environ | {
        "APP_DIR": str(app_dir),
        "UNIT_DEST": str(unit_dest),
        "HEALTH_URL": f"http://127.0.0.1:{port}/health",
        "HEALTH_TIMEOUT_SEC": "8",
        "VENV_SOURCE": str(_venv_root()),
        "SKIP_CHOWN": "1",
        "SYSTEMCTL_CMD": str(systemctl),
        "JOURNALCTL_CMD": str(journalctl),
    }

    try:
        res = subprocess.run(
            ["bash", str(INSTALL_SCRIPT), str(stage)],
            env=env,
            capture_output=True,
            text=True,
        )
    finally:
        _stop_pid_file(pid_file)

    assert res.returncode == 0, f"STDOUT:\n{res.stdout}\nSTDERR:\n{res.stderr}"
    assert (app_dir / "data" / "bus_tracker.db").exists()
    assert "old app." not in (log_file.read_text(encoding="utf-8") if log_file.exists() else "")

    readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
    assert "python -P -m app.cli import-legacy" in readme
