"""Attack on the station side of the spool by a fetcher process that has been taken over.

The attacker writes straight into the spool folders, bypassing ``Spool``'s writers. The
station side must never follow a link out of the spool, never read more than its limit
from one file, never raise anything but its documented exceptions, and always be able to
get rid of what was planted.

These tests were written by a reviewer who did not write ``spool.py``. A failing test here
is a reported defect; it is left failing on purpose.
"""

from __future__ import annotations

import json
import os
import stat
import threading
import time
from pathlib import Path

import pytest

from laserstation.spool import (
    JOBS_PER_TAKE,
    MAX_JOB_FILE_BYTES,
    Spool,
    SpoolEvent,
    SpoolJob,
    SpoolStatus,
)

SVG = '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 8 6"><path d="M1 1L5 1Z"/></svg>'
SHA = "ab" * 32
EVENT_ID = "0123456789abcdef0123456789abcdef"


def job_obj(job_id: str = "j1", attempt: object = 1, **changes: object) -> dict[str, object]:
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
    return fields


def job_bytes(job_id: str = "j1", attempt: object = 1, **changes: object) -> bytes:
    return json.dumps(job_obj(job_id, attempt, **changes)).encode("ascii")


@pytest.fixture
def root(tmp_path: Path) -> Path:
    return tmp_path / "spool"


@pytest.fixture
def spool(root: Path) -> Spool:
    s = Spool(root)
    s.ensure_layout()
    return s


@pytest.fixture
def read_meter(monkeypatch: pytest.MonkeyPatch) -> dict[str, int]:
    """Counts every byte any os.read call returns while the test runs."""
    meter = {"bytes": 0, "calls": 0}
    real_read = os.read

    def counting_read(fd: int, n: int) -> bytes:
        data = real_read(fd, n)
        meter["bytes"] += len(data)
        meter["calls"] += 1
        return data

    monkeypatch.setattr(os, "read", counting_read)
    return meter


def plant(folder: Path, name: str, data: bytes) -> Path:
    path = folder / name
    path.write_bytes(data)
    return path


def drain_jobs(spool: Spool, rounds: int = 20) -> list[tuple[SpoolJob | None, str, Path]]:
    """Take and discard until the inbox gives nothing more; return everything taken."""
    seen: list[tuple[SpoolJob | None, str, Path]] = []
    for _ in range(rounds):
        batch = spool.take_jobs()
        if not batch:
            break
        for item in batch:
            seen.append(item)
            spool.discard(item[2])
    return seen


def make_link_to_folder(link: Path, target: Path) -> None:
    """A symlink on POSIX, a directory junction on Windows (no privilege needed)."""
    if os.name == "nt":
        import _winapi  # noqa: PLC0415 - Windows only

        _winapi.CreateJunction(str(target), str(link))
    else:
        os.symlink(target, link, target_is_directory=True)


def make_sparse(path: Path, size: int) -> None:
    with path.open("wb") as handle:
        if os.name == "nt":
            import ctypes  # noqa: PLC0415 - Windows only
            import msvcrt  # noqa: PLC0415
            from ctypes import wintypes  # noqa: PLC0415

            fsctl_set_sparse = 0x000900C4
            returned = wintypes.DWORD()
            ok = ctypes.windll.kernel32.DeviceIoControl(
                wintypes.HANDLE(msvcrt.get_osfhandle(handle.fileno())),
                fsctl_set_sparse,
                None,
                0,
                None,
                0,
                ctypes.byref(returned),
                None,
            )
            if not ok:
                pytest.skip("this file system cannot make a sparse file")
        handle.truncate(size)


# --------------------------------------------------------------------- names that do not parse

HOSTILE_INBOX_NAMES = [
    "j1.01.job.json",  # leading zero
    "j1.0.job.json",
    "j1.10000.job.json",
    "j1.-1.job.json",
    "j1.1.0.job.json",
    f"j1.{chr(0xFF11)}.job.json",  # fullwidth digit one
    f"j1.{chr(0x0661)}.job.json",  # Arabic-Indic digit one
    f"{chr(0xFF4A)}1.1.job.json",  # fullwidth j
    f"j{chr(0x0430)}1.1.job.json",  # Cyrillic a
    f"j1{chr(0x2024)}1.job.json",  # one dot leader instead of a dot
    "j1.1.job.json.tmp",
    "j1.1.job.jsonx",
    "j1.1.JOB.JSON",
    "j1.1.job",
    "j1.1.cancel",  # right kind of name, wrong folder
    "j1..1.job.json",
    "j 1.1.job.json",
    "j1.1 .job.json",
    "a" * 65 + ".1.job.json",
    "-.1.job.jsonn",
    "j1.1.job.json~",
    "j1.1.reject.json",
    f"{chr(0x202E)}j1.1.job.json",  # right-to-left override in front
]


