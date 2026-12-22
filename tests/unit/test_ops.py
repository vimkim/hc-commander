"""Unit tests for spawn_target placement labels."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from hc_commander.config import CommanderConfig, CoreConfig, is_cwd_trusted, parse_config_text
from hc_commander.domain.models import AgentStatus, CapacityResult, LaunchPlan, Target
from hc_commander.plugins.api import PluginRegistry
from hc_commander.runtime.ops import resolve_send_if_status, send_target, spawn_target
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


def test_send_target_clears_if_idle_only_when_reported_done(tmp_path: Path) -> None:
    class _FakeSendClient:
        core_id = "core1"

        def __init__(self, target: Target) -> None:
            self._target = target
            self.sent: list[tuple[str, str, str | None]] = []

        def list_terminals(self, *, all: bool = False, labels=None) -> list[Target]:
            return [self._target]

        def get_terminal(self, terminal: str) -> Target:
            return self._target

        def send_terminal(
            self,
            terminal: str,
            text: str,
            *,
            if_status: str | None = None,
            force: bool = False,
            wait: bool = False,
            timeout: int | None = None,
        ) -> dict[str, Any]:
            self.sent.append((terminal, text, if_status))
            return {"turn": 2, "started": True}

    def _make_target(status: str, *, reported: bool = True) -> Target:
        return Target(
            core_id="core1",
            address="t1",
            name="t1",
            state="live",
            cwd=str(tmp_path),
            labels={"hcc.managed": "1", "hcc.group": "grp"},
            status=AgentStatus(state=status),
            reported=reported,
        )

    assert resolve_send_if_status(_make_target("done", reported=True), "idle") is None
    assert resolve_send_if_status(_make_target("done", reported=False), "idle") == "idle"
    assert resolve_send_if_status(_make_target("idle", reported=True), "idle") == "idle"
    assert resolve_send_if_status(_make_target("working", reported=True), "idle") == "idle"
    assert resolve_send_if_status(_make_target("done", reported=True), "working") == "working"

    cfg = CommanderConfig()
    reg = PluginRegistry()
    with StateRepo(tmp_path / "state.db") as repo:
        c_done = _FakeSendClient(_make_target("done", reported=True))
        send_target(c_done, repo, cfg, reg, terminal="t1", text="hi", if_status="idle")
        assert c_done.sent == [("t1", "hi", None)]

        c_idle = _FakeSendClient(_make_target("idle", reported=True))
        send_target(c_idle, repo, cfg, reg, terminal="t1", text="hi", if_status="idle")
        assert c_idle.sent == [("t1", "hi", "idle")]

        c_work = _FakeSendClient(_make_target("working", reported=True))
        send_target(c_work, repo, cfg, reg, terminal="t1", text="hi", if_status="idle")
        assert c_work.sent == [("t1", "hi", "idle")]


def test_spawn_target_create_cwd_creates_directory_and_rejects_file(tmp_path: Path) -> None:
    import pytest

    from hc_commander.domain.models import CommanderError

    cfg = CommanderConfig()
    reg = PluginRegistry()
    client = _FakeSpawnClient()
    new_dir = tmp_path / "nested" / "workspace"
    file_path = tmp_path / "not-a-dir"
    file_path.write_text("x", encoding="utf-8")

    with StateRepo(tmp_path / "state.db") as repo:
        res = spawn_target(
            client,
            repo,
            cfg,
            reg,
            group="grp-new-dir",
            cwd=str(new_dir),
            create_cwd=True,
        )
        assert new_dir.is_dir()
        assert res["target"]["cwd"] == str(new_dir)
        audit = repo.list_audit(limit=5)
        detail = json.loads(audit[0]["detail_json"])
        assert detail["created_cwd"] is True

        with pytest.raises(CommanderError) as exc_info:
            spawn_target(
                client,
                repo,
                cfg,
                reg,
                group="grp-bad-dir",
                cwd=str(file_path),
                create_cwd=True,
            )
        assert exc_info.value.code == "INVALID_CWD"
