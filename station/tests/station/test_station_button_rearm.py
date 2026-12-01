"""Physical Pi Button B re-arm: arm a waiting READY job when the laser is already on."""

from __future__ import annotations

import hashlib
import queue
import tomllib
from pathlib import Path
from types import SimpleNamespace

from laserstation.config import station_config_from_dict
from laserstation.interlock import GateState
from laserstation.jobs.store import JobStore
from laserstation.laserloop import LoopSnapshot
from laserstation.lmc.link import LinkMode
from laserstation.model import Job, JobState, Outcome, Problem, StationMode, StationStatus
from laserstation.spool import Spool
from laserstation.station import Station, can_button_arm, status_document
from laserstation.stationd import ScreenFeeder, StationView
from laserstation.ui.indicator import RecordingIndicator

EXAMPLE = Path(__file__).resolve().parents[2] / "config" / "station.example.toml"
SMALL = (
    b'<?xml version="1.0" encoding="UTF-8"?>\n'
    b'<svg xmlns="http://www.w3.org/2000/svg" width="90mm" height="90mm" viewBox="0 0 90 90" '
    b'data-engraving-profile="1"><path d="M30 25 L40 25 L40 30 L30 30 Z"/></svg>\n'
)


class FakeButtons:
    def __init__(self) -> None:
        self.waiting: list[str] = []

    def poll(self) -> list[str]:
        out, self.waiting = self.waiting, []
        return out


class FakeDisplay:
    healthy = True
    showing = True

    def __init__(self) -> None:
        self.frames: list[object] = []

    def show(self, frame: object) -> None:
        self.frames.append(frame)

    def wake(self) -> None:
        pass


class FakeLoop:
    def __init__(self) -> None:
        self.snapshot = LoopSnapshot(
            heartbeat=10.0,
            gate_state=GateState.IDLE,
            fault_kind=None,
            job_digest=None,
            deadline=None,
            seconds_left=None,
            link_mode=LinkMode.IDLE,
            progress=None,
            warmup_left_s=None,
            stopped=False,
        )
        self.offers: list[tuple[object, str]] = []

    def offer(self, armed: object, origin: str) -> None:
        self.offers.append((armed, origin))

    def withdraw(self, reason: str) -> None:
        pass

    def journal_result(self, digest: str, ok: bool, request: int) -> None:
        pass


def ready_job() -> Job:
    return Job(
        id="j1",
        attempt=1,
        source="backend",
        kind="order",
        label="B4",
        order_ref="web",
        material="gold",
        artwork_sha256=hashlib.sha256(SMALL).hexdigest(),
        state=JobState.READY,
        created_at="2026-11-29T00:00:00Z",
    )


def make_feeder(status: StationStatus, buttons: FakeButtons, on_rearm: list[int]) -> ScreenFeeder:
    return ScreenFeeder(
        display=FakeDisplay(),
        buttons=buttons,
        status=lambda: status,
        render=lambda st, page, blink, pic: (st.mode, page),
        test_pattern=lambda lit: ("test", lit),
        clock=lambda: 10.0,
        on_rearm=lambda: on_rearm.append(1),
    )


def test_button_b_on_main_page_triggers_rearm_when_ready_and_laser_on() -> None:
    status = StationStatus(
        mode=StationMode.NOT_ARMED,
        message="Press button B.",
        job=ready_job(),
        laser_connected=True,
    )
    buttons = FakeButtons()
    rearms: list[int] = []
    feeder = make_feeder(status, buttons, rearms)
    feeder.step()
    assert rearms == []

    buttons.waiting = ["b"]
    feeder.step()
    assert rearms == [1]


def test_button_b_from_another_page_returns_to_main_without_arming() -> None:
    status = StationStatus(
        mode=StationMode.NOT_ARMED,
        message="Press button B.",
        job=ready_job(),
        laser_connected=True,
    )
    buttons = FakeButtons()
    rearms: list[int] = []
    feeder = make_feeder(status, buttons, rearms)
    feeder.step()

    # Button A switches away from main page
    buttons.waiting = ["a"]
    feeder.step()
    # First press of B only returns to MAIN_PAGE; does not arm
    buttons.waiting = ["b"]
    feeder.step()
    assert rearms == []
    # Second press of B (now on MAIN_PAGE) arms!
    buttons.waiting = ["b"]
    feeder.step()
    assert rearms == [1]


def test_button_b_never_arms_on_interrupted_fault_or_laser_off() -> None:
    blocked = [
        StationStatus(
            mode=StationMode.NOT_ARMED,
            message="",
            job=ready_job(),
            laser_connected=True,
            last_outcome=Outcome.INTERRUPTED,
        ),
        StationStatus(
            mode=StationMode.NOT_ARMED,
            message="",
            job=ready_job(),
            laser_connected=True,
            problem=Problem.LASER_LINK,
        ),
        StationStatus(
            mode=StationMode.LASER_OFF,
            message="",
            job=ready_job(),
            laser_connected=False,
        ),
        StationStatus(
            mode=StationMode.ARMED,
            message="",
            job=ready_job(),
            laser_connected=True,
        ),
    ]
    for status in blocked:
        assert can_button_arm(status) is False
        buttons = FakeButtons()
        rearms: list[int] = []
        feeder = make_feeder(status, buttons, rearms)
        feeder.step()
        buttons.waiting = ["b"]
        feeder.step()
        assert rearms == []


def test_station_button_arm_offers_ready_job_with_local_origin_and_status_flag(
    tmp_path: Path,
) -> None:
    doc = tomllib.loads(EXAMPLE.read_text(encoding="utf-8"))
    for key in ("state_dir", "spool_dir", "run_dir"):
        folder = tmp_path / key
        folder.mkdir()
        doc[key] = str(folder)
    doc["buttons"]["kind"] = "two"
    doc["gate"]["auto_arm"] = False
    doc["gate"]["auto_preview"] = False
    config = station_config_from_dict(doc, source="test.toml")
    spool = Spool(config.spool_dir)
    spool.ensure_layout()
    store = JobStore(config.journal_path)
    loop = FakeLoop()
    station = Station(
        config,
        store=store,
        spool=spool,
        loop=loop,  # type: ignore[arg-type]
        indicator=RecordingIndicator(),
        display=None,
        inbox=queue.Queue(),
        prepare=lambda *a, **kw: object(),  # type: ignore[arg-type, return-value]
        check_artwork=lambda *a, **kw: None,
        clock=lambda: 10.0,
    )
    job = ready_job()
    store.add_job(job, SMALL)
    store.transition("j1", 1, JobState.READY)
    station._current = ("j1", 1)
    station._prepared = SimpleNamespace(mark=SimpleNamespace(digest="a" * 64, est_seconds=5.0))  # type: ignore[assignment]
    station._ready_since = 5.0
    station.tick()

    assert loop.offers == []
    assert can_button_arm(station.status) is True
    assert "button B" in station.status.message
    written = status_document(
        station.status, station_id="garage", written_at="2026-11-29T00:00:00Z"
    )
    assert written["can_button_arm"] is True

    view = StationView()
    view.attach(station, requests=None, clock=lambda: 10.0)
    view.request_button_arm()
    station.tick()

    assert len(loop.offers) == 1
    assert loop.offers[0][1] == "local"
    store.close()
