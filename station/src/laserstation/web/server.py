"""The web page's HTTP server and JSON API, on Python's own ``http.server``.

One thread per request, at most ``MAX_REQUESTS`` at once, 30 s per request, and each connection
closed after its answer (HTTP/1.0), so idle browsers hold nothing open. ``listen = "::"`` takes
IPv6 and IPv4 both.

Every request passes, in order:

1. **The Host header must name this page** (``auth.host_allowed``), else 421.
2. **A POST must come from the page**: header ``X-Laserweb: 1`` (a cross-site page cannot send
   it without a preflight this server never approves) and, when the browser sends one, this
   page's own ``Origin``; else 403.
3. **Studio access**: when ``require_password = true`` (default), unconfigured installations answer
   503 on protected routes until configured via first-boot browser setup (``POST /api/v1/password``)
   or ``webd`` CLI. In passwordless mode (``auth_mode = "none"``) or ``require_password = false``,
   protected routes work without a login cookie; in password mode, protected routes need a live
   session cookie (``HttpOnly; SameSite=Strict``), else 401.

What the API can do is in ``ROUTES``. Nothing in it starts, arms, frames or fires anything, and
nothing it writes carries power, speed or frequency: a job names a material, and the station's
own settings decide the rest. Jobs reach the station only through ``Spool.write_job`` and
``Spool.write_cancel``. An upload is parsed only in the child process (``web.runner``). The
original upload and queued artwork are served as SVG under ``Content-Security-Policy: sandbox``,
so a script inside one never runs on this page's origin, and the page shows them only through
``<img>`` and ``<image>``.
"""

from __future__ import annotations

import contextlib
import dataclasses
import hashlib
import ipaddress
import json
import logging
import math
import os
import re
import secrets
import socket
import socketserver
import threading
import time
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from http.cookies import CookieError, SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Protocol
from urllib.parse import unquote, urlsplit

from laserstation import __version__
from laserstation.spool import (
    INBOX,
    Spool,
    SpoolJob,
    check_lens_settings,
    check_passes,
    check_preview_settings,
)
from laserstation.web.auth import (
    LoginThrottle,
    Sessions,
    hash_password,
    host_allowed,
    origin_ok,
    password_problem,
    verify_password,
)
from laserstation.web.runner import ChildError
from laserstation.web.settings import WebConfig
from laserstation.web.stationfile import LensInfo, MaterialInfo, PassInfo, StationSettings
from laserstation.web.store import (
    MAX_DESIGNS,
    MAX_LENSES,
    MAX_PRESETS,
    Preset,
    WebJob,
    WebStore,
)
from laserstation.web.tracker import StationView

MAX_REQUESTS = 32
REQUEST_TIMEOUT_S = 30.0
MAX_JSON_BYTES = 65_536
MAX_NETSETUP_STATUS_BYTES = 16_384
MAX_COR_UPLOAD_BYTES = 131_072
MAX_UPLOAD_BYTES = 5_000_000
MAX_DESIGN_BYTES = 1_000_000
"""The editor's design as compact JSON, kept with a check or saved: at most this many bytes."""
MAX_DESIGN_BODY = 1_100_000
"""A request that saves a design: the design, its name and room for JSON's escapes."""
MAX_INBOX_JOBS = 20
"""As the fetcher: no new job while this many wait for the station to take them."""
REQUEUE_GUARD_S = 5.0
MAX_DRAIN_BYTES = MAX_UPLOAD_BYTES + 65_536
DRAIN_WAIT_S = 0.2
COOKIE = "laserweb_session"
SESSION_COOKIE_MAX_AGE_S = 30 * 86400
STATIC = Path(__file__).with_name("static")
FONTS = STATIC / "fonts"
STATIC_NAME = re.compile(r"[a-z0-9][a-z0-9-]*\.(html|js|css|json)")
FONT_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]*\.(ttf|json|txt)")
STATIC_TYPES = {
    "html": "text/html; charset=utf-8",
    "js": "text/javascript; charset=utf-8",
    "css": "text/css; charset=utf-8",
    "json": "application/json; charset=utf-8",
    "ttf": "font/ttf",
    "txt": "text/plain; charset=utf-8",
}
"""What ``/static/`` serves: a file directly in ``static/`` or ``static/fonts/`` whose name has
the shape above *and* appears, exactly, in that folder's own listing. The listing check keeps
Windows' case-insensitive names and device names (``con.js``) from being served."""
PAGE_POLICY = (
    "default-src 'self'; img-src 'self' blob: data:; style-src 'self'; script-src 'self'; "
    "connect-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'; "
    "form-action 'self'"
)
ARTWORK_POLICY = "sandbox; default-src 'none'; style-src 'unsafe-inline'"
NO_PASSWORD = (
    "Studio access is not configured yet. Open the page in a browser to choose passwordless "
    "access or set a password, or set one over SSH: sudo -u laserweb env "
    "PYTHONPATH=/opt/laser-station/current/src python3 -m laserstation.webd "
    "--config /etc/laser-station/web.toml set-password"
)
_SAFETY_HEADERS = (
    ("X-Content-Type-Options", "nosniff"),
    ("X-Frame-Options", "DENY"),
    ("Referrer-Policy", "no-referrer"),
)
_SHA256 = re.compile(r"[0-9a-f]{64}")
_MATERIAL = re.compile(r"[a-z0-9-]{1,40}")
_COLOUR = re.compile(r"#[0-9a-f]{6}")
_WAITING_TO_CANCEL = frozenset({"sent", "taken", "received", "queued", "ready", "previewing"})

_SURFACES = frozenset(
    {
        "gold",
        "black",
        "brown",
        "tan",
        "slate",
        "white",
        "silver",
        "red",
        "blue",
        "green",
        "purple",
        "pink",
        "orange",
        "aluminium",
        "steel",
        "brass",
        "copper",
        "titanium",
    }
)

ROUTES: tuple[tuple[str, str], ...] = (
    ("GET", "/"),
    ("GET", "/static/{name}"),
    ("GET", "/static/fonts/{font}"),
    ("GET", "/api/v1/health"),
    ("GET", "/api/v1/session"),
    ("POST", "/api/v1/login"),
    ("POST", "/api/v1/logout"),
    ("POST", "/api/v1/password"),
    ("GET", "/api/v1/status"),
    ("GET", "/api/v1/setup"),
    ("GET", "/api/v1/preview-settings"),
    ("POST", "/api/v1/preview-settings"),
    ("GET", "/api/v1/lenses"),
    ("POST", "/api/v1/lenses/select"),
    ("POST", "/api/v1/lenses"),
    ("POST", "/api/v1/lenses/{lens}"),
    ("POST", "/api/v1/lenses/{lens}/reset"),
    ("POST", "/api/v1/lenses/{lens}/delete"),
    ("POST", "/api/v1/lenses/{lens}/cor"),
    ("GET", "/api/v1/presets"),
    ("POST", "/api/v1/presets"),
    ("POST", "/api/v1/presets/builtin/{material}"),
    ("POST", "/api/v1/presets/builtin/{material}/reset"),
    ("POST", "/api/v1/presets/{preset}"),
    ("POST", "/api/v1/presets/{preset}/delete"),
    ("POST", "/api/v1/testgrid/check"),
    ("POST", "/api/v1/testgrid/queue"),
    ("POST", "/api/v1/uploads"),
    ("GET", "/api/v1/uploads/{upload}/original.svg"),
    ("POST", "/api/v1/uploads/{upload}/check"),
    ("POST", "/api/v1/designs/check"),
    ("GET", "/api/v1/designs"),
    ("POST", "/api/v1/designs"),
    ("GET", "/api/v1/designs/{design}"),
    ("POST", "/api/v1/designs/{design}"),
    ("POST", "/api/v1/designs/{design}/delete"),
    ("POST", "/api/v1/jobs"),
    ("POST", "/api/v1/jobs/{job}/{attempt}/cancel"),
    ("GET", "/api/v1/jobs/{job}/{attempt}/design"),
    ("POST", "/api/v1/jobs/{job}/again"),
    ("GET", "/api/v1/artwork/{sha256}.svg"),
)
"""Every route there is. A test checks that none of them could fire anything."""
_PATTERN_PARTS = {
    "{name}": r"([a-z0-9][a-z0-9-]*\.(?:html|js|css|json))",
    "{font}": r"([A-Za-z0-9][A-Za-z0-9-]*\.(?:ttf|json|txt))",
    "{upload}": r"(u[0-9a-f]{16})",
    "{job}": r"(web-[A-Za-z0-9_-]{1,60})",
    "{attempt}": r"([1-9][0-9]{0,3})",
    "{sha256}": r"([0-9a-f]{64})",
    "{design}": r"(d[0-9a-f]{16})",
    "{preset}": r"(p[0-9a-f]{16})",
    "{material}": r"([a-z0-9][a-z0-9-]{0,39})",
    "{lens}": r"([a-z0-9][a-z0-9-]{0,39})",
}
_PUBLIC = frozenset(
    {
        "/",
        "/static/{name}",
        "/static/fonts/{font}",
        "/api/v1/health",
        "/api/v1/session",
        "/api/v1/login",
        "/api/v1/logout",
        "/api/v1/password",
    }
)

_LOG = logging.getLogger(__name__)


class Refusal(Exception):
    """An answer with an HTTP status and one plain sentence for the person using the page."""

    def __init__(self, status: int, sentence: str) -> None:
        super().__init__(sentence)
        self.status = status
        self.sentence = sentence


class Runner(Protocol):
    def inspect(self, data: bytes, settings: StationSettings) -> dict[str, object]: ...

    def convert(
        self, data: bytes, params: Mapping[str, object], settings: StationSettings
    ) -> tuple[dict[str, object], bytes | None]: ...

    def testgrid(
        self, params: Mapping[str, object], settings: StationSettings
    ) -> tuple[dict[str, object], bytes | None]: ...


