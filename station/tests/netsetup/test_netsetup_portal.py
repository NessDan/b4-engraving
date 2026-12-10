"""Behavioral and security tests for ``laserstation.netsetup.portal`` and static assets."""

from __future__ import annotations

import http.client
import json
import re
import shutil
import subprocess
from collections.abc import Iterator

import pytest

from laserstation.netsetup.config import NetsetupConfig
from laserstation.netsetup.nm import ScannedNetwork
from laserstation.netsetup.portal import (
    CAPTIVE_CONTENT_TYPE,
    CAPTIVE_PROBE_PATHS,
    CSP_HEADER,
    MAX_BODY_BYTES,
    STATIC_DIR,
    ConnectRequest,
    PortalApp,
    PortalServerHandle,
    PortalSnapshot,
)


class _PortalHarness:
    def __init__(self, *, studio_configured: bool = False) -> None:
        self.config = NetsetupConfig(
            hotspot_ssid="B4-Laser-Setup",
            portal_ip="10.42.0.1",
            listen_port=80,
            hostname="laser-pi",
        )
        self.studio_configured = studio_configured
        self.connecting = False
        self.connecting_ssid: str | None = None
        self.last_error = ""
        self.networks: list[ScannedNetwork] = [
            ScannedNetwork(ssid="ShopWiFi", signal=88, security="WPA2"),
            ScannedNetwork(ssid="GuestOpen", signal=54, security=""),
        ]
        self.rescan_calls = 0
        self.queued: list[ConnectRequest] = []
        self.accept_connect = True

        self.app = PortalApp(
            self.config,
            get_snapshot=self._snapshot,
            on_rescan=self._rescan,
            on_connect=self._connect,
        )
        self.handle = PortalServerHandle(self.app, bind_host="127.0.0.1", port=0)

    def _snapshot(self) -> PortalSnapshot:
        return PortalSnapshot(
            networks=tuple(self.networks),
            studio_configured=self.studio_configured,
            connecting=self.connecting,
            connecting_ssid=self.connecting_ssid,
            last_error=self.last_error,
        )

    def _rescan(self) -> list[ScannedNetwork]:
        self.rescan_calls += 1
        self.networks = [ScannedNetwork(ssid="FreshNet", signal=95, security="WPA2 WPA3")]
        return list(self.networks)

    def _connect(self, req: ConnectRequest) -> bool:
        if not self.accept_connect:
            return False
        self.queued.append(req)
        self.connecting = True
        self.connecting_ssid = req.ssid
        return True

    def request(
        self,
        method: str,
        path: str,
        *,
        headers: dict[str, str] | None = None,
        body: bytes | None = None,
    ) -> tuple[int, dict[str, str], bytes]:
        conn = http.client.HTTPConnection("127.0.0.1", self.handle.server_port, timeout=5.0)
        try:
            req_headers = dict(headers or {})
            if body is not None and "Content-Length" not in req_headers:
                req_headers["Content-Length"] = str(len(body))
            conn.request(method, path, body=body, headers=req_headers)
            resp = conn.getresponse()
            data = resp.read()
            resp_headers = {k.lower(): v for k, v in resp.getheaders()}
            return resp.status, resp_headers, data
        finally:
            conn.close()


@pytest.fixture
def portal() -> Iterator[_PortalHarness]:
    harness = _PortalHarness(studio_configured=False)
    harness.handle.start()
    try:
        yield harness
    finally:
        harness.handle.stop()


def _assert_security_headers(headers: dict[str, str]) -> None:
    assert headers.get("content-security-policy") == CSP_HEADER
    assert headers.get("x-content-type-options") == "nosniff"
    assert headers.get("x-frame-options") == "DENY"
    assert headers.get("cache-control") == "no-store"


def test_serves_portal_page_and_static_assets_with_strict_security_headers(
    portal: _PortalHarness,
) -> None:
    for path, expected_ct in (
        ("/", "text/html"),
        ("/static/portal.css", "text/css"),
        ("/static/portal.js", "text/javascript"),
    ):
        status, headers, body = portal.request("GET", path)
        assert status == 200, path
        assert expected_ct in headers["content-type"]
        assert len(body) > 50
        _assert_security_headers(headers)

    status, headers, _ = portal.request("GET", "/static/../portal.py")
    assert status == 404
    _assert_security_headers(headers)


def test_captive_portal_rfc8908_endpoint(portal: _PortalHarness) -> None:
    status, headers, body = portal.request(
        "GET", "/api/captive-portal", headers={"Host": "10.42.0.1"}
    )
    assert status == 200
    assert headers["content-type"] == CAPTIVE_CONTENT_TYPE
    _assert_security_headers(headers)
    assert json.loads(body.decode("utf-8")) == {
        "captive": True,
        "user-portal-url": "http://10.42.0.1/",
    }


