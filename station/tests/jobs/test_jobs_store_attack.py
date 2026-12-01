"""Attacks on the journal's promises: hard kills, many writers at once, races, a full disk
and a damaged file.

Contract: docs/superpowers/specs/contracts/jobs.md, section "store.py". The promises under
attack: every write is all or nothing and on disk when the call returns; the move to
MARKING is the durable record that the blank may be marked; several threads and the
laserctl process may write at once (a write waits up to 30 s for the others; it was a 5 s
busy timeout until 2026-11-18); recover_after_restart leaves no
READY, PREVIEWING or MARKING job; and a broken file is refused with StoreError, never
silently replaced by an empty journal (a journal that forgets a job lets the backend send
it again: device-api.md, backend rule 3).

These tests were written by someone who did not write the store. A failing test here is
a defect report; do not skip, xfail or loosen it.
"""

from __future__ import annotations

import hashlib
import json
import os
import random
import re
import sqlite3
import statistics
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

import laserstation
from laserstation.errors import StoreError
from laserstation.jobs.store import JobStore
from laserstation.model import Job, JobState

SRC = str(Path(laserstation.__file__).resolve().parent.parent)
ART = b'<svg xmlns="http://www.w3.org/2000/svg"><path d="M2 9L10 9L10 20Z"/></svg>'

Q, R, P, M = JobState.QUEUED, JobState.READY, JobState.PREVIEWING, JobState.MARKING
D, INT, C, F = JobState.DONE, JobState.INTERRUPTED, JobState.CANCELLED, JobState.FAILED

# The contract's table of moves, written out again here on purpose (not imported).
LEGAL = {
    (Q, R), (R, Q), (R, P), (P, R), (P, M), (M, P), (M, D), (M, INT),
    (Q, C), (R, C), (P, C), (Q, F), (R, F), (P, F),
}  # fmt: skip
VALID_STATES = {s.value for s in JobState}
OPEN_STATES = {"ready", "previewing", "marking"}

KILL_ROUNDS = int(os.environ.get("LASERSTATION_KILL_ROUNDS", "120"))
"""Rounds of the kill test; each round kills two writer processes."""


def make_job(job_id: str, art: bytes = ART, *, source: str = "backend") -> Job:
    return Job(
        id=job_id,
        attempt=1,
        source=source,  # type: ignore[arg-type]
        kind="order",
        label="NESSDAN",
        order_ref="#1042",
        material="gold",
        artwork_sha256=hashlib.sha256(art).hexdigest(),
        state=JobState.QUEUED,
        created_at="",
    )


def walk(store: JobStore, job_id: str, *states: JobState) -> None:
    for state in states:
        store.transition(job_id, 1, state)


def python(code: str, *args: str) -> subprocess.Popen[str]:
    return subprocess.Popen(
        [sys.executable, "-c", code, *args],
        env={**os.environ, "PYTHONPATH": SRC},
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )


def is_plain_sentence(message: str) -> bool:
    lowered = message.lower()
    return (
        message[:1].isupper()
        and message.endswith(".")
        and "sqlite" not in lowered
        and "error" not in lowered
        and "\n" not in message
        # One sentence, not two: added after review (spool-net-store D7).
        and re.search(r"[.!?] +[A-Z]", message) is None
    )


@pytest.fixture
def db(tmp_path: Path) -> Path:
    return tmp_path / "station.db"


@pytest.fixture
def store(db: Path) -> Iterator[JobStore]:
    s = JobStore(db)
    yield s
    s.close()


# =============================================================== 1. hard kills, hundreds

