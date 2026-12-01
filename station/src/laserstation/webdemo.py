"""The web station's demo: the real station in simulated mode, the web page, and a terminal
that is the machine.

    python -m laserstation.webdemo [--port 8080] [--folder PATH] [--keep]

It makes a folder (a new temporary one, unless ``--folder`` names an empty or missing one)
with the station's state, spool and run folders, and writes two configurations there:

- ``station.toml`` from the shipped example, which must say ``mode = "simulated"``: the
  simulated controller inside ``stationd``, no lamps, the screen drawn to ``run/screen.png``,
  a 10 s warm-up, and gold and black marked calibrated (nothing real is engraved);
- ``web.toml``: the page on 127.0.0.1 only, without a password.

It starts ``stationd`` and ``webd`` as child processes, with ``LASERSTATION_FORBID_USB=1``,
then reads commands from its terminal, which stands for the machine:

    on, off      switch the simulated laser on or off
    tap          tap the simulated pedal: the red outline
    hold [S]     hold the simulated pedal S seconds, then lift it: the lift engraves
    render       draw what the simulated laser engraved, to a PNG in the folder
    status       the station's state, as laserctl status says it
    quit         stop both, and remove the folder unless --keep or --folder

Only this terminal presses the pedal, through ``laserctl sim``. The web page has no pedal and
no way to start anything, here as on the Pi. Nothing in ``laserstation.web`` or ``webd``
imports this module (a test checks it).
"""

from __future__ import annotations

import argparse
import http.client
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import IO

import laserstation
from laserstation.spool import Spool

COMMANDS_HELP = "Commands: on, off, arm, tap, hold [seconds], render, status, quit."
WARMUP_S = 10.0
READY_TIMEOUT_S = 90.0
FRESH_WAIT_S = 6.5
"""The station counts a switch-on as fresh only after it saw the laser off for 5 s."""
WINDOWS = os.name == "nt"


class DemoError(Exception):
    """The demo could not be set up or started. The message is one plain sentence."""


