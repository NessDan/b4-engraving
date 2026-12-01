"""JobStore on disk: what another reader sees, crashes mid-write, schema versions, pruning.

Contract: docs/superpowers/specs/contracts/jobs.md, section "store.py": "The write to MARKING
is on disk before transition returns", and the store line of the Tests section.
"""

from __future__ import annotations

import hashlib
import os
import shutil
import sqlite3
import subprocess
import sys
import threading
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

import laserstation
from laserstation.errors import StoreError
from laserstation.jobs.store import MIGRATIONS, JobStore, migrate
from laserstation.model import Job, JobState

ART = b'<svg xmlns="http://www.w3.org/2000/svg"><path d="M2 9L10 9L10 20Z"/></svg>'
SRC = str(Path(laserstation.__file__).resolve().parent.parent)


class Clock:
    def __init__(self, now: datetime) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now


def make_job(job_id: str, art: bytes = ART) -> Job:
    return Job(
        id=job_id,
        attempt=1,
        source="backend",
        kind="order",
        label="NESSDAN",
        order_ref="#1042",
        material="gold",
        artwork_sha256=hashlib.sha256(art).hexdigest(),
        state=JobState.QUEUED,
        created_at="",
    )


def raw_state(db: Path, job_id: str) -> tuple[str | None, list[str]]:
    """Read a job's state and its event types with a plain sqlite3 connection of our own."""
    conn = sqlite3.connect(db)
    try:
        row = conn.execute(
            "SELECT state FROM jobs WHERE job_id = ? AND attempt = 1", (job_id,)
        ).fetchone()
        types = [
            r[0]
            for r in conn.execute(
                "SELECT type FROM events WHERE job_id = ? AND attempt = 1 ORDER BY rowid", (job_id,)
            )
        ]
    finally:
        conn.close()
    return (None if row is None else row[0]), types


