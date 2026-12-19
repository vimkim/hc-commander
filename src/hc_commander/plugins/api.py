"""Typed plugin API (version 1) for hc-commander."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Protocol

from hc_commander.domain.models import (
    CapacityResult,
    CloseAudit,
    GuardDecision,
    LaunchPlan,
    NotificationEvent,
    ProvisionResult,
    SignalBatch,
    Target,
    WatchIntent,
    WebEnrichment,
    WorkSpec,
)

__all__ = [
    "PLUGIN_API_VERSION",
    "LauncherPlugin",
    "SignalProvider",
    "PolicyGuard",
    "Watcher",
    "Provisioner",
    "CloseGate",
    "Notifier",
    "WebContributor",
    "CommanderPlugin",
    "PluginLoadDiagnostic",
    "PluginRegistry",
]

PLUGIN_API_VERSION = 1


class LauncherPlugin(Protocol):
    plugin_id: str
    launchers: tuple[str, ...]

    def check_capacity(self, name: str) -> CapacityResult: ...

    def resolve(
        self,
        name: str,
        *,
        model: str | None = None,
        effort: str | None = None,
    ) -> LaunchPlan: ...

    def pre_launch(self, cwd: str, env: dict[str, str]) -> None: ...


class SignalProvider(Protocol):
    plugin_id: str

    def collect(self, targets: Sequence[Target]) -> SignalBatch: ...


class PolicyGuard(Protocol):
    guard_id: str

    def prompt_fragments(self, target: Target, signals: Mapping[str, Any]) -> list[str]: ...

    def evaluate_action(
        self,
        target: Target,
        *,
        text: str,
        action: str,
        signals: Mapping[str, Any],
    ) -> GuardDecision: ...


class Watcher(Protocol):
    plugin_id: str
    interval_seconds: int

    def tick(self, context: Any) -> list[WatchIntent]: ...


class Provisioner(Protocol):
    name: str

    def prepare(self, spec: WorkSpec) -> ProvisionResult: ...


class CloseGate(Protocol):
    gate_id: str

    def audit_close(self, target: Target, signals: Mapping[str, Any]) -> CloseAudit: ...

    def post_close(self, target: Target) -> None: ...


class Notifier(Protocol):
    name: str

    def send(self, event: NotificationEvent) -> None: ...


class WebContributor(Protocol):
    plugin_id: str

    def enrich(self, snapshot: Mapping[str, Any]) -> WebEnrichment: ...


class CommanderPlugin(Protocol):
    id: str
    api_version: int

    def register(self, registry: PluginRegistry) -> None: ...


@dataclass(frozen=True)
class PluginLoadDiagnostic:
    """Diagnostic record emitted while discovering or registering plugins."""

    plugin_id: str
    status: str  # "loaded" | "skipped" | "error"
    source: str = ""
    error: str = ""
    hooks: tuple[str, ...] = ()


@dataclass
class PluginRegistry:
    """In-memory registry of all active hooks across loaded plugins."""

    launchers: dict[str, LauncherPlugin] = field(default_factory=dict)
    signals: list[SignalProvider] = field(default_factory=list)
    guards: list[PolicyGuard] = field(default_factory=list)
    watchers: list[Watcher] = field(default_factory=list)
    provisioners: dict[str, Provisioner] = field(default_factory=dict)
    close_gates: list[CloseGate] = field(default_factory=list)
    notifiers: dict[str, Notifier] = field(default_factory=dict)
    web_contributors: list[WebContributor] = field(default_factory=list)
    loaded_plugins: dict[str, dict[str, Any]] = field(default_factory=dict)
    diagnostics: list[PluginLoadDiagnostic] = field(default_factory=list)
    _active_hooks: list[str] | None = field(default=None, repr=False)

    def register_launcher(self, plugin: LauncherPlugin) -> None:
        for name in plugin.launchers:
            self.launchers[name] = plugin
        if self._active_hooks is not None:
            self._active_hooks.append(f"launcher:{','.join(plugin.launchers)}")

    def register_signal_provider(self, provider: SignalProvider) -> None:
        self.signals.append(provider)
        if self._active_hooks is not None:
            self._active_hooks.append(f"signal:{provider.plugin_id}")

    def register_policy_guard(self, guard: PolicyGuard) -> None:
        self.guards.append(guard)
        if self._active_hooks is not None:
            self._active_hooks.append(f"guard:{guard.guard_id}")

    def register_watcher(self, watcher: Watcher) -> None:
        self.watchers.append(watcher)
        if self._active_hooks is not None:
            self._active_hooks.append(f"watcher:{watcher.plugin_id}")

    def register_provisioner(self, provisioner: Provisioner) -> None:
        self.provisioners[provisioner.name] = provisioner
        if self._active_hooks is not None:
            self._active_hooks.append(f"provisioner:{provisioner.name}")

    def register_close_gate(self, gate: CloseGate) -> None:
        self.close_gates.append(gate)
        if self._active_hooks is not None:
            self._active_hooks.append(f"close_gate:{gate.gate_id}")

    def register_notifier(self, notifier: Notifier) -> None:
        self.notifiers[notifier.name] = notifier
        if self._active_hooks is not None:
            self._active_hooks.append(f"notifier:{notifier.name}")

    def register_web_contributor(self, contributor: WebContributor) -> None:
        self.web_contributors.append(contributor)
        if self._active_hooks is not None:
            self._active_hooks.append(f"web:{contributor.plugin_id}")
