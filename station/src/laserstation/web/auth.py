"""The web page's password, its sessions, and the checks every request passes.

- **Optional studio password**, kept as a salted scrypt hash in the page's own database. The owner
  picks passwordless LAN access or a password on first boot (or over SSH with ``webd set-password``
  / ``webd clear-password``), and can change or toggle it later in Setup once signed in.
- **Sessions** live in memory: a random token in an ``HttpOnly; SameSite=Strict`` cookie, kept
  here only as its SHA-256. They end after a week unused or a month in all, and when the
  service restarts.
- **Logins are throttled** for everyone at once (the home network is one place): five wrong
  passwords within a minute lock logins for a minute.
- **The Host header must name this page**: an IP address, ``localhost``, a name ending in
  ``.local`` (mDNS, which no web site elsewhere can point at the Pi), or a name the owner listed.
  A web page elsewhere that resolves its own name to the Pi (DNS rebinding) is refused.
- **A request that changes something must come from this page**: its ``Origin``, when the
  browser sends one, must be this page's own scheme, host and port.
"""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
import re
import secrets
import threading
import time
from collections import deque
from collections.abc import Callable, Iterable
from urllib.parse import urlsplit

MIN_PASSWORD_CHARS = 8
MAX_PASSWORD_CHARS = 1024
_SCRYPT_N, _SCRYPT_R, _SCRYPT_P = 16384, 8, 1
_SCRYPT_MAXMEM = 64 * 1024 * 1024
_LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
_HOST_NAME = re.compile(rf"{_LABEL}(?:\.{_LABEL})*")
_PORT = re.compile(r"[0-9]{1,5}")


# --------------------------------------------------------------------------- the password


def password_problem(password: str) -> str | None:
    """Why ``password`` cannot be used, in one sentence, or None."""
    if len(password) < MIN_PASSWORD_CHARS:
        return f"A password needs at least {MIN_PASSWORD_CHARS} characters."
    if len(password) > MAX_PASSWORD_CHARS:
        return f"A password may have at most {MAX_PASSWORD_CHARS:,} characters."
    return None


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = _scrypt(password, salt, _SCRYPT_N, _SCRYPT_R, _SCRYPT_P)
    return f"scrypt${_SCRYPT_N}${_SCRYPT_R}${_SCRYPT_P}${salt.hex()}${digest.hex()}"


def verify_password(password: str, stored: str) -> bool:
    """Whether ``password`` matches ``stored``; False for a hash that cannot be read."""
    parts = stored.split("$")
    if len(parts) != 6 or parts[0] != "scrypt":
        return False
    try:
        n, r, p = int(parts[1]), int(parts[2]), int(parts[3])
        salt, expected = bytes.fromhex(parts[4]), bytes.fromhex(parts[5])
    except ValueError:
        return False
    if not (2 <= n <= 2**20 and 1 <= r <= 32 and 1 <= p <= 16 and salt and expected):
        return False
    try:
        digest = _scrypt(password, salt, n, r, p, length=len(expected))
    except (ValueError, MemoryError):
        return False
    return hmac.compare_digest(digest, expected)


def _scrypt(password: str, salt: bytes, n: int, r: int, p: int, *, length: int = 32) -> bytes:
    return hashlib.scrypt(
        password.encode("utf-8"), salt=salt, n=n, r=r, p=p, dklen=length, maxmem=_SCRYPT_MAXMEM
    )


# ------------------------------------------------------------------------------ sessions