class WebApp:
    """What the API does, apart from HTTP. Its methods raise ``Refusal``."""

    def __init__(
        self,
        config: WebConfig,
        *,
        store: WebStore,
        runner: Runner,
        spool: Spool,
        settings: Callable[[], StationSettings],
        sessions: Sessions,
        throttle: LoginThrottle,
        view: Callable[[], StationView],
        clock: Callable[[], float] = time.monotonic,
        wall: Callable[[], float] = time.time,
    ) -> None:
        self.config = config
        self._store = store
        self._runner = runner
        self._spool = spool
        self._raw_settings = settings
        self._sessions = sessions
        self._throttle = throttle
        self._view = view
        self._clock = clock
        self._wall = wall
        self._queue_lock = threading.Lock()
        self._queued_at: dict[str, float] = {}
        self._login_lock = threading.Lock()
        """One password check at a time: each takes 16 MiB of scrypt memory, and the throttle
        must see each failure before the next guess is checked."""

    # ------------------------------------------------------------------------- sessions

    def auth_mode(self) -> str:
        if not self.config.require_password:
            return "config_off"
        return self._store.auth_mode()

    def password_set(self) -> bool:
        return self._store.password_hash() is not None

    def session_ok(self, token: str | None) -> bool:
        mode = self.auth_mode()
        if mode in ("config_off", "none"):
            return True
        if mode == "password":
            return self._sessions.valid(token)
        return False

    def session(self, token: str | None) -> dict[str, object]:
        mode = self.auth_mode()
        if mode == "config_off":
            return {
                "auth_mode": "config_off",
                "needed": False,
                "configured": True,
                "password_set": self.password_set(),
                "valid": True,
            }
        if mode == "none":
            return {
                "auth_mode": "none",
                "needed": False,
                "configured": True,
                "password_set": False,
                "valid": True,
            }
        if mode == "password":
            return {
                "auth_mode": "password",
                "needed": True,
                "configured": True,
                "password_set": True,
                "valid": self._sessions.valid(token),
            }
        return {
            "auth_mode": "unconfigured",
            "needed": True,
            "configured": False,
            "password_set": False,
            "valid": False,
        }

    def login(self, body: Mapping[str, object]) -> str:
        mode = self.auth_mode()
        if mode in ("config_off", "none"):
            raise Refusal(409, "No password is required right now.")
        stored = self._store.password_hash()
        if stored is None:
            raise Refusal(503, NO_PASSWORD)
        password = body.get("password")
        with self._login_lock:
            if not self._throttle.allowed():
                raise Refusal(429, "Too many wrong passwords: wait a minute, then try again.")
            if not isinstance(password, str) or not verify_password(password, stored):
                self._throttle.failed()
                raise Refusal(401, "That password is not right.")
            self._throttle.succeeded()
        _LOG.info("Someone logged in to the page.")
        return self._sessions.new()

    def logout(self, token: str | None) -> None:
        self._sessions.drop(token)

    def set_access(
        self, token: str | None, body: Mapping[str, object]
    ) -> tuple[dict[str, object], str | None, bool]:
        """Configure or update studio access. Returns ``(payload, new_token, expire_cookie)``."""
        if not self.config.require_password:
            raise Refusal(
                409,
                "Password settings are turned off in web.toml (require_password = false).",
            )
        with self._login_lock:
            current = self._store.auth_mode()
            if current == "password" and not self._sessions.valid(token):
                raise Refusal(401, "Log in first.")
            target_mode = body.get("mode")
            if target_mode not in ("none", "password"):
                raise Refusal(400, 'Choose mode "none" or "password".')
            if current == "password":
                stored = self._store.password_hash()
                if stored is None:
                    raise Refusal(503, NO_PASSWORD)
                if not self._throttle.allowed():
                    raise Refusal(429, "Too many wrong passwords: wait a minute, then try again.")
                current_password = body.get("current_password")
                if not isinstance(current_password, str) or not verify_password(
                    current_password, stored
                ):
                    self._throttle.failed()
                    raise Refusal(401, "Your current password is not right.")
                self._throttle.succeeded()
            if target_mode == "none":
                self._store.set_passwordless()
                self._sessions.clear()
                _LOG.info("Studio access switched to passwordless mode.")
                return {"ok": True, "auth_mode": "none"}, None, current == "password"
            new_password = body.get("new_password")
            if not isinstance(new_password, str):
                raise Refusal(400, "Enter a new password.")
            problem = password_problem(new_password)
            if problem is not None:
                raise Refusal(400, problem)
            hashed = hash_password(new_password)
            self._store.set_password_hash(hashed)
            self._sessions.clear()
            fresh = self._sessions.new()
            _LOG.info("Studio password updated.")
            return {"ok": True, "auth_mode": "password"}, fresh, False

    # --------------------------------------------------------------------------- reading

    def _settings(self) -> StationSettings:
        base = self._raw_settings()
        _, active, _ = self._merged_lenses(base)
        if active is None:
            return base
        field = dict(base.field)
        field.update(
            {
                "field_size_mm": active["field_size_mm"],
                "scale_x": active["scale_x"],
                "scale_y": active["scale_y"],
                "swap_xy": active["swap_xy"],
                "flip_x": active["flip_x"],
                "flip_y": active["flip_y"],
                "window_mm": list(active["window_mm"]),  # type: ignore[arg-type]
                "red_offset_mm": list(active["red_offset_mm"]),  # type: ignore[arg-type]
                "red_scale": list(active["red_scale"]),  # type: ignore[arg-type]
            }
        )
        eng = active["engrave_window_mm"]
        centre = active["centre_mm"]
        return dataclasses.replace(
            base,
            correction=str(active["cor_label"]) or "none",
            cor_sha256=active["cor_sha256"] if isinstance(active["cor_sha256"], str) else None,
            face_mm=(float(active["face_width_mm"]), float(active["face_height_mm"])),  # type: ignore[arg-type]
            engrave_window_mm=(float(eng[0]), float(eng[1]), float(eng[2]), float(eng[3])),  # type: ignore[index]
            jig_centre_mm=(float(centre[0]), float(centre[1])),  # type: ignore[index]
            jig_rotation_deg=float(active["rotation_deg"]),  # type: ignore[arg-type]
            field=field,
        )

    def status(self) -> dict[str, object]:
        base = self._raw_settings()
        _, active, default_id = self._merged_lenses(base)
        settings = self._settings()
        materials, presets_by_name = self._merged_materials(settings)
        jobs = self._store.jobs(100)
        newest_attempt: dict[str, int] = {}
        for job in jobs:
            newest_attempt.setdefault(job.job_id, job.attempt)
        active_summary = (
            {
                "id": active["name"],
                "display_name": active["display_name"],
                "face_mm": [active["face_width_mm"], active["face_height_mm"]],
                "field_size_mm": active["field_size_mm"],
                "focal_distance_mm": active["focal_distance_mm"],
                "cor_label": active["cor_label"],
                "has_cor": active["cor_source"] != "none",
                "is_default": active["name"] == default_id,
            }
            if active is not None
            else None
        )
        return {
            "version": __version__,
            "store_id": self._store.store_id(),
            "station": self._view().to_json(),
            "materials": materials,
            "limits": dict(settings.plan_limits),
            "face": {
                "width_mm": settings.face_mm[0],
                "height_mm": settings.face_mm[1],
                "window_mm": list(settings.engrave_window_mm),
            },
            "active_lens": active_summary,
            "settings_error": settings.error,
            "preview_settings": self._preview_settings_payload(settings),
            "jobs": [
                _job_json(job, settings, newest_attempt[job.job_id], presets_by_name)
                for job in jobs
            ],
        }

    def _active_preview_settings(self, settings: StationSettings) -> dict[str, object]:
        saved = self._store.preview_settings() or {}
        speed = saved.get("speed_mm_s", settings.preview_speed_mm_s)
        outline = bool(settings.preview_outline and saved.get("outline", settings.preview_outline))
        tolerance = saved.get("tolerance_mm", settings.preview_tolerance_mm)
        return {
            "speed_mm_s": float(speed),  # type: ignore[arg-type]
            "outline": outline,
            "tolerance_mm": float(tolerance),  # type: ignore[arg-type]
        }

    def _preview_settings_payload(self, settings: StationSettings) -> dict[str, object]:
        active = self._active_preview_settings(settings)
        return {
            **active,
            "station_allows_outline": settings.preview_outline,
            "station_defaults": {
                "speed_mm_s": settings.preview_speed_mm_s,
                "outline": settings.preview_outline,
                "tolerance_mm": settings.preview_tolerance_mm,
            },
        }

    def preview_settings(self) -> dict[str, object]:
        return self._preview_settings_payload(self._settings())

    def save_preview_settings(self, body: Mapping[str, object]) -> dict[str, object]:
        settings = self._settings()
        if body.get("reset") is True:
            try:
                self._spool.write_preview_settings(None)
            except OSError:
                raise Refusal(
                    503, "The spool folder could not be written, so nothing was changed."
                ) from None
            self._store.clear_preview_settings()
            _LOG.info("Red-preview settings reset to station defaults.")
            return self._preview_settings_payload(settings)
        try:
            updates = check_preview_settings(dict(body))
        except ValueError as error:
            raise Refusal(400, str(error)) from None
        if not updates:
            raise Refusal(400, "Send speed_mm_s, outline, tolerance_mm, or reset: true.")
        merged = self._active_preview_settings(settings)
        merged.update(updates)
        merged["outline"] = bool(settings.preview_outline and merged["outline"])
        try:
            self._spool.write_preview_settings(merged)
        except OSError:
            raise Refusal(
                503, "The spool folder could not be written, so nothing was changed."
            ) from None
        self._store.set_preview_settings(merged)
        _LOG.info(
            "Red-preview settings saved: %.0f mm/s, outline=%s, tol=%.2f mm.",
            merged["speed_mm_s"],
            merged["outline"],
            merged["tolerance_mm"],
        )
        return self._preview_settings_payload(settings)

    # ------------------------------------------------------------------ lenses & galvo

    def _builtin_lenses(self, base: StationSettings) -> tuple[list[dict[str, object]], str]:
        """Built-in lens profiles from ``station.toml`` plus standard B4 110mm/200mm defaults."""
        f = base.field
        base_field_size = float(f.get("field_size_mm", 125.0))  # type: ignore[arg-type]
        base_scale_x = float(f.get("scale_x", 1.0))  # type: ignore[arg-type]
        base_scale_y = float(f.get("scale_y", 1.0))  # type: ignore[arg-type]
        base_swap = bool(f.get("swap_xy", True))
        base_flip_x = bool(f.get("flip_x", False))
        base_flip_y = bool(f.get("flip_y", False))
        raw_win = f.get("window_mm")
        base_win = (
            [float(v) for v in raw_win]
            if isinstance(raw_win, list) and len(raw_win) == 4
            else [
                -base_field_size / 2.0,
                -base_field_size / 2.0,
                base_field_size / 2.0,
                base_field_size / 2.0,
            ]
        )
        raw_ro = f.get("red_offset_mm")
        base_red_off = (
            [float(v) for v in raw_ro]
            if isinstance(raw_ro, list) and len(raw_ro) == 2
            else [0.0, 0.0]
        )
        raw_rs = f.get("red_scale")
        base_red_sc = (
            [float(v) for v in raw_rs]
            if isinstance(raw_rs, list) and len(raw_rs) == 2
            else [1.0, 1.0]
        )
        base_has_cor = base.cor_sha256 is not None and base.correction not in (
            "none",
            "unknown",
            "",
        )

        def _from_info(info: LensInfo) -> dict[str, object]:
            has_cor = info.cor_sha256 is not None and info.cor_label not in ("none", "")
            return {
                "name": info.name,
                "display_name": info.display_name,
                "focal_distance_mm": info.focal_distance_mm,
                "note": info.note,
                "field_size_mm": info.field_size_mm,
                "scale_x": info.scale_x,
                "scale_y": info.scale_y,
                "swap_xy": info.swap_xy,
                "flip_x": info.flip_x,
                "flip_y": info.flip_y,
                "window_mm": list(info.window_mm),
                "red_offset_mm": list(info.red_offset_mm),
                "red_scale": list(info.red_scale),
                "cor_source": "path" if has_cor else "none",
                "cor_sha256": info.cor_sha256 if has_cor else None,
                "cor_label": info.cor_label if has_cor else "none",
                "face_width_mm": info.face_width_mm,
                "face_height_mm": info.face_height_mm,
                "centre_mm": list(info.centre_mm),
                "rotation_deg": info.rotation_deg,
                "engrave_window_mm": list(info.engrave_window_mm),
                "builtin": True,
                "edited": False,
            }

        builtins: dict[str, dict[str, object]] = {}
        for info in base.lenses:
            builtins[info.name] = _from_info(info)

        default_id = "200mm" if base_field_size >= 190.0 else "110mm"
        if "110mm" not in builtins:
            is_base = default_id == "110mm"
            builtins["110mm"] = {
                "name": "110mm",
                "display_name": "110 x 110 mm (Fine Detail)",
                "focal_distance_mm": 203.0,
                "note": (
                    "Sharpest ~30 um spot for small text, QR codes, and anodized metal. "
                    "3 red focus dots overlap at ~203 mm."
                ),
                "field_size_mm": base_field_size if is_base else 125.0,
                "scale_x": base_scale_x if is_base else 1.0,
                "scale_y": base_scale_y if is_base else 1.0,
                "swap_xy": base_swap,
                "flip_x": base_flip_x,
                "flip_y": base_flip_y,
                "window_mm": base_win if is_base else [-55.0, -55.0, 55.0, 55.0],
                "red_offset_mm": base_red_off if is_base else [0.0, 0.0],
                "red_scale": base_red_sc if is_base else [1.0, 1.0],
                "cor_source": "station" if (is_base and base_has_cor) else "none",
                "cor_sha256": base.cor_sha256 if (is_base and base_has_cor) else None,
                "cor_label": base.correction if (is_base and base_has_cor) else "none",
                "face_width_mm": base.face_mm[0] if is_base else 110.0,
                "face_height_mm": base.face_mm[1] if is_base else 110.0,
                "centre_mm": list(base.jig_centre_mm) if is_base else [0.0, 0.0],
                "rotation_deg": base.jig_rotation_deg if is_base else 0.0,
                "engrave_window_mm": (
                    list(base.engrave_window_mm) if is_base else [1.0, 1.0, 109.0, 109.0]
                ),
                "builtin": True,
                "edited": False,
            }
        if "200mm" not in builtins:
            is_base = default_id == "200mm"
            builtins["200mm"] = {
                "name": "200mm",
                "display_name": "200 x 200 mm (Large Format)",
                "focal_distance_mm": 334.0,
                "note": (
                    "Large 200 x 200 mm (~7.8 in) field. Measure ~334 mm from head bottom to "
                    "workpiece with a ruler (side focus dots are aimed for 110 mm only)."
                ),
                "field_size_mm": base_field_size if is_base else 225.0,
                "scale_x": base_scale_x if is_base else 1.0,
                "scale_y": base_scale_y if is_base else 1.0,
                "swap_xy": base_swap,
                "flip_x": base_flip_x,
                "flip_y": base_flip_y,
                "window_mm": base_win if is_base else [-100.0, -100.0, 100.0, 100.0],
                "red_offset_mm": base_red_off if is_base else [-3.5, 3.0],
                "red_scale": base_red_sc if is_base else [1.0, 1.0],
                "cor_source": "station" if (is_base and base_has_cor) else "none",
                "cor_sha256": base.cor_sha256 if (is_base and base_has_cor) else None,
                "cor_label": base.correction if (is_base and base_has_cor) else "none",
                "face_width_mm": base.face_mm[0] if is_base else 200.0,
                "face_height_mm": base.face_mm[1] if is_base else 200.0,
                "centre_mm": list(base.jig_centre_mm) if is_base else [0.0, 0.0],
                "rotation_deg": base.jig_rotation_deg if is_base else 0.0,
                "engrave_window_mm": (
                    list(base.engrave_window_mm) if is_base else [2.0, 2.0, 198.0, 198.0]
                ),
                "builtin": True,
                "edited": False,
            }
        ordered_names = list(builtins)
        # Keep 110mm then 200mm first for clean UI presentation
        front = [n for n in ("110mm", "200mm") if n in builtins]
        rest = [n for n in ordered_names if n not in front]
        return [builtins[n] for n in (*front, *rest)], default_id

    def _merged_lenses(
        self, base: StationSettings
    ) -> tuple[list[dict[str, object]], dict[str, object] | None, str]:
        builtins, default_id = self._builtin_lenses(base)
        stored = self._store.list_lenses()
        overrides = {item.name: item for item in stored if item.is_override}
        customs = [item for item in stored if not item.is_override]
        items: list[dict[str, object]] = []
        for entry in builtins:
            name = str(entry["name"])
            ov = overrides.get(name)
            if ov is not None:
                merged = {**entry, **ov.config, "name": name, "display_name": ov.display_name}
                merged["builtin"] = True
                merged["edited"] = True
                merged["updated_at"] = ov.updated_at
                items.append(merged)
            else:
                items.append(entry)
        for item in customs:
            entry = {
                **item.config,
                "name": item.name,
                "display_name": item.display_name,
                "builtin": False,
                "edited": False,
                "updated_at": item.updated_at,
            }
            items.append(entry)
        by_name = {str(item["name"]): item for item in items}
        active_id = self._store.active_lens_id()
        if active_id is None or active_id not in by_name:
            spool_lens = self._spool.read_lens_settings()
            if spool_lens is not None and str(spool_lens["lens_id"]) in by_name:
                active_id = str(spool_lens["lens_id"])
            else:
                active_id = default_id
        return items, by_name.get(active_id), default_id

    def _lens_spool_payload(self, item: Mapping[str, object]) -> dict[str, object]:
        return check_lens_settings(
            {
                "lens_id": item["name"],
                "display_name": item["display_name"],
                "focal_distance_mm": item["focal_distance_mm"],
                "field_size_mm": item["field_size_mm"],
                "scale_x": item["scale_x"],
                "scale_y": item["scale_y"],
                "swap_xy": item["swap_xy"],
                "flip_x": item["flip_x"],
                "flip_y": item["flip_y"],
                "window_mm": item["window_mm"],
                "red_offset_mm": item["red_offset_mm"],
                "red_scale": item["red_scale"],
                "cor_source": item["cor_source"],
                "cor_sha256": item["cor_sha256"],
                "cor_label": item.get("cor_label", "none"),
                "face_width_mm": item["face_width_mm"],
                "face_height_mm": item["face_height_mm"],
                "centre_mm": item["centre_mm"],
                "rotation_deg": item["rotation_deg"],
                "engrave_window_mm": item["engrave_window_mm"],
            }
        )

    def _lenses_payload(self, base: StationSettings) -> dict[str, object]:
        items, active, default_id = self._merged_lenses(base)
        active_id = str(active["name"]) if active is not None else default_id
        hw_needs_cor = base.mode == "hardware" and not base.allow_no_correction
        return {
            "active_id": active_id,
            "default_id": default_id,
            "active": active,
            "hardware_requires_cor": hw_needs_cor,
            "lenses": items,
        }

    def lenses(self) -> dict[str, object]:
        return self._lenses_payload(self._raw_settings())

    def _require_lens_confirmation(
        self, body: Mapping[str, object], target_face_width: float
    ) -> None:
        if body.get("confirmed_steps") != 3:
            raise Refusal(
                400,
                "Complete all 3 lens and galvo safety confirmation steps before activating "
                "this lens.",
            )
        typed = body.get("typed_width")
        expected = round(target_face_width)
        try:
            parsed = round(float(str(typed).strip())) if typed is not None else None
        except ValueError:
            parsed = None
        if parsed != expected:
            raise Refusal(
                400,
                f"Type {expected} to confirm the {expected} mm work area width for this lens.",
            )

    def _write_active_lens_to_spool(
        self, base: StationSettings, item: Mapping[str, object], default_id: str
    ) -> None:
        if (
            base.mode == "hardware"
            and not base.allow_no_correction
            and item["cor_source"] == "none"
        ):
            raise Refusal(
                409,
                f'Lens "{item["display_name"]}" has no .cor correction file yet. Upload its .cor '
                "file (such as jcz200.cor from your laser USB drive) before activating it in "
                "hardware mode.",
            )
        if item["cor_source"] == "spool":
            sha = item.get("cor_sha256")
            if not isinstance(sha, str) or not self._spool.has_cor_blob(sha):
                raise Refusal(
                    409,
                    "The uploaded .cor file for this lens is no longer in the spool. "
                    "Upload it again.",
                )
        try:
            payload = self._lens_spool_payload(item)
        except ValueError as exc:
            raise Refusal(400, str(exc)) from None
        try:
            if item["name"] == default_id and item.get("builtin") and not item.get("edited"):
                self._spool.write_lens_settings(None)
            else:
                self._spool.write_lens_settings(payload)
        except OSError:
            raise Refusal(
                503, "The spool folder could not be written, so the active lens did not change."
            ) from None

    def select_lens(self, body: Mapping[str, object]) -> dict[str, object]:
        base = self._raw_settings()
        items, _, default_id = self._merged_lenses(base)
        target_id = body.get("lens")
        if not isinstance(target_id, str):
            raise Refusal(400, "Name the lens profile to activate.")
        target = next((item for item in items if item["name"] == target_id), None)
        if target is None:
            raise Refusal(404, f'There is no lens profile named "{target_id}".')
        self._require_lens_confirmation(body, float(target["face_width_mm"]))  # type: ignore[arg-type]
        self._write_active_lens_to_spool(base, target, default_id)
        self._store.set_active_lens_id(target_id)
        _LOG.info(
            "Active lens switched to %s (%s, %.0fx%.0f mm).",
            target_id,
            target["display_name"],
            float(target["face_width_mm"]),  # type: ignore[arg-type]
            float(target["face_height_mm"]),  # type: ignore[arg-type]
        )
        return self._lenses_payload(base)

    def _parse_lens_body(
        self,
        body: Mapping[str, object],
        *,
        name: str,
        existing: Mapping[str, object] | None,
    ) -> tuple[str, dict[str, object]]:
        display_name = (
            _preset_display_name(body.get("display_name"))
            if "display_name" in body or existing is None
            else str(existing["display_name"])
        )
        note = (
            _preset_note(body.get("note"))
            if "note" in body
            else str(existing.get("note", ""))
            if existing is not None
            else ""
        )
        src = existing or {}
        candidate: dict[str, object] = {
            "lens_id": name,
            "display_name": display_name,
            "focal_distance_mm": body.get("focal_distance_mm", src.get("focal_distance_mm", 203.0)),
            "field_size_mm": body.get("field_size_mm", src.get("field_size_mm", 125.0)),
            "scale_x": body.get("scale_x", src.get("scale_x", 1.0)),
            "scale_y": body.get("scale_y", src.get("scale_y", 1.0)),
            "swap_xy": body.get("swap_xy", src.get("swap_xy", True)),
            "flip_x": body.get("flip_x", src.get("flip_x", False)),
            "flip_y": body.get("flip_y", src.get("flip_y", False)),
            "window_mm": body.get("window_mm", src.get("window_mm", [-55.0, -55.0, 55.0, 55.0])),
            "red_offset_mm": body.get("red_offset_mm", src.get("red_offset_mm", [0.0, 0.0])),
            "red_scale": body.get("red_scale", src.get("red_scale", [1.0, 1.0])),
            "cor_source": src.get("cor_source", "none"),
            "cor_sha256": src.get("cor_sha256"),
            "cor_label": src.get("cor_label", "none"),
            "face_width_mm": body.get("face_width_mm", src.get("face_width_mm", 110.0)),
            "face_height_mm": body.get("face_height_mm", src.get("face_height_mm", 110.0)),
            "centre_mm": body.get("centre_mm", src.get("centre_mm", [0.0, 0.0])),
            "rotation_deg": body.get("rotation_deg", src.get("rotation_deg", 0.0)),
            "engrave_window_mm": body.get(
                "engrave_window_mm", src.get("engrave_window_mm", [1.0, 1.0, 109.0, 109.0])
            ),
        }
        try:
            checked = check_lens_settings(candidate)
        except ValueError as exc:
            raise Refusal(400, str(exc)) from None
        config = {k: v for k, v in checked.items() if k not in ("lens_id", "display_name")}
        config["note"] = note
        return display_name, config

    def create_lens(self, body: Mapping[str, object]) -> dict[str, object]:
        base = self._raw_settings()
        items, _, _ = self._merged_lenses(base)
        display_name = _preset_display_name(body.get("display_name"))
        raw_name = body.get("name")
        slug = _preset_slug(raw_name if raw_name else display_name)
        if any(item["name"] == slug for item in items):
            raise Refusal(409, f'A lens profile named "{slug}" already exists.')
        display_name, config = self._parse_lens_body(body, name=slug, existing=None)
        saved = self._store.upsert_lens(
            name=slug,
            display_name=display_name,
            config=config,
            updated_at=_iso(self._wall()),
            is_override=False,
        )
        if saved is None:
            raise Refusal(409, f"The page keeps at most {MAX_LENSES} custom lens profiles.")
        _LOG.info("Custom lens profile %s (%s) created.", slug, display_name)
        return self._lenses_payload(base)

    def update_lens(self, name: str, body: Mapping[str, object]) -> dict[str, object]:
        base = self._raw_settings()
        items, active, default_id = self._merged_lenses(base)
        existing = next((item for item in items if item["name"] == name), None)
        if existing is None:
            raise Refusal(404, f'There is no lens profile named "{name}".')
        display_name, config = self._parse_lens_body(body, name=name, existing=existing)
        is_active = active is not None and active["name"] == name
        if is_active:
            self._require_lens_confirmation(body, float(config["face_width_mm"]))  # type: ignore[arg-type]
        updated_entry = {
            **existing,
            **config,
            "name": name,
            "display_name": display_name,
            "edited": bool(existing.get("builtin")),
        }
        if is_active:
            self._write_active_lens_to_spool(base, updated_entry, default_id)
        self._store.upsert_lens(
            name=name,
            display_name=display_name,
            config=config,
            updated_at=_iso(self._wall()),
            is_override=bool(existing.get("builtin")),
        )
        _LOG.info("Lens profile %s (%s) updated.", name, display_name)
        return self._lenses_payload(base)

    def reset_lens(self, name: str, body: Mapping[str, object]) -> dict[str, object]:
        base = self._raw_settings()
        builtins, default_id = self._builtin_lenses(base)
        builtin = next((item for item in builtins if item["name"] == name), None)
        if builtin is None:
            raise Refusal(404, f'There is no built-in lens named "{name}".')
        _, active, _ = self._merged_lenses(base)
        is_active = active is not None and active["name"] == name
        if is_active:
            self._require_lens_confirmation(body, float(builtin["face_width_mm"]))  # type: ignore[arg-type]
            self._write_active_lens_to_spool(base, builtin, default_id)
        self._store.delete_lens_override(name)
        _LOG.info("Built-in lens %s reset to defaults.", name)
        return self._lenses_payload(base)

    def delete_lens(self, name: str) -> dict[str, object]:
        base = self._raw_settings()
        _, active, _ = self._merged_lenses(base)
        if active is not None and active["name"] == name:
            raise Refusal(409, "Switch to another lens before deleting the active lens profile.")
        if not self._store.delete_custom_lens(name):
            raise Refusal(404, "That custom lens profile was not found.")
        _LOG.info("Custom lens profile %s deleted.", name)
        return self._lenses_payload(base)

    def upload_lens_cor(self, name: str, filename: str, data: bytes) -> dict[str, object]:
        base = self._raw_settings()
        items, active, default_id = self._merged_lenses(base)
        existing = next((item for item in items if item["name"] == name), None)
        if existing is None:
            raise Refusal(404, f'There is no lens profile named "{name}".')
        if not data:
            raise Refusal(400, "The correction file is empty.")
        try:
            cor_info = self._spool.write_cor_blob(data)
        except ValueError as exc:
            raise Refusal(400, str(exc)) from None
        except OSError:
            raise Refusal(503, "The spool folder could not store the .cor file.") from None
        label = Path(filename).name[:80] if filename else "lens.cor"
        _, config = self._parse_lens_body({}, name=name, existing=existing)
        config["cor_source"] = "spool"
        config["cor_sha256"] = cor_info["sha256"]
        config["cor_label"] = label
        updated_entry = {
            **existing,
            **config,
            "name": name,
            "display_name": existing["display_name"],
            "edited": bool(existing.get("builtin")),
        }
        if active is not None and active["name"] == name:
            self._write_active_lens_to_spool(base, updated_entry, default_id)
        self._store.upsert_lens(
            name=name,
            display_name=str(existing["display_name"]),
            config=config,
            updated_at=_iso(self._wall()),
            is_override=bool(existing.get("builtin")),
        )
        _LOG.info(
            "Uploaded .cor %s (%s, implied %.1f mm) for lens %s.",
            label,
            cor_info["layout"],
            float(cor_info["implied_field_mm"]),  # type: ignore[arg-type]
            name,
        )
        return {**self._lenses_payload(base), "cor": cor_info}

    def setup(self) -> dict[str, object]:
        try:
            waiting: int | None = self._spool.waiting(INBOX)
        except OSError:
            waiting = None
        return {
            "version": __version__,
            "station": self._settings().to_json(),
            "web": {
                "listen": self.config.listen,
                "port": self.config.port,
                "allowed_hosts": list(self.config.allowed_hosts),
                "require_password": self.config.require_password,
                "auth_mode": self.auth_mode(),
            },
            "network": _read_netsetup_status(self.config.netsetup_status),
            "inbox_waiting": waiting,
        }

    def original(self, upload_id: str) -> bytes:
        upload = self._store.get_upload(upload_id)
        if upload is None:
            raise Refusal(404, "That upload is no longer kept: choose the file again.")
        return upload.data

    def job_design(self, job_id: str, attempt: int) -> dict[str, object]:
        design = self._store.job_design(job_id, attempt)
        if design is None:
            raise Refusal(404, "No design is kept with this job.")
        return {"design": design}

    def artwork(self, sha256: str) -> bytes:
        data = self._store.artwork(sha256)
        if data is None:
            raise Refusal(404, "That artwork is not kept here.")
        return data

    # ----------------------------------------------------------------- uploading, checking

    def upload(self, name: str, data: bytes) -> dict[str, object]:
        if not data:
            raise Refusal(400, "The file is empty.")
        settings = self._settings()
        try:
            found = self._runner.inspect(data, settings)
        except ChildError as error:
            raise Refusal(400, str(error)) from None
        self._store.prune(now=self._wall())
        upload_id = self._store.add_upload(
            name,
            data,
            width_mm=float(found["width_mm"]),  # type: ignore[arg-type]
            height_mm=float(found["height_mm"]),  # type: ignore[arg-type]
            colours=found["colours"],  # type: ignore[arg-type]
            default_colours=found["default_colours"],  # type: ignore[arg-type]
            now=self._wall(),
        )
        _LOG.info("Upload %s kept: %s.", upload_id, name)
        return {"upload_id": upload_id, "name": name, **found}

    def check(self, upload_id: str, body: Mapping[str, object]) -> dict[str, object]:
        upload = self._store.get_upload(upload_id)
        if upload is None:
            raise Refusal(404, "That upload is no longer kept: choose the file again.")
        settings = self._settings()
        params = _placement_params(body)
        effective_passes = self._resolve_passes(
            settings, params.get("material"), body.get("passes")
        )
        if effective_passes is not None:
            params["passes"] = list(effective_passes)
        try:
            result, profile = self._runner.convert(upload.data, params, settings)
        except ChildError as error:
            raise Refusal(400, str(error)) from None
        result = dict(result)
        if profile is not None:
            report = {k: v for k, v in result.items() if k != "paths"}
            report["material"] = params["material"]
            if effective_passes is not None:
                report["passes"] = list(effective_passes)
            placement = {k: params[k] for k in _PLACEMENT_KEYS}
            placement["colours"] = params["colours"]
            if effective_passes is not None:
                placement["passes"] = list(effective_passes)
            sha = self._store.add_check(upload_id, placement, profile, report, now=self._wall())
            self._store.prune(now=self._wall())  # checks pile up without new uploads too
            result["sha256"] = sha
        else:
            result["sha256"] = None
        return result

    def check_design(self, body: Mapping[str, object]) -> dict[str, object]:
        """The editor's composed design, converted once where it already is: the face's own size
        at its centre, unturned. Kept as an upload and a check only when not refused."""
        svg = body.get("svg")
        if not isinstance(svg, str):
            raise Refusal(400, "The request does not carry the design as SVG text.")
        if not svg:
            raise Refusal(400, "The design is empty.")
        try:
            data = svg.encode("utf-8")
        except UnicodeEncodeError:
            raise Refusal(400, "The design's SVG text is not valid Unicode.") from None
        name = body.get("name")
        if name is not None and not isinstance(name, str):
            raise Refusal(400, "The design's name is not text.")
        name = _file_name(name) if name else "design.svg"
        name = name if name != "artwork.svg" else "design.svg"
        settings = self._settings()
        face_w, face_h = settings.face_mm
        params = _placement_params(
            {
                "cx_mm": face_w / 2,
                "cy_mm": face_h / 2,
                "width_mm": float(face_w),
                "height_mm": float(face_h),
                "rotation_deg": 0.0,
                "colours": body.get("colours"),
                "material": body.get("material"),
            }
        )
        effective_passes = self._resolve_passes(
            settings, params.get("material"), body.get("passes")
        )
        if effective_passes is not None:
            params["passes"] = list(effective_passes)
        try:
            result, profile = self._runner.convert(data, params, settings)
        except ChildError as error:
            raise Refusal(400, str(error)) from None
        result = dict(result)
        result["upload_id"] = None
        if profile is None:
            result["sha256"] = None
            return result
        self._store.prune(now=self._wall())
        colours = params["colours"]
        upload_id = self._store.add_upload(
            name,
            data,
            width_mm=float(face_w),
            height_mm=float(face_h),
            colours=colours,  # type: ignore[arg-type]
            default_colours=colours,  # type: ignore[arg-type]
            now=self._wall(),
        )
        report = {k: v for k, v in result.items() if k not in ("paths", "upload_id")}
        report["material"] = params["material"]
        if effective_passes is not None:
            report["passes"] = list(effective_passes)
        placement = {k: params[k] for k in _PLACEMENT_KEYS}
        placement["colours"] = params["colours"]
        if effective_passes is not None:
            placement["passes"] = list(effective_passes)
        # kept for "Open in editor"; never sent to the station. A bad one is just not kept.
        with contextlib.suppress(Refusal):
            placement["design"] = json.loads(_design_text(body.get("design")))
        result["sha256"] = self._store.add_check(
            upload_id, placement, profile, report, now=self._wall()
        )
        result["upload_id"] = upload_id
        _LOG.info("Design %s checked: %s.", upload_id, name)
        return result

    # ------------------------------------------------------------------ material presets

    def _merged_materials(
        self, settings: StationSettings
    ) -> tuple[list[dict[str, object]], dict[str, Preset]]:
        stored = self._store.list_presets()
        overrides = {p.name: p for p in stored if p.is_override}
        customs = [p for p in stored if not p.is_override]
        items = [_builtin_material_json(m, overrides.get(m.name)) for m in settings.materials]
        items.extend(_preset_json(p) for p in customs)
        return items, {p.name: p for p in stored}

    def presets(self) -> dict[str, object]:
        settings = self._settings()
        items, _ = self._merged_materials(settings)
        return {"presets": items, "limits": dict(settings.plan_limits)}

    def save_preset(self, body: Mapping[str, object]) -> dict[str, object]:
        settings = self._settings()
        display_name = _preset_display_name(body.get("display_name"))
        raw_name = body.get("name")
        slug = _preset_slug(raw_name if raw_name else display_name)
        if settings.material(slug) is not None:
            raise Refusal(409, f"A built-in material named {slug!r} already exists.")
        surface = _preset_surface(body.get("surface"))
        note = _preset_note(body.get("note"))
        calibrated = _preset_calibrated(body.get("calibrated"), default=False)
        passes = _checked_passes(body.get("passes"), settings)
        try:
            preset = self._store.add_preset(
                name=slug,
                display_name=display_name,
                surface=surface,
                note=note,
                passes=passes,
                calibrated=calibrated,
                updated_at=_iso(self._wall()),
            )
        except ValueError as error:
            raise Refusal(409, str(error)) from None
        if preset is None:
            raise Refusal(
                409, f"The page keeps at most {MAX_PRESETS} custom presets: delete one first."
            )
        _LOG.info("Preset %s (%s) saved.", preset.id, preset.name)
        return {"preset": _preset_json(preset)}

    def update_preset(self, preset_id: str, body: Mapping[str, object]) -> dict[str, object]:
        settings = self._settings()
        display_name = _preset_display_name(body.get("display_name"))
        surface = _preset_surface(body.get("surface"))
        note = _preset_note(body.get("note"))
        calibrated = (
            _preset_calibrated(body.get("calibrated"), default=False)
            if "calibrated" in body
            else None
        )
        passes = _checked_passes(body.get("passes"), settings)
        preset = self._store.update_preset(
            preset_id,
            display_name=display_name,
            surface=surface,
            note=note,
            passes=passes,
            calibrated=calibrated,
            updated_at=_iso(self._wall()),
        )
        if preset is None:
            raise Refusal(404, "That preset is no longer kept.")
        _LOG.info("Preset %s (%s) updated.", preset.id, preset.name)
        return {"preset": _preset_json(preset)}

    def save_builtin_override(self, name: str, body: Mapping[str, object]) -> dict[str, object]:
        settings = self._settings()
        builtin = settings.material(name)
        if builtin is None:
            raise Refusal(404, f"There is no built-in preset named {name!r}.")
        existing = self._store.get_preset_by_name(name)
        display_name = (
            _preset_display_name(body.get("display_name"))
            if "display_name" in body
            else (existing.display_name if existing is not None else builtin.display_name)
        )
        default_surface = builtin.name if builtin.name in _SURFACES else "aluminium"
        surface = (
            _preset_surface(body.get("surface"))
            if "surface" in body
            else (existing.surface if existing is not None else default_surface)
        )
        note = (
            _preset_note(body.get("note"))
            if "note" in body
            else (existing.note if existing is not None else builtin.calibration_note)
        )
        default_cal = existing.calibrated if existing is not None else builtin.calibrated
        calibrated = (
            _preset_calibrated(body.get("calibrated"), default=default_cal)
            if "calibrated" in body
            else default_cal
        )
        passes = _checked_passes(body.get("passes"), settings)
        saved = self._store.upsert_builtin_override(
            name=name,
            display_name=display_name,
            surface=surface,
            note=note,
            passes=passes,
            calibrated=calibrated,
            updated_at=_iso(self._wall()),
        )
        _LOG.info("Built-in preset %s updated in web store.", name)
        return {"preset": _builtin_material_json(builtin, saved)}

    def reset_builtin_override(self, name: str) -> dict[str, object]:
        settings = self._settings()
        builtin = settings.material(name)
        if builtin is None:
            raise Refusal(404, f"There is no built-in preset named {name!r}.")
        self._store.delete_builtin_override(name)
        _LOG.info("Built-in preset %s reset to station.toml default.", name)
        return {"preset": _builtin_material_json(builtin, None)}

    def delete_preset(self, preset_id: str) -> dict[str, object]:
        if not self._store.delete_preset(preset_id):
            raise Refusal(404, "That preset is no longer kept.")
        _LOG.info("Preset %s deleted.", preset_id)
        return {"ok": True}

    # ------------------------------------------------------------------------ test grids

    def check_testgrid(self, body: Mapping[str, object]) -> dict[str, object]:
        settings = self._settings()
        material = body.get("material")
        if material is not None and (
            not isinstance(material, str) or not _MATERIAL.fullmatch(material)
        ):
            raise Refusal(400, "Choose a valid material name for the test grid.")
        try:
            result, svg = self._runner.testgrid(body, settings)
        except ChildError as error:
            raise Refusal(400, str(error)) from None
        result = dict(result)
        if svg is not None and not result.get("refusal"):
            mat_name = material if isinstance(material, str) and material else "custom"
            summary = {
                "grid_id": result.get("grid_id", ""),
                "cell_count": result.get("cell_count", 0),
                "rows": result.get("rows"),
                "columns": result.get("columns"),
                "min_dose_j_mm2": result.get("min_dose_j_mm2"),
                "max_dose_j_mm2": result.get("max_dose_j_mm2"),
            }
            report = {
                "material": mat_name,
                "estimate_s": result.get("estimate_s"),
                "test_spec": result.get("test_spec"),
                "grid_id": result.get("grid_id"),
                "grid_summary": summary,
            }
            placement = {"test_spec": result.get("test_spec"), "grid_summary": summary}
            sha = self._store.add_check("testgrid", placement, svg, report, now=self._wall())
            self._store.prune(now=self._wall())
            result["sha256"] = sha
        else:
            result["sha256"] = None
        return result

    def queue_testgrid(self, body: Mapping[str, object]) -> dict[str, object]:
        sha = body.get("sha256")
        if not isinstance(sha, str) or not _SHA256.fullmatch(sha):
            raise Refusal(400, "The request does not name a checked test grid.")
        check = self._store.get_check(sha)
        if check is None or check.upload_id != "testgrid" or check.report.get("refusal"):
            raise Refusal(404, "That test grid preview is no longer known: preview it again.")
        test_spec = check.report.get("test_spec")
        if not isinstance(test_spec, str) or not test_spec:
            raise Refusal(400, "That preview is not a test grid.")
        material = body.get("material") or check.report.get("material") or "custom"
        if not isinstance(material, str) or not _MATERIAL.fullmatch(material):
            raise Refusal(400, "Choose a valid material name.")
        default_label = str(check.report.get("grid_id") or "testgrid")
        label = _label(body.get("label"), default_label)
        estimate = check.report.get("estimate_s")
        placement = dict(check.placement)
        with self._queue_lock:
            now = self._clock()
            for old_sha, queued_at in list(self._queued_at.items()):
                if now - queued_at >= REQUEUE_GUARD_S:
                    del self._queued_at[old_sha]
            last = self._queued_at.get(sha)
            if last is not None and now - last < REQUEUE_GUARD_S:
                raise Refusal(409, "It was just queued.")
            self._inbox_has_room()
            job_id = new_job_id(self._wall())
            self._send(
                job_id,
                1,
                label,
                material,
                check.profile,
                kind="test",
                test_spec=test_spec,
            )
            self._queued_at[sha] = self._clock()
            self._store.add_job(
                job_id,
                1,
                label=label,
                material=material,
                artwork=check.profile,
                placement=placement,
                estimate_s=estimate if isinstance(estimate, (int, float)) else None,
                upload_name=f"{default_label}.grid",
                created_at=_iso(self._wall()),
                design=None,
            )
        _LOG.info("Queued test grid %s (%s) on %s.", job_id, label, material)
        return {"job_id": job_id, "attempt": 1}

    # ---------------------------------------------------------------------- saved designs

    def designs(self) -> dict[str, object]:
        return {
            "designs": [
                {"id": design_id, "name": name, "bytes": size}
                for design_id, name, size in self._store.designs()
            ]
        }

    def design(self, design_id: str) -> dict[str, object]:
        kept = self._store.get_design(design_id)
        if kept is None:
            raise Refusal(404, "That design is no longer kept.")
        return {"id": design_id, "name": kept[0], "design": json.loads(kept[1])}

    def save_design(self, body: Mapping[str, object]) -> dict[str, object]:
        name = _design_name(body.get("name"))
        text = _design_text(body.get("design"))
        design_id = self._store.add_design(name, text)
        if design_id is None:
            raise Refusal(409, f"The page keeps at most {MAX_DESIGNS} designs: delete one first.")
        _LOG.info("Design %s saved.", design_id)
        return {"id": design_id}

    def change_design(self, design_id: str, body: Mapping[str, object]) -> dict[str, object]:
        if body.get("name") is None and body.get("design") is None:
            raise Refusal(400, "Send a new name or a new design.")
        name = _design_name(body["name"]) if body.get("name") is not None else None
        text = _design_text(body["design"]) if body.get("design") is not None else None
        if not self._store.update_design(design_id, name=name, design=text):
            raise Refusal(404, "That design is no longer kept.")
        return {"id": design_id}

    def delete_design(self, design_id: str) -> dict[str, object]:
        if not self._store.delete_design(design_id):
            raise Refusal(404, "That design is no longer kept.")
        _LOG.info("Design %s deleted.", design_id)
        return {"ok": True}

    # ------------------------------------------------------------------ jobs to the spool

    def queue(self, body: Mapping[str, object]) -> dict[str, object]:
        sha = body.get("sha256")
        material = body.get("material")
        if not isinstance(sha, str) or not _SHA256.fullmatch(sha):
            raise Refusal(400, "The request does not name a checked preview.")
        check = self._store.get_check(sha)
        if check is None or check.report.get("refusal"):
            raise Refusal(404, "That preview is no longer known: check the placement again.")
        settings = self._settings()
        raw_passes = body.get("passes")
        passes = self._resolve_passes(settings, material, raw_passes)
        name = self._material_ok(settings, material, has_passes=passes is not None)
        if check.report.get("material") != material:
            raise Refusal(409, "The material changed since the preview: check it again.")
        checked_passes = check.report.get("passes")
        want_passes = None if passes is None else list(passes)
        if checked_passes != want_passes:
            raise Refusal(409, "Laser settings changed since the preview: preview it again.")
        upload = self._store.get_upload(check.upload_id)
        upload_name = upload.name if upload is not None else "artwork.svg"
        label = _label(body.get("label"), upload_name)
        estimate = check.report.get("estimate_s")
        placement = dict(check.placement)
        design = placement.pop("design", None)
        if passes is not None:
            placement["passes"] = list(passes)
        replace_waiting = bool(body.get("replace_waiting"))
        replaced = 0
        with self._queue_lock:
            now = self._clock()
            for old_sha, queued_at in list(self._queued_at.items()):
                if now - queued_at >= REQUEUE_GUARD_S:
                    del self._queued_at[old_sha]
            if replace_waiting:
                view = self._view()
                if view.mode not in ("holding", "releasing", "marking"):
                    to_cancel: dict[tuple[str, int], bool] = {}
                    for existing in self._store.jobs(100):
                        if (
                            not existing.finished
                            and existing.stage in _WAITING_TO_CANCEL
                            and not existing.cancel_asked
                        ):
                            to_cancel[(existing.job_id, existing.attempt)] = True
                    cur = view.job
                    if (
                        isinstance(cur, dict)
                        and cur.get("ours")
                        and cur.get("state") in ("queued", "ready", "previewing")
                        and isinstance(cur.get("job_id"), str)
                        and isinstance(cur.get("attempt"), int)
                    ):
                        to_cancel.setdefault((cur["job_id"], cur["attempt"]), False)
                    for (old_id, old_attempt), in_store in to_cancel.items():
                        try:
                            self._spool.write_cancel(old_id, old_attempt)
                        except OSError:
                            continue
                        if in_store:
                            self._store.mark_cancel_asked(old_id, old_attempt)
                        replaced += 1
                    if replaced:
                        self._queued_at.clear()
            last = self._queued_at.get(sha)
            if last is not None and now - last < REQUEUE_GUARD_S:
                raise Refusal(409, "It was just queued.")
            self._inbox_has_room()
            job_id = new_job_id(self._wall())
            self._send(job_id, 1, label, name, check.profile, passes=passes)
            self._queued_at[sha] = self._clock()
            self._store.add_job(
                job_id,
                1,
                label=label,
                material=name,
                artwork=check.profile,
                placement=placement,
                estimate_s=estimate if isinstance(estimate, (int, float)) else None,
                upload_name=upload_name,
                created_at=_iso(self._wall()),
                design=design if isinstance(design, dict) else None,
            )
        _LOG.info("Queued %s attempt 1 on %s (replaced %d).", job_id, name, replaced)
        return {"job_id": job_id, "attempt": 1, "replaced": replaced}

    def cancel(self, job_id: str, attempt: int) -> dict[str, object]:
        job = self._store.get_job(job_id, attempt)
        if job is None:
            raise Refusal(404, "The page has no such job.")
        if job.finished:
            raise Refusal(409, "That job has already finished.")
        try:
            self._spool.write_cancel(job_id, attempt)
        except OSError:
            raise Refusal(
                503, "The spool folder could not be written, so nothing was asked."
            ) from None
        self._store.mark_cancel_asked(job_id, attempt)
        with self._queue_lock:
            self._queued_at.clear()
        _LOG.info("Asked the station to cancel %s attempt %d.", job_id, attempt)
        return {
            "ok": True,
            "message": "The station cancels it unless it is already being engraved.",
        }

    def again(self, job_id: str) -> dict[str, object]:
        settings = self._settings()
        with self._queue_lock:
            attempts = self._store.attempts(job_id)
            if not attempts:
                raise Refusal(404, "The page has no such job.")
            newest = self._store.get_job(job_id, attempts[-1])
            assert newest is not None
            if not newest.finished:
                raise Refusal(409, "The last attempt has not finished yet.")
            if newest.attempt >= 9999:
                raise Refusal(409, "This job has been tried as often as it can be.")
            test_spec = newest.placement.get("test_spec")
            stored_passes = newest.placement.get("passes")
            if isinstance(test_spec, str) and test_spec:
                name = newest.material
                kind = "test"
                passes = None
            else:
                kind = "order"
                passes = (
                    check_passes(stored_passes)
                    if stored_passes is not None
                    else self._resolve_passes(settings, newest.material, None)
                )
                name = self._material_ok(settings, newest.material, has_passes=passes is not None)
                test_spec = None
            artwork = self._store.artwork(newest.artwork_sha256)
            if artwork is None:
                raise Refusal(410, "The artwork of this job is no longer kept.")
            attempt = newest.attempt + 1
            self._inbox_has_room()
            self._send(
                job_id,
                attempt,
                newest.label,
                name,
                artwork,
                kind=kind,
                passes=passes,
                test_spec=test_spec,
            )
            self._store.add_job(
                job_id,
                attempt,
                label=newest.label,
                material=name,
                artwork=artwork,
                placement=newest.placement,
                estimate_s=newest.estimate_s,
                upload_name=newest.upload_name,
                created_at=_iso(self._wall()),
                design=self._store.job_design(job_id, newest.attempt),
            )
        _LOG.info("Queued %s again, attempt %d.", job_id, attempt)
        return {"job_id": job_id, "attempt": attempt}

    # ---------------------------------------------------------------------------- helpers

    def _resolve_passes(
        self, settings: StationSettings, material: object, raw_passes: object
    ) -> tuple[dict[str, object], ...] | None:
        if raw_passes is not None:
            return _checked_passes(raw_passes, settings)
        if isinstance(material, str):
            preset = self._store.get_preset_by_name(material)
            if preset is not None:
                return _checked_passes(list(preset.passes), settings)
        return None

    def _material_ok(
        self, settings: StationSettings, material: object, *, has_passes: bool = False
    ) -> str:
        if not isinstance(material, str) or not _MATERIAL.fullmatch(material):
            raise Refusal(400, "Choose a material.")
        if has_passes:
            return material
        if settings.material(material) is None and self._store.get_preset_by_name(material) is None:
            raise Refusal(400, f"The station has no settings for the material {material}.")
        return material

    def _inbox_has_room(self) -> None:
        try:
            waiting = self._spool.waiting(INBOX)
        except OSError:
            raise Refusal(503, "The spool folder could not be read.") from None
        if waiting >= MAX_INBOX_JOBS:
            raise Refusal(
                503,
                f"{MAX_INBOX_JOBS} jobs already wait for the station to take them: wait until "
                "it has.",
            )

    def _send(
        self,
        job_id: str,
        attempt: int,
        label: str,
        material: str,
        artwork: bytes,
        *,
        kind: str = "order",
        passes: tuple[dict[str, object], ...] | None = None,
        test_spec: str | None = None,
        preview: dict[str, object] | None = None,
    ) -> None:
        job = SpoolJob(
            job_id=job_id,
            attempt=attempt,
            kind=kind,
            label=label,
            order_ref="web",
            material=material,
            artwork_sha256=hashlib.sha256(artwork).hexdigest(),
            artwork_svg=artwork,
            passes=passes,
            test_spec=test_spec,
            preview=preview,
        )
        try:
            written = self._spool.write_job(job)
        except (OSError, ValueError) as error:
            _LOG.error("Could not write job %s to the spool: %s", job_id, error)
            raise Refusal(
                503, "The spool folder could not be written, so the job was not sent."
            ) from None
        if not written:
            raise Refusal(409, "The station already has a file for this job.")


