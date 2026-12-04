"""Tests for web-editable F-theta lens & galvo field profiles, .cor uploads, and station sync."""

from __future__ import annotations

import hashlib
import queue
import struct
from pathlib import Path

from test_web_server import EXAMPLE, Page

from laserstation.config import load_station_config
from laserstation.interlock import GateState
from laserstation.jobs.store import JobStore
from laserstation.laserloop import LinkMode, LoopSnapshot
from laserstation.model import FieldCalibration
from laserstation.spool import Spool, inspect_cor_bytes
from laserstation.station import Station
from laserstation.web.runner import ChildRunner
from laserstation.web.stationfile import read_station_settings


def _fake_cor_bytes(units_per_mm: float = 291.26666666666665) -> bytes:
    """Build a valid 33,840-byte JCZ_COR_2_1 binary table."""
    header = bytearray(0x24)
    header[0:11] = b"JCZ_COR_2_1"
    struct.pack_into("<d", header, 0x1C, units_per_mm)
    table = struct.pack("<ii", 0, 0) * 4225
    trailer = struct.pack("<i", 7)
    data = bytes(header) + table + trailer
    assert len(data) == 33_840
    return data


def test_lenses_lists_builtin_110_and_200(tmp_path: Path) -> None:
    page = Page(tmp_path, require_password=False)
    try:
        status, body = page.json("GET", "/api/v1/lenses")
        assert status == 200
        names = [item["name"] for item in body["lenses"]]
        assert names[:2] == ["110mm", "200mm"]
        assert body["active_id"] == "110mm"
        assert body["active"]["face_width_mm"] == 90.0
    finally:
        page.close()


def test_select_lens_requires_3_step_confirmation_and_width(tmp_path: Path) -> None:
    page = Page(tmp_path, require_password=False)
    try:
        # Missing confirmation -> refused
        status, err = page.json("POST", "/api/v1/lenses/select", {"lens": "200mm"})
        assert status == 400
        assert "3" in err["error"]

        # Wrong typed width -> refused
        status, err = page.json(
            "POST",
            "/api/v1/lenses/select",
            {"lens": "200mm", "confirmed_steps": 3, "typed_width": 110},
        )
        assert status == 400
        assert "200" in err["error"]

        # Complete 3-step confirmation -> switches active lens & updates /api/v1/status face!
        status, body = page.json(
            "POST",
            "/api/v1/lenses/select",
            {"lens": "200mm", "confirmed_steps": 3, "typed_width": 200},
        )
        assert status == 200
        assert body["active_id"] == "200mm"
        assert body["active"]["face_width_mm"] == 200.0
        assert body["active"]["field_size_mm"] == 225.0

        status, st = page.json("GET", "/api/v1/status")
        assert status == 200
        assert st["face"]["width_mm"] == 200.0
        assert st["face"]["height_mm"] == 200.0
        assert st["active_lens"]["id"] == "200mm"
        assert st["active_lens"]["is_default"] is False

        # Spool carries lens.json for laser-station
        spool_lens = page.spool.read_lens_settings()
        assert spool_lens is not None
        assert spool_lens["lens_id"] == "200mm"
        assert spool_lens["field_size_mm"] == 225.0
    finally:
        page.close()


def test_cor_upload_and_hardware_requirement(tmp_path: Path) -> None:
    cor_bytes = _fake_cor_bytes(291.26666666666665)
    info = inspect_cor_bytes(cor_bytes)
    assert info["layout"] == "int"
    assert abs(float(info["implied_field_mm"]) - 225.0) < 0.05

    # Build a hardware-mode station.toml (allow_no_correction = false)
    hw_toml = tmp_path / "hw_station.toml"
    text = EXAMPLE.read_text(encoding="utf-8").replace('mode = "simulated"', 'mode = "hardware"')
    hw_toml.write_text(text, encoding="utf-8")
    hw_settings = read_station_settings(hw_toml)

    page = Page(tmp_path, require_password=False)
    try:
        page.app._raw_settings = lambda: hw_settings

        # Without .cor in hardware mode, selecting 200mm is refused with 409
        status, err = page.json(
            "POST",
            "/api/v1/lenses/select",
            {"lens": "200mm", "confirmed_steps": 3, "typed_width": 200},
        )
        assert status == 409
        assert ".cor" in err["error"]

        # Corrupt .cor is refused with 400
        status, err = page.json(
            "POST",
            "/api/v1/lenses/200mm/cor",
            raw=b"not a real cor file",
            headers={"X-Filename": "bad.cor"},
        )
        assert status == 400

        # Valid .cor upload succeeds and stores blob in spool/state/
        status, uploaded = page.json(
            "POST",
            "/api/v1/lenses/200mm/cor",
            raw=cor_bytes,
            headers={"X-Filename": "jcz200.cor"},
        )
        assert status == 200
        expected_sha = hashlib.sha256(cor_bytes).hexdigest()
        assert uploaded["cor"]["sha256"] == expected_sha
        assert page.spool.has_cor_blob(expected_sha)

        # Now selecting 200mm succeeds in hardware mode!
        status, selected = page.json(
            "POST",
            "/api/v1/lenses/select",
            {"lens": "200mm", "confirmed_steps": 3, "typed_width": 200},
        )
        assert status == 200
        assert selected["active_id"] == "200mm"
        assert selected["active"]["cor_source"] == "spool"
        assert selected["active"]["cor_label"] == "jcz200.cor"
    finally:
        page.close()


