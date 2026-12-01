"""``POST /api/v1/designs/check``: the editor's composed design, converted once at its own size."""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path

import pytest
from test_web_server import PROFILE, Page

from laserstation.web.auth import hash_password

DESIGN = (
    '<svg xmlns="http://www.w3.org/2000/svg" width="90mm" height="90mm" viewBox="0 0 90 90">'
    '<rect x="30" y="25" width="20" height="10" fill="#000000"/></svg>'
)
ROUTE = "/api/v1/designs/check"


@pytest.fixture
def page(tmp_path: Path) -> Iterator[Page]:
    made = Page(tmp_path, require_password=False)
    yield made
    made.close()


class Recorder:
    """Wraps the stand-in runner to keep what it was asked."""

    def __init__(self, page: Page) -> None:
        self.calls: list[tuple[bytes, dict]] = []
        self.inspected = 0
        inner = page.runner
        convert, inspect = inner.convert, inner.inspect

        def recording_convert(data, params, settings):  # type: ignore[no-untyped-def]
            self.calls.append((data, dict(params)))
            return convert(data, params, settings)

        def recording_inspect(data, settings):  # type: ignore[no-untyped-def]
            self.inspected += 1
            return inspect(data, settings)

        inner.convert = recording_convert  # type: ignore[method-assign]
        inner.inspect = recording_inspect  # type: ignore[method-assign]


def body(**changes: object) -> dict[str, object]:
    sent: dict[str, object] = {
        "svg": DESIGN,
        "name": "My sign",
        "material": "gold",
        "colours": ["#000000"],
    }
    sent.update(changes)
    return sent


def test_a_design_is_converted_once_at_the_face_itself(page: Page) -> None:
    recorder = Recorder(page)
    status, answer = page.json("POST", ROUTE, body())
    assert status == 200, answer
    assert recorder.inspected == 0
    assert len(recorder.calls) == 1
    data, params = recorder.calls[0]
    assert data == DESIGN.encode("utf-8")
    assert params == {
        "cx_mm": 45.0,
        "cy_mm": 45.0,
        "width_mm": 90.0,
        "height_mm": 90.0,
        "rotation_deg": 0.0,
        "colours": ["#000000"],
        "material": "gold",
    }
    assert answer["refusal"] is None
    assert len(answer["sha256"]) == 64
    assert answer["upload_id"].startswith("u")
    assert answer["paths"] == [{"d": "M30 25 L50 25 L50 35 L30 35 Z", "fill_rule": "nonzero"}]
    assert answer["ignored"] == []
    assert answer["bounds_mm"] == [30.0, 25.0, 50.0, 35.0]
    assert answer["estimate_s"] == 9.5


def test_the_design_is_kept_as_an_upload_and_a_check(page: Page) -> None:
    status, answer = page.json("POST", ROUTE, body())
    assert status == 200
    upload = page.store.get_upload(answer["upload_id"])
    assert upload is not None
    assert upload.data == DESIGN.encode("utf-8")
    assert upload.name == "My sign"
    assert (upload.width_mm, upload.height_mm) == (90.0, 90.0)
    check = page.store.get_check(answer["sha256"])
    assert check is not None
    assert check.upload_id == answer["upload_id"]
    assert check.profile == PROFILE
    assert check.report["material"] == "gold"
    assert check.placement["width_mm"] == 90.0
    assert check.placement["colours"] == ["#000000"]
    status, headers, original = page.request(
        "GET", f"/api/v1/uploads/{answer['upload_id']}/original.svg"
    )
    assert status == 200
    assert original == DESIGN.encode("utf-8")
    assert headers["Content-Security-Policy"].startswith("sandbox")


def test_a_checked_design_can_be_queued(page: Page) -> None:
    _status, answer = page.json("POST", ROUTE, body())
    status, job = page.json(
        "POST", "/api/v1/jobs", {"sha256": answer["sha256"], "material": "gold", "label": "DEMO"}
    )
    assert status == 200, job
    files = sorted((page.spool_dir / "inbox").glob("*.job.json"))
    assert len(files) == 1
    written = json.loads(files[0].read_text(encoding="ascii"))
    assert written["artwork_svg"].encode("ascii") == PROFILE
    assert written["label"] == "DEMO"


