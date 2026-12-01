"""Tests for live-tunable Red Preview settings across spool, job store, web API, and station."""

from __future__ import annotations

import hashlib
import queue
import time
import tomllib
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest
from test_web_server import PROFILE, Page

from laserstation.config import station_config_from_dict
from laserstation.interlock import GateState
from laserstation.jobs.store import JobStore
from laserstation.laserloop import LoopReport, LoopSnapshot
from laserstation.lmc.link import LinkMode
from laserstation.model import Job, JobState
from laserstation.spool import Spool, SpoolJob, SpoolStatus, check_preview_settings
from laserstation.station import Station
from laserstation.ui.indicator import RecordingIndicator

EXAMPLE = Path(__file__).resolve().parents[2] / "config" / "station.example.toml"
SMALL_SVG = (
    b'<?xml version="1.0" encoding="UTF-8"?>\n'
    b'<svg xmlns="http://www.w3.org/2000/svg" width="90mm" height="90mm" viewBox="0 0 90 90" '
    b'data-engraving-profile="1"><path d="M30 25 L40 25 L40 30 L30 30 Z"/></svg>\n'
)


@pytest.fixture
def page(tmp_path: Path) -> Iterator[Page]:
    made = Page(tmp_path, require_password=False)
    yield made
    made.close()


# ---------------------------------------------------------------------------- spool & store


def test_spool_preview_settings_validation_and_roundtrip(tmp_path: Path) -> None:
    spool = Spool(tmp_path / "spool")
    spool.ensure_layout()
    job = SpoolJob(
        job_id="web-20261201-010203-abcdef",
        attempt=1,
        kind="order",
        label="AB",
        order_ref="web",
        material="gold",
        artwork_sha256=hashlib.sha256(PROFILE).hexdigest(),
        artwork_svg=PROFILE,
        preview={"speed_mm_s": 5500, "outline": True, "tolerance_mm": 0.6},
    )
    assert spool.write_job(job) is True
    taken = spool.take_jobs()
    assert len(taken) == 1
    parsed, problem, _path = taken[0]
    assert problem == ""
    assert parsed is not None
    assert parsed.preview == {"speed_mm_s": 5500.0, "outline": True, "tolerance_mm": 0.6}


def test_spool_state_preview_file_roundtrip_and_survives_status_sweep(tmp_path: Path) -> None:
    spool = Spool(tmp_path / "spool")
    spool.ensure_layout()
    assert spool.read_preview_settings() is None

    spool.write_preview_settings({"speed_mm_s": 7500, "outline": False, "tolerance_mm": 0.6})
    assert spool.read_preview_settings() == {
        "speed_mm_s": 7500.0,
        "outline": False,
        "tolerance_mm": 0.6,
    }

    # write_status sweeps junk files from state/ but must preserve preview.json.
    junk = tmp_path / "spool" / "state" / "stray.txt"
    junk.write_text("junk", encoding="ascii")
    spool.write_status(
        SpoolStatus(station={"mode": "laser_off"}, have=(), written_at="2026-12-01T00:00:00Z")
    )
    assert not junk.exists()
    assert spool.read_preview_settings() == {
        "speed_mm_s": 7500.0,
        "outline": False,
        "tolerance_mm": 0.6,
    }

    # Writing None removes preview.json cleanly.
    spool.write_preview_settings(None)
    assert spool.read_preview_settings() is None


@pytest.mark.parametrize(
    "bad",
    [
        "fast",
        {"unknown": 1},
        {"speed_mm_s": True},
        {"speed_mm_s": 50},
        {"speed_mm_s": 50000},
        {"speed_mm_s": float("nan")},
        {"outline": 1},
        {"tolerance_mm": 0.01},
        {"tolerance_mm": 5.0},
    ],
)
def test_spool_rejects_invalid_preview_settings(bad: object) -> None:
    with pytest.raises(ValueError, match="Preview"):
        check_preview_settings(bad)


def test_job_store_persists_preview_json(tmp_path: Path) -> None:
    store = JobStore(tmp_path / "station.db")
    try:
        job = Job(
            id="web-1",
            attempt=1,
            source="backend",
            kind="order",
            label="AB",
            order_ref="web",
            material="gold",
            artwork_sha256=hashlib.sha256(PROFILE).hexdigest(),
            state=JobState.QUEUED,
            created_at="",
        )
        raw = '{"speed_mm_s":6000.0,"outline":false,"tolerance_mm":0.6}'
        assert store.add_job(job, PROFILE, preview_json=raw) is True
        assert store.get_preview_json("web-1", 1) == raw
    finally:
        store.close()


