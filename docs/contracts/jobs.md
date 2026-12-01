# Contract: `laserstation.jobs`, `laserstation.spool`, `laserstation.net`

> Written 2026-11-15 by Claude. This replaces the `jobs` and `net` sections of `../module-contracts.md`, which were written before the research and assumed one process. The conventions at the top of that file still apply. Shared types are in `station/src/laserstation/model.py`.
>
> **Amended 2026-11-16 to match the code as built** (review finding D6 of the spool and journal review): the builders, two attackers, the fixer and the confirmation of the spool, the sync client and the journal; the planner's builder, attacker and fixer; the worker's builder and the station layer's fixer. Where the code chose differently, this file says what it does, with the reason in one sentence. Promises nobody built are kept and marked **Not as built**.

## Two services, one folder between them

The station runs as two system services so that "nothing from the network reaches the laser" is enforced by the operating system and not only by our code (research report 10, rule R23):

| Service | Unix user | Can | Cannot |
|---|---|---|---|
| **fetcher** (`laserstation.fetchd`) | `laserfetch` | Reach the internet. Read and write the spool folder | Open the laser's USB device or GPIO. Read the station's database |
| **station** (`laserstation.stationd`) | `laser` | Open the laser's USB device and GPIO. Read and write the spool folder and its own database | Use the network at all: systemd forbids it IP sockets (`RestrictAddressFamilies=AF_UNIX AF_NETLINK`) and IP traffic (`IPAddressDeny=any`). Not `PrivateNetwork=yes`: tested on the Pi, that hides USB plug events from libusb (research note 12) |

They exchange small files in the spool folder and nothing else. Whatever the fetcher writes is untrusted input to the station.

## `laserstation.spool`

**May import:** `model`, `errors`, standard library. Used by both services.

```
<spool>/inbox/    <job_id>.<attempt>.job.json      fetcher → station
<spool>/cancel/   <job_id>.<attempt>.cancel        fetcher → station   (empty file)
<spool>/rejects/  <job_id>.<attempt>.reject.json   fetcher → station   ({"reason": "..."}: a job the fetcher could not pass on)
<spool>/acks/     <event_id>.ack                   fetcher → station   (empty file)
<spool>/outbox/   <event_id>.event.json            station → fetcher
<spool>/state/    status.json                      station → fetcher
```

```python
@dataclass(frozen=True)
class SpoolJob:
    job_id: str; attempt: int; kind: str; label: str; order_ref: str; material: str
    artwork_sha256: str; artwork_svg: bytes

@dataclass(frozen=True)
class SpoolEvent:
    event_id: str; job_id: str; attempt: int; type: str; at: str; detail: str

@dataclass(frozen=True)
class SpoolStatus:
    station: dict[str, object]                 # the "station" block of the device API
    have: tuple[tuple[str, int, str], ...]     # (job_id, attempt, state)
    written_at: str

class Spool:
    def __init__(self, root: str | os.PathLike[str]) -> None
    def ensure_layout(self) -> None

    # fetcher side
    def write_job(self, job: SpoolJob) -> bool               # False if that file is already there
    def write_cancel(self, job_id: str, attempt: int) -> None
    def write_reject(self, job_id: str, attempt: int, reason: str) -> None
    def write_ack(self, event_id: str) -> None
    def read_events(self, limit: int = 50) -> list[SpoolEvent]
    def read_status(self) -> SpoolStatus | None

    # station side
    def take_jobs(self) -> list[tuple[SpoolJob | None, str, Path]]   # (job or None, problem, path), oldest first
    def take_cancels(self) -> list[tuple[str, int, Path]]
    def take_rejects(self) -> list[tuple[str, int, str, Path]]       # (job_id, attempt, reason, path)
    def take_acks(self) -> list[tuple[str, Path]]
    def write_event(self, event: SpoolEvent) -> None          # idempotent
    def remove_event(self, event_id: str) -> None
    def write_status(self, status: SpoolStatus) -> None
    def discard(self, path: Path) -> None
```

- Every write is: a temporary file whose name starts with a dot, in the same folder, flushed and fsynced, then `os.replace`. Readers ignore names that start with a dot.
- Names are built only from validated parts: `job_id` matches `[A-Za-z0-9_-]{1,64}`, `attempt` is 1..9999, `event_id` is 32 lowercase hex characters. A reader ignores (and the station removes) any file whose name does not parse back to exactly those parts, so a name can never walk out of the folder.
- `take_jobs` reads at most 20 files per call and never more than 1.5 MB from any one. A file that is too big, is not valid JSON, has a key missing or extra, has a wrong type, or whose name disagrees with its content comes back as `(None, "<plain reason>", path)` so the station can log it and delete it.
- Nothing here interprets artwork. Validation of the SVG is the station's job.
- Works on Windows too (tests), without relying on POSIX permissions.

