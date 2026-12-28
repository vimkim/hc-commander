"""Unit tests for spawn_target placement labels."""

from __future__ import annotations

import json
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from hc_commander.cli.cmd_ops import dispatch_ops
from hc_commander.cli.formatters import render_success
from hc_commander.cli.main import build_parser
from hc_commander.config import CommanderConfig, CoreConfig, is_cwd_trusted, parse_config_text
from hc_commander.domain.models import (
    AgentStatus,
    CapacityResult,
    CommanderError,
    GuardDecision,
    LaunchPlan,
    Target,
)
from hc_commander.plugins.api import PluginRegistry
from hc_commander.runtime import ops as ops_mod
from hc_commander.runtime.ops import (
    close_target,
    keys_target,
    resolve_send_if_status,
    send_target,
    spawn_target,
)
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


def test_spawn_target_trusted_cwd_configures_claude_and_codex(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    claude_cfg = tmp_path / "claude-cfg"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(claude_cfg))
    work = tmp_path / "work" / "repo"
    outside = tmp_path / "outside"
    work.mkdir(parents=True)
    outside.mkdir(parents=True)
    cfg = CommanderConfig(core=CoreConfig(trusted_cwd_prefixes=(str(tmp_path / "work"),)))
    reg = PluginRegistry()
    client = _FakeSpawnClient()

    with StateRepo(tmp_path / "state.db") as repo:
        spawn_target(
            client,
            repo,
            cfg,
            reg,
            group="grp-claude",
            cwd=str(work),
            launcher="claude",
        )
        state_file = claude_cfg / ".claude.json"
        assert state_file.exists()
        state_data = json.loads(state_file.read_text(encoding="utf-8"))
        assert state_data["projects"][str(work.resolve())]["hasTrustDialogAccepted"] is True

        spawn_target(
            client,
            repo,
            cfg,
            reg,
            group="grp-codex",
            cwd=str(work),
            launcher="codex",
        )
        assert "--no-daemon" in client.last_argv
        assert "-c" in client.last_argv
        expected_override = f'projects.{json.dumps(str(work.resolve()))}.trust_level="trusted"'
        assert expected_override in client.last_argv

        # Untrusted cwd must not write .claude.json or inject codex -c.
        spawn_target(
            client,
            repo,
            cfg,
            reg,
            group="grp-claude-out",
            cwd=str(outside),
            launcher="claude",
        )
        state_data_after = json.loads(state_file.read_text(encoding="utf-8"))
        assert str(outside.resolve()) not in state_data_after["projects"]

        spawn_target(
            client,
            repo,
            cfg,
            reg,
            group="grp-codex-out",
            cwd=str(outside),
            launcher="codex",
        )
        assert "-c" not in client.last_argv


def test_spawn_target_trusted_cwd_injects_codex_for_plugin_codex_argv(tmp_path: Path) -> None:
    class _CodexPlugin:
        plugin_id = "plug"
        launchers = ("codex-custom",)

        def check_capacity(self, name: str) -> CapacityResult:
            return CapacityResult(available=True)

        def resolve(
            self, name: str, *, model: str | None = None, effort: str | None = None
        ) -> LaunchPlan:
            return LaunchPlan(argv=("codex", "--no-daemon", "--profile", "local"))

        def pre_launch(self, cwd: str, env: dict[str, str]) -> None:
            return None

    work = tmp_path / "work" / "repo"
    work.mkdir(parents=True)
    cfg = CommanderConfig(core=CoreConfig(trusted_cwd_prefixes=(str(tmp_path / "work"),)))
    reg = PluginRegistry()
    reg.register_launcher(_CodexPlugin())
    client = _FakeSpawnClient()
    with StateRepo(tmp_path / "state.db") as repo:
        spawn_target(
            client,
            repo,
            cfg,
            reg,
            group="grp-plug-codex",
            cwd=str(work),
            launcher="codex-custom",
        )
    expected_override = f'projects.{json.dumps(str(work.resolve()))}.trust_level="trusted"'
    assert "--no-daemon" in client.last_argv
    assert "-c" in client.last_argv
    assert expected_override in client.last_argv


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