# ---------------------------------------------------------------------------- web API


def test_preview_settings_get_save_reset_writes_spool_state(page: Page) -> None:
    status, data = page.json("GET", "/api/v1/preview-settings")
    assert status == 200
    assert data["speed_mm_s"] == 4000.0
    assert data["outline"] is True
    assert data["tolerance_mm"] == 0.25
    assert data["station_allows_outline"] is True
    assert page.spool.read_preview_settings() is None

    # Save custom preview settings -> persisted in WebStore AND spool/state/preview.json
    status, saved = page.json(
        "POST",
        "/api/v1/preview-settings",
        {"speed_mm_s": 6500, "outline": False, "tolerance_mm": 0.6},
    )
    assert status == 200
    assert saved["speed_mm_s"] == 6500.0
    assert saved["outline"] is False
    assert saved["tolerance_mm"] == 0.6
    assert page.spool.read_preview_settings() == {
        "speed_mm_s": 6500.0,
        "outline": False,
        "tolerance_mm": 0.6,
    }

    # Status carries the active preview settings
    status, st = page.json("GET", "/api/v1/status")
    assert status == 200
    assert st["preview_settings"]["speed_mm_s"] == 6500.0
    assert st["preview_settings"]["outline"] is False

    # Invalid settings are refused cleanly with 400 and leave spool unchanged
    status, err = page.json("POST", "/api/v1/preview-settings", {"speed_mm_s": 99999})
    assert status == 400
    assert "error" in err
    assert page.spool.read_preview_settings()["speed_mm_s"] == 6500.0  # type: ignore[index]

    # Reset restores station.toml defaults and removes spool/state/preview.json
    status, reset = page.json("POST", "/api/v1/preview-settings", {"reset": True})
    assert status == 200
    assert reset["speed_mm_s"] == 4000.0
    assert reset["outline"] is True
    assert reset["tolerance_mm"] == 0.25
    assert page.spool.read_preview_settings() is None


# ------------------------------------------------------------------ station in-place update


class _FakeLoop:
    def __init__(self, state: GateState = GateState.PREVIEW) -> None:
        self.snapshot = LoopSnapshot(
            heartbeat=10.0,
            gate_state=state,
            fault_kind=None,
            job_digest=None,
            deadline=None,
            seconds_left=None,
            link_mode=LinkMode.PREVIEW if state is GateState.PREVIEW else LinkMode.IDLE,
            progress=None,
            warmup_left_s=0.0,
            stopped=False,
        )
        self.offers: list[tuple[object, str]] = []
        self.withdraws: list[str] = []

    def offer(self, armed: object, origin: str) -> None:
        self.offers.append((armed, origin))

    def withdraw(self, reason: str) -> None:
        self.withdraws.append(reason)

    def journal_result(self, digest: str, ok: bool, request: int) -> None:
        pass