As built:
- **The `take_*` methods remove nothing.** The station calls `discard(path)` for every entry it was given, good or bad, once it has dealt with it. `take_cancels`, `take_rejects` and `take_acks` return at most 200 entries per call. A reject that cannot be read still comes back, with the fixed reason "The fetcher could not pass this job on, and its reason could not be read.", because its name identifies the job and the backend needs an answer.
- **Publishing.** `write_job`, `write_cancel`, `write_reject` and `write_ack` publish with `os.link` on POSIX (`os.rename` on Windows), which never replace a file, so of two racing writers exactly one publishes; the spool on the Pi therefore needs a file system with hard links (ext4 has them). `write_event` and `write_status` still use `os.replace`. Re-sent cancels, rejects and acks leave the existing file, and its place in the order, alone.
- **One word per pair.** `write_job` returns False while a reject for the same pair waits, and `write_reject` writes nothing while that pair's job file waits.
- **Order.** "Oldest first" is a writer-stamped modification time, `max(now, newest file present + 1 ms)`, sorted by (time, name), so a clock that steps back cannot reorder files; directory order is never used. This needs timestamps of 1 ms or finer (ext4 and NTFS).
- **Hostile folders.** The station removes at most 100 junk entries per folder per call, and dot-files older than 10 minutes; the fetcher deletes nothing. A planted folder is removed without following links (on Linux through folder handles). Symlinks, FIFOs and devices are unlinked and never opened. No spool folder that is itself a link is read or swept. `discard` and `remove_event` never raise for what is on disk. Writers raise `ValueError` for bad arguments, `FileNotFoundError` for a missing folder and `OSError` for other disk trouble; the station catches `OSError` and shows STATION_ERROR.
- **New:** `Spool.waiting(folder) -> int` counts the valid-named files in `inbox`, `cancel`, `rejects` or `acks`, removing nothing; the sync client uses it for its caps.
- `ensure_layout` must not be relied on in production: the spool's top folder is mode 0750 (`deploy/laser-station.tmpfiles.conf`), so neither service can rename the six folders, and they are made at boot.
- Files are created 0o660 (0o640 under systemd's umask).

**Not as built:** a fetcher that floods a folder with valid-named files slows every call, because each call lists the whole folder (S4, deferred); the real bound is a quota or a small partition for the spool, which is not set up. The POSIX-only paths (hard-link publishing, removal through folder handles, FIFOs and links) ran only as plain scripts in WSL, never under pytest on Linux or on the Pi.

## `laserstation.net` (fetcher only)

**May import:** `model`, `errors`, `spool`, standard library (`urllib`, `json`, `ssl`). It must not import `lmc`, `interlock`, `jobs`, `geometry` or `ui`, and a test enforces that.

```python
@dataclass(frozen=True)
class BackendConfig:
    base_url: str               # https://… ; http:// is accepted only for localhost and 127.0.0.1
    token: str
    station_id: str = "garage"
    timeout_s: float = 15.0
    poll_s: float = 60.0

@dataclass(frozen=True)
class SyncResult:
    jobs_written: int; cancels_written: int; acks_written: int; events_sent: int
    poll_after_s: float

class SyncClient:
    def __init__(self, config: BackendConfig, spool: Spool, *, version: str,
                 opener: Callable[..., Any] | None = None) -> None
    def sync_once(self) -> SyncResult          # raises BackendError

def run_fetcher(config: BackendConfig, spool: Spool, *, stop: threading.Event) -> None
```

- `sync_once` implements the station side of `docs/device-api.md` exactly: one `POST {base_url}/api/device/v1/sync` with the three headers, a body built from the spool's status file (or a station block saying `"mode": "unknown"` when that file is missing or older than two minutes) and up to 50 outbox events.
- On `200`: each job in the answer is checked for shape and limits only (types, lengths, the id and material patterns, that `artwork.svg` is ASCII and at most 1,000,000 bytes, that `artwork.sha256` is 64 hex characters) and written to the inbox. A malformed job whose id and attempt can still be read becomes a reject file with the reason, so the station can answer the backend; one whose id or attempt cannot be read is logged and skipped. Each cancel becomes a cancel file. Each acknowledged event id becomes an ack file. Unknown keys in the answer are ignored.
- The request body stays under 60 KB: at most 50 events and 200 `have` entries, and fewer events if they would not fit. After a `400` or `413` the next request carries half as many events, down to one; a success restores the full batch.
- Any network error, timeout, non-200 status, answer over 5 MB or malformed JSON raises `BackendError` and writes nothing. TLS certificates are verified against the system store. Redirects are refused. The token is sent only in the `Authorization` header and never logged.
- `poll_after_s` is clamped to 15..3600.
- `run_fetcher` loops until `stop` is set: sync, then wait `poll_after_s`, waking early (after at most 2 s) when a new outbox event appears. On `BackendError` it backs off from 2 s to 5 minutes with jitter, and for 401 and 403 waits 5 minutes. It never exits on an error.

As built:
- **Error with a status.** `errors.BackendError` has no status code, so `net.client` defines `BackendHttpError(BackendError)` with `.status` and `.from_backend` (False when the body is not the Worker's own `{"error"}` JSON, which is how a proxy or WAF block before the backend shows; it is logged with its response trace header). A `400` waits the normal interval, as the device API says; `413`, `429`, `5xx` and network errors back off.
- **One job per answer.** The client looks at up to 10 job items per answer, so malformed ones still become rejects, but writes at most **one** well-formed job, as the device API says, and at most 200 cancels. It writes no new job while the inbox holds 20 job files, no new cancels while 200 wait and no new rejects while 200 wait. What it skips waits for the backend to send it again.
- **Read order:** the status file first, then the outbox (a test enforces it). The status file's age comes from its modification time (both services share one clock); the client reads it through the spool's private root, because the spool has no public accessor yet.
- **A stale status file** (over 2 minutes old) still sends that file's last `have` with `mode: "unknown"`; `have` is empty only when the file is missing or unusable, because an empty list would read to the backend as "the station lost every job". The unknown block sends `laser_connected: false` and `queue_length: 0`, because the backend's types require a boolean and a number.
- **The answer.** A top-level answer missing `ack_event_ids`, `jobs`, `cancel` or `poll_after_s`, or with any of them of the wrong type, is a `BackendError` and writes nothing. Acks are written only for event ids this request carried. Integers of more than 15 digits never count as an id, attempt or count; `poll_after_s` is clamped including infinities; `NaN` and `Infinity` literals are refused.
- **The deadline.** The whole exchange, from connecting to the last byte, ends at 4 × `timeout_s` (60 s at defaults), so a backend that trickles bytes cannot hold the fetcher. **Not covered:** the name lookup, which the standard library cannot time out, and the TCP connect, bounded only by `timeout_s` for each address tried.
- Proxies from the environment are ignored. The request carries `User-Agent: laser-station/<version>`.
- Signatures gained keyword-only, defaulted arguments: `SyncClient(..., wall_clock=)`, `SyncClient.seen_event_ids`, `SyncResult.rejects_written`, and `run_fetcher(..., version=, client=, clock=, sleep=, rand=)`.

**Not as built:** a hostile backend can still feed about one job every 2 to 3 s (the early wake after an outbox event), and the station keeps every artwork; see the store below.

## `laserstation.jobs` (station only)

**May import:** `model`, `errors`, `geometry`, `lmc.compiler` (inside the worker only), standard library.

### `store.py`: the journal

```python
@dataclass(frozen=True)
class OutboxEvent:
    event_id: str; job_id: str; attempt: int; type: str; at: str; detail: str

class JobStore:
    def __init__(self, path: str | os.PathLike[str], *, clock=None,
                 write_wait_s: float = 30.0) -> None  # ":memory:" allowed in tests; clock, write_wait_s: as built
    def close(self) -> None
    def writes_wait_at_most(self, seconds: float) -> ContextManager[None]          # as built 2026-11-18

    def add_job(self, job: Job, artwork_svg: bytes, *, test_spec: str | None = None) -> bool
    def add_rejected(self, job_id: str, attempt: int, *, label: str, order_ref: str, material: str,
                     detail: str, kind: str = "order") -> bool                  # kind: as built
    def get_job(self, job_id: str, attempt: int) -> Job | None
    def get_artwork(self, sha256: str) -> bytes
    def get_test_spec(self, job_id: str, attempt: int) -> str | None
    def list_jobs(self, states: Iterable[JobState] | None = None) -> list[Job]     # oldest first
    def next_queued(self) -> Job | None
    def transition(self, job_id: str, attempt: int, to: JobState, detail: str = "") -> Job
    def mark_started(self, job_id: str, attempt: int) -> None
    def recover_after_restart(self) -> list[Job]

    def unfinished_for_backend(self) -> list[Job]
    def pending_events(self, limit: int = 200) -> list[OutboxEvent]
    def ack_event(self, event_id: str) -> bool
    def repeat_final_event(self, job_id: str, attempt: int) -> bool
    def add_orphan_event(self, job_id: str, attempt: int, type: str, detail: str) -> None

    def audit(self, kind: str, **fields: object) -> None
    def recent_audit(self, limit: int = 100) -> list[dict[str, object]]
    def put_command(self, name: str, **args: object) -> int
    def take_commands(self, *, limit: int | None = None) -> list[tuple[int, str, dict[str, object] | None]]
```

As built, `take_commands` takes at most `limit` rows (a `limit` under 1 is a `StoreError`) and decodes each row on its own: a row whose arguments are not a JSON object comes back with `None`, and the rows around it are not lost (until review one bad row lost every command taken with it). **Not as built:** `commands.take_commands` in the station still uses its own workaround through the store's private `_write()`; it should call `store.take_commands(limit=...)` and treat `None` as an unreadable command.

- One SQLite file, WAL mode, `synchronous=FULL`, `foreign_keys=ON`. Usable from several threads of the station and from the `laserctl` process at the same time: one connection per thread, every write in a transaction. A write waits for another writer as "Waiting for another writer" below says.
- A job is identified by `(id, attempt)`. `add_job` returns False and changes nothing if that pair is already known, in any state. It checks that the artwork's SHA-256 equals `job.artwork_sha256` (`StoreError` otherwise), stores the artwork, and writes a `received` event. A job is added as QUEUED.
- `add_rejected` records a job that failed a check as REJECTED, with no artwork, and writes a `rejected` event carrying `detail`. It returns False and changes nothing if the pair is already known.
- **Events are only for the backend.** A job whose `source` is `"local"` never gets an outbox event, whatever happens to it, and is never in `unfinished_for_backend()`.
- `transition` allows exactly these moves and raises `StoreError` for any other. Each is one transaction that also writes the event shown (for backend jobs).

| From | To | Event |
|---|---|---|
| QUEUED | READY | none |
| READY | QUEUED | none |
| READY | PREVIEWING | none |
| PREVIEWING | READY | none |
| PREVIEWING | MARKING | none. This is the durable record that the blank may now be marked. It is written when the operator's hold begins |
| MARKING | PREVIEWING | none. Allowed only while `mark_started` has not been called for this job: the hold was let go, or the start was refused, and nothing was sent |
| MARKING | DONE | `done` |
| MARKING | INTERRUPTED | `interrupted` |
| QUEUED, READY, PREVIEWING | CANCELLED | `cancelled` |
| QUEUED, READY, PREVIEWING | FAILED | `failed` |

- **The write to MARKING is on disk before `transition` returns.** Emission starts only afterwards, so a crash at any later moment leaves a record that the blank may be marked.
- `mark_started` records that emission was confirmed and writes the `started` event. After it, MARKING can only become DONE or INTERRUPTED.
- `recover_after_restart`, called once at start-up: READY and PREVIEWING jobs go back to QUEUED; MARKING jobs become INTERRUPTED, with the detail "The station restarted while this job was being engraved." if `mark_started` had been called, and "The station restarted just as this job was about to be engraved. Check the blank." if not. Returns what it changed.
- `repeat_final_event` writes the final event of a finished backend job again, with a new event id, and returns True; False if the job is unknown or not finished. (The backend offered a job the station had already finished.)
- `add_orphan_event` writes an event for a pair the station has no job for. (A cancel arrived for a job that was never delivered: the answer is a `cancelled` event.) At most one unacknowledged orphan event per pair and type.
- `next_queued` is the oldest QUEUED job by arrival order, never by clock time.
- Events stay until acknowledged. Acknowledged events older than 30 days, and audit rows beyond the newest 20,000, are pruned when the store opens.
- `audit` never raises into its caller: on failure it logs and returns.

As built (each the safer choice where this file was silent):
- **A pair answered with an orphan event counts as known:** `add_job` and `add_rejected` return False for it, and `repeat_final_event` answers it again. Why: a cancel can be handled before its own job file, and the job must then never be queued and engraved. Such orphan events are therefore never pruned. The supervisor calls `repeat_final_event` whenever `add_job` or `add_rejected` returns False, even when `get_job` returns nothing.
- `add_orphan_event` raises `StoreError` for a pair that has a job row, and accepts only `cancelled`, `rejected` and `failed`, so a false "cancelled" for a job being engraved can never be sent.
- `repeat_final_event` writes nothing new while an unacknowledged event of the same type for that pair waits, and returns False for local jobs.
- `mark_started` raises `StoreError` for an unknown job or one not in MARKING; a second call for a job already started only logs a warning.
- `recover_after_restart` also deletes every waiting command, so a `laserctl arm` typed while the station was down cannot arm it after the restart. It raises `StoreError` and changes nothing if any job has an unknown state.
- `transition` writes its detail on every move, so a move without one clears it. Details are cut to 500 characters, the device API's limit.
- Identifiers are checked for every job, local ones too (`job_id` as in the spool, `attempt` 1 to 9999). A `test_spec` is accepted only on a local job of kind `test`. `ack_event` returns True only when the event was waiting.
- **Opening:** a journal that is not readable and writable, or one with a `-wal` or `-shm` file beside it that is not, is refused before SQLite opens anything, with `StoreError` `READ_ONLY` ("The job database cannot be written: make its file, and any -wal and -shm file beside it, writable by the station's user."), so a refused open never leaves a read-only `-wal` or `-shm` behind and a leftover one is named, never deleted (added 2026-11-17; the file modes SQLite gives on Linux were not seen there); an existing journal under 512 bytes is refused; a missing journal whose `-wal` file is still there is refused; a new journal is built whole under a temporary name and published with link or rename, and its creation is logged as a warning; `PRAGMA quick_check` runs at every open (not timed on the Pi); `get_artwork` checks the bytes' SHA-256; an unknown state, source or kind raises `StoreError` on every read. Each `StoreError` is one sentence.
- **Waiting for another writer** (as built 2026-11-18; until then SQLite's 5 s `busy_timeout`). A write asks for SQLite's write lock (`BEGIN IMMEDIATE`) again every millisecond until `write_wait_s` has passed (30 s unless the store is made with another), then raises `StoreError` `BUSY`: "The job database was busy with another write for too long, so nothing was changed." Opening a store waits the same way, `write_wait_s` in all for its own writes (bringing the schema up to date, pruning), so that `laserctl` can bound the whole of sending a command (`station.md`, `laserctl`: 2 s). A store that has met another writer in the last 10 s pauses 3 ms after each of its writes before the next, so that the other, asking every millisecond, gets in; a store writing back to back would otherwise take the lock again before anyone else could ask. A store alone never pauses. All the waiting comes before anything is read or written, so a write that gives up has changed nothing and a write that waited is written once. Inside `writes_wait_at_most(seconds)` this thread's writes stop waiting once `seconds` have passed since the block began, and each then tries once, at once, without the pause; the station wraps every pass of its supervisor in it (`station.md`, "Waiting on the journal"). Reads keep the 5 s busy timeout; in WAL mode a read does not wait for a writer. A write that waited 1 s or more is logged. Why: on the Pi's SD card one synced commit can take seconds, and SQLite's own wait asks ever more rarely (at last every 100 ms) and in no order, so a writer writing back to back kept another out for over 5 s; two tests failed that way, "database is locked", in the Pi's overnight suite of 2026-11-18. Checked on the dev PC with every commit slowed to 20 and 50 ms, as the Pi's card may take; not yet run on the Pi.
- WAL mode makes `station.db-wal` and `-shm` beside the journal, so `laserctl` must run as the station's user, never as root, and the state folder must be writable by that user.
- The marker `state_dir/journal-created` is kept by `stationd`, not by the store (`station-addendum.md` section 9).

**Not as built:** artwork and job rows are never pruned, and there is no cap on stored artwork or on unfinished backend jobs; with the fetcher's early wake a hostile backend could add about one job of up to 1 MB every few seconds. A wiped `state_dir` removes the journal and its marker together, and the station then starts with an empty journal and only a log line. Real power-loss durability on the Pi's SD card has not been tested.

### `planner.py`: artwork to plan

```python
@dataclass(frozen=True)
class PlanLimits:
    max_seconds: float = 300.0
    max_mark_length_mm: float = 150_000.0
    max_paths: int = 200_000
    max_power_pct: float = 100.0
    min_power_pct: float = 10.0
    min_frequency_khz: float = 30.0
    max_frequency_khz: float = 60.0
    max_dose_j_mm2: float = 1.0
    rated_power_w: float = 20.0
    jump_speed_mm_s: float = 2000.0       # for the time estimate only
    max_line_energy_j_mm: float = 0.04    # as built (planner D2, D3)
    min_speed_mm_s: float = 10.0          # as built (planner D7)
    max_speed_mm_s: float = 20000.0       # as built (planner D7)

def make_plan(job: Job, artwork: Artwork, profile: MaterialProfile, jig: JigCalibration,
              field: FieldCalibration, limits: PlanLimits = PlanLimits()) -> CompiledPlan
def check_plan(plan: CompiledPlan, limits: PlanLimits, field: FieldCalibration,
               *, dark_trial: bool = False) -> None      # as built (planner D1); dark_trial 2026-11-28
def plan_digest(passes: Sequence[PlanPass], preview: Sequence[Point]) -> str
def plan_to_json(plan: CompiledPlan) -> bytes
def plan_from_json(data: bytes) -> CompiledPlan           # strict; recomputes and checks the digest
# also public as built: assemble_plan, check_limits, check_pass, line_energy, pass_dose, hatch_dose,
# is_finite_number, value_text; OVERLAP_REACH_MM = 0.1, MEASURE_SLACK = 1e-9, MAX_OVERLAP_WORK = 5_000_000
# 2026-11-28, the dark-mark trial (below): DARK_TRIAL_MAX_DOSE_J_MM2 = 7.0, DARK_TRIAL_MAX_LINE_ENERGY_J_MM = 0.14,
# DARK_TRIAL_PASSES_PER_PLACE = 2; assemble_plan(..., dark_trial=False); CompiledPlan.dark_trial: bool = False
```

- Builds the `Region`; for each `PassSpec` either hatch lines (each a two-point `MarkPath`) or contours (closed paths split into pieces of at most 200 points, each piece starting where the last ended); maps everything through `FaceToField`. The preview is the engraving's bounding box in FACE coordinates mapped to FIELD, as four corners.
- `ArtworkError` if the region is empty or leaves `jig.engrave_window_mm`. `PlanError`, naming the limit and the value, if any FIELD point leaves `field.window_mm`, or a pass has power outside `min_power_pct`..`max_power_pct`, frequency outside the limits, a speed that is not positive, or a hatch dose above `max_dose_j_mm2` (dose = `rated_power_w × power_pct / 100 ÷ (speed_mm_s × line_spacing_mm)`), or a size or time limit is exceeded.
- `plan_digest`: SHA-256 over a canonical byte string in which every number is written with `repr(round(x, 4))`. The same plan gives the same digest on every platform.
- Deterministic.

As built:
- **Line energy.** Every pass (hatch, contour, grid label) must keep `rated_power_w × power_pct / 100 / speed_mm_s` at or below 0.04 J/mm, the hottest cell of research grid G1. Why: the dose rule alone did not cover outlines, labels, or hatch lines set wider apart than the beam. Lower `max_dose_j_mm2` and `max_line_energy_j_mm` together.
- **Speed** must be 10 to 20,000 mm/s, all speeds the controller can run.
- **Dose total.** `make_plan` adds up `pass_dose` over every pass of the profile and refuses a total above `max_dose_j_mm2`, because stacked passes mark the same place. Research's recommended profiles still fit (gold with an outline: 0.42).
- **`check_plan`** is the check the station's trusted process runs on a plan that came from the untrusted worker child (`station-addendum.md` section 4). It uses only the standard library. It refuses power, frequency, speed and line energy outside the limits, any point outside `field.window_mm`, a time that is not what `limits.jump_speed_mm_s` gives (so the supervisor must give it the same `PlanLimits` it gave `prepare_job`), a hatch dose measured from the lines' own spacing, lines marked twice, and passes that pile up on the same place; and it refuses a plan that would take more than `MAX_OVERLAP_WORK` comparisons. Every plan the planner and the test grid make goes through it before it leaves them. It does not compare `job_id`, attempt or material with the job; the supervisor does.
- **The dose cap of 1.0 J/mm² and the line energy of 0.04 J/mm have one exception since 2026-11-28:** the dark-mark trial, a test grid made with `laserctl testgrid --dark-trial`. Its rules are in "The dark-mark trial" below. `make_plan`, every material profile and every job from the spool keep both limits exactly as before; `PlanLimits` has no field for the trial and the configuration still refuses a `max_dose_j_mm2` above 1.0.
- `make_plan` does not read `profile.calibrated`: the station decides. The job's material must equal the profile's name, and the artwork's face size the jig's. A pulse width is refused. If the area is not empty but no pass gives any path, `ArtworkError`.
- `jump_length_mm` runs from FIELD (0, 0) to the first path, between paths, and back to (0, 0); `est_seconds` leaves out the controller's delays, so real jobs take somewhat longer than the `max_seconds` check assumes.
- `plan_from_json` takes ASCII bytes up to 64 MiB, refuses repeated, unknown and missing keys, `NaN` and infinities, recomputes the digest, bounds and lengths, and requires the bytes to equal exactly what `plan_to_json` would write. Its errors are `PlanError`. Since 2026-11-28 a dark-trial plan has one more key, last: `"dark_trial": true`. It is written only for such a plan, so every other plan's bytes are unchanged, and any other value for it is refused. The flag is not part of the digest.

**Not as built:** `check_plan` takes an outline or label pass to mark each place once; a forged pass of that kind that runs over its own line again is caught neither here nor by the byte verifier. At crossing label strokes and acute contour corners a small spot can get up to twice the line energy.

### `worker.py`: compiling in a child process

```python
@dataclass(frozen=True)
class Prepared:
    plan: CompiledPlan
    mark: "CompiledJob"
    preview: "CompiledJob"

def prepare_job(job: Job, artwork_svg: bytes, profile: MaterialProfile, jig: JigCalibration,
                field: FieldCalibration, settings: ControllerSettings, limits: PlanLimits,
                *, test_spec: str | None = None, timeout_s: float = 120.0) -> Prepared
```

- Runs `python -m laserstation.jobs.worker` as a child process with the inputs in a temporary folder, a time limit, and on Linux an address-space limit of 600 MB. The child parses the artwork, makes the plan (or the test grid), and runs `lmc.compiler.compile_mark` and `compile_preview`. It writes the plan as JSON and the packets as raw bytes. A crash, a timeout or a non-zero exit is an `ArtworkError` with a plain message ("This design took too long to prepare.").
- The parent reads the results with strict parsers (no `pickle`), rebuilds the objects, and returns them. **The parent does not trust them:** the caller must pass `mark` and `preview` through `lmc.verify` before use, and `SafeLink` verifies again.
- A crash of the geometry library on strange input therefore cannot take the laser service down.

As built:
- The child is `python -P -m laserstation.jobs.worker FOLDER`, with `cwd` the folder, `PYTHONPATH` the parent's own package root, one thread for numpy's libraries, standard output discarded and standard error kept in the folder (only the exception's class name is logged). On Linux the child limits **its own** address space to 600 MB as the first thing in `main()`, because `preexec_fn` is unsafe in the threaded station.
- Refusals keep their class: the child's `ArtworkError`, `PlanError` or `ConfigError` come back as the same class with the child's sentence; a crash, a timeout and unreadable output are `ArtworkError` ("This design took too long to prepare." and its siblings). `read_results` also checks each compiled job's digest against its bytes and that the plan is for this job.
- With a `test_spec`, the artwork is not parsed at all.
- **New:** `check_artwork(artwork_svg, limits, *, timeout_s=60)` runs `parse_profile_svg` in the same kind of child (`--check-artwork FOLDER`) and raises `ArtworkError` with the profile's reason, or "This design took too long to check.", or a crash sentence. The supervisor checks a new job's artwork this way, off its own thread, because a hostile file checked in the station's own process slowed the supervisor under load (station D5). Each check costs about 0.3 s to start on the dev PC; on the Pi it is not measured.
- Also public: `write_inputs`, `run_worker`, `read_results`, `limit_address_space`, `main`; constants `MEMORY_LIMIT_BYTES`, `DEFAULT_TIMEOUT_S`, `REFUSED_EXIT`.

**Not as built (unverified):** whether a child that has imported numpy and shapely fits in 600 MB of address space on the Pi (arm64). If it does not, every job fails with "This design could not be prepared". The 600 MB limit has never run on Linux.

### `testgrid.py`

```python
@dataclass(frozen=True)
class GridAxis:
    name: Literal["power_pct", "speed_mm_s", "frequency_khz", "line_spacing_mm"]
    values: tuple[float, ...]

@dataclass(frozen=True)
class GridSpec:
    grid_id: str                 # printed on the part, for example "G1-GOLD-A"
    rows: GridAxis
    columns: GridAxis
    base: PassSpec
    label: PassSpec
    cell_mm: float = 5.0
    gap_mm: float = 1.0
    origin_face_mm: Point = (6.0, 12.0)
    dark_trial: bool = False     # 2026-11-28: the dark-mark trial, see below

def make_test_grid(job: Job, spec: GridSpec, jig: JigCalibration, field: FieldCalibration,
                   limits: PlanLimits) -> CompiledPlan
def grid_spec_to_json(spec: GridSpec) -> str
def grid_spec_from_json(text: str) -> GridSpec
# 2026-11-28, for the dark-mark trial:
def grid_artwork(spec: GridSpec, jig: JigCalibration) -> bytes        # the job's placeholder SVG (was in cli.py)
def check_grid_job(job: Job, spec: GridSpec, jig: JigCalibration, limits: PlanLimits) -> None
def dark_trial_of(job: Job, test_spec: str | None, jig: JigCalibration, limits: PlanLimits) -> bool
```

A grid of filled squares, one plan pass per cell with that cell's settings (two crossed passes per cell in the dark-mark trial, below), gentlest cell first; the row and column values and the grid id written beside it with `geometry.strokefont` using the `label` pass. Cells sharing a frequency are grouped so the frequency changes as rarely as possible. Everything must fit the engrave window or `PlanError`. Only local jobs of kind `test` may carry a grid; the limits still apply to every cell (in the dark-mark trial, with its two raised caps).

As built:
- "Gentlest" is the lowest hatch dose, then the lower pulse energy, then row, then column; groups of one frequency are ordered by their own gentlest cell; the label pass comes last, so the first emission is always a cell.
- Column values sit above the grid, row values to its right, the grid id below; labels are 1.5 mm tall (the stroke font's legibility floor; 2 mm would not fit 6 mm columns) and 0.5 mm clear of the cells. When cells are smaller than the labels, the column values and the grid id move out. A label wider than its column, or taller than its row, is refused.
- The base pass must be a hatch pass; the label pass may be hatch or contour, and only its power, speed and frequency are used. `laserctl testgrid` makes the label a contour pass named `label` with the base pass's settings (no document said what it should be).
- The grid id must match `[A-Z0-9][A-Z0-9-]{0,31}`. Cells are at least 1 mm and gaps at least 0.5 mm; each axis has 1 to 50 finite values; rows and columns vary different settings; a cell no hatch line crosses is refused. Cell passes are named `cell r<row> c<column>`, counted from 1. One bad cell refuses the whole grid, naming the cell.
- Each cell is one pass. Cells of other two-pass kinds (a second pass at other settings, an outline) cannot be made. The one exception, since 2026-11-28, is the dark-mark trial below: two crossed passes with the same settings.

#### The dark-mark trial (added 2026-11-28)

**Why.** Research report 06 calls it grid D: can this laser make a mark darker than gold? It needs up to 6.7 J/mm² per pass (20 W at 150 mm/s, lines 0.02 mm apart) and a crossed hatch, and the station refused both. Running it on the station instead of the vendor's EZCAD2 keeps the trial under the station's pedal interlock and explicit single-job cap. Research item 3 already said "the dark-mark trial needs a deliberate local override". This is that override, and it is nothing wider.

**What it is.** `GridSpec.dark_trial = True`, set only by `laserctl testgrid --dark-trial`. For that one local test job:

- **Two crossed passes per cell.** `cell r<row> c<column>` at the base pass's angle, then `cell r<row> c<column> cross` at that angle plus 90°, same settings, one straight after the other. Order and frequency grouping are as for any grid; the label pass is still last.
- **Dose cap 7.0 J/mm² per pass** for the cells, in place of `max_dose_j_mm2` (`planner.DARK_TRIAL_MAX_DOSE_J_MM2`). A constant in code. No option, file or job sets the number.
- **Line energy cap 0.14 J/mm** for the cells' hatch lines, in place of `max_line_energy_j_mm` (`planner.DARK_TRIAL_MAX_LINE_ENERGY_J_MM`): 7.0 J/mm² at grid D's 0.02 mm. Without it grid D could not run at all: its 150 and 300 mm/s cells need 0.133 and 0.067 J/mm, above the station's 0.04. Also a constant.
- **At most two passes on one place**: where passes mark within `OVERLAP_REACH_MM` of each other they may together put in 2 × 7.0 = 14.0 J/mm² (`DARK_TRIAL_PASSES_PER_PLACE`). Grid D's hottest cell gets 13.3.
- **Everything else is unchanged:** power 10 to 100 %, frequency 30 to 60 kHz, speed, the engrave window, the field window, paths, mark length and 300 s. The label pass keeps `max_line_energy_j_mm` (0.04), and so does every pass that is not a hatch.

**Where it is recorded.** Three places, and the station needs them to agree:

1. The stored grid spec: `"dark_trial": true`, written only for a trial (other specs' text is unchanged). Any other value is refused.
2. The job's placeholder artwork (`grid_artwork`): for a trial it names the SHA-256 of the spec's JSON. The job carries the artwork's SHA-256 from the moment `laserctl` made it.
3. The plan: `CompiledPlan.dark_trial`, and `"dark_trial": true` in the plan file.

**Who decides.** The station's own process, from the job and its stored spec, never from the plan:

- `dark_trial_of(job, test_spec, jig, limits)` is True only if the spec says so **and** `check_grid_job` passes: the job is local and of kind `test`, its artwork's SHA-256 is that of `grid_artwork(spec, jig)`, every cell keeps the trial's caps and the label the station's own.
- `check_plan(plan, limits, field, dark_trial=...)` gets that answer. A plan whose own flag differs is refused, either way round. A caller that does not pass it (the default) refuses every plan that claims the trial.
- With `dark_trial=True`, `check_plan` measures each pass as before. A hatch (parallel straight lines on two or more lines) is held to 7.0 J/mm² and 0.14 J/mm; any other pass to `max_line_energy_j_mm`.
- `make_test_grid` runs the same job check, so the worker child and `laserctl` refuse too.

**A tampered spec is refused, not obeyed.** A stored spec edited to say `dark_trial`, or a trial's spec edited to other values, no longer matches the artwork the job was made with: `PlanError`, "the job was not made as one". The job fails; it does not run at 1.0 either. **What this does not stop:** someone who can rewrite the job's row, its artwork and the checksum together. That takes write access to the journal file, which already lets them queue any local test grid.

**No other route.** `make_plan`, the spool's job file (exact keys), the fetcher, the web page (it writes spool files only), `laserctl enqueue` (no such option), `PlanLimits`, the worker's `inputs.json` and the configuration (`max_dose_j_mm2` at most 1.0, unknown keys refused) cannot ask for it. The store keeps a grid spec only for a local test job. Tests try each (`tests/jobs/test_jobs_dark_trial.py`, `tests/station/test_station_dark_trial_routes.py`, and the trial's tests in `test_station_supervisor.py` and `test_station_cli.py`).

**Not as built / not tried:** nothing here has run on the laser. The total a cell receives (up to 13.3 J/mm² in about 4 s) is far above anything this station has marked; research expects it to cut into the metal and to make much more dust, so extraction must run. The heat in the part is not modelled. The byte verifier (`MarkLimits`) knows nothing of the dose, as before.

**Not built: three follow-ups** (from the review of 2026-11-28; none is needed for grid D as currently used):

- **(a) Built 2026-11-29: the label pass keeps the ordinary dose cap.** In a trial, `station.check_prepared` holds the `label` pass to `planner.measured_pass_dose(..., limits)` (`max_dose_j_mm2` = 1.0 J/mm² as well as 0.04 J/mm), so a faulty or hostile worker child cannot hand back the label redrawn as dense hatch lines. `check_plan` itself continues to measure passes by geometry alone.
- **(b) The controller rounds a slow speed down.** It takes the speed as a whole count, so at very slow speeds the delivered dose can be up to 11 % over 7.0 (the worst is near 14 mm/s). Grid D's slowest speed, 150 mm/s, is 0.66 % over. Later fix: a floor of 150 mm/s for a trial's cells.
- **(c) The switch is wider than "grid D on gold only".** `--dark-trial` works on any material and with any axes inside the caps. A stricter local `max_dose_j_mm2` does not lower the trial's 7.0 (a test pins that it does not).

## Tests

- **spool:** round trips; atomicity (a reader never sees a half-written file: write in one thread, read in another, thousands of times); hostile names and contents (path separators, `..`, overlong names, wrong extensions, huge files, binary junk, duplicate keys, wrong types); idempotent event writes; behaviour when a folder is missing.
- **net:** against an in-process HTTP server that plays the backend: the request's headers and body shape; a job, a cancel and an ack turning into files; malformed jobs skipped while good ones are kept; every error class leaving the spool untouched; no redirects followed; `http://` refused for other hosts; the token absent from logs; back-off timing with a fake clock; and a test that importing `laserstation.net` does not import `usb`, `laserstation.lmc`, `laserstation.interlock` or `laserstation.jobs`.
- **store:** every allowed and forbidden transition; durability of the MARKING write (reopen the file in a second connection before `transition` returns to its caller); `recover_after_restart` from every state; two threads and a second process writing at once; duplicate jobs; pruning; a database file killed mid-write recovers. As built 2026-11-18 (`test_jobs_store_waiting.py`): a write lock held for 6 s is waited out by a write and by an open; a writer in another process writing back to back with 20 ms commits keeps no write out; a write that gives up, inside a `writes_wait_at_most` block or with a short `write_wait_s`, changes nothing.
- **planner:** hand-checked small cases; the window, power, frequency, dose, length and time limits each rejecting with a message that names the limit; determinism; JSON round trip with a tampered digest rejected.
- **worker:** a normal job; artwork that makes the child exceed the time limit (use a tiny timeout); a child that crashes; a child whose output was tampered with on disk being caught by the verifier.
- **testgrid:** cell count, order, labels inside the window, limits applied per cell, JSON round trip.
- **the dark-mark trial (2026-11-28):** without the flag the 1.0 cap as before; with it 7.0 per pass accepted and 7.01 refused, two crossed passes per cell, every other limit still refusing; the override passing the station's re-check for that job only; forged flags, tampered specs, spool, backend, web, `enqueue` and configuration all refused.
