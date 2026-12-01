"""Saved designs: ``/api/v1/designs``, kept in the page's own database for every device."""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path

import pytest
from test_web_server import Page

from laserstation.web.auth import hash_password
from laserstation.web.server import ROUTES

DESIGN = {"version": 1, "objects": [{"type": "stamp", "stamp": "star", "x": 40, "y": 30}]}
MISSING = "d" + "0" * 16


@pytest.fixture
def page(tmp_path: Path) -> Iterator[Page]:
    made = Page(tmp_path, require_password=False)
    yield made
    made.close()


def save(page: Page, name: str = "Lucky star", design: object = DESIGN) -> str:
    status, answer = page.json("POST", "/api/v1/designs", {"name": name, "design": design})
    assert status == 200, answer
    return answer["id"]


def test_every_designs_route_is_listed() -> None:
    for route in (
        ("GET", "/api/v1/designs"),
        ("POST", "/api/v1/designs"),
        ("GET", "/api/v1/designs/{design}"),
        ("POST", "/api/v1/designs/{design}"),
        ("POST", "/api/v1/designs/{design}/delete"),
        ("GET", "/api/v1/jobs/{job}/{attempt}/design"),
    ):
        assert route in ROUTES


def test_a_design_is_saved_listed_and_opened(page: Page) -> None:
    design_id = save(page)
    assert design_id.startswith("d")
    assert len(design_id) == 17
    status, listed = page.json("GET", "/api/v1/designs")
    assert status == 200
    size = len(json.dumps(DESIGN, separators=(",", ":")).encode())
    assert listed == {"designs": [{"id": design_id, "name": "Lucky star", "bytes": size}]}
    status, opened = page.json("GET", f"/api/v1/designs/{design_id}")
    assert status == 200
    assert opened == {"id": design_id, "name": "Lucky star", "design": DESIGN}


def test_the_list_is_newest_first(page: Page) -> None:
    first = save(page, "one")
    second = save(page, "two")
    _status, listed = page.json("GET", "/api/v1/designs")
    assert [d["id"] for d in listed["designs"]] == [second, first]


def test_a_saved_design_is_renamed_overwritten_and_deleted(page: Page) -> None:
    design_id = save(page)
    path = f"/api/v1/designs/{design_id}"
    status, answer = page.json("POST", path, {"name": "  Renamed  "})
    assert status == 200, answer
    assert page.json("GET", path)[1]["name"] == "Renamed"
    other = {"version": 1, "objects": []}
    status, answer = page.json("POST", path, {"design": other})
    assert status == 200, answer
    assert page.json("GET", path)[1] == {"id": design_id, "name": "Renamed", "design": other}
    status, answer = page.json("POST", f"{path}/delete", {})
    assert status == 200, answer
    status, answer = page.json("GET", path)
    assert status == 404
    assert answer["error"] == "That design is no longer kept."
    assert page.json("GET", "/api/v1/designs")[1] == {"designs": []}


@pytest.mark.parametrize(
    ("method", "path", "body"),
    [
        ("GET", f"/api/v1/designs/{MISSING}", None),
        ("POST", f"/api/v1/designs/{MISSING}", {"name": "x"}),
        ("POST", f"/api/v1/designs/{MISSING}/delete", {}),
    ],
)
def test_a_design_that_is_not_kept_is_404(page: Page, method: str, path: str, body: object) -> None:
    status, answer = page.json(method, path, body)
    assert status == 404
    assert answer["error"] == "That design is no longer kept."


@pytest.mark.parametrize("name", ["", "   ", "x" * 81, "a\nb", "tab\there", 3, None, ["x"]])
def test_a_name_must_be_1_to_80_printable_characters(page: Page, name: object) -> None:
    status, answer = page.json("POST", "/api/v1/designs", {"name": name, "design": DESIGN})
    assert status == 400
    assert answer["error"] == "A design's name is 1 to 80 printable characters."
    assert page.store.designs() == []


def test_a_name_may_have_accents_and_80_characters(page: Page) -> None:
    save(page, "Zoë's sign")
    save(page, "x" * 80)
    assert len(page.store.designs()) == 2


@pytest.mark.parametrize(
    "design",
    [None, [], "text", {"version": 1}, {"objects": {}}, {"objects": "x"}],
)
def test_a_design_must_be_an_object_with_an_objects_list(page: Page, design: object) -> None:
    status, answer = page.json("POST", "/api/v1/designs", {"name": "x", "design": design})
    assert status == 400
    assert answer["error"] == "A design is an object with a list of objects."


