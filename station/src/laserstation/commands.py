"""The local commands ``laserctl`` sends to the running station, and the station's answers.

Both sides use this module, so the names and payloads cannot drift apart.

**Commands** travel through the journal's command table: ``laserctl`` calls
``send_command(store, command)``, which is ``store.put_command(name, **payload)``; the station
calls ``store.take_commands()`` and ``decode_command(name, args)`` on each row. A command is
plain data, checked when it is made, so neither side can make or accept a bad one:

=====================  ==============================  ===================================
name                   payload                         what the station does
=====================  ==============================  ===================================
``cancel``             ``job_id``, ``attempt``         cancel that job if it has not started
``cancel_all_waiting`` (none)                          cancel every job that has not started
``arm``                (none)                          offer the waiting job to the pedal gate
``sim_power``          ``on`` (true or false)          switch the simulated laser on or off
``sim_tap``            (none)                          tap the simulated pedal
``sim_hold``           ``seconds`` (above 0, to 30)    press the simulated pedal, then release
``sim_render``         ``file_name`` (``x.png``)       draw what the simulated laser marked
                                                       into ``run_dir/file_name``
``screen_test``        ``seconds`` (1 to 3600)         show the screen's test pattern for
                                                       that long; nothing else changes
=====================  ==============================  ===================================

The four ``sim_`` commands are for simulated mode only (``is_simulated_only``); in hardware
mode the station answers them with ``NOT_SIMULATED``. ``arm`` only offers the job: the pedal
still does everything else, and the gate decides whether it arms. ``screen_test`` only
changes what the screen shows, and a state that matters for safety (armed, red dot, holding,
the hold done and the foot to lift, engraving, a problem) takes the screen back from it at
once, as from any page.

The station takes the rows with ``take_commands(store, limit=...)`` below rather than
``store.take_commands()``: a few at a time, so a flood of rows never holds up a pass of the
supervisor, and each row decoded on its own, so one row that is not JSON is answered "not
done" instead of losing the others.

**Answers.** The journal has no place for answers, so the station writes each as a small JSON
file, ``run_dir/answers/<command id>.json``, with ``write_answer``. ``laserctl`` waits for it
with ``wait_for_answer``, then removes it with ``discard_answer``; the station keeps the folder
small with ``prune_answers``. An answer says whether the command was carried out, in one plain
sentence, and for ``sim_render`` the path of the picture. ``laserctl`` runs as the station's
user (``deploy/laserctl``), so it can read ``run_dir``.
"""

from __future__ import annotations

import contextlib
import json
import math
import os
import re
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, fields
from pathlib import Path
from typing import TYPE_CHECKING, ClassVar

from laserstation._files import write_atomic
from laserstation.errors import StationError

if TYPE_CHECKING:
    from laserstation.jobs.store import JobStore

COMMAND_NAMES = (
    "cancel",
    "cancel_all_waiting",
    "arm",
    "sim_power",
    "sim_tap",
    "sim_hold",
    "sim_render",
    "screen_test",
)
SIMULATED_ONLY = frozenset({"sim_power", "sim_tap", "sim_hold", "sim_render"})
NOT_SIMULATED = "That command works only while the station runs in simulated mode."

MAX_HOLD_S = 30.0
MAX_SCREEN_TEST_S = 3600
MAX_PAYLOAD_CHARS = 4096
"""A command's stored payload longer than this is not read: no command needs more."""
ANSWERS_DIR = "answers"
ANSWER_FORMAT = "laserstation-answer-1"
MAX_ANSWER_BYTES = 65_536
MAX_MESSAGE_CHARS = 500
MAX_PATH_CHARS = 4096
WAIT_STEP_S = 0.1

_JOB_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")
_PICTURE_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,59}\.png")
_PLAIN = re.compile(r"[^\x00-\x1f\x7f]+")
_ANSWER_NAME = re.compile(r"[0-9]{1,18}\.json")
_ANSWER_KEYS = ("format", "command_id", "name", "ok", "message", "path")


class CommandError(StationError):
    """A command or an answer that is not exactly what this module defines."""


def _is_whole(value: object) -> bool:
    return type(value) is int


# --------------------------------------------------------------------------- commands


@dataclass(frozen=True)
class CancelJob:
    """Cancel one job that has not started."""

    name: ClassVar[str] = "cancel"
    job_id: str
    attempt: int

    def __post_init__(self) -> None:
        if type(self.job_id) is not str or _JOB_ID.fullmatch(self.job_id) is None:
            raise CommandError("A job id is 1 to 64 letters, digits, '_' or '-'.")
        if not (_is_whole(self.attempt) and 1 <= self.attempt <= 9999):
            raise CommandError("An attempt is a whole number from 1 to 9999.")


@dataclass(frozen=True)
class CancelAllWaiting:
    """Cancel every job that has not started."""

    name: ClassVar[str] = "cancel_all_waiting"


