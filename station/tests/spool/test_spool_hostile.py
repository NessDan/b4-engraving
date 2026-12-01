"""Hostile names and contents. Whatever the fetcher writes is untrusted input."""

from __future__ import annotations

import importlib
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from laserstation.spool import Spool, SpoolEvent, SpoolJob, SpoolStatus

SVG = (
    b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 80 61">'
    b'<path d="M1 1 L9 1 L9 9 Z"/></svg>'
)
SHA = "0123456789abcdef" * 4
EVENT_ID = "5f0c7a3e9b1d4c2a8e6f0b1c2d3e4f50"
FOLDERS = ("inbox", "cancel", "rejects", "acks", "outbox", "state")


def make_job(job_id: object = "j1", attempt: object = 1, **changes: object) -> SpoolJob:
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


def make_event(**changes: object) -> SpoolEvent:
    fields: dict[str, object] = {
        "event_id": EVENT_ID,
        "job_id": "j1",
        "attempt": 1,
        "type": "done",
        "at": "2026-11-16T15:04:05Z",
        "detail": "",
    }
    fields.update(changes)
    return SpoolEvent(**fields)


def make_status(**changes: object) -> SpoolStatus:
    fields: dict[str, object] = {
        "station": {"mode": "armed", "queue_length": 1},
        "have": (("j1", 1, "queued"),),
        "written_at": "2026-11-16T15:04:05Z",
    }
    fields.update(changes)
    return SpoolStatus(**fields)


def job_dict(**changes: object) -> dict[str, object]:
    fields: dict[str, object] = {
        "job_id": "j1",
        "attempt": 1,
        "kind": "order",
        "label": "NESSDAN",
        "order_ref": "#1042",
        "material": "gold",
        "artwork_sha256": SHA,
        "artwork_svg": SVG.decode("ascii"),
    }
    fields.update(changes)
    return fields


@pytest.fixture
def root(tmp_path: Path) -> Path:
    return tmp_path / "spool"


@pytest.fixture
def spool(root: Path) -> Spool:
    s = Spool(root)
    s.ensure_layout()
    return s


def link_folder(target: Path, link: Path) -> None:
    """Make ``link`` a symlink to ``target``, or on Windows without the right a junction."""
    try:
        os.symlink(target, link, target_is_directory=True)
        return
    except (OSError, NotImplementedError):
        pass
    if sys.platform == "win32":
        importlib.import_module("_winapi").CreateJunction(str(target), str(link))
        return
    pytest.skip("this system does not let the test make a symlink")


def all_entries(root: Path) -> list[str]:
    return sorted(f"{folder}/{name}" for folder in FOLDERS for name in os.listdir(root / folder))


# ------------------------------------------------------------------ names on the write side

BAD_JOB_IDS = [
    "",
    "a" * 65,
    "../x",
    "..",
    ".",
    "a/b",
    "a\\b",
    "a.b",
    "a b",
    "j1\n",
    "j1\x00",
    "\uff4a1",  # fullwidth j
    "\u0661",  # Arabic-Indic digit one
    None,
    5,
]


@pytest.mark.parametrize("job_id", BAD_JOB_IDS)
def test_writers_refuse_bad_job_ids_and_write_nothing(
    spool: Spool, root: Path, job_id: object
) -> None:
    with pytest.raises(ValueError, match="job id"):
        spool.write_job(make_job(job_id))
    with pytest.raises(ValueError, match="job id"):
        spool.write_cancel(job_id, 1)
    with pytest.raises(ValueError, match="job id"):
        spool.write_reject(job_id, 1, "Bad.")
    assert all_entries(root) == []


@pytest.mark.parametrize("attempt", [0, -1, 10000, True, 1.0, "1", None])
def test_writers_refuse_bad_attempts(spool: Spool, root: Path, attempt: object) -> None:
    with pytest.raises(ValueError, match="attempt"):
        spool.write_job(make_job(attempt=attempt))
    with pytest.raises(ValueError, match="attempt"):
        spool.write_cancel("j1", attempt)
    with pytest.raises(ValueError, match="attempt"):
        spool.write_reject("j1", attempt, "Bad.")
    assert all_entries(root) == []


