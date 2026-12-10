"""The web page's own record: its jobs, what the station said about them, uploads, password."""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

from laserstation.spool import SpoolEvent
from laserstation.web.store import FINAL_STAGES, WebStore

SVG = b'<svg xmlns="http://www.w3.org/2000/svg"/>'


@pytest.fixture
def store(tmp_path: Path) -> WebStore:
    opened = WebStore(tmp_path / "web.db")
    yield opened
    opened.close()


def add(store: WebStore, job_id: str = "web-1", attempt: int = 1, created: str = "T1") -> None:
    store.add_job(
        job_id,
        attempt,
        label="NESS",
        material="gold",
        artwork=SVG,
        placement={"cx_mm": 40.0},
        estimate_s=12.5,
        upload_name="logo.svg",
        created_at=created,
    )


def event(event_id: str, kind: str, detail: str = "", job_id: str = "web-1") -> SpoolEvent:
    return SpoolEvent(
        event_id=event_id * 32, job_id=job_id, attempt=1, type=kind, at="T", detail=detail
    )


def test_a_job_round_trips_with_its_artwork(store: WebStore) -> None:
    add(store)
    job = store.get_job("web-1", 1)
    assert job is not None
    assert (job.label, job.material, job.upload_name, job.estimate_s) == (
        "NESS",
        "gold",
        "logo.svg",
        12.5,
    )
    assert job.stage == "sent"
    assert job.placement == {"cx_mm": 40.0}
    assert store.artwork(job.artwork_sha256) == SVG
    assert store.get_job("web-1", 2) is None


def test_record_event_is_idempotent_and_moves_the_stage(store: WebStore) -> None:
    add(store)
    assert store.record_event(event("a", "received")) is True
    assert store.record_event(event("a", "received")) is False
    assert store.get_job("web-1", 1).stage == "received"
    assert store.record_event(event("b", "rejected", "The artwork leaves the window.")) is True
    job = store.get_job("web-1", 1)
    assert job.stage == "rejected"
    assert job.detail == "The artwork leaves the window."
    assert [e[0] for e in job.events] == ["received", "rejected"]


def test_a_final_result_is_never_replaced_by_a_waiting_stage(store: WebStore) -> None:
    add(store)
    store.record_event(event("a", "done"))
    assert store.set_stage("web-1", 1, "queued") is False
    assert store.get_job("web-1", 1).stage == "done"
    assert "done" in FINAL_STAGES


def test_started_is_not_replaced_by_the_red_dot(store: WebStore) -> None:
    add(store)
    store.set_stage("web-1", 1, "marking")
    store.record_event(event("a", "started"))
    assert store.set_stage("web-1", 1, "previewing") is False
    assert store.get_job("web-1", 1).stage == "started"
    store.record_event(event("b", "interrupted", "The station restarted."))
    assert store.get_job("web-1", 1).stage == "interrupted"


def test_the_red_dot_may_go_back_to_ready(store: WebStore) -> None:
    add(store)
    store.set_stage("web-1", 1, "previewing")
    assert store.set_stage("web-1", 1, "ready") is True
    assert store.get_job("web-1", 1).stage == "ready"


def test_an_inferred_end_gives_way_to_the_real_result(store: WebStore) -> None:
    add(store)
    store.set_stage("web-1", 1, "lost", "The station took this job but has said nothing about it.")
    store.record_event(event("a", "done"))
    job = store.get_job("web-1", 1)
    assert job.stage == "done"
    assert job.detail == ""


def test_jobs_are_listed_newest_first_by_the_order_they_were_added(store: WebStore) -> None:
    add(store, "web-a", created="2026-11-19T10:00:00Z")
    add(store, "web-b", created="2019-01-01T00:00:00Z")  # the clock went back
    add(store, "web-a", attempt=2, created="2026-11-19T10:05:00Z")
    assert [(j.job_id, j.attempt) for j in store.jobs()] == [
        ("web-a", 2),
        ("web-b", 1),
        ("web-a", 1),
    ]
    assert store.attempts("web-a") == [1, 2]
    assert store.attempts("web-z") == []


