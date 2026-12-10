"""Stdlib HTTP captive portal served while the setup Wi-Fi hotspot is active.

Enforces strict offline CSP (``Content-Security-Policy: default-src 'self'``),
OS captive-portal detection (RFC 8908 ``/api/captive-portal`` plus 302 redirects
for Apple, Android, Windows, and Firefox probes and foreign ``Host`` headers),
CSRF protection via ``X-Netsetup: 1`` + same-origin check, and the security
invariant that existing Studio Access settings can never be modified over the
setup hotspot.
"""

from __future__ import annotations

import contextlib
import ipaddress
import json
import logging
import threading
from collections.abc import Callable
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit

from laserstation.netsetup.config import NetsetupConfig
from laserstation.netsetup.nm import (
    MAX_STUDIO_PASSWORD_CHARS,
    MIN_STUDIO_PASSWORD_CHARS,
    ScannedNetwork,
)

STATIC_DIR = Path(__file__).with_name("static")
MAX_BODY_BYTES = 16_384
MAX_DRAIN_BYTES = 65_536
DRAIN_TIMEOUT_S = 0.2
MAX_CONCURRENT_REQUESTS = 16
REQUEST_TIMEOUT_S = 15.0

CSP_HEADER = "default-src 'self'"
CAPTIVE_CONTENT_TYPE = "application/captive+json"

CAPTIVE_PROBE_PATHS = frozenset(
    {
        "/hotspot-detect.html",
        "/library/test/success.html",
        "/generate_204",
        "/gen_204",
        "/connecttest.txt",
        "/ncsi.txt",
        "/redirect",
        "/canonical.html",
        "/success.txt",
    }
)

_STATIC_FILES = {
    "/static/portal.css": ("portal.css", "text/css; charset=utf-8"),
    "/static/portal.js": ("portal.js", "text/javascript; charset=utf-8"),
}

_SECURITY_HEADERS = (
    ("Content-Security-Policy", CSP_HEADER),
    ("X-Content-Type-Options", "nosniff"),
    ("X-Frame-Options", "DENY"),
    ("Cache-Control", "no-store"),
    ("Referrer-Policy", "no-referrer"),
)

_LOG = logging.getLogger("laserstation.netsetup.portal")


@dataclass(frozen=True)
class ConnectRequest:
    ssid: str
    wifi_password: str
    auth_mode: Literal["none", "password"] | None
    studio_password: str


@dataclass(frozen=True)
class PortalSnapshot:
    networks: tuple[ScannedNetwork, ...]
    studio_configured: bool
    connecting: bool = False
    connecting_ssid: str | None = None
    last_error: str = ""


class PortalError(Exception):
    """HTTP error raised by ``PortalApp`` with a status code and plain-text sentence."""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.message = message


