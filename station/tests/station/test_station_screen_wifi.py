"""Mini PiTFT Wi-Fi QR & hotspot auto-display integration in ``stationd.ScreenFeeder``."""

from __future__ import annotations

import json
import logging
import os
import tomllib
from pathlib import Path
from typing import Any

import pytest
from PIL import Image, ImageChops

import laserstation
from laserstation.config import StationConfig, station_config_from_dict
from laserstation.model import Job, JobState, Outcome, Problem, StationMode, StationStatus
from laserstation.stationd import (
    NETWORK_POLL_S,
    WAIT,
    Decision,
    ScreenFeeder,
    screen_feeder,
)
from laserstation.ui import display as ui
from laserstation.ui.buttons import RETURN_AFTER_S, NoButtons
from laserstation.ui.network import NetworkInfo, NetworkStatusReader

EXAMPLE = Path(laserstation.__file__).resolve().parents[2] / "config" / "station.example.toml"


class FakeClock:
    def __init__(self, start: float = 1000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now


class RecordingDisplay:
    size = (240, 135)
    rotation = 90
    healthy = True
    showing = True

    def __init__(self) -> None:
        self.frames: list[Any] = []
        self.wakes = 0

    def show(self, frame: Any) -> None:
        self.frames.append(frame)

    def wake(self) -> None:
        self.wakes += 1

    def close(self) -> None:
        pass


class FakeButtons:
    def __init__(self) -> None:
        self.waiting: list[str] = []

    def poll(self) -> list[str]:
        out, self.waiting = self.waiting, []
        return out

    def close(self) -> None:
        pass


def make_config(tmp_path: Path) -> StationConfig:
    doc = tomllib.loads(EXAMPLE.read_text(encoding="utf-8"))
    for key in ("state_dir", "spool_dir", "run_dir"):
        folder = tmp_path / key
        folder.mkdir(exist_ok=True)
        doc[key] = str(folder)
    doc["display"]["kind"] = "st7789"
    return station_config_from_dict(doc, source="test.toml")


def ready_job() -> Job:
    return Job(
        id="j1",
        attempt=1,
        source="backend",
        kind="order",
        label="B4",
        order_ref="#1",
        material="gold",
        artwork_sha256="0" * 64,
        state=JobState.READY,
        created_at="2026-12-10T11:00:00Z",
    )


def idle_status(**kwargs: Any) -> StationStatus:
    return StationStatus(mode=StationMode.LASER_OFF, message="Nothing to engrave.", **kwargs)


def write_status(path: Path, doc: dict[str, Any], *, bump_ns: int = 0) -> None:
    path.write_text(json.dumps(doc), encoding="utf-8")
    if bump_ns:
        st = path.stat()
        os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns + bump_ns))


HOTSPOT_DOC = {
    "version": 1,
    "mode": "hotspot",
    "ssid": "B4-Laser-Setup",
    "hotspot_password": "",
    "portal_ip": "10.42.0.1",
    "portal_url": "http://10.42.0.1",
    "wifi_qr": "WIFI:S:B4-Laser-Setup;T:nopass;;",
    "hostname": "laser-pi",
    "lan_url": "http://laser-pi.local",
    "ip4": None,
    "connection": None,
    "interface": "wlan0",
    "updated_at": "2026-12-10T11:00:00Z",
}

CONNECTED_DOC = {
    "version": 1,
    "mode": "connected",
    "ssid": "MyHomeWiFi",
    "hotspot_password": "",
    "portal_ip": "10.42.0.1",
    "portal_url": "http://10.42.0.1",
    "wifi_qr": "",
    "hostname": "laser-pi",
    "lan_url": "http://laser-pi.local",
    "ip4": "192.168.1.42",
    "connection": "wifi",
    "interface": "wlan0",
    "updated_at": "2026-12-10T11:05:00Z",
}


