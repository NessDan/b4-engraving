"""Everything the page knows about its jobs and the station, from every source it may read.

Four sources, combined on every ``poll`` (once a second, from the server's own thread):

1. **The outbox** (``Spool.read_events``): the station's events. Each event for one of the
   page's own jobs (ids starting ``web-``) is recorded in the page's store and then, and only
   then, acknowledged (``Spool.write_ack``), so the station can forget it. Events for other jobs
   (the backend's) are left alone, for the fetcher.
2. **The spool's status** (``Spool.read_status``): the station's state in the device API's
   words, and ``have``, every unfinished spool job with its state (queued, ready, previewing,
   marking).
3. **The inbox**: while a job's file is still there, the station has not taken it yet.
4. **The run folder's status file** (``/run/laser-station/status.json``, readable by everyone):
   the same state with the real mode, the full sentence, the problem's detail, progress and
   time left while engraving, and the job the station shows even when it was made there.

**Fresh or not.** The station rewrites both status files at least every 5 s. A file counts as
fresh only while the page has seen it change (a new file, time or size) within ``FRESH_S``, on
the page's own monotonic clock. The one exception is the first sight, when the page has just
started: a file whose modification time is 0 to ``FRESH_S`` old by the wall clock counts as
changed then. The Pi has no clock battery, so the wall clock alone could make an old file look
new: one dated in the future after a power cut, or a clock that stepped back. When neither file
is fresh the page says the station is not running, and infers nothing from what is missing.
Timers (``TAKEN_LOST_S``, ``GONE_FINISHED_S``) run on the monotonic clock and start again when
the page restarts.

``LatestView`` hands the last view to the server's threads, and stops vouching for it when
following the station has failed for ``STALE_VIEW_S``.
"""

from __future__ import annotations

import contextlib
import json
import logging
import math
import os
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path

from laserstation.spool import STATE, STATUS_NAME, Spool, SpoolStatus
from laserstation.web.store import WebStore

WEB_PREFIX = "web-"
FRESH_S = 20.0
TAKEN_LOST_S = 120.0
GONE_FINISHED_S = 60.0
MAX_RUN_STATUS_BYTES = 65_536
EVENTS_PER_POLL = 200
STALE_VIEW_S = 10.0
NOT_RUNNING = "The station is not running."
CANNOT_FOLLOW = "The page cannot read the station's status right now."
LOST = "The station took this job but has said nothing about it."
FINISHED_UNSEEN = "The station finished with this job; its result was not seen."
_AT_THE_STATION = ("received", "queued", "ready", "previewing", "marking", "started")

_LOG = logging.getLogger(__name__)


@dataclass(frozen=True)
class StationView:
    running: bool
    age_s: float | None
    """Seconds since the station last wrote its status; None if it never did."""
    source: str | None
    """"run" (the run folder's file), "spool" or None."""
    mode: str
    message: str
    """The station's own sentence, as on its screen; ``NOT_RUNNING`` when it is stopped."""
    problem: str | None = None
    problem_detail: str = ""
    laser_connected: bool | None = None
    last_outcome: str | None = None
    warming_up: bool | None = None
    can_button_arm: bool = False
    progress: float | None = None
    seconds_left: float | None = None
    queue_length: int | None = None
    job: dict[str, object] | None = None
    """The job the station shows: job_id, attempt, state, material, kind, source, and
    ``ours`` with our ``label``."""

    def to_json(self) -> dict[str, object]:
        return {
            "running": self.running,
            "age_s": None if self.age_s is None else round(self.age_s, 1),
            "source": self.source,
            "mode": self.mode,
            "message": self.message,
            "problem": self.problem,
            "problem_detail": self.problem_detail,
            "laser_connected": self.laser_connected,
            "last_outcome": self.last_outcome,
            "warming_up": self.warming_up,
            "can_button_arm": self.can_button_arm,
            "progress": self.progress,
            "seconds_left": self.seconds_left,
            "queue_length": self.queue_length,
            "job": self.job,
        }


