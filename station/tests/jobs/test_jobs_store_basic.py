"""JobStore basics: adding jobs, reading them back, the outbox, the audit log and commands.

Contract: docs/superpowers/specs/contracts/jobs.md, section "store.py".
"""

from __future__ import annotations

import dataclasses
import hashlib
import logging
import re
import threading
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path

import pytest

from laserstation.errors import StoreError
from laserstation.jobs.store import JobStore, OutboxEvent
from laserstation.model import Job, JobState

ART = b'<svg xmlns="http://www.w3.org/2000/svg"><path d="M2 9L10 9L10 20Z"/></svg>'
ART_SHA = hashlib.sha256(ART).hexdigest()
EVENT_ID = re.compile(r"[0-9a-f]{32}")


class Clock:
    """A wall clock the test sets by hand."""

    def __init__(self, now: datetime) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now


def make_job(
    job_id: str = "j1",
    attempt: int = 1,
    *,
    source: str = "backend",
    kind: str = "order",
    art: bytes = ART,
) -> Job:
    return Job(
        id=job_id,
        attempt=attempt,
        source=source,  # type: ignore[arg-type]
        kind=kind,  # type: ignore[arg-type]
        label="NESSDAN",
        order_ref="#1042",
        material="gold",
        artwork_sha256=hashlib.sha256(art).hexdigest(),
        state=JobState.QUEUED,
        created_at="",
    )


def walk(store: JobStore, job_id: str, *states: JobState, attempt: int = 1) -> None:
    for state in states:
        store.transition(job_id, attempt, state)


@pytest.fixture
def clock() -> Clock:
    return Clock(datetime(2026, 11, 16, 15, 4, 5, tzinfo=UTC))


@pytest.fixture
def store(tmp_path: Path, clock: Clock) -> Iterator[JobStore]:
    s = JobStore(tmp_path / "station.db", clock=clock)
    yield s
    s.close()


# ----------------------------------------------------------------------------- add_job


def test_add_job_stores_a_queued_job_stamped_by_the_store_clock(store: JobStore) -> None:
    given = dataclasses.replace(make_job(), state=JobState.DONE, created_at="1999-01-01T00:00:00Z")

    assert store.add_job(given, ART) is True

    assert store.get_job("j1", 1) == Job(
        id="j1",
        attempt=1,
        source="backend",
        kind="order",
        label="NESSDAN",
        order_ref="#1042",
        material="gold",
        artwork_sha256=ART_SHA,
        state=JobState.QUEUED,
        created_at="2026-11-16T15:04:05Z",
        detail="",
    )


def test_add_job_writes_a_received_event_for_a_backend_job(store: JobStore) -> None:
    store.add_job(make_job(), ART)

    events = store.pending_events()

    assert len(events) == 1
    event = events[0]
    assert isinstance(event, OutboxEvent)
    assert EVENT_ID.fullmatch(event.event_id)
    assert (event.job_id, event.attempt, event.type, event.at, event.detail) == (
        "j1",
        1,
        "received",
        "2026-11-16T15:04:05Z",
        "",
    )


def test_add_job_for_a_local_job_writes_no_event(store: JobStore) -> None:
    assert store.add_job(make_job("local-1", source="local"), ART) is True

    assert store.get_job("local-1", 1) is not None
    assert store.pending_events() == []


def test_add_job_stores_the_artwork_under_its_hash(store: JobStore) -> None:
    store.add_job(make_job(), ART)

    assert store.get_artwork(ART_SHA) == ART


def test_two_jobs_can_share_one_artwork(store: JobStore) -> None:
    store.add_job(make_job("a"), ART)
    store.add_job(make_job("b"), ART)

    assert store.get_artwork(ART_SHA) == ART
    assert [j.id for j in store.list_jobs()] == ["a", "b"]


def test_add_job_refuses_artwork_that_does_not_match_its_hash(store: JobStore) -> None:
    job = make_job(art=b"<svg>other</svg>")

    with pytest.raises(StoreError):
        store.add_job(job, ART)

    assert store.get_job("j1", 1) is None
    assert store.pending_events() == []
    with pytest.raises(StoreError):
        store.get_artwork(ART_SHA)


def test_get_artwork_of_an_unknown_hash_raises_store_error(store: JobStore) -> None:
    with pytest.raises(StoreError):
        store.get_artwork("0" * 64)