def test_live_preview_update_reprepares_front_job_in_place_without_queue_pingpong(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Regression test for the 2-job off-by-one lag bug: with Job A and Job B both queued,
    changing live red-preview settings must rebuild Job A (attempt 1) in place at the front of
    the queue — never cancelling Job A, never bumping attempts, and never swapping behind Job B."""
    doc = tomllib.loads(EXAMPLE.read_text(encoding="utf-8"))
    for key in ("state_dir", "spool_dir", "run_dir"):
        folder = tmp_path / key
        folder.mkdir(parents=True, exist_ok=True)
        doc[key] = str(folder)
    doc["indicator"]["kind"] = "none"
    doc["display"]["kind"] = "none"
    doc["gate"]["auto_arm"] = True
    doc["gate"]["auto_preview"] = True
    config = station_config_from_dict(doc, source="test.toml")
    spool = Spool(config.spool_dir)
    spool.ensure_layout()
    store = JobStore(config.journal_path)
    inbox: queue.Queue[object] = queue.Queue()
    loop = _FakeLoop(state=GateState.SPENT)
    now = [10.0]
    prepared_calls: list[tuple[str, int, float, bool, float]] = []

    def fake_prepare(job, artwork, profile, jig, field, controller, limits, **_kw):
        prepared_calls.append(
            (
                job.id,
                job.attempt,
                controller.preview_speed_mm_s,
                controller.preview_outline,
                controller.preview_tolerance_mm,
            )
        )
        digest = f"{len(prepared_calls):064x}"
        return SimpleNamespace(
            plan=SimpleNamespace(job_id=job.id, attempt=job.attempt, material=job.material),
            mark=SimpleNamespace(digest=digest, est_seconds=5.0),
            preview=SimpleNamespace(digest=digest),
        )

    monkeypatch.setattr("laserstation.station.check_prepared", lambda *a, **kw: None)
    station = Station(
        config,
        store=store,
        spool=spool,
        loop=loop,  # type: ignore[arg-type]
        indicator=RecordingIndicator(),
        display=None,
        inbox=inbox,
        prepare=fake_prepare,  # type: ignore[arg-type]
        check_artwork=lambda *a, **kw: None,
        clock=lambda: now[0],
    )
    try:
        sha = hashlib.sha256(SMALL_SVG).hexdigest()
        for jid in ("job-a", "job-b"):
            store.add_job(
                Job(
                    id=jid,
                    attempt=1,
                    source="backend",
                    kind="order",
                    label=jid.upper(),
                    order_ref="web",
                    material="gold",
                    artwork_sha256=sha,
                    state=JobState.QUEUED,
                    created_at="",
                ),
                SMALL_SVG,
            )

        # Wait for Job A to prepare at default 4000 mm/s and be offered.
        for _ in range(20):
            station.tick()
            if loop.offers:
                break
            time.sleep(0.01)
        assert prepared_calls == [("job-a", 1, 4000.0, True, 0.25)]
        assert len(loop.offers) == 1
        first_digest = station._offer.digest  # type: ignore[union-attr]

        # Simulate laser loop entering PREVIEW on Job A.
        loop.snapshot = replace(
            loop.snapshot,
            gate_state=GateState.PREVIEW,
            link_mode=LinkMode.PREVIEW,
            job_digest=first_digest,
        )
        inbox.put(
            LoopReport(
                kind="preview_on",
                detail="",
                at=now[0],
                job_digest=first_digest,
                from_state=GateState.SPENT,
                gate_state=GateState.PREVIEW,
            )
        )
        station.tick()
        assert store.get_job("job-a", 1).state is JobState.PREVIEWING  # type: ignore[union-attr]

        # User tweaks speed to 8000 mm/s + Fast detail -> station withdraws red dot (NOT cancel).
        spool.write_preview_settings({"speed_mm_s": 8000, "outline": True, "tolerance_mm": 0.6})
        station.tick()
        assert loop.withdraws == ["Red-preview settings changed."]

        # Simulate laser loop completing withdraw (PREVIEW -> SPENT).
        loop.snapshot = replace(
            loop.snapshot,
            gate_state=GateState.SPENT,
            link_mode=LinkMode.IDLE,
            job_digest=None,
        )
        inbox.put(
            LoopReport(
                kind="withdrawn",
                detail="Red-preview settings changed.",
                at=now[0],
                job_digest=first_digest,
                from_state=GateState.PREVIEW,
                gate_state=GateState.SPENT,
            )
        )
        for _ in range(20):
            station.tick()
            if len(prepared_calls) == 2 and station._current == ("job-a", 1):
                break
            time.sleep(0.01)

        # Job A (attempt 1!) was re-prepared at 8000 mm/s in place — NOT cancelled, NOT swapped!
        assert prepared_calls[-1] == ("job-a", 1, 8000.0, True, 0.6)
        assert store.get_job("job-a", 1).state is JobState.READY  # type: ignore[union-attr]
        assert store.get_job("job-b", 1).state is JobState.QUEUED  # type: ignore[union-attr]
        assert store.get_job("job-a", 2) is None

        # After local_rearm_s (5 s), auto_arm offers Job A (attempt 1) again with 8000 mm/s!
        now[0] += 5.5
        station.tick()
        assert len(loop.offers) == 2
        assert station._offer.pair == ("job-a", 1)  # type: ignore[union-attr]

        # Safety check: if Job A is ENGRAVING/HOLDING, changing preview.json NEVER withdraws it.
        second_digest = station._offer.digest  # type: ignore[union-attr]
        loop.snapshot = replace(
            loop.snapshot,
            gate_state=GateState.HOLDING,
            link_mode=LinkMode.PREVIEW,
            job_digest=second_digest,
        )
        store.transition("job-a", 1, JobState.PREVIEWING)
        store.transition("job-a", 1, JobState.MARKING)
        spool.write_preview_settings({"speed_mm_s": 2000, "outline": False, "tolerance_mm": 0.25})
        station.tick()
        assert len(loop.withdraws) == 1  # untouched during active hold/marking!
    finally:
        store.close()
