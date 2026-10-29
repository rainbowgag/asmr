"""Password hashing, secret encryption, token helpers, and outbound URL checks."""
from __future__ import annotations

import base64
import hashlib
import hmac
import ipaddress
import os
import re
import secrets
import socket
from functools import lru_cache
from urllib.parse import urlparse

from cryptography.fernet import Fernet, InvalidToken

from .config import get_settings

# ------------------------------------------------------------ passwords ---
_SCRYPT_N, _SCRYPT_R, _SCRYPT_P = 2 ** 15, 8, 1


def hash_password(password: str) -> str:
    salt = os.urandom(16)
    dk = hashlib.scrypt(password.encode(), salt=salt, n=_SCRYPT_N, r=_SCRYPT_R, p=_SCRYPT_P,
                        maxmem=128 * 1024 * 1024, dklen=32)
    return "scrypt$%d$%d$%d$%s$%s" % (_SCRYPT_N, _SCRYPT_R, _SCRYPT_P,
                                      base64.b64encode(salt).decode(), base64.b64encode(dk).decode())


def verify_password(password: str, stored: str) -> bool:
    try:
        algo, n, r, p, salt_b64, dk_b64 = stored.split("$")
        if algo != "scrypt":
            return False
        salt = base64.b64decode(salt_b64)
        expected = base64.b64decode(dk_b64)
        dk = hashlib.scrypt(password.encode(), salt=salt, n=int(n), r=int(r), p=int(p),
                            maxmem=128 * 1024 * 1024, dklen=len(expected))
        return hmac.compare_digest(dk, expected)
    except Exception:
        return False


def password_problems(password: str) -> list[str]:
    probs = []
    if len(password) < 12:
        probs.append("至少 12 个字符")
    classes = sum(bool(re.search(p, password)) for p in (r"[a-z]", r"[A-Z]", r"\d", r"[^A-Za-z0-9]"))
    if classes < 3:
        probs.append("至少包含大写、小写、数字、符号中的三类")
    return probs


# --------------------------------------------------------------- tokens ---
def new_token(nbytes: int = 32) -> str:
    return secrets.token_urlsafe(nbytes)


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


# ----------------------------------------------------------- encryption ---
class MasterKeyMissing(RuntimeError):
    pass


@lru_cache(maxsize=1)
def _fernet() -> Fernet:
    path = get_settings().master_key_file
    env_key = os.environ.get("MASTER_KEY")
    if env_key:
        key = env_key.strip().encode()
    elif path.exists():
        key = path.read_text().strip().encode()
    else:
        raise MasterKeyMissing(f"master key file not found: {path}")
    return Fernet(key)


def generate_master_key() -> str:
    return Fernet.generate_key().decode()


def encrypt(plaintext: str | None) -> str | None:
    if plaintext is None:
        return None
    return _fernet().encrypt(plaintext.encode()).decode()


def decrypt(ciphertext: str | None) -> str | None:
    if not ciphertext:
        return None
    try:
        return _fernet().decrypt(ciphertext.encode()).decode()
    except InvalidToken as e:
        raise MasterKeyMissing("cannot decrypt secret: master key changed?") from e


def mask(value: str | None, keep: int = 4) -> str:
    if not value:
        return ""
    if len(value) <= keep * 2:
        return "*" * len(value)
    return value[:keep] + "…" + value[-keep:]


# Whole match is a secret.
_SECRET_WHOLE = [
    re.compile(r"sk-[A-Za-z0-9_\-]{8,}"),
    re.compile(r"ya29\.[A-Za-z0-9_\-\.]+"),
    re.compile(r"1//[A-Za-z0-9_\-]{10,}"),
]
# Group 1 is a label to keep; what follows it is the secret.
_SECRET_AFTER_LABEL = [
    re.compile(r"(?i)(authorization:\s*bearer\s+)[^\s\"']+"),
    re.compile(r"(?i)((?:sessionid|sessionid_ss|sid_tt|sid_guard|ttwid|passport_csrf_token|odin_tt|uid_tt|msToken)=)[^;\s\"']+"),
    re.compile(r"(?i)(upload_id=)[^&\s\"']+"),
    re.compile(r"(?i)(api[_-]?key[\"']?\s*[:=]\s*[\"']?)[^\s\"',}]+"),
    re.compile(r"(?i)(password[\"']?\s*[:=]\s*[\"']?)[^\s\"',}]+"),
    re.compile(r"(?i)(refresh_token[\"']?\s*[:=]\s*[\"']?)[^\s\"',}]+"),
]


def redact(text: str | None) -> str:
    """Remove secrets from text destined for logs, the UI or e-mail."""
    if not text:
        return ""
    out = str(text)
    for pat in _SECRET_WHOLE:
        out = pat.sub("[REDACTED]", out)
    for pat in _SECRET_AFTER_LABEL:
        out = pat.sub(lambda m: m.group(1) + "[REDACTED]", out)
    return out


# ------------------------------------------------------ outbound URLs ---
class UnsafeURL(ValueError):
    pass


def _is_public_ip(ip: str) -> bool:
    a = ipaddress.ip_address(ip)
    return not (a.is_private or a.is_loopback or a.is_link_local or a.is_multicast
                or a.is_reserved or a.is_unspecified or (a.version == 6 and a.ipv4_mapped
                                                          and not _is_public_ip(str(a.ipv4_mapped))))


def check_public_url(url: str, allowed_schemes: tuple[str, ...] = ("https",),
                     allowed_hosts: tuple[str, ...] | None = None, resolve: bool = True) -> str:
    """Reject URLs that point at internal networks or cloud metadata endpoints."""
    p = urlparse(url)
    if p.scheme not in allowed_schemes:
        raise UnsafeURL(f"scheme {p.scheme!r} not allowed")
    host = (p.hostname or "").lower()
    if not host:
        raise UnsafeURL("missing host")
    if p.username or p.password:
        raise UnsafeURL("credentials in URL not allowed")
    if allowed_hosts is not None and not any(host == h or host.endswith("." + h) for h in allowed_hosts):
        raise UnsafeURL(f"host {host} not allowed")
    if host in ("localhost", "metadata.google.internal") or host.endswith(".internal"):
        raise UnsafeURL("internal host")
    try:
        ipaddress.ip_address(host)
        literal = True
    except ValueError:
        literal = False
    if literal and not _is_public_ip(host):
        raise UnsafeURL("non-public address")
    if resolve and not literal:
        try:
            infos = socket.getaddrinfo(host, p.port or (443 if p.scheme == "https" else 80))
        except socket.gaierror as e:
            raise UnsafeURL(f"cannot resolve {host}") from e
        for info in infos:
            if not _is_public_ip(info[4][0]):
                raise UnsafeURL(f"{host} resolves to a non-public address")
    return url
