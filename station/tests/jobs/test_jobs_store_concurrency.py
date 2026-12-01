"""JobStore used by several threads of the station and by laserctl in another process.

Contract: docs/superpowers/specs/contracts/jobs.md, section "store.py": "Usable from several
threads of the station and from the laserctl process at the same time: one connection per
thread, every write in a transaction."
"""

from __future__ import annotations

import hashlib
import os
import sqlite3
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

import laserstation
from laserstation.errors import StoreError
from laserstation.jobs.store import JobStore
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


def run_together(*targets: Callable[[], None]) -> list[BaseException]:
    """Start every target at the same moment in its own thread; return what they raised."""
    barrier = threading.Barrier(len(targets))
    errors: list[BaseException] = []
    lock = threading.Lock()

    def wrap(target: Callable[[], None]) -> Callable[[], None]:
        def run() -> None:
            try:
                barrier.wait()
                target()
            except BaseException as exc:  # collected for the test's assertion
                with lock:
                    errors.append(exc)

        return run

    threads = [threading.Thread(target=wrap(t)) for t in targets]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=120)
    return errors


@pytest.fixture
def db(tmp_path: Path) -> Path:
    return tmp_path / "station.db"


@pytest.fixture
def store(db: Path) -> Iterator[JobStore]:
    s = JobStore(db)
    yield s
    s.close()


def test_two_threads_add_jobs_at_once(store: JobStore) -> None:
    def add(prefix: str) -> Callable[[], None]:
        def run() -> None:
            for n in range(40):
                assert store.add_job(make_job(f"{prefix}{n}"), ART) is True

        return run

    errors = run_together(add("a"), add("b"))

    assert errors == []
    ids = [j.id for j in store.list_jobs()]
    assert len(ids) == 80
    assert [i for i in ids if i.startswith("a")] == [f"a{n}" for n in range(40)]
    assert [i for i in ids if i.startswith("b")] == [f"b{n}" for n in range(40)]
    assert len(store.pending_events(limit=1000)) == 80


def test_a_store_in_memory_can_be_written_by_two_threads_at_once() -> None:
    store = JobStore(":memory:")

    def add(prefix: str) -> Callable[[], None]:
        def run() -> None:
            for n in range(40):
                store.add_job(make_job(f"{prefix}{n}"), ART)
                store.transition(f"{prefix}{n}", 1, JobState.READY)

        return run

    try:
        errors = run_together(add("a"), add("b"))

        assert errors == []
        assert len(store.list_jobs([JobState.READY])) == 80
    finally:
        store.close()


def test_jobs_commands_and_audit_written_at_once_from_three_threads(store: JobStore) -> None:
    taken: list[tuple[int, str, dict[str, object]]] = []

    def add_jobs() -> None:
        for n in range(30):
            store.add_job(make_job(f"j{n}"), ART)

    def audit() -> None:
        for n in range(30):
            store.audit("tick", n=n)

    def commands() -> None:
        for n in range(30):
            store.put_command("sim_tap", n=n)
            taken.extend(store.take_commands())

    errors = run_together(add_jobs, audit, commands)

    assert errors == []
    taken.extend(store.take_commands())
    assert [args for _, _, args in taken] == [{"n": n} for n in range(30)]
    assert len(store.list_jobs()) == 30
    assert [r["fields"] for r in store.recent_audit(limit=100)] == [{"n": n} for n in range(30)]


def test_the_same_job_added_by_many_threads_at_once_is_stored_once(store: JobStore) -> None:
    results: list[bool] = []
    lock = threading.Lock()

    def add() -> None:
        added = store.add_job(make_job("j1"), ART)
        with lock:
            results.append(added)

    errors = run_together(*[add] * 8)

    assert errors == []
    assert sorted(results) == [False] * 7 + [True]
    assert [e.type for e in store.pending_events()] == ["received"]


def test_a_move_raced_by_two_threads_happens_once(store: JobStore) -> None:
    store.add_job(make_job("j1"), ART)

    errors = run_together(
        lambda: store.transition("j1", 1, JobState.CANCELLED),
        lambda: store.transition("j1", 1, JobState.CANCELLED),
    )

    assert len(errors) == 1
    assert isinstance(errors[0], StoreError)
    assert [e.type for e in store.pending_events()] == ["received", "cancelled"]


def test_two_store_objects_on_one_file_see_each_others_writes(store: JobStore, db: Path) -> None:
    other = JobStore(db)

    def add_jobs() -> None:
        for n in range(25):
            store.add_job(make_job(f"j{n}"), ART)

    def put_commands() -> None:
        for n in range(25):
            other.put_command("arm", n=n)

    try:
        errors = run_together(add_jobs, put_commands)

        assert errors == []
        assert len(other.list_jobs()) == 25
        assert [args["n"] for _, _, args in store.take_commands()] == list(range(25))
    finally:
        other.close()


def test_a_write_waits_for_a_short_lock_instead_of_failing(store: JobStore, db: Path) -> None:
    holder = sqlite3.connect(db, isolation_level=None, check_same_thread=False)
    holder.execute("BEGIN IMMEDIATE")
    release = threading.Timer(0.5, lambda: holder.execute("COMMIT"))
    release.start()
    try:
        started = time.monotonic()
        assert store.add_job(make_job("j1"), ART) is True
        assert time.monotonic() - started >= 0.3
    finally:
        release.join()
        holder.close()


COMMAND_WRITER = """
import sys
from pathlib import Path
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


def test_a_second_process_writes_commands_while_this_one_writes_jobs(
    store: JobStore, db: Path, tmp_path: Path
) -> None:
    stop = tmp_path / "stop"
    env = {**os.environ, "PYTHONPATH": SRC}
    with subprocess.Popen(
        [sys.executable, "-c", COMMAND_WRITER, str(db), str(stop)],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    ) as proc:
        assert proc.stdout is not None
        first = proc.stdout.readline()
        assert first.strip() == "go", proc.stderr.read() if proc.stderr else ""
        for n in range(60):
            assert store.add_job(make_job(f"j{n}"), ART) is True
        stop.touch()
        out, err = proc.communicate(timeout=120)

    assert proc.returncode == 0, err
    written = int(out.split()[-1])
    assert written > 1
    commands = store.take_commands()
    assert [args["n"] for _, _, args in commands] == list(range(1, written + 1))
    ids = [command_id for command_id, _, _ in commands]
    assert ids == sorted(ids)
    assert [j.id for j in store.list_jobs()] == [f"j{n}" for n in range(60)]
