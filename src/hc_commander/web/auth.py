"""Write-token storage and HMAC cookie signing for hcc-web."""

from __future__ import annotations

import hashlib
import hmac
import os
import secrets
import shlex
from collections.abc import Mapping
from http.cookies import SimpleCookie
from pathlib import Path

__all__ = [
    "SESSION_COOKIE_NAME",
    "default_token_path",
    "format_display_token_path",
    "format_token_read_command",
    "ensure_web_token",
    "sign_session_cookie",
    "verify_session_cookie",
    "is_authorized",
]

SESSION_COOKIE_NAME = "hcc_session"
_COOKIE_MESSAGE = b"hc-commander-web-session-v1"


def default_token_path() -> Path:
    override = os.environ.get("HCC_WEB_TOKEN_PATH")
    if override:
        return Path(override).expanduser()
    xdg = os.environ.get("XDG_CONFIG_HOME")
    base = Path(xdg).expanduser() if xdg else Path.home() / ".config"
    return base / "hc-commander" / "web-token"


def format_display_token_path(path: Path) -> str:
    """Format a token path using ~ when it resides under the user's home directory."""
    expanded = path.expanduser()
    try:
        resolved = expanded.resolve(strict=False)
        home = Path.home().resolve(strict=False)
        if resolved == home:
            return "~"
        rel = resolved.relative_to(home)
        return f"~/{rel.as_posix()}"
    except (ValueError, RuntimeError, OSError):
        return str(expanded)


def format_token_read_command(display_path: str) -> str:
    """Format a shell command that prints the write token without quoting ~."""
    if display_path == "~":
        return "cat ~"
    if display_path.startswith("~/"):
        return f"cat ~/{shlex.quote(display_path[2:])}"
    return f"cat {shlex.quote(display_path)}"


def ensure_web_token(path: Path | None = None) -> str:
    """Load the persisted 0600 write token or generate a new one."""
    target = path if path is not None else default_token_path()
    if target.exists():
        token = target.read_text(encoding="utf-8").strip()
        if token:
            return token
    target.parent.mkdir(parents=True, exist_ok=True)
    token = secrets.token_urlsafe(24)
    fd = os.open(str(target), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, (token + "\n").encode("utf-8"))
    finally:
        os.close(fd)
    try:
        os.chmod(target, 0o600)
    except OSError:
        pass
    return token


def sign_session_cookie(token: str) -> str:
    """Sign a deterministic session cookie value using HMAC-SHA256."""
    return hmac.new(token.encode("utf-8"), _COOKIE_MESSAGE, hashlib.sha256).hexdigest()


def verify_session_cookie(cookie_value: str, token: str) -> bool:
    if not cookie_value or not token:
        return False
    expected = sign_session_cookie(token)
    return hmac.compare_digest(cookie_value, expected)


def verify_token(candidate: str, token: str) -> bool:
    if not candidate or not token:
        return False
    return hmac.compare_digest(candidate.strip(), token)


def _extract_bearer(headers: Mapping[str, str]) -> str:
    for key, val in headers.items():
        if key.lower() == "authorization":
            parts = val.strip().split(None, 1)
            if len(parts) == 2 and parts[0].lower() == "bearer":
                return parts[1].strip()
    return ""


def _extract_cookie(headers: Mapping[str, str]) -> str:
    raw = ""
    for key, val in headers.items():
        if key.lower() == "cookie":
            raw = val
            break
    if not raw:
        return ""
    jar = SimpleCookie()
    try:
        jar.load(raw)
    except Exception:
        return ""
    morsel = jar.get(SESSION_COOKIE_NAME)
    return morsel.value if morsel is not None else ""


def is_authorized(headers: Mapping[str, str], token: str) -> bool:
    """Return True if headers carry a valid Bearer token or signed session cookie."""
    bearer = _extract_bearer(headers)
    if bearer and verify_token(bearer, token):
        return True
    cookie_val = _extract_cookie(headers)
    if cookie_val and verify_session_cookie(cookie_val, token):
        return True
    return False