def test_names_that_do_not_parse_are_never_returned_and_are_swept(spool: Spool, root: Path) -> None:
    inbox = root / "inbox"
    for name in HOSTILE_INBOX_NAMES:
        plant(inbox, name, job_bytes())
    assert spool.take_jobs() == []
    assert spool.take_cancels() == []
    left = sorted(os.listdir(inbox))
    assert left == [], f"the station left planted names in the inbox: {left!r}"


def test_posix_only_names_are_never_returned_and_are_swept(spool: Spool, root: Path) -> None:
    if os.name == "nt":
        pytest.skip("Windows cannot make these names")
    inbox = root / "inbox"
    names = ["j1\n.1.job.json", "j1.1.job.json\n", "j1\\x.1.job.json", "j1:1.1.job.json"]
    names.append("j1\udcff.1.job.json")  # an undecodable byte, as Python shows it
    for name in names:
        plant(inbox, name, job_bytes())
    assert spool.take_jobs() == []
    assert os.listdir(inbox) == []


def test_64_character_id_is_accepted_and_65_is_not(spool: Spool, root: Path) -> None:
    inbox = root / "inbox"
    good = "a" * 64
    plant(inbox, f"{good}.1.job.json", job_bytes(good))
    plant(inbox, f"{'b' * 65}.1.job.json", job_bytes("b" * 65))
    taken = spool.take_jobs()
    assert [(job.job_id if job else None) for job, _, _ in taken] == [good]


# ------------------------------------------------------- valid names with hostile contents

HOSTILE_CONTENTS: dict[str, bytes] = {
    "name disagrees with id": job_bytes("j2"),
    "name disagrees with attempt": job_bytes("j1", 2),
    "id differs only by case": job_bytes("J1"),
    "trailing data after the object": job_bytes() + b"{}",
    "trailing garbage": job_bytes() + b"\x00garbage",
    "two objects": job_bytes() + b"\n" + job_bytes(),
    "key that differs only by case": json.dumps({**job_obj(), "Job_id": "j1"}).encode(),
    "key renamed by case": json.dumps(
        {("JOB_ID" if k == "job_id" else k): v for k, v in job_obj().items()}
    ).encode(),
    "duplicate key, second wins in plain json": job_bytes()[:-1] + b',"job_id":"j1"}',
    "artwork is a list": job_bytes(artwork_svg=[SVG]),
    "artwork is a number": job_bytes(artwork_svg=5),
    "artwork is null": job_bytes(artwork_svg=None),
    "artwork is an object": job_bytes(artwork_svg={"svg": SVG}),
    "artwork is true": job_bytes(artwork_svg=True),
    "artwork is not ASCII after escapes": job_bytes(artwork_svg=f"<svg>{chr(0xE9)}</svg>"),
    "artwork one character too long": job_bytes(artwork_svg="a" * 1_000_001),
    "attempt is a string": job_bytes(attempt="1"),
    "attempt is a float": job_bytes(attempt=1.0),
    "attempt in exponent form": job_bytes().replace(b'"attempt": 1', b'"attempt": 1e0'),
    "attempt is true": job_bytes(attempt=True),
    "attempt is huge": job_bytes().replace(b'"attempt": 1', b'"attempt": ' + b"9" * 5000),
    "number with 5000 digits elsewhere": job_bytes().replace(b'"NESSDAN"', b"1" + b"0" * 5000),
    "float overflow": job_bytes().replace(b'"NESSDAN"', b"1e999"),
    "NaN": job_bytes().replace(b'"NESSDAN"', b"NaN"),
    "array instead of object": b"[" + job_bytes() + b"]",
    "null": b"null",
    "empty file": b"",
    "only whitespace": b" \n\t ",
    "byte-order mark": b"\xef\xbb\xbf" + job_bytes(),
    "UTF-16": job_bytes().decode("ascii").encode("utf-16"),
    "NUL bytes": b"\x00" * 4096,
    "binary junk": bytes(range(256)) * 16,
    "deeply nested arrays": b"[" * 1_400_000,
    "deeply nested objects": b'{"a":' * 280_000,
    "label with a control character": job_bytes(label="NESS\u0007DAN"),
    "label with right-to-left override": job_bytes(label=f"NESS{chr(0x202E)}DAN"),
    "label with a lone surrogate": job_bytes().replace(b"NESSDAN", b"\\ud800"),
    "material with a capital letter": job_bytes(material="Gold"),
    "material with a path": job_bytes(material="../gold"),
    "sha256 in upper case": job_bytes(artwork_sha256="AB" * 32),
    "kind unknown": job_bytes(kind="burn"),
}