@pytest.mark.parametrize(
    "path",
    [
        (),
        (JobState.READY,),
        (JobState.READY, JobState.PREVIEWING, JobState.MARKING, JobState.DONE),
        (JobState.CANCELLED,),
    ],
    ids=["queued", "ready", "done", "cancelled"],
)
def test_add_job_for_a_known_pair_returns_false_and_changes_nothing(
    store: JobStore, path: tuple[JobState, ...]
) -> None:
    store.add_job(make_job(), ART)
    walk(store, "j1", *path)
    before_job = store.get_job("j1", 1)
    before_events = store.pending_events()
    other_art = b"<svg>replacement</svg>"
    again = dataclasses.replace(make_job(art=other_art), label="SOMEONE ELSE")

    assert store.add_job(again, other_art) is False

    assert store.get_job("j1", 1) == before_job
    assert store.pending_events() == before_events
    assert len(store.list_jobs()) == 1


def test_add_job_for_a_rejected_pair_returns_false(store: JobStore) -> None:
    store.add_rejected("j1", 1, label="", order_ref="", material="gold", detail="Bad file.")

    assert store.add_job(make_job(), ART) is False

    job = store.get_job("j1", 1)
    assert job is not None
    assert job.state is JobState.REJECTED


def test_a_new_attempt_of_the_same_job_is_a_new_job(store: JobStore) -> None:
    store.add_job(make_job("j1", 1), ART)
    walk(store, "j1", JobState.READY, JobState.PREVIEWING, JobState.MARKING, JobState.INTERRUPTED)

    assert store.add_job(make_job("j1", 2), ART) is True

    first = store.get_job("j1", 1)
    second = store.get_job("j1", 2)
    assert first is not None
    assert second is not None
    assert first.state is JobState.INTERRUPTED
    assert second.state is JobState.QUEUED


@pytest.mark.parametrize(
    ("job_id", "attempt"),
    [
        ("", 1),
        ("a/b", 1),
        ("..", 1),
        ("a.b", 1),
        ("x" * 65, 1),
        ("café", 1),
        ("j1\n", 1),
        ("j1", 0),
        ("j1", 10_000),
        ("j1", -1),
        ("j1", True),
    ],
)
def test_add_job_refuses_identifiers_outside_the_agreed_pattern(
    store: JobStore, job_id: str, attempt: int
) -> None:
    job = dataclasses.replace(make_job(), id=job_id, attempt=attempt)

    with pytest.raises(StoreError):
        store.add_job(job, ART)

    assert store.list_jobs() == []
    assert store.pending_events() == []


def test_add_job_accepts_the_longest_allowed_identifier(store: JobStore) -> None:
    job_id = "A-z_9" + "x" * 59

    assert store.add_job(make_job(job_id, 9999), ART) is True
    assert store.get_job(job_id, 9999) is not None


@pytest.mark.parametrize(("source", "kind"), [("cloud", "order"), ("backend", "repair")])
def test_add_job_refuses_an_unknown_source_or_kind(store: JobStore, source: str, kind: str) -> None:
    with pytest.raises(StoreError):
        store.add_job(make_job(source=source, kind=kind), ART)

    assert store.list_jobs() == []


# ------------------------------------------------------------------------ add_rejected


def test_add_rejected_records_a_rejected_job_and_a_rejected_event(store: JobStore) -> None:
    reason = "The file contains a <rect>; only <path> is allowed."

    assert (
        store.add_rejected("j9", 2, label="TAG", order_ref="#7", material="gold", detail=reason)
        is True
    )

    assert store.get_job("j9", 2) == Job(
        id="j9",
        attempt=2,
        source="backend",
        kind="order",
        label="TAG",
        order_ref="#7",
        material="gold",
        artwork_sha256="",
        state=JobState.REJECTED,
        created_at="2026-11-16T15:04:05Z",
        detail=reason,
    )
    [event] = store.pending_events()
    assert (event.job_id, event.attempt, event.type, event.detail) == ("j9", 2, "rejected", reason)


def test_add_rejected_can_record_a_test_kind(store: JobStore) -> None:
    store.add_rejected("j9", 1, label="", order_ref="", material="gold", detail="x", kind="test")

    job = store.get_job("j9", 1)
    assert job is not None
    assert job.kind == "test"


