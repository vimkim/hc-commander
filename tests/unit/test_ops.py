"""Unit tests for spawn_target placement labels."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from hc_commander.config import CommanderConfig, CoreConfig, is_cwd_trusted, parse_config_text
from hc_commander.domain.models import AgentStatus, CapacityResult, LaunchPlan, Target
from hc_commander.plugins.api import PluginRegistry
from hc_commander.runtime.ops import spawn_target
from hc_commander.store.repo import StateRepo


class _FakeSpawnClient:
    core_id = "core1"

    def __init__(self) -> None:
        self.last_labels: dict[str, str] = {}
        self.last_argv: list[str] = []
        self.last_env: dict[str, str] = {}

    def list_terminals(self, *, all: bool = False, labels=None) -> list[Target]:
        return []

    def run_terminal(
        self,
        *,
        argv=None,
        cwd=None,
        name=None,
        labels=None,
        env=None,
        on=None,
        parent=None,
        no_parent=False,
        outlive_parent=False,
        keep=False,
        wait=False,
        **_: Any,
    ) -> Target:
        self.last_labels = dict(labels or {})
        self.last_argv = list(argv or [])
        self.last_env = dict(env or {})
        return Target(
            core_id=self.core_id,
            address="t1",
            name=name,
            state="live",
            cwd=str(cwd or ""),
            labels=self.last_labels,
            status=AgentStatus(state="idle"),
            reported=True,
        )


def test_spawn_target_sets_default_herdr_placement_labels(tmp_path: Path) -> None:
    cfg = CommanderConfig()
    reg = PluginRegistry()
    client = _FakeSpawnClient()
    with StateRepo(tmp_path / "state.db") as repo:
        res = spawn_target(
            client,
            repo,
            cfg,
            reg,
            group="demo-space",
            role="lead",
            cwd=str(tmp_path),
            launcher="shell",
        )
    assert res["reused"] is False
    assert client.last_labels["herdr.space"] == "demo-space"
    assert client.last_labels["herdr.tab"] == "lead"
    assert client.last_labels["hcc.group"] == "demo-space"
    assert client.last_labels["hcc.role"] == "lead"


def test_spawn_target_allows_overriding_herdr_placement_labels(tmp_path: Path) -> None:
    cfg = CommanderConfig()
    reg = PluginRegistry()
    client = _FakeSpawnClient()
    with StateRepo(tmp_path / "state.db") as repo:
        spawn_target(
            client,
            repo,
            cfg,
            reg,
            group="demo-space",
            role="lead",
            cwd=str(tmp_path),
            launcher="shell",
            labels={"herdr.space": "custom-space", "herdr.tab": "custom-tab"},
        )
    assert client.last_labels["herdr.space"] == "custom-space"
    assert client.last_labels["herdr.tab"] == "custom-tab"
    assert client.last_labels["hcc.group"] == "demo-space"
    assert client.last_labels["hcc.role"] == "lead"


def test_is_cwd_trusted_handles_exact_descendant_sibling_and_tilde(tmp_path: Path) -> None:
    root = tmp_path / "gh"
    child = root / "cb" / "wt1"
    sibling = tmp_path / "gh-other"
    child.mkdir(parents=True)
    sibling.mkdir(parents=True)

    assert is_cwd_trusted(str(root), []) is False
    assert is_cwd_trusted(str(root), ["", "   "]) is False
    assert is_cwd_trusted(str(root), [str(root)]) is True
    assert is_cwd_trusted(str(child), [str(root)]) is True
    assert is_cwd_trusted(str(sibling), [str(root)]) is False

    home_sub = Path("~/gh/repo").expanduser()
    assert is_cwd_trusted(str(home_sub), ["~/gh"]) is True


def test_parse_config_trusted_cwd_prefixes() -> None:
    cfg = parse_config_text(
        """
[core]
trusted_cwd_prefixes = ["/tmp/a", "/tmp/b"]
"""
    )
    assert cfg.core.trusted_cwd_prefixes == ("/tmp/a", "/tmp/b")


def test_spawn_target_trusted_cwd_injects_agy_settings_and_env(tmp_path: Path) -> None:
    work = tmp_path / "work" / "wt1"
    work.mkdir(parents=True)
    cfg = CommanderConfig(core=CoreConfig(trusted_cwd_prefixes=(str(tmp_path / "work"),)))
    reg = PluginRegistry()
    client = _FakeSpawnClient()
    with StateRepo(tmp_path / "state.db") as repo:
        spawn_target(
            client,
            repo,
            cfg,
            reg,
            group="grp-agy",
            cwd=str(work),
            launcher="agy",
        )
    assert client.last_env["HCC_TRUSTED_CWD"] == str(work.resolve())
    assert "--settings" in client.last_argv
    idx = client.last_argv.index("--settings")
    payload = json.loads(client.last_argv[idx + 1])
    assert payload == {"trustedWorkspaces": [str(work.resolve())]}


def test_spawn_target_shell_and_untrusted_cwd_skip_trust_env(tmp_path: Path) -> None:
    work = tmp_path / "work"
    outside = tmp_path / "outside"
    work.mkdir()
    outside.mkdir()
    cfg = CommanderConfig(core=CoreConfig(trusted_cwd_prefixes=(str(work),)))
    reg = PluginRegistry()
    client = _FakeSpawnClient()
    with StateRepo(tmp_path / "state.db") as repo:
        spawn_target(
            client,
            repo,
            cfg,
            reg,
            group="grp-shell",
            cwd=str(work),
            launcher="shell",
        )
        assert "HCC_TRUSTED_CWD" not in client.last_env
        assert "--settings" not in client.last_argv

        spawn_target(
            client,
            repo,
            cfg,
            reg,
            group="grp-outside",
            cwd=str(outside),
            launcher="agy",
        )
        assert "HCC_TRUSTED_CWD" not in client.last_env
        assert "--settings" not in client.last_argv


def test_spawn_target_passes_trusted_cwd_to_plugin_pre_launch(tmp_path: Path) -> None:
    class _FakeLauncherPlugin:
        plugin_id = "fake"
        launchers = ("custom-agent",)

        def __init__(self) -> None:
            self.seen: list[tuple[str, dict[str, str]]] = []

        def check_capacity(self, name: str) -> CapacityResult:
            return CapacityResult(available=True)

        def resolve(
            self, name: str, *, model: str | None = None, effort: str | None = None
        ) -> LaunchPlan:
            return LaunchPlan(argv=("custom-agent",))

        def pre_launch(self, cwd: str, env: dict[str, str]) -> None:
            self.seen.append((cwd, dict(env)))
            env["FROM_PLUGIN"] = env.get("HCC_TRUSTED_CWD", "")

    work = tmp_path / "work" / "repo"
    work.mkdir(parents=True)
    cfg = CommanderConfig(core=CoreConfig(trusted_cwd_prefixes=(str(tmp_path / "work"),)))
    reg = PluginRegistry()
    plugin = _FakeLauncherPlugin()
    reg.register_launcher(plugin)
    client = _FakeSpawnClient()
    with StateRepo(tmp_path / "state.db") as repo:
        spawn_target(
            client,
            repo,
            cfg,
            reg,
            group="grp-plugin",
            cwd=str(work),
            launcher="custom-agent",
        )
    assert len(plugin.seen) == 1
    assert plugin.seen[0][1]["HCC_TRUSTED_CWD"] == str(work.resolve())
    assert client.last_env["FROM_PLUGIN"] == str(work.resolve())
    assert "--settings" not in client.last_argv
