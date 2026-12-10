"""Auto-hotspot state machine and atomic ``status.json`` publisher."""

from __future__ import annotations

import contextlib
import json
import logging
import os
import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal, Protocol

from laserstation._files import write_atomic
from laserstation.netsetup.config import NetsetupConfig, wifi_qr_payload
from laserstation.netsetup.nm import (
    ActiveConnection,
    AuthBackend,
    NetworkBackend,
    ScannedNetwork,
)
from laserstation.netsetup.portal import (
    ConnectRequest,
    PortalApp,
    PortalServerHandle,
    PortalSnapshot,
)

STATUS_VERSION = 1
DEFAULT_CONNECT_DELAY_S = 1.0

_LOG = logging.getLogger("laserstation.netsetup.daemon")

DaemonState = Literal["starting", "connected", "disconnected_grace", "hotspot"]


class PortalHandle(Protocol):
    def start(self) -> None: ...

    def stop(self) -> None: ...


PortalFactory = Callable[[PortalApp], PortalHandle]


def iso_now() -> str:
    """Current UTC wall time formatted as ISO-8601 ``Z``."""
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def hotspot_status_document(
    config: NetsetupConfig, *, updated_at: str | None = None
) -> dict[str, object]:
    """Build the shared ``/run/laser-netsetup/status.json`` document for hotspot mode."""
    return {
        "version": STATUS_VERSION,
        "mode": "hotspot",
        "ssid": config.hotspot_ssid,
        "hotspot_password": config.hotspot_password,
        "portal_ip": config.portal_ip,
        "portal_url": config.portal_url,
        "wifi_qr": wifi_qr_payload(config.hotspot_ssid, config.hotspot_password),
        "hostname": config.effective_hostname,
        "lan_url": config.lan_url,
        "ip4": None,
        "connection": None,
        "interface": config.wifi_interface,
        "updated_at": updated_at or iso_now(),
    }


def connected_status_document(
    config: NetsetupConfig,
    connection: ActiveConnection,
    *,
    updated_at: str | None = None,
) -> dict[str, object]:
    """Build the shared ``/run/laser-netsetup/status.json`` document for connected mode."""
    return {
        "version": STATUS_VERSION,
        "mode": "connected",
        "ssid": connection.ssid,
        "hotspot_password": "",
        "portal_ip": config.portal_ip,
        "portal_url": config.portal_url,
        "wifi_qr": "",
        "hostname": config.effective_hostname,
        "lan_url": config.lan_url,
        "ip4": connection.ip4,
        "connection": connection.connection,
        "interface": connection.interface,
        "updated_at": updated_at or iso_now(),
    }


def write_status_file(path: Path, document: dict[str, object]) -> None:
    """Atomically write ``status.json`` with mode ``0644`` inside a ``0755`` parent folder."""
    parent = path.parent
    created = not parent.exists()
    parent.mkdir(parents=True, exist_ok=True)
    if created and os.name == "posix":
        with contextlib.suppress(OSError):
            os.chmod(parent, 0o755)
    payload = (json.dumps(document, ensure_ascii=True, separators=(",", ":")) + "\n").encode(
        "utf-8"
    )
    write_atomic(path, payload, mode=0o644)