def test_the_extremes_of_the_name_rules_are_accepted(spool: Spool, root: Path) -> None:
    assert spool.write_job(make_job("A" * 64, 9999)) is True
    assert spool.write_job(make_job("-_09azAZ", 1)) is True
    assert sorted(item[0].job_id for item in spool.take_jobs()) == ["-_09azAZ", "A" * 64]


BAD_EVENT_IDS = [
    "",
    EVENT_ID.upper(),
    EVENT_ID[:-1],
    EVENT_ID + "0",
    "g" * 32,
    "../" + EVENT_ID[3:],
    None,
]


@pytest.mark.parametrize("event_id", BAD_EVENT_IDS)
def test_bad_event_ids_are_refused_everywhere(spool: Spool, root: Path, event_id: object) -> None:
    with pytest.raises(ValueError, match="event id"):
        spool.write_ack(event_id)
    with pytest.raises(ValueError, match="event id"):
        spool.write_event(make_event(event_id=event_id))
    with pytest.raises(ValueError, match="event id"):
        spool.remove_event(event_id)
    assert all_entries(root) == []


# --------------------------------------------------------------- fields on the write side


@pytest.mark.parametrize(
    ("changes", "word"),
    [
        ({"kind": "other"}, "kind"),
        ({"kind": None}, "kind"),
        ({"label": "A" * 81}, "label"),
        ({"label": "A\nB"}, "label"),
        ({"label": "\x1b[2J"}, "label"),
        ({"label": "\u202eevil"}, "label"),  # right-to-left override
        ({"label": "\ud800"}, "label"),
        ({"label": 5}, "label"),
        ({"order_ref": "#" * 41}, "order reference"),
        ({"order_ref": None}, "order reference"),
        ({"material": "Gold"}, "material"),
        ({"material": "gold!"}, "material"),
        ({"material": ""}, "material"),
        ({"material": "a" * 41}, "material"),
        ({"artwork_sha256": SHA.upper()}, "SHA-256"),
        ({"artwork_sha256": SHA[:-1]}, "SHA-256"),
        ({"artwork_sha256": "z" * 64}, "SHA-256"),
        ({"artwork_svg": "<svg/>"}, "artwork"),
        ({"artwork_svg": b"<svg>\xc3\xa9</svg>"}, "artwork"),
        ({"artwork_svg": b"a" * 1_000_001}, "artwork"),
    ],
)
def test_write_job_refuses_fields_outside_the_limits(
    spool: Spool, root: Path, changes: dict[str, object], word: str
) -> None:
    with pytest.raises(ValueError, match=word):
        spool.write_job(make_job(**changes))
    assert all_entries(root) == []


def test_write_job_accepts_fields_at_their_limits(spool: Spool) -> None:
    job = make_job(label="A" * 80, order_ref="#" * 40, material="a" * 40, kind="test")
    assert spool.write_job(job) is True
    assert spool.take_jobs()[0][0] == job


def test_a_job_whose_file_would_be_too_big_is_refused(spool: Spool, root: Path) -> None:
    # 1,000,000 quote characters are allowed artwork but double in size as JSON.
    with pytest.raises(ValueError, match="1,500,000"):
        spool.write_job(make_job(artwork_svg=b'"' * 1_000_000))
    assert all_entries(root) == []


@pytest.mark.parametrize(
    ("changes", "word"),
    [
        ({"type": "burned"}, "type"),
        ({"type": None}, "type"),
        ({"detail": "x" * 501}, "detail"),
        ({"detail": "\ud800"}, "detail"),
        ({"detail": None}, "detail"),
        ({"at": ""}, "time"),
        ({"at": "x" * 65}, "time"),
        ({"at": "2026-11-16\n"}, "time"),
        ({"job_id": "a/b"}, "job id"),
        ({"attempt": 0}, "attempt"),
    ],
)
def test_write_event_refuses_fields_outside_the_limits(
    spool: Spool, root: Path, changes: dict[str, object], word: str
) -> None:
    with pytest.raises(ValueError, match=word):
        spool.write_event(make_event(**changes))
    assert all_entries(root) == []


