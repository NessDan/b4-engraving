"""laserstation.spool: what the fixes after the attack review promise.

- a pair is never both a job and a reject in the spool (the first word on a pair stands);
- ``waiting`` counts what the station has not taken, so the fetcher can stop adding;
- the writers that never replace publish in one step that refuses an existing name;
- ``discard`` and ``remove_event`` never raise for what the fetcher put on disk;
- an entry the station cannot remove is logged once, not on every call;
- a folder planted under ``status.json`` while the status is written is removed.
"""

from __future__ import annotations

import logging
import os
import shutil
import stat
from pathlib import Path

import pytest

from laserstation.spool import Spool, SpoolEvent, SpoolJob, SpoolStatus

SHA = "0123456789abcdef" * 4
EVENT_ID = "5f0c7a3e9b1d4c2a8e6f0b1c2d3e4f50"
FOLDERS = ("inbox", "cancel", "rejects", "acks", "outbox", "state")


def make_job(job_id: str = "j1", label: str = "NESSDAN") -> SpoolJob:
    return SpoolJob(job_id, 1, "order", label, "#1042", "gold", SHA, b"<svg/>")


@pytest.fixture
def root(tmp_path: Path) -> Path:
    return tmp_path / "spool"


@pytest.fixture
def spool(root: Path) -> Spool:
    s = Spool(root)
    s.ensure_layout()
    return s


def dotfiles(root: Path) -> list[str]:
    return [f"{f}/{n}" for f in FOLDERS for n in os.listdir(root / f) if n.startswith(".")]


# ------------------------------------------------------------------- one word per pair


def test_a_reject_is_not_written_while_the_pairs_job_waits(spool: Spool, root: Path) -> None:
    assert spool.write_job(make_job()) is True
    spool.write_reject("j1", 1, "The job's material must be 1 to 40 characters.")
    assert os.listdir(root / "rejects") == []
    assert [job.job_id for job, _, _ in spool.take_jobs() if job] == ["j1"]


def test_a_job_is_not_written_while_the_pairs_reject_waits(spool: Spool, root: Path) -> None:
    spool.write_reject("j1", 1, "The job's material must be 1 to 40 characters.")
    assert spool.write_job(make_job()) is False
    assert os.listdir(root / "inbox") == []
    assert [r[:2] for r in spool.take_rejects()] == [("j1", 1)]


def test_other_pairs_are_not_held_up_by_a_reject(spool: Spool) -> None:
    spool.write_reject("j1", 1, "Bad.")
    assert spool.write_job(make_job("j2")) is True
    assert spool.write_job(SpoolJob("j1", 2, "order", "", "", "gold", SHA, b"<svg/>")) is True


# ------------------------------------------------------------------------------ waiting


def test_waiting_counts_valid_files_only_and_removes_nothing(spool: Spool, root: Path) -> None:
    spool.write_job(make_job("j1"))
    spool.write_job(make_job("j2"))
    (root / "inbox" / "junk").write_bytes(b"x")
    (root / "inbox" / ".j3.1.job.json.0123456789abcdef.tmp").write_bytes(b"x")
    (root / "inbox" / "j4.1.job.json").mkdir()
    spool.write_cancel("j1", 1)
    assert spool.waiting("inbox") == 2
    assert spool.waiting("cancel") == 1
    assert spool.waiting("rejects") == 0
    assert spool.waiting("acks") == 0
    assert len(os.listdir(root / "inbox")) == 5


@pytest.mark.parametrize("folder", ["outbox", "state", "../inbox", ""])
def test_waiting_refuses_other_folders(spool: Spool, folder: str) -> None:
    with pytest.raises(ValueError, match="counted"):
        spool.waiting(folder)


def test_waiting_in_a_missing_folder_is_zero(tmp_path: Path) -> None:
    assert Spool(tmp_path / "never-made").waiting("inbox") == 0


# ------------------------------------------------------------- publishing never replaces


