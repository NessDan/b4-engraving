"""JobStore waiting for another writer: what it waits, how long, and what a write that gives
up leaves behind.

Contract: docs/superpowers/specs/contracts/jobs.md, section "store.py" (as built 2026-11-18).
Added after the Pi's overnight suite of 2026-11-18, where two tests of
test_jobs_store_attack.py and test_jobs_store_concurrency.py failed with "database is
locked": on the Pi's SD card one synced commit takes long enough that a writer writing back
to back kept another out past SQLite's 5 s busy timeout. The slow commit is played here by
another connection or process that holds the write lock for a while inside its transaction,
as the SD card's fsync does.
"""

from __future__ import annotations

import hashlib
import math
import os
import sqlite3
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from pathlib import Path

import pytest

import laserstation
from laserstation.errors import StoreError
from laserstation.jobs.store import BUSY, WRITE_WAIT_S, JobStore
from laserstation.model import Job, JobState

ART = b'<svg xmlns="http://www.w3.org/2000/svg"><path d="M2 9L10 9L10 20Z"/></svg>'
SRC = str(Path(laserstation.__file__).resolve().parent.parent)


def make_job(job_id: str) -> Job:
    return Job(
        id=job_id,
        attempt=1,
        source="backend",
        kind="order",
        label="NESSDAN",
        order_ref="#1042",
        material="gold",
        artwork_sha256=hashlib.sha256(ART).hexdigest(),
        state=JobState.QUEUED,
        created_at="",
    )


@pytest.fixture
def db(tmp_path: Path) -> Path:
    return tmp_path / "station.db"


@pytest.fixture
def store(db: Path) -> Iterator[JobStore]:
    s = JobStore(db)
    yield s
    s.close()


class Holder:
    """Another writer (laserctl, say) whose commit the SD card holds up: it takes the write
    lock and lets it go ``seconds`` later."""

    def __init__(self, db: Path, seconds: float) -> None:
        self._conn = sqlite3.connect(db, isolation_level=None, check_same_thread=False)
        self._conn.execute("BEGIN IMMEDIATE")
        self._conn.execute("INSERT INTO audit (at, kind, fields) VALUES ('x', 'held', '{}')")
        self._timer = threading.Timer(seconds, self._let_go)
        self._timer.start()

    def _let_go(self) -> None:
        self._conn.execute("COMMIT")

    def join(self) -> None:
        self._timer.join()
        self._conn.close()


def received(store: JobStore, job_id: str) -> list[str]:
    return [e.type for e in store.pending_events(1000) if e.job_id == job_id]


def test_a_write_waits_for_another_writer_by_default_for_thirty_seconds() -> None:
    assert WRITE_WAIT_S == 30.0


@pytest.mark.slow
def test_a_lock_held_longer_than_the_old_five_seconds_is_waited_out(
    store: JobStore, db: Path
) -> None:
    """An SD card that stalls one commit for 6 s: the write waits it out and is written
    once, and a store opened meanwhile (laserctl) opens."""
    holder = Holder(db, 6.0)
    opened: list[JobStore] = []
    errors: list[BaseException] = []

    def open_one() -> None:
        try:
            opened.append(JobStore(db))
        except BaseException as exc:  # collected for the assertion
            errors.append(exc)

    opener = threading.Thread(target=open_one)
    try:
        began = time.monotonic()
        opener.start()
        assert store.add_job(make_job("j1"), ART) is True
        took = time.monotonic() - began
        opener.join(timeout=60)
    finally:
        holder.join()
        for other in opened:
            other.close()

    assert took >= 5.5
    assert errors == []
    assert len(opened) == 1
    assert received(store, "j1") == ["received"]


