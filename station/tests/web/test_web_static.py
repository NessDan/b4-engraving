"""The page's static files: which names are served, with which types and headers, and what not."""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path

import pytest
from test_web_server import Page

import laserstation
from laserstation.web import server
from laserstation.web.server import _PUBLIC, ROUTES

STATIC = Path(laserstation.__file__).resolve().parent / "web" / "static"


@pytest.fixture
def page(tmp_path: Path) -> Iterator[Page]:
    made = Page(tmp_path, require_password=False)
    yield made
    made.close()


@pytest.fixture
def locked(tmp_path: Path) -> Iterator[Page]:
    made = Page(tmp_path, require_password=True)
    yield made
    made.close()


def _check_served(page: Page, path: str, kind: str, on_disk: Path) -> None:
    status, headers, body = page.request("GET", path)
    assert status == 200, path
    assert headers["Content-Type"].split(";")[0] == kind, path
    assert headers["X-Content-Type-Options"] == "nosniff"
    assert "default-src 'self'" in headers["Content-Security-Policy"]
    assert "frame-ancestors 'none'" in headers["Content-Security-Policy"]
    assert body == on_disk.read_bytes()


def test_every_script_and_page_in_the_folder_is_served_with_its_type(page: Page) -> None:
    kinds = {
        ".js": "text/javascript",
        ".css": "text/css",
        ".html": "text/html",
        ".json": "application/json",
    }
    found = 0
    for file in sorted(STATIC.iterdir()):
        if file.is_file() and file.suffix in kinds:
            _check_served(page, f"/static/{file.name}", kinds[file.suffix], file)
            found += 1
    assert found >= 4


def test_the_fonts_and_their_licence_are_served(page: Page) -> None:
    fonts = STATIC / "fonts"
    _check_served(
        page, "/static/fonts/IBMPlexMono-Bold.ttf", "font/ttf", fonts / "IBMPlexMono-Bold.ttf"
    )
    _check_served(
        page, "/static/fonts/IBMPlexMono-Regular.ttf", "font/ttf", fonts / "IBMPlexMono-Regular.ttf"
    )
    _check_served(page, "/static/fonts/OFL.txt", "text/plain", fonts / "OFL.txt")
    _check_served(page, "/static/fonts/fonts.json", "application/json", fonts / "fonts.json")


def test_the_font_manifest_names_files_that_exist() -> None:
    manifest = json.loads((STATIC / "fonts" / "fonts.json").read_text(encoding="utf-8"))
    assert "plex" in [entry["id"] for entry in manifest]
    for entry in manifest:
        for key in ("file", "bold", "licence"):
            if key in entry:
                assert (STATIC / "fonts" / entry[key]).is_file()
                assert server.FONT_NAME.fullmatch(entry[key]), entry[key]
    assert server.FONT_NAME.fullmatch("samples.json")
    assert server.FONT_NAME.fullmatch("SOURCES.txt")


def test_the_fonts_need_no_login_but_the_api_does(locked: Page) -> None:
    locked.store.set_password_hash("x")  # any stored hash: a password is set
    assert locked.request("GET", "/static/fonts/fonts.json")[0] == 200
    assert locked.request("GET", "/static/app.js")[0] == 200
    assert locked.request("GET", "/api/v1/status")[0] == 401


@pytest.mark.parametrize(
    "path",
    [
        "/static/../server.py",
        "/static/%2e%2e/server.py",
        "/static/..%2fserver.py",
        "/static/fonts/../app.js",
        "/static/fonts/..%2f..%2fserver.py",
        "/static/fonts/%2e%2e/app.js",
        "/static//etc/passwd",
        "/static/fonts/sub/x.ttf",
        "/static/APP.JS",
        "/static/App.js",
        "/static/app.JS",
        "/static/fonts/ibmplexmono-bold.ttf",
        "/static/fonts/IBMPLEXMONO-BOLD.TTF",
        "/static/app.js.map",
        "/static/app.py",
        "/static/app.svg",
        "/static/.app.js",
        "/static/-app.js",
        "/static/app_x.js",
        "/static/missing.js",
        "/static/con.js",
        "/static/nul.json",
        "/static/fonts/con.ttf",
        "/static/fonts/IBMPlexMono-Bold.otf",
        "/static/fonts/IBMPlexMono-Bold.woff2",
        "/static/fonts/x.html",
        "/static/fonts/fonts.js",
        "/static/fonts",
        "/static/fonts/",
        "/static/",
        "/static/app.js/",
        "/static/app.js%00.css",
        "/static/fonts/OFL.txt%00",
    ],
)
def test_other_names_are_not_found(page: Page, path: str) -> None:
    status, headers, _body = page.request("GET", path)
    assert status == 404, path
    assert headers["X-Content-Type-Options"] == "nosniff"


def test_a_name_with_a_valid_shape_but_no_file_is_not_found(page: Page) -> None:
    assert page.request("GET", "/static/no-such-file.css")[0] == 404
    assert page.request("GET", "/static/fonts/NoSuch-Font.ttf")[0] == 404


def test_a_folder_named_like_a_file_is_not_served(
    page: Page, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = tmp_path / "static"
    (folder / "zz-folder.js").mkdir(parents=True)
    (folder / "zz-file.js").write_text("x", encoding="utf-8")
    monkeypatch.setattr(server, "STATIC", folder)
    assert page.request("GET", "/static/zz-file.js")[0] == 200
    assert page.request("GET", "/static/zz-folder.js")[0] == 404


def test_static_files_are_only_read(page: Page) -> None:
    assert page.request("POST", "/static/app.js", {})[0] == 404
    assert page.request("POST", "/static/fonts/fonts.json", {})[0] == 404


def test_static_files_carry_an_etag_and_answer_304_and_head(page: Page) -> None:
    status, headers, body = page.request("GET", "/static/app.js")
    assert status == 200
    etag = headers["ETag"]
    assert etag.startswith('"')
    assert etag.endswith('"')

    status_304, headers_304, body_304 = page.request(
        "GET", "/static/app.js", headers={"If-None-Match": etag}
    )
    assert status_304 == 304
    assert body_304 == b""
    assert headers_304["ETag"] == etag
    assert headers_304["X-Content-Type-Options"] == "nosniff"
    assert "default-src 'self'" in headers_304["Content-Security-Policy"]

    status_head, headers_head, body_head = page.request("HEAD", "/static/app.js")
    assert status_head == 200
    assert body_head == b""
    assert headers_head["Content-Length"] == str(len(body))


def test_the_routes_list_the_fonts_and_the_design_check() -> None:
    assert ("GET", "/static/fonts/{font}") in ROUTES
    assert ("POST", "/api/v1/designs/check") in ROUTES
    assert "/static/fonts/{font}" in _PUBLIC
    assert "/api/v1/designs/check" not in _PUBLIC