def new_job_id(now: float) -> str:
    """``web-`` and the time, then 6 random hex digits: never one the backend makes."""
    stamp = datetime.fromtimestamp(now, UTC).strftime("%Y%m%d-%H%M%S")
    return f"web-{stamp}-{secrets.token_hex(3)}"


_PLACEMENT_KEYS = ("cx_mm", "cy_mm", "width_mm", "height_mm", "rotation_deg")


def _placement_params(body: Mapping[str, object]) -> dict[str, object]:
    params: dict[str, object] = {}
    for key in _PLACEMENT_KEYS:
        value = body.get(key)
        if type(value) not in (int, float) or not math.isfinite(value):  # type: ignore[arg-type]
            raise Refusal(400, f"The placement's {key} is not a number.")
        params[key] = float(value)  # type: ignore[arg-type]
    for key in ("width_mm", "height_mm"):
        if not 0.0 < params[key] <= 1000.0:  # type: ignore[operator]
            raise Refusal(
                400, "The artwork's width and height must be more than 0 and at most 1000 mm."
            )
    colours = body.get("colours")
    if (
        not isinstance(colours, list)
        or len(colours) > 64
        or not all(isinstance(c, str) and _COLOUR.fullmatch(c) for c in colours)
    ):
        raise Refusal(400, "The colours to engrave must be a list of #rrggbb.")
    params["colours"] = list(colours)
    material = body.get("material")
    if material is not None and (
        not isinstance(material, str) or not _MATERIAL.fullmatch(material)
    ):
        raise Refusal(400, "The material is not one the station could have.")
    params["material"] = material
    return params