def test_an_event_for_an_unknown_job_is_still_recorded(store: WebStore) -> None:
    assert store.record_event(event("c", "done", job_id="web-gone")) is True
    assert store.record_event(event("c", "done", job_id="web-gone")) is False


def test_an_event_recorded_before_add_job_still_moves_the_job(store: WebStore) -> None:
    assert store.record_event(event("e", "received", job_id="web-early")) is True
    add(store, "web-early")
    job = store.get_job("web-early", 1)
    assert job is not None
    assert job.stage == "received"
    assert [entry[0] for entry in job.events] == ["received"]


def test_cancel_asked_is_kept(store: WebStore) -> None:
    add(store)
    store.mark_cancel_asked("web-1", 1)
    assert store.get_job("web-1", 1).cancel_asked is True


def test_uploads_and_checks_round_trip(store: WebStore) -> None:
    upload_id = store.add_upload(
        "logo.svg",
        SVG,
        width_mm=26.458,
        height_mm=13.229,
        colours=["#000000", "#ffffff"],
        default_colours=["#000000"],
        now=1000.0,
    )
    upload = store.get_upload(upload_id)
    assert upload is not None
    assert (upload.name, upload.data, upload.colours) == ("logo.svg", SVG, ("#000000", "#ffffff"))
    sha = store.add_check(upload_id, {"cx_mm": 40.0}, b"<svg/>", {"refusal": None}, now=1000.0)
    check = store.get_check(sha)
    assert check is not None
    assert (check.upload_id, check.profile, check.report) == (
        upload_id,
        b"<svg/>",
        {"refusal": None},
    )
    assert store.get_check("0" * 64) is None
    assert store.get_upload("u-none") is None


def test_prune_drops_old_drafts_but_keeps_jobs_and_artwork(store: WebStore) -> None:
    upload_id = store.add_upload(
        "a.svg", SVG, width_mm=1, height_mm=1, colours=[], default_colours=[], now=0.0
    )
    sha = store.add_check(upload_id, {}, b"<svg/>", {}, now=0.0)
    add(store)
    store.prune(now=8 * 86400.0)
    assert store.get_upload(upload_id) is None
    assert store.get_check(sha) is None
    job = store.get_job("web-1", 1)
    assert store.artwork(job.artwork_sha256) == SVG


def test_the_password_hash_is_kept_across_reopening(tmp_path: Path) -> None:
    first = WebStore(tmp_path / "web.db")
    assert first.password_hash() is None
    assert first.auth_mode() == "unconfigured"
    first.set_password_hash("scrypt$1$2$3$aa$bb")
    assert first.auth_mode() == "password"
    first.close()
    second = WebStore(tmp_path / "web.db")
    assert second.password_hash() == "scrypt$1$2$3$aa$bb"
    assert second.auth_mode() == "password"
    second.close()


def test_auth_mode_transitions_and_persists_meta_keys(tmp_path: Path) -> None:
    import sqlite3  # noqa: PLC0415

    db_path = tmp_path / "web.db"
    store = WebStore(db_path)
    try:
        assert store.auth_mode() == "unconfigured"
        store.set_passwordless()
        assert store.auth_mode() == "none"
        assert store.password_hash() is None

        store.set_password_hash("scrypt$1$2$3$cc$dd")
        assert store.auth_mode() == "password"
        assert store.password_hash() == "scrypt$1$2$3$cc$dd"

        store.set_passwordless()
        assert store.auth_mode() == "none"
        assert store.password_hash() is None
    finally:
        store.close()

    raw = sqlite3.connect(str(db_path))
    try:
        meta = dict(raw.execute("SELECT key, value FROM meta").fetchall())
        assert meta["auth_mode"] == "none"
        assert set(meta) == {"auth_mode", "store_id"}
    finally:
        raw.close()

    reopened = WebStore(db_path)
    try:
        assert reopened.auth_mode() == "none"
        assert reopened.password_hash() is None
        reopened.set_password_hash("scrypt$1$2$3$ee$ff")
    finally:
        reopened.close()

    raw = sqlite3.connect(str(db_path))
    try:
        meta = dict(raw.execute("SELECT key, value FROM meta").fetchall())
        assert meta["password_hash"] == "scrypt$1$2$3$ee$ff"
        assert meta["auth_mode"] == "password"
        assert set(meta) == {"password_hash", "auth_mode", "store_id"}
    finally:
        raw.close()