class NetsetupDaemon:
    """Monitors LAN/Wi-Fi connectivity and manages the auto-hotspot captive portal."""

    def __init__(
        self,
        config: NetsetupConfig,
        *,
        network: NetworkBackend,
        auth: AuthBackend,
        clock: Callable[[], float] = time.monotonic,
        now_iso: Callable[[], str] = iso_now,
        portal_factory: PortalFactory | None = None,
        connect_delay_s: float = DEFAULT_CONNECT_DELAY_S,
    ) -> None:
        self._config = config
        self._network = network
        self._auth = auth
        self._clock = clock
        self._now_iso = now_iso
        self._portal_factory: PortalFactory = (
            portal_factory if portal_factory is not None else self._default_portal_factory
        )
        self._connect_delay_s = max(0.0, connect_delay_s)

        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._wake = threading.Event()

        self._state: DaemonState = "starting"
        self._boot_started_at: float | None = None
        self._disconnected_at: float | None = None
        self._active_connection: ActiveConnection | None = None
        self._hotspot_active = False

        self._networks: tuple[ScannedNetwork, ...] = ()
        self._pending_connect: ConnectRequest | None = None
        self._connecting = False
        self._connecting_ssid: str | None = None
        self._last_error = ""

        self._portal_app = PortalApp(
            config,
            get_snapshot=self.portal_snapshot,
            on_rescan=self.rescan_wifi,
            on_connect=self.queue_connect,
        )
        self._portal: PortalHandle | None = None

    @property
    def state(self) -> DaemonState:
        return self._state

    @property
    def portal_app(self) -> PortalApp:
        return self._portal_app

    @property
    def last_error(self) -> str:
        with self._lock:
            return self._last_error

    def request_stop(self) -> None:
        """Signal the daemon loop to exit cleanly (safe to call from signal handlers)."""
        self._stop.set()
        self._wake.set()

    def portal_snapshot(self) -> PortalSnapshot:
        """Thread-safe snapshot consumed by the portal HTTP handlers."""
        configured = self._auth.is_configured()
        with self._lock:
            return PortalSnapshot(
                networks=self._networks,
                studio_configured=configured,
                connecting=self._connecting,
                connecting_ssid=self._connecting_ssid,
                last_error=self._last_error,
            )

    def rescan_wifi(self) -> list[ScannedNetwork]:
        """Trigger a fresh Wi-Fi scan and update the cached network list."""
        networks = self._network.scan_wifi()
        with self._lock:
            self._networks = tuple(networks)
        return networks

    def queue_connect(self, request: ConnectRequest) -> bool:
        """Queue a Wi-Fi (and optional first-boot Studio Access) request for the daemon loop."""
        with self._lock:
            if self._connecting or self._pending_connect is not None:
                return False
            self._pending_connect = request
            self._connecting = True
            self._connecting_ssid = request.ssid
        self._wake.set()
        return True

    def step(self) -> None:
        """Run one pass of the state machine."""
        pending = self._take_pending_connect()
        if pending is not None:
            self._execute_connect(pending)
            return

        conn = self._network.check_connection()

        if self._state == "starting":
            if conn is not None:
                self._enter_connected(conn)
                return
            now = self._clock()
            if self._boot_started_at is None:
                self._boot_started_at = now
            if now - self._boot_started_at >= self._config.boot_grace_s:
                self._enter_hotspot()
            return

        if self._state == "connected":
            if conn is not None:
                if conn != self._active_connection:
                    self._active_connection = conn
                    self._write_status(
                        connected_status_document(self._config, conn, updated_at=self._now_iso())
                    )
                return
            self._disconnected_at = self._clock()
            if self._config.disconnect_grace_s <= 0:
                self._enter_hotspot()
            else:
                self._state = "disconnected_grace"
                _LOG.info(
                    "Network connection lost; waiting %.1fs before opening setup hotspot.",
                    self._config.disconnect_grace_s,
                )
            return

        if self._state == "disconnected_grace":
            if conn is not None:
                self._disconnected_at = None
                self._enter_connected(conn)
                return
            if (
                self._disconnected_at is not None
                and self._clock() - self._disconnected_at >= self._config.disconnect_grace_s
            ):
                self._disconnected_at = None
                self._enter_hotspot()
            return

        if self._state == "hotspot" and conn is not None:
            _LOG.info(
                "Active %s connection detected on %s (%s); exiting setup hotspot.",
                conn.connection,
                conn.interface,
                conn.ip4,
            )
            self._stop_portal()
            self._stop_hotspot_safe()
            self._set_last_error("")
            self._enter_connected(conn)

    def run(self) -> None:
        """Run the state machine until ``request_stop()`` is called, then clean up."""
        _LOG.info(
            "Starting laser-netsetup (hotspot=%s, interface=%s, poll=%.1fs).",
            self._config.hotspot_ssid,
            self._config.wifi_interface,
            self._config.poll_s,
        )
        prepare_radio = getattr(self._network, "prepare_radio", None)
        if callable(prepare_radio):
            try:
                prepare_radio()
            except Exception:
                _LOG.exception("Initial Wi-Fi radio preparation failed; continuing.")
        try:
            while not self._stop.is_set():
                try:
                    self.step()
                except Exception:
                    _LOG.exception("Unexpected error during netsetup tick; continuing.")
                if self._stop.is_set():
                    break
                if self._has_pending_connect():
                    continue
                self._wake.clear()
                if self._stop.is_set() or self._has_pending_connect():
                    continue
                self._wake.wait(timeout=self._next_wait_s())
        finally:
            self.shutdown()
        _LOG.info("Stopped laser-netsetup.")

    def shutdown(self) -> None:
        """Stop the captive portal and tear down the setup hotspot if active."""
        self._stop_portal()
        if self._hotspot_active:
            self._stop_hotspot_safe()

    # -------------------------------------------------------------- transitions

    def _enter_connected(self, conn: ActiveConnection) -> None:
        self._write_status(
            connected_status_document(self._config, conn, updated_at=self._now_iso())
        )
        try:
            self._network.ensure_web_started()
        except Exception:
            _LOG.exception("Failed to ensure %s is started.", self._config.web_service)
        self._active_connection = conn
        self._boot_started_at = None
        self._disconnected_at = None
        self._state = "connected"
        _LOG.info(
            "Online via %s (%s, ip=%s%s).",
            conn.connection,
            conn.interface,
            conn.ip4,
            f", ssid={conn.ssid}" if conn.ssid else "",
        )

    def _enter_hotspot(self) -> None:
        _LOG.info(
            "Starting setup hotspot %s on %s (%s).",
            self._config.hotspot_ssid,
            self._config.wifi_interface,
            self._config.portal_url,
        )
        try:
            scanned = self._network.scan_wifi()
            with self._lock:
                self._networks = tuple(scanned)
        except Exception:
            _LOG.exception("Pre-hotspot Wi-Fi scan failed; continuing without scan results.")

        try:
            self._network.start_hotspot(
                self._config.hotspot_ssid,
                self._config.hotspot_password,
                self._config.portal_ip,
            )
            self._hotspot_active = True
        except Exception:
            _LOG.exception("Failed to start setup hotspot; will retry on next poll.")
            self._hotspot_active = False
            self._state = "starting"
            if self._boot_started_at is None:
                self._boot_started_at = self._clock() - self._config.boot_grace_s
            return

        try:
            self._start_portal()
        except Exception:
            _LOG.exception("Failed to start captive portal server; tearing down hotspot.")
            self._stop_portal()
            self._stop_hotspot_safe()
            self._state = "starting"
            if self._boot_started_at is None:
                self._boot_started_at = self._clock() - self._config.boot_grace_s
            return

        self._write_status(hotspot_status_document(self._config, updated_at=self._now_iso()))
        self._active_connection = None
        self._state = "hotspot"

    def _execute_connect(self, req: ConnectRequest) -> None:
        if self._connect_delay_s > 0 and self._stop.wait(self._connect_delay_s):
            self._clear_connecting(last_error="")
            return

        self._stop_portal()

        _LOG.info("Connecting %s to Wi-Fi network %s.", self._config.wifi_interface, req.ssid)
        self._hotspot_active = False
        ok_wifi, err_wifi = self._network.connect_wifi(req.ssid, req.wifi_password)
        if not ok_wifi:
            _LOG.warning("Wi-Fi connection to %s failed: %s", req.ssid, err_wifi)
            self._clear_connecting(last_error=err_wifi or f"Could not connect to {req.ssid}.")
            self._enter_hotspot()
            return

        if req.auth_mode in ("none", "password"):
            if self._auth.is_configured():
                _LOG.warning(
                    "Ignored Studio Access change because Studio Access is already configured."
                )
            else:
                ok_auth, err_auth = self._auth.configure(req.auth_mode, req.studio_password)
                if not ok_auth:
                    _LOG.warning("Studio Access setup failed: %s", err_auth)
                    forget = getattr(self._network, "forget_wifi_ssid", None)
                    if callable(forget):
                        with contextlib.suppress(Exception):
                            forget(req.ssid)
                    self._clear_connecting(
                        last_error=err_auth or "Could not save studio access settings."
                    )
                    self._enter_hotspot()
                    return

        conn = self._network.check_connection()
        if conn is None:
            conn = ActiveConnection(
                connection="wifi",
                interface=self._config.wifi_interface,
                ip4="",
                ssid=req.ssid,
            )
        self._clear_connecting(last_error="")
        self._enter_connected(conn)

    # ------------------------------------------------------------------ helpers

    def _default_portal_factory(self, app: PortalApp) -> PortalHandle:
        return PortalServerHandle(app, bind_host="0.0.0.0", port=self._config.listen_port)

    def _start_portal(self) -> None:
        if self._portal is not None:
            return
        handle = self._portal_factory(self._portal_app)
        handle.start()
        self._portal = handle

    def _stop_portal(self) -> None:
        handle, self._portal = self._portal, None
        if handle is not None:
            try:
                handle.stop()
            except Exception:
                _LOG.exception("Error while stopping captive portal server.")

    def _stop_hotspot_safe(self) -> None:
        self._hotspot_active = False
        try:
            self._network.stop_hotspot()
        except Exception:
            _LOG.exception("Error while stopping setup hotspot.")

    def _write_status(self, document: dict[str, object]) -> None:
        try:
            write_status_file(self._config.status_path, document)
        except OSError:
            _LOG.exception("Could not write status snapshot to %s.", self._config.status_path)

    def _take_pending_connect(self) -> ConnectRequest | None:
        with self._lock:
            req, self._pending_connect = self._pending_connect, None
            return req

    def _has_pending_connect(self) -> bool:
        with self._lock:
            return self._pending_connect is not None

    def _clear_connecting(self, *, last_error: str) -> None:
        with self._lock:
            self._connecting = False
            self._connecting_ssid = None
            self._last_error = last_error

    def _set_last_error(self, message: str) -> None:
        with self._lock:
            self._last_error = message

    def _next_wait_s(self) -> float:
        poll = self._config.poll_s
        if self._state == "starting" and self._boot_started_at is not None:
            remaining = self._config.boot_grace_s - (self._clock() - self._boot_started_at)
            if remaining > 0:
                return max(0.05, min(poll, remaining))
        if self._state == "disconnected_grace" and self._disconnected_at is not None:
            remaining = self._config.disconnect_grace_s - (self._clock() - self._disconnected_at)
            if remaining > 0:
                return max(0.05, min(poll, remaining))
        return poll