def test_add_rejected_for_a_known_pair_returns_false_and_changes_nothing(store: JobStore) -> None:
    store.add_job(make_job(), ART)

    assert (
        store.add_rejected("j1", 1, label="", order_ref="", material="gold", detail="late") is False
    )

    job = store.get_job("j1", 1)
    assert job is not None
    assert job.state is JobState.QUEUED
    assert [e.type for e in store.pending_events()] == ["received"]


def test_add_rejected_twice_records_one_job_and_one_event(store: JobStore) -> None:
    store.add_rejected("j9", 1, label="", order_ref="", material="gold", detail="first")

    assert (
        store.add_rejected("j9", 1, label="", order_ref="", material="gold", detail="second")
        is False
    )

    assert [e.detail for e in store.pending_events()] == ["first"]


def test_add_rejected_refuses_identifiers_outside_the_agreed_pattern(store: JobStore) -> None:
    with pytest.raises(StoreError):
        store.add_rejected("../x", 1, label="", order_ref="", material="", detail="bad")

    assert store.pending_events() == []


def test_details_are_cut_to_the_500_characters_the_device_api_allows(store: JobStore) -> None:
    store.add_rejected("j9", 1, label="", order_ref="", material="gold", detail="x" * 600)

    job = store.get_job("j9", 1)
    assert job is not None
    assert job.detail == "x" * 500
    assert store.pending_events()[0].detail == "x" * 500


# --------------------------------------------------------------------------- test spec


def test_a_local_test_job_keeps_its_test_spec(store: JobStore) -> None:
    spec = '{"grid_id": "G1-GOLD-A"}'
    store.add_job(make_job("grid-1", source="local", kind="test"), ART, test_spec=spec)
    store.add_job(make_job("plain", source="local", kind="test"), ART)

    assert store.get_test_spec("grid-1", 1) == spec
    assert store.get_test_spec("plain", 1) is None
    assert store.get_test_spec("unknown", 1) is None


@pytest.mark.parametrize(("source", "kind"), [("backend", "order"), ("local", "order")])
def test_only_a_test_job_may_carry_a_test_spec(store: JobStore, source: str, kind: str) -> None:
    with pytest.raises(StoreError):
        store.add_job(make_job(source=source, kind=kind), ART, test_spec="{}")

    assert store.list_jobs() == []


def test_a_web_test_job_keeps_its_test_spec_and_custom_passes(store: JobStore) -> None:
    spec = '{"grid_id": "WEB-1"}'
    store.add_job(make_job("web-grid", source="backend", kind="test"), ART, test_spec=spec)
    assert store.get_test_spec("web-grid", 1) == spec
    passes = '[{"name":"fill","kind":"hatch"}]'
    store.add_job(make_job("web-custom", source="backend", kind="order"), ART, passes_json=passes)
    assert store.get_passes_json("web-custom", 1) == passes


# ----------------------------------------------------------------------- reading jobs


def test_get_job_of_an_unknown_pair_is_none(store: JobStore) -> None:
    assert store.get_job("nope", 1) is None


def test_list_jobs_is_oldest_first_and_filters_by_state(store: JobStore) -> None:
    for job_id in ("a", "b", "c", "d"):
        store.add_job(make_job(job_id), ART)
    walk(store, "b", JobState.READY)
    walk(store, "d", JobState.CANCELLED)

    assert [j.id for j in store.list_jobs()] == ["a", "b", "c", "d"]
    assert [j.id for j in store.list_jobs([JobState.QUEUED])] == ["a", "c"]
    assert [j.id for j in store.list_jobs({JobState.CANCELLED, JobState.READY})] == ["b", "d"]
    assert store.list_jobs([]) == []


def test_next_queued_follows_arrival_order_even_when_the_clock_goes_back(
    store: JobStore, clock: Clock
) -> None:
    store.add_job(make_job("first"), ART)
    clock.now -= timedelta(days=3)
    store.add_job(make_job("second"), ART)  # stamped earliest
    clock.now += timedelta(days=5)
    store.add_job(make_job("third"), ART)  # stamped latest

    nxt = store.next_queued()
    assert nxt is not None
    assert nxt.id == "first"
    assert [j.id for j in store.list_jobs()] == ["first", "second", "third"]
    assert [j.id for j in store.list_jobs([JobState.QUEUED])] == ["first", "second", "third"]
    assert [j.id for j in store.unfinished_for_backend()] == ["first", "second", "third"]