def test_event_detail_may_hold_any_text_up_to_500_characters(spool: Spool) -> None:
    detail = "Line one.\nLine two é \U0001f600" + "x" * 478
    assert len(detail) == 500
    event = make_event(detail=detail)
    spool.write_event(event)
    assert spool.read_events() == [event]


@pytest.mark.parametrize("reason", ["", "x" * 501, "a\nb", "\x07", None])
def test_write_reject_refuses_a_bad_reason(spool: Spool, root: Path, reason: object) -> None:
    with pytest.raises(ValueError, match="reason"):
        spool.write_reject("j1", 1, reason)
    assert all_entries(root) == []


@pytest.mark.parametrize(
    ("changes", "word"),
    [
        ({"station": ["not", "an", "object"]}, "station"),
        ({"station": {1: "int key"}}, "station"),
        ({"station": {"x": float("nan")}}, "station"),
        ({"station": {"x": object()}}, "station"),
        ({"have": (("j1", 1, "bogus"),)}, "state"),
        ({"have": (("a/b", 1, "queued"),)}, "job id"),
        ({"have": (("j1", 0, "queued"),)}, "attempt"),
        ({"have": (("j1", 1),)}, "have"),
        ({"written_at": ""}, "time"),
    ],
)
def test_write_status_refuses_a_bad_status(
    spool: Spool, root: Path, changes: dict[str, object], word: str
) -> None:
    with pytest.raises(ValueError, match=word):
        spool.write_status(make_status(**changes))
    assert all_entries(root) == []


# ------------------------------------------------------------------ discard stays in its lane


def test_discard_only_touches_the_four_intake_folders(spool: Spool, root: Path) -> None:
    spool.write_event(make_event())
    spool.write_status(make_status())
    outside = root.parent / "precious.txt"
    outside.write_bytes(b"keep")
    targets = [
        outside,
        root / "outbox" / f"{EVENT_ID}.event.json",
        root / "state" / "status.json",
        root / "inbox" / ".." / "state" / "status.json",
        root / "inbox",
        root,
    ]
    for target in targets:
        with pytest.raises(ValueError, match="discard"):
            spool.discard(target)
    assert outside.read_bytes() == b"keep"
    assert spool.read_status() == make_status()
    assert spool.read_events() == [make_event()]


# ------------------------------------------------------------------ names on the read side

JUNK_JOB_NAMES = [
    "j1.1.job.txt",
    "j1.1.json",
    "j1.1.job.json.bak",
    "j1.01.job.json",
    "j1.0.job.json",
    "j1.10000.job.json",
    "j1..job.json",
    "x" * 65 + ".1.job.json",
    "j 1.1.job.json",
    "jé.1.job.json",
    "j1.1.cancel",
    "README",
]


def test_take_jobs_removes_files_whose_names_do_not_parse(spool: Spool, root: Path) -> None:
    for name in JUNK_JOB_NAMES:
        (root / "inbox" / name).write_bytes(json.dumps(job_dict()).encode())
    (root / "outbox" / "junk").write_bytes(b"x")
    spool.write_job(make_job("good"))
    assert [item[0].job_id for item in spool.take_jobs()] == ["good"]
    assert os.listdir(root / "inbox") == ["good.1.job.json"]
    assert os.listdir(root / "outbox") == ["junk"]  # not the station's to tidy here


def test_take_jobs_ignores_and_keeps_a_fresh_dotfile(spool: Spool, root: Path) -> None:
    (root / "inbox" / ".j1.1.job.json").write_bytes(json.dumps(job_dict()).encode())
    assert spool.take_jobs() == []
    assert os.listdir(root / "inbox") == [".j1.1.job.json"]


def test_a_folder_with_a_job_name_is_not_a_job(spool: Spool, root: Path) -> None:
    (root / "inbox" / "j1.1.job.json").mkdir()
    assert spool.take_jobs() == []
    assert os.listdir(root / "inbox") == []