@pytest.mark.parametrize("case", sorted(HOSTILE_CONTENTS))
def test_hostile_content_comes_back_as_a_problem_and_can_be_removed(
    spool: Spool, root: Path, case: str
) -> None:
    path = plant(root / "inbox", "j1.1.job.json", HOSTILE_CONTENTS[case])
    taken = spool.take_jobs()
    assert len(taken) == 1
    job, problem, where = taken[0]
    assert job is None
    assert isinstance(problem, str)
    assert problem
    assert len(problem) < 200
    assert "\n" not in problem
    assert where == path
    spool.discard(where)
    assert not os.path.lexists(path)


def test_problems_never_quote_the_file(spool: Spool, root: Path) -> None:
    marker = "EVIL-MARKER-7f3a"
    plant(root / "inbox", "j1.1.job.json", job_bytes(kind=marker))
    plant(root / "inbox", "j2.1.job.json", job_bytes("j2", label=marker + "\u0007"))
    plant(root / "inbox", "j3.1.job.json", job_bytes("j3", **{marker: 1}))
    plant(root / "inbox", "j4.1.job.json", job_bytes("j4") + marker.encode())
    problems = [problem for _, problem, _ in spool.take_jobs()]
    assert len(problems) == 4
    assert all(marker not in problem for problem in problems)


# ----------------------------------------------------------------------- size and time limits


def test_a_1_gb_sparse_file_is_refused_without_reading_it(
    spool: Spool, root: Path, read_meter: dict[str, int]
) -> None:
    path = root / "inbox" / "j1.1.job.json"
    make_sparse(path, 1 << 30)
    started = time.perf_counter()
    taken = spool.take_jobs()
    elapsed = time.perf_counter() - started
    assert len(taken) == 1
    assert taken[0][0] is None
    assert read_meter["bytes"] <= MAX_JOB_FILE_BYTES + 1
    assert elapsed < 2.0
    spool.discard(path)
    assert not os.path.lexists(path)


def test_a_file_that_grows_while_it_is_read_is_cut_off_at_the_limit(
    spool: Spool, root: Path, read_meter: dict[str, int]
) -> None:
    path = plant(root / "inbox", "j1.1.job.json", job_bytes())
    stop = threading.Event()

    def grow() -> None:
        chunk = b" " * 262_144
        with path.open("ab") as handle:
            while not stop.is_set():
                handle.write(chunk)
                handle.flush()

    grower = threading.Thread(target=grow, daemon=True)
    grower.start()
    try:
        for _ in range(30):
            before = read_meter["bytes"]
            taken = spool.take_jobs()
            assert read_meter["bytes"] - before <= MAX_JOB_FILE_BYTES + 1
            assert len(taken) == 1
            job, problem, _ = taken[0]
            assert (job is None) == bool(problem)
            if os.path.getsize(path) > 3 * MAX_JOB_FILE_BYTES:
                break
    finally:
        stop.set()
        grower.join(timeout=5)
    assert spool.take_jobs()[0][0] is None
    spool.discard(path)
    assert not os.path.lexists(path)


def test_files_that_change_while_being_read_never_raise(spool: Spool, root: Path) -> None:
    inbox = root / "inbox"
    path = inbox / "j1.1.job.json"
    good_a = job_bytes(label="AAAAAAA")
    good_b = job_bytes(label="BBBBBBB")
    variants = [good_a, b"{", good_b, b"[" * 50_000, b"\x00" * 100]
    stop = threading.Event()

    def churn() -> None:
        n = 0
        while not stop.is_set():
            n += 1
            data = variants[n % len(variants)]
            temp = inbox / f".attack{n % 7}"
            try:
                if n % 3 == 0:  # rewrite in place, torn writes included
                    with path.open("r+b" if path.exists() else "wb") as handle:
                        handle.write(data)
                        handle.truncate()
                elif n % 11 == 0:
                    path.unlink()
                else:
                    temp.write_bytes(data)
                    os.replace(temp, path)
            except OSError:
                continue

    attacker = threading.Thread(target=churn, daemon=True)
    attacker.start()
    seen_jobs = 0
    try:
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            for job, problem, where in spool.take_jobs():
                assert where == path
                assert isinstance(problem, str)
                if job is not None:
                    seen_jobs += 1
                    assert problem == ""
                    assert job.job_id == "j1"
                    assert job.attempt == 1
                else:
                    assert problem
    finally:
        stop.set()
        attacker.join(timeout=5)
    for _, _, where in spool.take_jobs():
        spool.discard(where)
    assert not os.path.lexists(path)


