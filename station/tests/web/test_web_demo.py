"""The demo: the real station in simulated mode beside the web page, with the terminal as the
machine. The slow test runs the whole flow a visitor would: a job queued from the page is
engraved by the simulated pedal, typed in the demo's terminal, and the page shows it done."""

from __future__ import annotations

import http.client
import json
import socket
import time
from collections.abc import Iterator
from pathlib import Path

import pytest

from laserstation.config import load_station_config
from laserstation.web.settings import load_web_config
from laserstation.webdemo import COMMANDS_HELP, Demo, DemoError

LOGO = b"""<svg xmlns="http://www.w3.org/2000/svg" width="20mm" height="10mm" viewBox="0 0 20 10">
<path d="M1 1 H19 V9 H1 Z" fill="#000000"/></svg>"""


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def test_the_demo_writes_a_simulated_station_with_calibrated_materials(tmp_path: Path) -> None:
    demo = Demo(tmp_path / "demo", port=8123)
    demo.write_configs()
    station = load_station_config(demo.station_config)
    assert station.mode == "simulated"
    assert station.materials["gold"].calibrated is True
    assert station.materials["black"].calibrated is True
    assert station.gate.warmup_s == 10.0
    assert station.spool_dir == demo.folder / "spool"
    web = load_web_config(demo.web_config)
    assert (web.listen, web.port, web.require_password) == ("127.0.0.1", 8123, False)
    assert web.station_config == demo.station_config


def test_a_folder_that_is_not_empty_is_refused(tmp_path: Path) -> None:
    (tmp_path / "something.txt").write_text("keep me", encoding="utf-8")
    with pytest.raises(DemoError, match="empty"):
        Demo(tmp_path, port=8123).write_configs()


def test_the_demo_refuses_an_example_that_is_not_simulated(tmp_path: Path) -> None:
    demo = Demo(tmp_path / "demo", port=8123)
    example = tmp_path / "station.example.toml"
    text = demo.example.read_text(encoding="utf-8").replace(
        'mode = "simulated"', 'mode = "hardware"'
    )
    example.write_text(text, encoding="utf-8")
    demo.example = example
    with pytest.raises(DemoError, match="simulated"):
        demo.write_configs()


def test_an_unknown_command_only_lists_the_commands(tmp_path: Path) -> None:
    demo = Demo(tmp_path / "demo", port=8123)
    assert demo.machine("fire") == [COMMANDS_HELP]
    assert demo.machine("") == [COMMANDS_HELP]


# ----------------------------------------------------------------------------- the whole flow


class Browser:
    def __init__(self, port: int) -> None:
        self.port = port

    def call(self, method: str, path: str, body: object = None, raw: bytes | None = None) -> dict:
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=60)
        headers = {"Host": f"127.0.0.1:{self.port}", "X-Laserweb": "1"}
        data = raw
        if body is not None:
            data = json.dumps(body).encode("ascii")
        connection.request(method, path, body=data, headers=headers)
        response = connection.getresponse()
        answer = json.loads(response.read())
        connection.close()
        assert response.status == 200, answer
        return answer

    def wait(self, what: str, check, timeout_s: float = 90.0) -> dict:
        deadline = time.monotonic() + timeout_s
        while True:
            status = self.call("GET", "/api/v1/status")
            if check(status):
                return status
            assert time.monotonic() < deadline, f"{what} did not happen: {status['station']}"
            time.sleep(0.2)


@pytest.fixture
def demo(tmp_path: Path) -> Iterator[Demo]:
    made = Demo(tmp_path / "demo", port=free_port())
    made.write_configs()
    try:
        made.start()
        yield made
    finally:
        made.stop()


@pytest.mark.slow
def test_a_job_from_the_page_is_engraved_with_the_terminal_pedal(demo: Demo) -> None:
    pytest.importorskip("svgelements", reason="the page's converter needs svgelements")
    browser = Browser(demo.port)
    upload = browser.call("POST", "/api/v1/uploads", raw=LOGO)
    place = {"cx_mm": 40.0, "cy_mm": 30.5, "width_mm": 20.0, "height_mm": 10.0, "rotation_deg": 0.0}
    check = browser.call(
        "POST",
        f"/api/v1/uploads/{upload['upload_id']}/check",
        {**place, "colours": ["#000000"], "material": "gold"},
    )
    assert check["refusal"] is None
    job = browser.call(
        "POST", "/api/v1/jobs", {"sha256": check["sha256"], "material": "gold", "label": "DEMO"}
    )

    def stage(status: dict) -> str | None:
        return next((j["stage"] for j in status["jobs"] if j["job_id"] == job["job_id"]), None)

    browser.wait("the job to be ready", lambda s: stage(s) == "ready")
    assert demo.machine("on") == ["The simulated laser is switched on."]
    browser.wait(
        "the red dot to come on automatically", lambda s: s["station"]["mode"] == "preview"
    )
    time.sleep(0.8)  # the pedal must be seen up for 0.5 s before a press counts
    assert demo.machine("tap") == ["The simulated pedal was tapped."]
    browser.wait(
        "the red dot, warmed up (tap must not turn it off)",
        lambda s: s["station"]["mode"] == "preview" and s["station"]["warming_up"] is False,
    )
    time.sleep(2.6)  # the red dot must have run 2 s before a hold counts
    demo.machine("hold")
    done = browser.wait("the job to be done", lambda s: stage(s) == "done")
    events = next(j["events"] for j in done["jobs"] if j["job_id"] == job["job_id"])
    assert [e["type"] for e in events] == ["received", "started", "done"]


@pytest.mark.slow
def test_without_a_terminal_the_demo_runs_until_it_is_stopped(tmp_path: Path) -> None:
    import os  # noqa: PLC0415
    import signal  # noqa: PLC0415
    import subprocess  # noqa: PLC0415
    import sys  # noqa: PLC0415
    import threading  # noqa: PLC0415

    import laserstation  # noqa: PLC0415

    port = free_port()
    windows = os.name == "nt"
    src = Path(laserstation.__file__).resolve().parents[1]
    process = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "laserstation.webdemo",
            "--port",
            str(port),
            "--folder",
            str(tmp_path / "d"),
        ],
        env=dict(os.environ, PYTHONPATH=str(src)),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        creationflags=subprocess.CREATE_NEW_PROCESS_GROUP if windows else 0,
    )
    lines: list[str] = []
    reader = threading.Thread(target=lambda: lines.extend(process.stdout), daemon=True)
    reader.start()
    try:
        deadline = time.monotonic() + 90
        while not any("sim tap" in line for line in lines):  # it says how to press the pedal
            assert process.poll() is None, "".join(lines)
            assert time.monotonic() < deadline, "".join(lines)
            time.sleep(0.2)
        browser = Browser(port)
        assert browser.call("GET", "/api/v1/health")["ok"] is True
        time.sleep(1.0)
        assert process.poll() is None  # still running: it did not take the closed input as quit
        process.send_signal(signal.CTRL_BREAK_EVENT if windows else signal.SIGTERM)
        process.wait(timeout=60)
        reader.join(10)
        assert process.returncode == 0, "".join(lines)
        with pytest.raises(ConnectionRefusedError):
            browser.call("GET", "/api/v1/health")
    finally:
        if process.poll() is None:
            process.kill()
            process.communicate()