def test_the_label_defaults_to_the_designs_name(page: Page) -> None:
    _status, answer = page.json("POST", ROUTE, body(name="Lucky star"))
    status, job = page.json(
        "POST", "/api/v1/jobs", {"sha256": answer["sha256"], "material": "gold"}
    )
    assert status == 200
    assert page.store.get_job(job["job_id"], 1).label == "Lucky star"


def test_a_design_checked_for_another_material_needs_a_new_check(page: Page) -> None:
    _status, answer = page.json("POST", ROUTE, body(material=None))
    status, _job = page.json(
        "POST", "/api/v1/jobs", {"sha256": answer["sha256"], "material": "gold"}
    )
    assert status == 409


def test_a_refused_design_gives_the_sentence_and_keeps_nothing(page: Page) -> None:
    page.runner.refuse = "The artwork lies outside the engrave window."
    status, answer = page.json("POST", ROUTE, body())
    assert status == 200
    assert answer["refusal"] == "The artwork lies outside the engrave window."
    assert answer["sha256"] is None
    assert answer["upload_id"] is None
    count = page.store._db.execute("SELECT COUNT(*) FROM uploads").fetchone()[0]
    assert count == 0


def test_without_a_name_the_design_is_called_design(page: Page) -> None:
    _status, answer = page.json("POST", ROUTE, body(name=None))
    assert page.store.get_upload(answer["upload_id"]).name == "design.svg"
    _status, answer = page.json("POST", ROUTE, body(name="a/b\\..\\c\x07d"))
    assert page.store.get_upload(answer["upload_id"]).name == "cd"


@pytest.mark.parametrize(
    ("changes", "words"),
    [
        ({"svg": ""}, "empty"),
        ({"svg": None}, "SVG"),
        ({"svg": 12}, "SVG"),
        ({"svg": "<svg>\ud800</svg>"}, "SVG"),
        ({"colours": "#000000"}, "colours"),
        ({"colours": ["#00000"]}, "colours"),
        ({"colours": ["#FFFFFF"]}, "colours"),
        ({"material": "Gold!"}, "material"),
        ({"material": 3}, "material"),
        ({"name": 3}, "name"),
    ],
)
def test_a_malformed_request_is_refused(page: Page, changes: dict, words: str) -> None:
    recorder = Recorder(page)
    status, answer = page.json("POST", ROUTE, body(**changes))
    assert status == 400, answer
    assert words in answer["error"]
    assert recorder.calls == []


def test_a_body_that_is_not_json_is_refused(page: Page) -> None:
    status, _headers, answer = page.request("POST", ROUTE, raw=b"not json")
    assert status == 400
    assert "JSON" in json.loads(answer)["error"]


def test_a_body_nested_too_deeply_is_refused_plainly(page: Page) -> None:
    # json.loads raises RecursionError for this, which is not a ValueError
    status, _headers, answer = page.request("POST", ROUTE, raw=b"[" * 100_000)
    assert status == 400
    assert json.loads(answer)["error"] == "The request is nested too deeply."


def test_a_design_larger_than_other_json_is_accepted(page: Page) -> None:
    padding = "<!--" + "x" * 200_000 + "-->"
    big = DESIGN.replace("</svg>", padding + "</svg>")
    status, answer = page.json("POST", ROUTE, body(svg=big))
    assert status == 200, answer
    assert answer["sha256"] is not None


def test_other_json_routes_keep_their_small_limit(page: Page) -> None:
    status, _h, _b = page.request("POST", "/api/v1/jobs", raw=b"{" + b" " * 70_000 + b"}")
    assert status == 413


def test_a_design_over_the_limit_is_refused(page: Page) -> None:
    status, _h, _b = page.request("POST", ROUTE, raw=b"x", headers={"Content-Length": "5000001"})
    assert status == 413


def test_the_design_check_needs_the_pages_own_header(page: Page) -> None:
    recorder = Recorder(page)
    assert page.request("POST", ROUTE, body(), page_header=False)[0] == 403
    status, _h, _b = page.request("POST", ROUTE, body(), headers={"Origin": "http://evil.example"})
    assert status == 403
    status, _h, _b = page.request("POST", ROUTE, body(), headers={"Host": "evil.example"})
    assert status == 421
    assert recorder.calls == []