@pytest.mark.parametrize("probe_path", sorted(CAPTIVE_PROBE_PATHS))
def test_os_captive_portal_probes_redirect_to_portal_root(
    portal: _PortalHarness, probe_path: str
) -> None:
    status, headers, _ = portal.request("GET", probe_path)
    assert status == 302
    assert headers["location"] == "http://10.42.0.1/"
    _assert_security_headers(headers)


@pytest.mark.parametrize(
    ("host", "path"),
    [
        ("captive.apple.com", "/"),
        ("connectivitycheck.gstatic.com", "/generate_204"),
        ("www.msftconnecttest.com", "/connecttest.txt"),
        ("example.com", "/some/page"),
    ],
)
def test_foreign_host_redirects_get_and_blocks_post(
    portal: _PortalHarness, host: str, path: str
) -> None:
    status, headers, _ = portal.request("GET", path, headers={"Host": host})
    assert status == 302
    assert headers["location"] == "http://10.42.0.1/"
    _assert_security_headers(headers)

    post_status, post_headers, _ = portal.request(
        "POST",
        "/api/rescan",
        headers={"Host": host, "X-Netsetup": "1"},
        body=b"",
    )
    assert post_status == 403
    _assert_security_headers(post_headers)


def test_status_and_rescan_require_csrf_header(portal: _PortalHarness) -> None:
    status, headers, body = portal.request("GET", "/api/status")
    assert status == 200
    _assert_security_headers(headers)
    data = json.loads(body.decode("utf-8"))
    assert data["hotspot_ssid"] == "B4-Laser-Setup"
    assert data["lan_url"] == "http://laser-pi.local"
    assert data["studio_configured"] is False
    assert [n["ssid"] for n in data["networks"]] == ["ShopWiFi", "GuestOpen"]
    assert [n["secured"] for n in data["networks"]] == [True, False]

    # Missing X-Netsetup header is refused.
    denied, _, _ = portal.request("POST", "/api/rescan", body=b"")
    assert denied == 403
    assert portal.rescan_calls == 0

    # Cross-origin POST is refused even with X-Netsetup.
    bad_origin, _, _ = portal.request(
        "POST",
        "/api/rescan",
        headers={"X-Netsetup": "1", "Origin": "http://evil.example"},
        body=b"",
    )
    assert bad_origin == 403
    assert portal.rescan_calls == 0

    # Valid POST /api/rescan works.
    ok_status, ok_headers, ok_body = portal.request(
        "POST", "/api/rescan", headers={"X-Netsetup": "1"}, body=b""
    )
    assert ok_status == 200
    _assert_security_headers(ok_headers)
    assert portal.rescan_calls == 1
    assert json.loads(ok_body.decode("utf-8")) == {
        "ok": True,
        "networks": [{"ssid": "FreshNet", "signal": 95, "security": "WPA2 WPA3", "secured": True}],
    }


def test_connect_unconfigured_validates_and_queues_both_auth_modes(
    portal: _PortalHarness,
) -> None:
    # Missing X-Netsetup -> 403
    no_hdr, _, _ = portal.request(
        "POST", "/api/connect", body=json.dumps({"ssid": "ShopWiFi", "auth_mode": "none"}).encode()
    )
    assert no_hdr == 403

    # Missing auth_mode when unconfigured -> 400
    no_auth, _, _ = portal.request(
        "POST",
        "/api/connect",
        headers={"X-Netsetup": "1"},
        body=json.dumps({"ssid": "ShopWiFi"}).encode(),
    )
    assert no_auth == 400

    # Too-short studio password -> 400
    short_pw, _, _ = portal.request(
        "POST",
        "/api/connect",
        headers={"X-Netsetup": "1"},
        body=json.dumps(
            {"ssid": "ShopWiFi", "auth_mode": "password", "studio_password": "1234567"}
        ).encode(),
    )
    assert short_pw == 400

    # Connecting to own hotspot SSID -> 400
    self_ssid, _, _ = portal.request(
        "POST",
        "/api/connect",
        headers={"X-Netsetup": "1"},
        body=json.dumps({"ssid": "B4-Laser-Setup", "auth_mode": "none"}).encode(),
    )
    assert self_ssid == 400

    # Valid passwordless first-boot connect -> 202
    status, headers, body = portal.request(
        "POST",
        "/api/connect",
        headers={"X-Netsetup": "1"},
        body=json.dumps(
            {"ssid": "ShopWiFi", "password": "wifi-pass", "auth_mode": "none"}
        ).encode(),
    )
    assert status == 202
    _assert_security_headers(headers)
    assert json.loads(body.decode("utf-8")) == {
        "ok": True,
        "ssid": "ShopWiFi",
        "lan_url": "http://laser-pi.local",
    }
    assert portal.queued == [
        ConnectRequest(
            ssid="ShopWiFi", wifi_password="wifi-pass", auth_mode="none", studio_password=""
        )
    ]

    # Second request while already connecting -> 409
    portal.accept_connect = False
    busy, _, _ = portal.request(
        "POST",
        "/api/connect",
        headers={"X-Netsetup": "1"},
        body=json.dumps(
            {
                "ssid": "ShopWiFi",
                "auth_mode": "password",
                "studio_password": "goodpassword",
            }
        ).encode(),
    )
    assert busy == 409

    # Valid password-protected first-boot connect -> 202
    portal.accept_connect = True
    status2, _, _ = portal.request(
        "POST",
        "/api/connect",
        headers={"X-Netsetup": "1"},
        body=json.dumps(
            {
                "ssid": "GuestOpen",
                "password": "",
                "auth_mode": "password",
                "studio_password": "super-secret-pw",
            }
        ).encode(),
    )
    assert status2 == 202
    assert portal.queued[-1] == ConnectRequest(
        ssid="GuestOpen",
        wifi_password="",
        auth_mode="password",
        studio_password="super-secret-pw",
    )


