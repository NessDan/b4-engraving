"""The station's journal: jobs, their artwork, the outbox of events for the backend, an audit
log and a small table of commands from ``laserctl``.

The contract is ``docs/superpowers/specs/contracts/jobs.md``, section ``store.py``. What this
module promises, in short:

Durability
    One SQLite file in WAL mode with ``synchronous=FULL``: a transaction is on disk when its
    ``COMMIT`` returns, so every method that writes has finished writing before it returns.
    That is what makes the move to MARKING "the durable record that the blank may now be
    marked": a crash at any later moment leaves that record. A crash in the middle of a
    write leaves all of it or none of it.

Threads and processes
    One connection per thread (``threading.local``), opened on first use. Every write runs
    in its own ``BEGIN IMMEDIATE`` transaction, so a check and the write that depends on it
    cannot be split by another thread or by the ``laserctl`` process. ``":memory:"``
    (tests) uses one connection that the threads of that store share under a lock, since
    each connection to ``":memory:"`` would otherwise be a separate database.

Waiting for another writer (changed 2026-11-18)
    SQLite lets one writer in at a time. A write asks for the lock again every millisecond
    (``WRITE_POLL_S``) until ``write_wait_s`` has passed (``WRITE_WAIT_S``, 30 s, unless the
    store is made with another), and then raises ``StoreError`` (``BUSY``). Why: on the Pi's
    SD card one synced commit can take seconds, and SQLite's own wait (a 5 s busy timeout
    until then) asks ever more rarely, at last every 100 ms and in no order, so a writer
    that wrote back to back kept another one out for over 5 s: "database is locked" in the
    Pi's overnight suite of 2026-11-18. And a store that has met another writer in the last
    10 s pauses 3 ms after each of its writes before the next (``MET_WRITER_S``,
    ``WRITE_YIELD_S``), so that the other, asking every millisecond, gets in: a store
    writing back to back would otherwise take the lock again before anyone else could ask.
    A store alone never pauses. All the waiting is for ``BEGIN IMMEDIATE``, before
    anything is read or written, so a write that gives up has changed nothing and a write
    that waited is written once. Inside ``writes_wait_at_most(seconds)`` this thread's
    writes stop waiting once ``seconds`` have passed since the block began, and each then
    tries once, at once: the station wraps every pass of its supervisor in it, so that a
    pass waits on the journal at most that long, well inside the 5 s its watchdog allows.
    Reads keep SQLite's 5 s busy timeout (``BUSY_TIMEOUT_MS``): in WAL mode a read does not
    wait for a writer.

Order and time
    "Oldest first" always means arrival order: an integer given to each job inside the
    transaction that inserts it, and the row order of events, audit records and commands.
    It is never a clock value, because the Pi has no clock battery. Timestamps (ISO 8601,
    UTC, whole seconds) come from an injectable clock and are only for people to read; the
    one place they are compared is the pruning of acknowledged events, where a wrong clock
    can only prune early or late what the backend already has.

Events
    Events exist only for the backend. A local job never gets one. An event stays in the
    outbox until ``ack_event``. Details are cut to the 500 characters the device API allows,
    so one long message can never jam the outbox.

Beyond the contract (the safer choice where it is silent; not yet in the contract):
    - A pair answered with an orphan event is "known": ``add_job`` and ``add_rejected``
      refuse it, and ``repeat_final_event`` answers it again. Orphan events are therefore
      never pruned. The station told the backend that pair will never be engraved here.
    - ``add_orphan_event`` refuses a pair the station has a job for, and accepts only
      ``cancelled``, ``rejected`` and ``failed``: types that say the job was not engraved.
    - ``repeat_final_event`` writes nothing new while the same answer is still unacknowledged.
    - ``mark_started`` a second time for the same job does nothing.
    - ``recover_after_restart`` discards commands left from before the restart, so a
      ``laserctl arm`` typed while the station was down does not arm it later.
    - A test spec is accepted only on a local job of kind ``test``.

Schema versions
    The ``meta`` table holds ``schema_version``. ``migrate`` runs the steps in
    ``MIGRATIONS`` that a file lacks, all in one transaction, and refuses a file written by
    newer code, a file that is not a database, and a database of something else.

A damaged or missing journal is never started empty
    A journal that forgets a job lets the backend send it again (device API, backend
    rule 3), so anything that is not a whole journal raises ``StoreError`` and waits for a
    person: a file shorter than one SQLite page (an emptied file), a journal that is gone
    while its write-ahead log is still there, a file whose ``PRAGMA quick_check`` is not
    ``ok`` (checked every time the store opens), a job whose state, source or kind the
    station does not know (checked on every read; recovery refuses rather than skip it),
    and artwork whose bytes no longer match their SHA-256 (checked by ``get_artwork``:
    no page check notices one changed byte, and one changed coordinate would change the
    engraving). A new journal is made under a temporary name, whole and in WAL mode, and
    given its name in one step that never replaces a file, so no one ever opens it empty;
    its making is logged.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import math
import os
import re
import secrets
import sqlite3
import threading
import time
import weakref
from collections.abc import Callable, Iterable, Iterator, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

from laserstation.errors import StoreError
from laserstation.model import Job, JobState

_LOG = logging.getLogger(__name__)

MEMORY = ":memory:"
BUSY_TIMEOUT_MS = 5000
"""SQLite's own wait, for everything but a write's ``BEGIN IMMEDIATE``."""
WRITE_WAIT_S = 30.0
"""How long a write waits for another writer, unless the store is made with another wait."""
WRITE_POLL_S = 0.001
"""How often a waiting write asks for the lock again."""
WRITE_YIELD_S = 0.003
"""After a write, how long a store that has met another writer lately (``MET_WRITER_S``) lets
pass before its next one, so that the other, asking every ``WRITE_POLL_S``, gets in. Without it
a store that writes back to back takes the lock again within microseconds, before anyone else
asks."""
MET_WRITER_S = 10.0
"""How long a store pauses after its writes (``WRITE_YIELD_S``) since it last found the lock
held by another writer. A store alone, as the station mostly is, never pauses."""
SLOW_WAIT_S = 1.0
"""A write that waited this long for another writer is logged."""
MIN_JOURNAL_BYTES = 512
"""The smallest SQLite page. A shorter file is not a journal: it was emptied or cut."""
MAX_DETAIL_CHARS = 500
ACKED_EVENT_KEEP_DAYS = 30
AUDIT_KEEP_ROWS = 20_000
MAX_COMMAND_NAME_CHARS = 64
MAX_COMMAND_PAYLOAD_CHARS = 4096

ORPHAN_EVENT_TYPES = frozenset({"cancelled", "rejected", "failed"})

RESTARTED_WHILE_MARKING = "The station restarted while this job was being engraved."
RESTARTED_BEFORE_MARKING = (
    "The station restarted just as this job was about to be engraved. Check the blank."
)

_JOB_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")
_EVENT_ID = re.compile(r"[0-9a-f]{32}")

# Each one plain sentence (spool-net-store D7): they go straight to the status as the
# problem's detail.
_DAMAGED = "The job database is damaged, so a person must check it before the station starts."
READ_ONLY = (
    "The job database cannot be written: make its file, and any -wal and -shm file beside "
    "it, writable by the station's user."
)
_EMPTIED = (
    "The job database is empty or cut short, so a person must check it before the station starts."
)
_LOG_WITHOUT_JOURNAL = (
    "The job database is missing but its write-ahead log is there, so a person must check it"
    " before the station starts."
)
_UNKNOWN_ROW = (
    "A job in the job database has a state, source or kind the station does not know, so a"
    " person must check it."
)
_ARTWORK_CHANGED = (
    "The artwork in the job database no longer matches its checksum, so a person must check it."
)
BUSY = "The job database was busy with another write for too long, so nothing was changed."
"""A write, or the open, that gave up waiting for another writer."""
_NOT_WRITTEN = "The job database could not be written."
_STATE_VALUES = tuple(state.value for state in JobState)
_STATE_LIST = ", ".join(f"'{value}'" for value in _STATE_VALUES)
_SOURCES = ("backend", "local")
_KINDS = ("order", "test")

_Q = JobState.QUEUED
_R = JobState.READY
_P = JobState.PREVIEWING
_M = JobState.MARKING

# (from, to) -> the event a backend job gets for that move, or None.
_MOVES: dict[tuple[JobState, JobState], str | None] = {
    (_Q, _R): None,
    (_R, _Q): None,
    (_R, _P): None,
    (_P, _R): None,
    (_P, _M): None,
    (_M, _P): None,
    (_M, JobState.DONE): "done",
    (_M, JobState.INTERRUPTED): "interrupted",
    (_Q, JobState.CANCELLED): "cancelled",
    (_R, JobState.CANCELLED): "cancelled",
    (_P, JobState.CANCELLED): "cancelled",
    (_Q, JobState.FAILED): "failed",
    (_R, JobState.FAILED): "failed",
    (_P, JobState.FAILED): "failed",
}

_FINAL_EVENT: dict[JobState, str] = {
    JobState.DONE: "done",
    JobState.INTERRUPTED: "interrupted",
    JobState.FAILED: "failed",
    JobState.CANCELLED: "cancelled",
    JobState.REJECTED: "rejected",
}

_JOB_COLUMNS = (
    "job_id, attempt, source, kind, label, order_ref, material, artwork_sha256, state, "
    "created_at, detail"
)


@dataclass(frozen=True)
class OutboxEvent:
    """One event for the backend, as the device API defines it."""

    event_id: str
    job_id: str
    attempt: int
    type: str
    at: str
    detail: str


# ---------------------------------------------------------------------------- schema

_SCHEMA_1 = (
    "CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)",
    "CREATE TABLE artworks (sha256 TEXT PRIMARY KEY, svg BLOB NOT NULL)",
    # arrival: the job's place in the queue, MAX + 1 inside the inserting transaction.
    # Jobs are never deleted, so it only ever grows.
    """CREATE TABLE jobs (
        arrival INTEGER PRIMARY KEY,
        job_id TEXT NOT NULL,
        attempt INTEGER NOT NULL,
        source TEXT NOT NULL CHECK (source IN ('backend', 'local')),
        kind TEXT NOT NULL CHECK (kind IN ('order', 'test')),
        label TEXT NOT NULL,
        order_ref TEXT NOT NULL,
        material TEXT NOT NULL,
        artwork_sha256 TEXT REFERENCES artworks (sha256),
        state TEXT NOT NULL CHECK (state IN ('queued', 'rejected', 'ready', 'previewing',
            'marking', 'done', 'failed', 'interrupted', 'cancelled')),
        created_at TEXT NOT NULL,
        detail TEXT NOT NULL DEFAULT '',
        started INTEGER NOT NULL DEFAULT 0 CHECK (started IN (0, 1)),
        test_spec TEXT,
        UNIQUE (job_id, attempt)
    )""",
    # No foreign key to jobs: an orphan event answers a pair that has no job row.
    """CREATE TABLE events (
        seq INTEGER PRIMARY KEY,
        event_id TEXT NOT NULL UNIQUE,
        job_id TEXT NOT NULL,
        attempt INTEGER NOT NULL,
        type TEXT NOT NULL CHECK (type IN ('received', 'rejected', 'started', 'done',
            'interrupted', 'failed', 'cancelled')),
        at TEXT NOT NULL,
        detail TEXT NOT NULL,
        orphan INTEGER NOT NULL DEFAULT 0 CHECK (orphan IN (0, 1)),
        acked_at TEXT
    )""",
    "CREATE INDEX events_by_pair ON events (job_id, attempt)",
    "CREATE INDEX events_pending ON events (seq) WHERE acked_at IS NULL",
    """CREATE UNIQUE INDEX events_one_open_orphan ON events (job_id, attempt, type)
        WHERE orphan = 1 AND acked_at IS NULL""",
    """CREATE TABLE audit (
        seq INTEGER PRIMARY KEY,
        at TEXT NOT NULL,
        kind TEXT NOT NULL,
        fields TEXT NOT NULL
    )""",
    # AUTOINCREMENT: commands are deleted when taken, and an id must never come back.
    """CREATE TABLE commands (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        at TEXT NOT NULL,
        name TEXT NOT NULL,
        args TEXT NOT NULL
    )""",
)


def _create_schema_1(conn: sqlite3.Connection) -> None:
    for statement in _SCHEMA_1:
        conn.execute(statement)


def _migrate_to_2(conn: sqlite3.Connection) -> None:
    conn.execute("ALTER TABLE jobs ADD COLUMN passes_json TEXT")


def _migrate_to_3(conn: sqlite3.Connection) -> None:
    conn.execute("ALTER TABLE jobs ADD COLUMN preview_json TEXT")


MIGRATIONS: tuple[Callable[[sqlite3.Connection], None], ...] = (
    _create_schema_1,
    _migrate_to_2,
    _migrate_to_3,
)
"""Step ``n`` brings a file from schema version ``n`` to ``n + 1``. Append, never edit."""


def migrate(
    conn: sqlite3.Connection,
    migrations: Sequence[Callable[[sqlite3.Connection], None]] = MIGRATIONS,
    *,
    begin: Callable[[sqlite3.Connection], None] | None = None,
) -> int:
    """Bring the database behind ``conn`` up to ``len(migrations)``; return that version.

    All steps and the new version number are one ``BEGIN IMMEDIATE`` transaction: a step
    that fails leaves the file exactly as it was. ``conn`` must not be inside a
    transaction. Raises ``StoreError`` for a newer file, a file that is not a database, a
    database of something else, or a step that fails. ``begin`` starts that transaction
    (``JobStore`` gives its own, which waits for another writer as the module docstring
    says); by default a plain ``BEGIN IMMEDIATE``.
    """
    target = len(migrations)
    try:
        try:
            if begin is None:
                conn.execute("BEGIN IMMEDIATE")
            else:
                begin(conn)
            version = _schema_version(conn)
            if version > target:
                raise StoreError(
                    "The job database was written by a newer version of the station software."
                )
            for step in migrations[version:]:
                step(conn)
            if version != target:
                conn.execute(
                    "INSERT OR REPLACE INTO meta (key, value) VALUES ('schema_version', ?)",
                    (str(target),),
                )
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
    except StoreError:
        raise
    except Exception as exc:
        if isinstance(exc, sqlite3.Error) and _another_writer(exc):
            raise StoreError(BUSY) from exc
        raise StoreError("The job database could not be opened or brought up to date.") from exc
    return target


def _schema_version(conn: sqlite3.Connection) -> int:
    names = {
        row[0]
        for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
        )
    }
    if "meta" not in names:
        if names:
            raise StoreError("This file is not a job database.")
        return 0
    row = conn.execute("SELECT value FROM meta WHERE key = 'schema_version'").fetchone()
    try:
        version = int(row[0])
    except (TypeError, ValueError):
        version = -1
    if version < 0:
        raise StoreError("The job database does not say which version it is.")
    return version


# ----------------------------------------------------------------------------- store


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _iso(moment: datetime) -> str:
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _clip(detail: str) -> str:
    return str(detail)[:MAX_DETAIL_CHARS]


def _check_pair(job_id: object, attempt: object) -> None:
    if not isinstance(job_id, str) or _JOB_ID.fullmatch(job_id) is None:
        raise StoreError("A job id must be 1 to 64 letters, digits, '_' or '-'.")
    if isinstance(attempt, bool) or not isinstance(attempt, int) or not 1 <= attempt <= 9999:
        raise StoreError("An attempt number must be a whole number from 1 to 9999.")


def _as_state(value: object) -> JobState:
    try:
        return JobState(value)
    except ValueError:
        raise StoreError(f"There is no job state called {value!r}.") from None


def _stored_state(value: object) -> JobState:
    """A state read from the file. One the station does not know is damage."""
    try:
        return JobState(value)
    except ValueError:
        raise StoreError(_UNKNOWN_ROW) from None


def _row_to_job(row: Sequence[object]) -> Job:
    if row[2] not in _SOURCES or row[3] not in _KINDS or type(row[1]) is not int:
        raise StoreError(_UNKNOWN_ROW)
    return Job(
        id=str(row[0]),
        attempt=row[1],
        source=row[2],  # type: ignore[arg-type]
        kind=row[3],  # type: ignore[arg-type]
        label=str(row[4]),
        order_ref=str(row[5]),
        material=str(row[6]),
        artwork_sha256=str(row[7] or ""),
        state=_stored_state(row[8]),
        created_at=str(row[9]),
        detail=str(row[10]),
    )


def _command_args(text: object) -> dict[str, object] | None:
    """A command row's arguments, or None when they are not a JSON object."""
    if type(text) is not str or len(text) > MAX_COMMAND_PAYLOAD_CHARS:
        return None
    try:
        args = json.loads(text)
    except (ValueError, RecursionError):
        return None
    return args if isinstance(args, dict) else None


