"""``laserstation.ui.lampback``: the Pi's own green lamp gets its trigger back after any stop.

Found in an earlier round: when the watchdog ended the service, the lamp was left frozen with
its trigger at "none" (the watchdog's exit skips every ``close``), and the next start took that
"none" for the lamp's own trigger. The station now keeps the trigger in its run folder while
it holds the lamp, and systemd runs this after every stop to give it back. A temporary folder
stands in for /sys/class/leds/ACT.
"""

from __future__ import annotations

import ast
import json
from pathlib import Path

import pytest

import laserstation
from laserstation.ui import lampback
from laserstation.ui.indicator import ONBOARD_TRIGGER_RECORD

SOURCE = Path(lampback.__file__)
UNIT = Path(laserstation.__file__).resolve().parents[3] / "deploy" / "laser-station.service"


def setup(tmp_path: Path, kept: str | None = "mmc0") -> tuple[Path, Path, Path]:
    """(the configuration, the lamp's folder, the run folder) as a stopped station left them."""
    led_dir = tmp_path / "ACT"
    led_dir.mkdir()
    (led_dir / "trigger").write_text("[none] rc-feedback mmc0 timer heartbeat\n")
    (led_dir / "brightness").write_text("1\n")
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    if kept is not None:
        (run_dir / ONBOARD_TRIGGER_RECORD).write_text(kept + "\n")
    config = tmp_path / "station.toml"
    config.write_text(
        f"run_dir = {json.dumps(str(run_dir))}\n"
        '[indicator]\nkind = "onboard"\n'
        f"[indicator.onboard]\nled_dir = {json.dumps(str(led_dir))}\n",
        encoding="utf-8",
    )
    return config, led_dir, run_dir


def trigger(led_dir: Path) -> str:
    return (led_dir / "trigger").read_text().strip()


def test_the_kept_trigger_is_given_back_and_forgotten(tmp_path: Path) -> None:
    config, led_dir, run_dir = setup(tmp_path)

    assert lampback.lamp_back(config) == 0

    assert trigger(led_dir) == "mmc0"
    assert not (run_dir / ONBOARD_TRIGGER_RECORD).exists()


def test_main_reads_the_named_configuration(tmp_path: Path) -> None:
    config, led_dir, _run_dir = setup(tmp_path)

    assert lampback.main(["--config", str(config)]) == 0

    assert trigger(led_dir) == "mmc0"


def test_nothing_kept_changes_nothing(tmp_path: Path) -> None:
    config, led_dir, _run_dir = setup(tmp_path, kept=None)

    assert lampback.lamp_back(config) == 0

    assert trigger(led_dir) == "[none] rc-feedback mmc0 timer heartbeat"


def test_the_lamp_is_given_back_whatever_kind_of_indicator_the_file_now_names(
    tmp_path: Path,
) -> None:
    """A file changed to four lamps while the station held the Pi's lamp: what the station
    kept is still given back."""
    config, led_dir, _run_dir = setup(tmp_path)
    config.write_text(config.read_text().replace('"onboard"', '"four_lamps"'), encoding="utf-8")

    lampback.lamp_back(config)

    assert trigger(led_dir) == "mmc0"


@pytest.mark.parametrize(
    "text",
    ["this is not [toml", "", 'run_dir = "/run/x"\n', "run_dir = 3\n[indicator.onboard]\n"],
    ids=["broken", "empty", "no-lamp", "not-text"],
)
def test_a_file_without_the_two_places_does_nothing_and_never_raises(
    tmp_path: Path, text: str
) -> None:
    path = tmp_path / "station.toml"
    path.write_text(text, encoding="utf-8")

    assert lampback.lamp_back(path) == 0


def test_a_missing_file_does_nothing(tmp_path: Path) -> None:
    assert lampback.lamp_back(tmp_path / "absent.toml") == 0


def test_a_lamp_that_cannot_be_written_is_logged_and_never_raised(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    config, led_dir, run_dir = setup(tmp_path)
    (led_dir / "trigger").unlink()
    (led_dir / "trigger").mkdir()  # writing to it now fails on every system

    assert lampback.lamp_back(config) == 0

    assert any("could not be given back" in record.getMessage() for record in caplog.records)
    assert (run_dir / ONBOARD_TRIGGER_RECORD).exists()  # kept for the next start


def test_its_own_copy_agrees_with_the_configuration() -> None:
    from laserstation import config as station_config  # noqa: PLC0415

    assert lampback.DEFAULT_STATION_CONFIG == station_config.DEFAULT_STATION_CONFIG


def test_it_imports_nothing_that_could_reach_the_laser() -> None:
    """It only ever gives a lamp back: no configuration loader, no USB, no laser."""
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
        "pathlib",
        "sys",
        "tomllib",
        "laserstation.ui.indicator",
    }
    assert imported <= allowed, imported - allowed


def test_systemd_runs_it_after_safeoff_and_screenoff_after_every_stop() -> None:
    if not UNIT.is_file():
        pytest.skip("the deploy folder is not beside this code")
    lines = UNIT.read_text(encoding="utf-8").splitlines()
    posts = [line for line in lines if line.startswith("ExecStopPost=")]
    assert "laserstation.safeoff" in posts[0]
    assert "laserstation.screenoff" in posts[1]
    assert "laserstation.ui.lampback" in posts[2]
    assert posts[2].startswith("ExecStopPost=-")  # its failure is not the station's
