"""Write-token storage and HMAC cookie signing for hcc-web."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
import shlex
import subprocess
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from http.cookies import SimpleCookie
from pathlib import Path

__all__ = [
    "SESSION_COOKIE_NAME",
    "AuthResult",
    "default_token_path",
    "format_display_token_path",
    "format_token_read_command",
    "ensure_web_token",
    "sign_session_cookie",
    "verify_session_cookie",
    "normalize_client_ip",
    "resolve_tailscale_owner_login",
    "authenticate_request",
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


@dataclass(frozen=True)
class AuthResult:
    """Outcome of authenticating an incoming HTTP request."""

    authenticated: bool
    method: str = ""
    actor: str = "web"
    user_login: str = ""
    user_name: str = ""


def _header_value(headers: Mapping[str, str], name: str) -> str:
    target = name.lower()
    for key, val in headers.items():
        if key.lower() == target:
            return str(val)
    return ""


def _sanitize_header_text(value: str) -> str:
    return "".join(ch for ch in value if ch.isprintable()).strip()


def normalize_client_ip(ip: str) -> str:
    """Normalize client IP address, stripping IPv4-mapped IPv6 prefix and zone ID."""
    cleaned = ip.strip()
    if "%" in cleaned:
        cleaned = cleaned.split("%", 1)[0]
    if cleaned.lower().startswith("::ffff:"):
        cleaned = cleaned[7:]
    return cleaned


def resolve_tailscale_owner_login(timeout: float = 2.0) -> str:
    """Resolve the local Tailscale node owner's LoginName (fail closed to empty string)."""
    try:
        proc = subprocess.run(
            ["tailscale", "status", "--self", "--json"],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return ""
    if proc.returncode != 0 or not proc.stdout.strip():
        return ""
    try:
        data = json.loads(proc.stdout)
    except json.JSONDecodeError:
        return ""
    self_info = data.get("Self")
    users = data.get("User")
    if not isinstance(self_info, Mapping) or not isinstance(users, Mapping):
        return ""
    uid = self_info.get("UserID")
    if uid is None:
        return ""
    user_entry = users.get(str(uid))
    if not isinstance(user_entry, Mapping):
        return ""
    login = str(user_entry.get("LoginName") or "").strip().lower()
    return login


def authenticate_request(
    headers: Mapping[str, str],
    token: str,
    *,
    client_ip: str = "",
    tailscale_auth: bool = False,
    tailscale_allowed_users: Sequence[str] = (),
    trusted_proxy_ips: Sequence[str] = ("127.0.0.1", "::1"),
) -> AuthResult:
    """Authenticate via Bearer token, signed session cookie, or trusted Tailscale proxy header."""
    bearer = _extract_bearer(headers)
    if bearer and verify_token(bearer, token):
        return AuthResult(authenticated=True, method="bearer", actor="web")

    cookie_val = _extract_cookie(headers)
    if cookie_val and verify_session_cookie(cookie_val, token):
        return AuthResult(authenticated=True, method="cookie", actor="web")

    if tailscale_auth:
        norm_ip = normalize_client_ip(client_ip)
        trusted = {normalize_client_ip(p) for p in trusted_proxy_ips if str(p).strip()}
        if norm_ip and norm_ip in trusted:
            login = _sanitize_header_text(_header_value(headers, "Tailscale-User-Login")).lower()
            allowed = {u.strip().lower() for u in tailscale_allowed_users if u.strip()}
            if login and allowed and login in allowed:
                user_name = _sanitize_header_text(_header_value(headers, "Tailscale-User-Name"))
                return AuthResult(
                    authenticated=True,
                    method="tailscale",
                    actor=f"tailscale:{login}",
                    user_login=login,
                    user_name=user_name,
                )

    return AuthResult(authenticated=False)


def is_authorized(headers: Mapping[str, str], token: str) -> bool:
    """Return True if headers carry a valid Bearer token or signed session cookie."""
    return authenticate_request(headers, token).authenticated