KILL_CHILD = r"""
import hashlib, random, sqlite3, sys, time
from laserstation.errors import StoreError
from laserstation.jobs.store import JobStore
from laserstation.model import Job, JobState as S

db, slot, rnd, log_path = sys.argv[1], sys.argv[2], sys.argv[3], sys.argv[4]
rng = random.Random(f"{slot}-{rnd}")
log = open(log_path, "a", buffering=1, encoding="ascii")
# Changed 2026-11-17 (a failure now and then, seen in the whole suite on a busy PC): the
# open, too, takes "database is locked" as the loop below does, as contention and not as a
# broken journal. The other writer writes back to back, and on a loaded PC this open
# could wait out the 5 s busy timeout behind it and crash the child. It is opened again
# until a deadline; any other error, or a lock that lasts a minute, still crashes it.
give_up = time.monotonic() + 60
while True:
    try:
        store = JobStore(db)
        break
    except StoreError as exc:
        cause = exc.__cause__
        locked = isinstance(cause, sqlite3.OperationalError) and "locked" in str(cause)
        if not locked or time.monotonic() >= give_up:
            raise
        log.write("LOCKED\n")
raw = sqlite3.connect(db, timeout=5)
prefix = f"s{slot}-"
print("ready", flush=True)
NEXT = {
    S.QUEUED: [S.READY, S.READY, S.CANCELLED, S.FAILED],
    S.READY: [S.QUEUED, S.PREVIEWING, S.PREVIEWING, S.CANCELLED, S.FAILED],
    S.PREVIEWING: [S.READY, S.MARKING, S.MARKING, S.CANCELLED, S.FAILED],
    S.MARKING: ["start", "start", S.PREVIEWING, S.DONE, S.INTERRUPTED],
}
n = 0
while True:
    n += 1
    op = rng.random()
    try:
        if op < 0.15:
            size = rng.choice((10, 2000, 150000))
            art = b"<svg>" + rng.randbytes(size).hex().encode() + b"</svg>"
            source = rng.choice(("backend", "backend", "local"))
            job = Job(id=f"{prefix}{rnd}-{n}", attempt=1, source=source, kind="order",
                      label="L", order_ref="#1", material="gold",
                      artwork_sha256=hashlib.sha256(art).hexdigest(),
                      state=S.QUEUED, created_at="")
            if store.add_job(job, art):
                log.write(f"J {job.id} queued\n")
        elif op < 0.70:
            jobs = [j for j in store.list_jobs([S.QUEUED, S.READY, S.PREVIEWING, S.MARKING])
                    if j.id.startswith(prefix)]
            if not jobs:
                continue
            job = rng.choice(jobs)
            step = rng.choice(NEXT[job.state])
            started = raw.execute("SELECT started FROM jobs WHERE job_id = ?",
                                  (job.id,)).fetchone()[0]
            if step == "start":
                store.mark_started(job.id, 1)
                log.write(f"S {job.id}\n")
            elif step == S.DONE and not started:
                continue
            elif step == S.PREVIEWING and started:
                continue
            else:
                store.transition(job.id, 1, step)
                log.write(f"X {job.id} {step.value}\n")
        elif op < 0.80:
            events = store.pending_events(30)
            if events:
                event = rng.choice(events)
                if store.ack_event(event.event_id):
                    log.write(f"A {event.event_id}\n")
        elif op < 0.88:
            log.write(f"C {store.put_command('arm', n=n)}\n")
        elif op < 0.92:
            for command_id, _, _ in store.take_commands():
                log.write(f"T {command_id}\n")
        elif op < 0.97:
            store.audit("probe", n=n, slot=slot)
        else:
            store.add_orphan_event(f"o{slot}-{rnd}-{n}", 1, "cancelled", "never delivered")
            log.write(f"O o{slot}-{rnd}-{n}\n")
    except StoreError as exc:
        cause = exc.__cause__
        if isinstance(cause, sqlite3.OperationalError) and "locked" in str(cause):
            log.write("LOCKED\n")
    except Exception as exc:
        log.write(f"ERR {type(exc).__name__}\n")
"""


def read_log(path: Path) -> list[list[str]]:
    """Complete lines only: a line cut by the kill is not a record."""
    if not path.exists():
        return []
    text = path.read_text(encoding="ascii")
    return [line.split() for line in text.splitlines(keepends=True) if line.endswith("\n")]


