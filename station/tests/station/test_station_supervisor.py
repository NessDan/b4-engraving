"""laserstation.station: the supervisor, with a fake laser loop and a real journal and spool.

The contract is station.md ("station.py" and its Tests line) with station-addendum.md sections
3 (lamps), 4 (the plan checked in this process), 8 (warm-up) and 9 (spool and journal rules).
The test plays the laser loop: it puts ``LoopReport``s and ``JournalRequest``s in the
supervisor's inbox and sets the loop's snapshot, as the real loop would.
"""

from __future__ import annotations

import hashlib
import inspect
import json
import os
import queue
import re
import sqlite3
import stat
import threading
import time
import tomllib
from collections.abc import Callable
from dataclasses import fields as dataclasses_fields
from dataclasses import replace
from pathlib import Path

import pytest

import laserstation
import laserstation.jobs.worker as worker_module
import laserstation.station as station_module
from laserstation import commands
from laserstation.config import StationConfig, station_config_from_dict
from laserstation.errors import ArtworkError, PlanError, StoreError
from laserstation.geometry.profile import ProfileLimits, parse_profile_svg
from laserstation.interlock import (
    HELD_TOO_LONG,
    HOLD_BROKEN,
    LIFT_TO_ENGRAVE,
    PEDAL_SLOW_IN_HOLD,
    PEDAL_UNREADABLE,
    STALLED_DURING_HOLD,
    GateState,
)
from laserstation.jobs import planner as planner_module
from laserstation.jobs.planner import make_plan, plan_digest
from laserstation.jobs.store import BUSY, JobStore
from laserstation.jobs.testgrid import (
    GridAxis,
    GridSpec,
    grid_artwork,
    grid_spec_to_json,
    make_test_grid,
)
from laserstation.jobs.worker import Prepared
from laserstation.laserloop import (
    OFFER_FAILED,
    OPEN_FAILED,
    ArmedJob,
    LoopReport,
    LoopSnapshot,
)
from laserstation.lmc.compiler import compile_mark, compile_preview
from laserstation.lmc.link import LinkMode
from laserstation.model import (
    Job,
    JobState,
    MarkPath,
    Outcome,
    PassSpec,
    PlanPass,
    Problem,
    StationMode,
    StationStatus,
)
from laserstation.spool import Spool, SpoolJob
from laserstation.station import (
    JOURNAL_BROKEN,
    JOURNAL_FAILED,
    JOURNAL_WAIT_S,
    JournalRequest,
    Station,
    check_prepared,
)
from laserstation.ui.indicator import RecordingIndicator

EXAMPLE = Path(laserstation.__file__).resolve().parents[2] / "config" / "station.example.toml"
HEADER = '<?xml version="1.0" encoding="UTF-8"?>\n'
ROOT = (
    'xmlns="http://www.w3.org/2000/svg" width="90mm" height="90mm" viewBox="0 0 90 90" '
    'data-engraving-profile="1"'
)


def svg(path: str) -> bytes:
    return f'{HEADER}<svg {ROOT}><path d="{path}"/></svg>\n'.encode("ascii")


SMALL = svg("M30 25 L40 25 L40 30 L30 30 Z")
OUTSIDE = svg("M0.1 0.1 L5 0.1 L5 5 L0.1 5 Z")
"""Outside the engrave window: rejected when it arrives."""

S = GateState


def make_config(tmp_path: Path, **changes: object) -> StationConfig:
    document = tomllib.loads(EXAMPLE.read_text(encoding="utf-8"))
    for key in ("state_dir", "spool_dir", "run_dir"):
        folder = tmp_path / key
        folder.mkdir(exist_ok=True)
        document[key] = str(folder)
    document["materials"]["gold"]["calibrated"] = True
    document["indicator"]["kind"] = "none"
    document["display"]["kind"] = "none"
    document["gate"]["auto_arm"] = False
    document["gate"]["auto_preview"] = False
    document.update(changes)
    return station_config_from_dict(document, source="test.toml")


def prepare_here(
    job, artwork, profile, jig, field, settings, limits, *, test_spec=None, timeout_s=120.0
) -> Prepared:
    """What the worker child does, in this process."""
    window = ProfileLimits(
        face_width_mm=jig.face_width_mm,
        face_height_mm=jig.face_height_mm,
        engrave_window_mm=jig.engrave_window_mm,
    )
    plan = make_plan(job, parse_profile_svg(artwork, window), profile, jig, field, limits)
    return Prepared(
        plan=plan,
        mark=compile_mark(plan, field, settings),
        preview=compile_preview(plan, field, settings),
    )


def check_here(artwork: bytes, limits: ProfileLimits) -> None:
    """What the worker's child does to check new artwork, in this process."""
    parse_profile_svg(artwork, limits)


def snapshot(state: GateState = S.OFFLINE, **changes: object) -> LoopSnapshot:
    values: dict[str, object] = {
        "heartbeat": 0.0,
        "gate_state": state,
        "fault_kind": None,
        "job_digest": None,
        "deadline": None,
        "seconds_left": None,
        "link_mode": LinkMode.CLOSED if state is S.OFFLINE else LinkMode.IDLE,
        "progress": None,
        "warmup_left_s": None,
        "stopped": False,
    }
    values.update(changes)
    return LoopSnapshot(**values)  # type: ignore[arg-type]


class FakeLoop:
    """Stands in for the laser loop: keeps what the supervisor asks of it."""

    def __init__(self) -> None:
        self.offers: list[tuple[ArmedJob, str]] = []
        self.withdrawals: list[str] = []
        self.answers: list[tuple[str, bool]] = []
        self.requests_answered: list[int] = []
        self.snapshot = snapshot()

    def offer(self, armed: ArmedJob, origin: str) -> None:
        self.offers.append((armed, origin))

    def withdraw(self, reason: str) -> None:
        self.withdrawals.append(reason)

    def journal_result(self, job_digest: str, ok: bool, request: int) -> None:
        self.answers.append((job_digest, ok))
        self.requests_answered.append(request)


class RecordingDisplay:
    def __init__(self) -> None:
        self.frames: list[object] = []

    def show(self, frame: object) -> None:
        self.frames.append(frame)

    def close(self) -> None:
        pass


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


class FakeSimulator:
    def __init__(self) -> None:
        self.calls: list[tuple[str, object]] = []

    def power(self, on: bool) -> tuple[bool, str]:
        self.calls.append(("power", on))
        return True, "The simulated laser is switched on."

    def tap(self) -> tuple[bool, str]:
        self.calls.append(("tap", None))
        return True, "The simulated pedal was tapped."

    def hold(self, seconds: float) -> tuple[bool, str]:
        self.calls.append(("hold", seconds))
        return True, "The simulated pedal is held down."

    def render(self, path: Path) -> tuple[bool, str]:
        self.calls.append(("render", path))
        return True, "The picture is drawn."


class Rig:
    def __init__(
        self,
        tmp_path: Path,
        *,
        prepare: Callable[..., Prepared] = prepare_here,
        config: StationConfig | None = None,
        simulator: object = None,
        recovered: tuple[Job, ...] = (),
        check_artwork: Callable[[bytes, ProfileLimits], None] = check_here,
    ) -> None:
        self.config = config or make_config(tmp_path)
        self.store = JobStore(self.config.journal_path)
        self.spool = Spool(self.config.spool_dir)
        self.spool.ensure_layout()
        self.loop = FakeLoop()
        self.inbox: queue.Queue[object] = queue.Queue()
        self.clock = Clock()
        self.indicator = RecordingIndicator()
        self.display = RecordingDisplay()
        self.station = Station(
            self.config,
            store=self.store,
            spool=self.spool,
            loop=self.loop,
            prepare=prepare,
            indicator=self.indicator,
            display=self.display,
            inbox=self.inbox,
            simulator=simulator,
            clock=self.clock,
            recovered=recovered,
            check_artwork=check_artwork,
        )

    # the spool and the journal

    def send_job(
        self,
        job_id: str = "j1",
        attempt: int = 1,
        *,
        artwork: bytes = SMALL,
        material: str = "gold",
        kind: str = "order",
        sha256: str | None = None,
    ) -> None:
        written = self.spool.write_job(
            SpoolJob(
                job_id=job_id,
                attempt=attempt,
                kind=kind,
                label="NESSDAN",
                order_ref="#1042",
                material=material,
                artwork_sha256=sha256 or hashlib.sha256(artwork).hexdigest(),
                artwork_svg=artwork,
            )
        )
        assert written

    def job(self, job_id: str = "j1", attempt: int = 1) -> Job:
        job = self.store.get_job(job_id, attempt)
        assert job is not None
        return job

    def state(self, job_id: str = "j1", attempt: int = 1) -> JobState:
        return self.job(job_id, attempt).state

    def events(self) -> list[tuple[str, int, str]]:
        return [(e.job_id, e.attempt, e.type) for e in self.spool.read_events(200)]

    def spool_files(self, folder: str) -> list[str]:
        return sorted(p.name for p in (self.config.spool_dir / folder).iterdir())

    # time

    def tick(self, count: int = 1) -> None:
        for _ in range(count):
            self.station.tick()

    def tick_until(self, condition: Callable[[], bool], seconds: float = 20.0) -> None:
        deadline = time.monotonic() + seconds
        while True:
            self.station.tick()
            if condition():
                return
            assert time.monotonic() < deadline, "the awaited moment never came"
            time.sleep(0.01)

    def ready(self, job_id: str = "j1", attempt: int = 1) -> None:
        self.tick_until(lambda: self.store.get_job(job_id, attempt) is not None)
        self.tick_until(lambda: self.state(job_id, attempt) is not JobState.QUEUED)
        assert self.state(job_id, attempt) is JobState.READY

    # the laser loop

    def gate(
        self,
        kind: str,
        was: GateState,
        now: GateState,
        *,
        digest: str | None = None,
        fresh: bool | None = None,
        detail: str = "",
        fault_kind: str | None = None,
        **snapshot_changes: object,
    ) -> None:
        """The gate moved: a report in the inbox, and the loop's snapshot to match."""
        holds_job = now in (S.ARMED, S.PREVIEW, S.HOLDING, S.RELEASING, S.STARTING, S.ENGRAVING)
        self.loop.snapshot = snapshot(
            now,
            job_digest=digest if holds_job else None,
            fault_kind=fault_kind,
            heartbeat=self.clock.now,
            **snapshot_changes,
        )
        self.inbox.put(
            LoopReport(
                kind=kind,
                detail=detail,
                at=self.clock.now,
                job_digest=digest,
                from_state=was,
                gate_state=now,
                fresh=fresh,
            )
        )
        self.tick()

    def power_on(self, *, fresh: bool = True) -> None:
        self.clock.now += 1.0
        self.gate("attached", S.OFFLINE, S.IDLE if fresh else S.SPENT, fresh=fresh)

    @property
    def digest(self) -> str:
        assert self.loop.offers, "nothing was offered"
        return self.loop.offers[-1][0].digest

    def armed(self) -> None:
        if self.store.get_job("j1", 1) is None:
            self.send_job()
        self.ready()
        self.power_on()
        assert [origin for _, origin in self.loop.offers] == ["power_on"]
        self.gate("armed", S.IDLE, S.ARMED, digest=self.digest)

    def previewing(self) -> None:
        self.armed()
        self.gate("preview_on", S.ARMED, S.PREVIEW, digest=self.digest)
        assert self.state() is JobState.PREVIEWING

    def marking(self) -> None:
        self.previewing()
        self.gate("hold_started", S.PREVIEW, S.HOLDING, digest=self.digest)
        self.inbox.put(JournalRequest(self.job()))
        self.tick()
        assert self.loop.answers[-1] == (self.digest, True)
        assert self.state() is JobState.MARKING

    def releasing(self) -> None:
        """The hold has completed: the gate waits for the foot to lift (the owner's decision
        of 2026-11-16: the laser fires on the release after a completed hold)."""
        self.marking()
        self.gate(
            "hold_completed",
            S.HOLDING,
            S.RELEASING,
            digest=self.digest,
            detail=LIFT_TO_ENGRAVE,
            seconds_left=3.0,
        )

    def engraving(self) -> None:
        # Changed for the owner's decision of 2026-11-16: the permit comes on the release in
        # RELEASING, after the completed hold, no longer on the hold in HOLDING.
        self.releasing()
        self.gate("permit_issued", S.RELEASING, S.STARTING, digest=self.digest)
        self.gate("engrave_started", S.STARTING, S.ENGRAVING, digest=self.digest)

    def status_file(self) -> dict[str, object]:
        return json.loads(self.config.status_path.read_text(encoding="ascii"))

    def answer(self, command: commands.Command) -> commands.CommandAnswer:
        command_id = commands.send_command(self.store, command)
        self.tick()
        answer = commands.read_answer(self.config.run_dir, command_id)
        assert answer is not None
        return answer