class PortalApp:
    """Protocol-agnostic captive portal logic, decoupled from ``http.server``."""

    def __init__(
        self,
        config: NetsetupConfig,
        *,
        get_snapshot: Callable[[], PortalSnapshot],
        on_rescan: Callable[[], list[ScannedNetwork]],
        on_connect: Callable[[ConnectRequest], bool],
    ) -> None:
        self._config = config
        self._get_snapshot = get_snapshot
        self._on_rescan = on_rescan
        self._on_connect = on_connect

    @property
    def config(self) -> NetsetupConfig:
        return self._config

    @property
    def portal_root_url(self) -> str:
        return f"{self._config.portal_url}/"

    def is_local_host(self, host_header: str | None) -> bool:
        """Whether ``Host`` names this portal rather than an intercepted internet host."""
        if not host_header:
            return True
        parsed = _split_host(host_header)
        if parsed is None:
            return False
        host, _ = parsed
        allowed = {
            self._config.portal_ip.lower(),
            "127.0.0.1",
            "localhost",
            "::1",
            f"{self._config.effective_hostname.lower()}.local",
        }
        return host in allowed

    def captive_portal_document(self) -> dict[str, object]:
        return {
            "captive": True,
            "user-portal-url": self.portal_root_url,
        }

    def status_document(self) -> dict[str, object]:
        snap = self._get_snapshot()
        return {
            "hotspot_ssid": self._config.hotspot_ssid,
            "portal_ip": self._config.portal_ip,
            "portal_url": self._config.portal_url,
            "hostname": self._config.effective_hostname,
            "lan_url": self._config.lan_url,
            "studio_configured": snap.studio_configured,
            "connecting": snap.connecting,
            "connecting_ssid": snap.connecting_ssid,
            "last_error": snap.last_error,
            "networks": [_serialize_network(net) for net in snap.networks],
        }

    def rescan(self) -> dict[str, object]:
        networks = self._on_rescan()
        return {
            "ok": True,
            "networks": [_serialize_network(net) for net in networks],
        }

    def submit_connect(self, payload: object) -> dict[str, object]:
        if not isinstance(payload, dict):
            raise PortalError(400, "Request body must be a JSON object.")

        ssid = payload.get("ssid")
        if type(ssid) is not str:
            raise PortalError(400, "Choose or enter a Wi-Fi network name.")
        ssid = ssid.strip()
        encoded_ssid = ssid.encode("utf-8")
        if not (1 <= len(encoded_ssid) <= 32) or any(ch in ssid for ch in ("\x00", "\r", "\n")):
            raise PortalError(400, "Wi-Fi network name must be 1 to 32 UTF-8 bytes.")
        if ssid == self._config.hotspot_ssid:
            raise PortalError(400, "Choose your home or shop Wi-Fi, not the setup hotspot itself.")

        wifi_password = payload.get("password", "")
        if wifi_password is None:
            wifi_password = ""
        if (
            type(wifi_password) is not str
            or len(wifi_password) > 128
            or any(ch in wifi_password for ch in ("\x00", "\r", "\n"))
        ):
            raise PortalError(400, "Wi-Fi password must be plain single-line text.")

        snap = self._get_snapshot()
        raw_auth_mode = payload.get("auth_mode")
        raw_studio_pw = payload.get("studio_password")

        auth_mode: Literal["none", "password"] | None = None
        studio_password = ""

        if snap.studio_configured:
            if raw_auth_mode not in (None, "") or raw_studio_pw not in (None, ""):
                raise PortalError(
                    403,
                    "Studio access is already configured and cannot be changed "
                    "from the setup hotspot.",
                )
        else:
            if raw_auth_mode not in ("none", "password"):
                raise PortalError(
                    400, "Choose whether the studio uses no password or a studio password."
                )
            auth_mode = raw_auth_mode
            if auth_mode == "password":
                if type(raw_studio_pw) is not str:
                    raise PortalError(
                        400,
                        f"Studio password needs at least {MIN_STUDIO_PASSWORD_CHARS} characters.",
                    )
                if len(raw_studio_pw) < MIN_STUDIO_PASSWORD_CHARS:
                    raise PortalError(
                        400,
                        f"Studio password needs at least {MIN_STUDIO_PASSWORD_CHARS} characters.",
                    )
                if len(raw_studio_pw) > MAX_STUDIO_PASSWORD_CHARS or any(
                    ch in raw_studio_pw for ch in ("\x00", "\r", "\n")
                ):
                    raise PortalError(400, "Studio password must be single-line text.")
                studio_password = raw_studio_pw
            else:
                studio_password = ""

        req = ConnectRequest(
            ssid=ssid,
            wifi_password=wifi_password,
            auth_mode=auth_mode,
            studio_password=studio_password,
        )
        accepted = self._on_connect(req)
        if not accepted:
            raise PortalError(409, "Already connecting to Wi-Fi. Please wait a moment.")

        return {
            "ok": True,
            "ssid": ssid,
            "lan_url": self._config.lan_url,
        }


class _PortalHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True
    request_queue_size = 16

    def __init__(
        self,
        server_address: tuple[str, int],
        app: PortalApp,
        static_dir: Path = STATIC_DIR,
    ) -> None:
        self.app = app
        self.static_dir = static_dir
        self.semaphore = threading.BoundedSemaphore(MAX_CONCURRENT_REQUESTS)
        super().__init__(server_address, _PortalHandler)


