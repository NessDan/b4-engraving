"""The web page's HTTP server and JSON API, as a browser on the home network meets it.

A real server on 127.0.0.1 with a real spool and store in a temporary folder. The child process
is replaced by a stand-in here: it is tested on its own (``test_web_child.py``) and needs
svgelements and seconds per call.
"""

from __future__ import annotations

import ast
import hashlib
import http.client
import json
import re
import threading
from collections.abc import Iterator
from pathlib import Path

import pytest

import laserstation
from laserstation.spool import Spool, SpoolJob
from laserstation.web.auth import LoginThrottle, Sessions, hash_password
from laserstation.web.runner import ChildError
from laserstation.web.server import ROUTES, WebApp, make_server
from laserstation.web.settings import WebConfig
from laserstation.web.stationfile import StationSettings, read_station_settings
from laserstation.web.store import WebStore
from laserstation.web.tracker import StationView

SVG_NAMESPACE = "http://www.w3.org/2000/svg"
EXAMPLE = Path(laserstation.__file__).resolve().parents[2] / "config" / "station.example.toml"
PROFILE = (
    b'<svg xmlns="http://www.w3.org/2000/svg" width="80mm" height="61mm" viewBox="0 0 80 61" '
    b'data-engraving-profile="1"><path d="M30 25 L50 25 L50 35 L30 35 Z"/></svg>'
)
UPLOAD = b'<svg xmlns="http://www.w3.org/2000/svg" width="20mm" height="10mm"><rect/></svg>'
PLACEMENT = {"cx_mm": 40.0, "cy_mm": 30.5, "width_mm": 20.0, "height_mm": 10.0, "rotation_deg": 0.0}


class FakeRunner:
    """Stands in for ``ChildRunner``: answers as the child would, at once."""

    def __init__(self) -> None:
        self.refuse: str | None = None

    def inspect(self, data: bytes, settings: StationSettings) -> dict[str, object]:
        if b"<text" in data:
            raise ChildError("The file contains a <text> element; text and images must be ...")
        return {
            "width_mm": 20.0,
            "height_mm": 10.0,
            "colours": ["#000000"],
            "default_colours": ["#000000"],
        }

    def convert(
        self, data: bytes, params: dict[str, object], settings: StationSettings
    ) -> tuple[dict[str, object], bytes | None]:
        result: dict[str, object] = {
            "refusal": self.refuse,
            "sha256": None if self.refuse else hashlib.sha256(PROFILE).hexdigest(),
            "paths": [{"d": "M30 25 L50 25 L50 35 L30 35 Z", "fill_rule": "nonzero"}],
            "engraved_shapes": 1,
            "ignored": [],
            "bounds_mm": [30.0, 25.0, 50.0, 35.0],
            "estimate_s": 9.5 if params.get("material") else None,
        }
        return result, None if self.refuse else PROFILE


def calibrated_settings(tmp: Path) -> StationSettings:
    path = tmp / "station.toml"
    path.write_text(EXAMPLE.read_text(encoding="utf-8"), encoding="utf-8")
    settings = read_station_settings(path)
    assert settings.material("gold").calibrated
    assert not settings.material("steel").calibrated
    return settings


class Page:
    """One server and a way to talk to it as the page's own JavaScript does."""

    def __init__(self, tmp: Path, *, require_password: bool, listen: str = "127.0.0.1") -> None:
        self.spool_dir = tmp / "spool"
        self.spool = Spool(self.spool_dir)
        self.spool.ensure_layout()
        self.store = WebStore(tmp / "web.db")
        self.runner = FakeRunner()
        self.netsetup_status = tmp / "netsetup-status.json"
        self.config = WebConfig(
            listen=listen,
            port=0,
            require_password=require_password,
            spool_dir=self.spool_dir,
            netsetup_status=self.netsetup_status,
            state_dir=tmp,
        )
        settings = calibrated_settings(tmp)
        self.view = StationView(
            running=True, age_s=1.0, source="run", mode="laser_off", message="Nothing to engrave."
        )
        self.app = WebApp(
            self.config,
            store=self.store,
            runner=self.runner,
            spool=self.spool,
            settings=lambda: settings,
            sessions=Sessions(),
            throttle=LoginThrottle(),
            view=lambda: self.view,
        )
        self.server = make_server(self.app, self.config)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(
            target=self.server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True
        )
        self.thread.start()
        self.cookie: str | None = None

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.store.close()

    def request(
        self,
        method: str,
        path: str,
        body: object = None,
        *,
        raw: bytes | None = None,
        headers: dict[str, str] | None = None,
        page_header: bool = True,
    ) -> tuple[int, http.client.HTTPMessage, bytes]:
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=30)
        sent = {"Host": f"127.0.0.1:{self.port}"}
        if method == "POST":
            sent["Origin"] = f"http://127.0.0.1:{self.port}"
            if page_header:
                sent["X-Laserweb"] = "1"
        if self.cookie:
            sent["Cookie"] = f"laserweb_session={self.cookie}"
        data = raw
        if body is not None:
            data = json.dumps(body).encode("ascii")
            sent["Content-Type"] = "application/json"
        sent.update(headers or {})
        connection.request(method, path, body=data, headers=sent)
        response = connection.getresponse()
        answer = response.read()
        connection.close()
        return response.status, response.headers, answer

    def json(self, method: str, path: str, body: object = None, **kw: object) -> tuple[int, dict]:
        status, _headers, answer = self.request(method, path, body, **kw)  # type: ignore[arg-type]
        return status, json.loads(answer)

    def checked(self, material: str = "gold") -> str:
        """Upload, place and check: the sha256 of the preview the page would queue."""
        status, upload = self.json(
            "POST", "/api/v1/uploads", raw=UPLOAD, headers={"X-Filename": "logo%20one.svg"}
        )
        assert status == 200, upload
        params = {**PLACEMENT, "colours": ["#000000"], "material": material}
        status, check = self.json("POST", f"/api/v1/uploads/{upload['upload_id']}/check", params)
        assert status == 200, check
        return check["sha256"]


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


