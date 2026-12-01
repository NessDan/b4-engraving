"""laserstation.commands: what laserctl asks the running station, and how the station answers.

Commands travel through the journal's command table (``JobStore.put_command`` and
``take_commands``). Answers are small files in ``run_dir/answers/``, because the journal has
no place for them.
"""

from __future__ import annotations

import json
import math
import sqlite3
from pathlib import Path

import pytest

from laserstation.commands import (
    COMMAND_NAMES,
    SIMULATED_ONLY,
    Arm,
    CancelAllWaiting,
    CancelJob,
    CommandAnswer,
    CommandError,
    ScreenTest,
    SimHold,
    SimPower,
    SimRender,
    SimTap,
    answer_path,
    decode_command,
    discard_answer,
    encode_command,
    is_simulated_only,
    prune_answers,
    read_answer,
    send_command,
    take_commands,
    wait_for_answer,
    write_answer,
)
from laserstation.errors import StationError
from laserstation.jobs.store import JobStore

EVERY_COMMAND = [
    CancelJob(job_id="j_3kQ9", attempt=2),
    CancelAllWaiting(),
    Arm(),
    SimPower(on=True),
    SimPower(on=False),
    SimTap(),
    SimHold(seconds=2.5),
    SimRender(file_name="render.png"),
    ScreenTest(seconds=600),
]


# ----------------------------------------------------------------------------- names


def test_the_command_names_are_the_ones_laserctl_and_the_station_share() -> None:
    assert COMMAND_NAMES == (
        "cancel",
        "cancel_all_waiting",
        "arm",
        "sim_power",
        "sim_tap",
        "sim_hold",
        "sim_render",
        "screen_test",
    )
    assert {"sim_power", "sim_tap", "sim_hold", "sim_render"} == SIMULATED_ONLY


@pytest.mark.parametrize("command", EVERY_COMMAND, ids=repr)
def test_only_the_simulator_commands_are_simulated_only(command: object) -> None:
    name, _ = encode_command(command)  # type: ignore[arg-type]
    assert is_simulated_only(command) == name.startswith("sim_")  # type: ignore[arg-type]


def test_a_command_error_is_a_station_error() -> None:
    assert issubclass(CommandError, StationError)


# ----------------------------------------------------------------- encode and decode


@pytest.mark.parametrize("command", EVERY_COMMAND, ids=repr)
def test_every_command_survives_encode_and_decode(command: object) -> None:
    name, args = encode_command(command)  # type: ignore[arg-type]

    assert decode_command(name, json.loads(json.dumps(args))) == command


def test_the_payloads_are_plain_data() -> None:
    assert encode_command(CancelJob("j_1", 3)) == ("cancel", {"job_id": "j_1", "attempt": 3})
    assert encode_command(CancelAllWaiting()) == ("cancel_all_waiting", {})
    assert encode_command(Arm()) == ("arm", {})
    assert encode_command(SimPower(on=False)) == ("sim_power", {"on": False})
    assert encode_command(SimTap()) == ("sim_tap", {})
    assert encode_command(SimHold(seconds=2)) == ("sim_hold", {"seconds": 2.0})
    assert encode_command(SimRender("a.png")) == ("sim_render", {"file_name": "a.png"})
    assert encode_command(ScreenTest(600)) == ("screen_test", {"seconds": 600})


def test_a_whole_number_of_seconds_is_read_as_a_decimal() -> None:
    hold = decode_command("sim_hold", {"seconds": 3})

    assert hold == SimHold(seconds=3.0)
    assert type(hold.seconds) is float  # type: ignore[union-attr]