def _design_name(value: object) -> str:
    text = value.strip() if isinstance(value, str) else ""
    if not 1 <= len(text) <= 80 or not text.isprintable():
        raise Refusal(400, "A design's name is 1 to 80 printable characters.")
    return text


def _design_text(value: object) -> str:
    """The editor's design as compact JSON: an object with an ``objects`` list, at most
    ``MAX_DESIGN_BYTES``. Never a number JSON cannot hold (NaN) or text UTF-8 cannot."""
    if not isinstance(value, dict) or not isinstance(value.get("objects"), list):
        raise Refusal(400, "A design is an object with a list of objects.")
    try:
        text = json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
        size = len(text.encode("utf-8"))
    except (ValueError, TypeError, RecursionError):
        raise Refusal(400, "A design is an object with a list of objects.") from None
    if size > MAX_DESIGN_BYTES:
        raise Refusal(400, f"A design may be at most {MAX_DESIGN_BYTES:,} bytes.")
    return text


def _label(value: object, upload_name: str) -> str:
    if value is None or value == "":
        stem = upload_name.rsplit(".", 1)[0] if "." in upload_name else upload_name
        text = "".join(c if c.isascii() and c.isprintable() else "_" for c in stem)[:80].strip()
        return text or "artwork"
    if not isinstance(value, str) or not 1 <= len(value) <= 80:
        raise Refusal(400, "A label is 1 to 80 characters.")
    if not (value.isascii() and value.isprintable()):
        raise Refusal(400, "A label may use only plain letters, digits and signs, without accents.")
    return value