def test_connect_refuses_studio_access_changes_when_already_configured(
    portal: _PortalHarness,
) -> None:
    portal.studio_configured = True

    for forbidden_payload in (
        {"ssid": "ShopWiFi", "password": "pw", "auth_mode": "none"},
        {
            "ssid": "ShopWiFi",
            "password": "pw",
            "auth_mode": "password",
            "studio_password": "newpassword123",
        },
        {"ssid": "ShopWiFi", "password": "pw", "studio_password": "newpassword123"},
    ):
        status, headers, _ = portal.request(
            "POST",
            "/api/connect",
            headers={"X-Netsetup": "1"},
            body=json.dumps(forbidden_payload).encode(),
        )
        assert status == 403, forbidden_payload
        _assert_security_headers(headers)
        assert portal.queued == []

    # Wi-Fi only update is allowed and queues auth_mode=None.
    ok_status, _, ok_body = portal.request(
        "POST",
        "/api/connect",
        headers={"X-Netsetup": "1"},
        body=json.dumps({"ssid": "ShopWiFi", "password": "wifi-pass"}).encode(),
    )
    assert ok_status == 202
    assert json.loads(ok_body.decode("utf-8"))["ssid"] == "ShopWiFi"
    assert portal.queued == [
        ConnectRequest(
            ssid="ShopWiFi", wifi_password="wifi-pass", auth_mode=None, studio_password=""
        )
    ]


def test_connect_rejects_oversized_body(portal: _PortalHarness) -> None:
    status, headers, _ = portal.request(
        "POST",
        "/api/connect",
        headers={"X-Netsetup": "1"},
        body=b" " * (MAX_BODY_BYTES + 1),
    )
    assert status == 413
    _assert_security_headers(headers)


def test_static_assets_obey_offline_strict_csp_and_safe_dom_rules() -> None:
    html = (STATIC_DIR / "portal.html").read_text(encoding="utf-8")
    css = (STATIC_DIR / "portal.css").read_text(encoding="utf-8")
    js = (STATIC_DIR / "portal.js").read_text(encoding="utf-8")

    # No inline <script>, <style>, event handlers, style attrs, or external URLs.
    assert "<style" not in html.lower()
    assert not re.search(r"<script(?![^>]*\bsrc=)[^>]*>", html, flags=re.IGNORECASE)
    assert not re.search(r"\son[a-z]+\s*=", html, flags=re.IGNORECASE)
    assert not re.search(r"\sstyle\s*=", html, flags=re.IGNORECASE)
    assert "http://" not in html
    assert "https://" not in html

    # Strict default-src 'self' forbids external URLs and data URIs in CSS.
    assert "http://" not in css
    assert "https://" not in css
    assert "data:" not in css

    # No innerHTML or dynamic code execution in portal.js.
    for forbidden in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "eval("):
        assert forbidden not in js, forbidden
    assert "http://" not in js
    assert "https://" not in js

    node = shutil.which("node")
    if node is not None:
        check = subprocess.run(
            [node, "--check", str(STATIC_DIR / "portal.js")],
            capture_output=True,
            text=True,
            check=False,
        )
        assert check.returncode == 0, check.stderr
