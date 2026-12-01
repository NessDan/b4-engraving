"""JobStore state machine: every allowed and forbidden move, mark_started, and restart recovery.

Contract: docs/superpowers/specs/contracts/jobs.md, section "store.py", the transition table.
"""

from __future__ import annotations

import hashlib
import itertools
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path

import pytest

from laserstation.errors import StoreError
from laserstation.jobs.store import JobStore
from laserstation.model import Job, JobState

ART = b'<svg xmlns="http://www.w3.org/2000/svg"><path d="M2 9L10 9L10 20Z"/></svg>'

Q = JobState.QUEUED
R = JobState.READY
P = JobState.PREVIEWING
M = JobState.MARKING
D = JobState.DONE
I = JobState.INTERRUPTED  # noqa: E741
C = JobState.CANCELLED
F = JobState.FAILED
X = JobState.REJECTED

# The contract's table, written out by hand: (from, to) -> event written for a backend job.
ALLOWED: dict[tuple[JobState, JobState], str | None] = {
    (Q, R): None,
    (R, Q): None,
    (R, P): None,
    (P, R): None,
    (P, M): None,
    (M, P): None,
    (M, D): "done",
    (M, I): "interrupted",
    (Q, C): "cancelled",
    (R, C): "cancelled",
    (P, C): "cancelled",
    (Q, F): "failed",
    (R, F): "failed",
    (P, F): "failed",
}
FORBIDDEN = [pair for pair in itertools.product(JobState, JobState) if pair not in ALLOWED]

# A legal way from a fresh QUEUED job to each state (REJECTED comes from add_rejected).
PATHS: dict[JobState, tuple[JobState, ...]] = {
    Q: (),
    R: (R,),
    P: (R, P),
    M: (R, P, M),
    D: (R, P, M, D),
    I: (R, P, M, I),
    C: (C,),
    F: (F,),
}

BEFORE_MARKING = "The station restarted just as this job was about to be engraved. Check the blank."
WHILE_MARKING = "The station restarted while this job was being engraved."


def make_job(job_id: str, *, source: str = "backend") -> Job:
    return Job(
        id=job_id,
        attempt=1,
        source=source,  # type: ignore[arg-type]
        kind="order",
        label="NESSDAN",
        order_ref="#1042",
        material="gold",
        artwork_sha256=hashlib.sha256(ART).hexdigest(),
        state=JobState.QUEUED,
        created_at="",
    )


def put_in_state(store: JobStore, job_id: str, state: JobState, *, source: str = "backend") -> None:
    if state is X:
        assert source == "backend"
        store.add_rejected(job_id, 1, label="", order_ref="", material="gold", detail="Bad file.")
        return
    store.add_job(make_job(job_id, source=source), ART)
    for step in PATHS[state]:
        store.transition(job_id, 1, step)


def state_of(store: JobStore, job_id: str) -> JobState:
    job = store.get_job(job_id, 1)
    assert job is not None
    return job.state


def event_types(store: JobStore, job_id: str) -> list[str]:
    return [e.type for e in store.pending_events() if e.job_id == job_id]


@pytest.fixture
def db_path(tmp_path: Path) -> Path:
    return tmp_path / "station.db"


@pytest.fixture
def store(db_path: Path) -> Iterator[JobStore]:
    s = JobStore(db_path, clock=lambda: datetime(2026, 11, 16, 15, 4, 5, tzinfo=UTC))
    yield s
    s.close()


# ---------------------------------------------------------------------------- the table


@pytest.mark.parametrize(("start", "to"), list(ALLOWED), ids=lambda s: s.value)
def test_an_allowed_move_changes_the_state_and_writes_its_event(
    store: JobStore, start: JobState, to: JobState
) -> None:
    put_in_state(store, "j1", start)
    events_before = event_types(store, "j1")

    job = store.transition("j1", 1, to, "Why it moved.")

    assert job.state is to
    assert job.detail == "Why it moved."
    assert state_of(store, "j1") is to
    expected = ALLOWED[(start, to)]
    new_events = event_types(store, "j1")[len(events_before) :]
    assert new_events == ([] if expected is None else [expected])
    if expected is not None:
        assert store.pending_events()[-1].detail == "Why it moved."