@pytest.mark.slow
def test_100000_files_in_the_inbox(spool: Spool, root: Path, read_meter: dict[str, int]) -> None:
    """Measured on the dev PC (Windows, NTFS, SSD): one take_jobs over 100,000 valid
    names takes about 0.35 s. Each call lists and stats the whole folder."""
    inbox = root / "inbox"
    flags = os.O_WRONLY | os.O_CREAT | getattr(os, "O_BINARY", 0)
    for i in range(100_000):
        os.close(os.open(inbox / f"j{i}.1.job.json", flags))
    started = time.perf_counter()
    taken = spool.take_jobs()
    elapsed = time.perf_counter() - started
    assert len(taken) == JOBS_PER_TAKE
    assert all(job is None for job, _, _ in taken)
    assert read_meter["bytes"] == 0
    assert elapsed < 10.0, f"one take_jobs over 100,000 files took {elapsed:.1f} s"
    for _, _, where in taken:
        spool.discard(where)
    assert len(os.listdir(inbox)) == 100_000 - JOBS_PER_TAKE


# ------------------------------------------------------------------------ links and folders


def test_a_link_with_a_valid_name_is_never_followed_out_of_the_spool(
    spool: Spool, root: Path, tmp_path: Path
) -> None:
    outside = tmp_path / "station-data"
    outside.mkdir()
    precious = outside / "jobs.sqlite3"
    precious.write_bytes(b"do not touch")
    (outside / "j1.1.job.json").write_bytes(job_bytes())
    for folder, name in (
        ("inbox", "j1.1.job.json"),
        ("cancel", "j1.1.cancel"),
        ("rejects", "j1.1.reject.json"),
        ("acks", f"{EVENT_ID}.ack"),
    ):
        make_link_to_folder(root / folder / name, outside)
    assert spool.take_jobs() == []
    assert spool.take_cancels() == []
    assert spool.take_rejects() == []
    assert spool.take_acks() == []
    assert precious.read_bytes() == b"do not touch"
    assert (outside / "j1.1.job.json").exists()
    for folder in ("inbox", "cancel", "rejects", "acks"):
        assert os.listdir(root / folder) == [], f"the link in {folder} was not removed"


def test_a_symlink_to_a_file_outside_is_never_read(
    spool: Spool, root: Path, tmp_path: Path, read_meter: dict[str, int]
) -> None:
    secret = tmp_path / "secret.json"
    secret.write_bytes(job_bytes())
    try:
        os.symlink(secret, root / "inbox" / "j1.1.job.json")
        os.symlink(secret, root / "rejects" / "j1.1.reject.json")
    except OSError:
        pytest.skip("this system does not let the test make a symlink")
    assert spool.take_jobs() == []
    assert spool.take_rejects() == []
    assert read_meter["bytes"] == 0
    assert secret.read_bytes() == job_bytes()
    assert os.listdir(root / "inbox") == []


def test_a_hard_link_to_a_file_outside_is_removed_without_harming_the_target(
    spool: Spool, root: Path, tmp_path: Path
) -> None:
    outside = tmp_path / "outside.bin"
    outside.write_bytes(b"station data")
    try:
        os.link(outside, root / "inbox" / "j1.1.job.json")
    except OSError:
        pytest.skip("this file system has no hard links")
    taken = spool.take_jobs()
    assert len(taken) == 1
    assert taken[0][0] is None
    spool.discard(taken[0][2])
    assert outside.read_bytes() == b"station data"


def test_a_fifo_with_a_valid_name_never_blocks(spool: Spool, root: Path) -> None:
    if not hasattr(os, "mkfifo"):
        pytest.skip("FIFOs exist only on POSIX")
    os.mkfifo(root / "inbox" / "j1.1.job.json")
    os.mkfifo(root / "rejects" / "j1.1.reject.json")
    started = time.monotonic()
    assert spool.take_jobs() == []
    assert spool.take_rejects() == []
    assert time.monotonic() - started < 2.0
    assert os.listdir(root / "inbox") == []


def test_an_empty_folder_with_a_valid_name_is_removed(spool: Spool, root: Path) -> None:
    (root / "inbox" / "j1.1.job.json").mkdir()
    (root / "cancel" / "j1.1.cancel").mkdir()
    assert spool.take_jobs() == []
    assert spool.take_cancels() == []
    assert os.listdir(root / "inbox") == []
    assert os.listdir(root / "cancel") == []


