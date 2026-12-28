"""Unit tests for GET /api/skills, SKILL.md frontmatter parsing, key chords, and UI markup."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import threading
import urllib.request
from pathlib import Path
from urllib.parse import quote

import pytest

from hc_commander.config import CommanderConfig
from hc_commander.plugins.api import PluginRegistry
from hc_commander.store.repo import StateRepo
from hc_commander.web import skills as web_skills
from hc_commander.web.openapi import PUBLIC_API_ROUTES, build_openapi_spec
from hc_commander.web.server import create_server

_INDEX_HTML = Path(__file__).parents[2] / "src" / "hc_commander" / "web" / "assets" / "index.html"


def _write_skill(base_dir: Path, folder: str, content: str) -> Path:
    skill_dir = base_dir / folder
    skill_dir.mkdir(parents=True, exist_ok=True)
    md = skill_dir / "SKILL.md"
    md.write_text(content, encoding="utf-8")
    return md


def test_parse_skill_frontmatter_variants() -> None:
    # Unquoted, double-quoted, single-quoted, folded (>), literal (|), and nested metadata.
    doc_folded = """\
---
name: code-review
description: >-
  Review branch changes against
  repo standards and specs.
argument-hint: "[base-ref]"
metadata:
  name: nested-must-not-override
  author: someone
---
# Body
"""
    fm = web_skills.parse_skill_frontmatter(doc_folded)
    assert fm == {
        "name": "code-review",
        "description": "Review branch changes against repo standards and specs.",
        "argument_hint": "[base-ref]",
    }

    doc_quoted = """\
---
name: 'my-skill'
description: "Escaped \\"quotes\\" and\\nnewline"
argument_hint: '<target>'
---
Body text
"""
    fm2 = web_skills.parse_skill_frontmatter(doc_quoted)
    assert fm2 == {
        "name": "my-skill",
        "description": 'Escaped "quotes" and newline',
        "argument_hint": "<target>",
    }

    doc_literal = """\
---
name: literal-skill
description: |
  Line one.
  Line two.
---
"""
    fm3 = web_skills.parse_skill_frontmatter(doc_literal)
    assert fm3["name"] == "literal-skill"
    assert fm3["description"] == "Line one. Line two."

    # Missing or unclosed frontmatter returns empty dict safely.
    assert web_skills.parse_skill_frontmatter("# No frontmatter\n") == {}
    assert web_skills.parse_skill_frontmatter("---\nname: unclosed\n") == {}

    doc_manual = """\