def test_a_symlink_with_a_job_name_is_never_followed(
    spool: Spool, root: Path, tmp_path: Path
) -> None:
    target = tmp_path / "elsewhere.json"
    target.write_bytes(json.dumps(job_dict()).encode())
    try:
        os.symlink(target, root / "inbox" / "j1.1.job.json")
    except (OSError, NotImplementedError):
        pytest.skip("this system does not let the test make a symlink")
    assert spool.take_jobs() == []
    assert os.listdir(root / "inbox") == []
    assert target.exists()


def test_an_intake_folder_swapped_for_a_symlink_is_neither_read_nor_swept(
    spool: Spool, root: Path, tmp_path: Path
) -> None:
    # If the fetcher could replace "inbox" with a link to the station's own data, the
    # junk sweep would delete the station's files. The station must refuse the folder.
    precious = tmp_path / "station-data"
    precious.mkdir()
    (precious / "jobs.sqlite3").write_bytes(b"keep")
    (precious / "j1.1.job.json").write_bytes(json.dumps(job_dict()).encode())
    (root / "inbox").rmdir()
    link_folder(precious, root / "inbox")
    assert spool.take_jobs() == []
    assert sorted(os.listdir(precious)) == ["j1.1.job.json", "jobs.sqlite3"]
    with pytest.raises(ValueError, match="discard"):
        spool.discard(root / "inbox" / "j1.1.job.json")
    assert sorted(os.listdir(precious)) == ["j1.1.job.json", "jobs.sqlite3"]


@pytest.mark.parametrize("limit", [-1, 1.5, True, None])
def test_read_events_refuses_a_bad_limit(spool: Spool, limit: object) -> None:
    with pytest.raises(ValueError, match="limit"):
        spool.read_events(limit)


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="FIFOs exist only on POSIX")
def test_a_fifo_with_a_job_name_does_not_hang_the_station(spool: Spool, root: Path) -> None:
    os.mkfifo(root / "inbox" / "j1.1.job.json")
    assert spool.take_jobs() == []
    assert os.listdir(root / "inbox") == []


def test_junk_in_the_other_intake_folders_is_removed(spool: Spool, root: Path) -> None:
    (root / "cancel" / "j1.1.cancel.txt").write_bytes(b"")
    (root / "cancel" / "j1.01.cancel").write_bytes(b"")
    (root / "rejects" / "j1.1.reject").write_bytes(b"{}")
    (root / "acks" / (EVENT_ID.upper() + ".ack")).write_bytes(b"")
    (root / "acks" / (EVENT_ID + ".ack.json")).write_bytes(b"")
    (root / "acks" / "d.ack").mkdir()
    assert spool.take_cancels() == []
    assert spool.take_rejects() == []
    assert spool.take_acks() == []
    assert all_entries(root) == []


def test_a_cancel_or_ack_means_its_name_whatever_it_holds(spool: Spool, root: Path) -> None:
    (root / "cancel" / "j1.2.cancel").write_bytes(b"\x00junk")
    (root / "acks" / f"{EVENT_ID}.ack").write_bytes(b"\xff" * 10)
    assert spool.take_cancels() == [("j1", 2, root / "cancel" / "j1.2.cancel")]
    assert spool.take_acks() == [(EVENT_ID, root / "acks" / f"{EVENT_ID}.ack")]


def test_a_flood_of_junk_is_cleared_a_bounded_amount_at_a_time(spool: Spool, root: Path) -> None:
    for n in range(1200):
        (root / "inbox" / f"junk{n}").write_bytes(b"")
    spool.write_job(make_job("good"))
    first = spool.take_jobs()
    assert len(os.listdir(root / "inbox")) > 1  # one call does a bounded amount of work
    found = [item[0].job_id for item in first if item[0] is not None]
    for _ in range(100):
        if os.listdir(root / "inbox") == ["good.1.job.json"]:
            break
        found += [item[0].job_id for item in spool.take_jobs() if item[0] is not None]
    assert os.listdir(root / "inbox") == ["good.1.job.json"]
    assert "good" in found


# --------------------------------------------------------------- contents on the read side


def _dumps(obj: object) -> bytes:
    return json.dumps(obj).encode("ascii")


