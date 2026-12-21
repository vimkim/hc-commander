"""VAPID Web Push (RFC 8291 / 8188 / 8292) key management and sender for hcc-web."""

from __future__ import annotations

import base64
import json
import os
import struct
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlsplit

from hc_commander.domain.models import NotificationEvent
from hc_commander.store.repo import StateRepo

try:
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    from cryptography.hazmat.primitives.kdf.hkdf import HKDF

    _HAS_CRYPTO = True
except ImportError:  # pragma: no cover - optional fail-open guard
    _HAS_CRYPTO = False

__all__ = [
    "VapidKeys",
    "push_available",
    "default_vapid_path",
    "ensure_vapid_keys",
    "encrypt_webpush_aes128gcm",
    "build_vapid_auth_header",
    "send_webpush",
    "dispatch_webpush_notifications",
]


@dataclass(frozen=True)
class VapidKeys:
    """Persisted P-256 VAPID keypair and subject."""

    private_key_pem: str
    public_key_b64url: str
    subject: str = "mailto:hcc-web@localhost"


def push_available() -> bool:
    """Return True when cryptography primitives for Web Push are installed."""
    return _HAS_CRYPTO


def default_vapid_path() -> Path:
    override = os.environ.get("HCC_VAPID_PATH")
    if override:
        return Path(override).expanduser()
    xdg = os.environ.get("XDG_CONFIG_HOME")
    base = Path(xdg).expanduser() if xdg else Path.home() / ".config"
    return base / "hc-commander" / "vapid.json"


def _b64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64url_decode(text: str) -> bytes:
    cleaned = text.strip()
    pad = "=" * ((4 - (len(cleaned) % 4)) % 4)
    return base64.urlsafe_b64decode(cleaned + pad)


def ensure_vapid_keys(
    path: Path | None = None,
    *,
    subject: str = "mailto:hcc-web@localhost",
) -> VapidKeys:
    """Load the 0600 VAPID keypair or generate a new P-256 keypair."""
    if not _HAS_CRYPTO:
        raise RuntimeError("cryptography is required for VAPID Web Push")
    target = path if path is not None else default_vapid_path()
    if target.exists():
        try:
            raw = json.loads(target.read_text(encoding="utf-8"))
            priv = str(raw.get("private_key_pem", ""))
            pub = str(raw.get("public_key_b64url", ""))
            subj = str(raw.get("subject", subject) or subject)
            if priv and pub:
                serialization.load_pem_private_key(priv.encode("utf-8"), password=None)
                return VapidKeys(private_key_pem=priv, public_key_b64url=pub, subject=subj)
        except Exception:
            pass

    key = ec.generate_private_key(ec.SECP256R1())
    priv_pem = key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode("utf-8")
    pub_raw = key.public_key().public_bytes(
        encoding=serialization.Encoding.X962,
        format=serialization.PublicFormat.UncompressedPoint,
    )
    pub_b64 = _b64url_encode(pub_raw)
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(
        {
            "private_key_pem": priv_pem,
            "public_key_b64url": pub_b64,
            "subject": subject,
        },
        indent=2,
    )
    fd = os.open(str(target), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, (payload + "\n").encode("utf-8"))
    finally:
        os.close(fd)
    try:
        os.chmod(target, 0o600)
    except OSError:
        pass
    return VapidKeys(private_key_pem=priv_pem, public_key_b64url=pub_b64, subject=subject)


def encrypt_webpush_aes128gcm(
    plaintext: bytes,
    p256dh_b64url: str,
    auth_b64url: str,
) -> bytes:
    """Encrypt a Web Push payload per RFC 8291 and RFC 8188 (aes128gcm)."""
    if not _HAS_CRYPTO:
        raise RuntimeError("cryptography is required for Web Push encryption")
    ua_pub_bytes = _b64url_decode(p256dh_b64url)
    auth_secret = _b64url_decode(auth_b64url)
    if len(ua_pub_bytes) != 65 or ua_pub_bytes[0] != 0x04:
        raise ValueError("invalid subscription p256dh public key")
    if len(auth_secret) < 12:
        raise ValueError("invalid subscription auth secret")

    ua_public = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), ua_pub_bytes)
    as_private = ec.generate_private_key(ec.SECP256R1())
    as_pub_bytes = as_private.public_key().public_bytes(
        encoding=serialization.Encoding.X962,
        format=serialization.PublicFormat.UncompressedPoint,
    )
    shared_secret = as_private.exchange(ec.ECDH(), ua_public)
    salt = os.urandom(16)

    ikm = HKDF(
        algorithm=hashes.SHA256(),
        length=32,
        salt=auth_secret,
        info=b"WebPush: info\x00" + ua_pub_bytes + as_pub_bytes,
    ).derive(shared_secret)
    cek = HKDF(
        algorithm=hashes.SHA256(),
        length=16,
        salt=salt,
        info=b"Content-Encoding: aes128gcm\x00",
    ).derive(ikm)
    nonce = HKDF(
        algorithm=hashes.SHA256(),
        length=12,
        salt=salt,
        info=b"Content-Encoding: nonce\x00",
    ).derive(ikm)

    ciphertext = AESGCM(cek).encrypt(nonce, plaintext + b"\x02", None)
    header = salt + struct.pack("!IB", 4096, len(as_pub_bytes)) + as_pub_bytes
    return header + ciphertext