def _audit_fields(text: object) -> dict[str, object]:
    if type(text) is not str:
        raise StoreError(_DAMAGED)
    try:
        fields = json.loads(text)
    except (ValueError, RecursionError) as exc:
        raise StoreError(_DAMAGED) from exc
    if not isinstance(fields, dict):
        raise StoreError(_DAMAGED)
    return fields


def _check_states(conn: sqlite3.Connection) -> None:
    """StoreError if any job has a state, source or kind the station does not know.

    A query that filters by state would otherwise pass over such a job in silence: the
    next job would be handed out, or the job would drop out of ``have``.
    """
    row = conn.execute(
        f"SELECT 1 FROM jobs WHERE state NOT IN ({_STATE_LIST}) "
        "OR source NOT IN ('backend', 'local') OR kind NOT IN ('order', 'test') LIMIT 1"
    ).fetchone()
    if row is not None:
        raise StoreError(_UNKNOWN_ROW)


def _is_busy(exc: sqlite3.Error) -> bool:
    code = getattr(exc, "sqlite_errorcode", None)
    if code is not None:
        return code & 0xFF in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)
    text = str(exc).lower()
    return "locked" in text or "busy" in text


def _another_writer(exc: sqlite3.Error) -> bool:
    """Another connection holds the write lock (or is recovering the write-ahead log): worth
    asking again. Not a stale read of this connection (``SQLITE_BUSY_SNAPSHOT``) or a table
    locked inside it (``SQLITE_LOCKED``), which no wait cures."""
    if not isinstance(exc, sqlite3.OperationalError):
        return False
    code = getattr(exc, "sqlite_errorcode", None)
    if code is None:
        return "locked" in str(exc).lower()
    return code & 0xFF == sqlite3.SQLITE_BUSY and code != sqlite3.SQLITE_BUSY_SNAPSHOT