---
name: manual-deploy
description: Deploy to prod.
disable-model-invocation: true
---
"""
    fm_manual = web_skills.parse_skill_frontmatter(doc_manual)
    assert fm_manual["name"] == "manual-deploy"
    assert fm_manual["disable_model_invocation"] == "true"


def test_discover_skills_exposes_disable_model_invocation(tmp_path: Path) -> None:
    web_skills.clear_skill_cache()
    fake_home = tmp_path / "home"
    _write_skill(
        fake_home / ".agents" / "skills",
        "manual-only",
        "---\nname: manual-only\ndescription: Manual skill\ndisable-model-invocation: true\n---\n",
    )
    _write_skill(
        fake_home / ".agents" / "skills",
        "auto-ok",
        "---\nname: auto-ok\ndescription: Normal skill\n---\n",
    )
    res = web_skills.discover_skills(home=fake_home)
    by_name = {item["name"]: item for item in res["skills"]}
    assert by_name["manual-only"]["disable_model_invocation"] is True
    assert by_name["auto-ok"]["disable_model_invocation"] is False


def test_discover_skills_precedence_dedup_symlinks_and_mtime_cache(tmp_path: Path) -> None:
    web_skills.clear_skill_cache()
    fake_home = tmp_path / "home"
    project = tmp_path / "project"

    # User .claude skill (lowest precedence)
    _write_skill(
        fake_home / ".claude" / "skills",
        "shared-skill",
        "---\nname: shared-skill\ndescription: User claude version\n---\n",
    )
    _write_skill(
        fake_home / ".claude" / "skills",
        "claude-only",
        "---\nname: claude-only\ndescription: Only in user claude\n---\n",
    )

    # User .agents skill (beats user .claude)
    _write_skill(
        fake_home / ".agents" / "skills",
        "shared-skill",
        "---\nname: shared-skill\ndescription: User agents version\n---\n",
    )
    _write_skill(
        fake_home / ".agents" / "skills",
        "fallback-name-dir",
        "---\ndescription: Uses directory name when name omitted\n---\n",
    )

    # Broken symlink must be skipped safely without crashing.
    (fake_home / ".agents" / "skills" / "broken-link").symlink_to(tmp_path / "does-not-exist")

    # Project-local .agents skill (highest precedence)
    proj_skill_md = _write_skill(
        project / ".agents" / "skills",
        "shared-skill",
        "---\nname: shared-skill\ndescription: Project override\nargument-hint: <file>\n---\n",
    )
    _write_skill(
        project / ".claude" / "skills",
        "proj-claude",
        "---\nname: proj-claude\ndescription: Project claude skill\n---\n",
    )

    # Discover without cwd -> only user skills.
    user_only = web_skills.discover_skills(home=fake_home)
    by_name_user = {s["name"]: s for s in user_only["skills"]}
    assert set(by_name_user) == {"shared-skill", "claude-only", "fallback-name-dir"}
    assert by_name_user["shared-skill"]["description"] == "User agents version"
    assert by_name_user["shared-skill"]["source"] == "user:.agents"
    assert by_name_user["claude-only"]["source"] == "user:.claude"

    # Discover with cwd -> project-local overrides user skill of the same name.
    with_proj = web_skills.discover_skills(cwd=project, home=fake_home)
    by_name_proj = {s["name"]: s for s in with_proj["skills"]}
    assert set(by_name_proj) == {
        "shared-skill",
        "claude-only",
        "fallback-name-dir",
        "proj-claude",
    }
    assert by_name_proj["shared-skill"]["description"] == "Project override"
    assert by_name_proj["shared-skill"]["argument_hint"] == "<file>"
    assert by_name_proj["shared-skill"]["source"] == "project:.agents"
    assert by_name_proj["proj-claude"]["source"] == "project:.claude"

    # Modify file with a new mtime -> cache invalidates and returns updated description.
    proj_skill_md.write_text(
        "---\nname: shared-skill\ndescription: Updated project override\n---\n",
        encoding="utf-8",
    )
    st = proj_skill_md.stat()
    os.utime(proj_skill_md, ns=(st.st_atime_ns, st.st_mtime_ns + 5_000_000))
    refreshed = web_skills.discover_skills(cwd=project, home=fake_home)
    refreshed_map = {s["name"]: s for s in refreshed["skills"]}
    assert refreshed_map["shared-skill"]["description"] == "Updated project override"


def test_web_skills_http_endpoint_and_key_chords_queue(tmp_path: Path, monkeypatch) -> None:
    web_skills.clear_skill_cache()
    state_dir = tmp_path / "state"
    tok_path = tmp_path / "web-token"
    fake_home = tmp_path / "home"
    proj_dir = tmp_path / "repo"

    _write_skill(
        fake_home / ".agents" / "skills",
        "alpha-skill",
        "---\nname: alpha-skill\ndescription: Global alpha skill\n---\n",
    )
    _write_skill(
        proj_dir / ".agents" / "skills",
        "local-skill",
        "---\nname: local-skill\ndescription: Repo local skill\nargument-hint: <arg>\n---\n",
    )
    monkeypatch.setattr(Path, "home", lambda: fake_home)
    monkeypatch.setattr(
        web_skills,
        "resolve_terminal_cwd",
        lambda tkey, **_kw: str(proj_dir) if tkey == "core1:t1" else None,
    )

    # OpenAPI covers GET /api/skills with cwd and terminal_key params.
    route_set = {(m, r) for m, r, _ in PUBLIC_API_ROUTES}
    assert ("GET", "/api/skills") in route_set
    spec = build_openapi_spec("0.1.0")
    skill_params = spec["paths"]["/api/skills"]["get"]["parameters"]
    assert {p["name"] for p in skill_params} == {"cwd", "terminal_key"}

    server = create_server(
        CommanderConfig(),
        PluginRegistry(),
        host="127.0.0.1",
        port=0,
        socket_path=str(tmp_path / "missing.sock"),
        state_dir=state_dir,
        token_path=tok_path,
    )
    port = server.server_address[1]
    token = tok_path.read_text(encoding="utf-8").strip()
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{port}"

        # Read-only GET /api/skills works without auth and resolves user skills.
        with urllib.request.urlopen(f"{base}/api/skills", timeout=5) as resp:
            assert resp.status == 200
            data = json.loads(resp.read().decode())
        assert [s["name"] for s in data["skills"]] == ["alpha-skill"]

        # GET /api/skills?cwd=... includes project-local skills.
        with urllib.request.urlopen(
            f"{base}/api/skills?cwd={quote(str(proj_dir), safe='')}", timeout=5
        ) as resp:
            data_cwd = json.loads(resp.read().decode())
        assert [s["name"] for s in data_cwd["skills"]] == ["alpha-skill", "local-skill"]

        # GET /api/skills?terminal_key=... resolves cwd via terminal lookup.
        with urllib.request.urlopen(
            f"{base}/api/skills?terminal_key={quote('core1:t1', safe='')}", timeout=5
        ) as resp:
            data_tkey = json.loads(resp.read().decode())
        assert [s["name"] for s in data_tkey["skills"]] == ["alpha-skill", "local-skill"]

        # Verify new agent CLI chords enqueue cleanly via POST /api/terminals/{key}/keys.
        chords = [
            "shift+tab",
            "alt+m",
            "alt+enter",
            "ctrl+c",
            "ctrl+d",
            "ctrl+o",
            "ctrl+r",
            "ctrl+l",
            "backspace",
            "ctrl+alt+x",
        ]
        encoded_key = quote("core1:t1", safe="")
        req = urllib.request.Request(
            f"{base}/api/terminals/{encoded_key}/keys",
            data=json.dumps({"keys": chords, "expected_group": "grp"}).encode(),
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {token}",
            },
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            res = json.loads(resp.read().decode())
            assert res["ok"] is True

        with StateRepo(state_dir / "state.db", readonly=True) as ro:
            cmds = {c.id: c for c in ro.list_commands(status=None)}
        assert json.loads(cmds[res["command_id"]].payload_json)["keys"] == chords
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_index_html_keyboard_and_skill_picker_markup() -> None:
    html = _INDEX_HTML.read_text(encoding="utf-8")
    assert "—" not in html
    for marker in (
        'id="key-mod-ctrl"',
        'id="key-mod-alt"',
        'data-send-key="shift+tab"',
        'data-send-key="alt+m"',
        'data-send-key="alt+enter"',
        'data-send-key="ctrl+d"',
        'data-send-key="ctrl+o"',
        'data-send-key="ctrl+r"',
        'data-send-key="ctrl+l"',
        'data-send-key="backspace"',
        'data-send-key="space"',
        'id="screen-keys-more-btn"',
        'id="screen-keys-more"',
        'id="screen-keys-seq-input"',
        'id="screen-keys-delay-input"',
        'id="screen-keys-seq-send"',
        'id="screen-chord-bar"',
        'id="screen-chord-input"',
        'id="screen-chord-chips"',
        'id="screen-skill-btn"',
        'id="screen-pty-capture-btn"',
        'id="skill-picker"',
        'id="skill-picker-search"',
        'id="skill-picker-list"',
        'id="skill-picker-args"',
        "attachCustomKeyEventHandler",
        "beforeunload",
        "navigator.keyboard.lock",
        "PTY_KEY_LOCK_CODES",
        "shouldGuardPtyUnload",
        "hcc-composer-history",
        "hcc-recent-skills",
        "/api/skills",
    ):
        assert marker in html, f"missing UI marker {marker}"


@pytest.mark.skipif(shutil.which("node") is None, reason="node binary not installed")
def test_frontend_key_sequence_and_skill_filter_helpers_via_node() -> None:
    html = _INDEX_HTML.read_text(encoding="utf-8")
    match = re.search(
        r"// HCC_KEY_HELPERS_START([\s\S]*?)// HCC_KEY_HELPERS_END",
        html,
    )
    assert match is not None, "missing HCC_KEY_HELPERS block in index.html"
    helpers_js = match.group(1)

    harness = (
        helpers_js
        + """