class Tracker:
    """See the module docstring. ``poll`` is called from one thread at a time."""

    def __init__(
        self,
        spool: Spool,
        store: WebStore,
        *,
        spool_dir: Path,
        run_status: Path,
        clock: Callable[[], float] = time.monotonic,
        wall: Callable[[], float] = time.time,
    ) -> None:
        self._spool = spool
        self._store = store
        self._spool_dir = spool_dir
        self._run_status = run_status
        self._clock = clock
        self._wall = wall
        self._taken_at: dict[tuple[str, int], float] = {}
        self._gone_since: dict[tuple[str, int], float] = {}
        self._complained: set[str] = set()
        self._spool_seen = _Seen()
        self._run_seen = _Seen()

    def poll(self) -> StationView:
        now, wall = self._clock(), self._wall()
        spool_path = self._spool_dir / STATE / STATUS_NAME
        spool_fresh, spool_age = self._spool_seen.look(spool_path, now, wall)
        run_fresh, run_age = self._run_seen.look(self._run_status, now, wall)
        spool_status = self._spool.read_status() if spool_fresh else None
        run_doc = read_run_status(self._run_status) if run_fresh else None
        spool_fresh = spool_status is not None
        run_fresh = run_doc is not None
        self._take_events()
        have = (
            {(j, a): state for j, a, state in spool_status.have if j.startswith(WEB_PREFIX)}
            if spool_fresh and spool_status is not None
            else None
        )
        if have is not None:
            for (job_id, attempt), state in have.items():
                self._store.set_stage(job_id, attempt, state)
        self._look_at_the_inbox(now, station_running=spool_fresh)
        if have is not None:
            self._look_for_jobs_gone(now, have)
        if run_fresh and run_doc is not None:
            return self._view_from_run(run_doc, run_age)
        if spool_fresh and spool_status is not None:
            return self._view_from_spool(spool_status, spool_age)
        ages = [age for age in (run_age, spool_age) if age is not None]
        return StationView(
            running=False,
            age_s=min(ages) if ages else None,
            source=None,
            mode="not_running",
            message=NOT_RUNNING,
        )

    # ------------------------------------------------------------------------ sources

    def _take_events(self) -> None:
        try:
            events = self._spool.read_events(limit=EVENTS_PER_POLL)
        except Exception:
            self._complain("events", "The station's events could not be read.")
            return
        for event in events:
            if not event.job_id.startswith(WEB_PREFIX):
                continue
            try:
                self._store.record_event(event)
            except Exception:
                self._complain("record", "An event from the station could not be recorded.")
                continue
            try:
                self._spool.write_ack(event.event_id)
            except Exception:
                self._complain("ack", "An event from the station could not be acknowledged.")

    def _look_at_the_inbox(self, now: float, *, station_running: bool) -> None:
        seen: set[tuple[str, int]] = set()
        for job in self._store.jobs_in(("sent", "taken")):
            pair = (job.job_id, job.attempt)
            name = f"{job.job_id}.{job.attempt}.job.json"
            if job.stage == "sent":
                if os.path.lexists(self._spool_dir / "inbox" / name):
                    continue
                self._store.set_stage(*pair, "taken")
                self._taken_at[pair] = now
                seen.add(pair)
                continue
            seen.add(pair)
            taken_at = self._taken_at.setdefault(pair, now)
            if station_running and now - taken_at > TAKEN_LOST_S:
                self._store.set_stage(*pair, "lost", LOST)
                self._taken_at.pop(pair, None)
                seen.discard(pair)
        for pair in list(self._taken_at):
            if pair not in seen:
                del self._taken_at[pair]

    def _look_for_jobs_gone(self, now: float, have: Mapping[tuple[str, int], str]) -> None:
        seen: set[tuple[str, int]] = set()
        for job in self._store.jobs_in(_AT_THE_STATION):
            pair = (job.job_id, job.attempt)
            if pair in have:
                self._gone_since.pop(pair, None)
                continue
            seen.add(pair)
            since = self._gone_since.setdefault(pair, now)
            if now - since > GONE_FINISHED_S:
                self._store.set_stage(*pair, "finished", FINISHED_UNSEEN)
                self._gone_since.pop(pair, None)
                seen.discard(pair)
        for pair in list(self._gone_since):
            if pair not in seen:
                del self._gone_since[pair]

    # ------------------------------------------------------------------------- views

    def _view_from_run(self, doc: Mapping[str, object], age: float | None) -> StationView:
        job = doc.get("job")
        return StationView(
            running=True,
            age_s=age,
            source="run",
            mode=_text(doc.get("mode"), "unknown"),
            message=_text(doc.get("message"), ""),
            problem=_text_or_none(doc.get("problem")),
            problem_detail=_text(doc.get("problem_detail"), ""),
            laser_connected=_bool_or_none(doc.get("laser_connected")),
            last_outcome=_text_or_none(doc.get("last_outcome")),
            warming_up=_bool_or_none(doc.get("warming_up")),
            can_button_arm=bool(doc.get("can_button_arm", False)),
            progress=_number_or_none(doc.get("progress")),
            seconds_left=_number_or_none(doc.get("seconds_left")),
            queue_length=_int_or_none(doc.get("queue_length")),
            job=self._job_view(job) if isinstance(job, dict) else None,
        )

    def _view_from_spool(self, status: SpoolStatus, age: float | None) -> StationView:
        block = status.station
        current = block.get("current_job")
        job = None
        if isinstance(current, dict):
            pair = (current.get("job_id"), current.get("attempt"))
            state = next((s for j, a, s in status.have if (j, a) == pair), None)
            job = self._job_view({"job_id": pair[0], "attempt": pair[1], "state": state})
        return StationView(
            running=True,
            age_s=age,
            source="spool",
            mode=_text(block.get("mode"), "unknown"),
            message=_text(block.get("message"), ""),
            problem=_text_or_none(block.get("problem")),
            laser_connected=_bool_or_none(block.get("laser_connected")),
            last_outcome=_text_or_none(block.get("last_outcome")),
            queue_length=_int_or_none(block.get("queue_length")),
            job=job,
        )

    def _job_view(self, job: Mapping[str, object]) -> dict[str, object]:
        job_id, attempt = job.get("job_id"), job.get("attempt")
        ours = None
        if isinstance(job_id, str) and type(attempt) is int and job_id.startswith(WEB_PREFIX):
            ours = self._store.get_job(job_id, attempt)
        return {
            "job_id": _text_or_none(job_id),
            "attempt": _int_or_none(attempt),
            "state": _text_or_none(job.get("state")),
            "material": _text_or_none(job.get("material")),
            "kind": _text_or_none(job.get("kind")),
            "source": _text_or_none(job.get("source")),
            "ours": ours is not None,
            "label": None if ours is None else ours.label,
        }

    def _complain(self, what: str, sentence: str) -> None:
        if what not in self._complained:
            self._complained.add(what)
            _LOG.exception(sentence)


