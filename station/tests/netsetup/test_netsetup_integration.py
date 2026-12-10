"""End-to-end cross-module integration tests for netsetup, web studio, and Mini PiTFT."""

from __future__ import annotations

import json
import os
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Literal

import pytest
from PIL import Image, ImageChops

import laserstation
from laserstation.model import StationMode, StationStatus
from laserstation.netsetup.config import NetsetupConfig
from laserstation.netsetup.daemon import NetsetupDaemon
from laserstation.netsetup.nm import ActiveConnection, ScannedNetwork, WebdAuthBackend
from laserstation.netsetup.portal import ConnectRequest
from laserstation.spool import Spool
from laserstation.ui.buttons import Pages
from laserstation.ui.display import BLACK, render_small_frame
from laserstation.ui.network import NetworkInfo, read_network_info
from laserstation.web.auth import LoginThrottle, Sessions
from laserstation.web.server import WebApp
from laserstation.web.settings import WebConfig, load_web_config
from laserstation.web.stationfile import StationSettings, read_station_settings
from laserstation.web.store import WebStore
from laserstation.web.tracker import StationView

SRC = Path(laserstation.__file__).resolve().parents[1]
EXAMPLE_STATION = SRC.parent / "config" / "station.example.toml"
LANDSCAPE = (240, 135)
PORTRAIT = (135, 240)


class _FakeNetwork:
    def __init__(self) -> None:
        self.connection: ActiveConnection | None = None
        self.scan_results = [ScannedNetwork(ssid="HomeWiFi", signal=88, security="WPA2")]
        self.started_hotspots: list[tuple[str, str, str]] = []
        self.stopped_hotspots = 0
        self.web_starts = 0

    def check_connection(self) -> ActiveConnection | None:
        return self.connection

    def scan_wifi(self) -> list[ScannedNetwork]:
        return list(self.scan_results)

    def start_hotspot(self, ssid: str, password: str, portal_ip: str) -> None:
        self.started_hotspots.append((ssid, password, portal_ip))

    def stop_hotspot(self) -> None:
        self.stopped_hotspots += 1

    def connect_wifi(self, ssid: str, password: str) -> tuple[bool, str]:
        self.connection = ActiveConnection(
            connection="wifi",
            interface="wlan0",
            ip4="192.168.1.42",
            ssid=ssid,
        )
        return True, ""

    def ensure_web_started(self) -> None:
        self.web_starts += 1


class _FakeAuth:
    def __init__(self, *, configured: bool = False) -> None:
        self.configured = configured

    def is_configured(self) -> bool:
        return self.configured

    def configure(self, mode: Literal["none", "password"], password: str = "") -> tuple[bool, str]:
        self.configured = True
        return True, ""


class _FakePortal:
    def __init__(self) -> None:
        self.running = False

    def start(self) -> None:
        self.running = True

    def stop(self) -> None:
        self.running = False


class _DummyRunner:
    def inspect(self, data: bytes, settings: StationSettings) -> dict[str, object]:
        raise AssertionError("inspect is not called in netsetup integration tests")

    def convert(
        self, data: bytes, params: Mapping[str, object], settings: StationSettings
    ) -> tuple[dict[str, object], bytes | None]:
        raise AssertionError("convert is not called in netsetup integration tests")

    def testgrid(
        self, params: Mapping[str, object], settings: StationSettings
    ) -> tuple[dict[str, object], bytes | None]:
        raise AssertionError("testgrid is not called in netsetup integration tests")


def _inside_canvas(frame: Image.Image) -> bool:
    """Nothing reaches the outer 1-pixel border of the Mini PiTFT frame."""
    w, h = frame.size
    inner = Image.new("RGB", frame.size, BLACK)
    inner.paste(frame.crop((1, 1, w - 1, h - 1)), (1, 1))
    return ImageChops.difference(frame, inner).getbbox() is None


def _non_blank(frame: Image.Image) -> bool:
    return ImageChops.difference(frame, Image.new("RGB", frame.size, BLACK)).getbbox() is not None


def _idle_status() -> StationStatus:
    return StationStatus(
        mode=StationMode.LASER_OFF,
        message="Nothing to engrave.",
        queue_length=0,
        laser_connected=False,
    )


def _write_web_toml(tmp_path: Path, *, status_path: Path) -> Path:
    spool_dir = tmp_path / "spool"
    Spool(spool_dir).ensure_layout()
    state_dir = tmp_path / "state"
    web_toml = tmp_path / "web.toml"
    lines = {
        "listen": '"127.0.0.1"',
        "port": "8080",
        "require_password": "true",
        "spool_dir": json.dumps(str(spool_dir)),
        "run_status": json.dumps(str(tmp_path / "run" / "station-status.json")),
        "netsetup_status": json.dumps(str(status_path)),
        "station_config": json.dumps(str(EXAMPLE_STATION)),
        "state_dir": json.dumps(str(state_dir)),
    }
    web_toml.write_text("".join(f"{k} = {v}\n" for k, v in lines.items()), encoding="utf-8")
    return web_toml