const assert = require("assert");

// Base and special keys
assert.strictEqual(ptyKeyBytes("enter"), "\\r");
assert.strictEqual(ptyKeyBytes("submit"), "\\r");
assert.strictEqual(ptyKeyBytes("esc"), "\\x1b");
assert.strictEqual(ptyKeyBytes("tab"), "\\t");
assert.strictEqual(ptyKeyBytes("shift+tab"), "\\x1b[Z");
assert.strictEqual(ptyKeyBytes("backspace"), "\\x7f");
assert.strictEqual(ptyKeyBytes("up"), "\\x1b[A");
assert.strictEqual(ptyKeyBytes("down"), "\\x1b[B");
assert.strictEqual(ptyKeyBytes("right"), "\\x1b[C");
assert.strictEqual(ptyKeyBytes("left"), "\\x1b[D");

// Alt chords
assert.strictEqual(ptyKeyBytes("alt+m"), "\\x1bm");
assert.strictEqual(ptyKeyBytes("alt+enter"), "\\x1b\\r");
assert.strictEqual(ptyKeyBytes("alt+backspace"), "\\x1b\\x7f");
assert.strictEqual(ptyKeyBytes("alt+b"), "\\x1bb");
assert.strictEqual(ptyKeyBytes("alt+f"), "\\x1bf");
assert.strictEqual(ptyKeyBytes("alt+1"), "\\x1b1");
assert.strictEqual(ptyKeyBytes("alt+left"), "\\x1b[1;3D");

