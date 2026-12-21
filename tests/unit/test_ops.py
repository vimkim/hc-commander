"""Unit tests for spawn_target placement labels."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from hc_commander.config import CommanderConfig
from hc_commander.domain.models import AgentStatus, Target
from hc_commander.plugins.api import PluginRegistry
from hc_commander.runtime.ops import spawn_target
from hc_commander.store.repo import StateRepo


class _FakeSpawnClient:
    core_id = "core1"

    def __init__(self) -> None:
        self.last_labels: dict[str, str] = {}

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