@pytest.fixture
def rig(tmp_path: Path) -> Rig:
    return Rig(tmp_path)


# ------------------------------------------------------------------ a job's life


def test_a_jobs_whole_life(rig: Rig) -> None:
    rig.send_job()
    rig.ready()
    assert rig.events() == [("j1", 1, "received")]
    assert rig.spool_files("inbox") == []
    assert rig.station.status.mode is StationMode.LASER_OFF
    assert "gold" in rig.station.status.message.lower()

    rig.engraving()
    assert ("j1", 1, "started") in rig.events()
    assert rig.station.status.mode is StationMode.MARKING

    rig.gate("done", S.ENGRAVING, S.SPENT, digest=rig.digest)

    assert rig.state() is JobState.DONE
    assert [event[2] for event in rig.events()] == ["received", "started", "done"]
    status = rig.station.status
    assert status.mode is StationMode.NOT_ARMED
    assert status.last_outcome is Outcome.DONE
    assert "switch the laser off" in status.message.lower()

    rig.gate("detached", S.SPENT, S.OFFLINE)
    assert rig.station.status.last_outcome is None
    assert rig.station.status.mode is StationMode.LASER_OFF


def test_the_offered_job_is_the_prepared_job_with_the_stations_mark_limits(rig: Rig) -> None:
    rig.send_job()
    rig.ready()

    rig.power_on()

    armed, origin = rig.loop.offers[0]
    assert origin == "power_on"
    assert (armed.job.id, armed.job.attempt) == ("j1", 1)
    assert armed.limits == rig.config.mark_limits
    assert armed.prepared.mark.plan_digest == armed.prepared.plan.digest


def test_the_journal_is_written_within_the_hold_before_anything_slow(rig: Rig) -> None:
    rig.previewing()
    for number in range(20):
        rig.send_job(f"later{number}")
    order: list[str] = []
    real_answer = rig.loop.journal_result
    real_take = rig.spool.take_jobs

    def answer(digest: str, ok: bool, request: int) -> None:
        order.append("journal")
        real_answer(digest, ok, request)

    def take_jobs():  # type: ignore[no-untyped-def]
        order.append("spool")
        return real_take()

    rig.loop.journal_result = answer  # type: ignore[method-assign]
    rig.spool.take_jobs = take_jobs  # type: ignore[method-assign]
    rig.loop.snapshot = snapshot(S.HOLDING, job_digest=rig.digest)

    began = time.monotonic()
    rig.inbox.put(JournalRequest(rig.job()))
    rig.station.tick()
    took = time.monotonic() - began

    assert order[:2] == ["journal", "spool"]
    assert rig.loop.answers[-1] == (rig.digest, True)
    assert took < 2.0
    second = JobStore(rig.config.journal_path)  # on disk, seen by another connection
    try:
        job = second.get_job("j1", 1)
        assert job is not None
        assert job.state is JobState.MARKING
    finally:
        second.close()


def test_a_hold_is_recorded_at_once_while_a_slow_artwork_check_runs(tmp_path: Path) -> None:
    """A new job's artwork check can take seconds. It runs off the supervisor's thread, and
    a journal request that comes while the supervisor waits on it is answered at once."""
    check_started = threading.Event()
    release_check = threading.Event()

    def slow_check(artwork: bytes, limits: ProfileLimits) -> None:
        check_started.set()
        release_check.wait(5.0)
        check_here(artwork, limits)

    rig = Rig(tmp_path, check_artwork=slow_check)
    rig.previewing()
    rig.loop.snapshot = snapshot(S.HOLDING, job_digest=rig.digest, heartbeat=rig.clock.now)
    rig.send_job("big")
    job = rig.job()
    asked: list[float] = []
    answered: list[float] = []
    real_answer = rig.loop.journal_result

    def answer(digest: str, ok: bool, request: int) -> None:
        answered.append(time.monotonic())
        real_answer(digest, ok, request)

    def hold_begins() -> None:
        assert check_started.wait(5.0)
        time.sleep(0.02)
        asked.append(time.monotonic())
        rig.inbox.put(JournalRequest(job, 3))

    rig.loop.journal_result = answer  # type: ignore[method-assign]
    helper = threading.Thread(target=hold_begins)
    helper.start()
    try:
        began = time.monotonic()
        rig.tick()
        took = time.monotonic() - began
        helper.join()

        assert answered, "the hold was not recorded during the pass"
        assert answered[0] - asked[0] < 0.2
        assert rig.loop.answers[-1] == (rig.digest, True)
        assert took < 1.0
        assert rig.store.get_job("big", 1) is None  # still being checked
    finally:
        release_check.set()
    rig.tick_until(lambda: rig.store.get_job("big", 1) is not None)
    assert rig.state("big") is JobState.QUEUED


def test_new_artwork_is_checked_in_the_workers_child_by_default(tmp_path: Path) -> None:
    """Unless told otherwise, the station never parses a new job's artwork in its own
    process; the child's refusal comes back with the profile's own reason."""
    default = inspect.signature(Station).parameters["check_artwork"].default
    assert default is worker_module.check_artwork
    rig = Rig(tmp_path, check_artwork=default)
    jig = rig.config.jig
    window = ProfileLimits(
        face_width_mm=jig.face_width_mm,
        face_height_mm=jig.face_height_mm,
        engrave_window_mm=jig.engrave_window_mm,
    )
    with pytest.raises(ArtworkError) as here:
        parse_profile_svg(OUTSIDE, window)

    rig.send_job("outside", artwork=OUTSIDE)
    rig.send_job("inside")
    rig.tick_until(lambda: rig.store.get_job("inside", 1) is not None)

    assert rig.state("outside") is JobState.REJECTED
    assert rig.job("outside").detail == " ".join(str(here.value).split())
    assert rig.state("inside") in (JobState.QUEUED, JobState.READY)


def test_spool_entries_and_commands_are_taken_a_few_at_a_time(rig: Rig) -> None:
    for number in range(30):
        rig.spool.write_cancel(f"never{number}", 1)
    ids = [commands.send_command(rig.store, commands.Arm()) for _ in range(15)]

    rig.tick()

    assert len(rig.spool_files("cancel")) == 30 - station_module.SPOOL_ENTRIES_PER_TICK
    answered = [commands.read_answer(rig.config.run_dir, i) is not None for i in ids]
    assert answered == [True] * station_module.COMMANDS_PER_TICK + [False] * 5
    rig.tick()
    assert rig.spool_files("cancel") == []
    assert all(commands.read_answer(rig.config.run_dir, i) is not None for i in ids)


def test_the_journal_answer_names_the_request_it_answers(rig: Rig) -> None:
    """The laser loop numbers its requests; the answer carries the number back, so the loop
    can tell an answer to this hold from a late one to an earlier hold."""
    rig.previewing()
    rig.gate("hold_started", S.PREVIEW, S.HOLDING, digest=rig.digest)

    rig.inbox.put(JournalRequest(rig.job(), 7))
    rig.tick()

    assert rig.loop.answers[-1] == (rig.digest, True)
    assert rig.loop.requests_answered[-1] == 7


@pytest.mark.slow
def test_a_pass_waits_on_a_journal_another_writer_holds_no_longer_than_its_limit(
    rig: Rig,
) -> None:
    """Added 2026-11-18. On the Pi's SD card one synced commit of ``laserctl`` can hold the
    journal's write lock for seconds. A pass makes several writes (an audit record for each
    report, the hold's record, the commands), and each used to wait SQLite's 5 s busy
    timeout, while ``stationd``'s watchdog stops the laser and the service when a pass takes
    over 5 s. Now the whole pass waits at most ``JOURNAL_WAIT_S``, and the hold asked for
    during it is refused (nothing engraves).

    Changed after the review of 2026-11-18: this test used to end with a hold recorded once
    the lock was free. A failed write now latches the journal's failure until a restart, and
    every later hold is refused even though the journal works again, because a failed write
    can leave the journal behind the gate (station.md, "A failed journal leaves the pedal
    dead")."""
    rig.previewing()
    rig.loop.snapshot = snapshot(S.HOLDING, job_digest=rig.digest, heartbeat=rig.clock.now)
    holder = sqlite3.connect(rig.config.journal_path, isolation_level=None)
    holder.execute("BEGIN IMMEDIATE")
    held_s = JOURNAL_WAIT_S + 2.5
    try:
        for _ in range(3):  # each is audited: a write
            rig.inbox.put(
                LoopReport(
                    kind="tap",
                    at=rig.clock.now,
                    job_digest=rig.digest,
                    from_state=S.PREVIEW,
                    gate_state=S.PREVIEW,
                )
            )
        rig.inbox.put(JournalRequest(rig.job(), 4))
        began = time.monotonic()
        rig.station.tick()
        took = time.monotonic() - began
        time.sleep(max(0.0, held_s - (time.monotonic() - began)))
    finally:
        holder.execute("COMMIT")
        holder.close()

    assert took < JOURNAL_WAIT_S + 1.5, f"one pass waited {took:.1f} s on the journal"
    assert rig.loop.answers[-1] == (rig.digest, False)
    assert rig.state() is JobState.PREVIEWING
    assert rig.station.status.problem is Problem.STATION_ERROR

    rig.inbox.put(JournalRequest(rig.job(), 5))
    rig.tick()

    assert rig.loop.answers[-1] == (rig.digest, False)
    assert rig.state() is JobState.PREVIEWING
    assert rig.station.status.problem is Problem.STATION_ERROR


