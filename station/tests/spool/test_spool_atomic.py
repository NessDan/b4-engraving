"""Atomic writes: a reader never sees part of a file, and a failed write leaves nothing."""

from __future__ import annotations

import json
import os
import threading
import time
from collections.abc import Callable
from pathlib import Path

import pytest

from laserstation.spool import Spool, SpoolEvent, SpoolJob, SpoolStatus

SHA = "0123456789abcdef" * 4
EVENT_ID = "5f0c7a3e9b1d4c2a8e6f0b1c2d3e4f50"
FOLDERS = ("inbox", "cancel", "rejects", "acks", "outbox", "state")


def make_job(job_id: str = "j1", artwork: bytes = b"<svg/>") -> SpoolJob:
    return SpoolJob(
        job_id=job_id,
        attempt=1,
        kind="order",
        label="NESSDAN",
        order_ref="#1042",
        material="gold",
        artwork_sha256=SHA,
        artwork_svg=artwork,
    )


def make_event(event_id: str = EVENT_ID, detail: str = "") -> SpoolEvent:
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
        station={"mode": "armed", "message": mark * 200, "queue_length": entries},
        have=tuple((f"{mark}{n}", 1 + n % 9999, "queued") for n in range(entries)),
        written_at="2026-11-16T15:04:05Z",
    )


@pytest.fixture
def root(tmp_path: Path) -> Path:
    return tmp_path / "spool"


@pytest.fixture
def spool(root: Path) -> Spool:
    s = Spool(root)
    s.ensure_layout()
    return s


def all_entries(root: Path) -> list[str]:
    return sorted(f"{folder}/{name}" for folder in FOLDERS for name in os.listdir(root / folder))


def run_in_thread(
    work: Callable[[], object],
) -> tuple[threading.Thread, threading.Event, list[BaseException]]:
    done = threading.Event()
    errors: list[BaseException] = []

    def body() -> None:
        try:
            work()
        except BaseException as exc:
            errors.append(exc)
        finally:
            done.set()

    thread = threading.Thread(target=body, daemon=True)
    thread.start()
    return thread, done, errors


# ------------------------------------------------------------ concurrent writer and reader


def test_the_fetcher_never_reads_part_of_a_status_file(spool: Spool) -> None:
    big, small = make_status(150, "A"), make_status(2, "B")
    spool.write_status(big)

    def write() -> None:
        for n in range(600):
            spool.write_status(small if n % 2 else big)

    thread, done, errors = run_in_thread(write)
    reads, wrong = 0, 0
    while not done.is_set() or reads < 3000:
        if spool.read_status() not in (big, small):
            wrong += 1
        reads += 1
    thread.join()
    assert errors == []
    assert wrong == 0
    assert reads >= 3000


def test_the_station_takes_every_job_whole_while_the_fetcher_writes(spool: Spool) -> None:
    artworks = {
        f"j{n}": b"<svg>" + bytes([97 + n % 26]) * (20_000 + 997 * n) + b"</svg>"
        for n in range(150)
    }

    def write() -> None:
        for job_id, artwork in artworks.items():
            assert spool.write_job(make_job(job_id, artwork)) is True

    thread, done, errors = run_in_thread(write)
    seen: list[str] = []
    problems: list[str] = []
    while True:
        finished = done.is_set()
        taken = spool.take_jobs()
        for job, problem, path in taken:
            if job is None or job != make_job(job.job_id, artworks[job.job_id]):
                problems.append(problem or "a job came back changed")
            else:
                seen.append(job.job_id)
            spool.discard(path)
        if finished and not taken:
            break
    thread.join()
    assert errors == []
    assert problems == []
    assert sorted(seen) == sorted(artworks)


def test_the_fetcher_never_reads_part_of_an_event(spool: Spool) -> None:
    events = {f"{n:032x}": make_event(f"{n:032x}", "x" * (n % 500)) for n in range(300)}

    def write() -> None:
        for n, event in enumerate(events.values()):
            spool.write_event(event)
            spool.write_event(event)  # the station rewrites every unacknowledged event
            if n % 3 == 0:
                spool.remove_event(event.event_id)

    thread, done, errors = run_in_thread(write)
    reads, wrong = 0, 0
    while not done.is_set() or reads < 1000:
        for event in spool.read_events(limit=1000):
            if events.get(event.event_id) != event:
                wrong += 1
        reads += 1
    thread.join()
    assert errors == []
    assert wrong == 0
    assert len(spool.read_events(limit=1000)) == 200


# ------------------------------------------------------------------- the write protocol