def test_every_change_is_on_disk_before_it_returns(store: WebStore) -> None:
    """An event is acknowledged right after it is recorded, and the station then forgets it:
    a commit that a power cut could still undo would lose the station's word for good."""
    assert store.synchronous() == "full"


def test_only_the_newest_uploads_and_checks_are_kept(store: WebStore) -> None:
    """Uploads are kept on the SD card the station's journal lives on: their number is capped,
    newest by the order of adding, whatever the clock says."""
    from laserstation.web.store import MAX_CHECKS, MAX_UPLOADS  # noqa: PLC0415

    uploads = [
        store.add_upload(
            f"{n}.svg", SVG, width_mm=1, height_mm=1, colours=[], default_colours=[], now=1000.0
        )
        for n in range(MAX_UPLOADS + 5)
    ]
    checks = [
        store.add_check(uploads[-1], {}, f"<svg>{n}</svg>".encode(), {}, now=1000.0)
        for n in range(MAX_CHECKS + 5)
    ]
    store.prune(now=1000.0)
    assert [store.get_upload(u) is not None for u in uploads] == [False] * 5 + [True] * MAX_UPLOADS
    assert [store.get_check(c) is not None for c in checks] == [False] * 5 + [True] * MAX_CHECKS


# ------------------------------------------------------------------------ saved designs

DESIGN_TEXT = '{"version":1,"objects":[{"type":"stamp","stamp":"star","x":40,"y":30,"size":16}]}'


def test_a_saved_design_round_trips(store: WebStore) -> None:
    design_id = store.add_design("Lucky star", DESIGN_TEXT)
    assert design_id is not None
    assert len(design_id) == 17
    assert design_id[0] == "d"
    int(design_id[1:], 16)
    assert store.get_design(design_id) == ("Lucky star", DESIGN_TEXT)
    assert store.get_design("d" + "0" * 16) is None


def test_saved_designs_are_listed_newest_first_without_bodies(store: WebStore) -> None:
    first = store.add_design("one", DESIGN_TEXT)
    second = store.add_design("twø", '{"objects":[],"name":"é"}')
    assert store.designs() == [
        (second, "twø", len('{"objects":[],"name":"é"}'.encode())),
        (first, "one", len(DESIGN_TEXT)),
    ]


def test_a_saved_design_can_be_renamed_overwritten_and_deleted(store: WebStore) -> None:
    design_id = store.add_design("one", DESIGN_TEXT)
    assert store.update_design(design_id, name="uno") is True
    assert store.get_design(design_id) == ("uno", DESIGN_TEXT)
    assert store.update_design(design_id, design='{"objects":[]}') is True
    assert store.get_design(design_id) == ("uno", '{"objects":[]}')
    assert store.update_design("d" + "0" * 16, name="x") is False
    assert store.delete_design(design_id) is True
    assert store.delete_design(design_id) is False
    assert store.get_design(design_id) is None
    assert store.designs() == []


def test_at_most_max_designs_are_kept(store: WebStore) -> None:
    from laserstation.web.store import MAX_DESIGNS  # noqa: PLC0415

    assert MAX_DESIGNS == 100
    ids = [store.add_design(f"{n}", '{"objects":[]}') for n in range(MAX_DESIGNS)]
    assert None not in ids
    assert store.add_design("one more", '{"objects":[]}') is None
    assert len(store.designs()) == MAX_DESIGNS
    store.delete_design(ids[0])
    assert store.add_design("one more", '{"objects":[]}') is not None