class _PortalHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.0"
    server: _PortalHTTPServer

    def setup(self) -> None:
        super().setup()
        self.connection.settimeout(REQUEST_TIMEOUT_S)

    def log_message(self, format: str, *args: Any) -> None:
        _LOG.debug("portal: " + format, *args)

    def do_HEAD(self) -> None:
        self._handle_read(send_body=False)

    def do_GET(self) -> None:
        self._handle_read(send_body=True)

    def do_POST(self) -> None:
        if not self.server.semaphore.acquire(blocking=False):
            self._drain_body()
            self._send_json(503, {"error": "Portal is busy. Try again in a moment."})
            return
        try:
            self._dispatch_post()
        finally:
            self.server.semaphore.release()

    def _handle_read(self, *, send_body: bool) -> None:
        if not self.server.semaphore.acquire(blocking=False):
            self._send_text(503, "Portal is busy.", send_body=send_body)
            return
        try:
            self._dispatch_get(send_body=send_body)
        finally:
            self.server.semaphore.release()

    def _dispatch_get(self, *, send_body: bool) -> None:
        app = self.server.app
        path = urlsplit(self.path).path
        host = self.headers.get("Host")

        if not app.is_local_host(host) or path.lower() in CAPTIVE_PROBE_PATHS:
            self._send_redirect(app.portal_root_url, send_body=send_body)
            return

        if path == "/api/captive-portal":
            self._send_json(
                200,
                app.captive_portal_document(),
                content_type=CAPTIVE_CONTENT_TYPE,
                send_body=send_body,
            )
            return

        if path == "/api/status":
            self._send_json(200, app.status_document(), send_body=send_body)
            return

        if path == "/":
            self._send_static("portal.html", "text/html; charset=utf-8", send_body=send_body)
            return

        static = _STATIC_FILES.get(path)
        if static is not None:
            filename, content_type = static
            self._send_static(filename, content_type, send_body=send_body)
            return

        if path.startswith("/api/"):
            self._send_json(404, {"error": "Not found."}, send_body=send_body)
        else:
            self._send_text(404, "Not found.", send_body=send_body)

    def _dispatch_post(self) -> None:
        app = self.server.app
        path = urlsplit(self.path).path
        host = self.headers.get("Host")

        if not app.is_local_host(host):
            self._drain_body()
            self._send_json(403, {"error": "Requests must target the setup portal directly."})
            return

        if (self.headers.get("X-Netsetup") or "").strip() != "1":
            self._drain_body()
            self._send_json(403, {"error": "Missing X-Netsetup header."})
            return

        if not _origin_matches_host(self.headers.get("Origin"), host):
            self._drain_body()
            self._send_json(403, {"error": "Cross-origin requests are not allowed."})
            return

        if path == "/api/rescan":
            self._drain_body()
            try:
                body = app.rescan()
            except PortalError as exc:
                self._send_json(exc.status, {"error": exc.message})
                return
            except Exception:
                _LOG.exception("Wi-Fi rescan failed")
                self._send_json(500, {"error": "Wi-Fi scan failed."})
                return
            self._send_json(200, body)
            return

        if path == "/api/connect":
            try:
                raw = self._read_body()
            except PortalError as exc:
                self._drain_body()
                self._send_json(exc.status, {"error": exc.message})
                return
            try:
                payload = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, ValueError):
                self._send_json(400, {"error": "Request body must be valid UTF-8 JSON."})
                return
            try:
                answer = app.submit_connect(payload)
            except PortalError as exc:
                self._send_json(exc.status, {"error": exc.message})
                return
            self._send_json(202, answer)
            return

        self._drain_body()
        self._send_json(404, {"error": "Not found."})

    def _drain_body(self) -> None:
        """Consume small unread request bodies before closing so clients see the HTTP error."""
        length_header = self.headers.get("Content-Length")
        if length_header is None:
            return
        try:
            remaining = int(length_header.strip())
        except ValueError:
            return
        if remaining <= 0 or remaining > MAX_DRAIN_BYTES:
            return
        previous = self.connection.gettimeout()
        try:
            self.connection.settimeout(DRAIN_TIMEOUT_S)
            while remaining > 0:
                chunk = self.rfile.read(min(remaining, 8192))
                if not chunk:
                    break
                remaining -= len(chunk)
        except (TimeoutError, OSError):
            pass
        finally:
            with contextlib.suppress(OSError):
                self.connection.settimeout(previous)

    def _read_body(self) -> bytes:
        length_header = self.headers.get("Content-Length")
        if length_header is None:
            raise PortalError(400, "Missing Content-Length header.")
        try:
            length = int(length_header.strip())
        except ValueError:
            raise PortalError(400, "Invalid Content-Length header.") from None
        if length < 0:
            raise PortalError(400, "Invalid Content-Length header.")
        if length > MAX_BODY_BYTES:
            raise PortalError(413, "Request body is too large.")
        if length == 0:
            return b""
        data = self.rfile.read(length)
        if len(data) != length:
            raise PortalError(400, "Incomplete request body.")
        return data

    def _send_static(self, filename: str, content_type: str, *, send_body: bool) -> None:
        target = self.server.static_dir / filename
        try:
            data = target.read_bytes()
        except OSError:
            self._send_text(404, "Not found.", send_body=send_body)
            return
        self._send_bytes(200, data, content_type, send_body=send_body)

    def _send_redirect(self, location: str, *, send_body: bool) -> None:
        body = f"Redirecting to {location}\n".encode()
        self.send_response(302)
        self._write_security_headers()
        self.send_header("Location", location)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if send_body:
            self._write_body(body)

    def _send_json(
        self,
        status: int,
        payload: dict[str, object],
        *,
        content_type: str = "application/json; charset=utf-8",
        send_body: bool = True,
    ) -> None:
        data = json.dumps(payload, ensure_ascii=True, separators=(",", ":")).encode("utf-8")
        self._send_bytes(status, data, content_type, send_body=send_body)

    def _send_text(self, status: int, text: str, *, send_body: bool = True) -> None:
        self._send_bytes(
            status, text.encode("utf-8"), "text/plain; charset=utf-8", send_body=send_body
        )

    def _send_bytes(
        self, status: int, data: bytes, content_type: str, *, send_body: bool = True
    ) -> None:
        self.send_response(status)
        self._write_security_headers()
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        if send_body:
            self._write_body(data)

    def _write_security_headers(self) -> None:
        for name, value in _SECURITY_HEADERS:
            self.send_header(name, value)

    def _write_body(self, data: bytes) -> None:
        with contextlib.suppress(TimeoutError, BrokenPipeError, ConnectionResetError, OSError):
            self.wfile.write(data)


