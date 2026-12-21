"""Unit tests for plugin loading, API version checks, and built-in codex invariant."""

from __future__ import annotations

from pathlib import Path

from hc_commander.config import parse_config_text
from hc_commander.plugins.api import PluginRegistry
from hc_commander.plugins.builtins import resolve_interactive_launcher
from hc_commander.plugins.loader import load_plugins


def test_codex_builtin_always_includes_no_daemon() -> None:
    plan = resolve_interactive_launcher("codex", PluginRegistry(), model="o4-mini")
    assert "--no-daemon" in plan.argv
    assert "--model" in plan.argv


def test_load_path_plugin_and_reject_bad_version(tmp_path: Path) -> None:
    plugin_file = tmp_path / "sample_plugins.py"
    plugin_file.write_text(
        """
from hc_commander.domain.models import GuardDecision

class _Guard:
    guard_id = "sample:no_rm"
    def prompt_fragments(self, target, signals):
        return ["No rm -rf /"]
    def evaluate_action(self, target, *, text, action, signals):
        if "rm -rf /" in text:
            return GuardDecision("deny", self.guard_id, "blocked")
        return GuardDecision("allow", self.guard_id, "")

class GoodPlugin:
    id = "sample"
    api_version = 1
    def register(self, registry):
        registry.register_policy_guard(_Guard())

class BadVersionPlugin:
    id = "bad"
    api_version = 99
    def register(self, registry):
        pass

def make_good():
    return GoodPlugin()

def make_bad():
    return BadVersionPlugin()
""",
        encoding="utf-8",
    )

    cfg = parse_config_text(
        f"""
[plugins]
paths = [
    "{tmp_path}:sample_plugins:make_good",
    "{tmp_path}:sample_plugins:make_bad",
]

[policy]
forbid_send_patterns = ["drop table"]
"""
    )
    registry = load_plugins(cfg)
    assert "sample" in registry.loaded_plugins
    assert "bad" not in registry.loaded_plugins
    assert any(d.plugin_id == "bad" and d.status == "error" for d in registry.diagnostics)
    guard_ids = {g.guard_id for g in registry.guards}
    assert "sample:no_rm" in guard_ids
    assert "core:regex_forbid" in guard_ids


def test_duplicate_plugin_id_skips_second_registration(tmp_path: Path) -> None:
    plugin_file = tmp_path / "dup_plugin.py"
    plugin_file.write_text(
        """
class DupPlugin:
    id = "dup"
    api_version = 1
    calls = 0
    def register(self, registry):
        DupPlugin.calls += 1

_INSTANCE = DupPlugin()

def get_plugin():
    return _INSTANCE
""",
        encoding="utf-8",
    )
    cfg = parse_config_text(
        f"""
[plugins]
paths = [
    "{tmp_path}:dup_plugin:get_plugin",
    "{tmp_path}:dup_plugin:get_plugin",
]
"""
    )
    registry = load_plugins(cfg)
    assert "dup" in registry.loaded_plugins
    loaded = [d for d in registry.diagnostics if d.plugin_id == "dup" and d.status == "loaded"]
    skipped = [d for d in registry.diagnostics if d.plugin_id == "dup" and d.status == "skipped"]
    assert len(loaded) == 1
    assert len(skipped) == 1
    assert skipped[0].error == "already loaded"


def test_register_web_view_provider_and_action_handler() -> None:
    from hc_commander.domain.models import PluginActionResult, WebViewData, WebViewSpec

    class _ViewProvider:
        plugin_id = "demo"

        def views(self):
            return (WebViewSpec("board", "demo", "Board", "kanban", order=10),)

        def render_view(self, view_id, context, params):
            return WebViewData(view_id=view_id, kind="kanban", title="Board", data={"columns": []})

    class _ActionHandler:
        plugin_id = "demo"
        action_ids = ("sync",)

        def execute(self, action_id, payload, context):
            return PluginActionResult(ok=True, message="synced", data={"action": action_id})

    reg = PluginRegistry()
    reg.register_web_view_provider(_ViewProvider())
    reg.register_action_handler(_ActionHandler())
    assert len(reg.web_view_providers) == 1
    assert ("demo", "sync") in reg.action_handlers