class Sessions:
    """Session tokens in memory, kept by their SHA-256. Safe to use from several threads."""

    def __init__(
        self,
        *,
        clock: Callable[[], float] = time.monotonic,
        idle_s: float = 7 * 86400.0,
        max_age_s: float = 30 * 86400.0,
        max_sessions: int = 100,
    ) -> None:
        self._clock = clock
        self._idle_s = idle_s
        self._max_age_s = max_age_s
        self._max_sessions = max_sessions
        self._lock = threading.Lock()
        self._known: dict[str, tuple[float, float]] = {}
        """key -> (made at, last used at)"""

    def new(self) -> str:
        token = secrets.token_urlsafe(32)
        now = self._clock()
        with self._lock:
            while len(self._known) >= self._max_sessions:
                stalest = min(self._known, key=lambda key: self._known[key][1])
                del self._known[stalest]
            self._known[_key(token)] = (now, now)
        return token

    def valid(self, token: str | None) -> bool:
        """Whether ``token`` is a live session; using it counts as activity."""
        if not token:
            return False
        key, now = _key(token), self._clock()
        with self._lock:
            entry = self._known.get(key)
            if entry is None:
                return False
            made, used = entry
            if now - made > self._max_age_s or now - used > self._idle_s:
                del self._known[key]
                return False
            self._known[key] = (made, now)
            return True

    def drop(self, token: str | None) -> None:
        if token:
            with self._lock:
                self._known.pop(_key(token), None)

    def clear(self) -> None:
        """Invalidate every active session."""
        with self._lock:
            self._known.clear()


def _key(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8", "replace")).hexdigest()


class LoginThrottle:
    """Five wrong passwords within a minute lock logins, for everyone, for a minute."""

    def __init__(
        self,
        *,
        clock: Callable[[], float] = time.monotonic,
        max_failures: int = 5,
        window_s: float = 60.0,
        lock_s: float = 60.0,
    ) -> None:
        self._clock = clock
        self._max_failures = max_failures
        self._window_s = window_s
        self._lock_s = lock_s
        self._failures: deque[float] = deque()
        self._locked_until = -float("inf")
        self._lock = threading.Lock()

    def allowed(self) -> bool:
        with self._lock:
            return self._clock() >= self._locked_until

    def failed(self) -> None:
        now = self._clock()
        with self._lock:
            while self._failures and now - self._failures[0] >= self._window_s:
                self._failures.popleft()
            self._failures.append(now)
            if len(self._failures) >= self._max_failures:
                self._locked_until = now + self._lock_s
                self._failures.clear()

    def succeeded(self) -> None:
        with self._lock:
            self._failures.clear()


# ------------------------------------------------------------------------ request checks


def host_allowed(host_header: str | None, extra: Iterable[str]) -> bool:
    """Whether a request's Host header names this page (see the module docstring)."""
    split = _split_host(host_header)
    if split is None:
        return False
    host = split[0]
    try:
        ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        return True
    if not _HOST_NAME.fullmatch(host):
        return False
    return host == "localhost" or (host.endswith(".local") and "." in host) or host in set(extra)


def origin_ok(origin: str | None, host_header: str | None) -> bool:
    """Whether a request's Origin, when there is one, is this page itself (plain HTTP)."""
    if origin is None:
        return True
    try:
        parts = urlsplit(origin)
        origin_port = parts.port
    except ValueError:
        return False
    if parts.scheme != "http" or not parts.hostname or parts.path or parts.query:
        return False
    host = _split_host(host_header)
    if host is None:
        return False
    return (parts.hostname.rstrip("."), origin_port or 80) == (host[0], host[1] or 80)


def _split_host(value: str | None) -> tuple[str, int | None] | None:
    """(host in lower case without brackets or a final dot, port or None), or None."""
    if not value or value != value.strip():
        return None
    if value.startswith("["):
        end = value.find("]")
        if end < 0:
            return None
        host, rest = value[1:end], value[end + 1 :]
        try:
            ipaddress.IPv6Address(host)
        except ValueError:
            return None
    elif value.count(":") > 1:
        return None
    else:
        host, _, port_text = value.partition(":")
        rest = f":{port_text}" if ":" in value else ""
    port = None
    if rest:
        if not rest.startswith(":") or not _PORT.fullmatch(rest[1:]):
            return None
        port = int(rest[1:])
        if not 1 <= port <= 65535:
            return None
    host = host.lower().rstrip(".")
    return (host, port) if host else None
