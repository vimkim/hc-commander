"""Pure domain models, exit codes, and JSON serialization helpers."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field, fields, is_dataclass
from typing import Any, Literal

__all__ = [
    "EXIT_OK",
    "EXIT_DOMAIN",
    "EXIT_USAGE",
    "EXIT_TEMPFAIL",
    "EXIT_CONFIG",
    "EXIT_SIGINT",
    "SCHEMA_VERSION",
    "CommanderError",
    "AgentStatus",
    "ForegroundInfo",
    "FirstMessageInfo",
    "Target",
    "SpaceHint",
    "GuardDecision",
    "CloseCheckItem",
    "CloseAudit",
    "SignalEntry",
    "SignalBatch",
    "TriageVerdict",
    "DecisionRecord",
    "OperatorCommand",
    "HandoffRecord",
    "CapacityResult",
    "LaunchPlan",
    "WorkSpec",
    "ProvisionResult",
    "NotificationEvent",
    "WebEnrichment",
    "WatchIntent",
    "to_jsonable",
]

EXIT_OK = 0
EXIT_DOMAIN = 1
EXIT_USAGE = 2
EXIT_TEMPFAIL = 75
EXIT_CONFIG = 78
EXIT_SIGINT = 130

SCHEMA_VERSION = 1

GuardVerdict = Literal["allow", "rewrite", "escalate", "deny"]
CloseVerdict = Literal["ALLOW", "RECORD", "HOLD"]
TriageKind = Literal["decision", "routine", "wait_external", "noop"]
DecisionStatus = Literal["open", "resolved", "dismissed"]

_ATTENTION_RANKS: dict[str, int] = {
    "blocked": 0,
    "error": 0,
    "first_message_unsent": 0,
    "done": 1,
    "idle": 2,
    "working": 3,
    "unreported": 4,
    "finished": 5,
}


class CommanderError(Exception):
    """Structured error carrying machine-readable code and exit code."""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        fix: str = "",
        exit_code: int = EXIT_DOMAIN,
        transient: bool = False,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.fix = fix
        self.exit_code = exit_code
        self.transient = transient
        self.details = dict(details) if details is not None else {}

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "code": self.code,
            "message": self.message,
            "transient": self.transient,
        }
        if self.fix:
            payload["fix"] = self.fix
        if self.details:
            payload["details"] = to_jsonable(self.details)
        return payload


@dataclass(frozen=True)
class AgentStatus:
    """Normalized OSC 7501 root status record reported by herdr-core."""

    state: str
    kind: str | None = None
    msg: str = ""
    title: str = ""
    app: str = ""
    progress: int | None = None


@dataclass(frozen=True)
class ForegroundInfo:
    """Foreground process metadata reported by herdr-core."""

    pid: int
    name: str
    argv: tuple[str, ...]
    cwd: str


@dataclass(frozen=True)
class FirstMessageInfo:
    """Delivery outcome for a template launch's initial task message."""

    sent: bool
    started: bool | None = None
    turn: int | None = None
    reason: str | None = None


@dataclass(frozen=True)
class Target:
    """Core terminal entity mapped from herdr-core JSON-RPC responses."""

    core_id: str
    address: str
    name: str | None
    state: str
    cwd: str
    labels: Mapping[str, str]
    parent: str | None = None
    status: AgentStatus | None = None
    status_ms: int | None = None
    reported: bool = False
    turn: int = 0
    keep: bool = False
    foreground: ForegroundInfo | None = None
    first_message: FirstMessageInfo | None = None
    exit_code: int | None = None
    signal: int | None = None
    reason: str | None = None
    created_ms: int = 0
    finished_ms: int | None = None
    title: str = ""
    cols: int = 0
    rows: int = 0

    @property
    def terminal_key(self) -> str:
        return f"{self.core_id}:{self.address}"

    @property
    def group(self) -> str | None:
        return self.labels.get("hcc.group")

    @property
    def role(self) -> str | None:
        return self.labels.get("hcc.role")

    @property
    def owner(self) -> str | None:
        return self.labels.get("hcc.owner")

    @property
    def launcher(self) -> str | None:
        return self.labels.get("hcc.launcher")

    @property
    def is_managed(self) -> bool:
        return self.labels.get("hcc.managed") == "1"

    @property
    def where(self) -> str | None:
        return self.labels.get("where")

    @property
    def effective_status(self) -> str:
        if self.state != "live":
            return "finished"
        if self.first_message is not None and not self.first_message.sent:
            return "first_message_unsent"
        if self.status is not None and self.status.state:
            return self.status.state
        return "unreported"

    @property
    def attention_rank(self) -> int:
        return _ATTENTION_RANKS.get(self.effective_status, 4)


@dataclass(frozen=True)
class SpaceHint:
    """Read-only display metadata projected from doc['herdr-app']."""

    space_id: str
    name: str
    folder: str
    tab_id: str
    tab_name: str


@dataclass(frozen=True)
class GuardDecision:
    """Result from evaluating one or more PolicyGuard rules."""

    verdict: GuardVerdict
    rule_id: str
    reason: str
    rewritten_text: str | None = None


@dataclass(frozen=True)
class CloseCheckItem:
    """Single check item inside a CloseAudit."""

    name: str
    verdict: CloseVerdict
    detail: str