def test_a_design_with_nan_is_refused(page: Page) -> None:
    raw = b'{"name": "x", "design": {"objects": [{"x": NaN}]}}'
    status, _h, answer = page.request("POST", "/api/v1/designs", raw=raw)
    assert status == 400
    assert json.loads(answer)["error"] == "A design is an object with a list of objects."


def test_a_design_with_a_lone_surrogate_is_refused(page: Page) -> None:
    raw = b'{"name": "x", "design": {"objects": [{"text": "\\ud800"}]}}'
    status, _h, answer = page.request("POST", "/api/v1/designs", raw=raw)
    assert status == 400
    assert json.loads(answer)["error"] == "A design is an object with a list of objects."


def test_a_design_up_to_a_million_bytes_is_kept_and_no_more(page: Page) -> None:
    base = len(json.dumps({"objects": [""]}, separators=(",", ":")).encode())
    fits = {"objects": ["x" * (1_000_000 - base)]}
    save(page, "big", fits)
    over = {"objects": ["x" * (1_000_001 - base)]}
    status, answer = page.json("POST", "/api/v1/designs", {"name": "x", "design": over})
    assert status == 400
    assert answer["error"] == "A design may be at most 1,000,000 bytes."
    status, answer = page.json(
        "POST", f"/api/v1/designs/{page.store.designs()[0][0]}", {"design": over}
    )
    assert status == 400


def test_the_body_may_be_up_to_1_100_000_bytes(page: Page) -> None:
    status, _h, _b = page.request(
        "POST", "/api/v1/designs", raw=b"x", headers={"Content-Length": "1100001"}
    )
    assert status == 413


def test_an_update_must_change_something(page: Page) -> None:
    design_id = save(page)
    status, answer = page.json("POST", f"/api/v1/designs/{design_id}", {})
    assert status == 400
    assert answer["error"] == "Send a new name or a new design."


def test_at_most_100_designs_are_kept(page: Page) -> None:
    for n in range(100):
        page.store.add_design(str(n), '{"objects":[]}')
    status, answer = page.json("POST", "/api/v1/designs", {"name": "x", "design": DESIGN})
    assert status == 409
    assert answer["error"] == "The page keeps at most 100 designs: delete one first."


def test_saving_a_design_sends_nothing_to_the_station(page: Page) -> None:
    save(page)
    assert list((page.spool_dir / "inbox").iterdir()) == []


DESIGN_ROUTES = [
    ("GET", "/api/v1/designs", None),
    ("POST", "/api/v1/designs", {"name": "x", "design": DESIGN}),
    ("GET", f"/api/v1/designs/{MISSING}", None),
    ("POST", f"/api/v1/designs/{MISSING}", {"name": "x"}),
    ("POST", f"/api/v1/designs/{MISSING}/delete", {}),
    ("GET", "/api/v1/jobs/web-1/1/design", None),
]


@pytest.mark.parametrize(("method", "path", "body"), DESIGN_ROUTES)
def test_every_new_route_checks_host_and_origin(
    page: Page, method: str, path: str, body: object
) -> None:
    assert page.request(method, path, body, headers={"Host": "evil.example"})[0] == 421
    if method == "POST":
        assert page.request(method, path, body, page_header=False)[0] == 403
        evil = {"Origin": "http://evil.example"}
        assert page.request(method, path, body, headers=evil)[0] == 403
    assert page.store.designs() == []


@pytest.mark.parametrize(("method", "path", "body"), DESIGN_ROUTES)
def test_every_new_route_needs_a_session(
    tmp_path: Path, method: str, path: str, body: object
) -> None:
    locked = Page(tmp_path, require_password=True)
    try:
        assert locked.request(method, path, body)[0] == 503
        locked.store.set_password_hash(hash_password("correct horse"))
        assert locked.request(method, path, body)[0] == 401
        assert locked.store.designs() == []
    finally:
        locked.close()


def test_the_page_asks_in_its_own_sheet_and_sends_the_design_with_the_check() -> None:
    static = Path(__file__).resolve().parents[2] / "src" / "laserstation" / "web" / "static"
    html = (static / "index.html").read_text(encoding="utf-8")
    script = (static / "app.js").read_text(encoding="utf-8")
    for hook in ('id="designs-open"', 'id="designs-sheet"', 'id="confirm"', 'id="pv-save"'):
        assert html.count(hook) == 1, hook
    assert "Nothing saved yet. Designs you save are kept on the Pi" in html
    for call in ("confirm(", "prompt(", "alert("):
        assert f"window.{call}" not in script
        assert f" {call}" not in script
    assert "sent.design = kept" in script
    assert "URL.revokeObjectURL" in script
    assert "has_design" in script