def test_the_design_check_needs_a_session(tmp_path: Path) -> None:
    locked = Page(tmp_path, require_password=True)
    try:
        assert locked.request("POST", ROUTE, body())[0] == 503
        locked.store.set_password_hash(hash_password("correct horse"))
        assert locked.request("POST", ROUTE, body())[0] == 401
        status, headers, _b = locked.request("POST", "/api/v1/login", {"password": "correct horse"})
        assert status == 200
        locked.cookie = headers["Set-Cookie"].split(";")[0].split("=", 1)[1]
        assert locked.json("POST", ROUTE, body())[0] == 200
    finally:
        locked.close()


def test_get_is_not_a_design_check(page: Page) -> None:
    assert page.request("GET", ROUTE)[0] == 404


# ---------------------------------------------------- the editor's design, kept with the job

EDITOR_DESIGN = {"version": 1, "objects": [{"type": "stamp", "stamp": "star", "x": 40, "y": 30}]}


def queued(page: Page, design: object = EDITOR_DESIGN) -> dict:
    sent = body() if design is None else body(design=design)
    _status, answer = page.json("POST", ROUTE, sent)
    status, job = page.json(
        "POST", "/api/v1/jobs", {"sha256": answer["sha256"], "material": "gold"}
    )
    assert status == 200, job
    return job


def status_job(page: Page, job: dict) -> dict:
    _status, answer = page.json("GET", "/api/v1/status")
    return next(
        j for j in answer["jobs"] if (j["job_id"], j["attempt"]) == (job["job_id"], job["attempt"])
    )


def test_a_design_sent_with_the_check_travels_into_the_job(page: Page) -> None:
    _status, answer = page.json("POST", ROUTE, body(design=EDITOR_DESIGN))
    assert page.store.get_check(answer["sha256"]).placement["design"] == EDITOR_DESIGN
    job = queued(page)
    listed = status_job(page, job)
    assert listed["has_design"] is True
    assert "design" not in json.dumps(listed).replace('"has_design"', "")
    assert "design" not in page.store.get_job(job["job_id"], 1).placement
    status, kept = page.json("GET", f"/api/v1/jobs/{job['job_id']}/1/design")
    assert status == 200
    assert kept == {"design": EDITOR_DESIGN}


def test_the_design_never_reaches_the_station(page: Page) -> None:
    queued(page)
    files = sorted((page.spool_dir / "inbox").glob("*.job.json"))
    assert len(files) == 1
    text = files[0].read_text(encoding="ascii")
    assert "objects" not in text
    assert "star" not in text


def test_engrave_again_keeps_the_design(page: Page) -> None:
    job = queued(page)
    page.store.set_stage(job["job_id"], 1, "done")
    status, again = page.json("POST", f"/api/v1/jobs/{job['job_id']}/again", {})
    assert status == 200, again
    assert status_job(page, again)["has_design"] is True
    status, kept = page.json("GET", f"/api/v1/jobs/{job['job_id']}/2/design")
    assert status == 200
    assert kept == {"design": EDITOR_DESIGN}


def test_a_job_without_a_design_says_so(page: Page) -> None:
    job = queued(page, design=None)
    assert status_job(page, job)["has_design"] is False
    status, answer = page.json("GET", f"/api/v1/jobs/{job['job_id']}/1/design")
    assert status == 404
    assert answer["error"] == "No design is kept with this job."
    status, answer = page.json("GET", "/api/v1/jobs/web-nothing/1/design")
    assert status == 404


@pytest.mark.parametrize(
    "design",
    [
        [],
        "text",
        {"version": 1},
        {"objects": {}},
        {"objects": ["x" * 1_000_000]},
    ],
)
def test_a_malformed_or_large_design_is_not_kept_but_the_check_goes_on(
    page: Page, design: object
) -> None:
    status, answer = page.json("POST", ROUTE, body(design=design))
    assert status == 200, answer
    assert answer["sha256"] is not None
    assert "design" not in page.store.get_check(answer["sha256"]).placement


def test_a_design_with_nan_is_not_kept_but_the_check_goes_on(page: Page) -> None:
    sent = json.dumps(body()).replace("}", ', "design": {"objects": [NaN]}}')
    status, _h, raw = page.request("POST", ROUTE, raw=sent.encode("ascii"))
    assert status == 200, raw
    answer = json.loads(raw)
    assert "design" not in page.store.get_check(answer["sha256"]).placement
    assert page.json("GET", "/api/v1/status")[0] == 200