def test_custom_lens_crud_and_large_design_conversion(tmp_path: Path) -> None:
    page = Page(tmp_path, require_password=False)
    try:
        # Create custom 150mm lens
        status, body = page.json(
            "POST",
            "/api/v1/lenses",
            {
                "display_name": "150 x 150 mm Lens",
                "focal_distance_mm": 254,
                "field_size_mm": 170,
                "face_width_mm": 150,
                "face_height_mm": 150,
                "engrave_window_mm": [2, 2, 148, 148],
                "window_mm": [-75, -75, 75, 75],
                "red_offset_mm": [1.0, -1.0],
                "note": "Custom mid-range lens",
            },
        )
        assert status == 200
        slug = "150-x-150-mm-lens"
        assert any(item["name"] == slug for item in body["lenses"])

        # Switch to 200mm and verify a 50.8 x 138.2 mm SVG converts cleanly via real ChildRunner
        status, _ = page.json(
            "POST",
            "/api/v1/lenses/select",
            {"lens": "200mm", "confirmed_steps": 3, "typed_width": 200},
        )
        assert status == 200
        runner = ChildRunner()
        tall_svg = (
            b'<svg xmlns="http://www.w3.org/2000/svg" width="200mm" height="200mm" '
            b'viewBox="0 0 200 200"><rect x="74.6" y="30.9" width="50.8" height="138.2" '
            b'fill="#000000"/></svg>'
        )
        result, profile = runner.convert(
            tall_svg,
            {
                "cx_mm": 100.0,
                "cy_mm": 100.0,
                "width_mm": 200.0,
                "height_mm": 200.0,
                "rotation_deg": 0.0,
                "colours": ["#000000"],
                "material": "black",
            },
            page.app._settings(),
        )
        assert result["refusal"] is None
        assert profile is not None

        # Delete custom lens
        status, after_del = page.json("POST", f"/api/v1/lenses/{slug}/delete", {})
        assert status == 200
        assert not any(item["name"] == slug for item in after_del["lenses"])
    finally:
        page.close()


def test_station_syncs_live_lens_override_and_resets_link(tmp_path: Path) -> None:
    spool_dir = tmp_path / "spool"
    spool = Spool(spool_dir)
    spool.ensure_layout()
    cor_bytes = _fake_cor_bytes(291.26666666666665)
    cor_info = spool.write_cor_blob(cor_bytes)

    cfg_text = (
        EXAMPLE.read_text(encoding="utf-8")
        .replace(
            'state_dir = "/var/lib/laser-station"',
            f'state_dir = "{(tmp_path / "state").as_posix()}"',
        )
        .replace('spool_dir = "/var/spool/laser-station"', f'spool_dir = "{spool_dir.as_posix()}"')
        .replace('run_dir = "/run/laser-station"', f'run_dir = "{(tmp_path / "run").as_posix()}"')
        .replace(
            'png_path = "/run/laser-station/screen.png"',
            f'png_path = "{(tmp_path / "run/screen.png").as_posix()}"',
        )
    )
    (tmp_path / "state").mkdir()
    (tmp_path / "run").mkdir()
    cfg_path = tmp_path / "station.toml"
    cfg_path.write_text(cfg_text, encoding="utf-8")
    config = load_station_config(cfg_path)

    class FakeLoop:
        def __init__(self) -> None:
            self.snapshot = LoopSnapshot(
                heartbeat=1.0,
                gate_state=GateState.OFFLINE,
                fault_kind=None,
                job_digest=None,
                deadline=None,
                seconds_left=None,
                link_mode=LinkMode.CLOSED,
                progress=None,
                warmup_left_s=None,
                stopped=False,
            )
            self.resets: list[str] = []

        def offer(self, armed: object, origin: str) -> None:
            pass

        def withdraw(self, reason: str) -> None:
            pass

        def journal_result(self, digest: str, ok: bool, request: int) -> None:
            pass

        def reset_link(self, reason: str) -> None:
            self.resets.append(reason)

    seen_fields: list[FieldCalibration] = []
    store = JobStore(tmp_path / "state" / "station.db")
    try:
        loop = FakeLoop()
        station = Station(
            config,
            store=store,
            spool=spool,
            loop=loop,
            prepare=lambda *a, **kw: None,  # type: ignore[arg-type,return-value]
            indicator=None,
            display=None,
            inbox=queue.Queue(),
            set_laser_field=seen_fields.append,
        )
        assert station._config.jig.face_width_mm == 90.0

        # Write 200mm lens override to spool/state/lens.json
        spool.write_lens_settings(
            {
                "lens_id": "200mm",
                "display_name": "200 x 200 mm (Large Format)",
                "focal_distance_mm": 334.0,
                "field_size_mm": 225.0,
                "scale_x": 1.0,
                "scale_y": 1.0,
                "swap_xy": True,
                "flip_x": False,
                "flip_y": False,
                "window_mm": [-100.0, -100.0, 100.0, 100.0],
                "red_offset_mm": [-3.5, 3.0],
                "red_scale": [1.0, 1.0],
                "cor_source": "spool",
                "cor_sha256": cor_info["sha256"],
                "cor_label": "jcz200.cor",
                "face_width_mm": 200.0,
                "face_height_mm": 200.0,
                "centre_mm": [0.0, 0.0],
                "rotation_deg": 0.0,
                "engrave_window_mm": [2.0, 2.0, 198.0, 198.0],
            }
        )
        station._sync_lens_settings()
        assert station._config.jig.face_width_mm == 200.0
        assert station._config.field.field_size_mm == 225.0
        assert station._config.field.cor_sha256 == cor_info["sha256"]
        assert len(seen_fields) == 1
        assert seen_fields[0].field_size_mm == 225.0
        assert len(loop.resets) == 1
    finally:
        store.close()
