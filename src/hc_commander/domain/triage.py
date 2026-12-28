"""Pure zero-token triage helpers, skip keys, and 1-shot LLM prompt/schema."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping, Sequence
from typing import Any

from hc_commander.domain.models import Target, TriageVerdict

__all__ = [
    "CHECK_RESPONSE_SCHEMA",
    "normalize_screen_tail",
    "policy_fingerprint",
    "compute_handled_key",
    "should_skip_triage",
    "build_check_prompt",
    "parse_check_response",
]

_ANSI_OSC_RE = re.compile(r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")
_ANSI_CSI_RE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
_ANSI_ESC_RE = re.compile(r"\x1b[@-Z\\-_]")
_WS_RE = re.compile(r"\s+")
_FENCE_RE = re.compile(r"^```(?:json)?\s*|\s*```$", re.MULTILINE)

CHECK_RESPONSE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["overview", "items"],
    "properties": {
        "overview": {"type": "string"},
        "items": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["terminal_key", "kind", "summary"],
                "properties": {
                    "terminal_key": {"type": "string"},
                    "kind": {
                        "type": "string",
                        "enum": ["decision", "routine", "wait_external", "noop"],
                    },
                    "summary": {"type": "string"},
                    "recommendation": {"type": "string"},
                    "reply_prompt": {"type": "string"},
                    "next_step": {"type": "string"},
                    "category": {"type": "string"},
                    "wait_kind": {
                        "type": "string",
                        "enum": [
                            "ci",
                            "external_review",
                            "orchestrator",
                            "sub_workers",
                            "remote_job",
                            "other",
                        ],
                    },
                    "wait_label": {"type": "string"},
                },
            },
        },
    },
}


def normalize_screen_tail(text: str, max_lines: int = 40) -> str:
    """Strip ANSI escape codes, collapse whitespace, and keep the last N non-empty lines."""
    cleaned = _ANSI_OSC_RE.sub("", text)
    cleaned = _ANSI_CSI_RE.sub("", cleaned)
    cleaned = _ANSI_ESC_RE.sub("", cleaned)
    lines: list[str] = []
    for raw_line in cleaned.splitlines():
        normalized = _WS_RE.sub(" ", raw_line).strip()
        if normalized:
            lines.append(normalized)
    if max_lines > 0:
        lines = lines[-max_lines:]
    return "\n".join(lines)


def policy_fingerprint(fragments: Sequence[str]) -> str:
    """Compute a stable 16-hex fingerprint over policy fragments."""
    hasher = hashlib.sha256()
    for fragment in fragments:
        hasher.update(fragment.strip().encode("utf-8"))
        hasher.update(b"\x00")
    return hasher.hexdigest()[:16]


def compute_handled_key(
    screen_tail: str,
    status_state: str,
    turn: int,
    policy_fp: str,
    children_sig: str,
    signals_digest: str,
) -> str:
    """Build skip key combining normalized screen, status/turn, policy, children, and signals."""
    payload = json.dumps(
        {
            "tail": screen_tail,
            "status": status_state,
            "turn": turn,
            "policy": policy_fp,
            "children": children_sig,
            "signals": signals_digest,
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def should_skip_triage(
    target: Target,
    *,
    paused: bool,
    excluded: bool,
    breaker_tripped: bool,
    in_cooldown: bool,
    prev_handled_key: str | None,
    new_handled_key: str,
) -> tuple[bool, str]:
    """Return (skip, reason) for deterministic zero-token pre-filtering."""
    if target.state != "live":
        return True, "finished"
    if excluded:
        return True, "excluded"
    if paused:
        return True, "paused"
    if breaker_tripped:
        return True, "breaker_tripped"
    if target.effective_status == "working":
        return True, "working"
    if in_cooldown:
        return True, "user_cooldown"
    if prev_handled_key and prev_handled_key == new_handled_key:
        return True, "unchanged"
    return False, ""


def build_check_prompt(
    candidates: Sequence[Mapping[str, Any]],
    policy_fragments: Sequence[str],
    *,
    locale: str = "en",
) -> str:
    """Construct the toolless 1-shot triage prompt for check briefings."""
    lang_line = (
        "Write overview, summary, recommendation, and next_step in concise English."
        if locale == "en"
        else f"Write overview, summary, recommendation, and next_step in locale '{locale}'."
    )
    policy_block = "\n\n---\n\n".join(f.strip() for f in policy_fragments if f.strip())
    if not policy_block:
        policy_block = "(no additional policy fragments)"
    candidates_json = json.dumps(list(candidates), ensure_ascii=False, indent=2)
    return (
        "You are a stateless triage assistant reviewing live terminal sessions.\n"
        "Classify each candidate into exactly one kind:\n"
        "- decision: requires human judgment, approval, or answering a blocked question.\n"
        "- routine: clearly safe follow-up action that follows policy defaults.\n"
        "- wait_external: waiting on an external system (CI, review, remote job).\n"
        "- noop: no action needed.\n"
        "Field rules:\n"
        "- recommendation: concise guidance or recommended action for the HUMAN operator "
        "(never sent to the terminal).\n"
        "- reply_prompt: the EXACT verbatim message to type into the AGENT terminal. "
        "For kind='decision', set reply_prompt ONLY when a single concrete verbatim reply "
        "applies if approved; otherwise set reply_prompt to ''. Never put instructions "
        "addressed to the human in reply_prompt. When status='blocked' and "
        "status_kind='question' with a numbered choice menu on screen, set reply_prompt to "
        "the exact single option number (e.g. '1', '2') rather than free-text prose or a "
        "slash command that cannot run while the menu is open; when status='blocked' and "
        "status_kind is 'permission' or 'auth', leave reply_prompt as ''.\n"
        "When kind is wait_external, also provide wait_kind and a concise wait_label.\n"
        f"{lang_line}\n"
        "Return ONLY valid JSON matching the required schema.\n\n"
        "## Standing Policy\n"
        f"{policy_block}\n\n"
        "## Candidates\n"
        f"{candidates_json}\n"
    )


def parse_check_response(raw: str) -> dict[str, Any]:
    """Parse and validate a 1-shot check LLM response into overview + TriageVerdict items."""
    stripped = raw.strip()
    if stripped.startswith("```"):
        stripped = _FENCE_RE.sub("", stripped).strip()
    data = json.loads(stripped)
    if not isinstance(data, dict):
        raise ValueError("triage response must be a JSON object")
    overview = data.get("overview", "")
    if not isinstance(overview, str):
        raise ValueError("triage response 'overview' must be a string")
    raw_items = data.get("items", [])
    if not isinstance(raw_items, list):
        raise ValueError("triage response 'items' must be a list")

    valid_kinds = {"decision", "routine", "wait_external", "noop"}
    parsed_items: list[dict[str, Any]] = []
    for entry in raw_items:
        if not isinstance(entry, dict):
            raise ValueError("each triage item must be an object")
        terminal_key = entry.get("terminal_key")
        kind = entry.get("kind")
        summary = entry.get("summary")
        if not isinstance(terminal_key, str) or not terminal_key:
            raise ValueError("triage item requires non-empty terminal_key")
        if kind not in valid_kinds:
            raise ValueError(f"invalid triage kind: {kind!r}")
        if not isinstance(summary, str):
            raise ValueError("triage item requires string summary")
        verdict = TriageVerdict(
            kind=kind,
            summary=summary,
            recommendation=str(entry.get("recommendation", "")),
            reply_prompt=str(entry.get("reply_prompt", "")),
            next_step=str(entry.get("next_step", "")),
            category=str(entry.get("category", "general")),
            wait_kind=str(entry.get("wait_kind", "")),
            wait_label=str(entry.get("wait_label", "")),
        )
        parsed_items.append({"terminal_key": terminal_key, "verdict": verdict})
    return {"overview": overview, "items": parsed_items}
