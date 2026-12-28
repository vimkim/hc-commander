"""OpenAPI 3.1.0 specification builder for hcc-web."""

from __future__ import annotations

from typing import Any

from hc_commander.domain.keys import (
    MAX_KEY_DELAY_MS,
    MAX_KEYS_PER_COMMAND,
    VALID_KEYS_IF_STATUSES,
)

__all__ = ["PUBLIC_API_ROUTES", "build_openapi_spec"]

PUBLIC_API_ROUTES: tuple[tuple[str, str, str], ...] = (
    ("GET", "/healthz", "Health check"),
    ("GET", "/api/events", "Server-Sent Events stream for state and terminal updates"),
    ("GET", "/api/status", "Daemon and core status summary"),
    ("GET", "/api/launchers", "Available interactive launchers for spawn"),
    (
        "GET",
        "/api/skills",
        "Discover available SKILL.md slash-command skills from project and user directories",
    ),
    (
        "GET",
        "/api/spawn/options",
        "Available groups, roles, launchers, launcher models, and recent directories for spawn",
    ),
    (
        "GET",
        "/api/fs/list",
        "Read-only directory listing for the spawn working directory navigator",
    ),
    ("GET", "/api/terminals", "Live terminals with state overlays and plugin badges"),
    ("POST", "/api/terminals/spawn", "Queue spawning a new managed terminal"),
    ("GET", "/api/terminals/{key}/screen", "Read current screen and scrollback for a terminal"),
    (
        "GET",
        "/api/terminals/{key}/ws",
        "Interactive terminal WebSocket (Control) wrapping hc attach",
    ),
    ("POST", "/api/terminals/{key}/send", "Queue text input for a terminal"),
    ("POST", "/api/terminals/{key}/keys", "Queue named key presses for a terminal"),
    ("POST", "/api/terminals/{key}/put", "Stage and upload a file beside a live terminal"),
    ("POST", "/api/terminals/{key}/interrupt", "Queue interrupt signal for a terminal"),
    ("POST", "/api/terminals/{key}/close", "Queue CloseGate-checked close for a terminal"),
    ("GET", "/api/decisions", "Sticky decisions list"),
    ("GET", "/api/commands", "Brokered operator command queue"),
    ("GET", "/api/audit", "Recent audit log entries"),
    ("GET", "/api/plugins", "Loaded plugins and diagnostics"),
    ("GET", "/api/views", "Registered plugin web views"),
    ("GET", "/api/views/{view_id}", "Render data for a registered plugin web view"),
    (
        "POST",
        "/api/plugins/{plugin_id}/actions/{action_id}",
        "Queue a registered plugin action into operator_commands",
    ),
    ("GET", "/api/push/vapid-public-key", "Get VAPID public key for Web Push subscription"),
    ("POST", "/api/push/subscribe", "Register a browser Web Push subscription"),
    ("POST", "/api/push/unsubscribe", "Remove a browser Web Push subscription"),
    ("POST", "/api/push/test", "Send a test Web Push notification to registered browsers"),
    ("GET", "/api/auth/status", "Current authentication state and write-token lookup hint"),
    ("POST", "/api/auth/login", "Authenticate with write token and set session cookie"),
    ("POST", "/api/auth/logout", "Clear session cookie"),
    ("POST", "/api/auto/mode", "Queue daemon auto-decider mode change"),
    ("POST", "/api/decisions/{id}/act", "Queue an action for a sticky decision"),
    ("POST", "/api/terminals/{key}/pause", "Queue pause for a terminal"),
    ("POST", "/api/terminals/{key}/resume", "Queue resume for a terminal"),
    ("POST", "/api/commands/{id}/cancel", "Cancel a pending operator command"),
)