@dataclass
class _Seen:
    """What the page last saw of one status file, for "Fresh or not" in the module docstring."""

    key: tuple[int, int, int] | None = None
    changed_at: float | None = None
    """The page's monotonic time when it saw the file change; None: not seen changing."""

    def look(self, path: Path, now: float, wall: float) -> tuple[bool, float | None]:
        """(fresh, age in seconds or None) for ``path`` at monotonic ``now``."""
        try:
            info = os.stat(path)
        except OSError:
            self.key = self.changed_at = None
            return False, None
        key = (info.st_ino, info.st_mtime_ns, info.st_size)
        wall_age = wall - info.st_mtime
        if self.key is None:
            self.changed_at = now - wall_age if 0.0 <= wall_age < FRESH_S else None
        elif key != self.key:
            self.changed_at = now
        self.key = key
        if self.changed_at is None:
            return False, (wall_age if wall_age >= 0.0 else None)
        age = now - self.changed_at
        return age < FRESH_S, age


class LatestView:
    """The tracker's last view, for the server's threads. Once no poll has succeeded for
    ``stale_after_s`` it is no longer vouched for: the page says it cannot read the station."""

    def __init__(
        self, *, clock: Callable[[], float] = time.monotonic, stale_after_s: float = STALE_VIEW_S
    ) -> None:
        self._clock = clock
        self._stale_after_s = stale_after_s
        self._lock = threading.Lock()
        self._view: StationView | None = None
        self._set_at = 0.0

    def set(self, view: StationView) -> None:
        with self._lock:
            self._view, self._set_at = view, self._clock()

    def get(self) -> StationView:
        with self._lock:
            view, set_at = self._view, self._set_at
        if view is not None and self._clock() - set_at <= self._stale_after_s:
            return view
        message = NOT_RUNNING if view is None else CANNOT_FOLLOW
        return StationView(
            running=False, age_s=None, source=None, mode="not_running", message=message
        )


def read_run_status(path: Path) -> dict[str, object] | None:
    """The station's run-folder status as a JSON object, or None if it cannot be used."""
    try:
        with open(path, "rb") as handle:
            data = handle.read(MAX_RUN_STATUS_BYTES + 1)
    except OSError:
        return None
    if len(data) > MAX_RUN_STATUS_BYTES or not data.isascii():
        return None
    doc = None
    with contextlib.suppress(ValueError):
        doc = json.loads(data.decode("ascii"))
    return doc if isinstance(doc, dict) else None


def _text(value: object, default: str) -> str:
    return value[:500] if isinstance(value, str) else default


def _text_or_none(value: object) -> str | None:
    return value[:500] if isinstance(value, str) else None


def _bool_or_none(value: object) -> bool | None:
    return value if isinstance(value, bool) else None


def _int_or_none(value: object) -> int | None:
    return value if type(value) is int else None


def _number_or_none(value: object) -> float | None:
    """A finite number as a float; None for anything else, NaN and infinities included (the
    server sends strict JSON, which has no place for them)."""
    if type(value) in (int, float) and math.isfinite(value):  # type: ignore[arg-type]
        return float(value)  # type: ignore[arg-type]
    return None