def raw_invariants(db: Path) -> list[str]:
    """Every rule of the journal that must hold after any crash, as a list of breaches."""
    problems: list[str] = []
    conn = sqlite3.connect(db, timeout=10)
    try:
        check = conn.execute("PRAGMA integrity_check").fetchall()
        if check != [("ok",)]:
            problems.append(f"integrity_check: {check[:3]}")
        jobs = conn.execute(
            "SELECT arrival, job_id, attempt, source, state, started FROM jobs ORDER BY arrival"
        ).fetchall()
        arrivals = [row[0] for row in jobs]
        if arrivals != list(range(1, len(jobs) + 1)):
            problems.append("arrival order has a gap or a duplicate")
        pairs = [(row[1], row[2]) for row in jobs]
        if len(set(pairs)) != len(pairs):
            problems.append("a (job_id, attempt) pair appears twice")
        events: dict[tuple[str, int], list[tuple[str, bool]]] = {}
        for job_id, attempt, kind, acked, orphan in conn.execute(
            "SELECT job_id, attempt, type, acked_at IS NOT NULL, orphan FROM events ORDER BY seq"
        ):
            if not orphan:
                events.setdefault((job_id, attempt), []).append((kind, bool(acked)))
        known = set(pairs)
        for pair in events:
            if pair not in known:
                problems.append(f"event without its job: {pair}")
        for _, job_id, attempt, source, state, started in jobs:
            if state not in VALID_STATES:
                problems.append(f"{job_id}: unknown state {state!r}")
            types = [kind for kind, _ in events.get((job_id, attempt), [])]
            if source == "local":
                if types:
                    problems.append(f"{job_id}: a local job has events {types}")
                continue
            if types.count("received") != 1:
                problems.append(f"{job_id}: {types.count('received')} received events")
            if bool(started) != ("started" in types) or types.count("started") > 1:
                problems.append(f"{job_id}: started={started} but events {types}")
            if state == "done" and not started:
                problems.append(f"{job_id}: done without a started event")
            if state in ("done", "interrupted", "cancelled", "failed") and state not in types:
                problems.append(f"{job_id}: {state} without its {state} event")
            unacked = [kind for kind, acked in events.get((job_id, attempt), []) if not acked]
            if len(unacked) != len(set(unacked)):
                problems.append(f"{job_id}: the same event waits twice: {unacked}")
    finally:
        conn.close()
    return problems


def log_problems(db: Path, logs: list[Path]) -> list[str]:
    """What the writers were told was done must be in the journal (at most one unlogged
    step per job: the call that committed just before the kill)."""
    problems: list[str] = []
    conn = sqlite3.connect(db, timeout=10)
    try:
        state = dict(conn.execute("SELECT job_id, state FROM jobs").fetchall())
        started = dict(conn.execute("SELECT job_id, started FROM jobs").fetchall())
        acked = {
            row[0] for row in conn.execute("SELECT event_id FROM events WHERE acked_at IS NOT NULL")
        }
        waiting = {row[0] for row in conn.execute("SELECT id FROM commands")}
    finally:
        conn.close()
    taken: list[int] = []
    for log in logs:
        last: dict[str, str] = {}
        for record in read_log(log):
            if record[0] in ("J", "X", "R"):
                last[record[1]] = record[2]
            elif record[0] == "S" and not started.get(record[1]):
                problems.append(f"{record[1]}: mark_started returned but started is not set")
            elif record[0] == "A" and record[1] not in acked:
                problems.append(f"event {record[1]}: ack_event returned True but it is not acked")
            elif record[0] == "T":
                taken.append(int(record[1]))
            elif record[0] in ("LOCKED", "ERR"):
                problems.append(f"a writer saw {' '.join(record)}")
        for job_id, logged in last.items():
            actual = state.get(job_id)
            if actual is None:
                problems.append(f"{job_id}: add_job returned True but the job is gone")
            elif actual != logged and (JobState(logged), JobState(actual)) not in LEGAL:
                problems.append(f"{job_id}: was {logged} when the writer was told, now {actual}")
    if len(taken) != len(set(taken)):
        problems.append("a command came back from take_commands twice")
    if waiting & set(taken):
        problems.append("a command that was taken is still waiting")
    return problems


def kill_after(proc: subprocess.Popen[str], delay: float) -> None:
    time.sleep(delay)
    proc.kill()