@dataclass(frozen=True)
class Arm:
    """Offer the waiting job to the pedal gate without a power cycle (station.md)."""

    name: ClassVar[str] = "arm"


@dataclass(frozen=True)
class SimPower:
    """Switch the simulated laser on or off."""

    name: ClassVar[str] = "sim_power"
    on: bool

    def __post_init__(self) -> None:
        if type(self.on) is not bool:
            raise CommandError("The simulated laser can only be switched on (true) or off (false).")


@dataclass(frozen=True)
class SimTap:
    """Tap the simulated pedal."""

    name: ClassVar[str] = "sim_tap"


@dataclass(frozen=True)
class SimHold:
    """Press the simulated pedal for ``seconds``, then release it. Since the owner's decision
    of 2026-11-16 the release after a completed hold is what engraves: with the default
    settings 2.5 s engraves and 8 s (past the release window) does not."""

    name: ClassVar[str] = "sim_hold"
    seconds: float

    def __post_init__(self) -> None:
        value = self.seconds
        if type(value) not in (int, float) or not (
            math.isfinite(value) and 0 < value <= MAX_HOLD_S
        ):
            raise CommandError(
                f"A hold of the simulated pedal lasts more than 0 and at most {MAX_HOLD_S:g} s."
            )
        object.__setattr__(self, "seconds", float(value))


@dataclass(frozen=True)
class SimRender:
    """Draw what the simulated laser has marked, into ``run_dir/file_name``."""

    name: ClassVar[str] = "sim_render"
    file_name: str

    def __post_init__(self) -> None:
        name = self.file_name
        if type(name) is not str or _PICTURE_NAME.fullmatch(name) is None or ".." in name:
            raise CommandError(
                "The picture's name must be a plain file name ending in .png, such as render.png."
            )


@dataclass(frozen=True)
class ScreenTest:
    """Show the screen's test pattern for ``seconds`` (a whole number, 1 to 3600)."""

    name: ClassVar[str] = "screen_test"
    seconds: int

    def __post_init__(self) -> None:
        if not (_is_whole(self.seconds) and 1 <= self.seconds <= MAX_SCREEN_TEST_S):
            raise CommandError(
                "The test pattern is shown for a whole number of seconds, "
                f"1 to {MAX_SCREEN_TEST_S}."
            )


Command = CancelJob | CancelAllWaiting | Arm | SimPower | SimTap | SimHold | SimRender | ScreenTest

_BY_NAME: Mapping[str, type[Command]] = {
    kind.name: kind
    for kind in (
        CancelJob,
        CancelAllWaiting,
        Arm,
        SimPower,
        SimTap,
        SimHold,
        SimRender,
        ScreenTest,
    )
}


def encode_command(command: Command) -> tuple[str, dict[str, object]]:
    """The command as the journal stores it: its name and its payload as plain data."""
    if type(command) not in _BY_NAME.values():
        raise CommandError("That is not a command the station knows.")
    return command.name, {field.name: getattr(command, field.name) for field in fields(command)}


def decode_command(name: object, args: object) -> Command:
    """The command a journal row holds. ``CommandError`` unless the name is known and the
    payload has exactly its keys, each of the right type and in range. Either may be
    anything a hand-written row holds."""
    kind = _BY_NAME.get(name) if type(name) is str else None
    if kind is None:
        raise CommandError("The station got a command it does not know.")
    if not isinstance(args, Mapping):
        raise CommandError(f"The {name} command came without its settings.")
    expected = {field.name for field in fields(kind)}
    if set(args) != expected:
        raise CommandError(f"The {name} command came with the wrong settings.")
    return kind(**args)


def send_command(store: JobStore, command: Command) -> int:
    """Queue a command for the station in the journal; return its id, to wait for the answer."""
    name, payload = encode_command(command)
    return store.put_command(name, **payload)


def is_simulated_only(command: Command) -> bool:
    return command.name in SIMULATED_ONLY


@dataclass(frozen=True)
class CommandRow:
    """One row of the journal's command table, as the station takes it."""

    command_id: int
    name: object
    """What the row's name column holds; ``decode_command`` checks it."""
    args: object
    """The payload decoded from JSON, or None when it could not be read."""
    at: str = ""
    """When ``put_command`` recorded the row (ISO 8601 UTC), for checking its age."""


def take_commands(store: JobStore, *, limit: int) -> list[CommandRow]:
    """Remove and return up to ``limit`` waiting commands, oldest first, each payload decoded
    on its own. ``StoreError`` if the journal cannot be used; nothing is removed then."""
    return [
        CommandRow(command_id, name, args, at=at)
        for command_id, at, name, args in store.take_command_rows(limit=max(1, limit))
    ]


# ---------------------------------------------------------------------------- answers