def inbox(page: Page) -> list[Path]:
    return sorted((page.spool_dir / "inbox").glob("*.job.json"))


# ------------------------------------------------------------------- what every request meets


def test_a_name_that_is_not_this_page_is_refused(page: Page) -> None:
    status, _h, _b = page.request("GET", "/api/v1/health", headers={"Host": "attacker.example"})
    assert status == 421


def test_a_post_without_the_pages_own_header_is_refused(page: Page) -> None:
    status, answer = page.json("POST", "/api/v1/logout", {}, page_header=False)
    assert status == 403
    assert "page" in answer["error"]


def test_a_post_from_another_site_is_refused(page: Page) -> None:
    status, _answer = page.json(
        "POST", "/api/v1/logout", {}, headers={"Origin": "http://attacker.example"}
    )
    assert status == 403


def test_every_answer_has_the_safety_headers(page: Page) -> None:
    status, headers, _body = page.request("GET", "/api/v1/health")
    assert status == 200
    assert headers["X-Content-Type-Options"] == "nosniff"
    assert headers["X-Frame-Options"] == "DENY"
    assert headers["Referrer-Policy"] == "no-referrer"
    assert headers["Cache-Control"] == "no-store"


def test_the_api_has_no_route_that_could_fire() -> None:
    words = {part for _method, path in ROUTES for part in path.strip("/").split("/")}
    assert not words & {"arm", "fire", "start", "pedal", "frame", "laser", "power", "red"}


# --------------------------------------------------------------------------------- logging in


def test_without_a_password_the_api_says_how_to_set_one(locked: Page) -> None:
    status, answer = locked.json("GET", "/api/v1/status")
    assert status == 503
    assert "set-password" in answer["error"]
    status, session = locked.json("GET", "/api/v1/session")
    assert session == {
        "auth_mode": "unconfigured",
        "needed": True,
        "configured": False,
        "password_set": False,
        "valid": False,
    }


def test_first_boot_choose_passwordless_opens_studio(locked: Page) -> None:
    status, headers, raw = locked.request("POST", "/api/v1/password", {"mode": "none"})
    assert status == 200
    assert json.loads(raw) == {"ok": True, "auth_mode": "none"}
    assert "Set-Cookie" not in headers
    status, session = locked.json("GET", "/api/v1/session")
    assert session == {
        "auth_mode": "none",
        "needed": False,
        "configured": True,
        "password_set": False,
        "valid": True,
    }
    assert locked.json("GET", "/api/v1/status")[0] == 200
    status, setup = locked.json("GET", "/api/v1/setup")
    assert status == 200
    assert setup["web"]["auth_mode"] == "none"


