"""Tests for Station automatic arming when laser is already on and warm-up countdown status."""

from __future__ import annotations

import hashlib
import queue
import tomllib
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

from laserstation.config import station_config_from_dict
from laserstation.interlock import GateState
from laserstation.jobs.store import JobStore
from laserstation.laserloop import LoopReport, LoopSnapshot
from laserstation.lmc.link import LinkMode
from laserstation.model import Job, JobState, Outcome, StationMode
from laserstation.spool import Spool
from laserstation.station import Station
from laserstation.ui.indicator import RecordingIndicator

EXAMPLE = Path(__file__).resolve().parents[2] / "config" / "station.example.toml"
SMALL = (
    b'<?xml version="1.0" encoding="UTF-8"?>\n'
    b'<svg xmlns="http://www.w3.org/2000/svg" width="90mm" height="90mm" viewBox="0 0 90 90" '
    b'data-engraving-profile="1"><path d="M30 25 L40 25 L40 30 L30 30 Z"/></svg>\n'
)


class FakeLoop:
    def __init__(
        self, state: GateState = GateState.SPENT, warmup_left_s: float | None = 0.0
    ) -> None:
        self.snapshot = LoopSnapshot(
            heartbeat=10.0,
            gate_state=state,
            fault_kind=None,
            job_digest=None,
            deadline=None,
            seconds_left=None,
            link_mode=LinkMode.IDLE if state is not GateState.OFFLINE else LinkMode.CLOSED,
            progress=None,
            warmup_left_s=warmup_left_s,
            stopped=False,
        )
        self.offers: list[tuple[object, str]] = []

    def offer(self, armed: object, origin: str) -> None:
        self.offers.append((armed, origin))

    def withdraw(self, reason: str) -> None:
        pass

    def journal_result(self, digest: str, ok: bool, request: int) -> None:
        pass


class Clock:
    def __init__(self, now: float = 10.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


def make_station(
    tmp_path: Path,
    loop: FakeLoop,
    clock: Clock,
    *,
    auto_arm: bool = True,
    auto_preview: bool = True,
    screen_healthy=None,
) -> tuple[Station, JobStore, queue.Queue[object]]:
    doc = tomllib.loads(EXAMPLE.read_text(encoding="utf-8"))
    for key in ("state_dir", "spool_dir", "run_dir"):
        folder = tmp_path / key
        folder.mkdir(parents=True, exist_ok=True)
        doc[key] = str(folder)
    doc["indicator"]["kind"] = "none"
    doc["display"]["kind"] = "none"
    doc["gate"]["auto_arm"] = auto_arm
    doc["gate"]["auto_preview"] = auto_preview
    config = station_config_from_dict(doc, source="test.toml")
    spool = Spool(config.spool_dir)
    spool.ensure_layout()
    store = JobStore(config.journal_path)
    inbox: queue.Queue[object] = queue.Queue()
    station = Station(
        config,
        store=store,
        spool=spool,
        loop=loop,  # type: ignore[arg-type]
        indicator=RecordingIndicator(),
        display=None,
        inbox=inbox,
        prepare=lambda *a, **kw: object(),  # type: ignore[arg-type, return-value]
        check_artwork=lambda *a, **kw: None,
        clock=clock,
        screen_healthy=screen_healthy,
    )
    return station, store, inbox


def load_ready(
    station: Station, store: JobStore, job_id: str = "j1", digest: str = "a" * 64
) -> None:
    job = Job(
        id=job_id,
        attempt=1,
        source="backend",
        kind="order",
        label="AB",
        order_ref="web",
        material="gold",
        artwork_sha256=hashlib.sha256(SMALL).hexdigest(),
        state=JobState.QUEUED,
        created_at="2026-11-30T00:00:00Z",
    )
    store.add_job(job, SMALL)
    store.transition(job_id, 1, JobState.READY)
    station._current = (job_id, 1)
    station._prepared = SimpleNamespace(mark=SimpleNamespace(digest=digest, est_seconds=5.0))  # type: ignore[assignment]
    station._ready_since = 5.0


def test_auto_arm_offers_ready_job_when_laser_already_on(tmp_path: Path) -> None:
    clock = Clock(10.0)
    loop = FakeLoop(state=GateState.SPENT)
    station, store, _ = make_station(tmp_path, loop, clock)
    load_ready(station, store)

    station.tick()
    assert len(loop.offers) == 1
    assert loop.offers[0][1] == "local"
    store.close()


def test_auto_arm_waits_local_rearm_s_after_done_before_offering_next_job(tmp_path: Path) -> None:
    clock = Clock(10.0)
    loop = FakeLoop(state=GateState.SPENT)
    station, store, inbox = make_station(tmp_path, loop, clock)

    # Previous job just finished DONE at t=10.
    inbox.put(
        LoopReport(
            kind="done",
            detail="",
            at=10.0,
            job_digest="0" * 64,
            from_state=GateState.ENGRAVING,
            gate_state=GateState.SPENT,
        )
    )
    load_ready(station, store, job_id="j2", digest="b" * 64)
    station.tick()
    assert loop.offers == []  # must wait local_rearm_s (5 s)

    clock.now = 14.0
    station.tick()
    assert loop.offers == []

    clock.now = 15.2
    station.tick()
    assert len(loop.offers) == 1
    assert loop.offers[0][1] == "local"
    store.close()


def test_auto_arm_never_arms_over_interrupted_or_unhealthy_screen(tmp_path: Path) -> None:
    clock = Clock(20.0)
    loop = FakeLoop(state=GateState.SPENT)
    station, store, _ = make_station(tmp_path, loop, clock)
    load_ready(station, store)
    station._outcome = Outcome.INTERRUPTED
    station.tick()
    assert loop.offers == []
    store.close()

    loop2 = FakeLoop(state=GateState.SPENT)
    station2, store2, _ = make_station(tmp_path / "s2", loop2, clock, screen_healthy=lambda: False)
    load_ready(station2, store2)
    station2.tick()
    assert loop2.offers == []
    store2.close()


def test_seconds_left_uses_real_warmup_left_s_and_clears_warmup_notice_at_zero(
    tmp_path: Path,
) -> None:
    clock = Clock(10.0)
    loop = FakeLoop(state=GateState.PREVIEW, warmup_left_s=12.4)
    loop.snapshot = replace(loop.snapshot, deadline=70.0, seconds_left=60.0)
    station, store, inbox = make_station(tmp_path, loop, clock)
    load_ready(station, store)
    station.tick()

    assert station.status.mode is StationMode.PREVIEW
    assert station.status.warming_up is True
    assert station.status.seconds_left == 12.4  # NOT the 60 s preview timeout

    # Pedal press during warm-up sets warm-up notice, which must clear as soon as warm-up hits 0.
    inbox.put(
        LoopReport(
            kind="hold_ignored",
            detail="The laser is still warming up.",
            at=10.5,
            job_digest="a" * 64,
            from_state=GateState.PREVIEW,
            gate_state=GateState.PREVIEW,
        )
    )
    clock.now = 10.5
    loop.snapshot = replace(loop.snapshot, warmup_left_s=11.9)
    station.tick()
    assert "warming up" in station.status.notice.lower()

    # Warm-up completes 1 s later: notice must clear immediately (no stale NOT ENGRAVED).
    clock.now = 11.5
    loop.snapshot = replace(loop.snapshot, warmup_left_s=0.0, deadline=None, seconds_left=None)
    station.tick()
    assert station.status.warming_up is False
    assert station.status.notice == ""
    assert station.status.seconds_left is None
    assert station.status.message == "Hold 2 s, then lift to engrave."
    store.close()