@pytest.mark.parametrize(("start", "to"), list(ALLOWED), ids=lambda s: s.value)
def test_an_allowed_move_of_a_local_job_writes_no_event(
    store: JobStore, start: JobState, to: JobState
) -> None:
    put_in_state(store, "local-1", start, source="local")

    job = store.transition("local-1", 1, to)

    assert job.state is to
    assert store.pending_events() == []


@pytest.mark.parametrize(("start", "to"), FORBIDDEN, ids=lambda s: s.value)
def test_a_forbidden_move_raises_and_changes_nothing(
    store: JobStore, start: JobState, to: JobState
) -> None:
    put_in_state(store, "j1", start)
    job_before = store.get_job("j1", 1)
    events_before = store.pending_events()

    with pytest.raises(StoreError):
        store.transition("j1", 1, to, "Should not stick.")

    assert store.get_job("j1", 1) == job_before
    assert store.pending_events() == events_before


def test_transition_of_an_unknown_job_raises(store: JobStore) -> None:
    with pytest.raises(StoreError):
        store.transition("nope", 1, R)


def test_transition_accepts_the_state_by_its_value(store: JobStore) -> None:
    put_in_state(store, "j1", Q)

    job = store.transition("j1", 1, "ready")  # type: ignore[arg-type]

    assert job.state is R


def test_transition_refuses_a_state_that_does_not_exist(store: JobStore) -> None:
    put_in_state(store, "j1", Q)

    with pytest.raises(StoreError):
        store.transition("j1", 1, "engraving")  # type: ignore[arg-type]

    assert state_of(store, "j1") is Q


def test_marking_may_go_back_to_the_preview_several_times_before_it_starts(
    store: JobStore,
) -> None:
    put_in_state(store, "j1", P)

    for _ in range(3):
        store.transition("j1", 1, M)
        store.transition("j1", 1, P)

    assert state_of(store, "j1") is P
    assert event_types(store, "j1") == ["received"]


# ------------------------------------------------------------------------- mark_started


def test_mark_started_writes_the_started_event(store: JobStore) -> None:
    put_in_state(store, "j1", M)

    store.mark_started("j1", 1)

    assert event_types(store, "j1") == ["received", "started"]
    assert state_of(store, "j1") is M


def test_entering_marking_writes_no_event(store: JobStore) -> None:
    put_in_state(store, "j1", P)

    store.transition("j1", 1, M)

    assert event_types(store, "j1") == ["received"]


def test_after_mark_started_marking_cannot_go_back_to_the_preview(store: JobStore) -> None:
    put_in_state(store, "j1", M)
    store.mark_started("j1", 1)

    with pytest.raises(StoreError):
        store.transition("j1", 1, P)

    assert state_of(store, "j1") is M


@pytest.mark.parametrize(("to", "event"), [(D, "done"), (I, "interrupted")])
def test_after_mark_started_marking_can_end(store: JobStore, to: JobState, event: str) -> None:
    put_in_state(store, "j1", M)
    store.mark_started("j1", 1)

    store.transition("j1", 1, to)

    assert event_types(store, "j1") == ["received", "started", event]


def test_mark_started_twice_writes_one_started_event(store: JobStore) -> None:
    put_in_state(store, "j1", M)

    store.mark_started("j1", 1)
    store.mark_started("j1", 1)

    assert event_types(store, "j1") == ["received", "started"]


def test_mark_started_of_a_local_job_writes_no_event_but_still_counts(store: JobStore) -> None:
    put_in_state(store, "local-1", M, source="local")

    store.mark_started("local-1", 1)

    assert store.pending_events() == []
    with pytest.raises(StoreError):
        store.transition("local-1", 1, P)