@pytest.mark.slow
def test_writers_killed_hard_hundreds_of_times_never_break_the_journal(
    db: Path, tmp_path: Path
) -> None:
    JobStore(db).close()  # created first: see the fresh-file test for why
    logs = [tmp_path / "slot0.log", tmp_path / "slot1.log"]
    rng = random.Random(20261115)
    kills = recovered = 0
    for rnd in range(KILL_ROUNDS):
        procs = [
            python(KILL_CHILD, str(db), str(slot), str(rnd), str(logs[slot])) for slot in (0, 1)
        ]
        if rnd % 10 != 9:  # most rounds: let the writers get going first
            for proc in procs:
                assert proc.stdout is not None
                proc.stdout.readline()
        killers = [
            threading.Thread(target=kill_after, args=(proc, rng.uniform(0.0, 0.35)))
            for proc in procs
        ]
        for killer in killers:
            killer.start()
        for killer in killers:
            killer.join()
        for proc in procs:
            _, err = proc.communicate(timeout=30)
            assert "Traceback" not in err, err[-2000:]
            kills += 1

        reopened = JobStore(db)  # must open, whatever moment the kill hit
        try:
            breaches = raw_invariants(db) + log_problems(db, logs)
            assert breaches == [], f"round {rnd}, before recovery: {breaches[:10]}"
            changed = reopened.recover_after_restart()
            for job in changed:
                slot = 0 if job.id.startswith("s0-") else 1
                with logs[slot].open("a", encoding="ascii") as log:
                    log.write(f"R {job.id} {job.state.value}\n")
            left = reopened.list_jobs([R, P, M])
            assert left == [], f"round {rnd}: recover_after_restart left {left}"
            for job in changed:
                assert job.state in (Q, INT)
        finally:
            reopened.close()
        breaches = raw_invariants(db)
        assert breaches == [], f"round {rnd}, after recovery: {breaches[:10]}"
        recovered += len(changed)
    assert kills == 2 * KILL_ROUNDS
    # The writers must really have been busy when they died, or this proves nothing.
    records = [r for log in logs for r in read_log(log)]
    assert sum(r[0] == "J" for r in records) > KILL_ROUNDS
    assert sum(r[0] == "X" and r[2] == "marking" for r in records) > KILL_ROUNDS // 4
    assert recovered > KILL_ROUNDS // 4


# ======================================== 2. eight threads and two processes at once

HAMMER_WORKER = r"""
import json, sys
from laserstation.errors import StoreError
from laserstation.jobs.store import JobStore
from laserstation.model import Job, JobState as S

def work(store, prefix, count, art, sha):
    errors = []
    for n in range(count):
        job_id = f"{prefix}-{n}"
        try:
            store.add_job(Job(id=job_id, attempt=1, source="backend", kind="order", label="L",
                              order_ref="#1", material="gold", artwork_sha256=sha,
                              state=S.QUEUED, created_at=""), art)
            for state in (S.READY, S.PREVIEWING, S.MARKING):
                store.transition(job_id, 1, state)
            store.mark_started(job_id, 1)
            store.transition(job_id, 1, S.DONE)
            store.put_command("arm", job=job_id)
            store.audit("hammer", job=job_id)
            for event in store.pending_events(100000):
                if event.job_id == job_id:
                    store.ack_event(event.event_id)
        except Exception as exc:
            errors.append(f"{type(exc).__name__}: {exc} ({exc.__cause__})")
    return errors
"""

HAMMER_PROCESS = (
    HAMMER_WORKER
    + r"""
import hashlib
art = sys.argv[3].encode()
store = JobStore(sys.argv[1])
print(json.dumps(work(store, sys.argv[2], int(sys.argv[4]), art,
                      hashlib.sha256(art).hexdigest())))
store.close()
"""
)


def hammer_work() -> Callable[..., list[str]]:
    namespace: dict[str, object] = {}
    exec(HAMMER_WORKER, namespace)  # the same code the processes run
    return namespace["work"]  # type: ignore[return-value]


@pytest.mark.slow
def test_eight_threads_and_two_processes_write_at_once_without_errors_or_lost_updates(
    store: JobStore, db: Path
) -> None:
    per_worker = 40
    work = hammer_work()
    sha = hashlib.sha256(ART).hexdigest()
    results: dict[str, list[str]] = {}
    barrier = threading.Barrier(8)

    def thread_body(prefix: str) -> None:
        barrier.wait()
        results[prefix] = work(store, prefix, per_worker, ART, sha)

    procs = [
        python(HAMMER_PROCESS, str(db), f"p{k}", ART.decode(), str(per_worker)) for k in (0, 1)
    ]
    threads = [threading.Thread(target=thread_body, args=(f"t{k}",)) for k in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=300)
    hung = [thread.name for thread in threads if thread.is_alive()]
    assert hung == [], "threads deadlocked"
    for k, proc in enumerate(procs):
        out, err = proc.communicate(timeout=300)
        assert proc.returncode == 0, err
        results[f"p{k}"] = json.loads(out.strip().splitlines()[-1])

    errors = [e for errs in results.values() for e in errs]
    assert errors == [], f"{len(errors)} errors reached callers, first: {errors[:3]}"
    total = 10 * per_worker
    jobs = store.list_jobs()
    assert len(jobs) == total
    assert all(job.state is D for job in jobs)
    assert store.pending_events(100000) == []
    conn = sqlite3.connect(db)
    try:
        counts = conn.execute(
            "SELECT type, COUNT(*) FROM events GROUP BY type ORDER BY type"
        ).fetchall()
        commands = conn.execute("SELECT COUNT(*), COUNT(DISTINCT id) FROM commands").fetchone()
        audits = conn.execute("SELECT COUNT(*) FROM audit WHERE kind = 'hammer'").fetchone()[0]
    finally:
        conn.close()
    assert counts == [("done", total), ("received", total), ("started", total)]
    assert commands == (total, total)
    assert audits == total, "audit records were lost (audit swallows its errors)"
    assert raw_invariants(db) == []