def test_next_queued_skips_jobs_that_are_not_queued(store: JobStore) -> None:
    assert store.next_queued() is None
    store.add_job(make_job("a"), ART)
    store.add_job(make_job("b"), ART)
    walk(store, "a", JobState.READY)

    nxt = store.next_queued()
    assert nxt is not None
    assert nxt.id == "b"


def test_unfinished_for_backend_lists_open_backend_jobs_only(store: JobStore) -> None:
    store.add_job(make_job("q"), ART)
    store.add_job(make_job("r"), ART)
    store.add_job(make_job("m"), ART)
    store.add_job(make_job("d"), ART)
    store.add_job(make_job("local", source="local"), ART)
    store.add_rejected("x", 1, label="", order_ref="", material="gold", detail="bad")
    walk(store, "r", JobState.READY)
    walk(store, "m", JobState.READY, JobState.PREVIEWING, JobState.MARKING)
    walk(store, "d", JobState.FAILED)

    assert [(j.id, j.state) for j in store.unfinished_for_backend()] == [
        ("q", JobState.QUEUED),
        ("r", JobState.READY),
        ("m", JobState.MARKING),
    ]


def test_timestamps_are_utc_whatever_zone_the_clock_gives(store: JobStore, clock: Clock) -> None:
    clock.now = datetime(2026, 11, 16, 17, 4, 5, tzinfo=timezone(timedelta(hours=2)))
    store.add_job(make_job("a"), ART)
    clock.now = datetime(2026, 11, 16, 15, 4, 6)  # naive: taken as UTC
    store.add_job(make_job("b"), ART)

    assert [j.created_at for j in store.list_jobs()] == [
        "2026-11-16T15:04:05Z",
        "2026-11-16T15:04:06Z",
    ]
    assert [e.at for e in store.pending_events()] == [
        "2026-11-16T15:04:05Z",
        "2026-11-16T15:04:06Z",
    ]


# ------------------------------------------------------------------------------ outbox


def test_pending_events_are_oldest_first_and_limited(store: JobStore) -> None:
    for job_id in ("a", "b", "c"):
        store.add_job(make_job(job_id), ART)

    assert [e.job_id for e in store.pending_events()] == ["a", "b", "c"]
    assert [e.job_id for e in store.pending_events(limit=2)] == ["a", "b"]


def test_every_event_gets_its_own_id(store: JobStore) -> None:
    store.add_job(make_job("a"), ART)
    walk(store, "a", JobState.READY, JobState.PREVIEWING, JobState.MARKING)
    store.mark_started("a", 1)
    walk(store, "a", JobState.DONE)

    ids = [e.event_id for e in store.pending_events()]
    assert len(ids) == 3
    assert len(set(ids)) == 3


def test_ack_event_takes_the_event_out_of_the_outbox(store: JobStore) -> None:
    store.add_job(make_job("a"), ART)
    store.add_job(make_job("b"), ART)
    first = store.pending_events()[0].event_id

    assert store.ack_event(first) is True

    assert [e.job_id for e in store.pending_events()] == ["b"]
    assert store.ack_event(first) is False


@pytest.mark.parametrize("event_id", ["f" * 32, "zz", "", "F" * 32, "../" + "f" * 29])
def test_ack_event_of_an_unknown_or_malformed_id_is_false(store: JobStore, event_id: str) -> None:
    store.add_job(make_job("a"), ART)

    assert store.ack_event(event_id) is False
    assert len(store.pending_events()) == 1


# ------------------------------------------------------------------ repeat_final_event


def finish(store: JobStore, job_id: str, final: JobState) -> None:
    """Bring a newly added job to ``final`` along a legal path, with a detail."""
    if final is JobState.DONE:
        walk(store, job_id, JobState.READY, JobState.PREVIEWING, JobState.MARKING)
        store.mark_started(job_id, 1)
        store.transition(job_id, 1, JobState.DONE)
    elif final is JobState.INTERRUPTED:
        walk(store, job_id, JobState.READY, JobState.PREVIEWING, JobState.MARKING)
        store.mark_started(job_id, 1)
        store.transition(job_id, 1, JobState.INTERRUPTED, "The laser lost power.")
    else:
        store.transition(job_id, 1, final, "Reason given.")