def test_each_write_is_fsynced_before_it_is_renamed_into_place(
    spool: Spool, root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[tuple[str, ...]] = []
    real_fsync, real_replace = os.fsync, os.replace

    def fsync(fd: int) -> None:
        calls.append(("fsync",))
        real_fsync(fd)

    def replace(src: str, dst: str) -> None:
        calls.append(("replace", str(src), str(dst)))
        real_replace(src, dst)

    monkeypatch.setattr(os, "fsync", fsync)
    monkeypatch.setattr(os, "replace", replace)
    spool.write_status(make_status(1, "A"))

    renames = [call for call in calls if call[0] == "replace"]
    assert len(renames) == 1
    _, src, dst = renames[0]
    assert Path(dst) == root / "state" / "status.json"
    assert Path(src).parent == Path(dst).parent
    assert Path(src).name.startswith(".")
    assert ("fsync",) in calls[: calls.index(renames[0])]
    if os.name == "posix":  # the folder entry is made durable too
        assert ("fsync",) in calls[calls.index(renames[0]) :]


def test_a_write_that_fails_leaves_neither_file_nor_temporary(
    spool: Spool, root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def full_disk(*args: object, **kwargs: object) -> None:
        raise OSError(28, "No space left on device")

    # write_event and write_status publish with os.replace; write_job and the write-once
    # writers with os.link (POSIX) or os.rename (Windows), which never replace a file.
    for publish in ("replace", "rename", "link"):
        monkeypatch.setattr(os, publish, full_disk)
    writes = [
        lambda: spool.write_job(make_job()),
        lambda: spool.write_cancel("j1", 1),
        lambda: spool.write_reject("j1", 1, "Bad."),
        lambda: spool.write_ack(EVENT_ID),
        lambda: spool.write_event(make_event()),
        lambda: spool.write_status(make_status(1, "A")),
    ]
    for write in writes:
        with pytest.raises(OSError, match="No space"):
            write()
    assert all_entries(root) == []
    monkeypatch.undo()
    assert spool.write_job(make_job()) is True


def test_a_failed_rewrite_keeps_the_previous_status(
    spool: Spool, monkeypatch: pytest.MonkeyPatch
) -> None:
    old = make_status(3, "A")
    spool.write_status(old)

    def full_disk(src: str, dst: str) -> None:
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(os, "replace", full_disk)
    with pytest.raises(OSError, match="No space"):
        spool.write_status(make_status(1, "B"))
    assert spool.read_status() == old


# --------------------------------------------------------------------- temporary files


def test_readers_never_open_temporary_files(spool: Spool, root: Path) -> None:
    job = json.dumps(
        {
            "job_id": "j1",
            "attempt": 1,
            "kind": "order",
            "label": "",
            "order_ref": "",
            "material": "gold",
            "artwork_sha256": SHA,
            "artwork_svg": "<svg/>",
        }
    ).encode()
    event = json.dumps(
        {
            "event_id": EVENT_ID,
            "job_id": "j1",
            "attempt": 1,
            "type": "done",
            "at": "2026-11-16T15:04:05Z",
            "detail": "",
        }
    ).encode()
    status = json.dumps({"station": {}, "have": [], "written_at": "x"}).encode()
    (root / "inbox" / ".j1.1.job.json.0a1b.tmp").write_bytes(job)
    (root / "cancel" / ".j1.1.cancel.0a1b.tmp").write_bytes(b"")
    (root / "rejects" / ".j1.1.reject.json.0a1b.tmp").write_bytes(b'{"reason": "x"}')
    (root / "acks" / f".{EVENT_ID}.ack.0a1b.tmp").write_bytes(b"")
    (root / "outbox" / f".{EVENT_ID}.event.json.0a1b.tmp").write_bytes(event)
    (root / "state" / ".status.json.0a1b.tmp").write_bytes(status)
    assert spool.take_jobs() == []
    assert spool.take_cancels() == []
    assert spool.take_rejects() == []
    assert spool.take_acks() == []
    assert spool.read_events() == []
    assert spool.read_status() is None


def test_the_station_clears_temporaries_left_by_a_crash(spool: Spool, root: Path) -> None:
    an_hour_ago = time.time_ns() - 3600 * 10**9
    stale = [
        root / "inbox" / ".j1.1.job.json.dead.tmp",
        root / "cancel" / ".j1.1.cancel.dead.tmp",
        root / "rejects" / ".j1.1.reject.json.dead.tmp",
        root / "acks" / f".{EVENT_ID}.ack.dead.tmp",
    ]
    not_the_stations = root / "outbox" / f".{EVENT_ID}.event.json.dead.tmp"
    fresh = root / "inbox" / ".j2.1.job.json.live.tmp"
    for path in [*stale, not_the_stations, fresh]:
        path.write_bytes(b"{")
    for path in [*stale, not_the_stations]:
        os.utime(path, ns=(an_hour_ago, an_hour_ago))

    assert spool.read_events() == []
    assert spool.take_jobs() == []
    assert spool.take_cancels() == []
    assert spool.take_rejects() == []
    assert spool.take_acks() == []

    assert [path.exists() for path in stale] == [False] * 4
    assert fresh.exists()
    assert not_the_stations.exists()  # the fetcher deletes nothing


def test_the_station_clears_its_own_leftovers_when_it_writes(spool: Spool, root: Path) -> None:
    an_hour_ago = time.time_ns() - 3600 * 10**9
    stale = [
        root / "outbox" / f".{EVENT_ID}.event.json.dead.tmp",
        root / "state" / ".status.json.dead.tmp",
    ]
    junk = [root / "outbox" / "junk", root / "state" / "old-status.json"]
    fresh = root / "state" / ".status.json.live.tmp"
    for path in [*stale, *junk, fresh]:
        path.write_bytes(b"{")
    for path in stale:
        os.utime(path, ns=(an_hour_ago, an_hour_ago))

    spool.write_event(make_event("a" * 32))
    spool.write_status(make_status(1, "A"))

    assert [path.exists() for path in [*stale, *junk]] == [False] * 4
    assert fresh.exists()
    assert sorted(os.listdir(root / "outbox")) == ["a" * 32 + ".event.json"]