def test_pruning_leaves_saved_designs_alone(store: WebStore) -> None:
    design_id = store.add_design("keep", DESIGN_TEXT)
    store.prune(now=10.0**10)
    assert store.get_design(design_id) is not None


def test_an_old_database_gains_the_designs_table_on_open(tmp_path: Path) -> None:
    import sqlite3  # noqa: PLC0415

    path = tmp_path / "old.db"
    old = sqlite3.connect(str(path))
    old.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    old.execute("INSERT INTO meta VALUES ('password', 'kept')")
    old.commit()
    old.close()
    opened = WebStore(path)
    try:
        assert opened.password_hash() == "kept"
        assert opened.auth_mode() == "password"
        assert opened.add_design("new", DESIGN_TEXT) is not None
    finally:
        opened.close()


def add_designed(
    store: WebStore, job_id: str, design: dict | None, placement: dict | None = None
) -> None:
    store.add_job(
        job_id,
        1,
        label="NESS",
        material="gold",
        artwork=SVG,
        placement={"cx_mm": 40.0} if placement is None else placement,
        estimate_s=None,
        upload_name="design.svg",
        created_at="T2",
        design=design,
    )


def test_the_job_list_says_whether_a_design_is_kept_without_carrying_it(store: WebStore) -> None:
    design = {"version": 1, "objects": [{"type": "stamp", "stamp": "star"}]}
    add_designed(store, "web-2", design)
    add(store)
    listed = {job.job_id: job for job in store.jobs()}
    assert listed["web-2"].has_design is True
    assert listed["web-2"].placement == {"cx_mm": 40.0}
    assert listed["web-1"].has_design is False
    assert [job.has_design for job in store.jobs_in(["sent"])] == [True, False]
    full = store.get_job("web-2", 1)
    assert full.has_design is True
    assert full.placement == {"cx_mm": 40.0}
    assert store.job_design("web-2", 1) == design
    assert store.job_design("web-1", 1) is None
    assert store.job_design("web-9", 1) is None


def test_a_design_inside_the_placement_is_never_kept_there(store: WebStore) -> None:
    design = {"version": 1, "objects": []}
    add_designed(store, "web-2", None, placement={"cx_mm": 40.0, "design": design})
    add_designed(store, "web-3", design, placement={"cx_mm": 40.0, "design": design})
    for job in [*store.jobs(), store.get_job("web-2", 1), store.get_job("web-3", 1)]:
        assert "design" not in job.placement
    assert store.get_job("web-2", 1).has_design is False
    assert store.job_design("web-2", 1) is None
    assert store.job_design("web-3", 1) == design


def test_only_the_newest_job_designs_are_kept(store: WebStore) -> None:
    from laserstation.web.store import MAX_JOB_DESIGNS  # noqa: PLC0415

    assert MAX_JOB_DESIGNS == 200
    for n in range(MAX_JOB_DESIGNS + 3):
        add_designed(store, f"web-{n}", {"objects": [], "n": n})
    assert store.job_design("web-0", 1) is None
    assert store.job_design("web-2", 1) is None
    assert store.job_design("web-3", 1) == {"objects": [], "n": 3}
    newest = MAX_JOB_DESIGNS + 2
    assert store.job_design(f"web-{newest}", 1) == {"objects": [], "n": newest}
    listed = store.jobs(limit=1000)
    assert sum(job.has_design for job in listed) == MAX_JOB_DESIGNS
    assert store.get_job("web-0", 1) is not None