@pytest.mark.parametrize(
    ("final", "event_type", "detail"),
    [
        (JobState.DONE, "done", ""),
        (JobState.INTERRUPTED, "interrupted", "The laser lost power."),
        (JobState.FAILED, "failed", "Reason given."),
        (JobState.CANCELLED, "cancelled", "Reason given."),
    ],
)
def test_repeat_final_event_writes_the_final_event_again_with_a_new_id(
    store: JobStore, final: JobState, event_type: str, detail: str
) -> None:
    store.add_job(make_job(), ART)
    finish(store, "j1", final)
    old = [e for e in store.pending_events() if e.type == event_type]
    for event in store.pending_events():
        store.ack_event(event.event_id)

    assert store.repeat_final_event("j1", 1) is True

    [event] = store.pending_events()
    assert (event.job_id, event.attempt, event.type, event.detail) == ("j1", 1, event_type, detail)
    assert event.event_id != old[0].event_id


def test_repeat_final_event_answers_a_rejected_job_again(store: JobStore) -> None:
    store.add_rejected("j9", 1, label="", order_ref="", material="gold", detail="Bad file.")
    store.ack_event(store.pending_events()[0].event_id)

    assert store.repeat_final_event("j9", 1) is True

    [event] = store.pending_events()
    assert (event.type, event.detail) == ("rejected", "Bad file.")


def test_repeat_final_event_adds_nothing_while_the_answer_is_still_pending(
    store: JobStore,
) -> None:
    store.add_job(make_job(), ART)
    finish(store, "j1", JobState.DONE)
    before = store.pending_events()

    assert store.repeat_final_event("j1", 1) is True

    assert store.pending_events() == before


@pytest.mark.parametrize(
    "path",
    [
        (),
        (JobState.READY,),
        (JobState.READY, JobState.PREVIEWING),
        (JobState.READY, JobState.PREVIEWING, JobState.MARKING),
    ],
    ids=["queued", "ready", "previewing", "marking"],
)
def test_repeat_final_event_is_false_for_an_unfinished_job(
    store: JobStore, path: tuple[JobState, ...]
) -> None:
    store.add_job(make_job(), ART)
    walk(store, "j1", *path)
    before = store.pending_events()

    assert store.repeat_final_event("j1", 1) is False
    assert store.pending_events() == before


def test_repeat_final_event_is_false_for_an_unknown_job(store: JobStore) -> None:
    assert store.repeat_final_event("nope", 1) is False
    assert store.pending_events() == []


def test_repeat_final_event_is_false_for_a_local_job(store: JobStore) -> None:
    store.add_job(make_job("local-1", source="local"), ART)
    store.transition("local-1", 1, JobState.CANCELLED)

    assert store.repeat_final_event("local-1", 1) is False
    assert store.pending_events() == []


# -------------------------------------------------------------------- add_orphan_event


def test_add_orphan_event_answers_a_pair_the_station_never_stored(store: JobStore) -> None:
    store.add_orphan_event("ghost", 3, "cancelled", "")

    assert store.get_job("ghost", 3) is None
    [event] = store.pending_events()
    assert (event.job_id, event.attempt, event.type, event.detail) == ("ghost", 3, "cancelled", "")
    assert EVENT_ID.fullmatch(event.event_id)


def test_add_orphan_event_keeps_one_unacknowledged_event_per_pair_and_type(
    store: JobStore,
) -> None:
    store.add_orphan_event("ghost", 1, "cancelled", "")
    store.add_orphan_event("ghost", 1, "cancelled", "")
    store.add_orphan_event("ghost", 2, "cancelled", "")
    store.add_orphan_event("ghost", 1, "rejected", "Unreadable.")

    assert [(e.attempt, e.type) for e in store.pending_events()] == [
        (1, "cancelled"),
        (2, "cancelled"),
        (1, "rejected"),
    ]


def test_add_orphan_event_writes_again_once_the_first_was_acknowledged(store: JobStore) -> None:
    store.add_orphan_event("ghost", 1, "cancelled", "")
    first = store.pending_events()[0].event_id
    store.ack_event(first)

    store.add_orphan_event("ghost", 1, "cancelled", "")

    [event] = store.pending_events()
    assert event.type == "cancelled"
    assert event.event_id != first