# ================================================================ 3. races on one job


def race(*calls: Callable[[], object]) -> list[object]:
    """Run the calls at the same moment; each result is its return value or its exception."""
    barrier = threading.Barrier(len(calls))
    results: list[object] = [None] * len(calls)

    def body(k: int) -> None:
        barrier.wait()
        try:
            results[k] = calls[k]()
        except Exception as exc:  # the race's loser
            results[k] = exc

    threads = [threading.Thread(target=body, args=(k,)) for k in range(len(calls))]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)
    assert not any(thread.is_alive() for thread in threads), "a racing call hung"
    return results


def event_types(store: JobStore, job_id: str) -> list[str]:
    return [e.type for e in store.pending_events(100000) if e.job_id == job_id]


def test_two_threads_moving_previewing_to_marking_exactly_one_wins(store: JobStore) -> None:
    for n in range(150):
        job_id = f"race-{n}"
        store.add_job(make_job(job_id), ART)
        walk(store, job_id, R, P)
        results = race(
            lambda job_id=job_id: store.transition(job_id, 1, M),
            lambda job_id=job_id: store.transition(job_id, 1, M),
        )
        wins = [r for r in results if isinstance(r, Job)]
        losses = [r for r in results if isinstance(r, StoreError)]
        assert len(wins) == 1, f"round {n}: {results}"
        assert len(losses) == 1, f"round {n}: {results}"
        assert is_plain_sentence(str(losses[0]))
        assert store.get_job(job_id, 1).state is M  # type: ignore[union-attr]


def test_marking_raced_by_a_cancel_ends_in_exactly_one_of_them(store: JobStore) -> None:
    outcomes = set()
    for n in range(150):
        job_id = f"rc-{n}"
        store.add_job(make_job(job_id), ART)
        walk(store, job_id, R, P)
        results = race(
            lambda job_id=job_id: store.transition(job_id, 1, M),
            lambda job_id=job_id: store.transition(job_id, 1, C),
        )
        wins = [r for r in results if isinstance(r, Job)]
        assert len(wins) == 1, f"round {n}: {results}"
        state = store.get_job(job_id, 1).state  # type: ignore[union-attr]
        assert state is wins[0].state
        outcomes.add(state)
        assert (state is C) == ("cancelled" in event_types(store, job_id))
    assert outcomes <= {M, C}


def test_letting_go_raced_by_emission_starting_never_ends_half_and_half(store: JobStore) -> None:
    for n in range(150):
        job_id = f"rs-{n}"
        store.add_job(make_job(job_id), ART)
        walk(store, job_id, R, P, M)
        results = race(
            lambda job_id=job_id: store.transition(job_id, 1, P),
            lambda job_id=job_id: store.mark_started(job_id, 1),
        )
        state = store.get_job(job_id, 1).state  # type: ignore[union-attr]
        types = event_types(store, job_id)
        if state is P:
            assert isinstance(results[1], StoreError), f"round {n}: {results}"
            assert "started" not in types
        else:
            assert state is M
            assert isinstance(results[0], StoreError), f"round {n}: {results}"
            assert types.count("started") == 1


def test_done_raced_by_interrupted_writes_one_final_event(store: JobStore) -> None:
    for n in range(150):
        job_id = f"rd-{n}"
        store.add_job(make_job(job_id), ART)
        walk(store, job_id, R, P, M)
        store.mark_started(job_id, 1)
        results = race(
            lambda job_id=job_id: store.transition(job_id, 1, D),
            lambda job_id=job_id: store.transition(job_id, 1, INT),
        )
        assert sum(isinstance(r, Job) for r in results) == 1, f"round {n}: {results}"
        finals = [t for t in event_types(store, job_id) if t in ("done", "interrupted")]
        assert len(finals) == 1


