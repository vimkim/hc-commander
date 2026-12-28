"""Output renderers for human, plain, and JSON CLI modes."""

from __future__ import annotations

import json
from typing import Any

from hc_commander.domain.models import SCHEMA_VERSION, CommanderError, to_jsonable

__all__ = ["output_mode", "render_success", "render_error"]


def output_mode(*, as_json: bool, plain: bool) -> str:
    if as_json:
        return "json"
    if plain:
        return "plain"
    return "human"


def render_success(command: str, data: Any, *, mode: str) -> str:
    if mode == "json":
        payload = {"ok": True, "schema_version": SCHEMA_VERSION, "data": to_jsonable(data)}
        return json.dumps(payload, ensure_ascii=False, indent=2)

    if command == "status" and isinstance(data, dict):
        targets = data.get("targets", [])
        counts = data.get("counts", {})
        if mode == "plain":
            return "\n".join(
                f"{t['address']}\t{t.get('name') or '-'}\t{t.get('group') or '-'}\t"
                f"{t.get('effective_status')}\t{t.get('cwd')}"
                for t in targets
            )
        lines = [
            f"core={data['core']['name']} ({data['core']['version']}) "
            f"total={counts.get('total', 0)} "
            f"needs_decision={counts.get('needs_decision', counts.get('attention', 0))} "
            f"waiting={counts.get('waiting_external', 0)} "
            f"done={counts.get('done', 0)} working={counts.get('working', 0)} "
            f"idle={counts.get('idle', 0)}"
        ]
        for t in targets:
            label = t.get("name") or t["address"]
            group = t.get("group") or "-"
            attn_state = t.get("attention_state")
            wait_state = t.get("wait_state")
            suffix = ""
            if attn_state == "needs_decision":
                suffix = " [DECISION]"
            elif attn_state == "waiting_external" and isinstance(wait_state, dict):
                wlabel = wait_state.get("label") or wait_state.get("kind") or "external"
                suffix = f" [wait: {wlabel}]"
            elif t.get("paused"):
                suffix = " [paused]"
            lines.append(
                f"  {t['address']:<6} {t['effective_status']:<20} {group:<18} {label}{suffix}"
            )
        for warning in data.get("warnings", []):
            lines.append(f"  warning: {warning}")
        return "\n".join(lines)

    if command == "find" and isinstance(data, dict):
        matches = data.get("matches", [])
        if mode == "plain":
            return "\n".join(
                f"{m['address']}\t{m.get('name') or '-'}\t{m.get('group') or '-'}\t{m['cwd']}"
                for m in matches
            )
        if not matches:
            return "no matching terminals"
        return "\n".join(
            f"{m['address']:<6} {m['effective_status']:<20} {m.get('group') or '-':<18} "
            f"{m.get('name') or '-'} ({m['cwd']})"
            for m in matches
        )

    if command == "read" and isinstance(data, dict):
        return str(data.get("text", ""))

    if command == "keys" and isinstance(data, dict):
        if data.get("queued"):
            cmd_info = data.get("command") if isinstance(data.get("command"), dict) else {}
            cmd_id = cmd_info.get("id", "")
            tkey = cmd_info.get("terminal_key", "")
            keys: list[str] = []
            payload_raw = cmd_info.get("payload_json")
            if isinstance(payload_raw, str) and payload_raw:
                try:
                    parsed_payload = json.loads(payload_raw)
                    if isinstance(parsed_payload, dict) and isinstance(
                        parsed_payload.get("keys"), list
                    ):
                        keys = [str(k) for k in parsed_payload["keys"]]
                except json.JSONDecodeError:
                    keys = []
            if mode == "plain":
                return f"queued\t{cmd_id}\t{tkey}\t{','.join(keys)}"
            return f"queued keys command #{cmd_id} for {tkey}: {' '.join(keys)}"

        keys = [str(k) for k in data.get("keys", [])]
        address = data.get("address", "")
        result = data.get("result") if isinstance(data.get("result"), dict) else {}
        turn = result.get("turn")
        status = result.get("status")
        if mode == "plain":
            return f"sent\t{address}\t{','.join(keys)}\t{status}"
        return f"sent keys to {address}: {' '.join(keys)} (turn={turn}, status={status})"

    if command == "digest" and isinstance(data, dict):
        changes = data.get("changes", [])
        header = (
            f"scope={data['scope']} live={data['total_live']} "
            f"changes={data['change_count']} attention={data['attention_count']}"
        )
        if not changes:
            return header
        body = [
            f"  {c['kind']:<8} {c['address']:<6} {c.get('effective_status'):<18} "
            f"{c.get('group') or '-'} {c.get('name') or ''}".rstrip()
            for c in changes
        ]
        return "\n".join([header, *body])

    if command == "check" and isinstance(data, dict):
        lines = [str(data.get("overview", ""))]
        for item in data.get("items", []):
            lines.append(
                f"  [{item.get('kind')}] {item.get('terminal_key')}: {item.get('summary')}"
            )
        if data.get("dry_run"):
            lines.append(f"  (dry-run: {data.get('candidate_count', 0)} candidates)")
        return "\n".join(line for line in lines if line)

    if command == "plugin_list" and isinstance(data, dict):
        plugins = data.get("plugins", [])
        if not plugins:
            return "no external plugins loaded"
        return "\n".join(
            f"  {p['id']} (api v{p['api_version']}) hooks={','.join(p['hooks']) or '-'}"
            for p in plugins
        )

    if command == "plugin_doctor" and isinstance(data, dict):
        diags = data.get("diagnostics", [])
        if not diags:
            return "plugins ok (no diagnostics)"
        return "\n".join(
            f"  [{d['status']}] {d['plugin_id']} {d.get('error') or ''}".rstrip() for d in diags
        )

    if command == "config_show" and isinstance(data, dict):
        return json.dumps(to_jsonable(data), ensure_ascii=False, indent=2)

    if command == "auto_status" and isinstance(data, dict):
        return (
            f"mode={data.get('effective_mode')} "
            f"daemon={'running' if data.get('daemon_running') else 'stopped'} "
            f"open_decisions={data.get('open_decisions', 0)} "
            f"pending_commands={data.get('pending_commands', 0)} "
            f"paused={data.get('paused_terminals', 0)}"
        )

    if command == "auto_doctor" and isinstance(data, dict):
        checks = data.get("checks", [])
        return "\n".join(
            f"  [{'ok' if c['ok'] else 'fail'}] {c['name']}: {c['detail']}" for c in checks
        )

    if command == "decision_list" and isinstance(data, dict):
        items = data.get("decisions", [])
        if not items:
            return "no decisions"
        return "\n".join(
            f"  #{d['id']} [{d['status']}] {d['terminal_key']}: {d['summary']}" for d in items
        )

    return json.dumps(to_jsonable(data), ensure_ascii=False, indent=2)


def render_error(err: CommanderError, *, mode: str) -> str:
    if mode == "json":
        payload = {"ok": False, "schema_version": SCHEMA_VERSION, "error": err.to_dict()}
        return json.dumps(payload, ensure_ascii=False, indent=2)
    msg = f"error [{err.code}]: {err.message}"
    if err.fix:
        msg += f"\nfix: {err.fix}"
    return msg
