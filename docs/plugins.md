<p><strong>English</strong> · <a href="./plugins.ko.md">한국어</a> · <a href="../README.md">Back to README</a></p>

# Plugin API v1

`hc-commander` keeps its core domain-agnostic. Workflow-specific launchers, external status lookups, prompt policy rules, background watchers, workspace provisioners, close checks, notifications, and web badges belong in plugins implementing `PLUGIN_API_VERSION = 1`.

## Discovery and loading

Plugins are discovered from two sources in order:

1. **Python entry points** under the `hc_commander.plugins` group (sorted by entry-point name).
2. **Local path specs** configured under `[plugins].paths` in `config.toml`:

   ```toml
   [plugins]
   paths = ["/path/to/plugin_dir:my_plugin:create_plugin"]
   ```

   Format is `<directory>:<module>[:<factory>]`. When `<factory>` is omitted, `load_plugins` looks for `create_plugin`.

Filtering and diagnostics:

- `plugins.disabled` blocks listed plugin IDs.
- When `plugins.enabled` is non-empty, only listed plugin IDs load.
- Duplicate plugin IDs are skipped cleanly rather than loaded twice.
- Inspect status anytime with `hcc plugin list`, `hcc plugin doctor`, and `hcc plugin signals`.

## Safety model: fail-closed vs fail-open

| Hook | Behavior on exception | Purpose |
| --- | --- | --- |
| `PolicyGuard` | **Fail-closed** (`escalate`) | Inspect outgoing prompts and queue sends |
| `CloseGate` | **Fail-closed** (`HOLD`) | Block `hcc close` unless overridden with `--force` |
| `Provisioner` | **Fail-closed** (raises error) | Prepare cwd, labels, template, and env before `spawn` |
| `LauncherPlugin` | **Fail-closed** (raises error) | Check capacity and resolve interactive `argv`/`env` |
| `SignalProvider` | **Fail-open** (adds warning) | Attach read-only facts, badges, links, and banners |
| `WebContributor` | **Fail-open** (adds warning) | Enrich `hcc-web` snapshots with extra badges/banners |
| `Notifier` | **Fail-open** (adds warning) | Deliver escalation and breaker `NotificationEvent`s |
| `Watcher` | **Isolated** (audits error, moves on) | Emit periodic `WatchIntent` actions inside the daemon |

## The eight protocols

Every plugin implements `CommanderPlugin`:

```python
class CommanderPlugin(Protocol):
    id: str
    api_version: int  # must equal 1

    def register(self, registry: PluginRegistry) -> None: ...
```

Inside `register(registry)`, call any subset of these eight registration methods from `hc_commander.plugins.api`:

1. **`registry.register_launcher(plugin)`** (`LauncherPlugin`)
   - Attributes: `plugin_id: str`, `launchers: tuple[str, ...]`
   - Methods: `check_capacity(name) -> CapacityResult`, `resolve(name, *, model=None, effort=None) -> LaunchPlan`, `pre_launch(cwd, env) -> None`
2. **`registry.register_signal_provider(provider)`** (`SignalProvider`)
   - Attribute: `plugin_id: str`
   - Method: `collect(targets: Sequence[Target]) -> SignalBatch`
3. **`registry.register_policy_guard(guard)`** (`PolicyGuard`)
   - Attribute: `guard_id: str`
   - Methods: `prompt_fragments(target, signals) -> list[str]`, `evaluate_action(target, *, text, action, signals) -> GuardDecision`
   - For queued commands, `signals` also carries provenance keys: `actor`, `source` (`"web"` or `"cli"`), `auth_method` (`"tailscale"`, `"cookie"`, or `"bearer"`), `operator_direct` (`True` only for authenticated web send/put/decision commands), `operator_confirmed` (`True` after two-step web modal confirmation), `override_mutex`, `command_action`, `command_id`, and `decision_id`. Initial prompts on `hcc spawn --prompt` are evaluated before terminal creation with `action="spawn_prompt"`.
   - Precedence across all guards: `deny > escalate > rewrite > allow`. A `rewrite` passes the rewritten text to subsequent guards.
