"""The tracker: every source the page has about a job and the station, combined.

The station's side is played here with the spool's own station-side calls (``take_jobs``,
``discard``, ``write_status``, ``write_event``) and a run-folder ``status.json``.
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

import pytest

from laserstation.spool import Spool, SpoolEvent, SpoolJob, SpoolStatus
from laserstation.web.store import WebStore
from laserstation.web.tracker import Tracker

SVG = b'<svg xmlns="http://www.w3.org/2000/svg"/>'
SHA = "0" * 64


class Clock:
    def __init__(self) -> None:
        self.now = 100.0

    def __call__(self) -> float:
        return self.now


class World:
    def __init__(self, tmp: Path) -> None:
        self.spool_dir = tmp / "spool"
        self.spool = Spool(self.spool_dir)
        self.spool.ensure_layout()
        self.run_status = tmp / "run" / "status.json"
        self.run_status.parent.mkdir()
        self.store = WebStore(tmp / "web.db")
        self.clock = Clock()
        self.tracker = Tracker(
            self.spool,
            self.store,
            spool_dir=self.spool_dir,
            run_status=self.run_status,
            clock=self.clock,
        )
        self.events = 0

    def send(self, job_id: str = "web-1") -> None:
        """What the server does when a job is queued."""
        self.spool.write_job(SpoolJob(job_id, 1, "order", "NESS", "web", "gold", SHA, SVG))
        self.store.add_job(
            job_id,
            1,
            label="NESS",
            material="gold",
            artwork=SVG,
            placement={},
            estimate_s=None,
            upload_name="a.svg",
            created_at="T",
        )

    def station_takes_the_inbox(self) -> None:
        for _job, _problem, path in self.spool.take_jobs():
            self.spool.discard(path)

    def station_status(self, have: tuple = (), **station: object) -> None:
        block = {"id": "garage", "mode": "laser_off", "message": "Nothing to engrave."}
        block.update(station)
        self.spool.write_status(SpoolStatus(station=block, have=have, written_at="T"))

    def station_event(self, kind: str, job_id: str = "web-1", detail: str = "") -> str:
        self.events += 1
        event_id = f"{self.events:032x}"
        self.spool.write_event(SpoolEvent(event_id, job_id, 1, kind, "T", detail))
        return event_id

    def run(self, **fields: object) -> None:
        doc = {
            "mode": "laser_off",
            "message": "Nothing to engrave.",
            "problem": None,
            "problem_detail": "",
            "job": None,
            "queue_length": 0,
            "laser_connected": False,
            "last_outcome": None,
            "warming_up": False,
            "progress": None,
            "seconds_left": None,
            "written_at": "T",
        }
        doc.update(fields)
        self.run_status.write_text(json.dumps(doc), encoding="ascii")

    def stage(self, job_id: str = "web-1") -> str:
        job = self.store.get_job(job_id, 1)
        assert job is not None
        return job.stage

    def acked(self) -> set[str]:
        return {path.name.removesuffix(".ack") for path in (self.spool_dir / "acks").iterdir()}


@pytest.fixture
def world(tmp_path: Path) -> World:
    made = World(tmp_path)
    yield made
    made.store.close()


def age_files(*paths: Path, seconds: float) -> None:
    then = time.time() - seconds
    for path in paths:
        os.utime(path, (then, then))


def test_a_job_goes_from_sent_to_done_through_every_source(world: World) -> None:
    world.send()
    world.station_status()
    world.tracker.poll()
    assert world.stage() == "sent"
    world.station_takes_the_inbox()
    world.tracker.poll()
    assert world.stage() == "taken"
    world.station_event("received")
    world.station_status(have=(("web-1", 1, "queued"),))
    world.tracker.poll()
    assert world.stage() == "queued"
    world.station_status(have=(("web-1", 1, "ready"),))
    world.tracker.poll()
    assert world.stage() == "ready"
    world.station_status(have=(("web-1", 1, "marking"),))
    world.station_event("started")
    world.tracker.poll()
    assert world.stage() == "started"
    world.station_status(have=())
    world.station_event("done")
    world.tracker.poll()
    job = world.store.get_job("web-1", 1)
    assert job.stage == "done"
    assert [kind for kind, _at, _detail in job.events] == ["received", "started", "done"]


def test_a_refused_job_carries_the_stations_reason(world: World) -> None:
    world.send()
    world.station_takes_the_inbox()
    world.station_event("rejected", detail="The artwork leaves the engrave window.")
    world.station_status()
    world.tracker.poll()
    job = world.store.get_job("web-1", 1)
    assert (job.stage, job.detail) == ("rejected", "The artwork leaves the engrave window.")


def test_events_are_acknowledged_only_for_the_pages_own_jobs(world: World) -> None:
    ours = world.station_event("received", job_id="web-1")
    theirs = world.station_event("received", job_id="j_3kQ9")
    world.station_status()
    world.tracker.poll()
    assert world.acked() == {ours}
    assert theirs not in world.acked()


def test_an_event_is_acknowledged_only_once_it_is_recorded(world: World) -> None:
    def broken(_event: SpoolEvent) -> bool:
        raise OSError("disk full")

    world.store.record_event = broken  # type: ignore[method-assign]
    world.station_event("received")
    world.station_status()
    world.tracker.poll()
    assert world.acked() == set()


def test_an_event_for_a_job_the_page_forgot_is_recorded_and_acknowledged(world: World) -> None:
    event_id = world.station_event("done", job_id="web-forgotten")
    world.station_status()
    world.tracker.poll()
    assert world.acked() == {event_id}


def test_old_status_files_read_as_not_running(world: World) -> None:
    world.station_status(mode="armed", message="Tap the pedal to show the red outline.")
    world.run(mode="armed", message="Tap the pedal to show the red outline.")
    age_files(world.spool_dir / "state" / "status.json", world.run_status, seconds=30)
    view = world.tracker.poll()
    assert view.running is False
    assert view.mode == "not_running"
    assert view.message == "The station is not running."
    assert view.age_s == pytest.approx(30, abs=5)


def test_no_status_at_all_reads_as_not_running(world: World) -> None:
    view = world.tracker.poll()
    assert view.running is False
    assert view.age_s is None


def test_the_run_status_wins_and_shows_progress_while_marking(world: World) -> None:
    world.send()
    world.station_status(mode="marking", message="Engraving: press the pedal only to stop it.")
    world.run(
        mode="marking",
        message="Engraving: press the pedal only to stop it.",
        job={
            "job_id": "web-1",
            "attempt": 1,
            "state": "marking",
            "material": "gold",
            "kind": "order",
            "source": "backend",
        },
        progress=0.4,
        seconds_left=12.0,
        laser_connected=True,
    )
    view = world.tracker.poll()
    assert view.running is True
    assert view.source == "run"
    assert (view.mode, view.progress, view.seconds_left) == ("marking", 0.4, 12.0)
    assert view.message == "Engraving: press the pedal only to stop it."
    assert view.job["ours"] is True
    assert view.job["label"] == "NESS"


def test_a_job_made_at_the_station_is_named_as_not_ours(world: World) -> None:
    world.run(
        mode="laser_off",
        message="Load a gold blank, then switch the laser on.",
        job={
            "job_id": "local-20261119-x",
            "attempt": 1,
            "state": "ready",
            "material": "gold",
            "kind": "test",
            "source": "local",
        },
    )
    view = world.tracker.poll()
    assert view.job["ours"] is False
    assert view.job["label"] is None


def test_the_spool_status_is_used_when_the_run_status_is_missing(world: World) -> None:
    world.station_status(mode="laser_off", message="Load a gold blank, then switch the laser on.")
    view = world.tracker.poll()
    assert (view.running, view.source) == (True, "spool")
    assert view.message == "Load a gold blank, then switch the laser on."
    assert view.progress is None


def test_a_job_taken_but_never_heard_of_becomes_lost(world: World) -> None:
    world.send()
    world.station_takes_the_inbox()
    world.station_status()
    world.tracker.poll()
    world.clock.now += 119.0
    world.station_status()
    world.tracker.poll()
    assert world.stage() == "taken"
    world.clock.now += 2.0
    world.tracker.poll()
    assert world.stage() == "lost"


def test_a_job_gone_from_the_list_without_a_result_becomes_finished(world: World) -> None:
    world.send()
    world.station_takes_the_inbox()
    world.station_status(have=(("web-1", 1, "queued"),))
    world.tracker.poll()
    world.station_status(have=())
    world.tracker.poll()
    world.clock.now += 61.0
    world.station_status(have=())
    world.tracker.poll()
    job = world.store.get_job("web-1", 1)
    assert job.stage == "finished"
    assert "result was not seen" in job.detail


def test_a_job_in_the_inbox_stays_sent_while_the_station_is_stopped(world: World) -> None:
    world.send()
    world.tracker.poll()
    world.clock.now += 1000.0
    world.tracker.poll()
    assert world.stage() == "sent"


def test_a_status_file_dated_in_the_future_reads_as_not_running(world: World) -> None:
    """The Pi has no clock battery: after a power cut its clock can start before the last
    status was written, and the spool's file survives the reboot."""
    world.station_status(mode="armed", message="Tap the pedal to show the red outline.")
    later = time.time() + 3000
    os.utime(world.spool_dir / "state" / "status.json", (later, later))
    view = world.tracker.poll()
    assert view.running is False
    assert view.message == "The station is not running."


