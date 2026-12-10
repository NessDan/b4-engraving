"""The web page's own record, in SQLite: its jobs and what the station said about them, the
uploads being placed, the designs people saved, and the password's hash.

It is not the station's journal, which the page never opens. A job here is one the page sent
through the spool; its ``stage`` is the page's best knowledge of where it is, from the spool's
files and the station's events (``web.tracker``):

    sent, taken, received, queued, ready, previewing, marking, started   (on its way)
    done, rejected, failed, cancelled, interrupted                       (the station said so)
    lost, finished                                                       (inferred: no word)

A result the station gave is never replaced. An inferred end gives way to any later news. Once
the station said ``started``, the job only ends: the red dot's states no longer replace it.

One connection, shared by the server's threads and the tracker behind a lock; WAL, with
``synchronous=FULL``: every change is on disk before it returns, because the tracker
acknowledges an event right after recording it and the station then forgets the event, so a
change a power cut could undo would lose the station's word for good. The page writes rarely,
so the cost is small. Order is the order of adding, never the clock, which on the Pi can step
back across a reboot.

A job made from the editor keeps the editor's design in ``job_designs``, by job and attempt, so
the page can open it again; only the newest ``MAX_JOB_DESIGNS`` are kept. A job's placement
never holds it: the page asks for the job list every 1.5 s, a design may be up to 1 MB, and the
list reads only plain columns. A database from before 2026-11-22 kept the design inside the
placement, under ``design``; opening the store moves any such design out. Saved designs are kept
apart, in ``designs``, at most ``MAX_DESIGNS``; pruning never touches them. Every table is made
with ``CREATE TABLE IF NOT EXISTS``, so an older database gains a new one when it is opened.
"""

from __future__ import annotations

import hashlib
import json
import secrets
import sqlite3
import threading
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

from laserstation.spool import SpoolEvent

WAITING_STAGES = ("sent", "taken", "received", "queued", "ready", "previewing", "marking")
RESULT_STAGES = frozenset({"done", "rejected", "failed", "cancelled", "interrupted"})
INFERRED_STAGES = frozenset({"lost", "finished"})
FINAL_STAGES = RESULT_STAGES | INFERRED_STAGES
STAGES = frozenset({*WAITING_STAGES, "started", *FINAL_STAGES})
DRAFT_DAYS = 7
MAX_UPLOADS = 50
"""Uploads kept, newest first: at most 5 MB each, on the SD card the station's journal uses."""
MAX_CHECKS = 100
"""Checked placements kept, newest first: a converted profile is at most 1 MB."""
MAX_DESIGNS = 100
"""Saved designs kept: at most 1 MB each. A new one is refused while this many are kept."""
MAX_PRESETS = 100
"""Custom material presets kept in the web store."""
MAX_LENSES = 30
"""Custom lens profiles kept in the web store."""
OVERRIDE_PREFIX = "override-"
"""Row id prefix for user edits to built-in ``station.toml`` presets."""
MAX_JOB_DESIGNS = 200
"""Jobs whose editor's design is kept, newest first: at most 1 MB each. Older jobs stay, without."""
_STAGE_OF_EVENT = {
    "received": "received",
    "started": "started",
    "done": "done",
    "rejected": "rejected",
    "failed": "failed",
    "cancelled": "cancelled",
    "interrupted": "interrupted",
}

_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS uploads (
    id TEXT PRIMARY KEY, name TEXT NOT NULL, created REAL NOT NULL,
    width_mm REAL NOT NULL, height_mm REAL NOT NULL,
    colours TEXT NOT NULL, default_colours TEXT NOT NULL, data BLOB NOT NULL);
