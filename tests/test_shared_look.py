"""Both sites share one look, so their style sheet and its fonts must be the same files."""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_both_sites_use_the_same_styles_and_fonts():
    server, public = ROOT / "app/static", ROOT / "demo"
    css = (server / "styles.css").read_text(encoding="utf-8")
    assert (public / "styles.css").read_text(encoding="utf-8") == css

    fonts = re.findall(r'url\("\./(fonts/[^"]+)"\)', css)
    assert fonts
    for font in fonts:
        assert (public / font).read_bytes() == (server / font).read_bytes(), font