def _pass_info_json(p: PassInfo) -> dict[str, object]:
    item: dict[str, object] = {
        "name": p.name,
        "kind": p.kind,
        "power_pct": p.power_pct,
        "speed_mm_s": p.speed_mm_s,
        "frequency_khz": p.frequency_khz,
    }
    if p.kind == "hatch":
        item["line_spacing_mm"] = p.line_spacing_mm
        item["angle_deg"] = p.angle_deg
        item["bidirectional"] = p.bidirectional
    return item


def _builtin_material_json(m: MaterialInfo, override: Preset | None = None) -> dict[str, object]:
    default_passes = [_pass_info_json(p) for p in m.passes]
    if override is not None:
        return {
            "id": None,
            "name": m.name,
            "display_name": override.display_name,
            "surface": override.surface,
            "note": override.note,
            "calibrated": override.calibrated,
            "builtin": True,
            "edited": True,
            "passes": list(override.passes),
            "default_passes": default_passes,
            "updated_at": override.updated_at,
        }
    return {
        "id": None,
        "name": m.name,
        "display_name": m.display_name,
        "surface": m.name if m.name in _SURFACES else "aluminium",
        "note": m.calibration_note,
        "calibrated": m.calibrated,
        "builtin": True,
        "edited": False,
        "passes": default_passes,
    }