DUPLICATE = (
    b'{"job_id": "j1", "job_id": "j1", "attempt": 1, "kind": "order", "label": "",'
    b' "order_ref": "", "material": "gold", "artwork_sha256": "' + SHA.encode() + b'",'
    b' "artwork_svg": "<svg/>"}'
)

BAD_JOB_FILES = {
    "too big": b" " * 1_500_001,
    "binary junk": bytes(range(256)) * 4,
    "raw utf-8": json.dumps(job_dict(label="Zoë"), ensure_ascii=False).encode("utf-8"),
    "byte-order mark": b"\xef\xbb\xbf" + _dumps(job_dict()),
    "not json": b'{"job_id": "j1", ',
    "empty": b"",
    "array": b"[]",
    "string": b'"j1"',
    "duplicate key": DUPLICATE,
    "nan": _dumps(job_dict()).replace(b'"attempt": 1', b'"attempt": NaN'),
    "missing key": _dumps({k: v for k, v in job_dict().items() if k != "material"}),
    "extra key": _dumps(job_dict(power_pct=100)),
    "attempt as text": _dumps(job_dict(attempt="1")),
    "attempt as float": _dumps(job_dict(attempt=1.0)),
    "attempt as bool": _dumps(job_dict(attempt=True)),
    "huge attempt": _dumps(job_dict()).replace(b'"attempt": 1', b'"attempt": ' + b"9" * 5000),
    "label as number": _dumps(job_dict(label=5)),
    "label as null": _dumps(job_dict(label=None)),
    "label with escape code": _dumps(job_dict(label="\x1b[2J")),
    "label with lone surrogate": _dumps(job_dict()).replace(b'"NESSDAN"', b'"\\ud800"'),
    "kind unknown": _dumps(job_dict(kind="burn")),
    "kind as list": _dumps(job_dict(kind=["order"])),
    "material uppercase": _dumps(job_dict(material="GOLD")),
    "sha uppercase": _dumps(job_dict(artwork_sha256=SHA.upper())),
    "artwork as list": _dumps(job_dict(artwork_svg=["<svg/>"])),
    "artwork not ascii": _dumps(job_dict(artwork_svg="<svg>é</svg>")),
    "artwork too long": _dumps(job_dict(artwork_svg="a" * 1_000_001)),
    "deep nesting": b'{"job_id": ' + b"[" * 100_000 + b"]" * 100_000 + b"}",
    "other job id": _dumps(job_dict(job_id="j2")),
    "other attempt": _dumps(job_dict(attempt=2)),
}


@pytest.mark.parametrize("case", sorted(BAD_JOB_FILES))
def test_a_bad_job_file_comes_back_as_a_problem_for_the_station(
    spool: Spool, root: Path, case: str
) -> None:
    path = root / "inbox" / "j1.1.job.json"
    path.write_bytes(BAD_JOB_FILES[case])
    taken = spool.take_jobs()
    assert len(taken) == 1
    job, problem, where = taken[0]
    assert job is None
    assert where == path
    assert problem
    assert len(problem) < 200
    assert path.exists()  # the station logs it, then discards it
    spool.discard(where)
    assert spool.take_jobs() == []


def test_a_problem_never_quotes_the_file(spool: Spool, root: Path) -> None:
    (root / "inbox" / "j1.1.job.json").write_bytes(
        _dumps(job_dict(label="SECRET-MARKER", **{"SECRET-KEY": 1}))
    )
    (root / "inbox" / "j2.1.job.json").write_bytes(b"SECRET-MARKER not json")
    problems = [problem for _job, problem, _path in spool.take_jobs()]
    assert len(problems) == 2
    for problem in problems:
        assert "SECRET" not in problem


def test_a_good_job_next_to_bad_ones_still_comes_through(spool: Spool, root: Path) -> None:
    (root / "inbox" / "j1.1.job.json").write_bytes(b"junk")
    spool.write_job(make_job("j2"))
    taken = {path.name: job for job, _problem, path in spool.take_jobs()}
    assert taken["j1.1.job.json"] is None
    assert taken["j2.1.job.json"] == make_job("j2")


