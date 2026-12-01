"""JobStore opening its journal: a damaged or missing one is refused, never silently
started empty, and a busy one is waited for.

A journal that forgets a job lets the backend send it again (device-api.md, backend rule
3), so a file that is not a whole journal stops the station until a person looks. These
tests cover what the attack review's tests do not reach: damage that appears while the
store is open, artwork whose bytes changed on disk, files of odd sizes, a missing journal
whose write-ahead log is still there, how a new journal comes into being, and waiting for
another process before switching a journal to WAL mode.
"""

from __future__ import annotations

import hashlib
import logging
import os
import re
import sqlite3
import threading
import time
from collections.abc import Iterator
from contextlib import closing
from pathlib import Path

import pytest

from laserstation.errors import StoreError
from laserstation.jobs.store import JobStore
from laserstation.model import Job, JobState

ART = b'<svg xmlns="http://www.w3.org/2000/svg"><path d="M2 9L10 9L10 20Z"/></svg>'
ART_SHA = hashlib.sha256(ART).hexdigest()


def make_job(job_id: str, *, source: str = "backend") -> Job:
    return Job(
        id=job_id,
        attempt=1,
        source=source,  # type: ignore[arg-type]
        kind="order",
        label="NESSDAN",
        order_ref="#1042",
        material="gold",
        artwork_sha256=ART_SHA,
        state=JobState.QUEUED,
        created_at="",
    )


@pytest.fixture
def db(tmp_path: Path) -> Path:
    return tmp_path / "station.db"


@pytest.fixture
def store(db: Path) -> Iterator[JobStore]:
    s = JobStore(db)
    for name in ("j0", "j1", "j2"):
        s.add_job(make_job(name), ART)
    for state in (JobState.READY, JobState.PREVIEWING, JobState.MARKING):
        s.transition("j0", 1, state)
    yield s
    s.close()


def damage(db: Path, sql: str, *params: object) -> None:
    """Change the file behind the store's back, the way a bad sector or a bug would."""
    conn = sqlite3.connect(db, isolation_level=None)
    try:
        conn.execute("PRAGMA ignore_check_constraints = ON")
        conn.execute(sql, params)
    finally:
        conn.close()


def is_plain_sentence(message: str) -> bool:
    lowered = message.lower()
    return (
        message[:1].isupper()
        and message.endswith(".")
        and "sqlite" not in lowered
        and "error" not in lowered
        and "\n" not in message
        # One sentence, not two: added after review (spool-net-store D7).
        and re.search(r"[.!?] +[A-Z]", message) is None
    )


# ------------------------------------------------------------ damage while the store is open


def test_an_unknown_state_after_opening_is_a_store_error_everywhere(
    store: JobStore, db: Path
) -> None:
    damage(db, "UPDATE jobs SET state = 'm`rking' WHERE job_id = 'j0'")
    calls = {
        "list_jobs": store.list_jobs,
        "list_jobs(queued)": lambda: store.list_jobs([JobState.QUEUED]),
        "get_job": lambda: store.get_job("j0", 1),
        "next_queued": store.next_queued,
        "unfinished_for_backend": store.unfinished_for_backend,
        "transition": lambda: store.transition("j0", 1, JobState.DONE),
        "mark_started": lambda: store.mark_started("j0", 1),
        "repeat_final_event": lambda: store.repeat_final_event("j0", 1),
        "recover_after_restart": store.recover_after_restart,
    }
    for name, call in calls.items():
        with pytest.raises(StoreError) as caught:
            call()
        assert is_plain_sentence(str(caught.value)), (name, str(caught.value))


def test_recovery_with_an_unknown_state_changes_nothing(store: JobStore, db: Path) -> None:
    store.transition("j1", 1, JobState.READY)
    damage(db, "UPDATE jobs SET state = 'bogus' WHERE job_id = 'j2'")
    with pytest.raises(StoreError):
        store.recover_after_restart()
    damage(db, "UPDATE jobs SET state = 'queued' WHERE job_id = 'j2'")
    states = {job.id: job.state for job in store.list_jobs()}
    assert states == {"j0": JobState.MARKING, "j1": JobState.READY, "j2": JobState.QUEUED}


@pytest.mark.parametrize(("column", "value"), [("source", "remote"), ("kind", "burn")])
def test_an_unknown_source_or_kind_is_a_store_error(
    store: JobStore, db: Path, column: str, value: str
) -> None:
    damage(db, f"UPDATE jobs SET {column} = ? WHERE job_id = 'j1'", value)
    with pytest.raises(StoreError):
        store.list_jobs()
    with pytest.raises(StoreError):
        store.get_job("j1", 1)


def test_artwork_whose_bytes_changed_on_disk_is_refused(store: JobStore, db: Path) -> None:
    # One byte of a coordinate: the engraving would change and nothing else would notice.
    damage(db, "UPDATE artworks SET svg = ?", ART.replace(b"M2 9", b"M2 8"))
    with pytest.raises(StoreError) as caught:
        store.get_artwork(ART_SHA)
    assert is_plain_sentence(str(caught.value))