def test_after_the_journal_fails_no_hold_is_recorded_nothing_is_armed_and_the_pedal_dies(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Added after the review of 2026-11-18. One failed journal write latches STATION_ERROR
    until a restart (problem 6, cleared by "a restart that works"). From then on, although the
    journal works again: every hold is answered False, the job that is armed or previewing is
    withdrawn, and nothing is offered, at power-on or by ``laserctl arm``."""
    rig.previewing()
    rig.loop.snapshot = snapshot(S.HOLDING, job_digest=rig.digest, heartbeat=rig.clock.now)

    def busy(*_args: object, **_kwargs: object) -> object:
        raise StoreError(BUSY)

    monkeypatch.setattr(station_module, "take_commands", busy)
    rig.tick()  # one write of the pass fails: the latch
    monkeypatch.undo()
    assert rig.station.status.problem is Problem.STATION_ERROR
    assert rig.loop.withdrawals == []  # a hold in progress is not withdrawn

    rig.inbox.put(JournalRequest(rig.job(), 6))
    rig.tick()

    # The journal works again, and the hold is refused all the same.
    assert rig.loop.answers[-1] == (rig.digest, False)
    assert rig.state() is JobState.PREVIEWING

    rig.gate("hold_cancelled", S.HOLDING, S.PREVIEW, digest=rig.digest, detail="not recorded")
    assert rig.loop.withdrawals == [JOURNAL_BROKEN]  # back in the preview

    rig.gate("withdrawn", S.PREVIEW, S.SPENT, digest=rig.digest, detail=JOURNAL_BROKEN)
    offers = len(rig.loop.offers)
    answer = rig.answer(commands.Arm())
    assert (answer.ok, answer.message) == (False, JOURNAL_FAILED)
    rig.gate("detached", S.SPENT, S.OFFLINE)
    rig.power_on()
    assert len(rig.loop.offers) == offers  # nothing at power-on either
    assert rig.station.status.problem is Problem.STATION_ERROR


def test_a_journal_request_for_a_job_that_may_not_be_marked_is_refused(rig: Rig) -> None:
    rig.previewing()
    rig.store.transition("j1", 1, JobState.CANCELLED, "gone")

    rig.inbox.put(JournalRequest(rig.job()))
    rig.tick()

    assert rig.loop.answers[-1] == (rig.digest, False)
    assert rig.state() is JobState.CANCELLED


def test_a_hold_let_go_takes_the_job_back_to_previewing(rig: Rig) -> None:
    rig.marking()

    rig.gate("hold_cancelled", S.HOLDING, S.PREVIEW, digest=rig.digest, detail="released early")

    assert rig.state() is JobState.PREVIEWING


def test_a_refused_start_takes_the_job_back_to_ready(rig: Rig) -> None:
    rig.marking()
    rig.gate("permit_issued", S.HOLDING, S.STARTING, digest=rig.digest)

    rig.gate("start_refused", S.STARTING, S.ARMED, digest=rig.digest, detail="no")

    assert rig.state() is JobState.READY
    assert rig.events() == [("j1", 1, "received")]


def test_a_preview_switched_off_takes_the_job_back_to_ready(rig: Rig) -> None:
    rig.previewing()

    rig.gate("preview_off", S.PREVIEW, S.ARMED, digest=rig.digest)

    assert rig.state() is JobState.READY


def test_a_link_fault_while_holding_leaves_the_blank_untouched_and_the_job_waiting(
    rig: Rig,
) -> None:
    rig.marking()

    rig.gate("fault", S.HOLDING, S.FAULT, digest=rig.digest, detail="gone", fault_kind="link")

    assert rig.state() is JobState.READY
    status = rig.station.status
    assert status.mode is StationMode.FAULT
    assert status.problem is Problem.LASER_LINK


def test_a_stop_with_the_pedal_is_interrupted_and_shown_as_stopped(rig: Rig) -> None:
    rig.engraving()

    rig.gate(
        "interrupted", S.ENGRAVING, S.SPENT, digest=rig.digest, detail="Stopped with the pedal."
    )

    assert rig.state() is JobState.INTERRUPTED
    assert rig.job().detail == "Stopped with the pedal."
    assert rig.station.status.last_outcome is Outcome.STOPPED
    assert rig.station.status.problem is None


def test_an_engraving_that_did_not_finish_shows_a_problem_until_the_laser_is_off(
    rig: Rig,
) -> None:
    rig.engraving()

    rig.gate("fault", S.ENGRAVING, S.FAULT, digest=rig.digest, fault_kind="link")
    rig.gate("interrupted", S.ENGRAVING, S.FAULT, digest=rig.digest, detail="The link failed.")

    assert rig.state() is JobState.INTERRUPTED
    assert ("j1", 1, "interrupted") in rig.events()
    assert rig.station.status.last_outcome is Outcome.INTERRUPTED
    rig.gate("detached", S.FAULT, S.OFFLINE)
    status = rig.station.status
    assert status.last_outcome is None
    assert status.problem is None


# ------------------------------------------------------------------------ rejects


def test_jobs_that_fail_a_check_are_rejected_with_the_reason(rig: Rig) -> None:
    rig.send_job("badhash", sha256="0" * 64)
    rig.send_job("outside", artwork=OUTSIDE)
    rig.send_job("unknown", material="silver")
    rig.spool.write_reject("broken", 1, "The artwork was not ASCII.")

    rig.tick()

    for job_id in ("badhash", "outside", "unknown", "broken"):
        assert rig.state(job_id) is JobState.REJECTED, job_id
        assert (job_id, 1, "rejected") in rig.events()
    assert "checksum" in rig.job("badhash").detail
    assert "silver" in rig.job("unknown").detail
    assert rig.job("broken").detail == "The artwork was not ASCII."
    assert rig.spool_files("inbox") == []
    assert rig.spool_files("rejects") == []


def test_an_unreadable_job_file_is_rejected_by_its_name_and_removed(rig: Rig) -> None:
    (rig.config.spool_dir / "inbox" / "junk.1.job.json").write_text("{not json", "ascii")

    rig.tick()

    assert rig.state("junk") is JobState.REJECTED
    assert ("junk", 1, "rejected") in rig.events()
    assert rig.spool_files("inbox") == []


def test_a_finished_job_offered_again_gets_its_final_event_again(rig: Rig) -> None:
    rig.engraving()
    rig.gate("done", S.ENGRAVING, S.SPENT, digest=rig.digest)
    for event in rig.store.pending_events():
        rig.store.ack_event(event.event_id)

    rig.send_job()
    rig.tick()

    assert rig.state() is JobState.DONE
    assert [event.type for event in rig.store.pending_events()] == ["done"]
    assert rig.spool_files("inbox") == []


def test_a_rejected_job_offered_again_is_answered_again(rig: Rig) -> None:
    rig.send_job("outside", artwork=OUTSIDE)
    rig.tick()
    for event in rig.store.pending_events():
        rig.store.ack_event(event.event_id)

    rig.send_job("outside", artwork=OUTSIDE)
    rig.tick()

    assert [event.type for event in rig.store.pending_events()] == ["rejected"]


# ------------------------------------------------------------------------ cancels


def test_a_queued_job_is_cancelled_at_once(rig: Rig) -> None:
    rig.send_job("first")
    rig.send_job("second")
    rig.tick_until(lambda: rig.store.get_job("second", 1) is not None)

    rig.spool.write_cancel("second", 1)
    rig.tick()

    assert rig.state("second") is JobState.CANCELLED
    assert ("second", 1, "cancelled") in rig.events()
    assert rig.spool_files("cancel") == []


def test_a_ready_job_not_yet_offered_is_cancelled_at_once(rig: Rig) -> None:
    rig.send_job()
    rig.ready()

    rig.spool.write_cancel("j1", 1)
    rig.tick()

    assert rig.state() is JobState.CANCELLED
    assert rig.loop.withdrawals == []


@pytest.mark.parametrize("stage", ["armed", "previewing"])
def test_an_armed_job_is_withdrawn_from_the_gate_then_cancelled(rig: Rig, stage: str) -> None:
    {"armed": rig.armed, "previewing": rig.previewing}[stage]()
    was = S.ARMED if stage == "armed" else S.PREVIEW

    rig.spool.write_cancel("j1", 1)
    rig.tick()
    assert rig.loop.withdrawals == ["The job was cancelled."]
    assert rig.state() is not JobState.CANCELLED

    rig.gate("withdrawn", was, S.SPENT, digest=rig.digest, detail="The job was cancelled.")

    assert rig.state() is JobState.CANCELLED
    assert ("j1", 1, "cancelled") in rig.events()


def test_an_offer_that_the_gate_refused_is_still_cancelled(rig: Rig) -> None:
    rig.send_job()
    rig.ready()
    rig.power_on()
    rig.spool.write_cancel("j1", 1)
    rig.tick()

    rig.gate("offer_refused", S.SPENT, S.SPENT, digest=rig.digest, detail="no")

    assert rig.state() is JobState.CANCELLED


def test_a_job_being_engraved_is_left_alone_by_a_cancel(rig: Rig) -> None:
    rig.engraving()

    rig.spool.write_cancel("j1", 1)
    rig.tick()

    assert rig.state() is JobState.MARKING
    assert rig.loop.withdrawals == []
    assert rig.spool_files("cancel") == []
    rig.gate("done", S.ENGRAVING, S.SPENT, digest=rig.digest)
    assert rig.state() is JobState.DONE


@pytest.mark.parametrize(
    ("kind", "now"),
    [("hold_cancelled", S.PREVIEW), ("preview_off", S.ARMED), ("start_refused", S.ARMED)],
)
def test_a_cancel_during_the_hold_waits_and_wins_if_the_engraving_never_starts(
    rig: Rig, kind: str, now: GateState
) -> None:
    rig.marking()
    rig.spool.write_cancel("j1", 1)
    rig.tick()
    assert rig.state() is JobState.MARKING
    assert rig.loop.withdrawals == []
    assert rig.spool_files("cancel") == []
    was = S.HOLDING
    if kind == "start_refused":
        rig.gate("permit_issued", S.HOLDING, S.STARTING, digest=rig.digest)
        was = S.STARTING

    rig.gate(kind, was, now, digest=rig.digest)

    assert rig.loop.withdrawals == ["The job was cancelled."]
    rig.gate("withdrawn", now, S.SPENT, digest=rig.digest)
    assert rig.state() is JobState.CANCELLED
    assert ("j1", 1, "cancelled") in rig.events()


def test_a_cancel_during_the_hold_is_answered_by_started_once_the_engraving_starts(
    rig: Rig,
) -> None:
    rig.marking()
    rig.spool.write_cancel("j1", 1)
    rig.tick()

    rig.gate("permit_issued", S.HOLDING, S.STARTING, digest=rig.digest)
    rig.gate("engrave_started", S.STARTING, S.ENGRAVING, digest=rig.digest)
    rig.gate("done", S.ENGRAVING, S.SPENT, digest=rig.digest)

    assert rig.state() is JobState.DONE
    assert [event[2] for event in rig.events()] == ["received", "started", "done"]
    assert rig.loop.withdrawals == []


def test_laserctl_cancel_during_the_hold_says_the_pedal_is_held(rig: Rig) -> None:
    rig.marking()

    answer = rig.answer(commands.CancelJob(job_id="j1", attempt=1))

    assert answer.ok is False
    assert "pedal is being held" in answer.message
    rig.gate("hold_cancelled", S.HOLDING, S.PREVIEW, digest=rig.digest)
    rig.gate("withdrawn", S.PREVIEW, S.SPENT, digest=rig.digest)
    assert rig.state() is JobState.CANCELLED


def test_a_cancel_for_a_job_the_station_never_had_is_answered_cancelled(rig: Rig) -> None:
    rig.spool.write_cancel("never", 3)

    rig.tick()

    assert ("never", 3, "cancelled") in rig.events()
    assert rig.store.get_job("never", 3) is None
    assert rig.spool_files("cancel") == []


def test_a_cancel_for_a_finished_job_gets_its_final_event_again(rig: Rig) -> None:
    rig.send_job("outside", artwork=OUTSIDE)
    rig.tick()
    for event in rig.store.pending_events():
        rig.store.ack_event(event.event_id)

    rig.spool.write_cancel("outside", 1)
    rig.tick()

    assert [event.type for event in rig.store.pending_events()] == ["rejected"]


# ------------------------------------------------------- choosing and preparing


def test_uncalibrated_materials_still_run_immediately(rig: Rig) -> None:
    """Calibration is informational; any configured material prepares and becomes READY."""
    rig.send_job("blackjob", material="black")
    rig.ready("blackjob")

    assert rig.state("blackjob") is JobState.READY
    assert rig.station.status.problem is None
    assert rig.station.status.job is not None
    assert rig.station.status.job.id == "blackjob"


def test_a_local_test_job_runs_on_an_uncalibrated_material(rig: Rig) -> None:
    """Local test jobs run on any configured material."""
    job = Job(
        id="grid",
        attempt=1,
        source="local",
        kind="test",
        label="G1",
        order_ref="",
        material="black",
        artwork_sha256=hashlib.sha256(SMALL).hexdigest(),
        state=JobState.QUEUED,
        created_at="",
    )
    assert rig.store.add_job(job, SMALL)

    rig.ready("grid")


def test_a_spooled_job_with_custom_passes_runs_for_an_unknown_material_slug(rig: Rig) -> None:
    """Custom presets created in the web UI carry their own validated passes."""
    passes = (
        {
            "name": "fill",
            "kind": "hatch",
            "power_pct": 75.0,
            "speed_mm_s": 1000.0,
            "frequency_khz": 40.0,
            "line_spacing_mm": 0.03,
            "angle_deg": 45.0,
            "bidirectional": True,
        },
    )
    job = SpoolJob(
        job_id="custom1",
        attempt=1,
        kind="order",
        label="C1",
        order_ref="web",
        material="my-titanium",
        artwork_sha256=hashlib.sha256(SMALL).hexdigest(),
        artwork_svg=SMALL,
        passes=passes,
    )
    assert rig.spool.write_job(job)
    rig.ready("custom1")
    assert rig.state("custom1") is JobState.READY


def test_a_job_that_cannot_be_prepared_fails_with_the_reason(tmp_path: Path) -> None:
    def refuse(*args: object, **kwargs: object) -> Prepared:
        raise ArtworkError("This design took too long to prepare.")

    rig = Rig(tmp_path, prepare=refuse)
    rig.send_job()
    rig.tick_until(lambda: rig.store.get_job("j1", 1) is not None)

    rig.tick_until(lambda: rig.state() is JobState.FAILED)

    assert rig.job().detail == "This design took too long to prepare."
    assert ("j1", 1, "failed") in rig.events()


def test_a_plan_from_the_child_is_checked_again_here_before_any_offer(tmp_path: Path) -> None:
    def forged(*args: object, **kwargs: object) -> Prepared:
        prepared = prepare_here(*args, **kwargs)  # type: ignore[arg-type]
        plan = replace(prepared.plan, est_seconds=prepared.plan.est_seconds / 10)
        return replace(prepared, plan=plan)

    rig = Rig(tmp_path, prepare=forged)
    rig.send_job()
    rig.tick_until(lambda: rig.store.get_job("j1", 1) is not None)

    rig.tick_until(lambda: rig.state() is JobState.FAILED)
    rig.power_on()

    assert "s" in rig.job().detail
    assert rig.loop.offers == []


def local_test_job(job_id: str = "grid", material: str = "gold") -> Job:
    return Job(
        id=job_id,
        attempt=1,
        source="local",
        kind="test",
        label="G1",
        order_ref="",
        material=material,
        artwork_sha256=hashlib.sha256(SMALL).hexdigest(),
        state=JobState.QUEUED,
        created_at="",
    )


def honest(config: StationConfig, job: Job, artwork: bytes = SMALL) -> Prepared:
    return prepare_here(
        job,
        artwork,
        config.materials[job.material],
        config.jig,
        config.field,
        config.controller,
        config.plan_limits,
    )


def rebuilt(prepared: Prepared, config: StationConfig, **changes: object) -> Prepared:
    """A plan changed as an untrusted child could change it, with matching bytes and digest."""
    plan = replace(prepared.plan, **changes)
    if "passes" in changes:
        bounds, mark_length, jump_length, mark_seconds = planner_module._measure(plan.passes)
        plan = replace(
            plan,
            bounds_mm=bounds,
            mark_length_mm=mark_length,
            jump_length_mm=jump_length,
            est_seconds=mark_seconds + jump_length / config.plan_limits.jump_speed_mm_s,
        )
    plan = replace(plan, digest=plan_digest(plan.passes, plan.preview))
    return Prepared(
        plan=plan,
        mark=compile_mark(plan, config.field, config.controller),
        preview=compile_preview(plan, config.field, config.controller),
    )


@pytest.mark.parametrize("rotation_deg", [0.0, 30.0, 90.0, 215.0])
def test_an_honest_plan_passes_the_checks_made_here_with_any_jig_rotation(
    tmp_path: Path, rotation_deg: float
) -> None:
    """With a turned jig the red outline is the face's box turned with it, not the box of the
    marks: the check holds the marks inside the outline, whatever its angle."""
    document = tomllib.loads(EXAMPLE.read_text(encoding="utf-8"))
    document["jig"]["rotation_deg"] = rotation_deg
    config = make_config(tmp_path, jig=document["jig"])
    job = local_test_job(material="gold")
    artwork = svg("M20 15 L60 15 L40 50 Z")

    check_prepared(honest(config, job, artwork), job, config)


def test_a_plan_whose_marks_leave_its_red_outline_is_refused(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    job = local_test_job()
    prepared = honest(config, job)
    xs = [x for x, _ in prepared.plan.preview]
    ys = [y for _, y in prepared.plan.preview]
    middle = ((min(xs) + max(xs)) / 2, (min(ys) + max(ys)) / 2)
    shrunk = tuple(
        (middle[0] + (x - middle[0]) * 0.8, middle[1] + (y - middle[1]) * 0.8)
        for x, y in prepared.plan.preview
    )

    with pytest.raises(PlanError, match="red outline"):
        check_prepared(rebuilt(prepared, config, preview=shrunk), job, config)


@pytest.mark.parametrize(
    "outline",
    [
        ((0.0, 0.0), (1.0, 1.0)),
        ((0.0, 0.0), (5.0, 0.0), (10.0, 0.0), (0.0, 0.0)),
        ((-40.0, -40.0), (40.0, 40.0), (40.0, -40.0), (-40.0, 40.0)),
    ],
    ids=["two corners", "no area", "crossed"],
)
def test_a_red_outline_that_is_not_a_plain_shape_is_refused(
    tmp_path: Path, outline: tuple[tuple[float, float], ...]
) -> None:
    config = make_config(tmp_path)
    job = local_test_job()
    prepared = honest(config, job)

    with pytest.raises(PlanError):
        check_prepared(rebuilt(prepared, config, preview=outline), job, config)


def test_a_pass_named_or_set_other_than_the_material_is_refused(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    job = local_test_job()
    prepared = honest(config, job)
    (fill,) = prepared.plan.passes

    # Changes that keep every limit of check_plan, the time and the lengths: only the
    # comparison with the material can catch them.
    hotter = PlanPass(fill.name, replace(fill.params, power_pct=60.0), fill.paths)
    other_frequency = PlanPass(fill.name, replace(fill.params, frequency_khz=50.0), fill.paths)
    renamed = PlanPass("other", fill.params, fill.paths)
    for plan_pass in (hotter, other_frequency, renamed):
        with pytest.raises(PlanError, match="material"):
            check_prepared(rebuilt(prepared, config, passes=(plan_pass,)), job, config)


def grid_spec(config: StationConfig) -> GridSpec:
    base = config.materials["gold"].passes[0]
    return GridSpec(
        grid_id="G1-GOLD-A",
        rows=GridAxis("power_pct", (20.0, 30.0)),
        columns=GridAxis("speed_mm_s", (800.0, 1200.0)),
        base=base,
        label=PassSpec(name="label", kind="contour", params=base.params),
    )


def test_a_test_grid_is_held_to_its_own_settings(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    job = local_test_job()
    spec = grid_spec(config)
    plan = make_test_grid(job, spec, config.jig, config.field, config.plan_limits)
    prepared = Prepared(
        plan=plan,
        mark=compile_mark(plan, config.field, config.controller),
        preview=compile_preview(plan, config.field, config.controller),
    )
    text = grid_spec_to_json(spec)

    check_prepared(prepared, job, config, test_spec=text)

    first = plan.passes[0]
    hotter = PlanPass(first.name, replace(first.params, power_pct=60.0), first.paths)
    with pytest.raises(PlanError):
        check_prepared(
            rebuilt(prepared, config, passes=(hotter, *plan.passes[1:])),
            job,
            config,
            test_spec=text,
        )
    with pytest.raises(PlanError):  # a grid's plan is not the material's plan
        check_prepared(prepared, job, config)


def test_a_job_whose_bytes_the_link_refused_fails(rig: Rig) -> None:
    rig.send_job()
    rig.ready()
    rig.power_on()

    rig.gate(OFFER_FAILED, S.IDLE, S.IDLE, digest=rig.digest, detail="Chunk 0 is wrong.")

    assert rig.state() is JobState.FAILED
    assert rig.job().detail == "Chunk 0 is wrong."


# ------------------------------------------------------------- arming


def test_a_controller_that_was_already_on_arms_nothing(rig: Rig) -> None:
    rig.send_job()
    rig.ready()

    rig.power_on(fresh=False)

    assert rig.loop.offers == []
    status = rig.station.status
    assert status.mode is StationMode.NOT_ARMED
    assert "switch the laser off and on" in status.message.lower()


def test_a_job_that_became_ready_after_the_laser_came_on_is_not_offered(rig: Rig) -> None:
    rig.power_on()
    rig.send_job()

    rig.ready()
    rig.tick(3)

    assert rig.loop.offers == []
    assert "switch the laser off and on" in rig.station.status.message.lower()


def test_a_report_that_arrives_after_the_job_became_ready_still_needs_the_job_first(
    rig: Rig,
) -> None:
    rig.send_job()
    rig.ready()
    rig.clock.now -= 10.0  # the controller appeared before the job became ready

    rig.gate("attached", S.OFFLINE, S.IDLE, fresh=True)

    assert rig.loop.offers == []


def test_laserctl_arm_offers_the_ready_job_as_a_local_offer(rig: Rig) -> None:
    rig.send_job()
    rig.ready()
    rig.power_on(fresh=False)

    answer = rig.answer(commands.Arm())

    assert answer.ok is True
    assert [origin for _, origin in rig.loop.offers] == ["local"]


def test_laserctl_arm_is_refused_with_the_laser_off(rig: Rig) -> None:
    rig.send_job()
    rig.ready()

    answer = rig.answer(commands.Arm())

    assert answer.ok is False
    assert "laser" in answer.message.lower()
    assert rig.loop.offers == []


# ---------------------------------------------------------------- the lamps


def test_lamps_that_may_lie_stop_anything_arming_and_say_so(rig: Rig) -> None:
    rig.send_job()
    rig.ready()
    rig.indicator.healthy = False
    rig.clock.now += 10.0

    rig.power_on()

    assert rig.loop.offers == []
    status = rig.station.status
    assert status.problem is Problem.STATION_ERROR
    assert status.problem_detail == "The lamps are not working."


@pytest.mark.parametrize("stage", ["armed", "previewing"])
def test_lamps_that_fail_while_armed_withdraw_the_job_and_keep_it(rig: Rig, stage: str) -> None:
    {"armed": rig.armed, "previewing": rig.previewing}[stage]()
    was = S.ARMED if stage == "armed" else S.PREVIEW

    rig.indicator.healthy = False
    rig.tick(2)

    assert rig.loop.withdrawals == ["The lamps are not working."]
    rig.gate("withdrawn", was, S.SPENT, digest=rig.digest)
    assert rig.state() is JobState.READY


def test_lamps_that_fail_during_the_hold_leave_it_alone(rig: Rig) -> None:
    rig.marking()

    rig.indicator.healthy = False
    rig.tick(2)

    assert rig.loop.withdrawals == []
    assert rig.state() is JobState.MARKING


# ------------------------------------------------------------- the status


def test_the_warm_up_is_shown_with_the_seconds_left(rig: Rig) -> None:
    rig.armed()

    rig.loop.snapshot = snapshot(S.ARMED, job_digest=rig.digest, warmup_left_s=39.2)
    rig.tick()

    status = rig.station.status
    assert status.warming_up is True
    assert status.message == "Warming up: wait 40 s, then tap."


# What the operator is told when the pedal did not do what he wanted. Added after review
# (interlock D3, D5, D6 and D9; the designer's ruling 4). The reasons once reached only
# the audit log, and the screen kept saying "Hold the pedal for 2 s to engrave".


@pytest.mark.parametrize(
    ("kind", "was", "now", "detail", "words"),
    [
        ("hold_ignored", S.PREVIEW, S.PREVIEW, "The preview has only just started.", "wait"),
        ("hold_ignored", S.PREVIEW, S.PREVIEW, "The laser is still warming up.", "warming"),
        ("hold_ignored", S.PREVIEW, S.PREVIEW, "The red outline has not been traced yet.", "wait"),
        ("hold_cancelled", S.HOLDING, S.PREVIEW, "released early", "2 s"),
        ("hold_cancelled", S.HOLDING, S.PREVIEW, "The job was not recorded in time.", "again"),
        ("hold_cancelled", S.HOLDING, S.PREVIEW, "The job could not be recorded.", "again"),
        # Added for the verifiers' start attack D6 of 2026-11-17: a hold that can no longer
        # complete ends at once, in its own words.
        ("hold_cancelled", S.HOLDING, S.PREVIEW, HOLD_BROKEN, "the pedal reading broke"),
        # Added for the owner's decision of 2026-11-16: the hold now ends at the release, in
        # RELEASING, and these are the reasons a release did not engrave.
        ("hold_cancelled", S.RELEASING, S.PREVIEW, HELD_TOO_LONG, "held too long"),
        ("hold_cancelled", S.RELEASING, S.PREVIEW, "The job was not recorded in time.", "again"),
        ("hold_cancelled", S.RELEASING, S.PREVIEW, "The preview stopped.", "again"),
        ("hold_cancelled", S.RELEASING, S.PREVIEW, "The press was not a clean one.", "again"),
        (
            "start_refused",
            S.STARTING,
            S.ARMED,
            "Input bit 0 is not at its resting value: the laser may be reporting a fault.",
            "input bit 0",
        ),
    ],
)
def test_why_a_hold_did_not_engrave_is_shown_for_about_five_seconds(
    rig: Rig, kind: str, was: GateState, now: GateState, detail: str, words: str
) -> None:
    if was is S.PREVIEW:
        rig.previewing()
    elif was is S.HOLDING:
        rig.marking()
    else:
        # The owner's decision of 2026-11-16: the permit comes on the release, in RELEASING.
        rig.releasing()
        if was is S.STARTING:
            rig.gate("permit_issued", S.RELEASING, S.STARTING, digest=rig.digest)

    rig.gate(kind, was, now, digest=rig.digest, detail=detail)

    message = rig.station.status.message
    assert words in message.lower(), message
    # What to do: let go, or lift the foot (since the release engraves), then hold again.
    todo = ("let go", "hold the pedal", "lift your foot", "then hold again")
    assert any(step in message.lower() for step in todo), message
    assert message.endswith("."), message
    assert len(message) <= 200
    assert rig.status_file()["message"] == message
    assert rig.station.status.notice == message  # the screen's "NOT ENGRAVED" (SCR-4)
    rig.clock.now += 4.0
    rig.tick()
    assert rig.station.status.message == message
    rig.clock.now += 2.0
    rig.tick()
    assert rig.station.status.message != message
    assert rig.station.status.notice == ""


def test_a_foot_on_the_pedal_at_arming_is_shown_with_what_to_do(rig: Rig) -> None:
    rig.armed()

    rig.loop.snapshot = snapshot(S.ARMED, job_digest=rig.digest, pedal_trusted=False)
    rig.tick()

    message = rig.station.status.message
    assert "foot off the pedal" in message
    assert "switch the laser off and on" in message
    # Carried as a field too, so the small screen cannot say "TAP FOR RED DOT" (SCR-4).
    assert rig.station.status.pedal_ignored
    assert not rig.station.status.pedal_read_slowly


def test_a_pedal_that_cannot_be_read_reliably_is_shown_and_not_blamed(rig: Rig) -> None:
    rig.previewing()
    assert not rig.station.status.pedal_read_slowly

    rig.loop.snapshot = snapshot(S.PREVIEW, job_digest=rig.digest, pedal_reads_slow=True)
    rig.tick()
    assert "cannot be read reliably" in rig.station.status.message
    assert rig.station.status.pedal_read_slowly
    assert not rig.station.status.pedal_ignored

    # He keeps holding, as he was told: at stuck_s the gate stops with a pedal fault. The
    # screen must not then say the pedal is stuck.
    rig.clock.now += 10.0
    rig.gate(
        "fault",
        S.PREVIEW,
        S.FAULT,
        digest=rig.digest,
        detail="The pedal is stuck down.",
        fault_kind="pedal",
        pedal_reads_slow=True,
    )
    status = rig.station.status
    assert status.problem is Problem.PEDAL
    assert "cannot be read reliably" in status.message or "could not be read" in status.message
    assert "held down" not in status.message


def test_a_foot_kept_down_after_the_laser_started_is_told_what_happened(rig: Rig) -> None:
    rig.engraving()
    # Changed for the owner's decision of 2026-11-16: the laser starts only once the foot
    # has lifted, so while it engraves he is told that a press stops it, no longer to lift.
    assert "press the pedal only to stop" in rig.station.status.message.lower()

    rig.gate(
        "interrupted",
        S.ENGRAVING,
        S.FAULT,
        digest=rig.digest,
        detail="The pedal is stuck down or unstable.",
        fault_kind="pedal",
    )
    rig.gate(
        "fault",
        S.ENGRAVING,
        S.FAULT,
        digest=rig.digest,
        detail="The pedal is stuck down.",
        fault_kind="pedal",
    )

    message = rig.station.status.message
    assert "stayed down" in message
    assert "10 s" in message
    assert "lift your foot" in message.lower()
    assert "blank" in message
    assert rig.state() is JobState.INTERRUPTED


def test_the_hold_counts_down_then_says_lift_your_foot_then_press_only_to_stop(
    rig: Rig,
) -> None:
    """Rewritten for the owner's decision of 2026-11-16 (the laser fires on the release after
    a completed hold). It was test_the_holding_message_says_to_lift_the_foot_once_the_laser_
    starts, which asked for "lift your foot" during the hold: lifting then now engraves
    nothing. What he reads at each step: "Keep holding: N s" in whole seconds, then "Lift
    your foot to engrave.", then, engraving, that a press stops it."""
    rig.marking()
    rig.loop.snapshot = replace(rig.loop.snapshot, seconds_left=1.6)
    rig.tick()
    assert rig.station.status.mode is StationMode.HOLDING
    assert rig.station.status.message == "Keep holding: 2 s"
    rig.loop.snapshot = replace(rig.loop.snapshot, seconds_left=0.4)
    rig.tick()
    assert rig.station.status.message == "Keep holding: 1 s"
    rig.loop.snapshot = replace(rig.loop.snapshot, seconds_left=0.0)
    rig.tick()
    assert rig.station.status.message == "Keep holding: 1 s"  # never "0 s"

    rig.gate("hold_completed", S.HOLDING, S.RELEASING, digest=rig.digest, detail=LIFT_TO_ENGRAVE)
    status = rig.station.status
    assert status.mode is StationMode.RELEASING
    assert status.message == "Lift your foot to engrave."
    assert rig.state() is JobState.MARKING  # one hold: completing it is not its end

    rig.gate("permit_issued", S.RELEASING, S.STARTING, digest=rig.digest)
    rig.gate("engrave_started", S.STARTING, S.ENGRAVING, digest=rig.digest)
    assert rig.station.status.message == "Engraving: press the pedal only to stop it."
    assert rig.state() is JobState.MARKING
    assert ("j1", 1, "started") in rig.events()