4. **`registry.register_watcher(watcher)`** (`Watcher`)
   - Attributes: `plugin_id: str`, `interval_seconds: int`
   - Method: `tick(context: WatcherContext) -> list[WatchIntent]` (`kind` in `"spawn" | "send" | "notify" | "decision"`)
5. **`registry.register_provisioner(provisioner)`** (`Provisioner`)
   - Attribute: `name: str` (selected via `hcc spawn --provisioner <name>`)
   - Method: `prepare(spec: WorkSpec) -> ProvisionResult`
6. **`registry.register_close_gate(gate)`** (`CloseGate`)
   - Attribute: `gate_id: str`
   - Methods: `audit_close(target, signals) -> CloseAudit` (`HOLD > RECORD > ALLOW`), `post_close(target) -> None`
7. **`registry.register_notifier(notifier)`** (`Notifier`)
   - Attribute: `name: str`
   - Method: `send(event: NotificationEvent) -> None`
8. **`registry.register_web_contributor(contributor)`** (`WebContributor`)
   - Attribute: `plugin_id: str`
   - Method: `enrich(snapshot: Mapping[str, Any]) -> WebEnrichment`

## Minimal working example

Save this module as `/path/to/my_plugins/git_guard_plugin.py`:

```python
from collections.abc import Mapping, Sequence
from typing import Any

from hc_commander.domain.models import (
    CloseAudit,
    CloseCheckItem,
    GuardDecision,
    SignalBatch,
    SignalEntry,
    Target,
)
from hc_commander.plugins.api import PLUGIN_API_VERSION, PluginRegistry


class BranchSignalProvider:
    plugin_id = "demo.branch_signal"

    def collect(self, targets: Sequence[Target]) -> SignalBatch:
        entries = {
            t.terminal_key: SignalEntry(
                target_key=t.terminal_key,
                facts={"has_group": bool(t.group)},
                badges=({"label": t.group or "ungrouped", "tone": "info"},),
            )
            for t in targets
        }
        return SignalBatch(plugin_id=self.plugin_id, entries=entries)


class ConfirmDeleteGuard:
    guard_id = "demo.confirm_reset"

    def prompt_fragments(self, target: Target, signals: Mapping[str, Any]) -> list[str]:
        return ["Never send `git reset --hard` without human confirmation."]

    def evaluate_action(
        self,
        target: Target,
        *,
        text: str,
        action: str,
        signals: Mapping[str, Any],
    ) -> GuardDecision:
        if "git reset --hard" in text:
            return GuardDecision(
                verdict="escalate",
                rule_id=self.guard_id,
                reason="Hard reset requires explicit human approval.",
            )
        return GuardDecision(verdict="allow", rule_id=self.guard_id, reason="")


class CleanCloseGate:
    gate_id = "demo.require_group"

    def audit_close(self, target: Target, signals: Mapping[str, Any]) -> CloseAudit:
        if target.group == "protected":
            item = CloseCheckItem(
                name="protected_group",
                verdict="HOLD",
                detail="Terminals in group 'protected' require --force to close.",
            )
            return CloseAudit.combine((item,))
        return CloseAudit(verdict="ALLOW")

    def post_close(self, target: Target) -> None:
        return None


class DemoPlugin:
    id = "demo.guardrails"
    api_version = PLUGIN_API_VERSION

    def register(self, registry: PluginRegistry) -> None:
        registry.register_signal_provider(BranchSignalProvider())
        registry.register_policy_guard(ConfirmDeleteGuard())
        registry.register_close_gate(CleanCloseGate())


def create_plugin() -> DemoPlugin:
    return DemoPlugin()
```

Register it in `~/.config/hc-commander/config.toml` and verify:

```toml
[plugins]
paths = ["/path/to/my_plugins:git_guard_plugin:create_plugin"]
```

```sh
hcc plugin doctor
hcc plugin list
hcc plugin signals
```
