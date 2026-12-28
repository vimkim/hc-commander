"""Pure key-sequence normalization, validation, and precondition helpers."""

from __future__ import annotations

from typing import Any

from hc_commander.domain.models import EXIT_USAGE, CommanderError, Target

__all__ = [
    "MAX_KEYS_PER_COMMAND",
    "MAX_KEY_TOKEN_LEN",
    "MAX_KEY_DELAY_MS",
    "VALID_KEYS_IF_STATUSES",
    "normalize_key_sequence",
    "normalize_key_delay_ms",
    "normalize_keys_if_status",
    "check_keys_preconditions",
]

MAX_KEYS_PER_COMMAND = 20
MAX_KEY_TOKEN_LEN = 32
MAX_KEY_DELAY_MS = 5000
VALID_KEYS_IF_STATUSES: tuple[str, ...] = (
    "blocked",
    "idle",
    "done",
    "working",
    "error",
    "unreported",
    "first_message_unsent",
)


def normalize_key_sequence(raw_keys: Any) -> list[str]:
    """Validate and normalize a sequence of 1..20 named terminal keys.

    Maps case-insensitive ``submit`` to ``enter`` while preserving other key tokens.
    """
    if not isinstance(raw_keys, (list, tuple)) or not (1 <= len(raw_keys) <= MAX_KEYS_PER_COMMAND):
        raise CommanderError(
            "INVALID_KEYS",
            f"keys must be a list of 1 to {MAX_KEYS_PER_COMMAND} non-whitespace key names",
            exit_code=EXIT_USAGE,
        )
    normalized: list[str] = []
    for item in raw_keys:
        if not isinstance(item, str):
            raise CommanderError(
                "INVALID_KEYS",
                f"keys must be a list of 1 to {MAX_KEYS_PER_COMMAND} non-whitespace key names",
                exit_code=EXIT_USAGE,
            )
        cleaned = item.strip()
        if not cleaned or len(cleaned) > MAX_KEY_TOKEN_LEN or any(ch.isspace() for ch in cleaned):
            raise CommanderError(
                "INVALID_KEYS",
                f"keys must be a list of 1 to {MAX_KEYS_PER_COMMAND} non-whitespace key names",
                exit_code=EXIT_USAGE,
            )
        normalized.append("enter" if cleaned.lower() == "submit" else cleaned)
    return normalized


def normalize_key_delay_ms(raw_delay_ms: Any) -> int:
    """Validate optional inter-key delay in milliseconds (0..5000)."""
    if raw_delay_ms is None:
        return 0
    if isinstance(raw_delay_ms, bool) or not isinstance(raw_delay_ms, int):
        raise CommanderError(
            "INVALID_DELAY_MS",
            f"delay_ms must be an integer between 0 and {MAX_KEY_DELAY_MS}",
            exit_code=EXIT_USAGE,
        )
    if raw_delay_ms < 0 or raw_delay_ms > MAX_KEY_DELAY_MS:
        raise CommanderError(
            "INVALID_DELAY_MS",
            f"delay_ms must be an integer between 0 and {MAX_KEY_DELAY_MS}",
            exit_code=EXIT_USAGE,
        )
    return raw_delay_ms


def normalize_keys_if_status(raw_if_status: Any) -> str | None:
    """Validate optional effective_status precondition for key dispatch."""
    if raw_if_status is None or raw_if_status == "":
        return None
    if not isinstance(raw_if_status, str) or raw_if_status not in VALID_KEYS_IF_STATUSES:
        raise CommanderError(
            "INVALID_STATUS",
            f"if_status must be one of: {', '.join(VALID_KEYS_IF_STATUSES)}",
            exit_code=EXIT_USAGE,
        )
    return raw_if_status


def check_keys_preconditions(target: Target, *, if_status: str | None = None) -> None:
    """Ensure the target is live and satisfies any optional effective_status precondition."""
    if target.state != "live":
        raise CommanderError(
            "HC_FINISHED",
            f"terminal {target.address} is finished",
            details={
                "terminal_key": target.terminal_key,
                "address": target.address,
                "state": target.state,
            },
        )
    if if_status is not None and target.effective_status != if_status:
        raise CommanderError(
            "STATUS_MISMATCH",
            f"terminal {target.address} is '{target.effective_status}', expected '{if_status}'",
            fix="Re-read the terminal status or adjust --if before retrying.",
            details={
                "terminal_key": target.terminal_key,
                "address": target.address,
                "expected": if_status,
                "actual": target.effective_status,
            },
        )