def _build_webapp(web_cfg: WebConfig) -> tuple[WebStore, WebApp]:
    web_cfg.state_dir.mkdir(parents=True, exist_ok=True)
    spool = Spool(web_cfg.spool_dir)
    spool.ensure_layout()
    store = WebStore(web_cfg.state_dir / "web.db")
    settings = read_station_settings(web_cfg.station_config)
    view = StationView(
        running=True,
        age_s=0.5,
        source="run",
        mode="laser_off",
        message="Nothing to engrave.",
    )
    app = WebApp(
        web_cfg,
        store=store,
        runner=_DummyRunner(),
        spool=spool,
        settings=lambda: settings,
        sessions=Sessions(),
        throttle=LoginThrottle(),
        view=lambda: view,
    )
    return store, app


def _ensure_src_pythonpath(monkeypatch: pytest.MonkeyPatch) -> None:
    existing = os.environ.get("PYTHONPATH", "")
    parts = [str(SRC), existing] if existing else [str(SRC)]
    monkeypatch.setenv("PYTHONPATH", os.pathsep.join(parts))


def test_hotspot_and_connected_status_interop_across_daemon_pitft_and_web(
    tmp_path: Path,
) -> None:
    """``NetsetupDaemon`` writes ``status.json`` read by Mini PiTFT and ``WebApp.setup()``."""
    status_path = tmp_path / "run" / "status.json"
    web_toml = _write_web_toml(tmp_path, status_path=status_path)
    web_cfg = load_web_config(web_toml)
    net_cfg = NetsetupConfig(
        hotspot_ssid="B4-Laser-Setup",
        hotspot_password="",
        portal_ip="10.42.0.1",
        hostname="laser-pi",
        boot_grace_s=0.0,
        disconnect_grace_s=0.0,
        status_path=status_path,
        dnsmasq_conf_path=tmp_path / "dnsmasq" / "laser-captive.conf",
        web_config=web_toml,
    )
    fake_net = _FakeNetwork()
    portal = _FakePortal()
    daemon = NetsetupDaemon(
        net_cfg,
        network=fake_net,
        auth=_FakeAuth(),
        clock=lambda: 100.0,
        now_iso=lambda: "2026-12-10T12:00:00Z",
        portal_factory=lambda _app: portal,
        connect_delay_s=0.0,
    )

    store, app = _build_webapp(web_cfg)
    try:
        # 1. Daemon enters hotspot mode and publishes status.json.
        daemon.step()
        assert daemon.state == "hotspot"
        assert status_path.is_file()

        hotspot_info = read_network_info(status_path)
        assert hotspot_info == NetworkInfo(
            mode="hotspot",
            ssid="B4-Laser-Setup",
            hotspot_password="",
            portal_ip="10.42.0.1",
            wifi_qr="WIFI:S:B4-Laser-Setup;T:nopass;;",
            hostname="laser-pi",
            lan_url="http://laser-pi.local",
            ip4="",
            connection="",
        )

        idle = _idle_status()
        pages = Pages()
        assert pages.page(idle, 0.0, hotspot_active=hotspot_info.mode == "hotspot") == "wifi"

        hotspot_frames: dict[tuple[int, int], Image.Image] = {}
        for size in (LANDSCAPE, PORTRAIT):
            frame = render_small_frame(idle, "wifi", size=size, materials={}, network=hotspot_info)
            assert frame.size == size
            assert frame.mode == "RGB"
            assert _inside_canvas(frame)
            assert _non_blank(frame)
            hotspot_frames[size] = frame

        hotspot_setup = app.setup()
        assert hotspot_setup["network"] == {
            "mode": "hotspot",
            "ssid": "B4-Laser-Setup",
            "ip4": None,
            "hostname": "laser-pi",
            "lan_url": "http://laser-pi.local",
            "connection": None,
        }

        # 2. Daemon transitions to connected Wi-Fi and rewrites status.json.
        fake_net.connection = ActiveConnection(
            connection="wifi",
            interface="wlan0",
            ip4="192.168.1.42",
            ssid="HomeWiFi",
        )
        daemon.step()
        assert daemon.state == "connected"

        connected_info = read_network_info(status_path)
        assert connected_info == NetworkInfo(
            mode="connected",
            ssid="HomeWiFi",
            hotspot_password="",
            portal_ip="10.42.0.1",
            wifi_qr="",
            hostname="laser-pi",
            lan_url="http://laser-pi.local",
            ip4="192.168.1.42",
            connection="wifi",
        )
        assert pages.page(idle, 0.0, hotspot_active=connected_info.mode == "hotspot") == "now"

        for size in (LANDSCAPE, PORTRAIT):
            frame = render_small_frame(
                idle, "wifi", size=size, materials={}, network=connected_info
            )
            assert frame.size == size
            assert frame.mode == "RGB"
            assert _inside_canvas(frame)
            assert _non_blank(frame)
            assert ImageChops.difference(hotspot_frames[size], frame).getbbox() is not None

        connected_setup = app.setup()
        assert connected_setup["network"] == {
            "mode": "connected",
            "ssid": "HomeWiFi",
            "ip4": "192.168.1.42",
            "hostname": "laser-pi",
            "lan_url": "http://laser-pi.local",
            "connection": "wifi",
        }
    finally:
        store.close()