def test_first_boot_set_password_and_rotate_and_disable(locked: Page) -> None:
    # Too-short password refused before storing anything.
    status, answer = locked.json(
        "POST", "/api/v1/password", {"mode": "password", "new_password": "short"}
    )
    assert status == 400
    assert "at least 8" in answer["error"]
    assert locked.store.auth_mode() == "unconfigured"

    # First-boot password setup sets cookie and protects routes.
    status, headers, raw = locked.request(
        "POST", "/api/v1/password", {"mode": "password", "new_password": "correct horse"}
    )
    assert status == 200
    assert json.loads(raw) == {"ok": True, "auth_mode": "password"}
    first_cookie = headers["Set-Cookie"].split(";")[0].split("=", 1)[1]
    assert "HttpOnly" in headers["Set-Cookie"]
    assert "SameSite=Strict" in headers["Set-Cookie"]

    # Without cookie: protected routes and password endpoint both refuse with 401.
    assert locked.json("GET", "/api/v1/status")[0] == 401
    status, answer = locked.json(
        "POST", "/api/v1/password", {"mode": "none", "current_password": "correct horse"}
    )
    assert status == 401
    assert answer["error"] == "Log in first."

    # With cookie: wrong current password refused; right current password changes password
    # and invalidates other active sessions.
    other_session = locked.app._sessions.new()
    locked.cookie = first_cookie
    assert locked.json("GET", "/api/v1/status")[0] == 200
    status, answer = locked.json(
        "POST",
        "/api/v1/password",
        {"mode": "password", "current_password": "wrong horse", "new_password": "brand new pw"},
    )
    assert status == 401
    assert answer["error"] == "Your current password is not right."

    status, headers, raw = locked.request(
        "POST",
        "/api/v1/password",
        {"mode": "password", "current_password": "correct horse", "new_password": "brand new pw"},
    )
    assert status == 200
    assert json.loads(raw) == {"ok": True, "auth_mode": "password"}
    second_cookie = headers["Set-Cookie"].split(";")[0].split("=", 1)[1]
    assert second_cookie != first_cookie
    assert locked.app._sessions.valid(first_cookie) is False
    assert locked.app._sessions.valid(other_session) is False
    locked.cookie = second_cookie
    assert locked.json("GET", "/api/v1/status")[0] == 200

    # Switch back to passwordless: expires cookie, clears sessions, opens studio.
    status, headers, raw = locked.request(
        "POST", "/api/v1/password", {"mode": "none", "current_password": "brand new pw"}
    )
    assert status == 200
    assert json.loads(raw) == {"ok": True, "auth_mode": "none"}
    assert "Max-Age=0" in headers["Set-Cookie"]
    assert locked.app._sessions.valid(second_cookie) is False
    locked.cookie = None
    assert locked.json("GET", "/api/v1/status")[0] == 200
    assert locked.json("GET", "/api/v1/setup")[1]["web"]["auth_mode"] == "none"


def test_password_change_throttles_five_wrong_current_passwords(locked: Page) -> None:
    locked.store.set_password_hash(hash_password("correct horse"))
    locked.cookie = locked.app._sessions.new()
    for _ in range(5):
        status, answer = locked.json(
            "POST", "/api/v1/password", {"mode": "none", "current_password": "wrong horse"}
        )
        assert status == 401
        assert answer["error"] == "Your current password is not right."
    status, answer = locked.json(
        "POST", "/api/v1/password", {"mode": "none", "current_password": "correct horse"}
    )
    assert status == 429
    assert "wait" in answer["error"]


def test_passwordless_mode_can_enable_password_later(locked: Page) -> None:
    locked.store.set_passwordless()
    status, headers, raw = locked.request(
        "POST", "/api/v1/password", {"mode": "password", "new_password": "fresh studio pw"}
    )
    assert status == 200
    assert json.loads(raw) == {"ok": True, "auth_mode": "password"}
    assert "Set-Cookie" in headers
    assert locked.json("GET", "/api/v1/status")[0] == 401
    locked.cookie = headers["Set-Cookie"].split(";")[0].split("=", 1)[1]
    assert locked.json("GET", "/api/v1/status")[0] == 200


def test_config_off_disables_password_endpoint_and_reports_auth_mode(page: Page) -> None:
    status, session = page.json("GET", "/api/v1/session")
    assert status == 200
    assert session == {
        "auth_mode": "config_off",
        "needed": False,
        "configured": True,
        "password_set": False,
        "valid": True,
    }
    status, answer = page.json("POST", "/api/v1/password", {"mode": "none"})
    assert status == 409
    assert "require_password = false" in answer["error"]


def test_login_gives_a_session_that_the_api_needs(locked: Page) -> None:
    locked.store.set_password_hash(hash_password("correct horse"))
    assert locked.json("GET", "/api/v1/status")[0] == 401
    status, _answer = locked.json("POST", "/api/v1/login", {"password": "wrong one"})
    assert status == 401
    status, headers, _body = locked.request("POST", "/api/v1/login", {"password": "correct horse"})
    assert status == 200
    cookie = headers["Set-Cookie"]
    assert "HttpOnly" in cookie
    assert "SameSite=Strict" in cookie
    locked.cookie = cookie.split(";")[0].split("=", 1)[1]
    assert locked.json("GET", "/api/v1/status")[0] == 200
    assert locked.json("GET", "/api/v1/session")[1]["valid"] is True
    assert locked.json("POST", "/api/v1/logout", {})[0] == 200
    assert locked.json("GET", "/api/v1/status")[0] == 401


def test_five_wrong_passwords_lock_logins(locked: Page) -> None:
    locked.store.set_password_hash(hash_password("correct horse"))
    for _ in range(5):
        assert locked.json("POST", "/api/v1/login", {"password": "nope nope"})[0] == 401
    status, answer = locked.json("POST", "/api/v1/login", {"password": "correct horse"})
    assert status == 429
    assert "wait" in answer["error"]