CREATE TABLE IF NOT EXISTS checks (
    sha256 TEXT PRIMARY KEY, upload_id TEXT NOT NULL, created REAL NOT NULL,
    placement TEXT NOT NULL, profile BLOB NOT NULL, report TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS artwork (sha256 TEXT PRIMARY KEY, svg BLOB NOT NULL);
CREATE TABLE IF NOT EXISTS jobs (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id TEXT NOT NULL, attempt INTEGER NOT NULL,
    label TEXT NOT NULL, material TEXT NOT NULL, artwork_sha256 TEXT NOT NULL,
    created_at TEXT NOT NULL, placement TEXT NOT NULL, estimate_s REAL,
    upload_name TEXT NOT NULL, stage TEXT NOT NULL, detail TEXT NOT NULL DEFAULT '',
    cancel_asked INTEGER NOT NULL DEFAULT 0,
    UNIQUE (job_id, attempt));
CREATE TABLE IF NOT EXISTS events (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    event_id TEXT NOT NULL UNIQUE, job_id TEXT NOT NULL, attempt INTEGER NOT NULL,
    type TEXT NOT NULL, at TEXT NOT NULL, detail TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS events_job_attempt ON events (job_id, attempt, seq);
CREATE TABLE IF NOT EXISTS designs (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    id TEXT NOT NULL UNIQUE, name TEXT NOT NULL, design TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS job_designs (
    job_id TEXT NOT NULL, attempt INTEGER NOT NULL, design TEXT NOT NULL,
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    UNIQUE (job_id, attempt));
CREATE TABLE IF NOT EXISTS presets (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL UNIQUE,
    display_name TEXT NOT NULL,
    surface TEXT NOT NULL DEFAULT 'aluminium',
    note TEXT NOT NULL DEFAULT '',
    passes TEXT NOT NULL,
    calibrated INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS lenses (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL UNIQUE,
    display_name TEXT NOT NULL,
    config TEXT NOT NULL,
    updated_at TEXT NOT NULL);
"""


@dataclass(frozen=True)
class StoredLens:
    id: str
    name: str
    display_name: str
    config: dict[str, object]
    updated_at: str

    @property
    def is_override(self) -> bool:
        return self.id.startswith(OVERRIDE_PREFIX)


@dataclass(frozen=True)
class Preset:
    id: str
    name: str
    display_name: str
    surface: str
    note: str
    passes: tuple[dict[str, object], ...]
    updated_at: str
    calibrated: bool = False

    @property
    def is_override(self) -> bool:
        return self.id.startswith(OVERRIDE_PREFIX)


@dataclass(frozen=True)
class WebJob:
    job_id: str
    attempt: int
    label: str
    material: str
    artwork_sha256: str
    created_at: str
    placement: dict[str, object]
    estimate_s: float | None
    upload_name: str
    stage: str
    detail: str
    cancel_asked: bool
    events: tuple[tuple[str, str, str], ...]
    """(type, the station's time, detail) in the order the page saw them."""
    has_design: bool = False
    """Whether the editor's design is kept with the job (``WebStore.job_design``)."""

    @property
    def finished(self) -> bool:
        return self.stage in FINAL_STAGES


@dataclass(frozen=True)
class Upload:
    id: str
    name: str
    data: bytes
    width_mm: float
    height_mm: float
    colours: tuple[str, ...]
    default_colours: tuple[str, ...]


@dataclass(frozen=True)
class Check:
    sha256: str
    upload_id: str
    placement: dict[str, object]
    profile: bytes
    report: dict[str, object]


def _valid_store_id(value: str) -> bool:
    return len(value) == 16 and all(ch in "0123456789abcdef" for ch in value)


class WebStore:
    """See the module docstring."""

    def __init__(self, path: str | Path) -> None:
        self._lock = threading.Lock()
        self._db = sqlite3.connect(str(path), check_same_thread=False, isolation_level=None)
        self._db.execute("PRAGMA busy_timeout = 5000")
        self._db.execute("PRAGMA journal_mode = WAL")
        self._db.execute("PRAGMA synchronous = FULL")
        self._db.executescript(_SCHEMA)
        self._ensure_preset_columns()
        self._migrate_legacy_password()
        self._move_old_designs()
        self._ensure_store_id()

    def _ensure_store_id(self) -> None:
        row = self._db.execute("SELECT value FROM meta WHERE key = 'store_id'").fetchone()
        if row is not None and _valid_store_id(str(row[0])):
            return
        fresh = secrets.token_hex(8)
        self._db.execute("BEGIN IMMEDIATE")
        try:
            existing = self._db.execute("SELECT value FROM meta WHERE key = 'store_id'").fetchone()
            if existing is None or not _valid_store_id(str(existing[0])):
                self._db.execute(
                    "INSERT INTO meta (key, value) VALUES ('store_id', ?) "
                    "ON CONFLICT (key) DO UPDATE SET value = excluded.value",
                    (fresh,),
                )
        except BaseException:
            self._db.execute("ROLLBACK")
            raise
        self._db.execute("COMMIT")

    def store_id(self) -> str:
        """Random 16-hex-char identifier unique to this ``web.db`` instance."""
        with self._lock:
            row = self._db.execute("SELECT value FROM meta WHERE key = 'store_id'").fetchone()
        return str(row[0]) if row is not None else ""

    def _migrate_legacy_password(self) -> None:
        row = self._db.execute("SELECT value FROM meta WHERE key = 'password'").fetchone()
        if row is None:
            return
        self._db.execute("BEGIN IMMEDIATE")
        try:
            existing = self._db.execute(
                "SELECT value FROM meta WHERE key = 'password_hash'"
            ).fetchone()
            if existing is None and str(row[0]):
                self._db.execute(
                    "INSERT INTO meta (key, value) VALUES ('password_hash', ?) "
                    "ON CONFLICT (key) DO UPDATE SET value = excluded.value",
                    (str(row[0]),),
                )
                self._db.execute(
                    "INSERT INTO meta (key, value) VALUES ('auth_mode', 'password') "
                    "ON CONFLICT (key) DO UPDATE SET value = excluded.value"
                )
            self._db.execute("DELETE FROM meta WHERE key = 'password'")
        except BaseException:
            self._db.execute("ROLLBACK")
            raise
        self._db.execute("COMMIT")

    def _ensure_preset_columns(self) -> None:
        cols = {row[1] for row in self._db.execute("PRAGMA table_info(presets)").fetchall()}
        if "calibrated" not in cols:
            self._db.execute("ALTER TABLE presets ADD COLUMN calibrated INTEGER NOT NULL DEFAULT 0")

    def close(self) -> None:
        with self._lock:
            self._db.close()

    def synchronous(self) -> str:
        """How SQLite syncs commits on this connection: "off", "normal", "full" or "extra"."""
        with self._lock:
            level = self._db.execute("PRAGMA synchronous").fetchone()[0]
        return {0: "off", 1: "normal", 2: "full", 3: "extra"}.get(level, str(level))

    # -------------------------------------------------------------------- password

    def auth_mode(self) -> str:
        """Stored studio access mode: ``password``, ``none`` or ``unconfigured``."""
        with self._lock:
            rows = dict(
                self._db.execute(
                    "SELECT key, value FROM meta "
                    "WHERE key IN ('password_hash', 'password', 'auth_mode')"
                ).fetchall()
            )
        if rows.get("password_hash") or rows.get("password"):
            return "password"
        if rows.get("auth_mode") == "none":
            return "none"
        return "unconfigured"

    def set_password_hash(self, hashed: str) -> None:
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                self._db.execute(
                    "INSERT INTO meta (key, value) VALUES ('password_hash', ?) "
                    "ON CONFLICT (key) DO UPDATE SET value = excluded.value",
                    (hashed,),
                )
                self._db.execute(
                    "INSERT INTO meta (key, value) VALUES ('auth_mode', 'password') "
                    "ON CONFLICT (key) DO UPDATE SET value = excluded.value"
                )
                self._db.execute("DELETE FROM meta WHERE key = 'password'")
            except BaseException:
                self._db.execute("ROLLBACK")
                raise
            self._db.execute("COMMIT")

    def set_passwordless(self) -> None:
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                self._db.execute("DELETE FROM meta WHERE key IN ('password_hash', 'password')")
                self._db.execute(
                    "INSERT INTO meta (key, value) VALUES ('auth_mode', 'none') "
                    "ON CONFLICT (key) DO UPDATE SET value = excluded.value"
                )
            except BaseException:
                self._db.execute("ROLLBACK")
                raise
            self._db.execute("COMMIT")

    def reset_auth(self) -> None:
        fresh_id = secrets.token_hex(8)
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                self._db.execute(
                    "DELETE FROM meta WHERE key IN ('password_hash', 'password', 'auth_mode')"
                )
                self._db.execute(
                    "INSERT INTO meta (key, value) VALUES ('store_id', ?) "
                    "ON CONFLICT (key) DO UPDATE SET value = excluded.value",
                    (fresh_id,),
                )
            except BaseException:
                self._db.execute("ROLLBACK")
                raise
            self._db.execute("COMMIT")

    def password_hash(self) -> str | None:
        with self._lock:
            row = self._db.execute("SELECT value FROM meta WHERE key = 'password_hash'").fetchone()
            if row is None:
                row = self._db.execute("SELECT value FROM meta WHERE key = 'password'").fetchone()
        return None if row is None else str(row[0])

    # ------------------------------------------------------------ red preview settings

    def preview_settings(self) -> dict[str, object] | None:
        with self._lock:
            row = self._db.execute(
                "SELECT value FROM meta WHERE key = 'preview_settings'"
            ).fetchone()
        if row is None:
            return None
        try:
            loaded = json.loads(str(row[0]))
        except ValueError:
            return None
        return loaded if isinstance(loaded, dict) else None

    def set_preview_settings(self, settings: dict[str, object]) -> None:
        encoded = json.dumps(settings, ensure_ascii=True, separators=(",", ":"))
        with self._lock:
            self._db.execute(
                "INSERT INTO meta (key, value) VALUES ('preview_settings', ?) "
                "ON CONFLICT (key) DO UPDATE SET value = excluded.value",
                (encoded,),
            )

    def clear_preview_settings(self) -> None:
        with self._lock:
            self._db.execute("DELETE FROM meta WHERE key = 'preview_settings'")

    # --------------------------------------------------------------- uploads, checks

    def add_upload(
        self,
        name: str,
        data: bytes,
        *,
        width_mm: float,
        height_mm: float,
        colours: Iterable[str],
        default_colours: Iterable[str],
        now: float,
    ) -> str:
        upload_id = "u" + secrets.token_hex(8)
        with self._lock:
            self._db.execute(
                "INSERT INTO uploads VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    upload_id,
                    name,
                    now,
                    width_mm,
                    height_mm,
                    json.dumps(list(colours)),
                    json.dumps(list(default_colours)),
                    data,
                ),
            )
        return upload_id

    def get_upload(self, upload_id: str) -> Upload | None:
        with self._lock:
            row = self._db.execute(
                "SELECT id, name, data, width_mm, height_mm, colours, default_colours "
                "FROM uploads WHERE id = ?",
                (upload_id,),
            ).fetchone()
        if row is None:
            return None
        return Upload(
            id=row[0],
            name=row[1],
            data=bytes(row[2]),
            width_mm=row[3],
            height_mm=row[4],
            colours=tuple(json.loads(row[5])),
            default_colours=tuple(json.loads(row[6])),
        )

    def add_check(
        self,
        upload_id: str,
        placement: dict[str, object],
        profile: bytes,
        report: dict[str, object],
        *,
        now: float,
    ) -> str:
        """Keep a converted placement, what the page previewed; its key is the profile's hash."""
        sha256 = hashlib.sha256(profile).hexdigest()
        with self._lock:
            self._db.execute(
                "INSERT OR REPLACE INTO checks VALUES (?, ?, ?, ?, ?, ?)",
                (sha256, upload_id, now, json.dumps(placement), profile, json.dumps(report)),
            )
        return sha256

    def get_check(self, sha256: str) -> Check | None:
        with self._lock:
            row = self._db.execute(
                "SELECT sha256, upload_id, placement, profile, report FROM checks WHERE sha256 = ?",
                (sha256,),
            ).fetchone()
        if row is None:
            return None
        return Check(
            sha256=row[0],
            upload_id=row[1],
            placement=json.loads(row[2]),
            profile=bytes(row[3]),
            report=json.loads(row[4]),
        )

    def prune(self, *, now: float) -> None:
        """Forget uploads and checks older than ``DRAFT_DAYS``, and all but the newest
        ``MAX_UPLOADS`` and ``MAX_CHECKS`` by the order of adding; jobs and artwork stay."""
        before = now - DRAFT_DAYS * 86400.0
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                for table, keep in (("uploads", MAX_UPLOADS), ("checks", MAX_CHECKS)):
                    self._db.execute(
                        f"DELETE FROM {table} WHERE rowid NOT IN "
                        f"(SELECT rowid FROM {table} ORDER BY rowid DESC LIMIT ?)",
                        (keep,),
                    )
                self._db.execute("DELETE FROM uploads WHERE created < ?", (before,))
                self._db.execute("DELETE FROM checks WHERE created < ?", (before,))
            except BaseException:
                self._db.execute("ROLLBACK")
                raise
            self._db.execute("COMMIT")

    # ---------------------------------------------------------------- saved designs

    def add_design(self, name: str, design: str) -> str | None:
        """Keep a design (its JSON text) under a new id; None while ``MAX_DESIGNS`` are kept."""
        design_id = "d" + secrets.token_hex(8)
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                count = self._db.execute("SELECT COUNT(*) FROM designs").fetchone()[0]
                if count >= MAX_DESIGNS:
                    self._db.execute("ROLLBACK")
                    return None
                self._db.execute(
                    "INSERT INTO designs (id, name, design) VALUES (?, ?, ?)",
                    (design_id, name, design),
                )
            except BaseException:
                self._db.execute("ROLLBACK")
                raise
            self._db.execute("COMMIT")
        return design_id

    def designs(self) -> list[tuple[str, str, int]]:
        """Every saved design, newest first by the order of adding: (id, name, bytes)."""
        with self._lock:
            rows = self._db.execute(
                "SELECT id, name, length(CAST(design AS BLOB)) FROM designs ORDER BY seq DESC"
            ).fetchall()
        return [(row[0], row[1], row[2]) for row in rows]

    def get_design(self, design_id: str) -> tuple[str, str] | None:
        """(name, the design's JSON text), or None."""
        with self._lock:
            row = self._db.execute(
                "SELECT name, design FROM designs WHERE id = ?", (design_id,)
            ).fetchone()
        return None if row is None else (row[0], row[1])

    def update_design(
        self, design_id: str, *, name: str | None = None, design: str | None = None
    ) -> bool:
        """Rename a saved design, or put a new design in its place; False if it is not kept."""
        with self._lock:
            cursor = self._db.execute(
                "UPDATE designs SET name = coalesce(?, name), design = coalesce(?, design) "
                "WHERE id = ?",
                (name, design, design_id),
            )
        return cursor.rowcount == 1

    def delete_design(self, design_id: str) -> bool:
        with self._lock:
            cursor = self._db.execute("DELETE FROM designs WHERE id = ?", (design_id,))
        return cursor.rowcount == 1

    # --------------------------------------------------------------- material presets

    def list_presets(self) -> list[Preset]:
        with self._lock:
            rows = self._db.execute(
                "SELECT id, name, display_name, surface, note, passes, calibrated, updated_at "
                "FROM presets ORDER BY rowid ASC"
            ).fetchall()
        return [self._preset(row) for row in rows]

    def get_preset(self, preset_id: str) -> Preset | None:
        with self._lock:
            row = self._db.execute(
                "SELECT id, name, display_name, surface, note, passes, calibrated, updated_at "
                "FROM presets WHERE id = ?",
                (preset_id,),
            ).fetchone()
        return None if row is None else self._preset(row)

    def get_preset_by_name(self, name: str) -> Preset | None:
        with self._lock:
            row = self._db.execute(
                "SELECT id, name, display_name, surface, note, passes, calibrated, updated_at "
                "FROM presets WHERE name = ?",
                (name,),
            ).fetchone()
        return None if row is None else self._preset(row)

    def add_preset(
        self,
        *,
        name: str,
        display_name: str,
        surface: str,
        note: str,
        passes: Iterable[dict[str, object]],
        updated_at: str,
        calibrated: bool = False,
    ) -> Preset | None:
        preset_id = "p" + secrets.token_hex(8)
        passes_list = list(passes)
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                count = self._db.execute(
                    "SELECT COUNT(*) FROM presets WHERE id NOT LIKE ?",
                    (f"{OVERRIDE_PREFIX}%",),
                ).fetchone()[0]
                if count >= MAX_PRESETS:
                    self._db.execute("ROLLBACK")
                    return None
                self._db.execute(
                    "INSERT INTO presets "
                    "(id, name, display_name, surface, note, passes, calibrated, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        preset_id,
                        name,
                        display_name,
                        surface,
                        note,
                        json.dumps(passes_list, ensure_ascii=True, separators=(",", ":")),
                        int(bool(calibrated)),
                        updated_at,
                    ),
                )
            except sqlite3.IntegrityError:
                self._db.execute("ROLLBACK")
                raise ValueError(f"A preset named {name!r} already exists.") from None
            except BaseException:
                self._db.execute("ROLLBACK")
                raise
            self._db.execute("COMMIT")
        return Preset(
            id=preset_id,
            name=name,
            display_name=display_name,
            surface=surface,
            note=note,
            passes=tuple(passes_list),
            updated_at=updated_at,
            calibrated=bool(calibrated),
        )

    def update_preset(
        self,
        preset_id: str,
        *,
        display_name: str,
        surface: str,
        note: str,
        passes: Iterable[dict[str, object]],
        updated_at: str,
        calibrated: bool | None = None,
    ) -> Preset | None:
        passes_list = list(passes)
        with self._lock:
            cursor = self._db.execute(
                "UPDATE presets SET display_name = ?, surface = ?, note = ?, passes = ?, "
                "calibrated = coalesce(?, calibrated), updated_at = ? "
                "WHERE id = ? AND id NOT LIKE ?",
                (
                    display_name,
                    surface,
                    note,
                    json.dumps(passes_list, ensure_ascii=True, separators=(",", ":")),
                    None if calibrated is None else int(bool(calibrated)),
                    updated_at,
                    preset_id,
                    f"{OVERRIDE_PREFIX}%",
                ),
            )
            if cursor.rowcount != 1:
                return None
            row = self._db.execute(
                "SELECT id, name, display_name, surface, note, passes, calibrated, updated_at "
                "FROM presets WHERE id = ?",
                (preset_id,),
            ).fetchone()
        return None if row is None else self._preset(row)

    def upsert_builtin_override(
        self,
        *,
        name: str,
        display_name: str,
        surface: str,
        note: str,
        passes: Iterable[dict[str, object]],
        calibrated: bool,
        updated_at: str,
    ) -> Preset:
        preset_id = f"{OVERRIDE_PREFIX}{name}"
        passes_list = list(passes)
        with self._lock:
            self._db.execute(
                "INSERT INTO presets "
                "(id, name, display_name, surface, note, passes, calibrated, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(id) DO UPDATE SET "
                "display_name = excluded.display_name, "
                "surface = excluded.surface, "
                "note = excluded.note, "
                "passes = excluded.passes, "
                "calibrated = excluded.calibrated, "
                "updated_at = excluded.updated_at",
                (
                    preset_id,
                    name,
                    display_name,
                    surface,
                    note,
                    json.dumps(passes_list, ensure_ascii=True, separators=(",", ":")),
                    int(bool(calibrated)),
                    updated_at,
                ),
            )
        return Preset(
            id=preset_id,
            name=name,
            display_name=display_name,
            surface=surface,
            note=note,
            passes=tuple(passes_list),
            updated_at=updated_at,
            calibrated=bool(calibrated),
        )

    def delete_builtin_override(self, name: str) -> bool:
        with self._lock:
            cursor = self._db.execute(
                "DELETE FROM presets WHERE id = ?", (f"{OVERRIDE_PREFIX}{name}",)
            )
        return cursor.rowcount == 1

    def delete_preset(self, preset_id: str) -> bool:
        with self._lock:
            cursor = self._db.execute(
                "DELETE FROM presets WHERE id = ? AND id NOT LIKE ?",
                (preset_id, f"{OVERRIDE_PREFIX}%"),
            )
        return cursor.rowcount == 1

    @staticmethod
    def _preset(row: tuple) -> Preset:
        return Preset(
            id=str(row[0]),
            name=str(row[1]),
            display_name=str(row[2]),
            surface=str(row[3]),
            note=str(row[4]),
            passes=tuple(json.loads(row[5])),
            calibrated=bool(row[6]),
            updated_at=str(row[7]),
        )

    # ----------------------------------------------------------------------- lenses

    def active_lens_id(self) -> str | None:
        with self._lock:
            row = self._db.execute("SELECT value FROM meta WHERE key = 'active_lens_id'").fetchone()
        return str(row[0]) if row is not None and row[0] else None

    def set_active_lens_id(self, lens_id: str | None) -> None:
        with self._lock:
            if lens_id is None:
                self._db.execute("DELETE FROM meta WHERE key = 'active_lens_id'")
            else:
                self._db.execute(
                    "INSERT OR REPLACE INTO meta (key, value) VALUES ('active_lens_id', ?)",
                    (lens_id,),
                )

    def list_lenses(self) -> list[StoredLens]:
        with self._lock:
            rows = self._db.execute(
                "SELECT id, name, display_name, config, updated_at FROM lenses "
                "ORDER BY display_name COLLATE NOCASE, name"
            ).fetchall()
        return [self._lens(row) for row in rows]

    def get_lens_by_name(self, name: str) -> StoredLens | None:
        with self._lock:
            row = self._db.execute(
                "SELECT id, name, display_name, config, updated_at FROM lenses WHERE name = ?",
                (name,),
            ).fetchone()
        return None if row is None else self._lens(row)

    def upsert_lens(
        self,
        *,
        name: str,
        display_name: str,
        config: dict[str, object],
        updated_at: str,
        is_override: bool,
    ) -> StoredLens | None:
        encoded = json.dumps(config, ensure_ascii=True, separators=(",", ":"))
        with self._lock:
            existing = self._db.execute("SELECT id FROM lenses WHERE name = ?", (name,)).fetchone()
            if existing is not None:
                lens_id = str(existing[0])
                self._db.execute(
                    "UPDATE lenses SET display_name = ?, config = ?, updated_at = ? WHERE name = ?",
                    (display_name, encoded, updated_at, name),
                )
            else:
                if not is_override:
                    count = self._db.execute(
                        "SELECT COUNT(*) FROM lenses WHERE id NOT LIKE ?",
                        (f"{OVERRIDE_PREFIX}%",),
                    ).fetchone()[0]
                    if count >= MAX_LENSES:
                        return None
                lens_id = f"{OVERRIDE_PREFIX}{name}" if is_override else f"l{secrets.token_hex(8)}"
                self._db.execute(
                    "INSERT INTO lenses (id, name, display_name, config, updated_at) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (lens_id, name, display_name, encoded, updated_at),
                )
        return StoredLens(
            id=lens_id,
            name=name,
            display_name=display_name,
            config=dict(config),
            updated_at=updated_at,
        )

    def delete_lens_override(self, name: str) -> bool:
        with self._lock:
            cursor = self._db.execute(
                "DELETE FROM lenses WHERE id = ?", (f"{OVERRIDE_PREFIX}{name}",)
            )
        return cursor.rowcount == 1

    def delete_custom_lens(self, name: str) -> bool:
        with self._lock:
            cursor = self._db.execute(
                "DELETE FROM lenses WHERE name = ? AND id NOT LIKE ?",
                (name, f"{OVERRIDE_PREFIX}%"),
            )
        return cursor.rowcount == 1

    @staticmethod
    def _lens(row: tuple) -> StoredLens:
        return StoredLens(
            id=str(row[0]),
            name=str(row[1]),
            display_name=str(row[2]),
            config=dict(json.loads(row[3])),
            updated_at=str(row[4]),
        )

    # ------------------------------------------------------------------------- jobs

    def add_job(
        self,
        job_id: str,
        attempt: int,
        *,
        label: str,
        material: str,
        artwork: bytes,
        placement: dict[str, object],
        estimate_s: float | None,
        upload_name: str,
        created_at: str,
        design: dict[str, object] | None = None,
    ) -> WebJob:
        """Keep a job the page sent, and the editor's design it was made from, if any."""
        sha256 = hashlib.sha256(artwork).hexdigest()
        placement = {k: v for k, v in placement.items() if k != "design"}
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                self._db.execute("INSERT OR IGNORE INTO artwork VALUES (?, ?)", (sha256, artwork))
                self._db.execute(
                    "INSERT INTO jobs (job_id, attempt, label, material, artwork_sha256, "
                    "created_at, placement, estimate_s, upload_name, stage) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'sent')",
                    (
                        job_id,
                        attempt,
                        label,
                        material,
                        sha256,
                        created_at,
                        json.dumps(placement),
                        estimate_s,
                        upload_name,
                    ),
                )
                if design is not None:
                    self._db.execute(
                        "INSERT INTO job_designs (job_id, attempt, design) VALUES (?, ?, ?)",
                        (job_id, attempt, json.dumps(design, separators=(",", ":"))),
                    )
                    self._keep_newest_job_designs()
                early = self._db.execute(
                    "SELECT type, detail FROM events WHERE job_id = ? AND attempt = ? ORDER BY seq",
                    (job_id, attempt),
                ).fetchall()
                for ev_type, ev_detail in early:
                    stage = _STAGE_OF_EVENT.get(ev_type)
                    if stage is not None:
                        self._set_stage(
                            job_id, attempt, stage, ev_detail if stage in RESULT_STAGES else ""
                        )
            except BaseException:
                self._db.execute("ROLLBACK")
                raise
            self._db.execute("COMMIT")
        job = self.get_job(job_id, attempt)
        assert job is not None
        return job

    def get_job(self, job_id: str, attempt: int) -> WebJob | None:
        with self._lock:
            row = self._db.execute(
                f"SELECT {_JOB_COLUMNS} FROM jobs WHERE job_id = ? AND attempt = ?",
                (job_id, attempt),
            ).fetchone()
            return None if row is None else self._job(row)

    def job_design(self, job_id: str, attempt: int) -> dict[str, object] | None:
        """The editor's design kept with a job, or None."""
        with self._lock:
            row = self._db.execute(
                "SELECT design FROM job_designs WHERE job_id = ? AND attempt = ?",
                (job_id, attempt),
            ).fetchone()
        design = json.loads(row[0]) if row is not None else None
        return design if isinstance(design, dict) else None

    def jobs(self, limit: int = 100) -> list[WebJob]:
        """The newest ``limit`` jobs, newest first, in the order they were added."""
        with self._lock:
            rows = self._db.execute(
                f"SELECT {_JOB_COLUMNS} FROM jobs ORDER BY seq DESC LIMIT ?", (limit,)
            ).fetchall()
            return self._jobs_from_rows(rows)

    def jobs_in(self, stages: Iterable[str]) -> list[WebJob]:
        wanted = sorted(set(stages))
        if not wanted:
            return []
        marks = ", ".join("?" for _ in wanted)
        with self._lock:
            rows = self._db.execute(
                f"SELECT {_JOB_COLUMNS} FROM jobs WHERE stage IN ({marks}) ORDER BY seq",
                wanted,
            ).fetchall()
            return self._jobs_from_rows(rows)

    def attempts(self, job_id: str) -> list[int]:
        with self._lock:
            rows = self._db.execute(
                "SELECT attempt FROM jobs WHERE job_id = ? ORDER BY attempt", (job_id,)
            ).fetchall()
        return [row[0] for row in rows]

    def artwork(self, sha256: str) -> bytes | None:
        with self._lock:
            row = self._db.execute("SELECT svg FROM artwork WHERE sha256 = ?", (sha256,)).fetchone()
        return None if row is None else bytes(row[0])

    def mark_cancel_asked(self, job_id: str, attempt: int) -> None:
        with self._lock:
            self._db.execute(
                "UPDATE jobs SET cancel_asked = 1 WHERE job_id = ? AND attempt = ?",
                (job_id, attempt),
            )

    def set_stage(self, job_id: str, attempt: int, stage: str, detail: str = "") -> bool:
        """Move a job to ``stage`` unless the rules in the module docstring forbid it.
        Returns whether it moved."""
        if stage not in STAGES:
            raise ValueError(f"{stage!r} is not a stage.")
        with self._lock:
            return self._set_stage(job_id, attempt, stage, detail)

    def record_event(self, event: SpoolEvent) -> bool:
        """Keep one of the station's events and move its job, in one transaction. False if
        the event was already kept. An event for a job the page does not know is kept too."""
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                cursor = self._db.execute(
                    "INSERT OR IGNORE INTO events (event_id, job_id, attempt, type, at, detail) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (
                        event.event_id,
                        event.job_id,
                        event.attempt,
                        event.type,
                        event.at,
                        event.detail,
                    ),
                )
                added = cursor.rowcount == 1
                stage = _STAGE_OF_EVENT.get(event.type)
                if added and stage is not None:
                    detail = event.detail if stage in RESULT_STAGES else ""
                    self._set_stage(event.job_id, event.attempt, stage, detail)
            except BaseException:
                self._db.execute("ROLLBACK")
                raise
            self._db.execute("COMMIT")
        return added

    # ---------------------------------------------------------------------- helpers

    def _move_old_designs(self) -> None:
        """Move designs an older database kept inside a job's placement into ``job_designs``.
        A placement that is not valid JSON is left as it is."""
        kind = (
            "CASE WHEN instr(placement, '\"design\"') > 0 AND json_valid(placement) "
            "THEN json_type(placement, '$.design') END"
        )
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                self._db.execute(
                    "INSERT OR IGNORE INTO job_designs (job_id, attempt, design) "
                    "SELECT job_id, attempt, json_extract(placement, '$.design') FROM jobs "
                    f"WHERE {kind} = 'object' ORDER BY seq"
                )
                cursor = self._db.execute(
                    "UPDATE jobs SET placement = json_remove(placement, '$.design') "
                    f"WHERE {kind} IS NOT NULL"
                )
                if cursor.rowcount:
                    self._keep_newest_job_designs()
            except BaseException:
                self._db.execute("ROLLBACK")
                raise
            self._db.execute("COMMIT")

    def _keep_newest_job_designs(self) -> None:
        self._db.execute(
            "DELETE FROM job_designs WHERE seq NOT IN "
            "(SELECT seq FROM job_designs ORDER BY seq DESC LIMIT ?)",
            (MAX_JOB_DESIGNS,),
        )

    def _set_stage(self, job_id: str, attempt: int, stage: str, detail: str) -> bool:
        row = self._db.execute(
            "SELECT stage FROM jobs WHERE job_id = ? AND attempt = ?", (job_id, attempt)
        ).fetchone()
        if row is None:
            return False
        current = row[0]
        if current in RESULT_STAGES:
            return False
        if current == "started" and stage in WAITING_STAGES:
            return False
        if current == stage and stage not in FINAL_STAGES:
            return False
        self._db.execute(
            "UPDATE jobs SET stage = ?, detail = ? WHERE job_id = ? AND attempt = ?",
            (stage, detail, job_id, attempt),
        )
        return True

    def _job(self, row: tuple, events: list[tuple[str, str, str]] | None = None) -> WebJob:
        if events is None:
            found = self._db.execute(
                "SELECT type, at, detail FROM events WHERE job_id = ? AND attempt = ? ORDER BY seq",
                (row[0], row[1]),
            ).fetchall()
            events = [(e[0], e[1], e[2]) for e in found]
        return WebJob(
            job_id=row[0],
            attempt=row[1],
            label=row[2],
            material=row[3],
            artwork_sha256=row[4],
            created_at=row[5],
            placement=json.loads(row[6]),
            estimate_s=row[7],
            upload_name=row[8],
            stage=row[9],
            detail=row[10],
            cancel_asked=bool(row[11]),
            events=tuple(events),
            has_design=bool(row[12]),
        )

    def _jobs_from_rows(self, rows: list[tuple]) -> list[WebJob]:
        if not rows:
            return []
        job_ids = list(dict.fromkeys(row[0] for row in rows))
        by_pair: dict[tuple[str, int], list[tuple[str, str, str]]] = {}
        for offset in range(0, len(job_ids), 500):
            batch = job_ids[offset : offset + 500]
            marks = ", ".join("?" for _ in batch)
            found = self._db.execute(
                "SELECT job_id, attempt, type, at, detail FROM events "
                f"WHERE job_id IN ({marks}) ORDER BY seq",
                batch,
            ).fetchall()
            for job_id, attempt, ev_type, at, detail in found:
                by_pair.setdefault((job_id, attempt), []).append((ev_type, at, detail))
        return [self._job(row, by_pair.get((row[0], row[1]), [])) for row in rows]


_JOB_COLUMNS = (
    "job_id, attempt, label, material, artwork_sha256, created_at, placement, "
    "estimate_s, upload_name, stage, detail, cancel_asked, "
    "EXISTS (SELECT 1 FROM job_designs d "
    "WHERE d.job_id = jobs.job_id AND d.attempt = jobs.attempt)"
)
"""A job's columns, and whether its design is kept (the design itself is not read)."""