# ------------------------------------------------------------------------- at opening


@pytest.mark.parametrize("size", [1, 99, 100, 511])
def test_a_journal_too_short_to_be_one_is_refused(db: Path, size: int) -> None:
    JobStore(db).close()
    with db.open("r+b") as handle:
        handle.truncate(size)
    with pytest.raises(StoreError) as caught:
        JobStore(db)
    assert is_plain_sentence(str(caught.value))
    assert db.stat().st_size == size  # and it is left as it was, for a person to look at


def test_a_missing_journal_whose_log_is_still_there_is_refused(db: Path) -> None:
    keep = JobStore(db)  # holds the log open, so it is not merged away
    keep.add_job(make_job("j0"), ART)
    wal = Path(f"{db}-wal")
    assert wal.stat().st_size > 0
    log_copy = wal.read_bytes()
    keep.close()
    db.unlink()
    wal.write_bytes(log_copy)
    with pytest.raises(StoreError) as caught:
        JobStore(db)
    assert is_plain_sentence(str(caught.value))
    assert not db.exists()


def test_damage_found_at_opening_is_refused(db: Path) -> None:
    store = JobStore(db)
    store.add_job(make_job("j0"), ART)
    store.close()
    damage(db, "UPDATE jobs SET state = 'bogus' WHERE job_id = 'j0'")
    with pytest.raises(StoreError) as caught:
        JobStore(db)
    assert is_plain_sentence(str(caught.value))


# ----------------------------------------------------------------------- a new journal


def test_a_new_journal_is_made_whole_and_its_making_is_logged(
    db: Path, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.WARNING):
        store = JobStore(db)
    try:
        assert "new, empty job database" in caplog.text
        # Never visible as an empty file: whoever opens it next sees a whole journal.
        assert db.stat().st_size >= 512
        with closing(sqlite3.connect(db)) as conn:
            assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    finally:
        store.close()
    assert [name for name in os.listdir(db.parent) if name.startswith(".")] == []
    caplog.clear()
    with caplog.at_level(logging.WARNING):
        JobStore(db).close()
    assert "new, empty job database" not in caplog.text


def test_a_journal_made_by_someone_else_first_is_used_not_replaced(
    db: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The other process wins the race between our look and our publish.
    other = db.parent / "other.db"
    s = JobStore(other)
    s.add_job(make_job("theirs"), ART)
    s.close()
    real_connect = sqlite3.connect

    def connect(target: object, *args: object, **kwargs: object) -> sqlite3.Connection:
        if not db.exists() and Path(str(target)).name != db.name:
            db.write_bytes(other.read_bytes())  # their journal lands at our path now
        return real_connect(target, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(sqlite3, "connect", connect)
    store = JobStore(db)
    try:
        assert [job.id for job in store.list_jobs()] == ["theirs"]
    finally:
        store.close()
    assert [name for name in os.listdir(db.parent) if name.startswith(".")] == []


def test_opening_waits_for_another_process_before_switching_to_wal(db: Path) -> None:
    # A journal left in rollback mode, held by another connection: switching it to WAL
    # needs the file to itself, and SQLite does not wait for that on its own.
    JobStore(db).close()
    with closing(sqlite3.connect(db, isolation_level=None)) as conn:
        assert conn.execute("PRAGMA journal_mode = DELETE").fetchone()[0] == "delete"
    holder = sqlite3.connect(db, isolation_level=None, check_same_thread=False)
    holder.execute("BEGIN IMMEDIATE")
    let_go = threading.Timer(0.5, lambda: holder.execute("ROLLBACK"))
    let_go.start()
    started = time.monotonic()
    try:
        store = JobStore(db)
        store.close()
    finally:
        let_go.join()
        holder.close()
    assert 0.4 < time.monotonic() - started < 5
    with closing(sqlite3.connect(db)) as conn:
        assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"


def test_memory_store_is_still_allowed() -> None:
    store = JobStore(":memory:")
    try:
        assert store.add_job(make_job("j0"), ART) is True
        assert store.get_artwork(ART_SHA) == ART
    finally:
        store.close()


def test_every_store_error_for_a_damaged_journal_is_one_plain_sentence() -> None:
    """Added after review (spool-net-store D7): these sentences go straight to the status as
    the problem's detail, and AGENTS.md asks for one plain sentence."""
    import laserstation.jobs.store as store_module  # noqa: PLC0415

    sentences = [
        store_module._DAMAGED,
        store_module._EMPTIED,
        store_module._LOG_WITHOUT_JOURNAL,
        store_module._UNKNOWN_ROW,
        store_module._ARTWORK_CHANGED,
    ]
    for sentence in sentences:
        assert is_plain_sentence(sentence), sentence