// Ctrl chords
assert.strictEqual(ptyKeyBytes("ctrl+c"), "\\x03");
assert.strictEqual(ptyKeyBytes("ctrl+d"), "\\x04");
assert.strictEqual(ptyKeyBytes("ctrl+l"), "\\x0c");
assert.strictEqual(ptyKeyBytes("ctrl+o"), "\\x0f");
assert.strictEqual(ptyKeyBytes("ctrl+r"), "\\x12");
assert.strictEqual(ptyKeyBytes("ctrl+left"), "\\x1b[1;5D");
assert.strictEqual(ptyKeyBytes("ctrl+alt+x"), "\\x1b\\x18");

// Combining sticky modifiers
assert.strictEqual(combineKeyWithModifiers("m", { alt: true, ctrl: false }), "alt+m");
assert.strictEqual(combineKeyWithModifiers("enter", { alt: true, ctrl: false }), "alt+enter");
assert.strictEqual(combineKeyWithModifiers("r", { alt: false, ctrl: true }), "ctrl+r");
assert.strictEqual(combineKeyWithModifiers("x", { alt: true, ctrl: true }), "ctrl+alt+x");
assert.strictEqual(combineKeyWithModifiers("ctrl+c", { alt: false, ctrl: true }), "ctrl+c");

// Sticky modifier application to PTY onData fallback
assert.strictEqual(applyStickyModifiersToPtyData("m", { alt: true, ctrl: false }), "\\x1bm");
assert.strictEqual(applyStickyModifiersToPtyData("\\r", { alt: true, ctrl: false }), "\\x1b\\r");
assert.strictEqual(applyStickyModifiersToPtyData("r", { alt: false, ctrl: true }), "\\x12");
assert.strictEqual(
  applyStickyModifiersToPtyData("\\x1b[D", { alt: true, ctrl: false }),
  "\\x1b[1;3D"
);