@dataclass(frozen=True)
class CloseAudit:
    """Aggregated audit outcome for closing a terminal."""

    verdict: CloseVerdict
    items: tuple[CloseCheckItem, ...] = ()

    @staticmethod
    def combine(items: tuple[CloseCheckItem, ...]) -> CloseAudit:
        if any(item.verdict == "HOLD" for item in items):
            verdict: CloseVerdict = "HOLD"
        elif any(item.verdict == "RECORD" for item in items):
            verdict = "RECORD"
        else:
            verdict = "ALLOW"
        return CloseAudit(verdict=verdict, items=items)


@dataclass(frozen=True)
class SignalEntry:
    """Plugin-supplied read-only context attached to a single terminal."""

    target_key: str
    facts: dict[str, Any] = field(default_factory=dict)
    badges: tuple[dict[str, str], ...] = ()
    links: tuple[dict[str, str], ...] = ()


@dataclass(frozen=True)
class SignalBatch:
    """Plugin-supplied batch of target enrichments and global banners."""

    plugin_id: str
    entries: dict[str, SignalEntry] = field(default_factory=dict)
    banners: tuple[dict[str, Any], ...] = ()
    warnings: tuple[str, ...] = ()


@dataclass(frozen=True)
class TriageVerdict:
    """Normalized LLM triage verdict shared across check and auto-decider."""

    kind: TriageKind
    summary: str
    recommendation: str = ""
    reply_prompt: str = ""
    next_step: str = ""
    category: str = "general"


@dataclass(frozen=True)
class DecisionRecord:
    """Sticky decision row persisted in SQLite."""

    id: int
    dedupe_key: str
    terminal_key: str
    group_key: str | None
    category: str
    summary: str
    recommendation: str
    detail_json: str
    status: DecisionStatus
    resolution_note: str
    created_at: str
    updated_at: str
    resolved_at: str | None = None
    terminal_turn: int | None = None
    terminal_status: str = ""


@dataclass(frozen=True)
class OperatorCommand:
    """Daemon-brokered command queued for execution."""

    id: int
    actor: str
    terminal_key: str
    expected_group: str | None
    action: str
    payload_json: str
    status: str
    error: str
    created_at: str
    updated_at: str
    processed_at: str | None = None


@dataclass(frozen=True)
class HandoffRecord:
    """Lightweight session handoff document stored in hc doc."""

    handoff_id: str
    from_terminal: str
    summary: str
    next_steps: tuple[str, ...] = ()
    created_at: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class CapacityResult:
    """Result from a LauncherPlugin capacity check."""

    available: bool
    reason: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class LaunchPlan:
    """Resolved command line and environment for spawning a terminal."""

    argv: tuple[str, ...]
    env: dict[str, str] = field(default_factory=dict)
    is_shell: bool = False
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class WorkSpec:
    """Input passed to a Provisioner before spawning a terminal."""

    group: str
    cwd: str | None = None
    role: str = "lead"
    labels: dict[str, str] = field(default_factory=dict)
    prompt: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class ProvisionResult:
    """Output returned by a Provisioner to configure spawn."""

    cwd: str
    labels: dict[str, str] = field(default_factory=dict)
    template: str | None = None
    env: dict[str, str] = field(default_factory=dict)
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class NotificationEvent:
    """Event emitted to Notifier plugins on escalation or failure."""

    dedupe_key: str
    kind: str
    title: str
    summary: str
    terminal_key: str | None = None
    group_key: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class WebEnrichment:
    """Structured UI enrichment returned by a WebContributor plugin."""

    badges_by_terminal: dict[str, tuple[dict[str, str], ...]] = field(default_factory=dict)
    links_by_terminal: dict[str, tuple[dict[str, str], ...]] = field(default_factory=dict)
    banners: tuple[dict[str, Any], ...] = ()


@dataclass(frozen=True)
class WebViewSpec:
    """Metadata describing a custom top-level view contributed by a plugin."""

    view_id: str
    plugin_id: str
    title: str
    kind: str  # e.g. "kanban" | "state_graph" | "custom"
    order: int = 100
    description: str = ""


@dataclass(frozen=True)
class WebViewData:
    """Rendered payload returned by a WebViewProvider plugin."""

    view_id: str
    kind: str
    title: str
    data: dict[str, Any] = field(default_factory=dict)
    warnings: tuple[str, ...] = ()
    generated_at: str = ""


@dataclass(frozen=True)
class PluginActionResult:
    """Outcome returned by a PluginActionHandler executed in the daemon."""

    ok: bool
    message: str = ""
    data: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class WatchIntent:
    """Action intent emitted by a background Watcher plugin."""

    kind: Literal["spawn", "send", "notify", "decision"]
    key: str
    payload: dict[str, Any] = field(default_factory=dict)


def to_jsonable(value: Any) -> Any:
    """Recursively convert domain dataclasses and mappings into JSON-safe values."""
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if is_dataclass(value) and not isinstance(value, type):
        return {f.name: to_jsonable(getattr(value, f.name)) for f in fields(value)}
    if isinstance(value, Mapping):
        return {str(k): to_jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [to_jsonable(v) for v in value]
    return str(value)