# ------------------------------------------------------------------------------ queueing a job


def test_upload_check_and_queue_writes_the_job_file(page: Page) -> None:
    sha = page.checked()
    status, job = page.json(
        "POST", "/api/v1/jobs", {"sha256": sha, "material": "gold", "label": "NESS"}
    )
    assert status == 200, job
    assert job["job_id"].startswith("web-")
    assert job["attempt"] == 1
    files = inbox(page)
    assert [f.name for f in files] == [f"{job['job_id']}.1.job.json"]
    written = json.loads(files[0].read_text(encoding="ascii"))
    assert sorted(written) == [
        "artwork_sha256",
        "artwork_svg",
        "attempt",
        "job_id",
        "kind",
        "label",
        "material",
        "order_ref",
    ]
    assert (written["kind"], written["order_ref"], written["material"], written["label"]) == (
        "order",
        "web",
        "gold",
        "NESS",
    )
    assert written["artwork_sha256"] == sha
    assert written["artwork_svg"].encode("ascii") == PROFILE
    stored = page.store.get_job(job["job_id"], 1)
    assert (stored.stage, stored.estimate_s, stored.upload_name) == ("sent", 9.5, "logo one.svg")


def test_the_label_defaults_to_the_file_name(page: Page) -> None:
    sha = page.checked()
    status, job = page.json("POST", "/api/v1/jobs", {"sha256": sha, "material": "gold"})
    assert status == 200
    assert page.store.get_job(job["job_id"], 1).label == "logo one"


def test_an_uncalibrated_material_can_be_queued(page: Page) -> None:
    """Calibration is informational: any configured material can be queued from the web UI."""
    sha = page.checked(material="steel")
    status, answer = page.json("POST", "/api/v1/jobs", {"sha256": sha, "material": "steel"})
    assert status == 200, answer
    assert len(inbox(page)) == 1


def test_a_material_other_than_the_checked_one_needs_a_new_check(page: Page) -> None:
    sha = page.checked(material="steel")
    status, answer = page.json("POST", "/api/v1/jobs", {"sha256": sha, "material": "gold"})
    assert status == 409
    assert "check it again" in answer["error"]


def test_an_unknown_preview_is_refused(page: Page) -> None:
    status, _answer = page.json("POST", "/api/v1/jobs", {"sha256": "0" * 64, "material": "gold"})
    assert status == 404


def test_a_refused_check_cannot_be_queued(page: Page) -> None:
    page.runner.refuse = "The artwork reaches x = 1, outside the engrave window."
    status, upload = page.json("POST", "/api/v1/uploads", raw=UPLOAD)
    params = {**PLACEMENT, "colours": ["#000000"], "material": "gold"}
    status, check = page.json("POST", f"/api/v1/uploads/{upload['upload_id']}/check", params)
    assert status == 200
    assert check["refusal"].startswith("The artwork reaches")
    assert check["sha256"] is None
    assert check["paths"]


def test_an_upload_the_child_refuses_gives_its_sentence(page: Page) -> None:
    status, answer = page.json("POST", "/api/v1/uploads", raw=b"<svg><text>Hi</text></svg>")
    assert status == 400
    assert "<text>" in answer["error"]


def test_the_same_preview_queued_twice_at_once_is_refused(page: Page) -> None:
    sha = page.checked()
    assert page.json("POST", "/api/v1/jobs", {"sha256": sha, "material": "gold"})[0] == 200
    status, answer = page.json("POST", "/api/v1/jobs", {"sha256": sha, "material": "gold"})
    assert status == 409
    assert "just queued" in answer["error"]
    assert len(inbox(page)) == 1


def test_a_full_inbox_is_refused(page: Page) -> None:
    for number in range(20):
        page.spool.write_job(SpoolJob(f"j{number}", 1, "order", "", "", "gold", "0" * 64, b"x"))
    sha = page.checked()
    status, answer = page.json("POST", "/api/v1/jobs", {"sha256": sha, "material": "gold"})
    assert status == 503
    assert "wait" in answer["error"]


def test_a_body_over_the_limit_is_refused(page: Page) -> None:
    status, _h, _b = page.request(
        "POST", "/api/v1/uploads", raw=b"x", headers={"Content-Length": "5000001"}
    )
    assert status == 413


# --------------------------------------------------------------------------- cancel and again


def queued(page: Page) -> dict:
    sha = page.checked()
    status, job = page.json("POST", "/api/v1/jobs", {"sha256": sha, "material": "gold"})
    assert status == 200
    return job


def test_cancel_writes_a_cancel_file(page: Page) -> None:
    job = queued(page)
    status, _answer = page.json("POST", f"/api/v1/jobs/{job['job_id']}/1/cancel", {})
    assert status == 200
    assert (page.spool_dir / "cancel" / f"{job['job_id']}.1.cancel").exists()
    assert page.store.get_job(job["job_id"], 1).cancel_asked is True


