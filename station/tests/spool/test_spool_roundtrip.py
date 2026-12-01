"""Round trips through the spool, the way the fetcher and the station use it."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from laserstation.spool import Spool, SpoolEvent, SpoolJob, SpoolStatus

SVG = (
    b'<svg xmlns="http://www.w3.org/2000/svg" width="80mm" height="61mm" '
    b'viewBox="0 0 80 61"><path d="M10 10 L20 10 L20 20 Z"/></svg>'
)
SHA = "0123456789abcdef" * 4
EVENT_ID = "5f0c7a3e9b1d4c2a8e6f0b1c2d3e4f50"
FOLDERS = ("inbox", "cancel", "rejects", "acks", "outbox", "state")


def make_job(job_id: str = "j_8Hw2", attempt: int = 1, **changes: object) -> SpoolJob:
    fields: dict[str, object] = {
        "job_id": job_id,
        "attempt": attempt,
        "kind": "order",
        "label": "NESSDAN",
        "order_ref": "#1042",
        "material": "gold",
        "artwork_sha256": SHA,
        "artwork_svg": SVG,
    }
    fields.update(changes)
    return SpoolJob(**fields)


def make_event(event_id: str = EVENT_ID, **changes: object) -> SpoolEvent:
    fields: dict[str, object] = {
        "event_id": event_id,
        "job_id": "j_3kQ9",
        "attempt": 1,
        "type": "received",
        "at": "2026-11-16T15:04:05Z",
        "detail": "",
    }
    fields.update(changes)
    return SpoolEvent(**fields)


def make_status(**changes: object) -> SpoolStatus:
    fields: dict[str, object] = {
        "station": {
            "mode": "laser_off",
            "message": "Load a gold blank, then switch the laser on.",
            "problem": None,
            "current_job": {"job_id": "j_3kQ9", "attempt": 1},
            "last_outcome": None,
            "laser_connected": False,
            "queue_length": 1,
        },
        "have": (("j_3kQ9", 1, "queued"), ("j_4", 2, "marking")),
        "written_at": "2026-11-16T15:04:05Z",
    }
    fields.update(changes)
    return SpoolStatus(**fields)


@pytest.fixture
def root(tmp_path: Path) -> Path:
    return tmp_path / "spool"


@pytest.fixture
def spool(root: Path) -> Spool:
    s = Spool(root)
    s.ensure_layout()
    return s


def visible(folder: Path) -> list[str]:
    return sorted(os.listdir(folder))


# ------------------------------------------------------------------------------ layout


def test_ensure_layout_creates_the_six_folders_and_can_run_again(root: Path) -> None:
    spool = Spool(str(root))
    spool.ensure_layout()
    (root / "inbox" / "keep.txt").write_bytes(b"x")
    spool.ensure_layout()
    for name in FOLDERS:
        assert (root / name).is_dir()
    assert (root / "inbox" / "keep.txt").read_bytes() == b"x"


def test_constructing_a_spool_touches_nothing(root: Path) -> None:
    Spool(root)
    assert not root.exists()


# -------------------------------------------------------------------------------- jobs


def test_a_job_written_by_the_fetcher_is_taken_whole_by_the_station(
    spool: Spool, root: Path
) -> None:
    job = make_job()
    assert spool.write_job(job) is True
    taken = spool.take_jobs()
    assert taken == [(job, "", root / "inbox" / "j_8Hw2.1.job.json")]
    assert isinstance(taken[0][0].artwork_svg, bytes)


def test_the_job_file_holds_exactly_the_agreed_keys_in_ascii(spool: Spool, root: Path) -> None:
    spool.write_job(make_job(label="Zoë Ø", order_ref="#7"))
    raw = (root / "inbox" / "j_8Hw2.1.job.json").read_bytes()
    assert raw.isascii()
    assert json.loads(raw) == {
        "job_id": "j_8Hw2",
        "attempt": 1,
        "kind": "order",
        "label": "Zoë Ø",
        "order_ref": "#7",
        "material": "gold",
        "artwork_sha256": SHA,
        "artwork_svg": SVG.decode("ascii"),
    }


def test_a_non_ascii_label_survives_the_round_trip(spool: Spool) -> None:
    job = make_job(label="Zoë Ø 中")
    spool.write_job(job)
    assert spool.take_jobs()[0][0] == job


def test_write_job_refuses_to_replace_a_job_already_there(spool: Spool) -> None:
    first = make_job(label="FIRST")
    assert spool.write_job(first) is True
    assert spool.write_job(make_job(label="SECOND")) is False
    assert [item[0] for item in spool.take_jobs()] == [first]


def test_taking_does_not_remove_until_the_station_discards(spool: Spool, root: Path) -> None:
    spool.write_job(make_job())
    first = spool.take_jobs()
    assert spool.take_jobs() == first
    spool.discard(first[0][2])
    assert spool.take_jobs() == []
    assert visible(root / "inbox") == []
    spool.discard(first[0][2])  # already gone: no error


def test_a_job_can_be_written_again_after_the_station_discarded_it(spool: Spool) -> None:
    spool.write_job(make_job())
    spool.discard(spool.take_jobs()[0][2])
    assert spool.write_job(make_job()) is True


def test_the_largest_artwork_round_trips(spool: Spool, root: Path) -> None:
    job = make_job(artwork_svg=b"a" * 1_000_000)
    assert spool.write_job(job) is True
    assert spool.take_jobs() == [(job, "", root / "inbox" / "j_8Hw2.1.job.json")]


def test_jobs_come_back_oldest_first_not_by_name(spool: Spool) -> None:
    for job_id in ("zz", "mm", "aa", "qq"):
        spool.write_job(make_job(job_id))
    assert [item[0].job_id for item in spool.take_jobs()] == ["zz", "mm", "aa", "qq"]


def test_order_holds_when_the_clock_stepped_back_between_writes(spool: Spool, root: Path) -> None:
    # The Pi has no clock battery: after a reboot the clock can be behind the files
    # written before it. Simulate that by dating the first file an hour in the future.
    spool.write_job(make_job("later_name_first"))
    first = root / "inbox" / "later_name_first.1.job.json"
    future = first.stat().st_mtime_ns + 3600 * 10**9
    os.utime(first, ns=(future, future))
    spool.write_job(make_job("a_second"))
    assert [item[0].job_id for item in spool.take_jobs()] == ["later_name_first", "a_second"]


def test_take_jobs_returns_at_most_twenty_per_call_oldest_first(spool: Spool) -> None:
    ids = [f"job{n:02d}" for n in range(25)][::-1]
    for job_id in ids:
        spool.write_job(make_job(job_id))
    first = spool.take_jobs()
    assert [item[0].job_id for item in first] == ids[:20]
    for _job, _problem, path in first:
        spool.discard(path)
    assert [item[0].job_id for item in spool.take_jobs()] == ids[20:]


# ------------------------------------------------------------------ cancels, rejects, acks


def test_a_cancel_is_an_empty_file_named_for_the_pair(spool: Spool, root: Path) -> None:
    spool.write_cancel("j_3kQ9", 3)
    path = root / "cancel" / "j_3kQ9.3.cancel"
    assert path.read_bytes() == b""
    assert spool.take_cancels() == [("j_3kQ9", 3, path)]
    spool.write_cancel("j_3kQ9", 3)  # writing it again is harmless
    assert spool.take_cancels() == [("j_3kQ9", 3, path)]
    spool.discard(path)
    assert spool.take_cancels() == []


def test_cancels_come_back_oldest_first(spool: Spool) -> None:
    spool.write_cancel("zz", 1)
    spool.write_cancel("aa", 1)
    assert [item[0] for item in spool.take_cancels()] == ["zz", "aa"]


def test_writing_a_cancel_again_keeps_its_place_in_the_queue(spool: Spool, root: Path) -> None:
    spool.write_cancel("zz", 1)
    path = root / "cancel" / "zz.1.cancel"
    before = path.stat().st_mtime_ns
    spool.write_cancel("aa", 1)
    spool.write_cancel("zz", 1)
    assert path.stat().st_mtime_ns == before
    assert [item[0] for item in spool.take_cancels()] == ["zz", "aa"]


def test_acks_and_rejects_come_back_oldest_first(spool: Spool) -> None:
    for event_id in ("f" * 32, "0" * 32, "8" * 32):
        spool.write_ack(event_id)
    assert [item[0] for item in spool.take_acks()] == ["f" * 32, "0" * 32, "8" * 32]
    spool.write_reject("zz", 1, "Bad.")
    spool.write_reject("aa", 1, "Bad.")
    assert [item[0] for item in spool.take_rejects()] == ["zz", "aa"]


def test_a_reject_carries_its_reason(spool: Spool, root: Path) -> None:
    spool.write_reject("j_8Hw2", 2, "The artwork is larger than 1,000,000 bytes.")
    path = root / "rejects" / "j_8Hw2.2.reject.json"
    assert json.loads(path.read_bytes()) == {
        "reason": "The artwork is larger than 1,000,000 bytes."
    }
    assert spool.take_rejects() == [
        ("j_8Hw2", 2, "The artwork is larger than 1,000,000 bytes.", path)
    ]
    spool.discard(path)
    assert spool.take_rejects() == []


def test_an_ack_is_an_empty_file_named_for_the_event(spool: Spool, root: Path) -> None:
    spool.write_ack(EVENT_ID)
    path = root / "acks" / f"{EVENT_ID}.ack"
    assert path.read_bytes() == b""
    assert spool.take_acks() == [(EVENT_ID, path)]
    spool.discard(path)
    assert spool.take_acks() == []


# ------------------------------------------------------------------------------- events


def test_an_event_written_by_the_station_is_read_by_the_fetcher(spool: Spool, root: Path) -> None:
    event = make_event(
        type="rejected", detail="The file contains a <rect>; only <path> is allowed."
    )
    spool.write_event(event)
    raw = (root / "outbox" / f"{EVENT_ID}.event.json").read_bytes()
    assert raw.isascii()
    assert json.loads(raw) == {
        "event_id": EVENT_ID,
        "job_id": "j_3kQ9",
        "attempt": 1,
        "type": "rejected",
        "at": "2026-11-16T15:04:05Z",
        "detail": "The file contains a <rect>; only <path> is allowed.",
    }
    assert spool.read_events() == [event]
    assert spool.read_events() == [event]  # reading removes nothing


def test_write_event_is_idempotent_and_rewrites_a_lost_file(spool: Spool, root: Path) -> None:
    event = make_event(detail="Zoë")
    path = root / "outbox" / f"{EVENT_ID}.event.json"
    spool.write_event(event)
    before = path.stat().st_mtime_ns
    spool.write_event(event)
    assert path.stat().st_mtime_ns == before  # an identical file is left alone
    assert visible(root / "outbox") == [f"{EVENT_ID}.event.json"]
    path.unlink()
    spool.write_event(event)
    assert spool.read_events() == [event]


def test_write_event_repairs_a_damaged_file(spool: Spool, root: Path) -> None:
    path = root / "outbox" / f"{EVENT_ID}.event.json"
    path.write_bytes(b'{"event_id": "half')
    spool.write_event(make_event())
    assert spool.read_events() == [make_event()]


def test_remove_event_deletes_it_and_tolerates_a_missing_file(spool: Spool) -> None:
    spool.write_event(make_event())
    spool.remove_event(EVENT_ID)
    assert spool.read_events() == []
    spool.remove_event(EVENT_ID)


def test_events_come_back_oldest_first_up_to_the_limit(spool: Spool) -> None:
    ids = [f"{n:x}" * 32 for n in (15, 9, 12, 1, 3)]
    for event_id in ids:
        spool.write_event(make_event(event_id))
    assert [e.event_id for e in spool.read_events()] == ids
    assert [e.event_id for e in spool.read_events(limit=2)] == ids[:2]
    assert spool.read_events(limit=0) == []


def test_every_event_type_of_the_device_api_is_accepted(spool: Spool) -> None:
    types = ("received", "rejected", "started", "done", "interrupted", "failed", "cancelled")
    for n, event_type in enumerate(types):
        spool.write_event(make_event(f"{n:032x}", type=event_type))
    assert [e.type for e in spool.read_events()] == list(types)


# ------------------------------------------------------------------------------- status


def test_status_round_trip_and_file_shape(spool: Spool, root: Path) -> None:
    status = make_status()
    spool.write_status(status)
    assert spool.read_status() == status
    assert json.loads((root / "state" / "status.json").read_bytes()) == {
        "station": {
            "mode": "laser_off",
            "message": "Load a gold blank, then switch the laser on.",
            "problem": None,
            "current_job": {"job_id": "j_3kQ9", "attempt": 1},
            "last_outcome": None,
            "laser_connected": False,
            "queue_length": 1,
        },
        "have": [
            {"job_id": "j_3kQ9", "attempt": 1, "state": "queued"},
            {"job_id": "j_4", "attempt": 2, "state": "marking"},
        ],
        "written_at": "2026-11-16T15:04:05Z",
    }


def test_read_status_is_none_until_the_station_writes_one(spool: Spool) -> None:
    assert spool.read_status() is None


def test_write_status_replaces_the_previous_one(spool: Spool, root: Path) -> None:
    spool.write_status(make_status())
    newer = make_status(have=(), written_at="2026-11-16T15:04:10Z")
    spool.write_status(newer)
    assert spool.read_status() == newer
    assert visible(root / "state") == ["status.json"]


# ------------------------------------------------------------------------ missing folders


def test_readers_treat_missing_folders_as_empty(tmp_path: Path) -> None:
    spool = Spool(tmp_path / "never-made")
    assert spool.take_jobs() == []
    assert spool.take_cancels() == []
    assert spool.take_rejects() == []
    assert spool.take_acks() == []
    assert spool.read_events() == []
    assert spool.read_status() is None


def test_writers_raise_when_folders_are_missing(tmp_path: Path) -> None:
    spool = Spool(tmp_path / "never-made")
    with pytest.raises(FileNotFoundError):
        spool.write_job(make_job())
    with pytest.raises(FileNotFoundError):
        spool.write_cancel("j1", 1)
    with pytest.raises(FileNotFoundError):
        spool.write_reject("j1", 1, "Bad.")
    with pytest.raises(FileNotFoundError):
        spool.write_ack(EVENT_ID)
    with pytest.raises(FileNotFoundError):
        spool.write_event(make_event())
    with pytest.raises(FileNotFoundError):
        spool.write_status(make_status())
    spool.ensure_layout()
    assert spool.write_job(make_job()) is True


def test_one_lost_folder_does_not_stop_the_others(spool: Spool, root: Path) -> None:
    (root / "outbox").rmdir()
    spool.write_job(make_job())
    with pytest.raises(FileNotFoundError):
        spool.write_event(make_event())
    assert spool.read_events() == []
    assert len(spool.take_jobs()) == 1