@pytest.mark.parametrize(
    ("name", "args"),
    [
        ("fire", {}),
        ("", {}),
        ("arm", {"origin": "local"}),
        ("cancel", {"job_id": "j_1"}),
        ("cancel", {"job_id": "j_1", "attempt": 1, "force": True}),
        ("cancel", {"job_id": "j_1", "attempt": "1"}),
        ("cancel", {"job_id": "j_1", "attempt": True}),
        ("cancel", {"job_id": "j_1", "attempt": 0}),
        ("cancel", {"job_id": "j_1", "attempt": 10000}),
        ("cancel", {"job_id": "../j_1", "attempt": 1}),
        ("cancel", {"job_id": "x" * 65, "attempt": 1}),
        ("sim_power", {"on": 1}),
        ("sim_power", {"on": "on"}),
        ("sim_hold", {"seconds": 0}),
        ("sim_hold", {"seconds": -1.0}),
        ("sim_hold", {"seconds": 30.5}),
        ("sim_hold", {"seconds": math.inf}),
        ("sim_hold", {"seconds": True}),
        ("sim_hold", {"seconds": "2"}),
        ("sim_render", {"file_name": "../status.json"}),
        ("sim_render", {"file_name": "pictures/render.png"}),
        ("sim_render", {"file_name": "pictures\\render.png"}),
        ("sim_render", {"file_name": ".hidden.png"}),
        ("sim_render", {"file_name": "render.txt"}),
        ("sim_render", {"file_name": "status.json"}),
        ("sim_render", {"file_name": "r" * 61 + ".png"}),
        ("sim_render", {"file_name": 5}),
        ("screen_test", {}),
        ("screen_test", {"seconds": 0}),
        ("screen_test", {"seconds": 3601}),
        ("screen_test", {"seconds": 1.5}),
        ("screen_test", {"seconds": True}),
        ("screen_test", {"seconds": "60"}),
    ],
)
def test_a_command_that_is_not_exactly_right_is_refused(name: str, args: dict) -> None:
    with pytest.raises(CommandError) as info:
        decode_command(name, args)

    message = str(info.value)
    assert message.endswith(".")
    assert "\n" not in message


def test_args_that_are_not_a_mapping_are_refused() -> None:
    with pytest.raises(CommandError):
        decode_command("arm", ["origin"])  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "make",
    [
        lambda: CancelJob(job_id="j 1", attempt=1),
        lambda: SimHold(seconds=-2.0),
        lambda: SimRender(file_name="/tmp/x.png"),
        lambda: SimPower(on="yes"),  # type: ignore[arg-type]
    ],
)
def test_laserctl_cannot_make_a_bad_command_either(make: object) -> None:
    with pytest.raises(CommandError):
        make()  # type: ignore[operator]


# ------------------------------------------------------------------- through the journal


def test_commands_go_through_the_journal_and_come_back_the_same(tmp_path: Path) -> None:
    store = JobStore(tmp_path / "station.db")
    try:
        ids = [send_command(store, command) for command in EVERY_COMMAND]
        taken = store.take_commands()
    finally:
        store.close()

    assert [command_id for command_id, _, _ in taken] == ids
    assert [decode_command(name, args) for _, name, args in taken] == EVERY_COMMAND


def test_the_station_takes_commands_a_few_at_a_time_oldest_first(tmp_path: Path) -> None:
    store = JobStore(tmp_path / "station.db")
    try:
        ids = [send_command(store, command) for command in EVERY_COMMAND]
        first = take_commands(store, limit=3)
        rest = take_commands(store, limit=100)
        after = take_commands(store, limit=100)
    finally:
        store.close()

    assert [row.command_id for row in first] == ids[:3]
    assert [row.command_id for row in rest] == ids[3:]
    assert after == []
    rows = first + rest
    assert [decode_command(row.name, row.args) for row in rows] == EVERY_COMMAND  # type: ignore[arg-type]


def insert_row(path: Path, name: object, args: object) -> None:
    """A command row written by hand, not by laserctl."""
    connection = sqlite3.connect(path)
    with connection:
        connection.execute(
            "INSERT INTO commands (at, name, args) VALUES (?, ?, ?)",
            ("2026-11-16T00:00:00Z", name, args),
        )
    connection.close()


@pytest.mark.parametrize(
    "args",
    ["this is not json", "{", "[" * 100_000 + "]" * 100_000, b"\xff\xfe", 7, "{}" + " " * 5000],
    ids=["text", "cut", "deep", "bytes", "number", "long"],
)
def test_a_row_whose_payload_cannot_be_read_is_refused_and_loses_nothing(
    tmp_path: Path, args: object
) -> None:
    path = tmp_path / "station.db"
    store = JobStore(path)
    try:
        insert_row(path, "arm", args)
        good = send_command(store, Arm())
        rows = take_commands(store, limit=10)
        left = take_commands(store, limit=10)
    finally:
        store.close()

    assert [row.name for row in rows] == ["arm", "arm"]
    assert (rows[1].command_id, rows[1].args) == (good, {})
    assert left == []
    with pytest.raises(CommandError):
        decode_command(rows[0].name, rows[0].args)  # type: ignore[arg-type]


# ------------------------------------------------------------------------- answers


def test_an_answer_is_written_where_laserctl_reads_it(tmp_path: Path) -> None:
    answer = CommandAnswer(
        command_id=7,
        name="sim_render",
        ok=True,
        message="The picture is in the run folder.",
        path=str(tmp_path / "render.png"),
    )

    written = write_answer(tmp_path, answer)

    assert written == answer_path(tmp_path, 7)
    assert written.parent == tmp_path / "answers"
    assert read_answer(tmp_path, 7) == answer
    assert [p.name for p in written.parent.iterdir()] == ["7.json"]