def _preset_json(p: Preset) -> dict[str, object]:
    return {
        "id": p.id,
        "name": p.name,
        "display_name": p.display_name,
        "surface": p.surface,
        "note": p.note,
        "calibrated": p.calibrated,
        "builtin": False,
        "edited": False,
        "passes": list(p.passes),
        "updated_at": p.updated_at,
    }


def _preset_calibrated(value: object, *, default: bool) -> bool:
    if value is None:
        return default
    if not isinstance(value, bool):
        raise Refusal(400, "The verified flag must be true or false.")
    return value


def _preset_display_name(value: object) -> str:
    text = value.strip() if isinstance(value, str) else ""
    if not 1 <= len(text) <= 60 or not text.isprintable():
        raise Refusal(400, "A preset name must be 1 to 60 printable characters.")
    return text


def _preset_slug(value: object) -> str:
    if not isinstance(value, str):
        raise Refusal(400, "A preset slug must be text.")
    slug = re.sub(r"[^a-z0-9]+", "-", value.lower()).strip("-")[:40]
    if not slug or not _MATERIAL.fullmatch(slug):
        raise Refusal(400, "A preset name needs at least one letter or digit.")
    return slug


def _preset_surface(value: object) -> str:
    if value is None or value == "":
        return "aluminium"
    if not isinstance(value, str) or value not in _SURFACES:
        raise Refusal(400, "Choose one of the known surface finishes.")
    return value