class Demo:
    """One demo: its folder, its two configurations and its two processes."""

    def __init__(self, folder: Path, *, port: int) -> None:
        self.folder = Path(folder)
        self.port = port
        src = Path(laserstation.__file__).resolve().parent.parent
        self.src = src
        self.example = src.parent / "config" / "station.example.toml"
        self.station_config = self.folder / "station.toml"
        self.web_config = self.folder / "web.toml"
        self.run_status = self.folder / "run" / "status.json"
        self._processes: list[tuple[str, subprocess.Popen[bytes], IO[bytes]]] = []
        self._renders = 0

    # -------------------------------------------------------------------------- set up

    def write_configs(self) -> None:
        if self.folder.exists() and any(self.folder.iterdir()):
            raise DemoError(f"The demo's folder {self.folder} must be empty or not there yet.")
        try:
            text = self.example.read_text(encoding="utf-8")
        except OSError:
            raise DemoError(
                f"The station's example settings {self.example} are not there."
            ) from None
        if not re.search(r'^mode = "simulated"$', text, flags=re.MULTILINE):
            raise DemoError("The station's example settings are not in simulated mode.")
        for name in ("state", "spool", "run", "web"):
            (self.folder / name).mkdir(parents=True, exist_ok=True)
        Spool(self.folder / "spool").ensure_layout()
        changes = [
            ("", "state_dir", _toml_path(self.folder / "state")),
            ("", "spool_dir", _toml_path(self.folder / "spool")),
            ("", "run_dir", _toml_path(self.folder / "run")),
            ("indicator", "kind", '"none"'),
            ("display", "kind", '"png"'),
            ("display", "png_path", _toml_path(self.folder / "run" / "screen.png")),
            ("gate", "warmup_s", repr(WARMUP_S)),
            ("materials.gold", "calibrated", "true"),
            ("materials.black", "calibrated", "true"),
        ]
        for section, key, value in changes:
            text = _set_key(text, section, key, value)
        self.station_config.write_text(text, encoding="utf-8")
        web = {
            "listen": '"127.0.0.1"',
            "port": str(self.port),
            "require_password": "false",
            "spool_dir": _toml_path(self.folder / "spool"),
            "run_status": _toml_path(self.run_status),
            "station_config": _toml_path(self.station_config),
            "state_dir": _toml_path(self.folder / "web"),
        }
        lines = ["# Written by laserstation.webdemo: this machine only, no password."]
        lines += [f"{key} = {value}" for key, value in web.items()]
        self.web_config.write_text("\n".join(lines) + "\n", encoding="utf-8")

    def start(self) -> None:
        """Start the station and the page, and wait until both answer and a switch-on would
        count as fresh."""
        self._spawn("station", "laserstation.stationd", self.station_config)
        self._spawn("web page", "laserstation.webd", self.web_config)
        self._wait("the station to show the laser off", self._station_ready)
        ready_at = time.monotonic()
        self._wait("the web page to answer", self._page_answers)
        time.sleep(max(0.0, ready_at + FRESH_WAIT_S - time.monotonic()))

    # ------------------------------------------------------------------------- machine

    def machine(self, line: str) -> list[str]:
        """Carry out one command typed at the machine; laserctl's answer, line by line."""
        words = line.split()
        command = words[0].lower() if words else ""
        if command in ("on", "off") and len(words) == 1:
            return self._laserctl("sim", "power", command)
        if command == "arm" and len(words) == 1:
            return self._laserctl("arm")
        if command == "tap" and len(words) == 1:
            return self._laserctl("sim", "tap")
        if command == "hold" and len(words) <= 2:
            if len(words) == 1:
                return self._laserctl("sim", "hold")
            try:
                seconds = float(words[1])
            except ValueError:
                return ["hold takes a number of seconds, such as hold 2.5."]
            return self._laserctl("sim", "hold", "--seconds", repr(seconds))
        if command == "render" and len(words) == 1:
            self._renders += 1
            picture = self.folder / f"engraved-{self._renders}.png"
            return self._laserctl("sim", "render", str(picture))
        if command == "status" and len(words) == 1:
            return self._laserctl("status")
        return [COMMANDS_HELP]

    def station_says(self) -> str:
        try:
            doc = json.loads(self.run_status.read_text(encoding="ascii"))
        except (OSError, ValueError):
            return "(the station has not written its status yet)"
        return str(doc.get("message", ""))

    # --------------------------------------------------------------------------- stop

    def stop(self) -> None:
        for _name, process, _log in self._processes:
            if process.poll() is None:
                process.send_signal(signal.CTRL_BREAK_EVENT if WINDOWS else signal.SIGTERM)
        for _name, process, log in self._processes:
            try:
                process.wait(timeout=20)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=10)
            log.close()
        self._processes.clear()

    # ------------------------------------------------------------------------ helpers

    def _env(self) -> dict[str, str]:
        env = dict(os.environ)
        env["PYTHONPATH"] = str(self.src)
        env["PYTHONUNBUFFERED"] = "1"
        env["LASERSTATION_FORBID_USB"] = "1"
        env.pop("NOTIFY_SOCKET", None)
        env.pop("LASERSTATION_CONFIG", None)
        return env

    def _spawn(self, name: str, module: str, config: Path) -> None:
        log = open(self.folder / f"{module.rsplit('.', 1)[-1]}.log", "wb")  # noqa: SIM115
        process = subprocess.Popen(
            [sys.executable, "-m", module, "--config", str(config)],
            env=self._env(),
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=subprocess.STDOUT,
            creationflags=subprocess.CREATE_NEW_PROCESS_GROUP if WINDOWS else 0,
        )
        self._processes.append((name, process, log))

    def _wait(self, what: str, ready: Callable[[], bool]) -> None:
        deadline = time.monotonic() + READY_TIMEOUT_S
        while not ready():
            for name, process, log in self._processes:
                if process.poll() is not None:
                    log.flush()
                    tail = (self.folder / Path(log.name).name).read_text("utf-8", "replace")
                    raise DemoError(
                        f"The {name} stopped while waiting for {what}. Its last lines:\n"
                        + "\n".join(tail.splitlines()[-15:])
                    )
            if time.monotonic() > deadline:
                raise DemoError(f"Waited {READY_TIMEOUT_S:g} s for {what}.")
            time.sleep(0.2)

    def _station_ready(self) -> bool:
        try:
            doc = json.loads(self.run_status.read_text(encoding="ascii"))
        except (OSError, ValueError):
            return False
        return doc.get("mode") == "laser_off"

    def _page_answers(self) -> bool:
        try:
            connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=2)
            connection.request("GET", "/api/v1/health", headers={"Host": f"127.0.0.1:{self.port}"})
            ok = connection.getresponse().status == 200
            connection.close()
        except OSError:
            return False
        return ok

    def _laserctl(self, *args: str) -> list[str]:
        argv = [sys.executable, "-m", "laserstation.cli", "--config", str(self.station_config)]
        done = subprocess.run(
            [*argv, *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=self._env(),
            timeout=120,
            check=False,
        )
        return (done.stdout + done.stderr).strip().splitlines()


def _set_key(text: str, section: str, key: str, value: str) -> str:
    """``text`` with one ``key = ...`` line of ``[section]`` replaced ("" = top level)."""
    lines = text.splitlines()
    current = ""
    for index, line in enumerate(lines):
        stripped = line.strip()
        if stripped.startswith("["):
            current = stripped.strip("[]")
        elif current == section and re.match(rf"{re.escape(key)}\s*=", stripped):
            lines[index] = f"{key} = {value}"
            return "\n".join(lines) + "\n"
    raise DemoError(f"The station's example settings have no {key} in [{section}].")


def _toml_path(path: Path) -> str:
    return json.dumps(str(path))


class _Stop(Exception):
    """Raised in the main thread by a stop signal, so that the demo always stops its children."""


def _stop_signals(handler: object) -> None:
    for name in ("SIGTERM", "SIGINT", "SIGBREAK"):
        number = getattr(signal, name, None)
        if number is not None:
            signal.signal(number, handler)  # type: ignore[arg-type]


def _raise_stop(_signum: int, _frame: object) -> None:
    raise _Stop


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m laserstation.webdemo",
        description="The web page beside the real station in simulated mode; this terminal "
        "is the machine and its pedal.",
    )
    parser.add_argument("--port", type=int, default=8080, help="the page's port (default 8080)")
    parser.add_argument("--folder", default=None, help="an empty folder to keep the demo in")
    parser.add_argument("--keep", action="store_true", help="keep the folder when it stops")
    args = parser.parse_args(argv)
    temporary = args.folder is None
    folder = Path(tempfile.mkdtemp(prefix="laser-web-demo-")) if temporary else Path(args.folder)
    demo = Demo(folder, port=args.port)
    out = sys.stdout.write
    _stop_signals(_raise_stop)
    try:
        demo.write_configs()
        out(f"Starting the station (simulated) and the web page in {folder} ...\n")
        demo.start()
        out(f"\nOpen http://127.0.0.1:{args.port} in a browser: design, preview and queue it.\n")
        if _terminal(demo, out):
            return 0
        # Standard input ended at once or later: no terminal (Windows calls even its null
        # device a terminal, so isatty() cannot tell). Run on; the pedal is laserctl's.
        laserctl = f"{sys.executable} -m laserstation.cli --config {demo.station_config}"
        out(
            "\nStandard input has ended, so press the pedal with laserctl "
            f"(with PYTHONPATH={demo.src}):\n"
            f"  {laserctl} sim power on\n  {laserctl} sim tap\n  {laserctl} sim hold\n"
            "Stop the demo with Ctrl-C or a TERM signal.\n"
        )
        sys.stdout.flush()
        while True:
            time.sleep(1.0)
    except DemoError as error:
        sys.stderr.write(f"{error}\n")
        return 1
    except (_Stop, KeyboardInterrupt):
        pass
    finally:
        _stop_signals(signal.SIG_IGN)
        demo.stop()
        if temporary and not args.keep:
            shutil.rmtree(folder, ignore_errors=True)
        elif folder.exists():
            out(f"The demo's folder is kept: {folder}\n")
    return 0


def _terminal(demo: Demo, out: Callable[[str], object]) -> bool:
    """Commands typed at the machine, until ``quit`` (True) or the end of input (False)."""
    out(
        "This terminal is the machine. When the page says the job is next:\n"
        "  on      switch the simulated laser on (the job arms)\n"
        "  tap     tap the pedal: the red outline\n"
        "  hold    hold the pedal for the hold, then lift it: the lift engraves\n"
        f"{COMMANDS_HELP}\n\n"
    )
    while True:
        try:
            line = input("machine> ")
        except EOFError:
            return False
        if line.strip().lower() in ("quit", "exit", "q"):
            return True
        for answer in demo.machine(line):
            out(f"  {answer}\n")
        time.sleep(0.6)
        out(f"  The station says: {demo.station_says()}\n")


if __name__ == "__main__":
    sys.exit(main())