def test_an_answer_that_is_not_there_yet_reads_as_none(tmp_path: Path) -> None:
    assert read_answer(tmp_path, 3) is None


def test_a_refusal_carries_its_sentence_and_no_path(tmp_path: Path) -> None:
    answer = CommandAnswer(
        command_id=4,
        name="arm",
        ok=False,
        message="No job is waiting, so there is nothing to arm.",
    )
    write_answer(tmp_path, answer)

    read = read_answer(tmp_path, 4)

    assert read is not None
    assert read.ok is False
    assert read.path is None
    assert read.message == "No job is waiting, so there is nothing to arm."


@pytest.mark.parametrize(
    "fields",
    [
        {"command_id": 0},
        {"command_id": True},
        {"name": ""},
        {"ok": 1},
        {"message": ""},
        {"message": "Two lines.\nOf text."},
        {"message": "x" * 501},
        {"path": 5},
    ],
)
def test_an_answer_that_is_not_plain_is_refused(fields: dict) -> None:
    good = {"command_id": 1, "name": "arm", "ok": True, "message": "Armed.", "path": None}

    with pytest.raises(CommandError):
        CommandAnswer(**{**good, **fields})


@pytest.mark.parametrize(
    "content",
    [
        b"not json",
        b"[]",
        b'{"format": "laserstation-answer-1", "command_id": 5, "name": "arm", "ok": true}',
        b'{"format": "other", "command_id": 5, "name": "arm", "ok": true, '
        b'"message": "Armed.", "path": null}',
        b'{"format": "laserstation-answer-1", "command_id": 6, "name": "arm", "ok": true, '
        b'"message": "Armed.", "path": null}',
        b'{"format": "laserstation-answer-1", "command_id": 5, "name": "arm", "ok": true, '
        b'"message": "Armed.", "path": null, "extra": 1}',
        b'{"format": "laserstation-answer-1", "command_id": 5, "command_id": 5, "name": "arm", '
        b'"ok": true, "message": "Armed.", "path": null}',
    ],
)
def test_a_damaged_answer_file_is_refused(tmp_path: Path, content: bytes) -> None:
    path = answer_path(tmp_path, 5)
    path.parent.mkdir()
    path.write_bytes(content)

    with pytest.raises(CommandError):
        read_answer(tmp_path, 5)


def test_laserctl_waits_for_the_answer(tmp_path: Path) -> None:
    now = [100.0]
    answer = CommandAnswer(command_id=9, name="sim_tap", ok=True, message="Tapped.")

    def sleep(seconds: float) -> None:
        now[0] += seconds
        if now[0] >= 101.0 and read_answer(tmp_path, 9) is None:
            write_answer(tmp_path, answer)

    got = wait_for_answer(tmp_path, 9, timeout_s=5.0, clock=lambda: now[0], sleep=sleep)

    assert got == answer
    assert 101.0 <= now[0] < 102.0


def test_laserctl_gives_up_waiting_after_its_time_limit(tmp_path: Path) -> None:
    now = [0.0]

    def sleep(seconds: float) -> None:
        now[0] += seconds

    got = wait_for_answer(tmp_path, 9, timeout_s=2.0, clock=lambda: now[0], sleep=sleep)

    assert got is None
    assert 2.0 <= now[0] < 2.5


def test_an_answer_read_can_be_discarded(tmp_path: Path) -> None:
    write_answer(tmp_path, CommandAnswer(command_id=2, name="arm", ok=True, message="Armed."))

    discard_answer(tmp_path, 2)
    discard_answer(tmp_path, 2)

    assert read_answer(tmp_path, 2) is None


def test_old_answers_are_pruned_newest_kept(tmp_path: Path) -> None:
    for command_id in (1, 2, 10, 11, 3):
        write_answer(
            tmp_path, CommandAnswer(command_id=command_id, name="arm", ok=True, message="Armed.")
        )
    (tmp_path / "answers" / "notes.txt").write_text("left alone", encoding="ascii")

    removed = prune_answers(tmp_path, keep=2)

    assert removed == 3
    assert sorted(p.name for p in (tmp_path / "answers").iterdir()) == [
        "10.json",
        "11.json",
        "notes.txt",
    ]


def test_pruning_a_run_folder_without_answers_does_nothing(tmp_path: Path) -> None:
    assert prune_answers(tmp_path, keep=5) == 0