def run_python(code: str, *args: str, timeout: float = 60.0) -> subprocess.CompletedProcess[str]:
    env = {**os.environ, "PYTHONPATH": SRC}
    return subprocess.run(
        [sys.executable, "-c", code, *args],
        env=env,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


@pytest.fixture
def db(tmp_path: Path) -> Path:
    return tmp_path / "station.db"


@pytest.fixture
def store(db: Path) -> Iterator[JobStore]:
    s = JobStore(db, clock=lambda: datetime(2026, 11, 16, 15, 4, 5, tzinfo=UTC))
    yield s
    s.close()


def to_previewing(store: JobStore, job_id: str) -> None:
    store.add_job(make_job(job_id), ART)
    store.transition(job_id, 1, JobState.READY)
    store.transition(job_id, 1, JobState.PREVIEWING)


# --------------------------------------------------------------- what another reader sees


def test_marking_is_visible_to_an_independent_connection_when_transition_returns(
    store: JobStore, db: Path
) -> None:
    to_previewing(store, "j1")

    store.transition("j1", 1, JobState.MARKING)

    assert raw_state(db, "j1") == ("marking", ["received"])


def test_started_is_visible_to_an_independent_connection_when_mark_started_returns(
    store: JobStore, db: Path
) -> None:
    to_previewing(store, "j1")
    store.transition("j1", 1, JobState.MARKING)

    store.mark_started("j1", 1)

    assert raw_state(db, "j1") == ("marking", ["received", "started"])


def test_marking_and_started_are_visible_to_another_process(store: JobStore, db: Path) -> None:
    to_previewing(store, "j1")
    store.transition("j1", 1, JobState.MARKING)
    store.mark_started("j1", 1)

    result = run_python(
        "import sys\n"
        "from laserstation.jobs.store import JobStore\n"
        "s = JobStore(sys.argv[1])\n"
        "print(s.get_job('j1', 1).state.value)\n"
        "print(','.join(e.type for e in s.pending_events()))\n"
        "s.close()\n",
        str(db),
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout.split() == ["marking", "received,started"]


def test_every_connection_is_wal_full_sync_with_foreign_keys_and_a_5_s_busy_timeout(
    db: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    made: list[sqlite3.Connection] = []
    real_connect = sqlite3.connect

    def connect(*args: object, **kwargs: object) -> sqlite3.Connection:
        conn = real_connect(*args, **kwargs)  # type: ignore[arg-type]
        made.append(conn)
        return conn

    def settings(conn: sqlite3.Connection) -> tuple[object, ...]:
        return tuple(
            conn.execute(f"PRAGMA {name}").fetchone()[0]
            for name in ("journal_mode", "synchronous", "foreign_keys", "busy_timeout")
        )

    # Make the journal first: a new one is made through a short-lived connection to a
    # temporary file, so the connections recorded below are the store's working ones.
    JobStore(db).close()
    monkeypatch.setattr(sqlite3, "connect", connect)
    store = JobStore(db)
    try:
        store.get_job("j1", 1)
        seen: list[tuple[object, ...]] = []

        def other_thread() -> None:
            count = len(made)
            store.get_job("j1", 1)
            assert len(made) == count + 1  # this thread got a connection of its own
            seen.append(settings(made[-1]))

        worker = threading.Thread(target=other_thread)
        worker.start()
        worker.join()

        assert settings(made[0]) == ("wal", 2, 1, 5000)
        assert seen == [("wal", 2, 1, 5000)]
    finally:
        store.close()


# ------------------------------------------------------------------- crashes mid-write


class Snapshots:
    """Copies the database files the way a power cut would leave them, at chosen moments.

    While ``armed``, a copy is taken at the start of every SQL statement the store runs,
    so each copy holds whatever of the current transaction had reached the files.
    """

    def __init__(self, db: Path, out: Path) -> None:
        self.db = db
        self.out = out
        self.armed = False
        self.taken: list[Path] = []

    def take(self) -> Path:
        folder = self.out / f"s{len(self.taken):03d}"
        folder.mkdir(parents=True)
        for suffix in ("", "-wal"):
            source = Path(f"{self.db}{suffix}")
            if source.exists():
                shutil.copyfile(source, folder / f"{self.db.name}{suffix}")
        copy = folder / self.db.name
        self.taken.append(copy)
        return copy

    def trace(self, statement: str) -> None:
        if self.armed:
            self.take()


@pytest.fixture
def snapshots(db: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Snapshots:
    snaps = Snapshots(db, tmp_path / "snapshots")
    real_connect = sqlite3.connect

    def connect(*args: object, **kwargs: object) -> sqlite3.Connection:
        conn = real_connect(*args, **kwargs)  # type: ignore[arg-type]
        conn.set_trace_callback(snaps.trace)
        return conn

    monkeypatch.setattr(sqlite3, "connect", connect)
    return snaps


def crash_at_every_statement(
    snaps: Snapshots, operation: Callable[[], object]
) -> tuple[list[Path], Path]:
    """Run ``operation``, copying the files at each of its statements and once after."""
    snaps.armed = True
    try:
        operation()
    finally:
        snaps.armed = False
    during = list(snaps.taken)
    return during, snaps.take()


def open_copy(copy: Path) -> JobStore:
    return JobStore(copy)


def test_a_crash_inside_add_job_leaves_all_or_none_of_it(db: Path, snapshots: Snapshots) -> None:
    store = JobStore(db)
    big = os.urandom(3_000_000)  # larger than the page cache, so the transaction spills to disk
    big_sha = hashlib.sha256(big).hexdigest()
    try:
        store.add_job(make_job("old"), ART)
        wal_before = Path(f"{db}-wal").stat().st_size

        during, after = crash_at_every_statement(
            snapshots, lambda: store.add_job(make_job("new", big), big)
        )
    finally:
        store.close()

    assert len(during) >= 3
    assert max(Path(f"{c}-wal").stat().st_size for c in during) > wal_before + 1_000_000
    for copy in during:
        s = open_copy(copy)
        try:
            assert [j.id for j in s.list_jobs()] == ["old"]
            assert [e.job_id for e in s.pending_events()] == ["old"]
            with pytest.raises(StoreError):
                s.get_artwork(big_sha)
        finally:
            s.close()
    s = open_copy(after)
    try:
        assert [j.id for j in s.list_jobs()] == ["old", "new"]
        assert [e.job_id for e in s.pending_events()] == ["old", "new"]
        assert s.get_artwork(big_sha) == big
    finally:
        s.close()


@pytest.mark.parametrize(
    ("setup", "operation", "before", "after"),
    [
        (
            (JobState.READY, JobState.PREVIEWING),
            "to_marking",
            ("previewing", ["received"]),
            ("marking", ["received"]),
        ),
        (
            (JobState.READY, JobState.PREVIEWING, JobState.MARKING),
            "mark_started",
            ("marking", ["received"]),
            ("marking", ["received", "started"]),
        ),
        (
            (JobState.READY, JobState.PREVIEWING, JobState.MARKING),
            "to_done",
            ("marking", ["received"]),
            ("done", ["received", "done"]),
        ),
        (
            (JobState.READY, JobState.PREVIEWING, JobState.MARKING),
            "recover",
            ("marking", ["received"]),
            ("interrupted", ["received", "interrupted"]),
        ),
    ],
)
def test_a_crash_inside_a_journal_write_leaves_all_or_none_of_it(
    db: Path,
    snapshots: Snapshots,
    setup: tuple[JobState, ...],
    operation: str,
    before: tuple[str, list[str]],
    after: tuple[str, list[str]],
) -> None:
    store = JobStore(db)
    try:
        store.add_job(make_job("j1"), ART)
        for step in setup:
            store.transition("j1", 1, step)
        actions: dict[str, Callable[[], object]] = {
            "to_marking": lambda: store.transition("j1", 1, JobState.MARKING),
            "mark_started": lambda: store.mark_started("j1", 1),
            "to_done": lambda: store.transition("j1", 1, JobState.DONE),
            "recover": store.recover_after_restart,
        }
        during, final = crash_at_every_statement(snapshots, actions[operation])
    finally:
        store.close()

    assert len(during) >= 2
    for copy in during:
        open_copy(copy).close()  # opens cleanly
        assert raw_state(copy, "j1") == before
    open_copy(final).close()
    assert raw_state(final, "j1") == after


KILL_WRITER = """
import hashlib, os, sys
from laserstation.jobs.store import JobStore
from laserstation.model import Job, JobState
store = JobStore(sys.argv[1])
prefix = sys.argv[2]
n = 0
while True:
    n += 1
    art = os.urandom(200_000)
    store.add_job(Job(id=f"{prefix}{n}", attempt=1, source="backend", kind="order", label="",
                      order_ref="", material="gold",
                      artwork_sha256=hashlib.sha256(art).hexdigest(),
                      state=JobState.QUEUED, created_at=""), art)
    print(n, flush=True)
"""


def test_a_writer_killed_mid_write_leaves_a_store_that_opens_cleanly(db: Path) -> None:
    env = {**os.environ, "PYTHONPATH": SRC}
    for round_no in range(3):
        prefix = f"r{round_no}-"
        with subprocess.Popen(
            [sys.executable, "-c", KILL_WRITER, str(db), prefix],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        ) as proc:
            assert proc.stdout is not None
            confirmed = 0
            while confirmed < 4 + round_no:
                line = proc.stdout.readline()
                assert line, proc.stderr.read() if proc.stderr else "writer stopped"
                confirmed = int(line)
            proc.kill()
            proc.wait(timeout=30)

        store = JobStore(db)
        try:
            ids = [j.id for j in store.list_jobs() if j.id.startswith(prefix)]
            assert ids == [f"{prefix}{n}" for n in range(1, len(ids) + 1)]
            assert len(ids) >= confirmed
            received = [e.job_id for e in store.pending_events(limit=1000)]
            assert [i for i in received if i.startswith(prefix)] == ids
            for job in store.list_jobs():
                art = store.get_artwork(job.artwork_sha256)
                assert hashlib.sha256(art).hexdigest() == job.artwork_sha256
        finally:
            store.close()


# --------------------------------------------------------------------- schema versions


def schema_version(db: Path) -> str:
    conn = sqlite3.connect(db)
    try:
        return conn.execute("SELECT value FROM meta WHERE key = 'schema_version'").fetchone()[0]
    finally:
        conn.close()


def table_names(db: Path) -> set[str]:
    conn = sqlite3.connect(db)
    try:
        return {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    finally:
        conn.close()


def test_a_new_file_gets_schema_version_1(store: JobStore, db: Path) -> None:
    assert schema_version(db) == "1"


def test_migrate_brings_an_older_file_up_to_date_and_keeps_its_data(
    store: JobStore, db: Path
) -> None:
    store.add_job(make_job("kept"), ART)
    store.close()

    def add_note_column(conn: sqlite3.Connection) -> None:
        conn.execute("ALTER TABLE jobs ADD COLUMN note TEXT NOT NULL DEFAULT ''")

    conn = sqlite3.connect(db, isolation_level=None)
    try:
        assert migrate(conn, (*MIGRATIONS, add_note_column)) == 2
        assert migrate(conn, (*MIGRATIONS, add_note_column)) == 2  # already up to date
    finally:
        conn.close()

    assert schema_version(db) == "2"
    conn = sqlite3.connect(db)
    try:
        assert conn.execute("SELECT job_id, note FROM jobs").fetchall() == [("kept", "")]
    finally:
        conn.close()


def test_a_failing_migration_leaves_the_file_as_it_was(store: JobStore, db: Path) -> None:
    store.add_job(make_job("kept"), ART)
    store.close()

    def half_done(conn: sqlite3.Connection) -> None:
        conn.execute("CREATE TABLE half (x INTEGER)")
        conn.execute("UPDATE jobs SET label = 'CHANGED'")
        raise RuntimeError("the step broke half way")

    conn = sqlite3.connect(db, isolation_level=None)
    try:
        with pytest.raises(StoreError):
            migrate(conn, (*MIGRATIONS, half_done))
    finally:
        conn.close()

    assert schema_version(db) == "1"
    assert "half" not in table_names(db)
    reopened = JobStore(db)
    try:
        job = reopened.get_job("kept", 1)
        assert job is not None
        assert job.label == "NESSDAN"
    finally:
        reopened.close()


def test_a_file_from_a_newer_version_is_refused_and_left_alone(store: JobStore, db: Path) -> None:
    store.close()
    conn = sqlite3.connect(db, isolation_level=None)
    conn.execute("UPDATE meta SET value = '99' WHERE key = 'schema_version'")
    conn.close()

    with pytest.raises(StoreError):
        JobStore(db)

    assert schema_version(db) == "99"


def test_a_file_that_is_not_a_database_is_refused(tmp_path: Path) -> None:
    junk = tmp_path / "junk.db"
    junk.write_bytes(b"this is not an sqlite file at all" * 100)

    with pytest.raises(StoreError):
        JobStore(junk)


def test_a_database_of_something_else_is_refused_and_left_alone(tmp_path: Path) -> None:
    other = tmp_path / "other.db"
    conn = sqlite3.connect(other)
    conn.execute("CREATE TABLE photos (name TEXT)")
    conn.commit()
    conn.close()

    with pytest.raises(StoreError):
        JobStore(other)

    assert table_names(other) == {"photos"}


def test_a_missing_folder_is_a_store_error(tmp_path: Path) -> None:
    with pytest.raises(StoreError):
        JobStore(tmp_path / "missing" / "station.db")


# ----------------------------------------------------------------------------- reopening


def test_everything_survives_closing_and_reopening(db: Path) -> None:
    clock = Clock(datetime(2026, 11, 16, 15, 4, 5, tzinfo=UTC))
    first = JobStore(db, clock=clock)
    first.add_job(make_job("a"), ART)
    first.add_rejected("b", 1, label="", order_ref="", material="gold", detail="Bad file.")
    first.audit("tap", held_ms=100)
    command = first.put_command("arm")
    jobs = first.list_jobs()
    events = first.pending_events()
    first.close()

    second = JobStore(db, clock=clock)
    try:
        assert second.list_jobs() == jobs
        assert second.pending_events() == events
        assert second.get_artwork(jobs[0].artwork_sha256) == ART
        assert [r["kind"] for r in second.recent_audit()] == ["tap"]
        assert second.take_commands() == [(command, "arm", {})]
    finally:
        second.close()


def test_arrival_order_continues_after_reopening(db: Path) -> None:
    first = JobStore(db)
    first.add_job(make_job("a"), ART)
    first.close()
    second = JobStore(db)
    try:
        second.add_job(make_job("b"), ART)
        second.transition("a", 1, JobState.READY)
        second.transition("a", 1, JobState.QUEUED)

        nxt = second.next_queued()
        assert nxt is not None
        assert nxt.id == "a"
    finally:
        second.close()


# ------------------------------------------------------------------------------- pruning


def test_acknowledged_events_older_than_30_days_are_pruned_when_the_store_opens(
    db: Path,
) -> None:
    clock = Clock(datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC))
    store = JobStore(db, clock=clock)
    store.add_job(make_job("old"), ART)
    store.ack_event(store.pending_events()[0].event_id)
    clock.now += timedelta(days=2)
    store.add_job(make_job("recent"), ART)
    store.ack_event(store.pending_events()[0].event_id)
    store.add_job(make_job("unacked"), ART)
    store.close()

    clock.now = datetime(2026, 2, 1, 12, 0, 1, tzinfo=UTC)  # 31 days after the first ack
    reopened = JobStore(db, clock=clock)
    try:
        assert [e.job_id for e in reopened.pending_events()] == ["unacked"]
    finally:
        reopened.close()

    conn = sqlite3.connect(db)
    try:
        left = [r[0] for r in conn.execute("SELECT job_id FROM events ORDER BY rowid")]
    finally:
        conn.close()
    assert left == ["recent", "unacked"]
    reopened = JobStore(db, clock=clock)
    try:
        assert [j.id for j in reopened.list_jobs()] == ["old", "recent", "unacked"]
    finally:
        reopened.close()


def test_unacknowledged_events_are_never_pruned(db: Path) -> None:
    clock = Clock(datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC))
    store = JobStore(db, clock=clock)
    store.add_job(make_job("waiting"), ART)
    store.close()

    clock.now += timedelta(days=400)
    reopened = JobStore(db, clock=clock)
    try:
        assert [e.job_id for e in reopened.pending_events()] == ["waiting"]
    finally:
        reopened.close()


def test_an_old_orphan_answer_still_keeps_its_pair_from_being_queued(db: Path) -> None:
    clock = Clock(datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC))
    store = JobStore(db, clock=clock)
    store.add_orphan_event("ghost", 1, "cancelled", "")
    store.ack_event(store.pending_events()[0].event_id)
    store.close()

    clock.now += timedelta(days=400)
    reopened = JobStore(db, clock=clock)
    try:
        assert reopened.add_job(make_job("ghost"), ART) is False
        assert reopened.get_job("ghost", 1) is None
    finally:
        reopened.close()


def test_the_audit_log_keeps_its_newest_20000_records(store: JobStore, db: Path) -> None:
    store.audit("first")
    store.close()
    conn = sqlite3.connect(db)
    with conn:
        conn.executemany(
            "INSERT INTO audit (at, kind, fields) VALUES ('2026-11-16T15:04:05Z', ?, '{}')",
            [(f"bulk-{n}",) for n in range(20_004)],
        )
    conn.close()

    reopened = JobStore(db)
    try:
        newest = reopened.recent_audit(limit=30_000)
    finally:
        reopened.close()

    # 20,005 records: "first" and bulk-0 to bulk-3 are the five oldest and go.
    assert len(newest) == 20_000
    assert newest[0]["kind"] == "bulk-4"
    assert newest[-1]["kind"] == "bulk-20003"