@pytest.mark.parametrize("state", [s for s in JobState if s is not M], ids=lambda s: s.value)
def test_mark_started_outside_marking_raises_and_changes_nothing(
    store: JobStore, state: JobState
) -> None:
    put_in_state(store, "j1", state)
    events_before = store.pending_events()

    with pytest.raises(StoreError):
        store.mark_started("j1", 1)

    assert state_of(store, "j1") is state
    assert store.pending_events() == events_before


def test_mark_started_of_an_unknown_job_raises(store: JobStore) -> None:
    with pytest.raises(StoreError):
        store.mark_started("nope", 1)


# ------------------------------------------------------------------ recover_after_restart


@pytest.mark.parametrize(
    ("state", "started", "after", "detail", "event"),
    [
        (Q, False, Q, "", None),
        (R, False, Q, "", None),
        (P, False, Q, "", None),
        (M, False, I, BEFORE_MARKING, "interrupted"),
        (M, True, I, WHILE_MARKING, "interrupted"),
        (D, True, D, None, None),
        (I, True, I, None, None),
        (C, False, C, None, None),
        (F, False, F, None, None),
        (X, False, X, None, None),
    ],
    ids=[
        "queued",
        "ready",
        "previewing",
        "marking-not-started",
        "marking-started",
        "done",
        "interrupted",
        "cancelled",
        "failed",
        "rejected",
    ],
)
def test_recover_after_restart_from_every_state(
    store: JobStore,
    db_path: Path,
    state: JobState,
    started: bool,
    after: JobState,
    detail: str | None,
    event: str | None,
) -> None:
    if started:
        put_in_state(store, "j1", M)
        store.mark_started("j1", 1)
        if state is not M:
            store.transition("j1", 1, state)
    else:
        put_in_state(store, "j1", state)
    job_before = store.get_job("j1", 1)
    assert job_before is not None
    events_before = store.pending_events()
    store.close()  # the old process is gone

    restarted = JobStore(db_path, clock=lambda: datetime(2026, 11, 17, 8, 0, 0, tzinfo=UTC))
    try:
        changed = restarted.recover_after_restart()

        job = restarted.get_job("j1", 1)
        assert job is not None
        assert job.state is after
        assert job.detail == (job_before.detail if detail is None else detail)
        if after is state:
            assert changed == []
        else:
            assert changed == [job]
        new_events = restarted.pending_events()[len(events_before) :]
        if event is None:
            assert new_events == []
        else:
            assert [(e.type, e.detail, e.at) for e in new_events] == [
                (event, detail, "2026-11-17T08:00:00Z")
            ]
    finally:
        restarted.close()


@pytest.mark.parametrize("started", [False, True])
def test_recover_after_restart_writes_no_event_for_a_local_job(
    store: JobStore, started: bool
) -> None:
    put_in_state(store, "local-1", M, source="local")
    if started:
        store.mark_started("local-1", 1)

    [job] = store.recover_after_restart()

    assert job.state is I
    assert job.detail == (WHILE_MARKING if started else BEFORE_MARKING)
    assert store.pending_events() == []


def test_recover_after_restart_returns_every_change_in_arrival_order(store: JobStore) -> None:
    put_in_state(store, "a", M)
    put_in_state(store, "b", Q)
    put_in_state(store, "c", P)
    put_in_state(store, "d", D)
    put_in_state(store, "e", R)

    changed = store.recover_after_restart()

    assert [(j.id, j.state) for j in changed] == [("a", I), ("c", Q), ("e", Q)]
    assert store.recover_after_restart() == []


def test_an_interrupted_job_is_never_queued_again(store: JobStore) -> None:
    put_in_state(store, "j1", M)
    store.recover_after_restart()

    for to in JobState:
        with pytest.raises(StoreError):
            store.transition("j1", 1, to)

    assert store.next_queued() is None
    assert store.add_job(make_job("j1"), ART) is False
    assert state_of(store, "j1") is I