def _check_wait(seconds: object) -> float:
    """A wait for another writer: a finite number of seconds, 0 or more."""
    if type(seconds) not in (int, float) or not 0 <= seconds < math.inf:  # NaN fails too
        raise StoreError("A wait for the job database must be a number of seconds, 0 or more.")
    return float(seconds)  # type: ignore[arg-type]


def _fsync_folder(folder: Path) -> None:
    if os.name != "posix":
        return  # Windows cannot open a folder for fsync; NTFS journals the rename.
    fd = os.open(folder, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _publish_new(temp: Path, final: Path) -> bool:
    """Give ``temp`` the name ``final`` unless something has that name; True if it did.

    A hard link on POSIX (``temp`` is then removed by the caller), a rename on Windows,
    where rename never replaces: either way one step that refuses an existing name.
    """
    try:
        if os.name == "posix":
            os.link(temp, final, follow_symlinks=False)
        else:
            for _ in range(250):  # another handle (a virus scanner) may hold it a moment
                try:
                    os.rename(temp, final)
                    break
                except PermissionError:
                    time.sleep(0.004)
            else:
                os.rename(temp, final)
    except FileExistsError:
        return False
    return True


class JobStore:
    """The journal. See the module docstring for what it promises."""

    def __init__(
        self,
        path: str | os.PathLike[str],
        *,
        clock: Callable[[], datetime] | None = None,
        write_wait_s: float = WRITE_WAIT_S,
    ) -> None:
        """``write_wait_s``: how long a write waits for another writer (module docstring). The
        open's own writes (bringing the schema up to date, pruning) wait that long in all, so
        that ``laserctl`` can bound the whole of sending a command."""
        self._write_wait_s = _check_wait(write_wait_s)
        self._path = os.fspath(path)
        self._memory = self._path == MEMORY
        self._clock = clock if clock is not None else _utc_now
        self._local = threading.local()
        self._lock = threading.Lock()
        self._connections: list[
            tuple[weakref.ReferenceType[threading.Thread], sqlite3.Connection]
        ] = []
        self._shared: sqlite3.Connection | None = None
        self._closed = False
        self._quiet_until = -math.inf
        """This store's next write waits until then (``WRITE_YIELD_S``)."""
        self._met_writer_at = -math.inf
        """When a write of this store last found the lock held by another writer."""
        # Serializes the threads sharing the single ":memory:" connection. File stores
        # give each thread its own connection and let SQLite do the locking.
        self._serial: contextlib.AbstractContextManager[object] = (
            threading.RLock() if self._memory else contextlib.nullcontext()
        )
        try:
            if not self._memory:
                self._refuse_read_only()
                self._create_if_missing()
            with self.writes_wait_at_most(self._write_wait_s):
                with self._serial:
                    conn = self._connection()
                    migrate(conn, begin=self._begin)
                    self._check_whole(conn)
                self._prune()
        except BaseException:
            self.close()
            raise

    def close(self) -> None:
        """Close every connection of this store. Later calls raise ``StoreError``."""
        with self._lock:
            self._closed = True
            entries, self._connections = self._connections, []
            shared, self._shared = self._shared, None
        connections = [conn for _, conn in entries]
        if shared is not None and shared not in connections:
            connections.append(shared)
        for conn in connections:
            with contextlib.suppress(sqlite3.Error):
                conn.close()

    # ------------------------------------------------------------------ the file

    def _refuse_read_only(self) -> None:
        """``StoreError`` before SQLite touches anything, when the journal or its write-ahead
        log or index may not be written. SQLite opening a read-only journal makes a -wal and
        a -shm file beside it before it finds it cannot write, and on Linux it gives them the
        journal's own mode: putting the journal's mode right then left two read-only files
        that refused the next start. So no file of the journal is ever made here when one of
        them is read-only, and the sentence names all three."""
        for path in (self._path, f"{self._path}-wal", f"{self._path}-shm"):
            if os.path.exists(path) and not os.access(path, os.R_OK | os.W_OK):
                raise StoreError(READ_ONLY)

    def _create_if_missing(self) -> None:
        """Refuse a file that cannot be a journal; make a whole new one if there is none.

        Never opens an existing file as new: an emptied journal would otherwise come back
        empty, and every job in it could be sent again.
        """
        path = Path(self._path)
        try:
            size = os.stat(path).st_size
        except FileNotFoundError:
            size = None
        except OSError as exc:
            raise StoreError("The job database could not be opened.") from exc
        if size is not None:
            if size < MIN_JOURNAL_BYTES:
                raise StoreError(_EMPTIED)
            return
        try:
            wal_size = os.stat(f"{self._path}-wal").st_size
        except OSError:
            wal_size = 0
        if wal_size > 0:
            raise StoreError(_LOG_WITHOUT_JOURNAL)
        temp = path.with_name(f".{path.name}.{secrets.token_hex(8)}.new")
        try:
            self._make_journal(temp)
            published = _publish_new(temp, path)
            if published:
                _fsync_folder(path.parent)
        except (OSError, sqlite3.Error) as exc:
            raise StoreError("A new job database could not be made.") from exc
        finally:
            for leftover in (temp, Path(f"{temp}-wal"), Path(f"{temp}-shm")):
                with contextlib.suppress(OSError):
                    leftover.unlink()
        if published:
            _LOG.warning("Made a new, empty job database at %s.", path)
        # Otherwise another process (laserctl, or the station) made it first: use theirs.

    @staticmethod
    def _make_journal(temp: Path) -> None:
        """A whole journal at ``temp``: schema, WAL mode, merged into the one file."""
        conn = sqlite3.connect(temp, isolation_level=None)
        try:
            conn.execute("PRAGMA journal_mode = WAL")
            conn.execute("PRAGMA synchronous = FULL")
            migrate(conn)
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        finally:
            conn.close()

    def _check_whole(self, conn: sqlite3.Connection) -> None:
        """StoreError unless SQLite's own check of every page and constraint says ok."""
        try:
            result = conn.execute("PRAGMA quick_check").fetchall()
        except sqlite3.Error as exc:
            raise StoreError(_DAMAGED) from exc
        if result != [("ok",)]:
            _LOG.error("The job database failed its check: %r", result[:5])
            raise StoreError(_DAMAGED)

    # ------------------------------------------------------------------ connections

    def _connection(self) -> sqlite3.Connection:
        if self._closed:
            raise StoreError("The job database is closed.")
        if self._memory:
            if self._shared is None:
                self._shared = self._open()
            return self._shared
        conn: sqlite3.Connection | None = getattr(self._local, "conn", None)
        if conn is None:
            conn = self._open()
            self._local.conn = conn
        return conn

    def _open(self) -> sqlite3.Connection:
        try:
            conn = sqlite3.connect(
                self._path,
                timeout=BUSY_TIMEOUT_MS / 1000,
                isolation_level=None,
                check_same_thread=False,  # only so close() can close every thread's one
            )
        except sqlite3.Error as exc:
            raise StoreError("The job database could not be opened.") from exc
        try:
            conn.execute(f"PRAGMA busy_timeout = {BUSY_TIMEOUT_MS}")
            self._use_wal(conn)
            conn.execute("PRAGMA synchronous = FULL")
            conn.execute("PRAGMA foreign_keys = ON")
        except BaseException as exc:
            conn.close()
            if isinstance(exc, sqlite3.Error):
                raise StoreError("The job database could not be opened.") from exc
            raise
        stale: list[sqlite3.Connection] = []
        with self._lock:
            if self._closed:
                conn.close()
                raise StoreError("The job database is closed.")
            alive: list[tuple[weakref.ReferenceType[threading.Thread], sqlite3.Connection]] = []
            for thread_ref, existing in self._connections:
                thread = thread_ref()
                if thread is None or not thread.is_alive():
                    stale.append(existing)
                else:
                    alive.append((thread_ref, existing))
            alive.append((weakref.ref(threading.current_thread()), conn))
            self._connections = alive
        for old in stale:
            with contextlib.suppress(sqlite3.Error):
                old.close()
        return conn

    def _use_wal(self, conn: sqlite3.Connection) -> None:
        """Switch to WAL mode, waiting up to the busy timeout for another process.

        SQLite does not call its busy handler for this pragma: two processes opening the
        same journal at once would otherwise see "database is locked" at once, or get the
        old mode back without an error.
        """
        if self._memory:
            conn.execute("PRAGMA journal_mode = WAL")
            return
        give_up = time.monotonic() + BUSY_TIMEOUT_MS / 1000
        while True:
            try:
                mode = str(conn.execute("PRAGMA journal_mode = WAL").fetchone()[0]).lower()
            except sqlite3.OperationalError as exc:
                if not _is_busy(exc) or time.monotonic() >= give_up:
                    raise
            else:
                if mode == "wal":
                    return
                if time.monotonic() >= give_up:
                    raise StoreError(
                        "The job database could not be switched to write-ahead logging."
                    )
            time.sleep(0.02)

    @contextlib.contextmanager
    def writes_wait_at_most(self, seconds: float) -> Iterator[None]:
        """Inside the block, this thread's writes stop waiting for another writer once
        ``seconds`` have passed since the block began; each then tries once, at once, and
        gives up with ``StoreError`` (``BUSY``) if the journal is still busy. A block inside
        another keeps the earlier end. The station wraps every pass of its supervisor in it,
        so that a pass waits on the journal at most that long (its watchdog allows 5 s)."""
        until = time.monotonic() + _check_wait(seconds)
        previous: float | None = getattr(self._local, "give_up_at", None)
        self._local.give_up_at = until if previous is None else min(previous, until)
        try:
            yield
        finally:
            self._local.give_up_at = previous

    def _begin(self, conn: sqlite3.Connection) -> None:
        """``BEGIN IMMEDIATE``: the write lock, asked for again every ``WRITE_POLL_S`` while
        another writer holds it, until this write's wait is over (``write_wait_s``, or the
        end of a ``writes_wait_at_most`` block). Then the last ``sqlite3.OperationalError``
        is raised; nothing has been read or written. When this store has met another writer
        in the last ``MET_WRITER_S``, no try comes sooner than ``WRITE_YIELD_S`` after its
        last write, unless the wait is over. SQLite's own wait polls ever more rarely and in
        no order (module docstring), so it is switched off for this one statement and put
        back afterwards."""
        started = time.monotonic()
        give_up_at = started + self._write_wait_s
        block_end: float | None = getattr(self._local, "give_up_at", None)
        if block_end is not None:
            give_up_at = min(give_up_at, block_end)
        conn.execute("PRAGMA busy_timeout = 0")
        try:
            while True:
                # This store has only just written: the other writer may go first. Not past
                # the end of the wait, so that a write whose wait is over tries at once.
                quiet = min(self._quiet_until, give_up_at) - time.monotonic()
                if quiet > 0:
                    time.sleep(quiet)
                try:
                    conn.execute("BEGIN IMMEDIATE")
                    break
                except sqlite3.OperationalError as exc:
                    if not _another_writer(exc):
                        raise
                    self._met_writer_at = time.monotonic()
                    if self._closed or time.monotonic() >= give_up_at:
                        _LOG.warning(
                            "A write to the job database gave up after waiting %.1f s for "
                            "another writer.",
                            time.monotonic() - started,
                        )
                        raise
                time.sleep(WRITE_POLL_S)
        finally:
            conn.execute(f"PRAGMA busy_timeout = {BUSY_TIMEOUT_MS}")
        waited = time.monotonic() - started
        if waited >= SLOW_WAIT_S:
            _LOG.warning("A write to the job database waited %.1f s for another writer.", waited)

    @contextlib.contextmanager
    def _write(self) -> Iterator[sqlite3.Connection]:
        """One ``BEGIN IMMEDIATE`` transaction, committed (and so on disk) on exit. It waits
        for another writer as the module docstring says; one that gives up raises
        ``StoreError`` (``BUSY``) and has changed nothing."""
        with self._serial:
            conn = self._connection()
            try:
                try:
                    self._begin(conn)
                    yield conn
                    conn.execute("COMMIT")
                except BaseException:
                    if conn.in_transaction:
                        conn.execute("ROLLBACK")
                    raise
                finally:
                    ended = time.monotonic()
                    if ended - self._met_writer_at < MET_WRITER_S:
                        self._quiet_until = ended + WRITE_YIELD_S
            except sqlite3.Error as exc:
                raise StoreError(BUSY if _another_writer(exc) else _NOT_WRITTEN) from exc

    @contextlib.contextmanager
    def _read(self) -> Iterator[sqlite3.Connection]:
        with self._serial:
            conn = self._connection()
            try:
                yield conn
            except sqlite3.Error as exc:
                raise StoreError("The job database could not be read.") from exc

    def _now(self) -> str:
        return _iso(self._clock())

    def _prune(self) -> None:
        cutoff = _iso(self._clock() - timedelta(days=ACKED_EVENT_KEEP_DAYS))
        with self._write() as conn:
            conn.execute(
                "DELETE FROM events WHERE acked_at IS NOT NULL AND acked_at < ? AND orphan = 0",
                (cutoff,),
            )
            conn.execute(
                "DELETE FROM audit WHERE seq <= "
                "(SELECT seq FROM audit ORDER BY seq DESC LIMIT 1 OFFSET ?)",
                (AUDIT_KEEP_ROWS,),
            )

    # ---------------------------------------------------------------- helpers in a tx

    @staticmethod
    def _select_job(conn: sqlite3.Connection, job_id: str, attempt: int) -> Job | None:
        row = conn.execute(
            f"SELECT {_JOB_COLUMNS} FROM jobs WHERE job_id = ? AND attempt = ?",
            (job_id, attempt),
        ).fetchone()
        return None if row is None else _row_to_job(row)

    @staticmethod
    def _pair_known(conn: sqlite3.Connection, job_id: str, attempt: int) -> bool:
        row = conn.execute(
            "SELECT 1 FROM jobs WHERE job_id = ? AND attempt = ? "
            "UNION ALL SELECT 1 FROM events WHERE job_id = ? AND attempt = ? AND orphan = 1 "
            "LIMIT 1",
            (job_id, attempt, job_id, attempt),
        ).fetchone()
        return row is not None

    @staticmethod
    def _add_event(
        conn: sqlite3.Connection,
        job_id: str,
        attempt: int,
        event_type: str,
        *,
        detail: str,
        at: str,
        orphan: bool = False,
    ) -> None:
        conn.execute(
            "INSERT INTO events (event_id, job_id, attempt, type, at, detail, orphan) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (secrets.token_hex(16), job_id, attempt, event_type, at, _clip(detail), int(orphan)),
        )

    @staticmethod
    def _insert_job(
        conn: sqlite3.Connection,
        job_id: str,
        attempt: int,
        *,
        source: str,
        kind: str,
        label: str,
        order_ref: str,
        material: str,
        artwork_sha256: str | None,
        state: JobState,
        created_at: str,
        detail: str,
        test_spec: str | None,
        passes_json: str | None = None,
        preview_json: str | None = None,
    ) -> None:
        conn.execute(
            "INSERT INTO jobs (arrival, job_id, attempt, source, kind, label, order_ref, "
            "material, artwork_sha256, state, created_at, detail, test_spec, passes_json, "
            "preview_json) "
            "VALUES ((SELECT COALESCE(MAX(arrival), 0) + 1 FROM jobs), "
            "?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                job_id,
                attempt,
                source,
                kind,
                label,
                order_ref,
                material,
                artwork_sha256,
                state.value,
                created_at,
                detail,
                test_spec,
                passes_json,
                preview_json,
            ),
        )

    # ------------------------------------------------------------------------- jobs

    def add_job(
        self,
        job: Job,
        artwork_svg: bytes,
        *,
        test_spec: str | None = None,
        passes_json: str | None = None,
        preview_json: str | None = None,
    ) -> bool:
        """Store a job as QUEUED with its artwork; False, changing nothing, if the pair is known.

        Checks that the artwork's SHA-256 is ``job.artwork_sha256``. Writes a ``received``
        event for a backend job. ``job.state``, ``created_at`` and ``detail`` are not used:
        the job starts QUEUED, stamped by the store's clock.
        """
        _check_pair(job.id, job.attempt)
        if job.source not in ("backend", "local"):
            raise StoreError("A job must come from the backend or be made on the station.")
        if job.kind not in ("order", "test"):
            raise StoreError("A job must be an order or a test.")
        if not isinstance(artwork_svg, bytes):
            raise StoreError("The artwork must be the bytes of the file.")
        if hashlib.sha256(artwork_svg).hexdigest() != job.artwork_sha256:
            raise StoreError("The artwork does not match its checksum.")
        if test_spec is not None and job.kind != "test":
            raise StoreError("Only a test job can carry a test grid.")
        if passes_json is not None and not isinstance(passes_json, str):
            raise StoreError("Custom laser passes must be stored as JSON text.")
        if preview_json is not None and not isinstance(preview_json, str):
            raise StoreError("Red-preview settings must be stored as JSON text.")
        if test_spec is not None and passes_json is not None:
            raise StoreError("A job cannot carry both custom passes and a test grid.")
        now = self._now()
        with self._write() as conn:
            if self._pair_known(conn, job.id, job.attempt):
                return False
            conn.execute(
                "INSERT OR IGNORE INTO artworks (sha256, svg) VALUES (?, ?)",
                (job.artwork_sha256, artwork_svg),
            )
            self._insert_job(
                conn,
                job.id,
                job.attempt,
                source=job.source,
                kind=job.kind,
                label=job.label,
                order_ref=job.order_ref,
                material=job.material,
                artwork_sha256=job.artwork_sha256,
                state=JobState.QUEUED,
                created_at=now,
                detail="",
                test_spec=test_spec,
                passes_json=passes_json,
                preview_json=preview_json,
            )
            if job.source == "backend":
                self._add_event(conn, job.id, job.attempt, "received", detail="", at=now)
        return True

    def add_rejected(
        self,
        job_id: str,
        attempt: int,
        *,
        label: str,
        order_ref: str,
        material: str,
        detail: str,
        kind: str = "order",
    ) -> bool:
        """Record a backend job that failed a check as REJECTED, with no artwork, and write
        a ``rejected`` event carrying ``detail``. False, changing nothing, if the pair is known.
        """
        _check_pair(job_id, attempt)
        if kind not in ("order", "test"):
            raise StoreError("A job must be an order or a test.")
        detail = _clip(detail)
        now = self._now()
        with self._write() as conn:
            if self._pair_known(conn, job_id, attempt):
                return False
            self._insert_job(
                conn,
                job_id,
                attempt,
                source="backend",
                kind=kind,
                label=label,
                order_ref=order_ref,
                material=material,
                artwork_sha256=None,
                state=JobState.REJECTED,
                created_at=now,
                detail=detail,
                test_spec=None,
            )
            self._add_event(conn, job_id, attempt, "rejected", detail=detail, at=now)
        return True

    def get_job(self, job_id: str, attempt: int) -> Job | None:
        with self._read() as conn:
            return self._select_job(conn, job_id, attempt)

    def get_artwork(self, sha256: str) -> bytes:
        """The artwork's bytes, checked against ``sha256`` on every read."""
        with self._read() as conn:
            row = conn.execute("SELECT svg FROM artworks WHERE sha256 = ?", (sha256,)).fetchone()
        if row is None:
            raise StoreError("The artwork for this job is missing from the job database.")
        svg = bytes(row[0])
        if hashlib.sha256(svg).hexdigest() != sha256:
            raise StoreError(_ARTWORK_CHANGED)
        return svg

    def get_test_spec(self, job_id: str, attempt: int) -> str | None:
        with self._read() as conn:
            row = conn.execute(
                "SELECT test_spec FROM jobs WHERE job_id = ? AND attempt = ?", (job_id, attempt)
            ).fetchone()
        return None if row is None else row[0]

    def get_passes_json(self, job_id: str, attempt: int) -> str | None:
        with self._read() as conn:
            row = conn.execute(
                "SELECT passes_json FROM jobs WHERE job_id = ? AND attempt = ?", (job_id, attempt)
            ).fetchone()
        return None if row is None else row[0]

    def get_preview_json(self, job_id: str, attempt: int) -> str | None:
        with self._read() as conn:
            row = conn.execute(
                "SELECT preview_json FROM jobs WHERE job_id = ? AND attempt = ?", (job_id, attempt)
            ).fetchone()
        return None if row is None else row[0]

    def list_jobs(self, states: Iterable[JobState] | None = None) -> list[Job]:
        """Jobs in arrival order, oldest first; only those in ``states`` when given."""
        query = f"SELECT {_JOB_COLUMNS} FROM jobs"
        params: list[str] = []
        if states is not None:
            params = sorted({_as_state(s).value for s in states})
            if not params:
                return []
            query += f" WHERE state IN ({', '.join('?' * len(params))})"
        with self._read() as conn:
            _check_states(conn)
            rows = conn.execute(query + " ORDER BY arrival", params).fetchall()
        return [_row_to_job(row) for row in rows]

    def next_queued(self) -> Job | None:
        """The QUEUED job that arrived first. Never chosen by clock time."""
        with self._read() as conn:
            _check_states(conn)
            row = conn.execute(
                f"SELECT {_JOB_COLUMNS} FROM jobs WHERE state = 'queued' ORDER BY arrival LIMIT 1"
            ).fetchone()
        return None if row is None else _row_to_job(row)

    def transition(self, job_id: str, attempt: int, to: JobState, detail: str = "") -> Job:
        """Move a job along the contract's table and return it. ``StoreError`` for any
        other move. The job's ``detail`` becomes ``detail``. On disk when this returns.
        """
        target = _as_state(to)
        detail = _clip(detail)
        now = self._now()
        with self._write() as conn:
            row = conn.execute(
                "SELECT state, started, source FROM jobs WHERE job_id = ? AND attempt = ?",
                (job_id, attempt),
            ).fetchone()
            if row is None:
                raise StoreError(f"The station has no job {job_id!r}, attempt {attempt}.")
            current, started, source = _stored_state(row[0]), bool(row[1]), row[2]
            move = (current, target)
            if move not in _MOVES:
                raise StoreError(f"A job cannot go from {current.value} to {target.value}.")
            if move == (_M, _P) and started:
                raise StoreError("A job whose engraving has started cannot go back to preview.")
            conn.execute(
                "UPDATE jobs SET state = ?, detail = ? WHERE job_id = ? AND attempt = ?",
                (target.value, detail, job_id, attempt),
            )
            event = _MOVES[move]
            if event is not None and source == "backend":
                self._add_event(conn, job_id, attempt, event, detail=detail, at=now)
            job = self._select_job(conn, job_id, attempt)
        assert job is not None
        return job

    def mark_started(self, job_id: str, attempt: int) -> None:
        """Record that emission was confirmed, and write the ``started`` event.

        Only for a job in MARKING. A second call for the same job does nothing.
        """
        now = self._now()
        with self._write() as conn:
            row = conn.execute(
                "SELECT state, started, source FROM jobs WHERE job_id = ? AND attempt = ?",
                (job_id, attempt),
            ).fetchone()
            if row is None:
                raise StoreError(f"The station has no job {job_id!r}, attempt {attempt}.")
            if _stored_state(row[0]) is not _M:
                raise StoreError("Only a job that is being engraved can be marked as started.")
            if row[1]:
                _LOG.warning("Job %s attempt %d was already marked as started.", job_id, attempt)
                return
            conn.execute(
                "UPDATE jobs SET started = 1 WHERE job_id = ? AND attempt = ?", (job_id, attempt)
            )
            if row[2] == "backend":
                self._add_event(conn, job_id, attempt, "started", detail="", at=now)

    def recover_after_restart(self) -> list[Job]:
        """Call once at start-up. READY and PREVIEWING go back to QUEUED; MARKING becomes
        INTERRUPTED and waits for a person. Commands left from before are discarded.
        Returns the jobs it changed, in arrival order, as they are now.
        """
        now = self._now()
        with self._write() as conn:
            # A job whose state cannot be read might be one that was being engraved:
            # refuse, changing nothing, rather than pass over it.
            _check_states(conn)
            rows = conn.execute(
                "SELECT job_id, attempt, state, started, source FROM jobs "
                "WHERE state IN ('ready', 'previewing', 'marking') ORDER BY arrival"
            ).fetchall()
            for job_id, attempt, state, started, source in rows:
                if state == _M.value:
                    detail = RESTARTED_WHILE_MARKING if started else RESTARTED_BEFORE_MARKING
                    conn.execute(
                        "UPDATE jobs SET state = 'interrupted', detail = ? "
                        "WHERE job_id = ? AND attempt = ?",
                        (detail, job_id, attempt),
                    )
                    if source == "backend":
                        self._add_event(conn, job_id, attempt, "interrupted", detail=detail, at=now)
                else:
                    conn.execute(
                        "UPDATE jobs SET state = 'queued', detail = '' "
                        "WHERE job_id = ? AND attempt = ?",
                        (job_id, attempt),
                    )
            dropped = conn.execute("DELETE FROM commands").rowcount
            changed = [self._select_job(conn, row[0], row[1]) for row in rows]
        if dropped:
            _LOG.warning("Discarded %d command(s) left from before the restart.", dropped)
        jobs = [job for job in changed if job is not None]
        for job in jobs:
            _LOG.warning(
                "After the restart, job %s attempt %d is %s.", job.id, job.attempt, job.state.value
            )
        return jobs

    # ----------------------------------------------------------------------- outbox

    def unfinished_for_backend(self) -> list[Job]:
        """Backend jobs that are QUEUED, READY, PREVIEWING or MARKING, oldest first."""
        with self._read() as conn:
            _check_states(conn)
            rows = conn.execute(
                f"SELECT {_JOB_COLUMNS} FROM jobs WHERE source = 'backend' "
                "AND state IN ('queued', 'ready', 'previewing', 'marking') ORDER BY arrival"
            ).fetchall()
        return [_row_to_job(row) for row in rows]

    def pending_events(self, limit: int = 200) -> list[OutboxEvent]:
        """Unacknowledged events, oldest first."""
        with self._read() as conn:
            rows = conn.execute(
                "SELECT event_id, job_id, attempt, type, at, detail FROM events "
                "WHERE acked_at IS NULL ORDER BY seq LIMIT ?",
                (max(0, int(limit)),),
            ).fetchall()
        return [OutboxEvent(*row) for row in rows]

    def ack_event(self, event_id: str) -> bool:
        """Mark an event acknowledged. True if it was waiting; False if unknown or done."""
        if not isinstance(event_id, str) or _EVENT_ID.fullmatch(event_id) is None:
            return False
        now = self._now()
        with self._write() as conn:
            cursor = conn.execute(
                "UPDATE events SET acked_at = ? WHERE event_id = ? AND acked_at IS NULL",
                (now, event_id),
            )
            return cursor.rowcount == 1

    def repeat_final_event(self, job_id: str, attempt: int) -> bool:
        """Answer the backend again for a finished backend job (or an orphan-answered pair).

        Writes the final event again with a new id, unless the same answer is still
        waiting in the outbox. False if the pair is unknown, unfinished or a local job.
        """
        now = self._now()
        with self._write() as conn:
            row = conn.execute(
                "SELECT state, source, detail FROM jobs WHERE job_id = ? AND attempt = ?",
                (job_id, attempt),
            ).fetchone()
            orphan = row is None
            if orphan:
                row = conn.execute(
                    "SELECT type, detail FROM events WHERE job_id = ? AND attempt = ? "
                    "AND orphan = 1 ORDER BY seq DESC LIMIT 1",
                    (job_id, attempt),
                ).fetchone()
                if row is None:
                    return False
                event_type, detail = row[0], row[1]
            else:
                state = _stored_state(row[0])
                if row[1] != "backend" or state not in _FINAL_EVENT:
                    return False
                event_type, detail = _FINAL_EVENT[state], row[2]
            waiting = conn.execute(
                "SELECT 1 FROM events WHERE job_id = ? AND attempt = ? AND type = ? "
                "AND acked_at IS NULL LIMIT 1",
                (job_id, attempt, event_type),
            ).fetchone()
            if waiting is None:
                self._add_event(
                    conn, job_id, attempt, event_type, detail=detail, at=now, orphan=orphan
                )
        return True

    def add_orphan_event(self, job_id: str, attempt: int, type: str, detail: str) -> None:
        """Answer a pair the station has no job for, for example a cancel for a job that was
        never delivered. At most one unacknowledged orphan event per pair and type.
        """
        _check_pair(job_id, attempt)
        if type not in ORPHAN_EVENT_TYPES:
            raise StoreError(
                "A job the station never stored can only be answered cancelled, rejected or failed."
            )
        now = self._now()
        with self._write() as conn:
            known = conn.execute(
                "SELECT 1 FROM jobs WHERE job_id = ? AND attempt = ?", (job_id, attempt)
            ).fetchone()
            if known is not None:
                raise StoreError("The station has this job, so its own events answer for it.")
            waiting = conn.execute(
                "SELECT 1 FROM events WHERE job_id = ? AND attempt = ? AND type = ? "
                "AND orphan = 1 AND acked_at IS NULL",
                (job_id, attempt, type),
            ).fetchone()
            if waiting is None:
                self._add_event(conn, job_id, attempt, type, detail=detail, at=now, orphan=True)

    # ------------------------------------------------------------------ audit, commands

    def audit(self, kind: str, **fields: object) -> None:
        """Append an audit record. Never raises: a failure is logged and ignored."""
        try:
            text = json.dumps(fields, default=str, sort_keys=True)
            now = self._now()
            with self._write() as conn:
                conn.execute(
                    "INSERT INTO audit (at, kind, fields) VALUES (?, ?, ?)", (now, str(kind), text)
                )
        except Exception:
            _LOG.exception("Could not write the audit record %r.", kind)

    def recent_audit(self, limit: int = 100) -> list[dict[str, object]]:
        """The newest ``limit`` audit records, oldest of them first.

        Each is ``{"id": int, "at": str, "kind": str, "fields": dict}``.
        """
        with self._read() as conn:
            rows = conn.execute(
                "SELECT seq, at, kind, fields FROM audit ORDER BY seq DESC LIMIT ?",
                (max(0, int(limit)),),
            ).fetchall()
        return [
            {"id": seq, "at": at, "kind": kind, "fields": _audit_fields(fields)}
            for seq, at, kind, fields in reversed(rows)
        ]

    def put_command(self, name: str, **args: object) -> int:
        """Queue a command for the station (from ``laserctl``); return its id."""
        if not isinstance(name, str) or not 1 <= len(name) <= MAX_COMMAND_NAME_CHARS:
            raise StoreError("A command needs a name of 1 to 64 characters.")
        try:
            text = json.dumps(args, allow_nan=False, sort_keys=True)
        except (TypeError, ValueError) as exc:
            raise StoreError("The command's arguments cannot be stored.") from exc
        now = self._now()
        with self._write() as conn:
            cursor = conn.execute(
                "INSERT INTO commands (at, name, args) VALUES (?, ?, ?)", (now, name, text)
            )
            command_id = cursor.lastrowid
        assert command_id is not None
        return command_id

    def take_command_rows(
        self, *, limit: int | None = None
    ) -> list[tuple[int, str, str, dict[str, object] | None]]:
        """Remove and return waiting commands with their stored timestamps, oldest first."""
        if limit is not None and (type(limit) is not int or limit < 1):
            raise StoreError("At least one command must be taken at a time.")
        query = "SELECT id, at, name, args FROM commands ORDER BY id"
        params: tuple[int, ...] = ()
        if limit is not None:
            query += " LIMIT ?"
            params = (limit,)
        with self._write() as conn:
            rows = conn.execute(query, params).fetchall()
            if rows:
                conn.execute("DELETE FROM commands WHERE id <= ?", (rows[-1][0],))
        return [
            (command_id, str(at), name, _command_args(args)) for command_id, at, name, args in rows
        ]

    def take_commands(
        self, *, limit: int | None = None
    ) -> list[tuple[int, str, dict[str, object] | None]]:
        """Remove and return the waiting commands, oldest first; at most ``limit`` of them,
        when it is given. Each comes back once.

        Each row's arguments are decoded on its own. A row whose arguments are not a JSON
        object (a damaged row; ``put_command`` never writes one) comes back with ``None``
        for them, and the rows around it are not lost. (Until review a single such row made
        the call raise after it had removed every row it took.)"""
        return [
            (command_id, name, args)
            for command_id, _at, name, args in self.take_command_rows(limit=limit)
        ]