def build_openapi_spec(version: str = "0.1.0") -> dict[str, Any]:
    """Return an OpenAPI 3.1.0 document covering every public API route."""
    paths: dict[str, dict[str, Any]] = {}
    auth_required_paths = {
        "/api/auto/mode",
        "/api/push/subscribe",
        "/api/push/unsubscribe",
        "/api/push/test",
        "/api/spawn/options",
        "/api/fs/list",
        "/api/terminals/spawn",
        "/api/decisions/{id}/act",
        "/api/plugins/{plugin_id}/actions/{action_id}",
        "/api/terminals/{key}/send",
        "/api/terminals/{key}/keys",
        "/api/terminals/{key}/put",
        "/api/terminals/{key}/pause",
        "/api/terminals/{key}/resume",
        "/api/terminals/{key}/close",
        "/api/terminals/{key}/interrupt",
        "/api/commands/{id}/cancel",
    }

    for method, route, summary in PUBLIC_API_ROUTES:
        op: dict[str, Any] = {
            "summary": summary,
            "responses": {
                "200": {
                    "description": "Successful JSON response",
                    "content": {"application/json": {"schema": {"type": "object"}}},
                }
            },
        }
        if route in auth_required_paths:
            op["security"] = [{"bearerAuth": []}, {"sessionCookie": []}]
            op["responses"]["401"] = {"description": "Missing or invalid write token"}
        if "{id}" in route:
            op["parameters"] = [
                {
                    "name": "id",
                    "in": "path",
                    "required": True,
                    "schema": {"type": "integer"},
                }
            ]
        elif "{key}" in route:
            op["parameters"] = [
                {
                    "name": "key",
                    "in": "path",
                    "required": True,
                    "schema": {"type": "string"},
                }
            ]
        elif "{view_id}" in route:
            op["parameters"] = [
                {
                    "name": "view_id",
                    "in": "path",
                    "required": True,
                    "schema": {"type": "string"},
                }
            ]
        elif "{plugin_id}" in route and "{action_id}" in route:
            op["parameters"] = [
                {
                    "name": "plugin_id",
                    "in": "path",
                    "required": True,
                    "schema": {"type": "string"},
                },
                {
                    "name": "action_id",
                    "in": "path",
                    "required": True,
                    "schema": {"type": "string"},
                },
            ]
            op["requestBody"] = {
                "required": False,
                "content": {"application/json": {"schema": {"type": "object"}}},
            }

        if route == "/api/events":
            op["responses"]["200"] = {
                "description": "Server-Sent Events stream (`connected`, `change`)",
                "content": {"text/event-stream": {"schema": {"type": "string"}}},
            }
        elif route == "/api/decisions":
            op["parameters"] = [
                {
                    "name": "status",
                    "in": "query",
                    "required": False,
                    "schema": {
                        "type": "string",
                        "enum": ["open", "resolved", "dismissed", "all"],
                    },
                }
            ]
        elif route == "/api/auth/login":
            op["requestBody"] = {
                "required": True,
                "content": {
                    "application/json": {
                        "schema": {
                            "type": "object",
                            "required": ["token"],
                            "properties": {"token": {"type": "string"}},
                        }
                    }
                },
            }
            op["responses"]["400"] = {"description": "Write token is missing or empty"}
            op["responses"]["401"] = {"description": "Invalid write token"}
        elif route == "/api/decisions/{id}/act":
            op["requestBody"] = {
                "required": True,
                "content": {
                    "application/json": {
                        "schema": {
                            "type": "object",
                            "required": ["action"],
                            "properties": {
                                "action": {
                                    "type": "string",
                                    "enum": [
                                        "accept_recommended",
                                        "custom_reply",
                                        "resolve_only",
                                    ],
                                    "description": (
                                        "accept_recommended sends the decision's reply_prompt "
                                        "(distinct from human-facing recommendation); "
                                        "custom_reply sends message; "
                                        "resolve_only resolves without sending."
                                    ),
                                },
                                "message": {
                                    "type": "string",
                                    "description": (
                                        "Required for custom_reply; optional override for "
                                        "accept_recommended or resolution note for resolve_only."
                                    ),
                                },
                                "confirmed": {
                                    "type": "boolean",
                                    "description": (
                                        "True when the operator explicitly confirmed a "
                                        "two-step confirmation dialog."
                                    ),
                                },
                                "force": {
                                    "type": "boolean",
                                    "description": (
                                        "True when the operator explicitly confirmed forcing "
                                        "text into a blocked terminal dialog."
                                    ),
                                },
                                "override_mutex": {
                                    "type": "boolean",
                                    "description": (
                                        "True when the operator explicitly confirmed overriding "
                                        "an active external orchestrator mutex."
                                    ),
                                },
                            },
                        }
                    }
                },
            }
        elif route == "/api/terminals/{key}/screen":
            params = op.setdefault("parameters", [])
            params.append(
                {
                    "name": "lines",
                    "in": "query",
                    "required": False,
                    "schema": {
                        "type": "integer",
                        "default": 120,
                        "minimum": 0,
                        "maximum": 1000,
                    },
                }
            )
            params.append(
                {
                    "name": "render",
                    "in": "query",
                    "required": False,
                    "schema": {
                        "type": "string",
                        "enum": ["raw", "auto", "screen"],
                        "default": "raw",
                    },
                }
            )
            params.append(
                {
                    "name": "max_turns",
                    "in": "query",
                    "required": False,
                    "schema": {
                        "type": "integer",
                        "default": 80,
                        "minimum": 10,
                        "maximum": 200,
                    },
                }
            )
        elif route == "/api/terminals/{key}/send":
            op["requestBody"] = {
                "required": True,
                "content": {
                    "application/json": {
                        "schema": {
                            "type": "object",
                            "required": ["text"],
                            "properties": {
                                "text": {"type": "string"},
                                "expected_group": {"type": "string"},
                                "force": {"type": "boolean"},
                                "confirmed": {"type": "boolean"},
                                "override_mutex": {"type": "boolean"},
                            },
                        }
                    }
                },
            }
        elif route == "/api/terminals/{key}/keys":
            op["requestBody"] = {
                "required": True,
                "content": {
                    "application/json": {
                        "schema": {
                            "type": "object",
                            "required": ["keys"],
                            "properties": {
                                "keys": {
                                    "type": "array",
                                    "items": {"type": "string"},
                                    "minItems": 1,
                                    "maxItems": MAX_KEYS_PER_COMMAND,
                                },
                                "expected_group": {"type": "string"},
                                "delay_ms": {
                                    "type": "integer",
                                    "minimum": 0,
                                    "maximum": MAX_KEY_DELAY_MS,
                                },
                                "if_status": {
                                    "type": "string",
                                    "enum": list(VALID_KEYS_IF_STATUSES),
                                },
                                "force": {"type": "boolean"},
                            },
                        }
                    }
                },
            }
        elif route == "/api/auto/mode":
            op["requestBody"] = {
                "required": True,
                "content": {
                    "application/json": {
                        "schema": {
                            "type": "object",
                            "required": ["mode"],
                            "properties": {
                                "mode": {
                                    "type": "string",
                                    "enum": ["auto", "watch_only", "off"],
                                }
                            },
                        }
                    }
                },
            }
        elif route == "/api/skills":
            op["parameters"] = [
                {
                    "name": "cwd",
                    "in": "query",
                    "required": False,
                    "schema": {"type": "string"},
                    "description": (
                        "Optional working directory to include project-local "
                        ".agents/skills and .claude/skills."
                    ),
                },
                {
                    "name": "terminal_key",
                    "in": "query",
                    "required": False,
                    "schema": {"type": "string"},
                    "description": (
                        "Optional terminal key used to resolve project-local cwd "
                        "when cwd is not supplied."
                    ),
                },
            ]
        elif route == "/api/fs/list":
            op["parameters"] = [
                {
                    "name": "path",
                    "in": "query",
                    "required": False,
                    "schema": {"type": "string"},
                },
                {
                    "name": "hidden",
                    "in": "query",
                    "required": False,
                    "schema": {"type": "boolean", "default": False},
                },
            ]
        elif route == "/api/terminals/spawn":
            op["requestBody"] = {
                "required": True,
                "content": {
                    "application/json": {
                        "schema": {
                            "type": "object",
                            "required": ["group"],
                            "properties": {
                                "group": {"type": "string"},
                                "cwd": {"type": "string"},
                                "create_cwd": {"type": "boolean"},
                                "name": {"type": "string"},
                                "role": {"type": "string"},
                                "launcher": {"type": "string"},
                                "template": {"type": "string"},
                                "model": {"type": "string"},
                                "effort": {"type": "string"},
                                "prompt": {"type": "string"},
                                "on_existing": {
                                    "type": "string",
                                    "enum": ["fail", "reuse", "new"],
                                },
                            },
                        }
                    }
                },
            }
        elif route == "/api/terminals/{key}/close":
            op["requestBody"] = {
                "required": False,
                "content": {
                    "application/json": {
                        "schema": {
                            "type": "object",
                            "properties": {
                                "expected_group": {"type": "string"},
                                "force": {"type": "boolean"},
                            },
                        }
                    }
                },
            }
        elif route == "/api/terminals/{key}/interrupt":
            op["requestBody"] = {
                "required": False,
                "content": {
                    "application/json": {
                        "schema": {
                            "type": "object",
                            "properties": {"expected_group": {"type": "string"}},
                        }
                    }
                },
            }
        elif route == "/api/terminals/{key}/put":
            op["requestBody"] = {
                "required": True,
                "content": {
                    "application/json": {
                        "schema": {
                            "type": "object",
                            "required": ["name", "data_base64"],
                            "properties": {
                                "name": {"type": "string"},
                                "data_base64": {"type": "string"},
                                "expected_group": {"type": "string"},
                                "send_prompt": {"type": "string"},
                            },
                        }
                    }
                },
            }
        elif route == "/api/push/subscribe":
            op["requestBody"] = {
                "required": True,
                "content": {
                    "application/json": {
                        "schema": {
                            "type": "object",
                            "required": ["endpoint", "keys"],
                            "properties": {
                                "endpoint": {"type": "string"},
                                "keys": {
                                    "type": "object",
                                    "required": ["p256dh", "auth"],
                                    "properties": {
                                        "p256dh": {"type": "string"},
                                        "auth": {"type": "string"},
                                    },
                                },
                            },
                        }
                    }
                },
            }
        elif route == "/api/push/unsubscribe":
            op["requestBody"] = {
                "required": True,
                "content": {
                    "application/json": {
                        "schema": {
                            "type": "object",
                            "required": ["endpoint"],
                            "properties": {"endpoint": {"type": "string"}},
                        }
                    }
                },
            }
        elif route == "/api/terminals/{key}/pause":
            op["requestBody"] = {
                "required": False,
                "content": {
                    "application/json": {
                        "schema": {
                            "type": "object",
                            "properties": {"reason": {"type": "string"}},
                        }
                    }
                },
            }

        paths.setdefault(route, {})[method.lower()] = op

    return {
        "openapi": "3.1.0",
        "info": {
            "title": "hc-commander API",
            "version": version,
            "description": (
                "Read-only status API and authenticated operator command queue "
                "for hc-commander. Read the 0600 write token on the hcc-web host "
                "(~/.config/hc-commander/web-token, or HCC_WEB_TOKEN_PATH / --token-path) "
                "and authenticate via POST /api/auth/login (sets an HttpOnly hcc_session cookie) "
                "or Authorization: Bearer <token>. When [web].tailscale_auth = true behind a "
                "trusted local Tailscale Serve proxy, matching Tailscale-User-Login headers "
                "also authenticate."
            ),
        },
        "paths": paths,
        "components": {
            "securitySchemes": {
                "bearerAuth": {"type": "http", "scheme": "bearer"},
                "sessionCookie": {
                    "type": "apiKey",
                    "in": "cookie",
                    "name": "hcc_session",
                },
            }
        },
    }
