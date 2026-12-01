"""Attacks on the spool's promises: writers killed hard, readers racing writers, removing
what is already gone, and two writers racing for the same job.

Contract: docs/superpowers/specs/contracts/jobs.md, section "laserstation.spool": every
write is a dot-file, fsynced, then ``os.replace``; readers ignore dot-files, so a reader
never sees part of a file; ``write_job`` returns False if that file is already there.

These tests were written by someone who did not write the spool. A failing test here is
a defect report; do not skip, xfail or loosen it.
"""

from __future__ import annotations

import hashlib
import logging
import os
import random
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path

import pytest

import laserstation
from laserstation.spool import Spool, SpoolEvent, SpoolJob, SpoolStatus

SRC = str(Path(laserstation.__file__).resolve().parent.parent)
UNREADABLE_REJECT = "The fetcher could not pass this job on, and its reason could not be read."
CRASH_ROUNDS = int(os.environ.get("LASERSTATION_SPOOL_KILL_ROUNDS", "80"))


def make_job(job_id: str, artwork: bytes = b"<svg/>") -> SpoolJob:
    return SpoolJob(
        job_id=job_id,
        attempt=1,
        kind="order",
        label="NESSDAN",
        order_ref="#1042",
        material="gold",
        artwork_sha256=hashlib.sha256(artwork).hexdigest(),
        artwork_svg=artwork,
    )


def make_event(event_id: str, detail: str = "") -> SpoolEvent:
    return SpoolEvent(
        event_id=event_id,
        job_id="j1",
        attempt=1,
        type="done",
        at="2026-11-16T15:04:05Z",
        detail=detail,
    )


def make_status(entries: int, mark: str) -> SpoolStatus:
    return SpoolStatus(
        station={"mode": "idle", "message": mark * 300, "queue_length": entries},
        have=tuple((f"{mark}{n}", 1, "queued") for n in range(entries)),
        written_at="2026-11-16T15:04:05Z",
    )


def python(code: str, *args: str) -> subprocess.Popen[str]:
    return subprocess.Popen(
        [sys.executable, "-c", code, *args],
        env={**os.environ, "PYTHONPATH": SRC},
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )


def read_log(path: Path) -> list[list[str]]:
    """Complete lines only: a line cut by the kill is not a record."""
    if not path.exists():
        return []
    text = path.read_text(encoding="ascii")
    return [line.split() for line in text.splitlines(keepends=True) if line.endswith("\n")]


def visible(folder: Path) -> list[str]:
    return sorted(name for name in os.listdir(folder) if not name.startswith("."))


@pytest.fixture
def spool(tmp_path: Path) -> Spool:
    s = Spool(tmp_path / "spool")
    s.ensure_layout()
    return s


# ================================================================ 1. writers killed hard

FETCHER_CHILD = r"""
import hashlib, random, sys
from laserstation.spool import Spool, SpoolJob
root, rnd, log_path = sys.argv[1], sys.argv[2], sys.argv[3]
rng = random.Random(f"fetcher-{rnd}")
spool = Spool(root)
log = open(log_path, "a", buffering=1, encoding="ascii")
print("ready", flush=True)
n = 0
while True:
    n += 1
    job_id = f"r{rnd}-{n}"
    op = rng.random()
    if op < 0.6:
        art = b"<svg>" + rng.randbytes(rng.choice((10, 50_000, 450_000))).hex().encode() + b"</svg>"
        job = SpoolJob(job_id, 1, "order", "L", "#1", "gold", hashlib.sha256(art).hexdigest(), art)
        if spool.write_job(job):
            log.write(f"J {job_id}\n")
    elif op < 0.75:
        spool.write_reject(job_id, 1, "The artwork is too large." * rng.randint(1, 19))
        log.write(f"R {job_id}\n")
    elif op < 0.9:
        spool.write_cancel(job_id, 1)
        log.write(f"C {job_id}\n")
    else:
        event_id = rng.randbytes(16).hex()
        spool.write_ack(event_id)
        log.write(f"A {event_id}\n")
"""

STATION_CHILD = r"""
import random, sys
from laserstation.spool import Spool, SpoolEvent, SpoolStatus
root, rnd, log_path = sys.argv[1], sys.argv[2], sys.argv[3]
rng = random.Random(f"station-{rnd}")
spool = Spool(root)
log = open(log_path, "a", buffering=1, encoding="ascii")
print("ready", flush=True)
while True:
    if rng.random() < 0.6:
        event_id = rng.randbytes(16).hex()
        detail = "x" * rng.randint(0, 500)
        spool.write_event(SpoolEvent(event_id, "j1", 1, "done", "2026-11-16T15:04:05Z", detail))
        log.write(f"E {event_id}\n")
    else:
        entries = rng.choice((0, 50, 1500))
        have = tuple((f"h{n}", 1, "queued") for n in range(entries))
        spool.write_status(SpoolStatus({"mode": "idle", "n": entries}, have, "now"))
        log.write(f"S {entries}\n")
"""