@pytest.mark.parametrize("source", ["backend", "local"])
def test_add_orphan_event_refuses_a_pair_the_station_has(store: JobStore, source: str) -> None:
    store.add_job(make_job(source=source), ART)
    before = store.pending_events()

    with pytest.raises(StoreError):
        store.add_orphan_event("j1", 1, "cancelled", "")

    assert store.pending_events() == before


@pytest.mark.parametrize("event_type", ["received", "started", "done", "interrupted", "bogus"])
def test_add_orphan_event_refuses_a_type_that_would_claim_the_job(
    store: JobStore, event_type: str
) -> None:
    with pytest.raises(StoreError):
        store.add_orphan_event("ghost", 1, event_type, "")

    assert store.pending_events() == []


def test_add_orphan_event_refuses_identifiers_outside_the_agreed_pattern(store: JobStore) -> None:
    with pytest.raises(StoreError):
        store.add_orphan_event("a/b", 1, "cancelled", "")

    assert store.pending_events() == []


def test_a_pair_answered_with_an_orphan_event_is_never_queued(store: JobStore) -> None:
    store.add_orphan_event("j1", 1, "cancelled", "")

    assert store.add_job(make_job(), ART) is False
    assert store.add_rejected("j1", 1, label="", order_ref="", material="gold", detail="x") is False

    assert store.get_job("j1", 1) is None
    assert store.next_queued() is None
    assert [e.type for e in store.pending_events()] == ["cancelled"]


def test_repeat_final_event_answers_an_orphan_pair_again(store: JobStore) -> None:
    store.add_orphan_event("j1", 1, "cancelled", "")
    first = store.pending_events()[0].event_id
    store.ack_event(first)

    assert store.repeat_final_event("j1", 1) is True

    [event] = store.pending_events()
    assert (event.job_id, event.type) == ("j1", "cancelled")
    assert event.event_id != first


# ------------------------------------------------------------------------------- audit


def test_audit_records_come_back_oldest_first(store: JobStore, clock: Clock) -> None:
    store.audit("tap", held_ms=120)
    clock.now += timedelta(seconds=2)
    store.audit("permit_issued", job_id="j1", digest="ab")

    assert store.recent_audit() == [
        {"id": 1, "at": "2026-11-16T15:04:05Z", "kind": "tap", "fields": {"held_ms": 120}},
        {
            "id": 2,
            "at": "2026-11-16T15:04:07Z",
            "kind": "permit_issued",
            "fields": {"job_id": "j1", "digest": "ab"},
        },
    ]


def test_recent_audit_returns_the_newest_records(store: JobStore) -> None:
    for n in range(5):
        store.audit("tick", n=n)

    assert [r["fields"] for r in store.recent_audit(limit=2)] == [{"n": 3}, {"n": 4}]


def test_audit_stores_values_json_cannot_hold_as_text(store: JobStore) -> None:
    store.audit("fault", path=Path("x") / "y", error=ValueError("boom"))

    [record] = store.recent_audit()
    assert record["fields"] == {"path": str(Path("x") / "y"), "error": "boom"}


def test_audit_never_raises_into_its_caller(
    store: JobStore, caplog: pytest.LogCaptureFixture
) -> None:
    circular: dict[str, object] = {}
    circular["self"] = circular

    with caplog.at_level(logging.WARNING, logger="laserstation.jobs.store"):
        store.audit("fault", data=circular)
        store.close()
        store.audit("after_close")

    assert len([r for r in caplog.records if r.levelno >= logging.WARNING]) >= 2


# ---------------------------------------------------------------------------- commands


def test_commands_come_back_once_in_order(store: JobStore) -> None:
    first = store.put_command("cancel", job_id="j1", attempt=1)
    second = store.put_command("arm")

    assert second > first
    assert store.take_commands() == [
        (first, "cancel", {"job_id": "j1", "attempt": 1}),
        (second, "arm", {}),
    ]
    assert store.take_commands() == []


def test_command_ids_keep_rising_after_commands_are_taken(store: JobStore) -> None:
    first = store.put_command("arm")
    store.take_commands()

    assert store.put_command("arm") > first