def _preset_note(value: object) -> str:
    if value is None:
        return ""
    if not isinstance(value, str) or len(value) > 200 or not value.isprintable():
        raise Refusal(400, "A preset note may be at most 200 printable characters.")
    return value.strip()


def _checked_passes(raw: object, settings: StationSettings) -> tuple[dict[str, object], ...]:
    try:
        passes = check_passes(raw)
    except ValueError as error:
        raise Refusal(400, str(error)) from None
    limits = settings.plan_limits
    min_p = float(limits.get("min_power_pct", 1.0))
    max_p = float(limits.get("max_power_pct", 100.0))
    min_f = float(limits.get("min_frequency_khz", 1.0))
    max_f = float(limits.get("max_frequency_khz", 4000.0))
    min_s = float(limits.get("min_speed_mm_s", 10.0))
    max_s = float(limits.get("max_speed_mm_s", 20000.0))
    rated_w = float(limits.get("rated_power_w", 20.0))
    max_le = float(limits.get("max_line_energy_j_mm", 2.0))
    max_dose = float(limits.get("max_dose_j_mm2", 25.0))
    total_dose = 0.0
    for item in passes:
        name = str(item["name"])
        power = float(item["power_pct"])  # type: ignore[arg-type]
        speed = float(item["speed_mm_s"])  # type: ignore[arg-type]
        freq = float(item["frequency_khz"])  # type: ignore[arg-type]
        if not min_p <= power <= max_p:
            raise Refusal(400, f"Pass {name!r} power must be between {min_p:g} and {max_p:g} %.")
        if not min_s <= speed <= max_s:
            raise Refusal(400, f"Pass {name!r} speed must be between {min_s:g} and {max_s:g} mm/s.")
        if not min_f <= freq <= max_f:
            raise Refusal(
                400, f"Pass {name!r} frequency must be between {min_f:g} and {max_f:g} kHz."
            )
        le = (rated_w * power / 100.0) / speed
        if le > max_le:
            raise Refusal(
                400,
                f"Pass {name!r} puts {le:.3f} J/mm on the line, above the station limit of "
                f"{max_le:g} J/mm.",
            )
        if item["kind"] == "hatch":
            spacing = float(item["line_spacing_mm"])  # type: ignore[arg-type]
            dose = le / spacing
            if dose > max_dose:
                raise Refusal(
                    400,
                    f"Pass {name!r} puts {dose:.2f} J/mm2 into the part, above the station limit "
                    f"of {max_dose:g} J/mm2.",
                )
            total_dose += max(dose, le * (max_dose / max_le) if max_le > 0 else dose)
        else:
            total_dose += le * (max_dose / max_le) if max_le > 0 else 0.0
    if len(passes) >= 2 and total_dose > max_dose:
        raise Refusal(
            400,
            f"Together these {len(passes)} passes put {total_dose:.2f} J/mm2 into the part, "
            f"above the station limit of {max_dose:g} J/mm2.",
        )
    return passes


def _job_json(
    job: WebJob,
    settings: StationSettings,
    newest_attempt: int,
    presets_by_name: Mapping[str, Preset] | None = None,
) -> dict[str, object]:
    material = settings.material(job.material)
    preset = None if presets_by_name is None else presets_by_name.get(job.material)
    material_name = (
        preset.display_name
        if preset is not None
        else material.display_name
        if material is not None
        else job.material
    )
    material_surface = (
        preset.surface
        if preset is not None and preset.surface
        else (job.material if job.material in _SURFACES else None)
    )
    return {
        "job_id": job.job_id,
        "attempt": job.attempt,
        "label": job.label,
        "material": job.material,
        "material_name": material_name,
        "material_surface": material_surface,
        "created_at": job.created_at,
        "estimate_s": job.estimate_s,
        "upload_name": job.upload_name,
        "stage": job.stage,
        "detail": job.detail,
        "cancel_asked": job.cancel_asked,
        "finished": job.finished,
        "can_cancel": job.stage in _WAITING_TO_CANCEL,
        "can_again": job.finished and job.attempt == newest_attempt,
        "has_design": job.has_design,
        "passes": job.placement.get("passes"),
        "preview": job.placement.get("preview"),
        "is_testgrid": bool(job.placement.get("test_spec")),
        "grid_summary": job.placement.get("grid_summary"),
        "artwork": f"/api/v1/artwork/{job.artwork_sha256}.svg",
        "events": [{"type": t, "at": at, "detail": d} for t, at, d in job.events],
    }