def test_a_clock_that_steps_back_does_not_revive_an_old_status(tmp_path: Path) -> None:
    world = World(tmp_path)
    try:
        world.station_status(mode="armed", message="Tap the pedal to show the red outline.")
        age_files(world.spool_dir / "state" / "status.json", seconds=60)
        assert world.tracker.poll().running is False
        world.tracker._wall = lambda: time.time() - 55  # the clock steps back 55 s
        assert world.tracker.poll().running is False  # the file has not changed since
    finally:
        world.store.close()


def test_a_status_seen_changing_is_live_whatever_the_wall_clock_says(tmp_path: Path) -> None:
    world = World(tmp_path)
    try:
        world.tracker._wall = lambda: time.time() - 10 * 86400  # ten days behind
        world.station_status(mode="laser_off", message="Nothing to engrave.")
        world.tracker.poll()
        world.station_status(mode="armed", message="Tap the pedal to show the red outline.")
        view = world.tracker.poll()
        assert (view.running, view.mode) == (True, "armed")
        world.clock.now += 21.0  # the page's own clock: no change seen for 21 s
        assert world.tracker.poll().running is False
    finally:
        world.store.close()


def test_a_value_that_is_not_a_finite_number_is_dropped(world: World) -> None:
    world.station_status()
    world.run_status.write_text(
        '{"mode": "marking", "message": "Engraving: press the pedal only to stop it.", '
        '"progress": NaN, "seconds_left": Infinity}',
        encoding="ascii",
    )
    view = world.tracker.poll()
    assert (view.progress, view.seconds_left) == (None, None)
    json.dumps(view.to_json(), allow_nan=False)  # what the server sends must stay valid JSON


def test_the_last_view_goes_stale_when_following_stops_working() -> None:
    from laserstation.web.tracker import CANNOT_FOLLOW, NOT_RUNNING, LatestView, StationView  # noqa: PLC0415

    clock = Clock()
    latest = LatestView(clock=clock, stale_after_s=10.0)
    assert latest.get().message == NOT_RUNNING
    armed = StationView(
        running=True,
        age_s=1.0,
        source="run",
        mode="armed",
        message="Tap the pedal to show the red outline.",
    )
    latest.set(armed)
    clock.now += 9.0
    assert latest.get() is armed
    clock.now += 2.0  # no successful poll for 11 s
    stale = latest.get()
    assert (stale.running, stale.mode, stale.message) == (False, "not_running", CANNOT_FOLLOW)