def test_what_he_reads_at_each_step_of_the_gesture_fits_the_screen_uncut(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Tap, hold, lift (the owner's decision of 2026-11-16): the red dot's sentence, the
    countdown, "Lift your foot to engrave.", the engraving's and the held-too-long sentence
    each fit the large screen whole; the first wording of the red dot's was cut off."""
    from laserstation.ui import display  # noqa: PLC0415  (loads Pillow)

    cut: list[str] = []
    real = display._shorten

    def recording(text: str, font: object, width: float) -> str:
        out = real(text, font, width)  # type: ignore[arg-type]
        if out != text:
            cut.append(text)
        return out

    monkeypatch.setattr(display, "_shorten", recording)
    shown: list[str] = []

    def look() -> None:
        status = rig.station.status
        shown.append(status.message)
        for size in ((480, 320), (800, 480)):
            display.render_frame(status, size=size, materials=rig.config.materials)

    rig.previewing()
    look()
    rig.loop.snapshot = replace(rig.loop.snapshot, warmup_left_s=40.0)
    rig.tick()
    look()
    rig.loop.snapshot = replace(rig.loop.snapshot, warmup_left_s=None)
    rig.gate("hold_started", S.PREVIEW, S.HOLDING, digest=rig.digest, seconds_left=1.6)
    look()
    rig.gate("hold_completed", S.HOLDING, S.RELEASING, digest=rig.digest, detail=LIFT_TO_ENGRAVE)
    look()
    rig.gate("hold_cancelled", S.RELEASING, S.PREVIEW, digest=rig.digest, detail=HELD_TOO_LONG)
    look()
    rig.gate("hold_started", S.PREVIEW, S.HOLDING, digest=rig.digest)
    rig.gate("hold_completed", S.HOLDING, S.RELEASING, digest=rig.digest)
    rig.gate("permit_issued", S.RELEASING, S.STARTING, digest=rig.digest)
    rig.gate("engrave_started", S.STARTING, S.ENGRAVING, digest=rig.digest)
    look()

    assert shown == [
        "Hold 2 s, then lift to engrave; tap to stop the red dot.",
        "Warming up: wait 40 s, then hold 2 s and lift to engrave.",
        "Keep holding: 2 s",
        "Lift your foot to engrave.",
        "Held too long: lift, then hold again.",
        "Engraving: press the pedal only to stop it.",
    ]
    assert cut == []


def test_the_holds_countdown_is_not_written_out_as_a_change_of_its_own(rig: Rig) -> None:
    """Each change of the status writes the status file and the spool; the hold is when the
    supervisor must answer the laser loop at once, so "2 s" turning into "1 s" is not one."""
    rig.marking()
    rig.loop.snapshot = replace(rig.loop.snapshot, seconds_left=1.6)
    rig.tick()
    assert rig.status_file()["message"] == "Keep holding: 2 s"
    rig.clock.now += 1.0
    rig.loop.snapshot = replace(rig.loop.snapshot, seconds_left=0.6)
    rig.tick()
    assert rig.station.status.message == "Keep holding: 1 s"
    assert rig.status_file()["message"] == "Keep holding: 2 s"  # not written again yet
    rig.clock.now += 5.0
    rig.tick()
    assert rig.status_file()["message"] == "Keep holding: 1 s"  # the 5 s rewrite


def test_the_status_says_releasing_here_and_holding_to_the_backend(rig: Rig) -> None:
    """The device API has no "releasing": the backend is sent "holding" with the station's
    own message, while status.json, laserctl and install.sh see the real mode."""
    rig.releasing()
    rig.clock.now += 6.0
    rig.tick()

    assert rig.status_file()["mode"] == "releasing"
    sent = rig.spool.read_status()
    assert sent is not None
    assert sent.station["mode"] == "holding"
    assert sent.station["message"] == "Lift your foot to engrave."


DEVICE_API_MODES = frozenset(
    {
        "starting",
        "not_commissioned",
        "laser_off",
        "not_armed",
        "armed",
        "preview",
        "holding",
        "marking",
        "fault",
        "unknown",
    }
)
"""``station.mode`` as docs/device-api.md lists it, written out here so the test also runs
from a release on the Pi, which has no docs folder."""


def test_every_station_mode_is_sent_as_one_the_device_api_knows() -> None:
    api = Path(laserstation.__file__).resolve().parents[3] / "docs" / "device-api.md"
    if api.is_file():  # the list above is the document's
        line = next(
            text
            for text in api.read_text(encoding="utf-8").splitlines()
            if "`station.mode` is one of" in text
        )
        assert set(re.findall(r"`([a-z_]+)`", line.split(":", 1)[1])) == DEVICE_API_MODES
    for mode in StationMode:
        block = station_module.station_block(StationStatus(mode=mode, message="A."), "garage")
        assert block["mode"] in DEVICE_API_MODES, (mode, block["mode"])
        if mode is not StationMode.RELEASING:
            assert block["mode"] == mode.value


def test_a_release_after_the_window_is_shown_as_held_too_long(rig: Rig) -> None:
    rig.releasing()
    assert rig.state() is JobState.MARKING

    rig.gate("hold_cancelled", S.RELEASING, S.PREVIEW, digest=rig.digest, detail=HELD_TOO_LONG)

    status = rig.station.status
    assert rig.state() is JobState.PREVIEWING
    assert status.mode is StationMode.PREVIEW
    assert status.message == "Held too long: lift, then hold again."
    assert status.notice == "Held too long: lift, then hold again."
    rig.clock.now += 6.0
    rig.tick()
    assert rig.station.status.notice == ""


def test_a_hold_ended_in_releasing_without_a_start_puts_the_job_back(rig: Rig) -> None:
    rig.releasing()

    rig.gate(
        "hold_cancelled",
        S.RELEASING,
        S.PREVIEW,
        digest=rig.digest,
        detail="The job was not recorded in time.",
    )

    assert rig.state() is JobState.PREVIEWING
    assert "the job was not recorded in time" in rig.station.status.message
    assert ("j1", 1, "started") not in rig.events()


@pytest.mark.parametrize("was", [S.HOLDING, S.RELEASING])
def test_a_stall_during_the_hold_says_nothing_was_engraved_and_what_to_do(
    rig: Rig, was: GateState
) -> None:
    """The owner's ruling 7: a stall in the hold ends the red dot (ARMED) and the operator is
    told; the job waits again."""
    if was is S.RELEASING:
        rig.releasing()
    else:
        rig.marking()

    rig.gate("preview_off", was, S.ARMED, digest=rig.digest, detail=STALLED_DURING_HOLD)

    status = rig.station.status
    assert rig.state() is JobState.READY
    assert status.mode is StationMode.ARMED
    assert status.message == STALLED_DURING_HOLD
    assert status.notice == STALLED_DURING_HOLD


@pytest.mark.parametrize("was", [S.HOLDING, S.RELEASING])
def test_a_pedal_read_too_slowly_during_the_hold_says_nothing_was_engraved_and_what_to_do(
    rig: Rig, was: GateState
) -> None:
    """Added for the verifiers' defect D2 of 2026-11-17: the gate now ends a hold whose pedal
    readings fail to cover it (row 31c). The red dot goes out, and the operator must be told
    why, as for a stall in the hold."""
    if was is S.RELEASING:
        rig.releasing()
    else:
        rig.marking()

    rig.gate("preview_off", was, S.ARMED, digest=rig.digest, detail=PEDAL_SLOW_IN_HOLD)

    status = rig.station.status
    assert rig.state() is JobState.READY
    assert status.mode is StationMode.ARMED
    assert status.message == PEDAL_SLOW_IN_HOLD
    assert status.notice == PEDAL_SLOW_IN_HOLD


@pytest.mark.parametrize(
    ("detail", "said"),
    [
        (
            "The pedal still reads pressed: the laser starts only once the foot has lifted.",
            "lift your foot, tap, then hold again",
        ),
        (
            "The station stalled before the laser started: tap, then hold again.",
            "The station stalled before the laser started: tap, then hold again.",
        ),
    ],
    ids=["pedal-still-pressed", "stalled-before-start"],
)
def test_a_start_the_link_refused_says_why_in_its_own_sentence(
    rig: Rig, detail: str, said: str
) -> None:
    rig.releasing()
    rig.gate("permit_issued", S.RELEASING, S.STARTING, digest=rig.digest)

    rig.gate("start_refused", S.STARTING, S.ARMED, digest=rig.digest, detail=detail)

    message = rig.station.status.message
    assert said in message
    assert "(" not in message  # not a sentence wrapped in another
    assert rig.state() is JobState.READY


def test_a_pedal_that_cannot_be_read_while_engraving_scraps_the_blank(rig: Rig) -> None:
    """The owner's ruling 9 (built on the designer's recommendation): the gate stops the
    job; the supervisor shows it as an interruption like any other."""
    rig.engraving()

    rig.gate("interrupted", S.ENGRAVING, S.SPENT, digest=rig.digest, detail=PEDAL_UNREADABLE)

    status = rig.station.status
    assert rig.state() is JobState.INTERRUPTED
    assert rig.job().detail == PEDAL_UNREADABLE
    assert status.last_outcome is Outcome.INTERRUPTED
    assert status.problem is Problem.JOB_INTERRUPTED


def test_a_cancel_while_the_foot_is_to_lift_is_kept_until_the_hold_ends(rig: Rig) -> None:
    rig.releasing()

    answer = rig.answer(commands.CancelJob(job_id="j1", attempt=1))

    assert answer.ok is False
    assert "being held" in answer.message
    rig.gate("hold_cancelled", S.RELEASING, S.PREVIEW, digest=rig.digest, detail=HELD_TOO_LONG)
    assert rig.loop.withdrawals  # the job waits again: the kept cancel is carried out
    rig.gate("withdrawn", S.PREVIEW, S.SPENT, digest=rig.digest, detail="The job was cancelled.")
    assert rig.state() is JobState.CANCELLED


def test_a_stall_while_engraving_is_an_interruption_not_a_pedal_stop(rig: Rig) -> None:
    """Added after review (interlock D1): the gate now ends an engraving that stalled, in
    SPENT, as a pedal stop does; only a stop with the pedal is shown as STOPPED."""
    rig.engraving()

    rig.gate(
        "interrupted",
        S.ENGRAVING,
        S.SPENT,
        digest=rig.digest,
        detail="The station stalled while engraving.",
    )

    status = rig.station.status
    assert rig.state() is JobState.INTERRUPTED
    assert status.last_outcome is Outcome.INTERRUPTED
    assert status.problem is Problem.JOB_INTERRUPTED


def test_the_status_file_is_written_whole_and_readable_by_everyone(rig: Rig) -> None:
    rig.send_job()
    rig.ready()

    document = rig.status_file()

    assert document["mode"] == "laser_off"
    assert document["problem"] is None
    for key in ("message", "written_at", "job", "queue_length", "laser_connected"):
        assert key in document
    assert [p.name for p in rig.config.run_dir.iterdir() if p.name.startswith(".")] == []
    if os.name == "posix":
        assert stat.S_IMODE(rig.config.status_path.stat().st_mode) == 0o644


def test_the_status_reaches_the_lamps_the_screen_and_the_fetcher(rig: Rig) -> None:
    rig.send_job()
    rig.ready()

    assert rig.indicator.frames
    assert rig.display.frames
    status = rig.spool.read_status()
    assert status is not None
    assert status.station["mode"] == "laser_off"
    assert status.station["current_job"] == {"job_id": "j1", "attempt": 1}
    assert status.have == (("j1", 1, "ready"),)


def test_hardware_mode_before_commissioning_says_so(tmp_path: Path) -> None:
    config = make_config(tmp_path, mode="hardware")
    rig = Rig(tmp_path, config=config)

    rig.tick()

    assert rig.station.status.mode is StationMode.NOT_COMMISSIONED
    assert rig.station.status.problem is Problem.NOT_COMMISSIONED


def test_a_configuration_marked_commissioned_without_its_rules_says_not_commissioned(
    tmp_path: Path,
) -> None:
    config = replace(make_config(tmp_path, mode="hardware"), commissioned=True)
    rig = Rig(tmp_path, config=config)

    rig.tick()

    status = rig.station.status
    assert status.mode is StationMode.NOT_COMMISSIONED
    assert status.problem is Problem.NOT_COMMISSIONED
    assert "pedal_bit" in status.problem_detail


def test_a_stopped_laser_loop_is_never_reported_as_a_live_pedal(rig: Rig) -> None:
    rig.armed()

    rig.loop.snapshot = replace(rig.loop.snapshot, stopped=True, link_mode=LinkMode.CLOSED)
    rig.station.finish()

    status = rig.spool.read_status()
    assert status is not None
    assert status.station["mode"] == "starting"
    assert status.station["message"] == "The station is stopping."
    assert status.station["laser_connected"] is False


# ------------------------------------------------------------ the spool's rules


def test_events_are_written_acknowledged_and_written_again_when_lost(rig: Rig) -> None:
    rig.send_job()
    rig.tick()
    (event,) = rig.spool.read_events()
    outbox = rig.config.spool_dir / "outbox" / f"{event.event_id}.event.json"
    outbox.unlink()

    rig.clock.now += 6.0
    rig.tick()
    assert outbox.exists()

    rig.spool.write_ack(event.event_id)
    rig.tick()

    assert not outbox.exists()
    assert rig.store.pending_events() == []
    assert rig.spool_files("acks") == []
    rig.clock.now += 6.0
    rig.tick()
    assert not outbox.exists()


def test_a_spool_that_cannot_be_written_shows_a_station_error_and_the_rest_goes_on(
    rig: Rig,
) -> None:
    outbox = rig.config.spool_dir / "outbox"
    outbox.rmdir()
    rig.send_job()

    rig.tick()

    assert rig.state() in (JobState.QUEUED, JobState.READY)
    assert rig.station.status.problem is Problem.STATION_ERROR
    outbox.mkdir()
    rig.clock.now += 6.0
    rig.tick()
    assert rig.station.status.problem is None
    assert rig.events() == [("j1", 1, "received")]


def test_restart_recovery_from_each_state(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    store = JobStore(config.journal_path)
    for number, state in enumerate(["ready", "previewing", "started", "marking"]):
        job = Job(
            id=f"was-{state}",
            attempt=1,
            source="backend",
            kind="order",
            label="X",
            order_ref="",
            material="gold",
            artwork_sha256=hashlib.sha256(SMALL).hexdigest(),
            state=JobState.QUEUED,
            created_at="",
        )
        store.add_job(job, SMALL)
        moves = {"ready": 1, "previewing": 2, "started": 3, "marking": 3}[state]
        for target in (JobState.READY, JobState.PREVIEWING, JobState.MARKING)[:moves]:
            store.transition(job.id, 1, target)
        if state == "started":
            store.mark_started(job.id, 1)
        assert number >= 0
    store.close()

    reopened = JobStore(config.journal_path)
    reopened.recover_after_restart()
    reopened.close()
    rig = Rig(tmp_path, config=config)
    rig.ready("was-ready")

    assert rig.state("was-previewing") is JobState.QUEUED
    assert rig.state("was-started") is JobState.INTERRUPTED
    assert rig.state("was-marking") is JobState.INTERRUPTED
    assert "Check the blank" in rig.job("was-marking").detail
    assert ("was-started", 1, "interrupted") in rig.events()
    assert ("was-marking", 1, "interrupted") in rig.events()


def journal_after_restart(config: StationConfig, *, engraving: bool) -> tuple[Job, ...]:
    """A journal whose one job was being engraved (or only waiting) when the station stopped,
    opened again as stationd does: what ``recover_after_restart`` changed."""
    store = JobStore(config.journal_path)
    job = Job(
        id="was-busy",
        attempt=1,
        source="backend",
        kind="order",
        label="X",
        order_ref="",
        material="gold",
        artwork_sha256=hashlib.sha256(SMALL).hexdigest(),
        state=JobState.QUEUED,
        created_at="",
    )
    store.add_job(job, SMALL)
    targets = (JobState.READY, JobState.PREVIEWING, JobState.MARKING)
    for target in targets if engraving else targets[:1]:
        store.transition(job.id, 1, target)
    if engraving:
        store.mark_started(job.id, 1)
    store.close()
    reopened = JobStore(config.journal_path)
    try:
        return tuple(reopened.recover_after_restart())
    finally:
        reopened.close()


def test_a_job_a_restart_interrupted_is_shown_while_the_laser_is_on(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    recovered = journal_after_restart(config, engraving=True)
    rig = Rig(tmp_path, config=config, recovered=recovered)
    rig.tick()
    assert rig.station.status.problem is None  # the laser is off

    rig.power_on(fresh=False)  # it was still on when the station came back

    status = rig.station.status
    assert status.problem is Problem.JOB_INTERRUPTED
    assert status.last_outcome is Outcome.INTERRUPTED
    assert status.message == (
        "The engraving did not finish. Switch the laser off and look at the blank."
    )
    rig.gate("detached", S.SPENT, S.OFFLINE)
    rig.power_on()
    assert rig.station.status.problem is None  # switching the laser off cleared it


def test_nothing_arms_while_an_interrupted_engraving_is_shown(tmp_path: Path) -> None:
    """JOB_INTERRUPTED asks the operator to switch the laser off and look at the blank. Until
    that switch-off, neither a power-on nor laserctl arm makes the pedal live, and arm says
    why."""
    config = make_config(tmp_path)
    recovered = journal_after_restart(config, engraving=True)
    rig = Rig(tmp_path, config=config, recovered=recovered)
    rig.send_job()
    rig.ready()

    rig.power_on()  # the first power-on since the restart
    assert rig.loop.offers == []
    assert rig.station.status.problem is Problem.JOB_INTERRUPTED
    rig.gate("arm_window_closed", S.IDLE, S.SPENT)
    answer = rig.answer(commands.Arm())

    assert answer.ok is False
    assert "look at the blank" in answer.message
    assert rig.loop.offers == []


def test_an_interruption_in_this_run_also_stops_laserctl_arm_until_the_laser_is_off(
    rig: Rig,
) -> None:
    rig.engraving()
    rig.gate("fault", S.ENGRAVING, S.FAULT, digest=rig.digest, fault_kind="link")
    rig.gate("interrupted", S.ENGRAVING, S.FAULT, digest=rig.digest, detail="The link failed.")
    rig.send_job("j2")
    rig.ready("j2")
    rig.loop.snapshot = snapshot(S.SPENT, heartbeat=rig.clock.now)

    answer = rig.answer(commands.Arm())

    assert answer.ok is False
    assert len(rig.loop.offers) == 1  # only the first job's power-on offer
    rig.gate("detached", S.SPENT, S.OFFLINE)
    rig.power_on(fresh=False)
    assert rig.answer(commands.Arm()).ok is True


def test_a_restart_that_interrupted_nothing_shows_no_problem(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    recovered = journal_after_restart(config, engraving=False)
    assert [job.state for job in recovered] == [JobState.QUEUED]
    rig = Rig(tmp_path, config=config, recovered=recovered)

    rig.power_on(fresh=False)

    assert rig.station.status.problem is None
    assert rig.station.status.last_outcome is None


# --------------------------------------------------------- local commands


def test_simulated_commands_are_refused_in_hardware_mode(tmp_path: Path) -> None:
    rig = Rig(tmp_path, config=make_config(tmp_path, mode="hardware"))

    answer = rig.answer(commands.SimTap())

    assert answer.ok is False
    assert answer.message == commands.NOT_SIMULATED


def test_simulated_commands_work_the_simulated_laser(tmp_path: Path) -> None:
    simulator = FakeSimulator()
    rig = Rig(tmp_path, simulator=simulator)

    assert rig.answer(commands.SimPower(on=True)).ok
    assert rig.answer(commands.SimTap()).ok
    assert rig.answer(commands.SimHold(seconds=2.5)).ok
    picture = rig.answer(commands.SimRender(file_name="render.png"))

    assert picture.ok
    assert picture.path == str(rig.config.run_dir / "render.png")
    assert simulator.calls == [
        ("power", True),
        ("tap", None),
        ("hold", 2.5),
        ("render", rig.config.run_dir / "render.png"),
    ]


def test_laserctl_cancel_cancels_one_job_and_says_so(rig: Rig) -> None:
    rig.send_job()
    rig.tick_until(lambda: rig.store.get_job("j1", 1) is not None)

    answer = rig.answer(commands.CancelJob(job_id="j1", attempt=1))
    unknown = rig.answer(commands.CancelJob(job_id="nothing", attempt=1))

    assert answer.ok is True
    assert rig.state() is JobState.CANCELLED
    assert unknown.ok is False


def test_laserctl_cancel_all_waiting_cancels_every_job_not_started(rig: Rig) -> None:
    for job_id in ("a", "b", "c"):
        rig.send_job(job_id)
    rig.tick_until(lambda: rig.store.get_job("c", 1) is not None)

    answer = rig.answer(commands.CancelAllWaiting())

    assert answer.ok is True
    assert {rig.state(job_id) for job_id in ("a", "b", "c")} == {JobState.CANCELLED}


def test_a_command_the_station_does_not_know_is_answered_not_done(rig: Rig) -> None:
    command_id = rig.store.put_command("launch", now=True)
    rig.tick()

    answer = commands.read_answer(rig.config.run_dir, command_id)

    assert answer is not None
    assert answer.ok is False


# ---------------------------------------------------------------- audit


def test_every_report_from_the_laser_loop_is_audited(rig: Rig) -> None:
    rig.engraving()
    rig.gate(OPEN_FAILED, S.OFFLINE, S.OFFLINE, detail="The controller could not be opened.")

    kinds = [record["kind"] for record in rig.store.recent_audit(100)]

    for kind in ("attached", "armed", "preview_on", "hold_started", "engrave_started"):
        assert kind in kinds
    assert OPEN_FAILED in kinds


# ------------------------------------------- the dark-mark trial (2026-11-28, jobs.md)
#
# Research grid D on gold: two crossed passes per cell under a dose cap of 7.0 J/mm2 per
# pass, for one local test job made by ``laserctl testgrid --dark-trial``. Every other job,
# whatever its plan or its stored spec says, keeps the station's own 1.0.


def dark_spec(config: StationConfig, **changes: object) -> GridSpec:
    """Grid D's cells at 100 % power: 6.67 J/mm2 per pass in the hottest one."""
    gold = config.materials["gold"].passes[0]
    base = replace(gold, params=replace(gold.params, power_pct=100.0), line_spacing_mm=0.02)
    spec = GridSpec(
        grid_id="D-P100",
        rows=GridAxis("speed_mm_s", (150.0, 1000.0)),
        columns=GridAxis("frequency_khz", (30.0, 60.0)),
        base=base,
        label=PassSpec(name="label", kind="contour", params=gold.params),
        cell_mm=2.5,
        gap_mm=0.5,
        dark_trial=True,
    )
    return replace(spec, **changes)


def grid_job(config: StationConfig, spec: GridSpec, **changes: object) -> tuple[Job, bytes]:
    """The job ``laserctl testgrid`` stores for ``spec``, and its placeholder artwork."""
    artwork = grid_artwork(spec, config.jig)
    job = replace(local_test_job(), artwork_sha256=hashlib.sha256(artwork).hexdigest())
    return replace(job, **changes), artwork


def prepared_grid(config: StationConfig, job: Job, spec: GridSpec) -> Prepared:
    plan = make_test_grid(job, spec, config.jig, config.field, config.plan_limits)
    return Prepared(
        plan=plan,
        mark=compile_mark(plan, config.field, config.controller),
        preview=compile_preview(plan, config.field, config.controller),
    )


def test_a_dark_trial_from_the_real_child_passes_the_stations_checks(tmp_path: Path) -> None:
    """The whole path of the one job that may have the raised cap: the worker child makes
    the plan and the bytes, the plan file carries the flag back, and the trusted process
    accepts it because this job's stored spec and artwork say it is a trial."""
    config = make_config(tmp_path)
    spec = dark_spec(config)
    job, artwork = grid_job(config, spec)
    text = grid_spec_to_json(spec)

    prepared = worker_module.prepare_job(
        job,
        artwork,
        config.materials["gold"],
        config.jig,
        config.field,
        config.controller,
        config.plan_limits,
        test_spec=text,
    )

    assert prepared.plan.dark_trial is True
    assert len(prepared.plan.passes) == 2 * 4 + 1
    check_prepared(prepared, job, config, test_spec=text)


def test_a_dark_trial_job_runs_through_the_station_to_ready(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    spec = dark_spec(config)
    job, artwork = grid_job(config, spec)

    def as_the_child(*args: object, **kwargs: object) -> Prepared:
        return prepared_grid(config, job, spec)

    rig = Rig(tmp_path, prepare=as_the_child, config=config)
    assert rig.store.add_job(job, artwork, test_spec=grid_spec_to_json(spec))

    rig.ready(job.id)


def test_the_raised_cap_is_for_that_job_only(tmp_path: Path) -> None:
    """The same hot plan under any other job is refused by the station's own check."""
    base_config = make_config(tmp_path)
    config = replace(
        base_config,
        plan_limits=replace(
            base_config.plan_limits,
            max_dose_j_mm2=1.0,
            max_line_energy_j_mm=0.04,
        ),
    )
    spec = dark_spec(config)
    job, _artwork = grid_job(config, spec)
    prepared = prepared_grid(config, job, spec)
    text = grid_spec_to_json(spec)
    plain_text = grid_spec_to_json(replace(spec, dark_trial=False))

    check_prepared(prepared, job, config, test_spec=text)
    with pytest.raises(PlanError, match="says it is a dark-mark trial"):
        check_prepared(prepared, job, config)  # a job with no grid spec at all
    with pytest.raises(PlanError, match="says it is a dark-mark trial"):
        check_prepared(prepared, job, config, test_spec=plain_text)  # an ordinary grid job
    stripped = replace(prepared, plan=replace(prepared.plan, dark_trial=False))
    with pytest.raises(PlanError, match="max_line_energy_j_mm"):
        check_prepared(stripped, job, config, test_spec=plain_text)
    with pytest.raises(PlanError, match="does not say so"):
        check_prepared(stripped, job, config, test_spec=text)


def test_a_material_jobs_plan_that_claims_the_trial_is_refused(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    job = local_test_job()
    prepared = honest(config, job)
    forged = replace(prepared, plan=replace(prepared.plan, dark_trial=True))

    check_prepared(prepared, job, config)
    with pytest.raises(PlanError, match="says it is a dark-mark trial"):
        check_prepared(forged, job, config)


def test_an_ordinary_grids_plan_that_claims_the_trial_is_refused(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    spec = grid_spec(config)
    job, _artwork = grid_job(config, spec)
    prepared = prepared_grid(config, job, spec)
    forged = replace(prepared, plan=replace(prepared.plan, dark_trial=True))
    text = grid_spec_to_json(spec)

    check_prepared(prepared, job, config, test_spec=text)
    with pytest.raises(PlanError, match="says it is a dark-mark trial"):
        check_prepared(forged, job, config, test_spec=text)


def test_a_stored_spec_tampered_to_claim_the_trial_is_refused_not_obeyed(
    tmp_path: Path,
) -> None:
    """An ordinary grid job whose stored spec is edited to say ``dark_trial``: the job's
    artwork, fixed when the job was made, does not name that spec, so the station refuses
    the job. It does so whatever the child hands back."""
    config = make_config(tmp_path)
    plain = replace(dark_spec(config), dark_trial=False)
    job, _artwork = grid_job(config, plain)  # made as an ordinary grid job
    tampered = grid_spec_to_json(replace(plain, dark_trial=True))
    trial_job, _ = grid_job(config, replace(plain, dark_trial=True))
    hot = prepared_grid(config, trial_job, replace(plain, dark_trial=True))

    assert (hot.plan.job_id, hot.plan.attempt) == (job.id, job.attempt)
    with pytest.raises(PlanError, match="was not made as one"):
        check_prepared(hot, job, config, test_spec=tampered)


def test_a_trial_spec_made_hotter_after_the_job_was_stored_is_refused(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    spec = dark_spec(config)
    job, _artwork = grid_job(config, spec)
    hotter = replace(spec, rows=GridAxis("speed_mm_s", (145.0, 1000.0)))
    hot_job, _ = grid_job(config, hotter)
    hot = prepared_grid(config, hot_job, hotter)

    with pytest.raises(PlanError, match="was not made as one"):
        check_prepared(hot, job, config, test_spec=grid_spec_to_json(hotter))


def test_a_backend_job_cannot_be_given_the_trial_even_with_a_spec_and_its_artwork(
    tmp_path: Path,
) -> None:
    """Everything a trial has, on a job from the backend: the store refuses to keep the
    spec, and the station's own check refuses it even if it were there."""
    config = make_config(tmp_path)
    spec = dark_spec(config)
    job, artwork = grid_job(config, spec, source="backend", kind="order")
    text = grid_spec_to_json(spec)
    local_job, _ = grid_job(config, spec)
    prepared = prepared_grid(config, local_job, spec)

    store = JobStore(config.journal_path)
    try:
        with pytest.raises(StoreError, match="Only a test job"):
            store.add_job(job, artwork, test_spec=text)
    finally:
        store.close()
    with pytest.raises(PlanError, match="Only a local test job"):
        check_prepared(prepared, job, config, test_spec=text)


def test_a_job_from_the_spool_never_has_a_grid_spec_so_never_the_trial(rig: Rig) -> None:
    """The spool is the only way in for the web page. It accepts optional custom passes,
    non-emitting red-preview preferences, and ordinary test grid specs, never a dark-mark
    trial flag or dark-trial grid spec."""
    assert [field.name for field in dataclasses_fields(SpoolJob)] == [
        "job_id",
        "attempt",
        "kind",
        "label",
        "order_ref",
        "material",
        "artwork_sha256",
        "artwork_svg",
        "passes",
        "test_spec",
        "preview",
    ]
    rig.send_job("plain")
    rig.ready("plain")
    assert rig.store.get_test_spec("plain", 1) is None

    spec = dark_spec(rig.config)
    document = {
        "job_id": "sneaky",
        "attempt": 1,
        "kind": "test",
        "label": "D",
        "order_ref": "",
        "material": "gold",
        "artwork_sha256": hashlib.sha256(SMALL).hexdigest(),
        "artwork_svg": SMALL.decode("ascii"),
    }
    for extra in ({"dark_trial": True}, {"test_spec": grid_spec_to_json(spec)}):
        path = rig.config.spool_dir / "inbox" / "sneaky.1.job.json"
        path.write_text(json.dumps({**document, **extra}), encoding="ascii")
        rig.tick_until(lambda path=path: not path.exists())
        rejected = rig.store.get_job("sneaky", 1)
        assert rejected is None or rejected.state is JobState.REJECTED
        assert rig.store.get_test_spec("sneaky", 1) is None


def test_a_spool_job_whose_journal_row_is_given_a_trial_spec_fails_and_is_never_offered(
    tmp_path: Path,
) -> None:
    """A job from the backend, with a dark-trial spec written straight into its journal row
    and a child that hands back the hot plan: the station refuses it before any offer."""
    config = make_config(tmp_path)
    spec = dark_spec(config)
    text = grid_spec_to_json(spec)
    local_job, _ = grid_job(config, spec)
    release = threading.Event()

    def hostile(job: Job, *args: object, **kwargs: object) -> Prepared:
        release.wait(20.0)
        prepared = prepared_grid(config, local_job, spec)
        return rebuilt(prepared, config, job_id=job.id, attempt=job.attempt)

    rig = Rig(tmp_path, prepare=hostile, config=config)
    rig.send_job()
    rig.tick_until(lambda: rig.store.get_job("j1", 1) is not None)
    connection = sqlite3.connect(config.journal_path)
    try:
        connection.execute("UPDATE jobs SET test_spec = ? WHERE job_id = 'j1'", (text,))
        connection.commit()
    finally:
        connection.close()
    release.set()

    rig.tick_until(lambda: rig.state() is not JobState.QUEUED)
    rig.power_on()

    assert rig.state() is JobState.FAILED
    assert rig.loop.offers == []


def test_stale_arm_and_sim_commands_are_refused_while_cancels_still_run(tmp_path: Path) -> None:
    """Commands that make the pedal live or drive the simulator expire after MAX_COMMAND_AGE_S;
    cancels never expire."""
    sim = FakeSimulator()
    rig = Rig(tmp_path, simulator=sim)
    rig.send_job("j1")
    rig.send_job("j2")
    rig.ready("j1")
    rig.gate("attached", S.OFFLINE, S.SPENT, fresh=False)

    old = "2026-11-16T00:00:00Z"
    connection = sqlite3.connect(rig.config.journal_path)
    try:
        with connection:
            arm_id = connection.execute(
                "INSERT INTO commands (at, name, args) VALUES (?, 'arm', '{}')", (old,)
            ).lastrowid
            tap_id = connection.execute(
                "INSERT INTO commands (at, name, args) VALUES (?, 'sim_tap', '{}')", (old,)
            ).lastrowid
            cancel_id = connection.execute(
                "INSERT INTO commands (at, name, args) VALUES (?, 'cancel', ?)",
                (old, json.dumps({"job_id": "j2", "attempt": 1})),
            ).lastrowid
    finally:
        connection.close()
    assert arm_id is not None
    assert tap_id is not None
    assert cancel_id is not None

    rig.tick()

    arm_answer = commands.read_answer(rig.config.run_dir, arm_id)
    tap_answer = commands.read_answer(rig.config.run_dir, tap_id)
    cancel_answer = commands.read_answer(rig.config.run_dir, cancel_id)
    assert arm_answer is not None
    assert not arm_answer.ok
    assert "too long" in arm_answer.message
    assert tap_answer is not None
    assert not tap_answer.ok
    assert "too long" in tap_answer.message
    assert cancel_answer is not None
    assert cancel_answer.ok
    assert rig.loop.offers == []
    assert sim.calls == []
    assert rig.state("j2") is JobState.CANCELLED


def test_check_prepared_enforces_engrave_window_preview_plan_and_hatch_spacing(
    tmp_path: Path,
) -> None:
    config = make_config(tmp_path)
    job = local_test_job()
    prepared = honest(config, job)

    # Preview outline reaching outside jig.engrave_window_mm while still inside field.window_mm.
    wide_outline = ((-44.5, -44.5), (44.5, -44.5), (44.5, 44.5), (-44.5, 44.5))
    with pytest.raises(PlanError, match="engrave window"):
        check_prepared(rebuilt(prepared, config, preview=wide_outline), job, config)

    # Preview bytes compiled for another plan's outline are caught before arming.
    other = honest(config, job, svg("M10 10 L20 10 L20 20 L10 20 Z"))
    mismatched_preview = replace(prepared, preview=other.preview)
    with pytest.raises(PlanError):
        check_prepared(mismatched_preview, job, config)

    # Hatch pass with lines packed closer than the material's line_spacing_mm is refused.
    (fill,) = prepared.plan.passes
    tight_paths = (
        MarkPath(((0.0, 0.0), (5.0, 0.0))),
        MarkPath(((0.0, 0.01), (5.0, 0.01))),
    )
    tight_pass = PlanPass(fill.name, fill.params, tight_paths)
    with pytest.raises(PlanError):
        check_prepared(rebuilt(prepared, config, passes=(tight_pass,)), job, config)

    # In a dark-mark trial, a label pass redrawn as dense hatch lines over 1.0 J/mm2 is refused.
    strict = replace(
        config,
        plan_limits=replace(
            config.plan_limits,
            max_dose_j_mm2=1.0,
            max_line_energy_j_mm=0.04,
        ),
    )
    spec = dark_spec(strict)
    trial_job, _ = grid_job(strict, spec)
    trial_prepared = prepared_grid(strict, trial_job, spec)
    label_pass = trial_prepared.plan.passes[-1]
    dense_label_paths = tuple(MarkPath(((0.0, y * 0.005), (4.0, y * 0.005))) for y in range(20))
    forged_label = PlanPass(label_pass.name, label_pass.params, dense_label_paths)
    forged_passes = (*trial_prepared.plan.passes[:-1], forged_label)
    with pytest.raises(PlanError, match="max_dose_j_mm2"):
        check_prepared(
            rebuilt(trial_prepared, strict, passes=forged_passes),
            trial_job,
            strict,
            test_spec=grid_spec_to_json(spec),
        )