def build_vapid_auth_header(
    endpoint: str,
    vapid: VapidKeys,
    *,
    ttl: int = 43200,
    now_epoch: int | None = None,
) -> str:
    """Build RFC 8292 Authorization: vapid t=<jwt>, k=<pub> header."""
    if not _HAS_CRYPTO:
        raise RuntimeError("cryptography is required for VAPID signing")
    parsed = urlsplit(endpoint)
    if not parsed.scheme or not parsed.netloc:
        raise ValueError("invalid push endpoint URL")
    aud = f"{parsed.scheme}://{parsed.netloc}"
    now = int(time.time()) if now_epoch is None else now_epoch
    header_b64 = _b64url_encode(
        json.dumps({"typ": "JWT", "alg": "ES256"}, separators=(",", ":")).encode("utf-8")
    )
    claims_b64 = _b64url_encode(
        json.dumps(
            {"aud": aud, "exp": now + ttl, "sub": vapid.subject},
            separators=(",", ":"),
        ).encode("utf-8")
    )
    signing_input = f"{header_b64}.{claims_b64}".encode("ascii")
    priv_key = serialization.load_pem_private_key(
        vapid.private_key_pem.encode("utf-8"), password=None
    )
    assert isinstance(priv_key, ec.EllipticCurvePrivateKey)
    der_sig = priv_key.sign(signing_input, ec.ECDSA(hashes.SHA256()))
    r_val, s_val = decode_dss_signature(der_sig)
    raw_sig = r_val.to_bytes(32, "big") + s_val.to_bytes(32, "big")
    jwt = f"{header_b64}.{claims_b64}.{_b64url_encode(raw_sig)}"
    return f"vapid t={jwt}, k={vapid.public_key_b64url}"


def send_webpush(
    endpoint: str,
    p256dh: str,
    auth: str,
    payload: dict[str, Any],
    vapid: VapidKeys,
    *,
    timeout: float = 10.0,
    ttl: int = 3600,
) -> tuple[bool, int, str]:
    """Encrypt and POST one Web Push notification to a browser push endpoint."""
    plaintext = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    body = encrypt_webpush_aes128gcm(plaintext, p256dh, auth)
    auth_header = build_vapid_auth_header(endpoint, vapid)
    req = urllib.request.Request(
        endpoint,
        data=body,
        headers={
            "Content-Type": "application/octet-stream",
            "Content-Encoding": "aes128gcm",
            "TTL": str(ttl),
            "Urgency": "high",
            "Authorization": auth_header,
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return True, int(resp.status), ""
    except urllib.error.HTTPError as exc:
        return False, int(exc.code), str(exc.reason or exc)
    except (urllib.error.URLError, OSError, TimeoutError) as exc:
        return False, 0, f"{type(exc).__name__}: {exc}"


def dispatch_webpush_notifications(
    repo: StateRepo | None,
    event: NotificationEvent,
    *,
    vapid_path: Path | None = None,
) -> list[str]:
    """Fail-open Web Push fan-out for all stored browser subscriptions."""
    if repo is None or repo.readonly or not _HAS_CRYPTO:
        return []
    subs = repo.list_push_subscriptions()
    if not subs:
        return []
    warnings: list[str] = []
    try:
        vapid = ensure_vapid_keys(vapid_path)
    except Exception as exc:
        return [f"webpush:vapid: {type(exc).__name__}: {exc}"]

    tkey = event.terminal_key or ""
    url = f"/?terminal={quote(tkey, safe='')}" if tkey else "/"
    payload = {
        "title": event.title,
        "body": event.summary,
        "tag": event.dedupe_key or event.kind,
        "terminalKey": tkey,
        "url": url,
    }
    for sub in subs:
        endpoint = str(sub.get("endpoint", ""))
        ok, status, err = send_webpush(
            endpoint,
            str(sub.get("p256dh", "")),
            str(sub.get("auth", "")),
            payload,
            vapid,
        )
        if ok:
            continue
        if status in (404, 410):
            try:
                repo.delete_push_subscription(endpoint)
            except Exception:
                pass
            continue
        msg = f"HTTP {status}: {err}" if status else err
        try:
            repo.mark_push_error(endpoint, msg)
        except Exception:
            pass
        warnings.append(f"webpush:{endpoint[:40]}: {msg}")
    return warnings