@pytest.mark.slow
def test_a_writer_writing_back_to_back_with_slow_commits_does_not_keep_another_out(
    store: JobStore, db: Path, tmp_path: Path
) -> None:
    """The Pi's failure, played on any machine: another process writes back to back and each
    of its commits holds the lock 20 ms. SQLite's own wait asked for the lock at last only
    every 100 ms and kept losing the race (with the old store this failed on the dev PC too:
    2 of 30 writes gave up after 5.6 s). This writer never pauses between its writes, as a
    ``JobStore`` does once it has met another writer, so this one gets in only between two
    of its commits; asking every millisecond, it still always gets in (on the dev PC 40
    writes took 10 to 20 s)."""
    stop = tmp_path / "stop"
    hog = r"""
import sqlite3, sys, time
from pathlib import Path
conn = sqlite3.connect(sys.argv[1], isolation_level=None, timeout=60)
stop = Path(sys.argv[2])
conn.execute("BEGIN IMMEDIATE"); conn.execute("COMMIT")
print("go", flush=True)
n = 0
while not stop.exists():
    conn.execute("BEGIN IMMEDIATE")
    conn.execute("INSERT INTO audit (at, kind, fields) VALUES ('x', 'hog', '{}')")
    time.sleep(0.02)  # the SD card's fsync, with the write lock held
    conn.execute("COMMIT")
    n += 1
print(n, flush=True)
"""
    with subprocess.Popen(
        [sys.executable, "-c", hog, str(db), str(stop)],
        env={**os.environ, "PYTHONPATH": SRC},
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    ) as proc:
        assert proc.stdout is not None
        assert proc.stdout.readline().strip() == "go", proc.stderr.read() if proc.stderr else ""
        time.sleep(0.2)  # the other process is writing back to back
        errors: list[str] = []
        try:
            for n in range(40):
                try:
                    store.add_job(make_job(f"j{n}"), ART)
                except StoreError as exc:
                    errors.append(f"{exc} ({exc.__cause__})")
        finally:
            stop.touch()
        out, err = proc.communicate(timeout=120)

    assert proc.returncode == 0, err
    assert int(out.split()[-1]) > 0, "the other process never wrote; the test proves nothing"
    assert errors == []
    assert [j.id for j in store.list_jobs()] == [f"j{n}" for n in range(40)]


SLOW_STORE_WRITER = r"""
import sqlite3, sys, time
from pathlib import Path

real_connect = sqlite3.connect


class SlowCommit(sqlite3.Connection):
    def execute(self, sql, *args, **kwargs):
        if sql == "COMMIT" and self.in_transaction:
            time.sleep(0.02)  # the SD card's fsync, with the write lock held
        return super().execute(sql, *args, **kwargs)


sqlite3.connect = lambda *args, **kwargs: real_connect(*args, factory=SlowCommit, **kwargs)
from laserstation.jobs.store import JobStore

store = JobStore(sys.argv[1])
stop = Path(sys.argv[2])
n = 0
while not stop.exists() and n < 10_000:
    n += 1
    store.put_command("sim_tap", n=n)
    if n == 1:
        print("go", flush=True)
store.close()
print(n, flush=True)
"""


@pytest.mark.slow
def test_a_store_writing_back_to_back_with_slow_commits_lets_another_in(
    store: JobStore, db: Path, tmp_path: Path
) -> None:
    """The Pi's second failure, played on any machine: a store in another process (laserctl,
    say) writes back to back, each commit taking 20 ms. With the old store this failed on the
    dev PC too: 7 of 40 writes gave up after 5.6 s. Now this store's first write gets in
    between two of the other's commits, as against any writer; from then on the two stores
    have met, each pauses 3 ms after its writes (``WRITE_YIELD_S``), and each write of this
    one, asking every millisecond, gets in at the other's next pause."""
    stop = tmp_path / "stop"
    with subprocess.Popen(
        [sys.executable, "-c", SLOW_STORE_WRITER, str(db), str(stop)],
        env={**os.environ, "PYTHONPATH": SRC},
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    ) as proc:
        assert proc.stdout is not None
        assert proc.stdout.readline().strip() == "go", proc.stderr.read() if proc.stderr else ""
        waits: list[float] = []
        errors: list[str] = []
        try:
            for n in range(40):
                began = time.monotonic()
                try:
                    store.add_job(make_job(f"j{n}"), ART)
                except StoreError as exc:
                    errors.append(f"{exc} ({exc.__cause__})")
                waits.append(time.monotonic() - began)
        finally:
            stop.touch()
        out, err = proc.communicate(timeout=120)

    assert proc.returncode == 0, err
    assert errors == []
    written = int(out.split()[-1])
    assert written > 1, "the other store never wrote; the test proves nothing"
    assert [args["n"] for _, _, args in store.take_commands()] == list(range(1, written + 1))
    assert [j.id for j in store.list_jobs()] == [f"j{n}" for n in range(40)]
    # After the first, each write waits about one of the other's commits (20 ms); 5 s was the
    # old busy timeout.
    assert max(waits[1:]) < 5.0, f"a write waited {max(waits[1:]):.1f} s"