// Physical Alt+m (including macOS Option dead-key output like 'µ') and Shift+Tab
const macAltM = encodeKeyEventToPty(
  {
    type: "keydown", key: "\\u00b5", code: "KeyM",
    altKey: true, ctrlKey: false, shiftKey: false, metaKey: false
  },
  { alt: false, ctrl: false }
);
assert.strictEqual(macAltM.bytes, "\\x1bm");
assert.strictEqual(macAltM.consumedSticky, false);

const altEnter = encodeKeyEventToPty(
  {
    type: "keydown", key: "Enter", code: "Enter",
    altKey: true, ctrlKey: false, shiftKey: false, metaKey: false
  },
  { alt: false, ctrl: false }
);
assert.strictEqual(altEnter.bytes, "\\x1b\\r");

const shiftTab = encodeKeyEventToPty(
  {
    type: "keydown", key: "Tab", code: "Tab",
    altKey: false, ctrlKey: false, shiftKey: true, metaKey: false
  },
  { alt: false, ctrl: false }
);
assert.strictEqual(shiftTab.bytes, "\\x1b[Z");

const stickyAltB = encodeKeyEventToPty(
  {
    type: "keydown", key: "b", code: "KeyB",
    altKey: false, ctrlKey: false, shiftKey: false, metaKey: false
  },
  { alt: true, ctrl: false }
);
assert.strictEqual(stickyAltB.bytes, "\\x1bb");
assert.strictEqual(stickyAltB.consumedSticky, true);

// AltGraph should never be hijacked
const altGr = encodeKeyEventToPty(
  {
    type: "keydown",
    key: "@",
    code: "KeyQ",
    altKey: true,
    ctrlKey: true,
    shiftKey: false,
    metaKey: false,
    getModifierState: function (m) { return m === "AltGraph"; }
  },
  { alt: false, ctrl: false }
);
assert.strictEqual(altGr, null);

// Ctrl+Backspace maps to Ctrl+W (\x17) for word deletion in normal browser windows
const ctrlBackspace = encodeKeyEventToPty(
  {
    type: "keydown",
    key: "Backspace",
    code: "Backspace",
    altKey: false,
    ctrlKey: true,
    shiftKey: false,
    metaKey: false
  },
  { alt: false, ctrl: false }
);
assert.strictEqual(ctrlBackspace.bytes, "\\x17");
assert.strictEqual(ctrlBackspace.consumedSticky, false);

const stickyCtrlBackspace = encodeKeyEventToPty(
  {
    type: "keydown",
    key: "Backspace",
    code: "Backspace",
    altKey: false,
    ctrlKey: false,
    shiftKey: false,
    metaKey: false
  },
  { alt: false, ctrl: true }
);
assert.strictEqual(stickyCtrlBackspace.bytes, "\\x17");
assert.strictEqual(stickyCtrlBackspace.consumedSticky, true);

// Alt+Backspace, Ctrl+Alt+Backspace, and Ctrl+Shift+Backspace retain existing behavior
const altBackspace = encodeKeyEventToPty(
  {
    type: "keydown",
    key: "Backspace",
    code: "Backspace",
    altKey: true,
    ctrlKey: false,
    shiftKey: false,
    metaKey: false
  },
  { alt: false, ctrl: false }
);
assert.strictEqual(altBackspace.bytes, "\\x1b\\x7f");

const ctrlAltBackspace = encodeKeyEventToPty(
  {
    type: "keydown",
    key: "Backspace",
    code: "Backspace",
    altKey: true,
    ctrlKey: true,
    shiftKey: false,
    metaKey: false
  },
  { alt: false, ctrl: false }
);
assert.strictEqual(ctrlAltBackspace.bytes, "\\x1b\\x08");

const ctrlShiftBackspace = encodeKeyEventToPty(
  {
    type: "keydown",
    key: "Backspace",
    code: "Backspace",
    altKey: false,
    ctrlKey: true,
    shiftKey: true,
    metaKey: false
  },
  { alt: false, ctrl: false }
);
assert.strictEqual(ctrlShiftBackspace, null);