@dataclass(frozen=True)
class CommandAnswer:
    """The station's answer to one command."""

    command_id: int
    name: str
    """The command's name, as it came from the journal."""
    ok: bool
    """True if the command was carried out."""
    message: str
    """One plain sentence for the person at laserctl."""
    path: str | None = None
    """For ``sim_render``: where the picture is."""

    def __post_init__(self) -> None:
        if not (_is_whole(self.command_id) and self.command_id >= 1):
            raise CommandError("An answer must name the command it answers.")
        if type(self.name) is not str or not 1 <= len(self.name) <= 64:
            raise CommandError("An answer must name the kind of command it answers.")
        if type(self.ok) is not bool:
            raise CommandError("An answer must say whether the command was carried out.")
        message = self.message
        if (
            type(message) is not str
            or not 1 <= len(message) <= MAX_MESSAGE_CHARS
            or _PLAIN.fullmatch(message) is None
        ):
            raise CommandError(
                f"An answer's message is one line of 1 to {MAX_MESSAGE_CHARS} characters."
            )
        path = self.path
        if path is not None and (
            type(path) is not str
            or not 1 <= len(path) <= MAX_PATH_CHARS
            or _PLAIN.fullmatch(path) is None
        ):
            raise CommandError("An answer's path must be one line of text.")


def answer_path(run_dir: str | os.PathLike[str], command_id: int) -> Path:
    """Where the answer to a command is: ``run_dir/answers/<command id>.json``."""
    if not (_is_whole(command_id) and command_id >= 1):
        raise CommandError("A command id is a whole number of 1 or more.")
    return Path(run_dir) / ANSWERS_DIR / f"{command_id}.json"


def write_answer(run_dir: str | os.PathLike[str], answer: CommandAnswer) -> Path:
    """Write an answer whole or not at all: a hidden temporary file, then a rename."""
    final = answer_path(run_dir, answer.command_id)
    final.parent.mkdir(exist_ok=True)
    document = {
        "format": ANSWER_FORMAT,
        "command_id": answer.command_id,
        "name": answer.name,
        "ok": answer.ok,
        "message": answer.message,
        "path": answer.path,
    }
    write_atomic(final, json.dumps(document, ensure_ascii=True).encode("ascii"))
    return final


def read_answer(run_dir: str | os.PathLike[str], command_id: int) -> CommandAnswer | None:
    """The station's answer to a command, or None if it has not answered yet.
    ``CommandError`` if the answer file is not exactly what ``write_answer`` writes."""
    path = answer_path(run_dir, command_id)
    try:
        with open(path, "rb") as handle:
            data = handle.read(MAX_ANSWER_BYTES + 1)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise CommandError(f"The answer to command {command_id} cannot be read.") from exc
    damaged = CommandError(f"The answer to command {command_id} is damaged.")
    if len(data) > MAX_ANSWER_BYTES:
        raise damaged
    try:
        document = json.loads(data.decode("ascii"), object_pairs_hook=_unique_keys)
    except (ValueError, CommandError) as exc:
        raise damaged from exc
    if (
        type(document) is not dict
        or tuple(sorted(document)) != tuple(sorted(_ANSWER_KEYS))
        or document["format"] != ANSWER_FORMAT
        or document["command_id"] != command_id
    ):
        raise damaged
    try:
        return CommandAnswer(
            command_id=document["command_id"],
            name=document["name"],
            ok=document["ok"],
            message=document["message"],
            path=document["path"],
        )
    except CommandError as exc:
        raise damaged from exc


def wait_for_answer(
    run_dir: str | os.PathLike[str],
    command_id: int,
    *,
    timeout_s: float,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> CommandAnswer | None:
    """Wait up to ``timeout_s`` for the station to answer; None if it has not."""
    deadline = clock() + timeout_s
    while True:
        answer = read_answer(run_dir, command_id)
        if answer is not None:
            return answer
        remaining = deadline - clock()
        if remaining <= 0:
            return None
        sleep(min(WAIT_STEP_S, remaining))


def discard_answer(run_dir: str | os.PathLike[str], command_id: int) -> None:
    """Remove an answer once it has been read. Nothing happens if it is not there."""
    with contextlib.suppress(FileNotFoundError):
        answer_path(run_dir, command_id).unlink()


def prune_answers(run_dir: str | os.PathLike[str], *, keep: int = 100) -> int:
    """Remove all but the ``keep`` newest answers (by command id). Returns how many went.
    Files that are not answers are left alone."""
    folder = Path(run_dir) / ANSWERS_DIR
    try:
        names = [entry.name for entry in os.scandir(folder) if entry.is_file()]
    except FileNotFoundError:
        return 0
    answers = sorted(
        (name for name in names if _ANSWER_NAME.fullmatch(name)),
        key=lambda name: int(name.removesuffix(".json")),
    )
    old = answers[: max(0, len(answers) - keep)]
    for name in old:
        with contextlib.suppress(FileNotFoundError):
            (folder / name).unlink()
    return len(old)


def _unique_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    document: dict[str, object] = {}
    for key, value in pairs:
        if key in document:
            raise CommandError(f"The key {key!r} appears twice.")
        document[key] = value
    return document