def test_two_store_objects_racing_the_same_pair_store_it_once(db: Path) -> None:
    first, second = JobStore(db), JobStore(db)
    try:
        for n in range(100):
            job = make_job(f"dup-{n}")
            results = race(
                lambda job=job: first.add_job(job, ART), lambda job=job: second.add_job(job, ART)
            )
            assert sorted(results, key=str) == [False, True], f"round {n}: {results}"
        assert raw_invariants(db) == []
    finally:
        first.close()
        second.close()


def test_an_event_acknowledged_by_two_threads_at_once_is_acknowledged_once(
    store: JobStore,
) -> None:
    for n in range(100):
        store.add_job(make_job(f"ack-{n}"), ART)
        (event,) = [e for e in store.pending_events(1000) if e.job_id == f"ack-{n}"]
        results = race(
            lambda e=event: store.ack_event(e.event_id),
            lambda e=event: store.ack_event(e.event_id),
        )
        assert sorted(results, key=str) == [False, True], f"round {n}: {results}"


def test_commands_taken_by_two_threads_while_a_third_puts_come_back_once_each(
    store: JobStore,
) -> None:
    put: list[int] = []
    taken: list[int] = []
    lock = threading.Lock()
    done = threading.Event()

    def putter() -> None:
        for n in range(300):
            put.append(store.put_command("arm", n=n))
        done.set()

    def taker() -> None:
        while True:
            finished = done.is_set()
            got = [command_id for command_id, _, _ in store.take_commands()]
            with lock:
                taken.extend(got)
            if finished and not got:
                return

    results = race(putter, taker, taker)
    assert [r for r in results if r is not None] == []
    assert sorted(taken) == sorted(put)
    assert len(set(taken)) == len(taken) == 300


# ===================================================== 4. how long a pedal press waits


def timings_of_marking(store: JobStore, runs: int) -> list[float]:
    store.add_job(make_job("timed"), ART)
    walk(store, "timed", R, P)
    seconds = []
    for _ in range(runs):
        start = time.perf_counter()
        store.transition("timed", 1, M)
        seconds.append(time.perf_counter() - start)
        store.transition("timed", 1, P)
    return seconds


@pytest.mark.slow
def test_the_move_to_marking_is_quick_enough_for_a_pedal_press(store: JobStore) -> None:
    seconds = timings_of_marking(store, 1000)
    median, worst = statistics.median(seconds), max(seconds)
    print(
        f"\nMARKING transition, 1000 runs: median {median * 1000:.2f} ms, "
        f"worst {worst * 1000:.1f} ms"
    )
    # Research 10, verification item 10: the permit window is one second.
    assert median < 0.05, f"median {median * 1000:.1f} ms"
    assert worst < 1.0, f"worst {worst * 1000:.1f} ms"


@pytest.mark.slow
def test_the_move_to_marking_stays_quick_while_large_artwork_is_being_stored(
    store: JobStore, db: Path
) -> None:
    stop = threading.Event()
    busy = JobStore(db)
    errors: list[BaseException] = []
    rng = random.Random(7)
    arts = [b"<svg>" + rng.randbytes(500_000).hex().encode() + b"</svg>" for _ in range(3)]
    stored = [0]

    def writer() -> None:
        try:
            while not stop.is_set():
                stored[0] += 1
                # The same artwork is stored once; a new label makes a new row anyway.
                art = arts[stored[0] % len(arts)] + str(stored[0]).encode()
                busy.add_job(make_job(f"big-{stored[0]}", art), art)
        except BaseException as exc:
            errors.append(exc)

    thread = threading.Thread(target=writer)
    store.add_job(make_job("timed"), ART)
    walk(store, "timed", R, P)
    seconds = []
    thread.start()
    try:
        for _ in range(300):
            time.sleep(0.003)  # let the writer in between presses
            start = time.perf_counter()
            store.transition("timed", 1, M)
            seconds.append(time.perf_counter() - start)
            store.transition("timed", 1, P)
    finally:
        stop.set()
        thread.join(timeout=60)
        busy.close()
    median, worst = statistics.median(seconds), max(seconds)
    print(
        f"\nMARKING beside {stored[0]} 1 MB inserts, 300 runs: "
        f"median {median * 1000:.2f} ms, worst {worst * 1000:.1f} ms"
    )
    assert errors == []
    assert stored[0] >= 20, "the busy writer hardly ran; the test proves nothing"
    assert worst < 1.0, f"worst {worst * 1000:.1f} ms"


# ============================================================ 5. a full or locked disk


