"""Read-only parser for doc['herdr-app'] layout projections."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from hc_commander.domain.models import SpaceHint

__all__ = ["parse_herdr_app_doc"]


def _walk_layout_terminals(node: Any) -> list[str]:
    found: list[str] = []
    if not isinstance(node, Mapping):
        return found
    content = node.get("content")
    if isinstance(content, Mapping):
        terminal = content.get("terminal")
        if isinstance(terminal, str) and terminal:
            found.append(terminal)
    children = node.get("children")
    if isinstance(children, list):
        for child in children:
            found.extend(_walk_layout_terminals(child))
    return found


def parse_herdr_app_doc(doc_value: Any) -> dict[str, SpaceHint]:
    """Extract read-only Space/Tab hints keyed by terminal address.

    Never mutates or writes back to the herdr-app document.
    """
    hints: dict[str, SpaceHint] = {}
    if not isinstance(doc_value, Mapping):
        return hints
    spaces = doc_value.get("spaces")
    if not isinstance(spaces, list):
        return hints
    for space in spaces:
        if not isinstance(space, Mapping):
            continue
        space_id = str(space.get("id", "") or "")
        space_name = str(space.get("name", "") or "")
        folder = str(space.get("folder", "") or "")
        tabs = space.get("tabs")
        if not isinstance(tabs, list):
            continue
        for tab in tabs:
            if not isinstance(tab, Mapping):
                continue
            tab_id = str(tab.get("id", "") or "")
            tab_name = str(tab.get("name", "") or "")
            hint = SpaceHint(
                space_id=space_id,
                name=space_name,
                folder=folder,
                tab_id=tab_id,
                tab_name=tab_name,
            )
            for terminal_addr in _walk_layout_terminals(tab.get("root")):
                hints[terminal_addr] = hint
    return hints