def _iso(now: float) -> str:
    return datetime.fromtimestamp(now, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _file_name(header: str | None) -> str:
    name = unquote(header or "", errors="replace")
    name = name.replace("\\", "/").rsplit("/", 1)[-1]
    name = "".join(c for c in name if c.isprintable())[:100].strip()
    return name or "artwork.svg"


def _read_netsetup_status(path: Path) -> dict[str, object] | None:
    """Read ``/run/laser-netsetup/status.json`` leniently; None when absent or invalid."""
    try:
        with open(path, "rb") as handle:
            raw = handle.read(MAX_NETSETUP_STATUS_BYTES + 1)
    except OSError:
        return None
    if not raw or len(raw) > MAX_NETSETUP_STATUS_BYTES:
        return None
    try:
        loaded = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None
    if not isinstance(loaded, dict):
        return None
    mode = loaded.get("mode")
    if mode not in ("hotspot", "connected"):
        return None
    ssid = loaded.get("ssid")
    ip4 = loaded.get("ip4")
    hostname = loaded.get("hostname")
    lan_url = loaded.get("lan_url")
    connection = loaded.get("connection")
    return {
        "mode": mode,
        "ssid": ssid if isinstance(ssid, str) else "",
        "ip4": ip4 if isinstance(ip4, str) and ip4 else None,
        "hostname": hostname if isinstance(hostname, str) else "",
        "lan_url": lan_url if isinstance(lan_url, str) else "",
        "connection": connection if connection in ("wifi", "ethernet") else None,
    }


# ---------------------------------------------------------------------------------- HTTP

_COMPILED = [
    (
        method,
        pattern,
        re.compile(
            "".join(
                _PATTERN_PARTS.get(part, re.escape(part))
                for part in re.split(r"(\{[a-z0-9]+\})", pattern)
            )
        ),
    )
    for method, pattern in ROUTES
]


class Handler(BaseHTTPRequestHandler):
    server: WebServer
    server_version = "laser-web"
    sys_version = ""
    protocol_version = "HTTP/1.0"
    timeout = REQUEST_TIMEOUT_S

    def do_GET(self) -> None:
        self._handle("GET")

    def do_POST(self) -> None:
        self._handle("POST")

    def do_HEAD(self) -> None:
        self._handle("HEAD")

    def log_message(self, format: str, *args: object) -> None:
        _LOG.debug("%s %s", self.address_string(), format % args)

    # ----------------------------------------------------------------------------- flow

    def _handle(self, method: str) -> None:
        app = self.server.app
        try:
            if not host_allowed(self.headers.get("Host"), app.config.allowed_hosts):
                raise Refusal(421, "This page does not answer to that name.")
            path = urlsplit(self.path).path
            want_method = "GET" if method == "HEAD" else method
            found = None
            for route_method, pattern, regex in _COMPILED:
                match = regex.fullmatch(path)
                if match is not None and route_method == want_method:
                    found = (pattern, match.groups())
                    break
            if found is None:
                raise Refusal(404, "There is nothing here.")
            pattern, groups = found
            if method == "POST" and (
                self.headers.get("X-Laserweb") != "1"
                or not origin_ok(self.headers.get("Origin"), self.headers.get("Host"))
            ):
                raise Refusal(403, "This request did not come from the page itself.")
            if pattern not in _PUBLIC:
                mode = app.auth_mode()
                if mode == "unconfigured":
                    raise Refusal(503, NO_PASSWORD)
                if mode == "password" and not app.session_ok(self._token()):
                    raise Refusal(401, "Log in first.")
            self._route(pattern, groups)
        except Refusal as refusal:
            self._drain()
            self._send_json(refusal.status, {"error": refusal.sentence})
        except Exception:
            _LOG.exception("A request to the page failed.")
            with contextlib.suppress(Exception):
                self._drain()
            self._send_json(500, {"error": "The page hit an error it did not expect."})

    def _route(self, pattern: str, groups: tuple[str, ...]) -> None:
        app = self.server.app
        if pattern == "/":
            self._send_static(STATIC, STATIC_NAME, "index.html")
        elif pattern == "/static/{name}":
            self._send_static(STATIC, STATIC_NAME, groups[0])
        elif pattern == "/static/fonts/{font}":
            self._send_static(FONTS, FONT_NAME, groups[0])
        elif pattern == "/api/v1/health":
            self._send_json(200, {"ok": True, "version": __version__})
        elif pattern == "/api/v1/session":
            self._send_json(200, app.session(self._token()))
        elif pattern == "/api/v1/login":
            token = app.login(self._json_body())
            cookie = (
                f"{COOKIE}={token}; HttpOnly; SameSite=Strict; Path=/; "
                f"Max-Age={SESSION_COOKIE_MAX_AGE_S}"
            )
            self._send_json(200, {"ok": True}, {"Set-Cookie": cookie})
        elif pattern == "/api/v1/logout":
            self._json_body()
            app.logout(self._token())
            cookie = f"{COOKIE}=; HttpOnly; SameSite=Strict; Path=/; Max-Age=0"
            self._send_json(200, {"ok": True}, {"Set-Cookie": cookie})
        elif pattern == "/api/v1/password":
            payload, token, expire = app.set_access(self._token(), self._json_body())
            headers: dict[str, str] | None = None
            if token is not None:
                headers = {
                    "Set-Cookie": (
                        f"{COOKIE}={token}; HttpOnly; SameSite=Strict; Path=/; "
                        f"Max-Age={SESSION_COOKIE_MAX_AGE_S}"
                    )
                }
            elif expire:
                headers = {"Set-Cookie": f"{COOKIE}=; HttpOnly; SameSite=Strict; Path=/; Max-Age=0"}
            self._send_json(200, payload, headers)
        elif pattern == "/api/v1/status":
            self._send_json(200, app.status())
        elif pattern == "/api/v1/setup":
            self._send_json(200, app.setup())
        elif pattern == "/api/v1/preview-settings" and self.command != "POST":
            self._send_json(200, app.preview_settings())
        elif pattern == "/api/v1/preview-settings":
            self._send_json(200, app.save_preview_settings(self._json_body()))
        elif pattern == "/api/v1/lenses" and self.command != "POST":
            self._send_json(200, app.lenses())
        elif pattern == "/api/v1/lenses/select":
            self._send_json(200, app.select_lens(self._json_body()))
        elif pattern == "/api/v1/lenses":
            self._send_json(200, app.create_lens(self._json_body()))
        elif pattern == "/api/v1/lenses/{lens}/reset":
            self._send_json(200, app.reset_lens(groups[0], self._json_body()))
        elif pattern == "/api/v1/lenses/{lens}/delete":
            self._json_body()
            self._send_json(200, app.delete_lens(groups[0]))
        elif pattern == "/api/v1/lenses/{lens}/cor":
            name = _file_name(self.headers.get("X-Filename"))
            body = self._body(MAX_COR_UPLOAD_BYTES)
            self._send_json(200, app.upload_lens_cor(groups[0], name, body))
        elif pattern == "/api/v1/lenses/{lens}":
            self._send_json(200, app.update_lens(groups[0], self._json_body()))
        elif pattern == "/api/v1/presets" and self.command != "POST":
            self._send_json(200, app.presets())
        elif pattern == "/api/v1/presets":
            self._send_json(200, app.save_preset(self._json_body()))
        elif pattern == "/api/v1/presets/builtin/{material}":
            self._send_json(200, app.save_builtin_override(groups[0], self._json_body()))
        elif pattern == "/api/v1/presets/builtin/{material}/reset":
            self._json_body()
            self._send_json(200, app.reset_builtin_override(groups[0]))
        elif pattern == "/api/v1/presets/{preset}":
            self._send_json(200, app.update_preset(groups[0], self._json_body()))
        elif pattern == "/api/v1/presets/{preset}/delete":
            self._json_body()
            self._send_json(200, app.delete_preset(groups[0]))
        elif pattern == "/api/v1/testgrid/check":
            self._send_json(200, app.check_testgrid(self._json_body()))
        elif pattern == "/api/v1/testgrid/queue":
            self._send_json(200, app.queue_testgrid(self._json_body()))
        elif pattern == "/api/v1/uploads":
            name = _file_name(self.headers.get("X-Filename"))
            self._send_json(200, app.upload(name, self._body(MAX_UPLOAD_BYTES)))
        elif pattern == "/api/v1/uploads/{upload}/original.svg":
            self._send_svg(app.original(groups[0]), cache=True)  # never changes under its id
        elif pattern == "/api/v1/uploads/{upload}/check":
            self._send_json(200, app.check(groups[0], self._json_body()))
        elif pattern == "/api/v1/designs/check":
            self._send_json(200, app.check_design(self._json_body(MAX_UPLOAD_BYTES)))
        elif pattern == "/api/v1/designs" and self.command != "POST":
            self._send_json(200, app.designs())
        elif pattern == "/api/v1/designs":
            self._send_json(200, app.save_design(self._json_body(MAX_DESIGN_BODY)))
        elif pattern == "/api/v1/designs/{design}" and self.command != "POST":
            self._send_json(200, app.design(groups[0]))
        elif pattern == "/api/v1/designs/{design}":
            self._send_json(200, app.change_design(groups[0], self._json_body(MAX_DESIGN_BODY)))
        elif pattern == "/api/v1/designs/{design}/delete":
            self._json_body()
            self._send_json(200, app.delete_design(groups[0]))
        elif pattern == "/api/v1/jobs/{job}/{attempt}/design":
            self._send_json(200, app.job_design(groups[0], int(groups[1])))
        elif pattern == "/api/v1/jobs":
            self._send_json(200, app.queue(self._json_body()))
        elif pattern == "/api/v1/jobs/{job}/{attempt}/cancel":
            self._json_body()
            self._send_json(200, app.cancel(groups[0], int(groups[1])))
        elif pattern == "/api/v1/jobs/{job}/again":
            self._json_body()
            self._send_json(200, app.again(groups[0]))
        elif pattern == "/api/v1/artwork/{sha256}.svg":
            self._send_svg(app.artwork(groups[0]), cache=True)
        else:  # pragma: no cover - every route is above
            raise Refusal(404, "There is nothing here.")

    # ---------------------------------------------------------------------------- input

    def _drain(self) -> None:
        """Read what is left of a refused request's body, for at most a moment: Windows resets
        a connection closed with unread data, and the browser would lose the answer."""
        if self.command != "POST" or getattr(self, "_body_read", False):
            return
        text = self.headers.get("Content-Length") or ""
        if not (text.isascii() and text.isdigit()):
            return
        left = min(int(text), MAX_DRAIN_BYTES)
        self.connection.settimeout(DRAIN_WAIT_S)
        try:
            while left > 0:
                chunk = self.rfile.read1(min(65_536, left))
                if not chunk:
                    break
                left -= len(chunk)
        except OSError:
            pass
        finally:
            self.connection.settimeout(REQUEST_TIMEOUT_S)

    def _token(self) -> str | None:
        raw = self.headers.get("Cookie")
        if not raw:
            return None
        jar: SimpleCookie = SimpleCookie()
        try:
            jar.load(raw)
        except CookieError:
            return None
        morsel = jar.get(COOKIE)
        return morsel.value if morsel is not None else None

    def _body(self, limit: int) -> bytes:
        text = self.headers.get("Content-Length")
        if text is None or not text.isdigit() or not text.isascii():
            raise Refusal(411, "The request does not say how long it is.")
        length = int(text)
        if length > limit:
            self.close_connection = True
            raise Refusal(413, f"The request is larger than {limit:,} bytes.")
        data = self.rfile.read(length)
        self._body_read = True
        if len(data) != length:
            raise Refusal(400, "The request ended early.")
        return data

    def _json_body(self, limit: int = MAX_JSON_BYTES) -> dict[str, object]:
        data = self._body(limit)
        try:
            body = json.loads(data.decode("utf-8")) if data else {}
        except (UnicodeDecodeError, ValueError):
            raise Refusal(400, "The request is not JSON.") from None
        except RecursionError:
            raise Refusal(400, "The request is nested too deeply.") from None
        if not isinstance(body, dict):
            raise Refusal(400, "The request is not a JSON object.")
        return body

    # --------------------------------------------------------------------------- output

    def _send(
        self, status: int, body: bytes, content_type: str, headers: Mapping[str, str]
    ) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        for name, value in _SAFETY_HEADERS:
            self.send_header(name, value)
        for name, value in headers.items():
            self.send_header(name, value)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _send_json(
        self, status: int, payload: object, headers: Mapping[str, str] | None = None
    ) -> None:
        body = json.dumps(payload, ensure_ascii=True, allow_nan=False).encode("ascii")
        extra = {"Cache-Control": "no-store", **(headers or {})}
        self._send(status, body, "application/json; charset=utf-8", extra)

    def _send_static(self, folder: Path, shape: re.Pattern[str], name: str) -> None:
        match = shape.fullmatch(name)
        if match is None:
            raise Refusal(404, "There is nothing here.")
        body, etag = self.server.static_asset(folder, name)
        content_type = STATIC_TYPES[match.group(1)]
        headers = {
            "Content-Security-Policy": PAGE_POLICY,
            "Cache-Control": "no-cache",
            "ETag": etag,
        }
        none_match = self.headers.get("If-None-Match") or ""
        if etag in [item.strip() for item in none_match.split(",")]:
            self.send_response(304)
            for key, value in _SAFETY_HEADERS:
                self.send_header(key, value)
            for key, value in headers.items():
                self.send_header(key, value)
            self.end_headers()
            return
        self._send(200, body, content_type, headers)

    def _send_svg(self, body: bytes, *, cache: bool) -> None:
        headers = {
            "Content-Security-Policy": ARTWORK_POLICY,
            "Cache-Control": "private, max-age=3600" if cache else "no-store",
        }
        self._send(200, body, "image/svg+xml", headers)


class WebServer(ThreadingHTTPServer):
    """The page's server: see the module docstring."""

    daemon_threads = True

    def __init__(self, app: WebApp, config: WebConfig) -> None:
        address = ipaddress.ip_address(config.listen)
        self.address_family = socket.AF_INET6 if address.version == 6 else socket.AF_INET
        self._both_kinds = address == ipaddress.IPv6Address("::")
        self._slots = threading.BoundedSemaphore(MAX_REQUESTS)
        self._static_lock = threading.Lock()
        self._static_cache: dict[tuple[Path, int, int, int], tuple[bytes, str]] = {}
        self.app = app
        super().__init__((config.listen, config.port), Handler)

    def static_asset(self, folder: Path, name: str) -> tuple[bytes, str]:
        try:
            with os.scandir(folder) as entries:
                entry = next((e for e in entries if e.name == name and e.is_file()), None)
                if entry is None:
                    raise Refusal(404, "There is nothing here.")
                info = entry.stat()
            path = folder / name
            key = (path, info.st_ino, info.st_mtime_ns, info.st_size)
            with self._static_lock:
                cached = self._static_cache.get(key)
            if cached is not None:
                return cached
            body = path.read_bytes()
        except OSError:
            raise Refusal(404, "There is nothing here.") from None
        etag = f'"{hashlib.sha256(body).hexdigest()[:16]}"'
        with self._static_lock:
            if len(self._static_cache) >= 64:
                self._static_cache.pop(next(iter(self._static_cache)))
            self._static_cache[key] = (body, etag)
        return body, etag

    def server_bind(self) -> None:
        if self._both_kinds:
            self.socket.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
        socketserver.TCPServer.server_bind(self)  # not HTTPServer's: it looks the name up
        host, port = self.server_address[:2]
        self.server_name, self.server_port = str(host), int(port)

    def process_request(self, request: socket.socket, client_address: object) -> None:  # type: ignore[override]
        if not self._slots.acquire(blocking=False):
            with contextlib.suppress(OSError):
                request.sendall(b"HTTP/1.0 503 Service Unavailable\r\nContent-Length: 0\r\n\r\n")
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self._slots.release()
            raise

    def process_request_thread(self, request: socket.socket, client_address: object) -> None:  # type: ignore[override]
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._slots.release()


def make_server(app: WebApp, config: WebConfig) -> WebServer:
    """The page's server, bound and listening; ``serve_forever`` runs it."""
    return WebServer(app, config)