def test_inside_a_wait_limit_a_write_gives_up_in_time_and_changes_nothing(
    store: JobStore, db: Path
) -> None:
    holder = Holder(db, 2.0)
    try:
        with store.writes_wait_at_most(0.3):
            began = time.monotonic()
            with pytest.raises(StoreError) as first:
                store.add_job(make_job("j1"), ART)
            took_first = time.monotonic() - began
            began = time.monotonic()
            with pytest.raises(StoreError) as second:
                store.put_command("arm")
            took_second = time.monotonic() - began
    finally:
        holder.join()

    assert str(first.value) == BUSY
    assert isinstance(first.value.__cause__, sqlite3.OperationalError)
    assert "locked" in str(first.value.__cause__)
    assert 0.25 <= took_first < 1.3
    assert str(second.value) == BUSY
    assert took_second < 0.5, "the limit was used up: one try, no wait"
    assert store.get_job("j1", 1) is None
    assert store.pending_events() == []
    assert store.take_commands() == []
    # Outside the block the store waits as long as ever, and the write is written once.
    assert store.add_job(make_job("j1"), ART) is True
    assert received(store, "j1") == ["received"]


def test_a_wait_limit_ends_with_its_block(store: JobStore, db: Path) -> None:
    with store.writes_wait_at_most(0.0):
        pass
    holder = Holder(db, 0.6)
    try:
        began = time.monotonic()
        store.audit("after", n=1)
        assert store.add_job(make_job("j1"), ART) is True
        took = time.monotonic() - began
    finally:
        holder.join()

    assert took >= 0.4
    assert [r["kind"] for r in store.recent_audit()] == ["held", "after"]


def test_a_block_inside_another_keeps_the_earlier_end(store: JobStore, db: Path) -> None:
    store.add_job(make_job("j1"), ART)
    holder = Holder(db, 2.0)
    try:
        with store.writes_wait_at_most(0.2), store.writes_wait_at_most(60.0):
            began = time.monotonic()
            with pytest.raises(StoreError) as caught:
                store.transition("j1", 1, JobState.READY)
            took = time.monotonic() - began
    finally:
        holder.join()

    assert str(caught.value) == BUSY
    assert 0.15 <= took < 1.2
    assert store.get_job("j1", 1).state is JobState.QUEUED  # type: ignore[union-attr]


def test_a_store_made_with_a_short_wait_gives_up_after_it(db: Path) -> None:
    store = JobStore(db, write_wait_s=0.2)
    try:
        store.add_job(make_job("j1"), ART)
        holder = Holder(db, 1.5)
        try:
            began = time.monotonic()
            with pytest.raises(StoreError) as caught:
                store.transition("j1", 1, JobState.READY)
            took = time.monotonic() - began
        finally:
            holder.join()
        assert str(caught.value) == BUSY
        assert 0.15 <= took < 1.2
        assert store.get_job("j1", 1).state is JobState.QUEUED  # type: ignore[union-attr]
        assert store.transition("j1", 1, JobState.READY).state is JobState.READY
    finally:
        store.close()


def test_an_open_gives_up_after_its_wait(db: Path) -> None:
    """Added after the review of 2026-11-18: ``laserctl`` opens the journal with a short wait
    to send a command, and the open's own writes (the schema, pruning) wait that long in all."""
    JobStore(db).close()
    holder = Holder(db, 1.2)
    try:
        began = time.monotonic()
        with pytest.raises(StoreError) as caught:
            JobStore(db, write_wait_s=0.3)
        took = time.monotonic() - began
    finally:
        holder.join()

    assert str(caught.value) == BUSY
    assert 0.25 <= took < 1.1
    reopened = JobStore(db)
    try:
        assert [r["kind"] for r in reopened.recent_audit()] == ["held"]
    finally:
        reopened.close()


def test_reads_do_not_wait_for_a_writer(store: JobStore, db: Path) -> None:
    store.add_job(make_job("j1"), ART)
    holder = Holder(db, 1.0)
    try:
        began = time.monotonic()
        assert [j.id for j in store.list_jobs()] == ["j1"]
        assert store.get_artwork(hashlib.sha256(ART).hexdigest()) == ART
        took = time.monotonic() - began
    finally:
        holder.join()

    assert took < 0.5


@pytest.mark.parametrize("bad", [-1, -0.001, math.nan, math.inf, True, "5", None])
def test_a_wait_must_be_a_number_of_seconds(db: Path, bad: object) -> None:
    with pytest.raises(StoreError):
        JobStore(db, write_wait_s=bad)  # type: ignore[arg-type]
    store = JobStore(db)
    try:
        with pytest.raises(StoreError), store.writes_wait_at_most(bad):  # type: ignore[arg-type]
            pass
    finally:
        store.close()