class PortalServerHandle:
    """Background thread wrapper for the captive portal HTTP server."""

    def __init__(
        self,
        app: PortalApp,
        *,
        bind_host: str = "0.0.0.0",
        port: int | None = None,
        static_dir: Path = STATIC_DIR,
    ) -> None:
        listen_port = app.config.listen_port if port is None else port
        self._server = _PortalHTTPServer((bind_host, listen_port), app, static_dir=static_dir)
        self._thread: threading.Thread | None = None

    @property
    def server_port(self) -> int:
        return int(self._server.server_address[1])

    @property
    def server_host(self) -> str:
        return str(self._server.server_address[0])

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._thread = threading.Thread(
            target=self._server.serve_forever,
            kwargs={"poll_interval": 0.2},
            name="netsetup-portal",
            daemon=True,
        )
        self._thread.start()

    def stop(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        if self._thread is not None:
            self._thread.join(timeout=5.0)
            self._thread = None


def _serialize_network(net: ScannedNetwork) -> dict[str, object]:
    return {
        "ssid": net.ssid,
        "signal": net.signal,
        "security": net.security,
        "secured": net.secured,
    }


def _split_host(value: str | None) -> tuple[str, int | None] | None:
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
    port: int | None = None
    if rest:
        if not rest.startswith(":") or not rest[1:].isdigit():
            return None
        port = int(rest[1:])
        if not (1 <= port <= 65535):
            return None
    host = host.lower().rstrip(".")
    return (host, port) if host else None


def _origin_matches_host(origin: str | None, host_header: str | None) -> bool:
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
    return (parts.hostname.lower().rstrip("."), origin_port or 80) == (host[0], host[1] or 80)