BAD_REJECT_FILES = {
    "too big": b" " * 100_000,
    "not json": b"{",
    "extra key": _dumps({"reason": "Bad.", "power_pct": 100}),
    "reason too long": _dumps({"reason": "x" * 501}),
    "reason with escape code": _dumps({"reason": "\x1b[31mSECRET"}),
    "reason as number": _dumps({"reason": 5}),
    "binary": b"\x00\xff" * 10,
}


@pytest.mark.parametrize("case", sorted(BAD_REJECT_FILES))
def test_a_reject_with_an_unreadable_reason_is_still_a_reject(
    spool: Spool, root: Path, case: str
) -> None:
    path = root / "rejects" / "j1.4.reject.json"
    path.write_bytes(BAD_REJECT_FILES[case])
    [(job_id, attempt, reason, where)] = spool.take_rejects()
    assert (job_id, attempt, where) == ("j1", 4, path)
    assert reason
    assert len(reason) <= 500
    assert reason.isprintable()
    assert "SECRET" not in reason


# --------------------------------------------------------------- what the fetcher reads


def test_read_events_skips_bad_files_and_deletes_nothing(spool: Spool, root: Path) -> None:
    good = make_event()
    spool.write_event(good)
    other = "a" * 32
    outbox = root / "outbox"
    (outbox / "junk.event.json").write_bytes(b"{}")
    (outbox / (other + ".event.json")).write_bytes(b"not json")
    (outbox / ("b" * 32 + ".event.json")).write_bytes(
        _dumps(
            {
                "event_id": "c" * 32,
                "job_id": "j1",
                "attempt": 1,
                "type": "done",
                "at": "2026-11-16T15:04:05Z",
                "detail": "",
            }
        )
    )
    (outbox / ("d" * 32 + ".event.json")).write_bytes(
        _dumps(
            {
                "event_id": "d" * 32,
                "job_id": "j1",
                "attempt": 1,
                "type": "fire_laser",
                "at": "2026-11-16T15:04:05Z",
                "detail": "",
            }
        )
    )
    before = sorted(os.listdir(outbox))
    assert spool.read_events() == [good]
    assert sorted(os.listdir(outbox)) == before


BAD_STATUS_FILES = {
    "empty": b"",
    "not json": b"{",
    "too big": b" " * 300_000,
    "extra key": _dumps({"station": {}, "have": [], "written_at": "x", "extra": 1}),
    "station not an object": _dumps({"station": [], "have": [], "written_at": "x"}),
    "have entry as list": _dumps({"station": {}, "have": [["j1", 1, "queued"]], "written_at": "x"}),
    "unknown state": _dumps(
        {"station": {}, "have": [{"job_id": "j1", "attempt": 1, "state": "x"}], "written_at": "x"}
    ),
    "state as list": _dumps(
        {"station": {}, "have": [{"job_id": "j1", "attempt": 1, "state": []}], "written_at": "x"}
    ),
    "empty time": _dumps({"station": {}, "have": [], "written_at": ""}),
    "huge float": b'{"station": {"x": 1e999}, "have": [], "written_at": "x"}',
}


@pytest.mark.parametrize("case", sorted(BAD_STATUS_FILES))
def test_read_status_gives_none_for_a_bad_file(spool: Spool, root: Path, case: str) -> None:
    (root / "state" / "status.json").write_bytes(BAD_STATUS_FILES[case])
    assert spool.read_status() is None


# ------------------------------------------------------------------------- import boundary


def test_importing_the_spool_pulls_in_nothing_that_can_reach_the_laser() -> None:
    src = Path(__file__).resolve().parents[2] / "src"
    code = (
        "import sys, laserstation.spool\n"
        "bad = [m for m in sys.modules if m == 'usb' or m.startswith('usb.')"
        " or m.split('.')[:2] in (['laserstation', 'lmc'], ['laserstation', 'interlock'],"
        " ['laserstation', 'jobs'], ['laserstation', 'geometry'], ['laserstation', 'ui'],"
        " ['laserstation', 'net'])]\n"
        "print(','.join(sorted(bad)))\n"
    )
    env = dict(os.environ, PYTHONPATH=str(src))
    result = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, env=env, check=True
    )
    assert result.stdout.strip() == ""