def test_webd_auth_backend_clear_password_enables_passwordless_studio(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Real ``webd clear-password`` flips ``WebdAuthBackend``, ``WebStore``, and ``WebApp``."""
    _ensure_src_pythonpath(monkeypatch)
    status_path = tmp_path / "run" / "status.json"
    web_toml = _write_web_toml(tmp_path, status_path=status_path)
    web_cfg = load_web_config(web_toml)
    auth = WebdAuthBackend(web_toml, python_exe=sys.executable, is_root=lambda: False)

    store, app = _build_webapp(web_cfg)
    try:
        assert auth.is_configured() is False
        assert store.auth_mode() == "unconfigured"
        assert app.session(None) == {
            "auth_mode": "unconfigured",
            "needed": True,
            "configured": False,
            "password_set": False,
            "valid": False,
        }

        ok, err = auth.configure("none")
        assert (ok, err) == (True, "")

        assert auth.is_configured() is True
        assert store.auth_mode() == "none"
        assert app.session(None) == {
            "auth_mode": "none",
            "needed": False,
            "configured": True,
            "password_set": False,
            "valid": True,
        }
        assert app.setup()["web"]["auth_mode"] == "none"

        # Once configured, netsetup refuses to overwrite Studio Access.
        ok_again, err_again = auth.configure("password", "should-not-overwrite")
        assert ok_again is False
        assert "already configured" in err_again.lower()
        assert store.auth_mode() == "none"
    finally:
        store.close()


def test_daemon_one_step_wifi_and_password_onboarding_end_to_end(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Hotspot one-step connect invokes real ``webd set-password`` and transitions all 3 modules."""
    _ensure_src_pythonpath(monkeypatch)
    status_path = tmp_path / "run" / "status.json"
    web_toml = _write_web_toml(tmp_path, status_path=status_path)
    web_cfg = load_web_config(web_toml)
    auth = WebdAuthBackend(web_toml, python_exe=sys.executable, is_root=lambda: False)
    net_cfg = NetsetupConfig(
        hotspot_ssid="B4-Laser-Setup",
        hostname="laser-pi",
        boot_grace_s=0.0,
        status_path=status_path,
        dnsmasq_conf_path=tmp_path / "dnsmasq" / "laser-captive.conf",
        web_config=web_toml,
    )
    fake_net = _FakeNetwork()
    daemon = NetsetupDaemon(
        net_cfg,
        network=fake_net,
        auth=auth,
        clock=lambda: 100.0,
        now_iso=lambda: "2026-12-10T12:05:00Z",
        portal_factory=lambda _app: _FakePortal(),
        connect_delay_s=0.0,
    )

    store, app = _build_webapp(web_cfg)
    try:
        daemon.step()
        assert daemon.state == "hotspot"
        assert auth.is_configured() is False
        assert store.auth_mode() == "unconfigured"

        queued = daemon.queue_connect(
            ConnectRequest(
                ssid="HomeWiFi",
                wifi_password="wifi-passphrase",
                auth_mode="password",
                studio_password="studio-event-pass",
            )
        )
        assert queued is True
        daemon.step()

        assert daemon.state == "connected"
        assert daemon.last_error == ""
        assert fake_net.web_starts == 1

        # Auth backend, WebStore, and WebApp all reflect password protection immediately.
        assert auth.is_configured() is True
        assert store.auth_mode() == "password"
        assert app.session(None) == {
            "auth_mode": "password",
            "needed": True,
            "configured": True,
            "password_set": True,
            "valid": False,
        }
        token = app.login({"password": "studio-event-pass"})
        assert app.session(token)["valid"] is True

        # Refuses subsequent overwrite once configured.
        ok_clear, err_clear = auth.configure("none")
        assert ok_clear is False
        assert "already configured" in err_clear.lower()
        assert store.auth_mode() == "password"

        # Connected status.json propagates cleanly to Mini PiTFT and WebApp.setup().
        info = read_network_info(status_path)
        assert info is not None
        assert info.mode == "connected"
        assert info.ssid == "HomeWiFi"
        assert info.ip4 == "192.168.1.42"
        for size in (LANDSCAPE, PORTRAIT):
            frame = render_small_frame(
                _idle_status(), "wifi", size=size, materials={}, network=info
            )
            assert frame.size == size
            assert _inside_canvas(frame)
            assert _non_blank(frame)

        setup = app.setup()
        assert setup["web"]["auth_mode"] == "password"
        assert setup["network"] == {
            "mode": "connected",
            "ssid": "HomeWiFi",
            "ip4": "192.168.1.42",
            "hostname": "laser-pi",
            "lan_url": "http://laser-pi.local",
            "connection": "wifi",
        }
    finally:
        store.close()