def test_feeder_auto_shows_wifi_in_hotspot_and_transitions_when_connected(
    tmp_path: Path,
) -> None:
    status_file = tmp_path / "status.json"
    write_status(status_file, HOTSPOT_DOC)

    clock = FakeClock()
    display = RecordingDisplay()
    buttons = FakeButtons()
    current_status = idle_status()

    feeder = ScreenFeeder(
        display=display,
        buttons=buttons,
        status=lambda: current_status,
        render=lambda st, page, blink, pic, network=None: (st.mode, page, network),
        test_pattern=lambda lit: ("test", lit),
        clock=clock,
        network_reader=NetworkStatusReader(status_file),
    )

    # Idle + hotspot -> auto-displays "wifi" with hotspot NetworkInfo immediately.
    feeder.step()
    assert len(display.frames) == 1
    mode, page, net = display.frames[-1]
    assert mode is StationMode.LASER_OFF
    assert page == "wifi"
    assert isinstance(net, NetworkInfo)
    assert net.mode == "hotspot"

    # Button B lets operator inspect "now" for RETURN_AFTER_S, then returns to "wifi".
    buttons.waiting = ["b"]
    clock.now += 0.1
    feeder.step()
    assert display.frames[-1][1] == "now"

    clock.now += RETURN_AFTER_S + 0.1
    feeder.step()
    assert display.frames[-1][1] == "wifi"

    # Transition to connected: polled once NETWORK_POLL_S elapses -> returns to "now" immediately.
    write_status(status_file, CONNECTED_DOC, bump_ns=2_000_000)
    clock.now += NETWORK_POLL_S + 0.05
    feeder.step()
    mode, page, net = display.frames[-1]
    assert mode is StationMode.LASER_OFF
    assert page == "now"
    assert isinstance(net, NetworkInfo)
    assert net.mode == "connected"
    assert net.ip4 == "192.168.1.42"

    # Stepping to "wifi" manually shows connected info and redraws when IP changes.
    for _ in range(3):  # now -> job -> how -> wifi
        buttons.waiting = ["a"]
        clock.now += 0.1
        feeder.step()
    assert display.frames[-1][1] == "wifi"
    assert display.frames[-1][2].ip4 == "192.168.1.42"
    count_before = len(display.frames)

    updated = {**CONNECTED_DOC, "ip4": "192.168.1.99"}
    write_status(status_file, updated, bump_ns=4_000_000)
    clock.now += NETWORK_POLL_S + 0.05
    feeder.step()
    assert len(display.frames) == count_before + 1
    assert display.frames[-1][1] == "wifi"
    assert display.frames[-1][2].ip4 == "192.168.1.99"


def test_feeder_throttles_network_polling_and_survives_reader_errors(
    caplog: pytest.LogCaptureFixture,
) -> None:
    clock = FakeClock()
    display = RecordingDisplay()
    calls = 0

    class CountingReader:
        def read(self) -> NetworkInfo | None:
            nonlocal calls
            calls += 1
            return NetworkInfo(mode="hotspot", ssid="B4-Laser-Setup")

    feeder = ScreenFeeder(
        display=display,
        buttons=NoButtons(),
        status=idle_status,
        render=lambda st, page, blink, pic, network=None: (page, network),
        test_pattern=lambda lit: ("test", lit),
        clock=clock,
        network_reader=CountingReader(),
    )
    feeder.step()
    assert calls == 1
    for _ in range(10):
        clock.now += 0.15  # total 1.5 s < NETWORK_POLL_S (2.0 s)
        feeder.step()
    assert calls == 1
    clock.now += 0.6  # total 2.1 s >= NETWORK_POLL_S
    feeder.step()
    assert calls == 2

    # Failing reader logs once, never crashes, and never makes the feeder unhealthy.
    class BrokenReader:
        def read(self) -> NetworkInfo | None:
            raise RuntimeError("disk fault")

    bad_clock = FakeClock()
    bad_display = RecordingDisplay()
    bad_feeder = ScreenFeeder(
        display=bad_display,
        buttons=NoButtons(),
        status=idle_status,
        render=lambda st, page, blink, pic, network=None: (page, network),
        test_pattern=lambda lit: ("test", lit),
        clock=bad_clock,
        network_reader=BrokenReader(),
    )
    with caplog.at_level(logging.WARNING, logger="laserstation.stationd"):
        for _ in range(4):
            bad_clock.now += NETWORK_POLL_S + 0.1
            bad_feeder.step()
    assert bad_feeder.healthy is True
    assert bad_display.frames[-1] == ("now", None)
    net_logs = [
        r.getMessage() for r in caplog.records if "network status" in r.getMessage().lower()
    ]
    assert len(net_logs) == 1


@pytest.mark.parametrize(
    "urgent",
    [
        StationStatus(mode=StationMode.ARMED, message="Tap.", job=ready_job()),
        StationStatus(mode=StationMode.PREVIEW, message="Preview.", job=ready_job()),
        StationStatus(mode=StationMode.HOLDING, message="Hold.", job=ready_job(), seconds_left=1.5),
        StationStatus(
            mode=StationMode.RELEASING, message="Lift.", job=ready_job(), seconds_left=2.5
        ),
        StationStatus(
            mode=StationMode.MARKING, message="Engraving.", job=ready_job(), progress=0.5
        ),
        StationStatus(mode=StationMode.NOT_ARMED, message="Fault.", problem=Problem.PEDAL),
        StationStatus(
            mode=StationMode.NOT_ARMED, message="Interrupted.", last_outcome=Outcome.INTERRUPTED
        ),
        StationStatus(mode=StationMode.FAULT, message="Error."),
    ],
)
def test_safety_takes_over_immediately_from_hotspot_auto_wifi(urgent: StationStatus) -> None:
    clock = FakeClock()
    display = RecordingDisplay()
    buttons = FakeButtons()
    current = idle_status()
    hotspot = NetworkInfo(mode="hotspot", ssid="B4-Laser-Setup")

    feeder = ScreenFeeder(
        display=display,
        buttons=buttons,
        status=lambda: current,
        render=lambda st, page, blink, pic, network=None: (st.mode, page),
        test_pattern=lambda lit: ("test", lit),
        clock=clock,
        network_reader=lambda: hotspot,
    )
    feeder.step()
    assert display.frames[-1] == (StationMode.LASER_OFF, "wifi")

    # Urgent state takes over to "now" on the very next step without waiting for calm gap.
    current = urgent
    clock.now += 0.05
    feeder.step()
    assert display.frames[-1] == (urgent.mode, "now")

    # Button A while urgent cannot leave "now".
    buttons.waiting = ["a"]
    clock.now += 0.05
    feeder.step()
    assert display.frames[-1] == (urgent.mode, "now")


