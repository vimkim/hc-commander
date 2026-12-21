"""OpenAPI 3.1.0 specification builder for hcc-web."""

from __future__ import annotations

from typing import Any

__all__ = ["PUBLIC_API_ROUTES", "build_openapi_spec"]

PUBLIC_API_ROUTES: tuple[tuple[str, str, str], ...] = (
    ("GET", "/healthz", "Health check"),
    ("GET", "/api/status", "Daemon and core status summary"),
    ("GET", "/api/terminals", "Live terminals with state overlays and plugin badges"),
    ("GET", "/api/terminals/{key}/screen", "Read current screen and scrollback for a terminal"),
    ("POST", "/api/terminals/{key}/send", "Queue text input for a terminal"),
    ("POST", "/api/terminals/{key}/keys", "Queue named key presses for a terminal"),
    ("GET", "/api/decisions", "Sticky decisions list"),
    ("GET", "/api/commands", "Brokered operator command queue"),
    ("GET", "/api/audit", "Recent audit log entries"),
    ("GET", "/api/plugins", "Loaded plugins and diagnostics"),
    ("GET", "/api/auth/status", "Current authentication state and write-token lookup hint"),
    ("POST", "/api/auth/login", "Authenticate with write token and set session cookie"),
    ("POST", "/api/auth/logout", "Clear session cookie"),
    ("POST", "/api/decisions/{id}/act", "Queue an action for a sticky decision"),
    ("POST", "/api/terminals/{key}/pause", "Queue pause for a terminal"),
    ("POST", "/api/terminals/{key}/resume", "Queue resume for a terminal"),
    ("POST", "/api/commands/{id}/cancel", "Cancel a pending operator command"),
)


def build_openapi_spec(version: str = "0.1.0") -> dict[str, Any]:
    """Return an OpenAPI 3.1.0 document covering every public API route."""
    paths: dict[str, dict[str, Any]] = {}
    auth_required_paths = {
        "/api/decisions/{id}/act",
        "/api/terminals/{key}/send",
        "/api/terminals/{key}/keys",
        "/api/terminals/{key}/pause",
        "/api/terminals/{key}/resume",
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

        if route == "/api/decisions":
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
                                },
                                "message": {"type": "string"},
                            },
                        }
                    }
                },
            }
        elif route == "/api/terminals/{key}/screen":
            op.setdefault("parameters", []).append(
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
                                    "maxItems": 20,
                                },
                                "expected_group": {"type": "string"},
                            },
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
                "Read-only status API and token-authenticated operator command queue "
                "for hc-commander. Read the 0600 write token on the hcc-web host "
                "(~/.config/hc-commander/web-token, or HCC_WEB_TOKEN_PATH / --token-path) "
                "and authenticate via POST /api/auth/login (sets an HttpOnly hcc_session cookie) "
                "or Authorization: Bearer <token>."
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