def test_designs_kept_in_old_placements_move_out_when_the_store_opens(tmp_path: Path) -> None:
    import sqlite3  # noqa: PLC0415

    path = tmp_path / "web.db"
    WebStore(path).close()
    design = {"version": 1, "objects": [{"type": "stamp", "stamp": "star"}]}
    raw = sqlite3.connect(str(path))
    for seq, (job_id, placement) in enumerate(
        [
            ("web-1", json.dumps({"cx_mm": 40.0, "design": design})),
            ("web-2", json.dumps({"cx_mm": 41.0})),
            ("web-3", json.dumps({"cx_mm": 42.0, "design": "not an object"})),
            ("web-4", '{"design": broken'),
        ]
    ):
        raw.execute(
            "INSERT INTO jobs (job_id, attempt, label, material, artwork_sha256, created_at, "
            "placement, estimate_s, upload_name, stage) "
            "VALUES (?, 1, 'NESS', 'gold', 'x', ?, ?, NULL, 'a.svg', 'sent')",
            (job_id, f"T{seq}", placement),
        )
    raw.commit()
    raw.close()
    for again in (False, True):
        opened = WebStore(path)
        try:
            # opened again with nothing left to move, the store writes nothing
            assert (opened._db.total_changes == 0) is again
            assert opened.job_design("web-1", 1) == design
            assert opened.get_job("web-1", 1).placement == {"cx_mm": 40.0}
            assert opened.get_job("web-1", 1).has_design is True
            assert opened.get_job("web-2", 1).placement == {"cx_mm": 41.0}
            assert opened.get_job("web-3", 1).placement == {"cx_mm": 42.0}
            assert opened.job_design("web-3", 1) is None
        finally:
            opened.close()
    raw = sqlite3.connect(str(path))
    assert raw.execute("SELECT placement FROM jobs WHERE job_id = 'web-4'").fetchone() == (
        '{"design": broken',
    )
    assert raw.execute("SELECT COUNT(*) FROM job_designs").fetchone() == (1,)
    raw.close()


def test_the_job_list_stays_quick_with_many_large_designs(store: WebStore) -> None:
    """60 jobs, each with a 900,000-byte design: the list answers in under a second, and its SQL
    runs no JSON function.

    While the designs were kept inside each job's placement, every read of the list ran SQLite's
    JSON functions over all 54 MB of them. That took far longer: about 0.05 s per read on the dev
    PC (measured 2026-11-22), against under 0.005 s now, and a Raspberry Pi is several times
    slower, every 1.5 s. The SQL check catches a return to that even on a fast PC."""
    design = {"version": 1, "objects": [{"type": "text", "text": "x" * 900_000}]}
    for n in range(60):
        add_designed(store, f"web-{n}", design)
    statements: list[str] = []
    store._db.set_trace_callback(statements.append)
    started = time.perf_counter()
    listed = store.jobs()
    elapsed = time.perf_counter() - started
    store._db.set_trace_callback(None)
    assert statements
    assert not [text for text in statements if "json" in text.lower()]
    assert len(listed) == 60
    assert all(job.has_design for job in listed)
    assert all("design" not in job.placement for job in listed)
    assert elapsed < 1.0, f"The job list took {elapsed:.2f} s."


def test_reset_auth_returns_password_and_passwordless_back_to_unconfigured(
    store: WebStore,
) -> None:
    store.set_password_hash("scrypt$16384$8$1$aa$bb")
    assert store.auth_mode() == "password"
    store.reset_auth()
    assert store.auth_mode() == "unconfigured"
    assert store.password_hash() is None

    store.set_passwordless()
    assert store.auth_mode() == "none"
    store.reset_auth()
    assert store.auth_mode() == "unconfigured"
    assert store.password_hash() is None


def test_store_id_is_persistent_unique_and_rotates_on_reset_auth(tmp_path: Path) -> None:
    path_a = tmp_path / "a.db"
    path_b = tmp_path / "b.db"
    store_a = WebStore(path_a)
    try:
        first_id = store_a.store_id()
        assert len(first_id) == 16
        assert all(ch in "0123456789abcdef" for ch in first_id)
    finally:
        store_a.close()

    reopened = WebStore(path_a)
    try:
        assert reopened.store_id() == first_id
        reopened.reset_auth()
        rotated_id = reopened.store_id()
        assert len(rotated_id) == 16
        assert all(ch in "0123456789abcdef" for ch in rotated_id)
        assert rotated_id != first_id
    finally:
        reopened.close()

    store_b = WebStore(path_b)
    try:
        assert store_b.store_id() not in {first_id, rotated_id}
    finally:
        store_b.close()