def test_a_full_folder_with_a_valid_name_can_be_removed(spool: Spool, root: Path) -> None:
    """DEFECT S1: the sweep uses rmdir only, so a folder the fetcher filled stays for good
    and is logged on every call."""
    planted = root / "inbox" / "j1.1.job.json"
    planted.mkdir()
    (planted / "x").write_bytes(b"x")
    for _ in range(5):
        assert spool.take_jobs() == []
    assert not os.path.lexists(planted), "the station cannot get rid of a planted folder"


def test_discard_after_the_file_was_swapped_for_a_folder(spool: Spool, root: Path) -> None:
    """DEFECT S2: the station takes a job, the fetcher swaps the file for an empty folder,
    and discard raises (IsADirectoryError on Linux, PermissionError after a 1 s retry on
    Windows) instead of removing it."""
    path = plant(root / "inbox", "j1.1.job.json", b"junk")
    taken = spool.take_jobs()
    assert len(taken) == 1
    path.unlink()
    path.mkdir()
    spool.discard(taken[0][2])
    assert not os.path.lexists(path)


def test_remove_event_after_the_file_was_swapped_for_a_folder(spool: Spool, root: Path) -> None:
    """DEFECT S2 again, on the station's own outbox."""
    spool.write_event(SpoolEvent(EVENT_ID, "j1", 1, "received", "2026-11-16T15:04:05Z", detail=""))
    path = root / "outbox" / f"{EVENT_ID}.event.json"
    path.unlink()
    path.mkdir()
    spool.remove_event(EVENT_ID)
    assert not os.path.lexists(path)


def test_write_status_over_a_planted_full_folder(spool: Spool, root: Path) -> None:
    """DEFECT S2 again: a full folder named status.json makes every write_status raise."""
    planted = root / "state" / "status.json"
    planted.mkdir()
    (planted / "x").write_bytes(b"x")
    spool.write_status(SpoolStatus(station={"mode": "armed"}, have=(), written_at="t"))
    assert stat.S_ISREG(os.lstat(planted).st_mode)


# ----------------------------------------------------------------------------- other folders


def test_cancel_and_ack_files_are_names_only_and_never_read(
    spool: Spool, root: Path, read_meter: dict[str, int], tmp_path: Path
) -> None:
    make_sparse(root / "cancel" / "j1.1.cancel", 1 << 30)
    make_sparse(root / "acks" / f"{EVENT_ID}.ack", 1 << 30)
    assert [c[:2] for c in spool.take_cancels()] == [("j1", 1)]
    assert [a[0] for a in spool.take_acks()] == [EVENT_ID]
    assert read_meter["bytes"] == 0


@pytest.mark.parametrize(
    "content",
    [
        b'{"reason": "x", "reason": "y"}',
        b'{"reason": "' + b"x" * 5000 + b'"}',
        b'{"reason": "ok\\u0007"}',
        b'{"reason": ""}',
        b'{"reason": 5}',
        b'{"Reason": "x"}',
        b'{"reason": "x"} trailing',
        b"[" * 4000,
    ],
)
def test_a_bad_reject_still_answers_with_a_fixed_reason(
    spool: Spool, root: Path, content: bytes
) -> None:
    plant(root / "rejects", "j1.1.reject.json", content)
    taken = spool.take_rejects()
    assert len(taken) == 1
    job_id, attempt, reason, path = taken[0]
    assert (job_id, attempt) == ("j1", 1)
    assert reason.isprintable()
    assert 1 <= len(reason) <= 500
    assert "x" * 50 not in reason
    spool.discard(path)
    assert not os.path.lexists(path)


def test_a_sparse_reject_is_not_read_past_its_limit(
    spool: Spool, root: Path, read_meter: dict[str, int]
) -> None:
    make_sparse(root / "rejects" / "j1.1.reject.json", 1 << 30)
    taken = spool.take_rejects()
    assert len(taken) == 1
    assert read_meter["bytes"] <= 4_097


def test_a_windows_device_name_as_job_id_round_trips(spool: Spool) -> None:
    """NUL is a valid job id. On Windows a file named NUL.1.job.json may be the null
    device; the job must still arrive or write_job must not claim it was written."""
    job = SpoolJob("NUL", 1, "order", "", "", "gold", SHA, SVG.encode("ascii"))
    written = spool.write_job(job)
    taken = [j for j, _, _ in spool.take_jobs() if j is not None]
    assert written == (taken == [job])
