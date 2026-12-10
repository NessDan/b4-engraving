"""The web page's service as systemd and the owner run it: ``python -m laserstation.webd``."""

from __future__ import annotations

import http.client
import json
import os
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest

import laserstation
from laserstation.spool import Spool
from laserstation.web.auth import verify_password
from laserstation.web.stationfile import SettingsFile
from laserstation.web.store import WebStore

SRC = Path(laserstation.__file__).resolve().parents[1]
EXAMPLE = SRC.parent / "config" / "station.example.toml"
WINDOWS = os.name == "nt"


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def write_config(tmp: Path, **extra: str) -> Path:
    spool = tmp / "spool"
    Spool(spool).ensure_layout()
    lines = {
        "listen": '"127.0.0.1"',
        "port": str(free_port()),
        "require_password": "false",
        "spool_dir": json.dumps(str(spool)),
        "run_status": json.dumps(str(tmp / "run" / "status.json")),
        "station_config": json.dumps(str(EXAMPLE)),
        "state_dir": json.dumps(str(tmp / "state")),
    }
    lines.update(extra)
    path = tmp / "web.toml"
    path.write_text("".join(f"{k} = {v}\n" for k, v in lines.items()), encoding="utf-8")
    return path


def webd(*args: str, stdin: str = "") -> subprocess.CompletedProcess[str]:
    env = dict(os.environ, PYTHONPATH=str(SRC))
    return subprocess.run(
        [sys.executable, "-m", "laserstation.webd", *args],
        input=stdin,
        capture_output=True,
        text=True,
        env=env,
        timeout=60,
        check=False,
    )


def test_set_password_from_standard_input_keeps_a_hash_that_verifies(tmp_path: Path) -> None:
    config = write_config(tmp_path)
    done = webd("--config", str(config), "set-password", stdin="correct horse\n")
    assert done.returncode == 0, done.stderr
    store = WebStore(tmp_path / "state" / "web.db")
    try:
        assert store.auth_mode() == "password"
        assert verify_password("correct horse", store.password_hash() or "")
    finally:
        store.close()


def test_clear_password_switches_store_to_passwordless(tmp_path: Path) -> None:
    config = write_config(tmp_path)
    first = webd("--config", str(config), "set-password", stdin="correct horse\n")
    assert first.returncode == 0, first.stderr
    done = webd("--config", str(config), "clear-password")
    assert done.returncode == 0, done.stderr
    assert done.stdout == "The web page now runs without a password.\n"
    store = WebStore(tmp_path / "state" / "web.db")
    try:
        assert store.password_hash() is None
        assert store.auth_mode() == "none"
    finally:
        store.close()


def test_reset_auth_returns_store_to_unconfigured_onboarding(tmp_path: Path) -> None:
    config = write_config(tmp_path)
    first = webd("--config", str(config), "set-password", stdin="correct horse\n")
    assert first.returncode == 0, first.stderr
    done = webd("--config", str(config), "reset-auth")
    assert done.returncode == 0, done.stderr
    assert "first-boot onboarding" in done.stdout
    store = WebStore(tmp_path / "state" / "web.db")
    try:
        assert store.password_hash() is None
        assert store.auth_mode() == "unconfigured"
    finally:
        store.close()


def test_a_short_password_is_refused(tmp_path: Path) -> None:
    config = write_config(tmp_path)
    done = webd("--config", str(config), "set-password", stdin="short\n")
    assert done.returncode == 1
    assert "at least 8 characters" in done.stderr


def test_a_bad_configuration_exits_with_2_naming_the_key(tmp_path: Path) -> None:
    config = write_config(tmp_path, port="99999")
    done = webd("--config", str(config))
    assert done.returncode == 2
    assert "port" in done.stderr
    assert "Traceback" not in done.stderr


def test_serve_answers_and_stops_on_a_signal(tmp_path: Path) -> None:
    config = write_config(tmp_path)
    port = int(
        next(line for line in config.read_text().splitlines() if line.startswith("port"))[7:]
    )
    env = dict(os.environ, PYTHONPATH=str(SRC))
    process = subprocess.Popen(
        [sys.executable, "-m", "laserstation.webd", "--config", str(config)],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        creationflags=subprocess.CREATE_NEW_PROCESS_GROUP if WINDOWS else 0,
    )
    try:
        answer = None
        deadline = time.monotonic() + 30
        while answer is None and time.monotonic() < deadline:
            try:
                connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                connection.request("GET", "/api/v1/health", headers={"Host": f"127.0.0.1:{port}"})
                answer = json.loads(connection.getresponse().read())
                connection.close()
            except OSError:
                time.sleep(0.2)
        assert answer is not None
        assert answer["ok"] is True
        process.send_signal(signal.CTRL_BREAK_EVENT if WINDOWS else signal.SIGTERM)
        output, _ = process.communicate(timeout=20)
        assert process.returncode == 0, output
        assert "The web page stopped." in output
    finally:
        if process.poll() is None:
            process.kill()
            process.communicate()


def test_the_station_file_is_read_again_when_it_changes(tmp_path: Path) -> None:
    path = tmp_path / "station.toml"
    text = EXAMPLE.read_text(encoding="utf-8")
    path.write_text(text, encoding="utf-8")
    source = SettingsFile(path)
    assert source.get().material("steel").calibrated is False
    assert source.get() is source.get()  # not read again while unchanged
    path.write_text(text.replace("calibrated = false", "calibrated = true", 1), encoding="utf-8")
    later = time.time() + 5
    os.utime(path, (later, later))
    assert source.get().material("steel").calibrated is True


@pytest.mark.parametrize("missing", ["spool"])
def test_a_missing_spool_folder_exits_with_2(tmp_path: Path, missing: str) -> None:
    config = write_config(tmp_path, spool_dir=json.dumps(str(tmp_path / "nowhere")))
    done = webd("--config", str(config))
    assert done.returncode == 2
    assert "spool folder" in done.stderr