def kill_after(proc: subprocess.Popen[str], delay: float) -> None:
    time.sleep(delay)
    proc.kill()


@pytest.mark.slow
def test_writers_killed_mid_write_never_leave_a_visible_partial_file(
    spool: Spool, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    root = tmp_path / "spool"
    fetcher_log, station_log = tmp_path / "fetcher.log", tmp_path / "station.log"
    rng = random.Random(1115)
    seen_jobs: set[str] = set()
    seen_events: set[str] = set()
    caplog.set_level(logging.WARNING, logger="laserstation.spool")
    for rnd in range(CRASH_ROUNDS):
        procs = [
            python(FETCHER_CHILD, str(root), str(rnd), str(fetcher_log)),
            python(STATION_CHILD, str(root), str(rnd), str(station_log)),
        ]
        for proc in procs:
            assert proc.stdout is not None
            proc.stdout.readline()
        killers = [
            threading.Thread(target=kill_after, args=(proc, rng.uniform(0.0, 0.3)))
            for proc in procs
        ]
        for killer in killers:
            killer.start()
        for killer in killers:
            killer.join()
        for proc in procs:
            _, err = proc.communicate(timeout=30)
            assert "Traceback" not in err, err[-2000:]

        # Every file a reader can see is whole.
        while True:
            taken = spool.take_jobs()
            if not taken:
                break
            for job, problem, path in taken:
                assert job is not None, f"round {rnd}: {path.name}: {problem}"
                assert hashlib.sha256(job.artwork_svg).hexdigest() == job.artwork_sha256
                seen_jobs.add(job.job_id)
                spool.discard(path)
        for _, _, reason, path in spool.take_rejects():
            assert reason != UNREADABLE_REJECT, f"round {rnd}: {path.name} was cut short"
            spool.discard(path)
        for _, _, path in spool.take_cancels():
            spool.discard(path)
        for _, path in spool.take_acks():
            spool.discard(path)
        event_files = visible(root / "outbox")
        events = spool.read_events(limit=100_000)
        assert len(events) == len(event_files), f"round {rnd}: an event file is unreadable"
        for event in events:
            seen_events.add(event.event_id)
            spool.remove_event(event.event_id)
        if (root / "state" / "status.json").exists():
            assert spool.read_status() is not None, f"round {rnd}: status.json was cut short"
        bad = [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]
        assert bad == [], f"round {rnd}: {bad[:3]}"

    # What a writer was told was written is there (a kill is not a power cut).
    jobs_logged = {r[1] for r in read_log(fetcher_log) if r[0] == "J"}
    events_logged = {r[1] for r in read_log(station_log) if r[0] == "E"}
    assert jobs_logged <= seen_jobs
    assert events_logged <= seen_events
    assert len(jobs_logged) > CRASH_ROUNDS, "the fetcher hardly wrote; the test proves nothing"
    assert len(events_logged) > CRASH_ROUNDS


# ====================================================== 2. readers racing writers


def run_until_done(writer: Callable[[], None], reader: Callable[[], None]) -> list[BaseException]:
    """Run ``reader`` again and again until ``writer`` finishes; return what either raised."""
    done = threading.Event()
    errors: list[BaseException] = []

    def write() -> None:
        try:
            writer()
        except BaseException as exc:
            errors.append(exc)
        finally:
            done.set()

    def read() -> None:
        try:
            while not done.is_set():
                reader()
            reader()
        except BaseException as exc:
            errors.append(exc)

    threads = [threading.Thread(target=write), threading.Thread(target=read)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=300)
    assert not any(thread.is_alive() for thread in threads), "a reader or writer hung"
    return errors


def test_a_reader_never_sees_half_a_status_file_while_it_is_replaced(
    spool: Spool, caplog: pytest.LogCaptureFixture
) -> None:
    small, large = make_status(0, "a"), make_status(1500, "b")
    spool.write_status(small)
    reads = {"small": 0, "large": 0}

    def writer() -> None:
        for n in range(1000):
            spool.write_status(large if n % 2 else small)

    def reader() -> None:
        status = spool.read_status()
        assert status is not None, "read_status saw an unusable file"
        assert status in (small, large)
        reads["large" if status == large else "small"] += 1

    caplog.set_level(logging.WARNING, logger="laserstation.spool")
    assert run_until_done(writer, reader) == []
    assert caplog.records == []
    assert reads["small"], reads
    assert reads["large"], reads


def test_a_reader_never_sees_half_an_event_while_it_is_rewritten(
    spool: Spool, caplog: pytest.LogCaptureFixture
) -> None:
    ids = [f"{n:032x}" for n in range(20)]
    details = ("", "d" * 500)

    def writer() -> None:
        for n in range(1500):
            spool.write_event(make_event(ids[n % len(ids)], details[(n // len(ids)) % 2]))

    def reader() -> None:
        for event in spool.read_events(limit=50):
            assert event.detail in details

    caplog.set_level(logging.WARNING, logger="laserstation.spool")
    assert run_until_done(writer, reader) == []
    assert caplog.records == []


def test_the_station_taking_jobs_while_the_fetcher_writes_sees_each_whole_once_in_order(
    spool: Spool,
) -> None:
    count = 300
    art = b"<svg>" + b"x" * 100_000 + b"</svg>"
    taken: list[int] = []

    def writer() -> None:
        for n in range(count):
            assert spool.write_job(make_job(f"w{n}", art)) is True

    def reader() -> bool:
        batch = spool.take_jobs()
        for job, problem, path in batch:
            assert job is not None, problem
            taken.append(int(job.job_id[1:]))
            spool.discard(path)
        return bool(batch)

    assert run_until_done(writer, reader) == []
    while reader():  # the station catches up with what is left
        pass
    assert taken == list(range(count)), "jobs were lost, repeated or taken out of order"


JOB_WRITER_CHILD = r"""
import hashlib, sys
from laserstation.spool import Spool, SpoolJob
spool = Spool(sys.argv[1])
art = b"<svg>" + b"y" * 200_000 + b"</svg>"
for n in range(int(sys.argv[2])):
    spool.write_job(SpoolJob(f"p{n}", 1, "order", "L", "#1", "gold",
                             hashlib.sha256(art).hexdigest(), art))
"""


def test_the_station_reading_while_another_process_writes_never_sees_half_a_job(
    spool: Spool, tmp_path: Path
) -> None:
    count = 150
    proc = python(JOB_WRITER_CHILD, str(tmp_path / "spool"), str(count))
    taken: list[str] = []
    deadline = time.monotonic() + 120
    while len(taken) < count and time.monotonic() < deadline:
        for job, problem, path in spool.take_jobs():
            assert job is not None, problem
            taken.append(job.job_id)
            spool.discard(path)
    _, err = proc.communicate(timeout=60)
    assert proc.returncode == 0, err
    assert taken == [f"p{n}" for n in range(count)]


# ===================================================== 3. removing what is already gone


def test_removing_an_event_that_was_never_written_is_not_an_error(spool: Spool) -> None:
    spool.remove_event("0123456789abcdef0123456789abcdef")


def test_removing_an_event_twice_is_not_an_error(spool: Spool, tmp_path: Path) -> None:
    event_id = "0123456789abcdef0123456789abcdef"
    spool.write_event(make_event(event_id))
    spool.remove_event(event_id)
    spool.remove_event(event_id)
    assert visible(tmp_path / "spool" / "outbox") == []


def test_removing_an_event_when_the_outbox_folder_is_gone_is_not_an_error(tmp_path: Path) -> None:
    Spool(tmp_path / "nowhere").remove_event("0123456789abcdef0123456789abcdef")


def test_two_threads_removing_the_same_event_at_once_both_succeed(spool: Spool) -> None:
    for n in range(150):
        event_id = f"{n:032x}"
        spool.write_event(make_event(event_id))
        barrier = threading.Barrier(2)
        errors: list[BaseException] = []

        def remove(
            event_id: str = event_id,
            barrier: threading.Barrier = barrier,
            errors: list[BaseException] = errors,
        ) -> None:
            barrier.wait()
            try:
                spool.remove_event(event_id)
            except BaseException as exc:
                errors.append(exc)

        threads = [threading.Thread(target=remove) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=30)
        assert errors == [], f"round {n}: {errors}"


def test_removing_events_while_the_fetcher_reads_them_raises_nowhere(spool: Spool) -> None:
    ids = [f"{n:032x}" for n in range(400)]
    for event_id in ids:
        spool.write_event(make_event(event_id, "z" * 400))

    def writer() -> None:  # the station, removing acknowledged events
        for event_id in ids:
            spool.remove_event(event_id)

    def reader() -> None:  # the fetcher, collecting what to send
        spool.read_events(limit=50)

    assert run_until_done(writer, reader) == []
    assert spool.read_events(limit=1000) == []


# ===================================================== 4. two writers, the same job


def test_two_writers_writing_the_same_job_at_once_see_exactly_one_true(spool: Spool) -> None:
    art = b"<svg>" + b"q" * 20_000 + b"</svg>"
    both_true = []
    for n in range(100):
        job = make_job(f"same-{n}", art)
        barrier = threading.Barrier(2)
        results: list[object] = []

        def write(
            job: SpoolJob = job,
            barrier: threading.Barrier = barrier,
            results: list[object] = results,
        ) -> None:
            barrier.wait()
            try:
                results.append(spool.write_job(job))
            except BaseException as exc:
                results.append(exc)

        threads = [threading.Thread(target=write) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=30)
        assert all(isinstance(r, bool) for r in results), results
        if results.count(True) != 1:
            both_true.append(n)
    assert both_true == [], f"{len(both_true)} of 100 races: both writers were told True"
