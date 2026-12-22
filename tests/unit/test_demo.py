"""Checks for the public demo built from the real web UI by scripts/build_demo.py."""

from __future__ import annotations

import re
import runpy
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
BUILD = runpy.run_path(str(ROOT / "scripts" / "build_demo.py"))


@pytest.fixture(scope="module")
def site(tmp_path_factory: pytest.TempPathFactory) -> Path:
    out = tmp_path_factory.mktemp("demo")
    BUILD["build"](out)
    return out


def test_demo_page_uses_only_relative_files_that_exist(site: Path) -> None:
    html = (site / "index.html").read_text(encoding="utf-8")
    links = re.findall(r"""(?:src|href)\s*=\s*"([^"']+)\"""", html)
    local = [link for link in links if not link.startswith(("https://", "#"))]
    assert "./demo.js" in local
    for link in local:
        assert link.startswith("./"), link
        assert (site / link).is_file(), link


def test_fake_server_loads_before_the_ui(site: Path) -> None:
    html = (site / "index.html").read_text(encoding="utf-8")
    assert html.index("./demo.js") < html.index("./screen-renderer.js") < html.index('fetch("/api/')


def test_demo_data_has_no_real_hosts_or_paths(site: Path) -> None:
    script = (site / "demo.js").read_text(encoding="utf-8")
    assert set(re.findall(r"https?://([^/\"']+)", script)) == {"demo.invalid"}
    assert set(re.findall(r"/home/(\w+)", script)) == {"demo"}


def test_build_stops_when_the_ui_changes_shape() -> None:
    with pytest.raises(SystemExit, match="expected exactly one"):
        BUILD["render_index"]("<html></html>")