// Keyboard-locked Ctrl+W / Ctrl+T / Ctrl+N (including Korean IME key values)
const ctrlW = encodeKeyEventToPty(
  {
    type: "keydown",
    key: "w",
    code: "KeyW",
    altKey: false,
    ctrlKey: true,
    shiftKey: false,
    metaKey: false
  },
  { alt: false, ctrl: false }
);
assert.strictEqual(ctrlW.bytes, "\\x17");

const koreanCtrlW = encodeKeyEventToPty(
  {
    type: "keydown",
    key: "\\u3148",
    code: "KeyW",
    altKey: false,
    ctrlKey: true,
    shiftKey: false,
    metaKey: false
  },
  { alt: false, ctrl: false }
);
assert.strictEqual(koreanCtrlW.bytes, "\\x17");

const ctrlT = encodeKeyEventToPty(
  {
    type: "keydown",
    key: "t",
    code: "KeyT",
    altKey: false,
    ctrlKey: true,
    shiftKey: false,
    metaKey: false
  },
  { alt: false, ctrl: false }
);
assert.strictEqual(ctrlT.bytes, "\\x14");

const ctrlN = encodeKeyEventToPty(
  {
    type: "keydown",
    key: "n",
    code: "KeyN",
    altKey: false,
    ctrlKey: true,
    shiftKey: false,
    metaKey: false
  },
  { alt: false, ctrl: false }
);
assert.strictEqual(ctrlN.bytes, "\\x0e");

// Live PTY beforeunload guard predicate
assert.strictEqual(
  shouldGuardPtyUnload({ screenMode: "pty", ptyInteractive: true, ptyReadyState: 1 }),
  true
);
assert.strictEqual(
  shouldGuardPtyUnload({ screenMode: "snapshot", ptyInteractive: true, ptyReadyState: 1 }),
  false
);
assert.strictEqual(
  shouldGuardPtyUnload({ screenMode: "pty", ptyInteractive: false, ptyReadyState: 1 }),
  false
);
assert.strictEqual(
  shouldGuardPtyUnload({ screenMode: "pty", ptyInteractive: true, ptyReadyState: 3 }),
  false
);
assert.strictEqual(
  shouldGuardPtyUnload({ screenMode: "pty", ptyInteractive: true, ptyReadyState: 0 }),
  false
);

// Skill filtering & recent skills ordering
const sampleSkills = [
  {
    name: "alpha-test", description: "Run alpha checks",
    argument_hint: "", source: "user:.agents"
  },
  {
    name: "code-review", description: "Review pull requests",
    argument_hint: "[ref]", source: "project:.agents"
  },
  {
    name: "deploy-helper", description: "Review release steps",
    argument_hint: "<env>", source: "user:.claude"
  }
];
const emptyQ = filterSkillsList(sampleSkills, "", ["deploy-helper"]);
const names = function (arr) { return arr.map(function (s) { return s.name; }); };
assert.deepStrictEqual(names(emptyQ.recent), ["deploy-helper"]);
assert.deepStrictEqual(names(emptyQ.others), ["alpha-test", "code-review"]);

const reviewQ = filterSkillsList(sampleSkills, "review", ["deploy-helper"]);
// code-review matches in name (rank 2), deploy-helper matches in description (rank 4)
assert.deepStrictEqual(names(reviewQ.flat), ["code-review", "deploy-helper"]);

// Custom key sequence parser
assert.deepStrictEqual(parseKeySequenceInput("  down   submit  tab "), {
  ok: true,
  keys: ["down", "enter", "tab"]
});
assert.strictEqual(parseKeySequenceInput("   ").ok, false);
assert.strictEqual(parseKeySequenceInput(Array(21).fill("enter").join(" ")).ok, false);
assert.strictEqual(parseKeySequenceInput("x".repeat(33)).ok, false);

console.log("OK");
"""
    )
    res = subprocess.run(["node", "-e", harness], capture_output=True, text=True, check=False)
    assert res.returncode == 0, f"node helper tests failed:\n{res.stderr}\n{res.stdout}"
    assert res.stdout.strip() == "OK"