def test_a_job_file_that_appears_while_writing_is_kept_and_false_is_returned(
    spool: Spool, root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The other writer wins between write_job's first look and its publish.
    final = root / "inbox" / "j1.1.job.json"
    real_fsync = os.fsync

    def the_other_writer_wins(fd: int) -> None:
        if not final.exists():
            final.write_bytes(b"the other writer's job")
        real_fsync(fd)

    monkeypatch.setattr(os, "fsync", the_other_writer_wins)
    assert spool.write_job(make_job()) is False
    assert final.read_bytes() == b"the other writer's job"
    assert dotfiles(root) == []


@pytest.mark.parametrize("which", ["cancel", "reject", "ack"])
def test_a_write_once_file_that_appears_while_writing_is_kept(
    spool: Spool, root: Path, monkeypatch: pytest.MonkeyPatch, which: str
) -> None:
    final, write = {
        "cancel": (root / "cancel" / "j1.1.cancel", lambda: spool.write_cancel("j1", 1)),
        "reject": (
            root / "rejects" / "j1.1.reject.json",
            lambda: spool.write_reject("j1", 1, "Mine."),
        ),
        "ack": (root / "acks" / f"{EVENT_ID}.ack", lambda: spool.write_ack(EVENT_ID)),
    }[which]
    real_fsync = os.fsync

    def the_other_writer_wins(fd: int) -> None:
        if not final.exists():
            final.write_bytes(b"first")
        real_fsync(fd)

    monkeypatch.setattr(os, "fsync", the_other_writer_wins)
    write()
    assert final.read_bytes() == b"first"
    assert dotfiles(root) == []


# ------------------------------------------------------------- discard never raises


def test_discard_logs_and_carries_on_when_removal_fails(
    spool: Spool, root: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    spool.write_job(make_job())
    [(_, _, path)] = spool.take_jobs()

    def broken(*args: object, **kwargs: object) -> None:
        raise OSError(5, "Input/output error")

    monkeypatch.setattr(os, "unlink", broken)
    with caplog.at_level(logging.WARNING):
        spool.discard(path)  # must not raise
    assert "Could not remove" in caplog.text
    monkeypatch.undo()
    spool.discard(path)
    assert not os.path.lexists(path)


def test_remove_event_removes_a_link_without_following_it(
    spool: Spool, root: Path, tmp_path: Path
) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep").write_bytes(b"keep")
    link = root / "outbox" / f"{EVENT_ID}.event.json"
    try:
        if os.name == "nt":
            import _winapi  # noqa: PLC0415 - Windows only

            _winapi.CreateJunction(str(outside), str(link))
        else:
            os.symlink(outside, link, target_is_directory=True)
    except OSError:
        pytest.skip("this system does not let the test make a link")
    spool.remove_event(EVENT_ID)
    assert not os.path.lexists(link)
    assert (outside / "keep").read_bytes() == b"keep"


def test_discard_still_refuses_paths_outside_the_intake_folders(spool: Spool, root: Path) -> None:
    for path in (root / "state" / "status.json", root / "inbox" / ".." / "x", root / "inbox"):
        with pytest.raises(ValueError, match="discard"):
            spool.discard(path)


# ------------------------------------------------------------------ logged only once


def test_an_entry_that_cannot_be_removed_is_logged_once(
    spool: Spool, root: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    planted = root / "inbox" / "j1.1.job.json"
    planted.mkdir()
    (planted / "x").write_bytes(b"x")

    def refuse(*args: object, **kwargs: object) -> None:
        raise OSError(13, "Permission denied")

    monkeypatch.setattr(shutil, "rmtree", refuse)
    with caplog.at_level(logging.WARNING):
        for _ in range(5):
            assert spool.take_jobs() == []
    assert caplog.text.count("Could not remove") == 1
    assert "Removed" not in caplog.text  # never claimed before it happened
    monkeypatch.undo()
    caplog.clear()
    with caplog.at_level(logging.WARNING):
        assert spool.take_jobs() == []
    assert not os.path.lexists(planted)
    assert "Removed" in caplog.text


# ------------------------------------------------------------- status over a planted folder


def test_a_folder_planted_while_the_status_is_written_is_removed(
    spool: Spool, root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    planted = root / "state" / "status.json"
    real_fsync = os.fsync

    def plant_then_fsync(fd: int) -> None:
        if not planted.exists():  # after the sweep, before the file is moved into place
            planted.mkdir()
            (planted / "x").write_bytes(b"x")
        real_fsync(fd)

    monkeypatch.setattr(os, "fsync", plant_then_fsync)
    status = SpoolStatus(station={"mode": "armed"}, have=(), written_at="t")
    spool.write_status(status)
    assert stat.S_ISREG(os.lstat(planted).st_mode)
    monkeypatch.undo()
    assert spool.read_status() == status


def test_write_event_over_a_planted_full_folder(spool: Spool, root: Path) -> None:
    planted = root / "outbox" / f"{EVENT_ID}.event.json"
    planted.mkdir()
    (planted / "x").write_bytes(b"x")
    event = SpoolEvent(EVENT_ID, "j1", 1, "received", "2026-11-16T15:04:05Z", "")
    spool.write_event(event)
    assert spool.read_events() == [event]