def test_a_full_disk_raises_a_plain_store_error_and_changes_nothing(
    db: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    setup = JobStore(db)
    setup.add_job(make_job("before"), ART)
    walk(setup, "before", R, P)
    setup.close()

    real_open = JobStore._open

    def open_on_a_full_disk(self: JobStore) -> sqlite3.Connection:
        conn = real_open(self)
        pages = conn.execute("PRAGMA page_count").fetchone()[0]
        conn.execute(f"PRAGMA max_page_count = {pages}")  # not one page more
        return conn

    monkeypatch.setattr(JobStore, "_open", open_on_a_full_disk)
    full = JobStore(db)
    try:
        big = b"<svg>" + b"x" * 300_000 + b"</svg>"
        with pytest.raises(StoreError) as caught:
            full.add_job(make_job("after", big), big)
        assert is_plain_sentence(str(caught.value)), str(caught.value)
        assert full.get_job("after", 1) is None
        assert [e.job_id for e in full.pending_events()] == ["before"]
        full.audit("disk_full", note="must not raise")
        moved: object
        try:
            moved = full.transition("before", 1, M)
        except StoreError as exc:
            moved = exc
        if isinstance(moved, StoreError):
            assert is_plain_sentence(str(moved))
        state = full.get_job("before", 1).state  # type: ignore[union-attr]
        assert state in (P, M)
    finally:
        full.close()
    monkeypatch.undo()
    roomy = JobStore(db)
    try:
        assert roomy.add_job(make_job("after", big), big) is True
        assert raw_invariants(db) == []
    finally:
        roomy.close()


def test_a_journal_that_cannot_be_opened_raises_a_plain_store_error(
    db: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse(*args: object, **kwargs: object) -> sqlite3.Connection:
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(sqlite3, "connect", refuse)
    with pytest.raises(StoreError) as caught:
        JobStore(db)
    assert is_plain_sentence(str(caught.value))


def test_a_read_only_journal_raises_a_plain_store_error(db: Path) -> None:
    setup = JobStore(db)
    setup.add_job(make_job("kept"), ART)
    setup.close()
    os.chmod(db, 0o444)
    try:
        with pytest.raises(StoreError) as caught:
            JobStore(db)
        assert is_plain_sentence(str(caught.value))
    finally:
        # Changed: this used to give every file of the journal its mode back, -wal and -shm
        # too. On Linux SQLite made those two with the database file's own mode during the
        # refused open, so they were left read-only and refused the next start (seen on the
        # Pi). A person puts right the file named in the sentence, the journal; the refused
        # open must leave nothing else behind (the next test).
        os.chmod(db, 0o666)
    assert JobStore(db).get_job("kept", 1) is not None


def test_a_refused_read_only_journal_leaves_no_wal_or_shm_behind(db: Path) -> None:
    """Seen on this Windows PC too: the refused open made a -wal and a -shm file beside the
    journal (with the journal's read-only mode on Linux). Nothing of the journal is made now
    when it cannot be written, so nothing is left to block the next start. Not seen on Linux
    here: this PC cannot show the modes SQLite gives the files there."""
    setup = JobStore(db)
    setup.add_job(make_job("kept"), ART)
    setup.close()
    before = sorted(p.name for p in db.parent.iterdir())
    os.chmod(db, 0o444)
    try:
        with pytest.raises(StoreError) as caught:
            JobStore(db)
        assert "cannot be written" in str(caught.value)
        assert sorted(p.name for p in db.parent.iterdir()) == before
    finally:
        os.chmod(db, 0o666)


@pytest.mark.parametrize("suffix", ["-wal", "-shm"])
def test_a_read_only_wal_or_shm_left_by_an_older_release_is_named_not_written_past(
    db: Path, suffix: str
) -> None:
    """A -wal or -shm file that is read-only (left by a refused open before this fix) is a
    plain sentence that names the files to put right, and nothing is written past it. The
    -wal can hold committed jobs, so it is never removed."""
    setup = JobStore(db)
    setup.add_job(make_job("kept"), ART)
    setup.close()
    leftover = db.with_name(db.name + suffix)
    leftover.write_bytes(b"")
    os.chmod(leftover, 0o444)
    try:
        with pytest.raises(StoreError) as caught:
            JobStore(db)
        assert "-wal and -shm" in str(caught.value)
        assert is_plain_sentence(str(caught.value))
        assert leftover.exists()
    finally:
        os.chmod(leftover, 0o666)
    leftover.unlink()  # a person removes the empty leftover
    assert JobStore(db).get_job("kept", 1) is not None


# ================================================================ 6. a damaged file


def journal_with_a_marking_job(db: Path) -> bytes:
    setup = JobStore(db)
    for n in range(5):
        setup.add_job(make_job(f"j{n}"), ART)
    walk(setup, "j0", R, P, M)
    setup.close()  # the last connection checkpoints the WAL into the file
    assert not Path(f"{db}-wal").exists()
    return db.read_bytes()


def test_a_journal_truncated_to_nothing_is_refused_not_started_empty(db: Path) -> None:
    journal_with_a_marking_job(db)
    db.write_bytes(b"")  # what a lost write of the whole file leaves
    with pytest.raises(StoreError):
        JobStore(db).close()


def test_a_flipped_byte_in_a_jobs_state_is_noticed_when_the_journal_opens(db: Path) -> None:
    data = bytearray(journal_with_a_marking_job(db))
    at = data.find(b"marking", 4096)  # the row, past the schema on page 1
    assert at > 0
    data[at + 1] ^= 0x01  # "marking" becomes "m`rking"
    db.write_bytes(bytes(data))
    with pytest.raises(StoreError):
        JobStore(db).close()


def test_a_state_that_cannot_be_read_surfaces_as_store_error_not_another_exception(
    db: Path,
) -> None:
    data = bytearray(journal_with_a_marking_job(db))
    at = data.find(b"marking", 4096)
    data[at + 1] ^= 0x01
    db.write_bytes(bytes(data))
    try:
        store = JobStore(db)
    except StoreError:
        return  # refused at open: fine
    try:
        with pytest.raises(StoreError):
            store.list_jobs()
        # The MARKING job must not quietly fall out of recovery either. Corrected after
        # the review (STORE-3): recovery cannot tell whether a job whose state it cannot
        # read was being engraved, so it refuses with StoreError and changes nothing, as
        # the defect report's suggested fix says; it no longer returns the job.
        # test_jobs_store_damage.py reaches this path with damage made after opening.
        with pytest.raises(StoreError):
            store.recover_after_restart()
    finally:
        store.close()


def test_a_damaged_header_is_refused(db: Path) -> None:
    data = bytearray(journal_with_a_marking_job(db))
    data[0] ^= 0x20
    db.write_bytes(bytes(data))
    with pytest.raises(StoreError) as caught:
        JobStore(db)
    assert is_plain_sentence(str(caught.value))


def test_random_bit_flips_give_store_error_or_the_whole_journal(tmp_path: Path) -> None:
    original = journal_with_a_marking_job(tmp_path / "original.db")
    rng = random.Random(4242)
    outcomes: dict[str, int] = {}
    for k in range(250):
        data = bytearray(original)
        data[rng.randrange(len(data))] ^= 1 << rng.randrange(8)
        copy = tmp_path / f"flip{k}.db"
        copy.write_bytes(bytes(data))
        try:
            store = JobStore(copy)
        except StoreError:
            outcomes["refused"] = outcomes.get("refused", 0) + 1
            continue
        try:
            jobs = store.list_jobs()
            store.pending_events()
            store.unfinished_for_backend()
            for job in jobs:
                store.get_artwork(job.artwork_sha256)
            assert len(jobs) == 5, f"flip {k}: the journal silently lost jobs"
            outcomes["read"] = outcomes.get("read", 0) + 1
        except StoreError:
            outcomes["refused later"] = outcomes.get("refused later", 0) + 1
        finally:
            store.close()
    assert sum(outcomes.values()) == 250


# ======================================================= 7. two processes, fresh file

FRESH_CHILD = r"""
import sys, time
from laserstation.jobs.store import JobStore
start = float(sys.argv[2])
while time.time() < start:
    pass
try:
    JobStore(sys.argv[1]).close()
    print("ok")
except Exception as exc:
    print(f"{type(exc).__name__}: {exc} ({exc.__cause__})")
"""


def test_the_station_and_laserctl_opening_a_new_journal_at_once_both_succeed(
    tmp_path: Path,
) -> None:
    answers = []
    for n in range(10):
        db = tmp_path / f"fresh{n}.db"
        start = str(time.time() + 1.0)
        procs = [python(FRESH_CHILD, str(db), start) for _ in range(2)]
        for proc in procs:
            out, err = proc.communicate(timeout=60)
            answers.append(out.strip() or err.strip()[-200:])
    failures = [a for a in answers if a != "ok"]
    assert failures == [], f"{len(failures)} of {len(answers)} opens failed: {failures[0]}"
