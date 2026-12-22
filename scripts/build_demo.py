#!/usr/bin/env python3
"""Build the static public demo: the real web UI on top of a fake in-browser server."""

from __future__ import annotations

import argparse
import re
import shutil
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ASSETS = ROOT / "src" / "hc_commander" / "web" / "assets"
DEMO = ROOT / "docs" / "demo"
SITE_URL = "https://vimkim.dev/hc-commander/"
REPO_URL = "https://github.com/vimkim/hc-commander"
DESCRIPTION = "Read-only demo of the hc-commander web UI. All data is made up."

COPIED_ASSETS = ("icon.svg", "apple-touch-icon.png", "screen-renderer.css", "screen-renderer.js")
HEAD_EXTRA = f"""\
  <meta name="description" content="{DESCRIPTION}">
  <meta property="og:title" content="hc-commander demo">
  <meta property="og:description" content="{DESCRIPTION}">
  <meta property="og:url" content="{SITE_URL}">
  <meta property="og:image" content="{SITE_URL}preview.png">
  <meta name="twitter:card" content="summary_large_image">
  <style>
    /* Nobody can sign in to the demo, so leave out the controls that offer it. */
    #open-login-btn, #auth-panel, #alerts-btn, [data-open-signin] {{
      display: none !important;
    }}
  </style>
"""


def _replace_once(html: str, old: str, new: str) -> str:
    """Replace text that must occur exactly once, so UI changes cannot silently break the demo."""
    count = html.count(old)
    if count != 1:
        raise SystemExit(f"build_demo: expected exactly one {old!r} in index.html, found {count}")
    return html.replace(old, new)


def render_index(html: str) -> str:
    """Turn the served index.html into a page that works from any static path."""
    html = _replace_once(html, '  <link rel="manifest" href="/manifest.webmanifest">\n', "")
    html = _replace_once(html, "</head>", HEAD_EXTRA + "</head>")
    html = _replace_once(
        html, '<a href="/api-docs">API Docs</a>', f'<a href="{REPO_URL}">Source on GitHub</a>'
    )
    html = _replace_once(
        html,
        '<script src="/screen-renderer.js"></script>',
        '<script src="./demo.js"></script>\n  <script src="/screen-renderer.js"></script>',
    )
    names = "|".join(re.escape(name) for name in COPIED_ASSETS)
    return re.sub(rf'"/((?:{names}|vendor/)[^"]*)"', r'"./\1"', html)


def build(out: Path) -> None:
    """Write the complete demo site into ``out``."""
    out.mkdir(parents=True, exist_ok=True)
    index = render_index((ASSETS / "index.html").read_text(encoding="utf-8"))
    (out / "index.html").write_text(index, encoding="utf-8")
    for name in COPIED_ASSETS:
        shutil.copyfile(ASSETS / name, out / name)
    shutil.copytree(ASSETS / "vendor", out / "vendor", dirs_exist_ok=True)
    for name in ("demo.js", "preview.png"):
        shutil.copyfile(DEMO / name, out / name)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("out", type=Path, help="output directory")
    build(parser.parse_args().out)


if __name__ == "__main__":
    main()