class _FakeBootingClient(_FakeSpawnClient):
    """Spawned agent that reports each status in turn, repeating the last one."""

    def __init__(self, *polled: str | None) -> None:
        super().__init__()
        self._polled = list(polled)
        self.calls: list[str] = []

    def _target(self, status: str | None) -> Target:
        exited = status == "exited"
        return Target(
            core_id=self.core_id,
            address="t1",
            name=None,
            state="finished" if exited else "live",
            cwd="",
            labels=self.last_labels,
            status=AgentStatus(state=status) if status and not exited else None,
        )

    def run_terminal(self, **kwargs: Any) -> Target:
        super().run_terminal(**kwargs)
        return self._target(None)

    def get_terminal(self, terminal: str) -> Target:
        status = self._polled.pop(0) if len(self._polled) > 1 else self._polled[0]
        self.calls.append(f"get:{status}")
        return self._target(status)

    def send_terminal(self, terminal: str, text: str, **_: Any) -> dict[str, Any]:
        self.calls.append(f"send:{text}")
        return {"turn": 0, "started": True}


@pytest.fixture()
def fake_clock(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """Replace the ops clock so readiness waits take no real time."""
    now = [0.0]

    def _sleep(seconds: float) -> None:
        now[0] += seconds

    monkeypatch.setattr(
        ops_mod, "time", SimpleNamespace(monotonic=lambda: now[0], time=time.time, sleep=_sleep)
    )
    return now


def _spawn_with_prompt(
    client: _FakeBootingClient, repo: StateRepo, cwd: Path, launcher: str = "claude"
) -> dict[str, Any]:
    return spawn_target(
        client,
        repo,
        CommanderConfig(),
        PluginRegistry(),
        group="grp",
        cwd=str(cwd),
        launcher=launcher,
        prompt="hello",
    )


@pytest.mark.parametrize("ready", ["idle", "done"])
def test_spawn_target_sends_prompt_only_after_agent_is_ready(
    tmp_path: Path, fake_clock: list[float], ready: str
) -> None:
    client = _FakeBootingClient(None, "working", ready)
    with StateRepo(tmp_path / "state.db") as repo:
        res = _spawn_with_prompt(client, repo, tmp_path)
    assert client.calls == ["get:None", "get:working", f"get:{ready}", "send:hello"]
    assert res["prompt_ready"] is True
    assert res["send_result"] == {"turn": 0, "started": True}


def test_spawn_target_waits_through_transient_blocked_status(
    tmp_path: Path, fake_clock: list[float]
) -> None:
    client = _FakeBootingClient(None, "blocked", "idle")
    with StateRepo(tmp_path / "state.db") as repo:
        res = _spawn_with_prompt(client, repo, tmp_path)
    assert client.calls == ["get:None", "get:blocked", "get:idle", "send:hello"]
    assert res["prompt_ready"] is True


def test_spawn_target_sends_prompt_once_after_bounded_timeout(
    tmp_path: Path, fake_clock: list[float]
) -> None:
    client = _FakeBootingClient(None)
    with StateRepo(tmp_path / "state.db") as repo:
        res = _spawn_with_prompt(client, repo, tmp_path)
    assert fake_clock[0] == pytest.approx(ops_mod.PROMPT_READY_TIMEOUT_SECONDS)
    assert [c for c in client.calls if c.startswith("send:")] == ["send:hello"]
    assert client.calls[-1] == "send:hello"
    assert res["prompt_ready"] is False


@pytest.mark.parametrize(
    ("status", "reported", "waits"),
    [("blocked", "blocked", True), ("error", "error", True), ("exited", "finished", False)],
)
def test_spawn_target_withholds_prompt_when_agent_cannot_accept_it(
    tmp_path: Path, fake_clock: list[float], status: str, reported: str, waits: bool
) -> None:
    client = _FakeBootingClient(None, status)
    with StateRepo(tmp_path / "state.db") as repo:
        with pytest.raises(CommanderError) as exc_info:
            _spawn_with_prompt(client, repo, tmp_path)
        audit = repo.list_audit(limit=1)[0]
    assert exc_info.value.code == "PROMPT_NOT_DELIVERED"
    assert exc_info.value.details["address"] == "t1"
    assert exc_info.value.details["status"] == reported
    assert (fake_clock[0] >= ops_mod.PROMPT_READY_TIMEOUT_SECONDS) is waits
    assert not any(c.startswith("send:") for c in client.calls)
    assert (audit["action"], audit["outcome"]) == ("send", "error")


def test_spawn_target_shell_prompt_skips_readiness_wait(
    tmp_path: Path, fake_clock: list[float]
) -> None:
    client = _FakeBootingClient(None)
    with StateRepo(tmp_path / "state.db") as repo:
        res = _spawn_with_prompt(client, repo, tmp_path, launcher="shell")
    assert client.calls == ["send:hello"]
    assert res["prompt_ready"] is None


def test_close_target_auto_dismisses_open_decisions(tmp_path: Path) -> None:
    target = Target(
        core_id="core1",
        address="t65",
        name="t65",
        state="live",
        cwd=str(tmp_path),
        labels={"hcc.managed": "1", "hcc.group": "grp", "hcc.role": "worker"},
        status=AgentStatus(state="blocked"),
        reported=True,
    )

    class _FakeCloseClient:
        core_id = "core1"

        def __init__(self, term: Target) -> None:
            self._term = term
            self.killed: list[str] = []
            self.removed: list[str] = []

        def get_terminal(self, terminal: str) -> Target:
            return self._term

        def kill_terminal(self, terminal: str) -> Target:
            self.killed.append(terminal)
            self._term = Target(
                core_id=self._term.core_id,
                address=self._term.address,
                name=self._term.name,
                state="finished",
                cwd=self._term.cwd,
                labels=self._term.labels,
            )
            return self._term

        def rm_terminal(self, terminal: str) -> dict[str, Any]:
            self.removed.append(terminal)
            return {"ok": True}

    client = _FakeCloseClient(target)
    reg = PluginRegistry()
    with StateRepo(tmp_path / "state.db") as repo:
        d_closed = repo.upsert_decision(
            dedupe_key="dec-closed",
            terminal_key="core1:t65",
            group_key="grp",
            summary="Trust prompt",
        )
        d_other = repo.upsert_decision(
            dedupe_key="dec-other",
            terminal_key="core1:t99",
            group_key="grp",
            summary="Other terminal decision",
        )
        close_target(client, repo, reg, terminal="t65", actor="user")
        assert client.killed == ["t65"]
        assert client.removed == ["t65"]

        open_decs = repo.list_decisions(status="open")
        assert [d.id for d in open_decs] == [d_other.id]

        all_decs = {d.id: d for d in repo.list_decisions(status=None)}
        assert all_decs[d_closed.id].status == "dismissed"
        assert all_decs[d_closed.id].resolution_note == "auto-dismissed: terminal closed"
        dismiss_audits = [
            a for a in repo.list_audit(limit=10) if a["action"] == "decision_auto_dismiss"
        ]
        assert len(dismiss_audits) == 1
        assert dismiss_audits[0]["detail"]["decision_id"] == d_closed.id


def test_send_target_guard_escalation_metadata_and_deny_safety(tmp_path: Path) -> None:
    target = Target(
        core_id="core1",
        address="t10",
        name="worker-10",
        state="live",
        cwd=str(tmp_path),
        labels={"hcc.managed": "1", "hcc.group": "grp", "hcc.role": "worker"},
        status=AgentStatus(state="done"),
        reported=True,
        turn=4,
    )

    class _FakeSendClient:
        core_id = "core1"

        def get_terminal(self, terminal: str) -> Target:
            return target

        def send_terminal(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
            raise AssertionError("blocked send must not reach herdr-core")

    class _VerdictGuard:
        def __init__(self, verdict: str, rule_id: str, reason: str) -> None:
            self.guard_id = rule_id
            self._verdict = verdict
            self._reason = reason

        def evaluate_action(self, t: Target, *, text: str, action: str, signals) -> GuardDecision:
            return GuardDecision(self._verdict, self.guard_id, self._reason)  # type: ignore[arg-type]

    # Escalate preserves guarded text as reply_prompt and populates non-blank recommendation.
    reg_esc = PluginRegistry()
    reg_esc.register_policy_guard(
        _VerdictGuard("escalate", "policy:confirm_merge", "Merge requires explicit confirmation.")
    )
    with StateRepo(tmp_path / "esc.db") as repo:
        with pytest.raises(CommanderError) as exc_esc:
            send_target(
                _FakeSendClient(),
                repo,
                CommanderConfig(),
                reg_esc,
                terminal="t10",
                text="  /merge 123  ",
                actor="user",
            )
        assert exc_esc.value.code == "POLICY_BLOCKED"
        decs = repo.list_decisions(status="open")
        assert len(decs) == 1
        assert decs[0].dedupe_key == "guard:policy:confirm_merge:core1:t10"
        assert decs[0].summary == "Merge requires explicit confirmation."
        assert "policy:confirm_merge" in decs[0].recommendation
        assert "Merge requires explicit confirmation" in decs[0].recommendation
        assert decs[0].reply_prompt == "/merge 123"
        assert json.loads(decs[0].detail_json)["verdict"] == "escalate"

    # Deny raises POLICY_BLOCKED and never creates a decision with a 1-click reply_prompt.
    reg_deny = PluginRegistry()
    reg_deny.register_policy_guard(
        _VerdictGuard("deny", "policy:forbid_rm", "Destructive delete is forbidden.")
    )
    with StateRepo(tmp_path / "deny.db") as repo:
        with pytest.raises(CommanderError) as exc_deny:
            send_target(
                _FakeSendClient(),
                repo,
                CommanderConfig(),
                reg_deny,
                terminal="t10",
                text="rm -rf /",
                actor="user",
            )
        assert exc_deny.value.code == "POLICY_BLOCKED"
        assert repo.list_decisions(status="open") == []


def test_spawn_target_guards_prompt_before_spawning_terminal(tmp_path: Path) -> None:
    class _BlockSpawnGuard:
        guard_id = "test:block_spawn"

        def __init__(self) -> None:
            self.actions: list[str] = []

        def evaluate_action(self, t: Target, *, text: str, action: str, signals) -> GuardDecision:
            self.actions.append(action)
            return GuardDecision("escalate", self.guard_id, "blocked before spawn")

    class _NoSpawnClient(_FakeSpawnClient):
        def run_terminal(self, **kwargs: Any) -> Target:
            raise AssertionError("run_terminal must not be called when spawn_prompt is blocked")

    guard = _BlockSpawnGuard()
    reg = PluginRegistry()
    reg.register_policy_guard(guard)

    with StateRepo(tmp_path / "state.db") as repo:
        with pytest.raises(CommanderError) as exc:
            spawn_target(
                _NoSpawnClient(),
                repo,
                CommanderConfig(),
                reg,
                group="grp-blocked",
                cwd=str(tmp_path),
                launcher="shell",
                prompt="dangerous command",
                actor="user",
            )
        assert exc.value.code == "POLICY_BLOCKED"
        assert guard.actions == ["spawn_prompt"]
        audits = repo.list_audit(limit=10)
        assert audits[0]["action"] == "spawn_prompt"
        assert audits[0]["outcome"] == "escalate"


def test_send_target_via_daemon_marks_cli_source_and_not_operator_direct(tmp_path: Path) -> None:
    target = Target(
        core_id="core1",
        address="t11",
        name="t11",
        state="live",
        cwd=str(tmp_path),
        labels={"hcc.managed": "1", "hcc.group": "grp-cli"},
        reported=True,
    )

    class _FakeSendClient:
        core_id = "core1"

        def get_terminal(self, terminal: str) -> Target:
            return target

    with StateRepo(tmp_path / "state.db") as repo:
        res = send_target(
            _FakeSendClient(),
            repo,
            CommanderConfig(),
            PluginRegistry(),
            terminal="t11",
            text="check status",
            via_daemon=True,
            actor="web",
        )
        assert res["queued"] is True
        cmds = repo.list_commands(status="pending")
        assert len(cmds) == 1
        payload = json.loads(cmds[0].payload_json)
        assert payload["source"] == "cli"
        assert payload["operator_direct"] is False


def test_send_target_blocked_question_and_permission_fail_closed(tmp_path: Path) -> None:
    menu_screen = """
────────────────────────────────────────
  Ask · Merge?
  ❯ 1. Answer later
    2. Merge now
    3. Type something else
  ↑/↓ to navigate · enter to select · esc to cancel
"""
    t_question = Target(
        core_id="core1",
        address="t8t",
        name="t8t",
        state="live",
        cwd=str(tmp_path),
        labels={"hcc.managed": "1", "hcc.group": "grp", "hcc.launcher": "claude"},
        status=AgentStatus(state="blocked", kind="question", app="claude-code"),
        reported=True,
    )
    t_perm = Target(
        core_id="core1",
        address="t99",
        name="t99",
        state="live",
        cwd=str(tmp_path),
        labels={"hcc.managed": "1", "hcc.group": "grp", "hcc.launcher": "claude"},
        status=AgentStatus(state="blocked", kind="permission", app="claude-code"),
        reported=True,
    )

    class _FakeBlockedClient:
        core_id = "core1"

        def __init__(self, target: Target, screen: str = "") -> None:
            self._target = target
            self._screen = screen
            self.sent: list[tuple[str, str, bool]] = []
            self.keys_sent: list[tuple[str, list[str]]] = []

        def get_terminal(self, terminal: str) -> Target:
            return self._target

        def read_terminal(self, terminal: str, *, lines: int = 0) -> dict[str, Any]:
            return {"text": self._screen}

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
            self.sent.append((terminal, text, force))
            return {"turn": 3, "started": True}

        def keys_terminal(self, terminal: str, keys: list[str]) -> dict[str, Any]:
            self.keys_sent.append((terminal, list(keys)))
            return {"turn": 3}

    class _DenyOneGuard:
        guard_id = "test:deny_one"

        def evaluate_action(self, t: Target, *, text: str, action: str, signals) -> GuardDecision:
            if text.strip() == "1":
                return GuardDecision("deny", self.guard_id, "option 1 blocked by test guard")
            return GuardDecision("allow", self.guard_id, "")

    with StateRepo(tmp_path / "state.db") as repo:
        q_client = _FakeBlockedClient(t_question, menu_screen)
        res = send_target(
            q_client,
            repo,
            CommanderConfig(),
            PluginRegistry(),
            terminal="t8t",
            text="2",
            actor="user",
        )
        assert res["dispatch_mode"] == "keys"
        assert q_client.keys_sent == [("t8t", ["down", "enter"])]
        assert q_client.sent == []

        # PolicyGuard still runs fail-closed before blocked dispatch.
        guard_reg = PluginRegistry()
        guard_reg.register_policy_guard(_DenyOneGuard())
        with pytest.raises(CommanderError) as exc_guard:
            send_target(
                q_client,
                repo,
                CommanderConfig(),
                guard_reg,
                terminal="t8t",
                text="1",
                actor="user",
            )
        assert exc_guard.value.code == "POLICY_BLOCKED"

        # Non-question blocked dialog fails closed without force=True.
        p_client = _FakeBlockedClient(t_perm)
        with pytest.raises(CommanderError) as exc_perm:
            send_target(
                p_client,
                repo,
                CommanderConfig(),
                PluginRegistry(),
                terminal="t99",
                text="1",
                actor="user",
            )
        assert exc_perm.value.code == "HC_BLOCKED"
        assert p_client.sent == [] and p_client.keys_sent == []


def test_keys_target_blocked_pacing_guard_and_daemon_queue(
    tmp_path: Path, fake_clock: list[float]
) -> None:
    blocked_target = Target(
        core_id="core1",
        address="t12",
        name="t12",
        state="live",
        cwd=str(tmp_path),
        labels={"hcc.managed": "1", "hcc.group": "grp-keys"},
        status=AgentStatus(state="blocked", kind="question"),
        reported=True,
        turn=2,
    )
    finished_target = Target(
        core_id="core1",
        address="t13",
        name="t13",
        state="finished",
        cwd=str(tmp_path),
        labels={"hcc.managed": "1", "hcc.group": "grp-keys"},
    )

    class _FakeKeysClient:
        core_id = "core1"

        def __init__(self, target: Target) -> None:
            self._target = target
            self.calls: list[tuple[str, list[str]]] = []

        def get_terminal(self, terminal: str) -> Target:
            return self._target

        def keys_terminal(self, terminal: str, keys) -> dict[str, Any]:
            self.calls.append((terminal, list(keys)))
            return {"turn": self._target.turn, "status": self._target.effective_status}

    with StateRepo(tmp_path / "state.db") as repo:
        # 1. Default works on blocked terminals and maps submit -> enter in one RPC when delay=0.
        client = _FakeKeysClient(blocked_target)
        res = keys_target(
            client,
            repo,
            CommanderConfig(),
            PluginRegistry(),
            terminal="t12",
            keys=["down", "submit"],
            actor="agent1",
        )
        assert res["queued"] is False
        assert res["keys"] == ["down", "enter"]
        assert client.calls == [("t12", ["down", "enter"])]
        assert fake_clock[0] == 0.0

        # 2. --delay-ms paces each key individually.
        client_paced = _FakeKeysClient(blocked_target)
        res_paced = keys_target(
            client_paced,
            repo,
            CommanderConfig(),
            PluginRegistry(),
            terminal="t12",
            keys=["enter", "tab", "submit"],
            if_status="blocked",
            delay_ms=100,
        )
        assert res_paced["delay_ms"] == 100
        assert client_paced.calls == [("t12", ["enter"]), ("t12", ["tab"]), ("t12", ["enter"])]
        assert fake_clock[0] == pytest.approx(0.2)

        # 3. --if mismatch and finished terminals fail before reaching hc.
        with pytest.raises(CommanderError) as exc_mismatch:
            keys_target(
                client,
                repo,
                CommanderConfig(),
                PluginRegistry(),
                terminal="t12",
                keys=["enter"],
                if_status="idle",
            )
        assert exc_mismatch.value.code == "STATUS_MISMATCH"

        with pytest.raises(CommanderError) as exc_finished:
            keys_target(
                _FakeKeysClient(finished_target),
                repo,
                CommanderConfig(),
                PluginRegistry(),
                terminal="t13",
                keys=["enter"],
            )
        assert exc_finished.value.code == "HC_FINISHED"

        # 4. PolicyGuard deny / escalate / defer block even with force=True.
        class _KeysGuard:
            def __init__(self, verdict: str) -> None:
                self.guard_id = f"test:{verdict}"
                self._verdict = verdict
                self.seen: list[dict[str, Any]] = []

            def evaluate_action(self, t, *, text: str, action: str, signals) -> GuardDecision:
                self.seen.append({"text": text, "action": action, "signals": dict(signals)})
                return GuardDecision(self._verdict, self.guard_id, f"blocked {self._verdict}")  # type: ignore[arg-type]

        for verdict in ("deny", "defer", "escalate"):
            g = _KeysGuard(verdict)
            reg_g = PluginRegistry()
            reg_g.register_policy_guard(g)
            c_no_send = _FakeKeysClient(blocked_target)
            with pytest.raises(CommanderError) as exc_pol:
                keys_target(
                    c_no_send,
                    repo,
                    CommanderConfig(),
                    reg_g,
                    terminal="t12",
                    keys=["ctrl+c"],
                    force=True,
                    actor="agent1",
                )
            assert exc_pol.value.code == "POLICY_BLOCKED"
            assert c_no_send.calls == []
            assert g.seen[0]["action"] == "keys"
            assert g.seen[0]["text"] == "[keys] ctrl+c"
            assert g.seen[0]["signals"]["force"] is True
            assert g.seen[0]["signals"]["keys"] == ["ctrl+c"]
        assert len(repo.list_decisions(status="open")) == 1

        # 5. --via-daemon queues operator_commands with source="cli" and operator_direct=False.
        queued = keys_target(
            client,
            repo,
            CommanderConfig(),
            PluginRegistry(),
            terminal="t12",
            keys=["tab", "submit"],
            if_status="blocked",
            force=True,
            delay_ms=50,
            via_daemon=True,
            actor="orch",
        )
        assert queued["queued"] is True
        cmds = repo.list_commands(status="pending")
        assert len(cmds) == 1
        assert cmds[0].action == "keys"
        assert cmds[0].expected_group == "grp-keys"
        q_payload = json.loads(cmds[0].payload_json)
        assert q_payload == {
            "address": "t12",
            "keys": ["tab", "enter"],
            "if_status": "blocked",
            "force": True,
            "delay_ms": 50,
            "source": "cli",
            "operator_direct": False,
        }


def test_cli_keys_parser_dispatch_and_formatters(tmp_path: Path) -> None:
    parser = build_parser()
    args = parser.parse_args(
        [
            "keys",
            "t12",
            "down",
            "submit",
            "--if",
            "blocked",
            "--force",
            "--delay-ms",
            "75",
            "--via-daemon",
            "--actor",
            "coord",
            "--json",
        ]
    )
    assert args.command == "keys"
    assert args.terminal == "t12"
    assert args.keys == ["down", "submit"]
    assert args.if_status == "blocked"
    assert args.force is True
    assert args.delay_ms == 75
    assert args.via_daemon is True
    assert args.actor == "coord"
    assert args.as_json is True

    target = Target(
        core_id="core1",
        address="t12",
        name="t12",
        state="live",
        cwd=str(tmp_path),
        labels={"hcc.managed": "1", "hcc.group": "grp"},
        status=AgentStatus(state="blocked"),
        reported=True,
        turn=3,
    )

    class _CliClient:
        core_id = "core1"

        def get_terminal(self, terminal: str) -> Target:
            return target

        def keys_terminal(self, terminal: str, keys) -> dict[str, Any]:
            return {"turn": 3, "status": "blocked"}

    with StateRepo(tmp_path / "state.db") as repo:
        cmd_name, queued_data = dispatch_ops(
            args,
            client=_CliClient(),
            repo=repo,
            config=CommanderConfig(),
            registry=PluginRegistry(),
        )
        assert cmd_name == "keys"
        assert queued_data["queued"] is True
        assert "queued keys command #" in render_success("keys", queued_data, mode="human")
        assert render_success("keys", queued_data, mode="plain").startswith("queued\t")
        parsed_json = json.loads(render_success("keys", queued_data, mode="json"))
        assert parsed_json["ok"] is True

        direct_args = parser.parse_args(["keys", "t12", "enter"])
        cmd_name2, direct_data = dispatch_ops(
            direct_args,
            client=_CliClient(),
            repo=repo,
            config=CommanderConfig(),
            registry=PluginRegistry(),
        )
        assert cmd_name2 == "keys"
        assert direct_data["queued"] is False
        assert (
            render_success("keys", direct_data, mode="human")
            == "sent keys to t12: enter (turn=3, status=blocked)"
        )
        assert render_success("keys", direct_data, mode="plain") == "sent\tt12\tenter\tblocked"
