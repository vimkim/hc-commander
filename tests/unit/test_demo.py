"""Checks for the public demo page published from docs/demo."""

from __future__ import annotations

import re
from pathlib import Path

DEMO = Path(__file__).resolve().parents[2] / "docs" / "demo"


def test_demo_is_self_contained() -> None:
    html = (DEMO / "index.html").read_text(encoding="utf-8")
    assert not re.search(r"\b(fetch|XMLHttpRequest|WebSocket|EventSource|sendBeacon)\(", html)
    assert not re.search(r"<(script|img|iframe)[^>]+src=|<link[^>]+stylesheet|@import", html)
    urls = set(re.findall(r"https?://([^/\"'\s]+)", html))
    assert urls <= {"github.com", "vimkim.github.io", "www.w3.org"}


def test_demo_publishes_only_expected_files() -> None:
    assert sorted(p.name for p in DEMO.iterdir()) == ["index.html", "preview.png"]
