"""Tests for automatic deploys. The repository is public, so everybody can read what they print."""

from __future__ import annotations

import os
import re
import subprocess
import tarfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
WORKFLOW = REPO_ROOT / ".github" / "workflows" / "deploy.yml"

VM = "private-vm"
PROJECT = "private-project"
ADDRESS = "203.0.113.10"
SITE = "https://private-site.example.com"
VISITOR = "198.51.100.1"
PRIVATE = (VM, PROJECT, ADDRESS, SITE, VISITOR, "code=", "owner@", "Traceback")

# What the real gcloud and the real server write.
FAKE_GCLOUD = f"""#!/usr/bin/env bash
printf '%s\\n' "$*" | head -n 1 >> "$CALLS"
echo "Updated [https://www.googleapis.com/compute/v1/projects/{PROJECT}/instances/{VM}]." >&2
if [[ "$*" == *--command=true ]]; then
  if [ -n "${{UNREACHABLE:-}}" ]; then
    echo "ssh: connect to host {ADDRESS} port 22: Connection timed out" >&2
    echo " - Required 'compute.instances.get' permission for 'projects/{PROJECT}/{VM}'" >&2
    exit 1
  fi
  exit 0
fi
cat > "$BUNDLE"
echo "==> Validating server configuration against the new code..."
echo "Configuration check failed: APP_SECRET_KEY is too short when BASE_URL is {SITE}" >&2
echo "Dec 23 10:00:00 {VM} uvicorn[1]: {VISITOR} GET /auth/callback?code=abc owner@example.com"
echo "Traceback (most recent call last):" >&2
[ -z "${{BROKEN:-}}" ] || {{
  echo "ERROR: New release failed verification" >&2
  echo "==> The earlier release is running again." >&2
  exit 1
}}
echo "==> Release 1 is live and healthy."
"""


def _deploy(tmp_path: Path, **extra: str) -> tuple[subprocess.CompletedProcess[str], list[str]]:
    gcloud = tmp_path / "bin" / "gcloud"
    gcloud.parent.mkdir()
    gcloud.write_text(FAKE_GCLOUD, encoding="utf-8")
    gcloud.chmod(0o755)
    calls = tmp_path / "calls"
    env = os.environ | {
        "PATH": f"{gcloud.parent}:{os.environ['PATH']}",
        "HOME": str(tmp_path),  # it makes an SSH key there
        "VM_NAME": f" {VM}\n",
        "CLOUDSDK_CORE_PROJECT": PROJECT,
        "CALLS": str(calls),
        "BUNDLE": str(tmp_path / "bundle.tar.gz"),
    }
    result = subprocess.run(
        ["bash", str(REPO_ROOT / "deploy" / "from_github.sh")],
        env=env | extra,
        capture_output=True,
        text=True,
    )
    return result, calls.read_text(encoding="utf-8").splitlines()


def _assert_nothing_private(result: subprocess.CompletedProcess[str]) -> None:
    for word in PRIVATE:
        assert word not in result.stdout + result.stderr, word


def test_public_log_shows_progress_and_nothing_about_the_server(tmp_path: Path):
    result, calls = _deploy(tmp_path)

    assert result.returncode == 0, result.stderr
    assert "==> Release 1 is live and healthy." in result.stdout
    _assert_nothing_private(result)

    # Both connections use the same key, and the server drops it by itself.
    assert len(calls) == 2
    assert all(call.startswith(f"compute ssh {VM} --zone=us-central1-a ") for call in calls)
    ends = {re.findall(r"--ssh-key-expiration=(\S+)", call)[0] for call in calls}
    assert len(ends) == 1
    assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", ends.pop())

    with tarfile.open(tmp_path / "bundle.tar.gz") as bundle:
        assert "app/main.py" in bundle.getnames()


def test_failed_update_fails_the_run_and_still_shows_nothing_private(tmp_path: Path):
    result, _ = _deploy(tmp_path, BROKEN="1")

    assert result.returncode == 1
    assert "ERROR: New release failed verification" in result.stdout
    assert "==> The earlier release is running again." in result.stdout
    assert "::error::The update failed" in result.stdout
    _assert_nothing_private(result)


def test_unreachable_server_shows_the_reason_without_names_and_changes_nothing(tmp_path: Path):
    result, calls = _deploy(tmp_path, UNREACHABLE="1")

    assert result.returncode == 1
    assert "port 22: Connection timed out" in result.stdout
    assert "Required 'compute.instances.get' permission" in result.stdout
    assert "Nothing was changed" in result.stdout
    assert len(calls) == 1
    _assert_nothing_private(result)


def test_workflow_deploys_only_tested_code_from_main_whenever_the_bundle_changes():
    text = WORKFLOW.read_text(encoding="utf-8")
    tests, deploy = text.split("\n  deploy:\n")

    assert "branches: [main]" in tests
    assert "pytest" in tests
    assert "needs: test" in deploy
    assert "if: github.ref == 'refs/heads/main'" in deploy

    # Only the job that runs nothing but our own scripts may sign in to the cloud.
    assert "id-token" not in tests
    assert "pip install" not in deploy
    assert set(re.findall(r"^ +run: ([^|\n]+)$", deploy, re.MULTILINE)) == {
        "./deploy/from_github.sh"
    }

    script = (REPO_ROOT / "deploy" / "update.sh").read_text(encoding="utf-8")
    packed = re.findall(r'^tar -czf .* -C "\$\{REPO_ROOT\}" (.+)$', script, re.MULTILINE)[0].split()
    paths = {p.removesuffix("/**") for p in re.findall(r'^ +- "([^"]+)"$', tests, re.MULTILINE)}
    assert set(packed) - {".env.example"} <= paths  # the example only matters on a new server


def _check_settings(tmp_path: Path, **settings: str) -> tuple[int, str, str]:
    text = WORKFLOW.read_text(encoding="utf-8")
    block = re.search(r"id: settings\n +run: \|\n((?: {10}.*\n)+)", text)
    assert block is not None
    output = tmp_path / "output"
    output.write_text("", encoding="utf-8")
    names = ("VM_NAME", "GCP_SERVICE_ACCOUNT", "GCP_WIF_PROVIDER")
    result = subprocess.run(
        ["bash", "-e", "-c", block.group(1)],
        env=os.environ | dict.fromkeys(names, "") | settings | {"GITHUB_OUTPUT": str(output)},
        capture_output=True,
        text=True,
    )
    return result.returncode, result.stdout, output.read_text(encoding="utf-8")


def test_workflow_skips_without_a_server_and_complains_about_half_a_setup(tmp_path: Path):
    code, shown, output = _check_settings(tmp_path)
    assert (code, output) == (0, "")
    assert "::notice::" in shown

    code, shown, output = _check_settings(tmp_path, VM_NAME=VM)
    assert (code, output) == (1, "")
    assert "GCP_SERVICE_ACCOUNT GCP_WIF_PROVIDER" in shown
    assert VM not in shown

    code, shown, output = _check_settings(
        tmp_path,
        VM_NAME=VM,
        GCP_SERVICE_ACCOUNT=f"deploy@{PROJECT}.iam.gserviceaccount.com",
        GCP_WIF_PROVIDER="projects/1/locations/global/workloadIdentityPools/a/providers/b",
    )
    assert (code, output) == (0, "ready=true\n")
    assert shown == f"::add-mask::{PROJECT}\n"  # later steps would print it otherwise