def test_a_finished_job_cannot_be_cancelled(page: Page) -> None:
    job = queued(page)
    page.store.set_stage(job["job_id"], 1, "done")
    status, _answer = page.json("POST", f"/api/v1/jobs/{job['job_id']}/1/cancel", {})
    assert status == 409


def test_engrave_again_raises_the_attempt_with_the_same_artwork(page: Page) -> None:
    job = queued(page)
    page.store.set_stage(job["job_id"], 1, "done")
    status, again = page.json("POST", f"/api/v1/jobs/{job['job_id']}/again", {})
    assert status == 200, again
    assert again == {"job_id": job["job_id"], "attempt": 2}
    written = json.loads(
        (page.spool_dir / "inbox" / f"{job['job_id']}.2.job.json").read_text(encoding="ascii")
    )
    assert written["artwork_svg"].encode("ascii") == PROFILE
    assert written["attempt"] == 2


def test_engrave_again_waits_for_the_last_attempt_to_finish(page: Page) -> None:
    job = queued(page)
    status, answer = page.json("POST", f"/api/v1/jobs/{job['job_id']}/again", {})
    assert status == 409
    assert "not finished" in answer["error"]


def test_concurrent_engrave_again_queues_only_one_new_attempt(page: Page) -> None:
    job = queued(page)
    page.store.set_stage(job["job_id"], 1, "done")
    start = threading.Barrier(6)
    statuses: list[int] = []

    def ask() -> None:
        start.wait()
        status, _body = page.json("POST", f"/api/v1/jobs/{job['job_id']}/again", {})
        statuses.append(status)

    threads = [threading.Thread(target=ask) for _ in range(6)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(10)
    assert sorted(statuses) == [200, 409, 409, 409, 409, 409]
    assert len(inbox(page)) == 2


def test_head_works_on_get_routes_and_never_runs_post_handlers(page: Page) -> None:
    status, headers, body = page.request("HEAD", "/api/v1/designs")
    assert status == 200
    assert body == b""
    assert int(headers["Content-Length"]) > 0
    assert page.store.designs() == []


# ------------------------------------------------------------------------------ what it shows


def test_status_combines_the_station_the_materials_and_the_jobs(page: Page) -> None:
    job = queued(page)
    status, answer = page.json("GET", "/api/v1/status")
    assert status == 200
    assert isinstance(answer["store_id"], str)
    assert re.fullmatch(r"[0-9a-f]{16}", answer["store_id"])
    assert answer["store_id"] == page.store.store_id()
    assert answer["station"]["message"] == "Nothing to engrave."
    assert [m["name"] for m in answer["materials"]] == ["gold", "black", "steel", "brass"]
    assert answer["materials"][0]["calibrated"] is True
    assert answer["face"] == {
        "width_mm": 90.0,
        "height_mm": 90.0,
        "window_mm": [1.0, 1.0, 89.0, 89.0],
    }
    assert [j["job_id"] for j in answer["jobs"]] == [job["job_id"]]
    assert answer["jobs"][0]["stage"] == "sent"


def test_setup_shows_the_stations_settings_read_only(page: Page) -> None:
    status, answer = page.json("GET", "/api/v1/setup")
    assert status == 200
    assert answer["station"]["mode"] == "simulated"
    assert answer["station"]["materials"][0]["passes"][0]["power_pct"] == 80.0
    assert answer["web"]["listen"] == "127.0.0.1"
    assert answer["web"]["auth_mode"] == "config_off"
    assert answer["network"] is None


def test_setup_reads_netsetup_status_leniently(page: Page) -> None:
    page.netsetup_status.write_text(
        json.dumps(
            {
                "version": 1,
                "mode": "connected",
                "ssid": "ShopWiFi",
                "ip4": "192.168.1.42",
                "hostname": "laser-pi",
                "lan_url": "http://laser-pi.local",
                "connection": "wifi",
                "portal_ip": "10.42.0.1",
                "updated_at": "2026-12-10T10:00:00Z",
            }
        ),
        encoding="utf-8",
    )
    status, answer = page.json("GET", "/api/v1/setup")
    assert status == 200
    assert answer["network"] == {
        "mode": "connected",
        "ssid": "ShopWiFi",
        "ip4": "192.168.1.42",
        "hostname": "laser-pi",
        "lan_url": "http://laser-pi.local",
        "connection": "wifi",
    }

    page.netsetup_status.write_text(
        json.dumps(
            {
                "version": 1,
                "mode": "hotspot",
                "ssid": "B4-Laser-Setup",
                "ip4": None,
                "hostname": "laser-pi",
                "lan_url": "http://laser-pi.local",
                "connection": None,
                "portal_ip": "10.42.0.1",
                "updated_at": "2026-12-10T10:01:00Z",
            }
        ),
        encoding="utf-8",
    )
    status, answer = page.json("GET", "/api/v1/setup")
    assert status == 200
    assert answer["network"]["mode"] == "hotspot"
    assert answer["network"]["ip4"] is None
    assert answer["network"]["connection"] is None

    # Corrupt or oversized file never crashes /api/v1/setup.
    page.netsetup_status.write_text("{not json", encoding="utf-8")
    assert page.json("GET", "/api/v1/setup")[1]["network"] is None

    page.netsetup_status.write_text("x" * 20_000, encoding="utf-8")
    assert page.json("GET", "/api/v1/setup")[1]["network"] is None


def test_the_original_upload_is_served_sandboxed(page: Page) -> None:
    status, upload = page.json("POST", "/api/v1/uploads", raw=UPLOAD)
    status, headers, body = page.request(
        "GET", f"/api/v1/uploads/{upload['upload_id']}/original.svg"
    )
    assert status == 200
    assert body == UPLOAD
    assert headers["Content-Type"] == "image/svg+xml"
    assert "sandbox" in headers["Content-Security-Policy"]


def test_queued_artwork_is_served_sandboxed(page: Page) -> None:
    job = queued(page)
    sha = page.store.get_job(job["job_id"], 1).artwork_sha256
    status, headers, body = page.request("GET", f"/api/v1/artwork/{sha}.svg")
    assert (status, body) == (200, PROFILE)
    assert "sandbox" in headers["Content-Security-Policy"]


def test_an_unknown_path_is_not_found(page: Page) -> None:
    assert page.request("GET", "/etc/passwd")[0] == 404
    assert page.request("GET", "/static/../web.db")[0] == 404


# ------------------------------------------------------------------------------- the page

STATIC = Path(laserstation.__file__).resolve().parent / "web" / "static"


def test_the_page_and_its_files_are_served_under_a_strict_policy(page: Page) -> None:
    for path, kind in (
        ("/", "text/html"),
        ("/static/app.js", "text/javascript"),
        ("/static/app.css", "text/css"),
    ):
        status, headers, body = page.request("GET", path)
        assert status == 200, path
        assert headers["Content-Type"].startswith(kind)
        policy = headers["Content-Security-Policy"]
        assert "default-src 'self'" in policy
        assert "script-src 'self'" in policy
        assert "frame-ancestors 'none'" in policy
        assert body


def test_the_page_refers_only_to_its_own_files_and_api() -> None:
    html = (STATIC / "index.html").read_text(encoding="utf-8")
    refs = set(re.findall(r'(?:src|href)="([^"]+)"', html))
    assert {"/static/app.css", "/static/app.js"} <= refs
    for ref in refs:
        assert re.fullmatch(r"/static/[a-z0-9][a-z0-9-]*\.(?:css|js)", ref), ref
        assert (STATIC / ref.removeprefix("/static/")).is_file(), ref
    assert "<style" not in html
    assert " style=" not in html
    assert "<script>" not in html
    for path in sorted(STATIC.glob("*.js")):
        script = path.read_text(encoding="utf-8")
        assert "http://" not in script.replace(SVG_NAMESPACE, ""), path.name
        assert "https://" not in script, path.name


def test_the_page_has_one_design_section_and_no_try_out_page() -> None:
    """The editor is the Design section; the old upload-and-place form and A's page are gone."""
    html = (STATIC / "index.html").read_text(encoding="utf-8")
    for hook in (
        'id="face"',
        'id="editor"',
        'id="dock"',
        'id="context"',
        'id="preview-bar"',
        'id="onboarding"',
        'id="onboard-none"',
        'id="onboard-password-form"',
        'id="access-network-card"',
        'id="setup-network"',
        'id="setup-access"',
    ):
        assert html.count(hook) == 1, hook
    for old in ('id="file"', 'id="pos-x"', 'id="check-result"'):
        assert old not in html, old
    assert not (STATIC / "editor-dev.html").exists()
    assert not (STATIC / "editor-dev.js").exists()


def test_the_stylesheet_fetches_nothing_from_elsewhere() -> None:
    css = (STATIC / "app.css").read_text(encoding="utf-8")
    assert "@import" not in css
    for url in re.findall(r'url\("([^"]*)"\)', css):
        assert url.startswith(("/static/", "data:")), url[:40]


def test_the_state_words_are_laserctls_own() -> None:
    cli = (Path(laserstation.__file__).resolve().parent / "cli.py").read_text(encoding="utf-8")
    modes = next(
        node.value
        for node in ast.walk(ast.parse(cli))
        if isinstance(node, ast.Assign)
        and any(isinstance(t, ast.Name) and t.id == "_MODES" for t in node.targets)
    )
    words = ast.literal_eval(modes)
    script = (STATIC / "app.js").read_text(encoding="utf-8")
    for mode, sentence in words.items():
        assert f'{mode}: "{sentence}"' in script, mode


def test_the_station_card_speaks_its_sentence_not_every_poll() -> None:
    """Only the station's sentence is a live region: the card around it holds an age and a
    progress that change every poll, which a screen reader would read out each 1.5 s."""
    html = (STATIC / "index.html").read_text(encoding="utf-8")
    card = re.search(r'<section id="station"[^>]*>', html)
    assert card is not None
    assert "aria-live" not in card.group(0)
    assert re.search(r'<p id="station-message"[^>]*aria-live="polite"', html)
    assert re.search(r'<svg id="face"[^>]*aria-describedby="face-help"', html)
    assert 'id="face-help"' in html


def test_the_rough_time_sits_by_the_primary_button_and_asks_the_server_nothing() -> None:
    """The rough time is the page's own figure from a picture of the design: it says "rough",
    and drawing it makes no request (the setup is read once, when the materials change)."""
    html = (STATIC / "index.html").read_text(encoding="utf-8")
    go = re.search(r'<div id="go"[^>]*>(.*?)</div>', html, re.S)
    assert go is not None
    assert 'id="rough"' in go.group(1)
    assert 'id="rough-note"' in go.group(1)
    script = (STATIC / "app.js").read_text(encoding="utf-8")
    body = re.search(r"\nfunction measureRough\(\) \{(.*?)\n\}\n", script, re.S)
    assert body is not None
    for call in ("fetch(", "api(", "XMLHttpRequest", "sendBeacon"):
        assert call not in body.group(1), call
    assert "revokeObjectURL" in body.group(1)
    show = re.search(r"\nfunction showRough\(seconds\) \{(.*?)\n\}\n", script, re.S)
    assert show is not None
    assert "Rough time" in show.group(1)
    assert "rough time" in show.group(1)
    assert "Too long for one job (the limit is" in show.group(1)


def test_the_part_has_zoom_buttons_and_exact_has_turn_mirror_align_and_grid() -> None:
    html = (STATIC / "index.html").read_text(encoding="utf-8")
    wrap = re.search(r'<div class="face-wrap">(.*?)<p id="face-help"', html, re.S)
    assert wrap is not None
    for name in ("zoom-out", "zoom-in", "zoom-fit"):
        assert f'id="{name}"' in wrap.group(1), name
    exact = re.search(r'<div id="exact"[^>]*>(.*?)\n            </div>\n', html, re.S)
    assert exact is not None
    found = exact.group(1)
    assert found.count('data-step="turn"') == 2
    assert 'data-act="flip-x"' in found
    assert 'data-act="flip-y"' in found
    places = re.findall(r'data-align-to="([a-z]+)"', found)
    assert places == ["left", "centre", "right", "top", "middle", "bottom"]
    assert 'id="grid-toggle"' in found


def _tokens(css: str, block: str) -> dict[str, str]:
    return dict(re.findall(r"(--[a-z-]+):\s*([^;]+);", block))


def _luminance(colour: tuple[float, float, float]) -> float:
    def channel(v: float) -> float:
        return v / 12.92 if v <= 0.03928 else ((v + 0.055) / 1.055) ** 2.4

    r, g, b = (channel(v) for v in colour)
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def _rgb(value: str, under: tuple[float, float, float] | None = None) -> tuple[float, ...]:
    value = value.strip()
    if value.startswith("#"):
        return tuple(int(value[i : i + 2], 16) / 255 for i in (1, 3, 5))
    parts = [float(v) for v in re.findall(r"[\d.]+", value)]
    top, alpha = [v / 255 for v in parts[:3]], parts[3]
    assert under is not None
    return tuple(t * alpha + u * (1 - alpha) for t, u in zip(top, under, strict=True))


def _ratio(a: tuple[float, ...], b: tuple[float, ...]) -> float:
    la, lb = _luminance(a), _luminance(b)  # type: ignore[arg-type]
    return (max(la, lb) + 0.05) / (min(la, lb) + 0.05)


def test_orange_and_warning_text_reach_4_5_to_1_in_the_light_theme() -> None:
    """Text uses --accent-text and --warn-text; the bright --accent stays for fills and borders.
    Measured against every light background the text sits on, tints included."""
    css = (STATIC / "app.css").read_text(encoding="utf-8")
    root = re.search(r"^:root \{(.*?)^\}", css, re.S | re.M)
    assert root is not None
    t = _tokens(css, root.group(1))
    surface, bg, sunken = _rgb(t["--surface"]), _rgb(t["--bg"]), _rgb(t["--sunken"])
    grounds = [surface, bg, sunken, _rgb(t["--tint-accent"], surface), _rgb(t["--tint-accent"], bg)]
    for token in ("--accent-text", "--warn-text"):
        for ground in grounds:
            assert _ratio(_rgb(t[token]), ground) >= 4.5, (token, ground)


def test_labels_on_orange_fills_reach_4_5_to_1_in_both_themes() -> None:
    """White on the bright --accent is 3.6:1 in the light theme. Every orange fill under text
    uses --accent-fill, and --accent-ink on it, hover included, is 4.5:1 or more."""
    css = (STATIC / "app.css").read_text(encoding="utf-8")
    light = re.search(r"^:root \{(.*?)^\}", css, re.S | re.M)
    dark = re.search(r"prefers-color-scheme: dark\) \{\s*:root \{(.*?)\n  \}", css, re.S)
    assert light is not None
    assert dark is not None
    for block in (light.group(1), dark.group(1)):
        t = _tokens(css, block)
        fill, ink, text = _rgb(t["--accent-fill"]), _rgb(t["--accent-ink"]), _rgb(t["--ink"])
        hover = tuple(0.88 * f + 0.12 * i for f, i in zip(fill, text, strict=True))
        assert _ratio(ink, fill) >= 4.5, block[:40]
        assert _ratio(ink, hover) >= 4.5, block[:40]


def test_the_designs_sheet_fetches_pictures_as_rows_come_into_view() -> None:
    script = (STATIC / "app.js").read_text(encoding="utf-8")
    load = re.search(r"\nasync function loadSaved\(\) \{(.*?)\n\}\n", script, re.S)
    assert load is not None
    assert "/api/v1/designs/" not in load.group(1)  # no body is fetched for the whole list
    assert "IntersectionObserver" in load.group(1)
    pump = re.search(r"\nasync function pumpThumbs\(\) \{(.*?)\n\}\n", script, re.S)
    assert pump is not None
    assert "if (saved.busy) return;" in pump.group(1)  # one request at a time


def test_the_fonts_have_a_time_limit_and_a_retry() -> None:
    script = (STATIC / "app.js").read_text(encoding="utf-8")
    html = (STATIC / "index.html").read_text(encoding="utf-8")
    assert re.search(r"const FONT_WAIT_MS = \d+;", script)
    assert "AbortController" in script
    assert 'id="fonts-retry"' in html
    assert 'id="fonts-note"' in html


def test_listening_on_both_kinds_answers_ipv4_and_ipv6(tmp_path: Path) -> None:
    """``listen = "::"`` is what the Pi uses: phones may reach laser-pi.local either way."""
    try:
        both = Page(tmp_path, require_password=False, listen="::")
    except OSError as error:  # a machine without IPv6
        pytest.skip(f"This machine cannot listen on IPv6: {error}")
    try:
        for host, header in (("127.0.0.1", "127.0.0.1"), ("::1", "[::1]")):
            connection = http.client.HTTPConnection(host, both.port, timeout=10)
            connection.request("GET", "/api/v1/health", headers={"Host": f"{header}:{both.port}"})
            response = connection.getresponse()
            assert (host, response.status) == (host, 200)
            connection.close()
    finally:
        both.close()


def test_logins_are_checked_one_at_a_time(locked: Page, monkeypatch: pytest.MonkeyPatch) -> None:
    """Each check costs 16 MiB of scrypt memory: 32 at once would take the page down, and
    would let 32 guesses through instead of 5."""
    import time  # noqa: PLC0415

    from laserstation.web import server as server_module  # noqa: PLC0415
    from laserstation.web.server import Refusal  # noqa: PLC0415

    locked.store.set_password_hash(hash_password("correct horse"))
    real = server_module.verify_password
    inside: list[int] = []
    most = [0]
    guard = threading.Lock()

    def slow_verify(password: str, stored: str) -> bool:
        with guard:
            inside.append(1)
            most[0] = max(most[0], len(inside))
        time.sleep(0.05)
        try:
            return real(password, stored)
        finally:
            with guard:
                inside.pop()

    monkeypatch.setattr(server_module, "verify_password", slow_verify)
    results: list[int] = []
    start = threading.Barrier(10)

    def guess() -> None:
        start.wait()
        try:
            locked.app.login({"password": "wrong guess"})
            results.append(200)
        except Refusal as refusal:
            results.append(refusal.status)

    threads = [threading.Thread(target=guess) for _ in range(10)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(30)
    assert most[0] == 1
    assert sorted(results) == [401] * 5 + [429] * 5


def test_the_original_may_be_cached_by_the_browser(page: Page) -> None:
    """The page draws the original while it is dragged: an upload never changes under its id,
    so the browser keeps it instead of fetching up to 5 MB from the Pi at every move."""
    status, upload = page.json("POST", "/api/v1/uploads", raw=UPLOAD)
    status, headers, _body = page.request(
        "GET", f"/api/v1/uploads/{upload['upload_id']}/original.svg"
    )
    assert status == 200
    assert headers["Cache-Control"] == "private, max-age=3600"
