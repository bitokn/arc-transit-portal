"""Tests for the static GitHub Pages public demo bundle, sample dataset, and personal-data audit."""

from __future__ import annotations

import json
import re
from pathlib import Path

from scripts.build_demo_data import (
    generate_synthetic_sample_csv,
    sample_fixture_patterns,
    verify_patterns_bundle,
    verify_sample_dataset,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
DEMO_DIR = REPO_ROOT / "demo"


def test_public_demo_static_assets_and_relative_paths():
    assert (DEMO_DIR / "index.html").exists()
    assert (DEMO_DIR / "styles.css").exists()
    assert (DEMO_DIR / ".nojekyll").exists()
    assert (DEMO_DIR / "data" / "bus_patterns.json").exists()
    assert (DEMO_DIR / "data" / "sample_arc_export.csv").exists()

    html = (DEMO_DIR / "index.html").read_text(encoding="utf-8")

    # Must not depend on any backend endpoints, OAuth sign-in, or root-anchored /static/ paths
    assert "/api/" not in html
    assert "/auth/" not in html
    assert "/static/" not in html
    assert "Sign in with Google" not in html

    # Every local ./ href or src in demo/index.html must exist inside demo/
    for rel in re.findall(r'(?:href|src)="(\./[^"]+)"', html):
        target = (DEMO_DIR / rel).resolve()
        assert target.exists(), f"Broken relative asset in demo/index.html: {rel}"


def test_synthetic_sample_csv_is_deterministic_and_verified_against_fixed_fixture():
    committed_csv = (DEMO_DIR / "data" / "sample_arc_export.csv").read_text(encoding="utf-8")
    regenerated_csv = generate_synthetic_sample_csv()
    assert committed_csv == regenerated_csv

    verify_sample_dataset(committed_csv, sample_fixture_patterns())


def test_committed_patterns_bundle_validates_even_if_ets_drops_route_4():
    pdata = json.loads((DEMO_DIR / "data" / "bus_patterns.json").read_text(encoding="utf-8"))
    verify_patterns_bundle(pdata)

    without_route_4 = {
        **pdata,
        "trips": [t for t in pdata["trips"] if t["route"] != "4"],
    }
    verify_patterns_bundle(without_route_4)


def test_github_pages_deploy_uses_offline_timetable_and_weekly_refresh_runs_tests():
    tests_yml = (REPO_ROOT / ".github" / "workflows" / "tests.yml").read_text(encoding="utf-8")
    assert "build_demo_data.py --offline" in tests_yml
    assert "requirements-dev.lock" in tests_yml
    assert "ruff check" in tests_yml
    assert "mypy" in tests_yml

    refresh_yml = (REPO_ROOT / ".github" / "workflows" / "refresh-gtfs.yml").read_text(
        encoding="utf-8"
    )
    assert "schedule:" in refresh_yml
    assert "requirements-dev.lock" in refresh_yml
    assert "pytest" in refresh_yml
    assert "node --test demo/tests/*.test.mjs" in refresh_yml
    assert "gh pr create" in refresh_yml

    for wf_path in (REPO_ROOT / ".github" / "workflows").glob("*.yml"):
        wf_text = wf_path.read_text(encoding="utf-8")
        uses = re.findall(r"^\s*-?\s*uses:\s*([^\s#]+)", wf_text, flags=re.MULTILINE)
        assert uses, f"Expected uses: entries in {wf_path.name}"
        for ref in uses:
            assert re.fullmatch(r"[^@]+@[0-9a-f]{40}", ref), (
                f"Unpinned GitHub Action '{ref}' in {wf_path.name}"
            )


def test_no_personal_identifiers_or_secrets_in_public_demo_or_tracked_configs():
    # No personal webmail addresses, OAuth/API key prefixes, or non-RFC-5737 bare IPs
    forbidden_patterns = [
        r"[A-Za-z0-9._%+-]+@(?:gmail|yahoo|hotmail|outlook|icloud)\.com",
        r"GOCSPX-",  # Google OAuth client secret prefix
        r"AIza[0-9A-Za-z_-]{20,}",  # Google API key prefix
    ]
    combined_re = re.compile("|".join(forbidden_patterns), flags=re.IGNORECASE)
    ipv4_re = re.compile(r"\b(\d{1,3}(?:\.\d{1,3}){3})\b")
    allowed_doc_ips = {"127.0.0.1", "0.0.0.0", "192.0.2.1", "198.51.100.1", "203.0.113.10"}

    files_to_scan = [
        *DEMO_DIR.rglob("*"),
        REPO_ROOT / ".env.example",
        REPO_ROOT / "README.md",
        *list((REPO_ROOT / "deploy").rglob("*")),
    ]

    for path in files_to_scan:
        if not path.is_file() or path.suffix == ".woff2":
            continue
        text = path.read_text(encoding="utf-8", errors="replace")
        match = combined_re.search(text)
        rel = path.relative_to(REPO_ROOT)
        assert match is None, f"Found personal email or secret pattern '{match.group(0)}' in {rel}"
        for ip_match in ipv4_re.finditer(text):
            ip = ip_match.group(1)
            # Ignore version-like numbers in bus_patterns.json; check dotted quads in docs/config/UI
            if path.name != "bus_patterns.json":
                assert ip in allowed_doc_ips, f"Found non-documentation IPv4 '{ip}' in {rel}"