def test_shows_lift_and_wait_are_unaffected_during_hotspot() -> None:
    clock = FakeClock(start=100.0)
    display = RecordingDisplay()
    hotspot = NetworkInfo(mode="hotspot", ssid="B4-Laser-Setup")
    current = idle_status()
    decision: Decision = Decision(current, seen=100.0)

    feeder = ScreenFeeder(
        display=display,
        buttons=NoButtons(),
        status=lambda: current,
        render=lambda st, page, blink, pic, network=None: (st.mode, page),
        test_pattern=lambda lit: ("test", lit),
        decide=lambda _st: decision,
        wait=lambda: WAIT,
        clock=clock,
        loop_clock=clock,
        network_reader=lambda: hotspot,
    )
    feeder.step()
    assert display.frames[-1] == (StationMode.LASER_OFF, "wifi")
    assert feeder.shows_lift(100.0, 100.0) is False

    # Entering RELEASING overrides hotspot auto-wifi and confirms LIFT on the glass.
    releasing = StationStatus(
        mode=StationMode.RELEASING, message="Lift.", job=ready_job(), seconds_left=2.5
    )
    current = releasing
    clock.now = 100.1
    decision = Decision(releasing, seen=100.1)
    feeder.step()
    assert display.frames[-1] == (StationMode.RELEASING, "now")
    assert feeder.shows_lift(100.1, 100.15) is True

    # WAIT overrides hotspot auto-wifi and clears lift confirmation.
    clock.now = 100.2
    decision = Decision(WAIT, seen=100.2)
    feeder.step()
    assert display.frames[-1] == WAIT
    assert feeder.shows_lift(100.1, 100.25) is False


def test_waiting_job_leaves_hotspot_auto_wifi() -> None:
    clock = FakeClock()
    display = RecordingDisplay()
    current = idle_status()
    hotspot = NetworkInfo(mode="hotspot", ssid="B4-Laser-Setup")

    feeder = ScreenFeeder(
        display=display,
        buttons=NoButtons(),
        status=lambda: current,
        render=lambda st, page, blink, pic, network=None: (st.mode, page),
        test_pattern=lambda lit: ("test", lit),
        clock=clock,
        network_reader=lambda: hotspot,
    )
    feeder.step()
    assert display.frames[-1] == (StationMode.LASER_OFF, "wifi")

    current = idle_status(job=ready_job())
    clock.now += 0.05
    feeder.step()
    assert display.frames[-1] == (StationMode.LASER_OFF, "now")


def test_screen_feeder_renders_real_pitft_wifi_qr_and_lift_frames(tmp_path: Path) -> None:
    status_file = tmp_path / "status.json"
    write_status(status_file, HOTSPOT_DOC)
    config = make_config(tmp_path)
    display = RecordingDisplay()
    buttons = FakeButtons()
    current = idle_status()

    feeder = screen_feeder(
        config,
        display,
        buttons,
        lambda: current,
        netsetup_status=status_file,
    )
    assert feeder is not None
    feeder.step()
    hotspot_frame = display.frames[-1]
    assert isinstance(hotspot_frame, Image.Image)
    assert hotspot_frame.size == (240, 135)

    expected_wifi = ui.render_small_frame(
        current,
        "wifi",
        size=(240, 135),
        materials=config.materials,
        network=NetworkInfo(
            mode="hotspot",
            ssid="B4-Laser-Setup",
            portal_ip="10.42.0.1",
            wifi_qr="WIFI:S:B4-Laser-Setup;T:nopass;;",
            hostname="laser-pi",
            lan_url="http://laser-pi.local",
        ),
    )
    assert ImageChops.difference(hotspot_frame, expected_wifi).getbbox() is None

    # Immediate safety takeover to LIFT renders the real yellow LIFT frame.
    current = StationStatus(
        mode=StationMode.RELEASING,
        message="Lift your foot to engrave.",
        job=ready_job(),
        seconds_left=2.5,
    )
    feeder.step()
    lift_frame = display.frames[-1]
    expected_lift = ui.render_small_frame(
        current,
        "now",
        size=(240, 135),
        materials=config.materials,
        hold_s=config.pedal.hold_s if config.pedal is not None else ui.HOLD_SECONDS,
        release_s=config.gate.release_window_s,
        warmup_s=config.gate.warmup_s,
    )
    assert ImageChops.difference(lift_frame, expected_lift).getbbox() is None
