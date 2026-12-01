"""``laserstation.screenoff``: the screen's backlight is switched off after the station stops.

A station that ends without closing its screen (the watchdog's exit, a crash, a kill by
systemd) would leave its last picture lit, perhaps "ENGRAVING" or "TAP FOR RED DOT": the
panel keeps its picture and the Pi keeps the backlight pin where it was. systemd runs this
after every stop. ``pinctrl`` is never really run here: a recording stand-in takes its place.
"""

from __future__ import annotations

import ast
import subprocess
from pathlib import Path
from typing import Any

import pytest

import laserstation
from laserstation import screenoff

SOURCE = Path(screenoff.__file__)
UNIT = Path(laserstation.__file__).resolve().parents[3] / "deploy" / "laser-station.service"
PITFT = '[display]\nkind = "st7789"\n\n[display.st7789]\nbacklight_pin = 22\n'


class Recorder:
    def __init__(self, returncode: int = 0, error: BaseException | None = None) -> None:
        self.calls: list[tuple[list[str], dict[str, Any]]] = []
        self.returncode = returncode
        self.error = error

    def __call__(self, args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        self.calls.append((list(args), kwargs))
        if self.error is not None:
            raise self.error
        return subprocess.CompletedProcess(args, self.returncode, "", "")


def config(tmp_path: Path, text: str) -> Path:
    path = tmp_path / "station.toml"
    path.write_text(text, encoding="utf-8")
    return path


def test_the_backlight_pin_is_driven_low_with_pinctrl(tmp_path: Path) -> None:
    run = Recorder()

    assert screenoff.screen_off(config(tmp_path, PITFT), run=run) == 0

    assert len(run.calls) == 1
    args, options = run.calls[0]
    assert args == ["pinctrl", "set", "22", "op", "dl"]
    assert options["timeout"] <= 5
    assert options.get("check", False) is False


def test_a_file_the_station_refuses_still_darkens_the_screen(tmp_path: Path) -> None:
    """The old release refused the new tables, and its restarts failed before any screen
    existed: the picture from before stayed lit."""
    text = 'mode = "simulated"\nunknown = 1\n[nonsense]\nx = 2\n' + PITFT.replace("22", "13")
    run = Recorder()

    screenoff.screen_off(config(tmp_path, text), run=run)

    assert run.calls[0][0] == ["pinctrl", "set", "13", "op", "dl"]


@pytest.mark.parametrize(
    "text",
    [
        '[display]\nkind = "png"\n\n[display.st7789]\nbacklight_pin = 22\n',
        '[display]\nkind = "none"\n',
        '[display]\nkind = "st7789"\n\n[display.st7789]\nrotation = 90\n',
        '[display]\nkind = "st7789"\n\n[display.st7789]\nbacklight_pin = true\n',
        '[display]\nkind = "st7789"\n\n[display.st7789]\nbacklight_pin = 28\n',
        '[display]\nkind = "st7789"\n\n[display.st7789]\nbacklight_pin = "22; reboot"\n',
        "this is not [toml",
        "",
    ],
    ids=["png", "none", "no-pin", "bool", "out-of-range", "text", "broken", "empty"],
)
def test_nothing_is_done_without_a_mini_pitft_backlight_pin(tmp_path: Path, text: str) -> None:
    run = Recorder()

    assert screenoff.screen_off(config(tmp_path, text), run=run) == 0

    assert run.calls == []


def test_a_missing_file_does_nothing(tmp_path: Path) -> None:
    run = Recorder()

    assert screenoff.screen_off(tmp_path / "absent.toml", run=run) == 0

    assert run.calls == []


@pytest.mark.parametrize(
    "run",
    [
        Recorder(returncode=1),
        Recorder(error=FileNotFoundError("pinctrl")),
        Recorder(error=subprocess.TimeoutExpired("pinctrl", 5)),
        Recorder(error=PermissionError("no /dev/gpiomem")),
    ],
    ids=["fails", "missing", "hangs", "refused"],
)
def test_a_pinctrl_that_fails_is_logged_and_never_raised(
    tmp_path: Path, run: Recorder, caplog: pytest.LogCaptureFixture
) -> None:
    assert screenoff.screen_off(config(tmp_path, PITFT), run=run) == screenoff.FAILED_EXIT
    assert any("backlight" in record.getMessage() for record in caplog.records)


def test_main_reads_the_named_configuration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = Recorder()
    monkeypatch.setattr(screenoff, "_run", run)

    assert screenoff.main(["--config", str(config(tmp_path, PITFT))]) == 0

    assert run.calls[0][0][:3] == ["pinctrl", "set", "22"]


def test_its_own_copies_agree_with_the_configuration() -> None:
    from laserstation import config as station_config  # noqa: PLC0415

    assert screenoff.DEFAULT_STATION_CONFIG == station_config.DEFAULT_STATION_CONFIG
    low, high = station_config.GPIO_PINS
    assert range(low, high + 1) == screenoff.GPIO_PINS


def test_it_imports_nothing_that_could_reach_the_laser() -> None:
    """It only ever switches a lamp off: no configuration loader, no USB, no laser."""
    tree = ast.parse(SOURCE.read_text(encoding="utf-8"))
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module)
        elif isinstance(node, ast.Import):
            imported.update(alias.name for alias in node.names)
    allowed = {
        "__future__",
        "argparse",
        "collections.abc",
        "logging",
        "os",
        "pathlib",
        "subprocess",
        "sys",
        "tomllib",
        "typing",
    }
    assert imported <= allowed, imported - allowed


def test_systemd_runs_it_after_safeoff_after_every_stop() -> None:
    if not UNIT.is_file():
        pytest.skip("the deploy folder is not beside this code")
    lines = UNIT.read_text(encoding="utf-8").splitlines()
    posts = [line for line in lines if line.startswith("ExecStopPost=")]
    assert "laserstation.safeoff" in posts[0]
    assert "laserstation.screenoff" in posts[1]
    assert posts[1].startswith("ExecStopPost=-")  # its failure is not the station's
    # lgpio's notification pipe goes to memory, not to the stalling SD card.
    assert "Environment=LG_WD=/run/laser-station" in lines
