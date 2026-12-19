"""Unit tests for read-only herdr-app document parsing."""

from __future__ import annotations

from hc_commander.transport.herdr_app import parse_herdr_app_doc


def test_parse_herdr_app_doc_extracts_nested_terminals() -> None:
    doc = {
        "spaces": [
            {
                "id": "sp1",
                "name": "Alpha",
                "folder": "/tmp/alpha",
                "tabs": [
                    {
                        "id": "tb1",
                        "name": "Main",
                        "root": {
                            "type": "row",
                            "children": [
                                {"type": "block", "content": {"terminal": "t3"}},
                                {
                                    "type": "col",
                                    "children": [{"type": "block", "content": {"terminal": "t9"}}],
                                },
                            ],
                        },
                    }
                ],
            }
        ]
    }
    hints = parse_herdr_app_doc(doc)
    assert set(hints.keys()) == {"t3", "t9"}
    assert hints["t3"].space_id == "sp1"
    assert hints["t9"].tab_name == "Main"
    assert parse_herdr_app_doc(None) == {}