@pytest.mark.parametrize("args", [{"when": object()}, {"x": float("nan")}])
def test_put_command_refuses_arguments_that_are_not_plain_json(
    store: JobStore, args: dict[str, object]
) -> None:
    with pytest.raises(StoreError):
        store.put_command("sim_tap", **args)

    assert store.take_commands() == []


@pytest.mark.parametrize("name", ["", "x" * 65])
def test_put_command_refuses_an_empty_or_overlong_name(store: JobStore, name: str) -> None:
    with pytest.raises(StoreError):
        store.put_command(name)


def put_raw_command(store: JobStore, name: str, args: str) -> None:
    """A row the store's own put_command would never write: what a damaged row looks like."""
    with store._write() as conn:
        conn.execute("INSERT INTO commands (at, name, args) VALUES (?, ?, ?)", ("x", name, args))


@pytest.mark.parametrize("payload", ["not json", "[1, 2]", '"text"', "{"])
def test_a_command_row_that_cannot_be_read_does_not_lose_the_others(
    store: JobStore, payload: str
) -> None:
    """Added after review (a bug the station's builders found in the store): take_commands
    removed every waiting row and only then decoded each payload, so one row that was not a
    JSON object raised and every command taken with it was lost. Each row is now decoded on
    its own; one that cannot be read comes back with None for its arguments."""
    first = store.put_command("arm")
    put_raw_command(store, "arm", payload)
    third = store.put_command("cancel", job_id="j1")

    taken = store.take_commands()

    assert taken[0] == (first, "arm", {})
    assert taken[1][1] == "arm"
    assert taken[1][2] is None
    assert taken[2] == (third, "cancel", {"job_id": "j1"})
    assert store.take_commands() == []


def test_take_commands_takes_at_most_the_limit_oldest_first(store: JobStore) -> None:
    """Added after review (the same bug): there was no limit on how many rows one call took."""
    ids = [store.put_command("sim_tap", n=n) for n in range(7)]

    first = store.take_commands(limit=3)
    rest = store.take_commands(limit=100)

    assert [command_id for command_id, _, _ in first] == ids[:3]
    assert [command_id for command_id, _, _ in rest] == ids[3:]
    assert store.take_commands(limit=5) == []
    with pytest.raises(StoreError):
        store.take_commands(limit=0)


def test_take_command_rows_refuses_an_overlong_payload_and_returns_timestamps(
    store: JobStore,
) -> None:
    first = store.put_command("arm")
    put_raw_command(store, "arm", '{"pad": "' + ("x" * 5000) + '"}')
    third = store.put_command("cancel", job_id="j1")

    rows = store.take_command_rows(limit=10)

    assert len(rows) == 3
    assert rows[0][0] == first
    assert rows[0][1].endswith("Z")
    assert rows[0][2:] == ("arm", {})
    assert rows[1][2] == "arm"
    assert rows[1][3] is None
    assert rows[2][0] == third
    assert rows[2][2:] == ("cancel", {"job_id": "j1"})


def test_recent_audit_turns_damaged_json_into_store_error(store: JobStore) -> None:
    store.audit("tap")
    with store._write() as conn:
        conn.execute("UPDATE audit SET fields = 'not-json'")

    with pytest.raises(StoreError):
        store.recent_audit(10)


def test_recover_after_restart_discards_commands_left_from_before(store: JobStore) -> None:
    store.put_command("arm")

    store.recover_after_restart()

    assert store.take_commands() == []
    later = store.put_command("cancel", job_id="j1")
    assert store.take_commands() == [(later, "cancel", {"job_id": "j1"})]


# ------------------------------------------------------------------------ open / close


def test_a_closed_store_refuses_work(store: JobStore) -> None:
    store.add_job(make_job(), ART)
    store.close()

    with pytest.raises(StoreError):
        store.get_job("j1", 1)
    with pytest.raises(StoreError):
        store.add_job(make_job("j2"), ART)
    store.close()  # a second close is harmless


def test_a_store_in_memory_is_shared_by_the_threads_of_one_store(clock: Clock) -> None:
    store = JobStore(":memory:", clock=clock)
    try:
        store.add_job(make_job("a"), ART)
        seen: list[Job | None] = []
        worker = threading.Thread(target=lambda: seen.append(store.get_job("a", 1)))
        worker.start()
        worker.join()

        assert seen[0] is not None
        assert seen[0].id == "a"
    finally:
        store.close()
