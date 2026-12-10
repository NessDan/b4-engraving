"""Reads and checks the station's configuration file.

The contract is ``docs/contracts/station.md`` (section ``config.py``), with
``station-addendum.md`` sections 1 and 7. The shipped example is
``station/config/station.example.toml``.

The rules, in short:

- **Validated known keys, forward-compatible.** TOML, read with ``tomllib``. Every required key
  must be present with a valid type and range (else ``ConfigError`` naming the key and file);
  unknown/extra keys are ignored so adding or deprecating keys across releases does not crash
  ``stationd``. A whole number is accepted where a decimal belongs.
- **Two words stand for "not set".** ``"unknown"``: a value commissioning has not found yet
  (the pedal's bit, its pressed level, the resting input word, the board's serial).
  ``"none"``: the machine has none (no correction file, no buzzer).
- **Hardware-sane ceilings.** The loader checks values against what the LMC1 controller and
  galvos can physically run (power 1 to 100 %, frequency 1 to 4000 kHz, dose up to 100 J/mm2,
  line energy up to 5 J/mm, job time up to 3600 s, ``max_chunk_s`` up to 2 s) and the
  interlock floors checked by ``GateConfig`` and ``PedalConfig``. Within those bounds the owner
  sets sensible limits for their own laser source in ``station.toml``.
- **The laser link's own limits**, in both modes, by the lmc package's own checks (added
  after the confirmation of 2026-11-16): an open-oscillator wait of at least 4 ms, a speed
  tick from 1.0 to 1.5 ms, a jump speed whose harmless list ends within 125 ms, and a
  ``controller.stall_limit_s`` from 0.05 to 0.5 s. ``SafeLink`` refuses the same when it is
  made; here the file is refused when it is loaded, with a sentence naming the key.
- **Settings that depend on each other**, in every mode, whether or not the pedal is known
  yet (added for the owner's decision of 2026-11-16, the laser firing on the release after a
  completed hold): ``gate.release_window_s`` (0.5 to 5 s) must be less than the pedal's
  ``stuck_s - hold_s`` (``interlock.check_release_window``), and ``controller.stall_limit_s``
  must be above ``pedal.debounce_s``.
- **Simulated mode** drives the simulated controller. Where commissioning has not said which
  input bit is the pedal, the simulated controller's own pedal is used: bit
  ``SIMULATED_PEDAL_BIT``, pressed at ``SIMULATED_PEDAL_PRESSED_LEVEL``, resting word
  ``SIMULATED_IDLE_INPUT_WORD`` (the same as ``SimLmc``'s default inputs).
- **Hardware mode with** ``commissioned = true`` needs the four values from
  ``doctor pedal-learn``, a correction file with its SHA-256 or ``allow_no_correction = true``,
  a decision about the head's Mark button, and ``replays_by_itself = "no"`` from
  ``doctor remark-test``. Hardware mode with ``commissioned = false`` loads without them; the
  station then shows NOT_COMMISSIONED and never opens the controller.
- A correction file is checked against its SHA-256 whenever one is named, in any mode.
- ``red_light_bit = "none"`` (a pointer that is always on or switched by hand) is refused:
  it is not supported yet.

This module imports only the standard library, ``model`` and ``errors`` at the top; the
station's types (``interlock``, ``jobs.planner``, and ``lmc`` for the link's limits) are
imported inside ``station_config_from_dict`` and the functions it calls.
"""

from __future__ import annotations

import hashlib
import math
import os
import re
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass
from dataclasses import field as dataclass_field
from pathlib import Path, PurePosixPath, PureWindowsPath
from types import MappingProxyType
from typing import TYPE_CHECKING, Literal

from laserstation.errors import ConfigError, PlanError
from laserstation.model import (
    ControllerSettings,
    FieldCalibration,
    JigCalibration,
    LaserParams,
    LensSpec,
    MarkLimits,
    MaterialProfile,
    PassSpec,
)

if TYPE_CHECKING:
    from types import ModuleType

    from laserstation.interlock import GateConfig, PedalConfig
    from laserstation.jobs.planner import PlanLimits

DEFAULT_STATION_CONFIG = "/etc/laser-station/station.toml"

UNKNOWN = "unknown"
"""A value commissioning has not found yet."""
NONE = "none"
"""The machine has none of this."""

SIMULATED_PEDAL_BIT = 15
SIMULATED_PEDAL_PRESSED_LEVEL = 0
SIMULATED_IDLE_INPUT_WORD = 0xFFFA
"""The simulated controller's pedal: bit 15, reading 0 while pressed, in a resting word of
0xFFFA (``laserstation.lmc.simlmc.IDLE_INPUTS``). Used in simulated mode only, and only where
the file says "unknown"."""

JOURNAL_NAME = "station.db"
JOURNAL_MARKER_NAME = "journal-created"
STATUS_NAME = "status.json"

MAX_CONFIG_BYTES = 1_000_000
MAX_COR_FILE_BYTES = 10_000_000
MAX_PASSES = 32
WORD = 0xFFFF
MAX_USB_TIMEOUT_MS = 5000
"""The longest USB timeout ``UsbTransport`` accepts (``lmc.transport.MAX_TIMEOUT_MS``; a test
holds the two together). Not imported from there: this module loads nothing of the laser."""
GPIO_PINS = (0, 27)
"""The BCM numbers of the Pi 4's header pins."""

Mode = Literal["simulated", "hardware"]
MarkButton = Literal["unknown", "covered", "disconnected", "not_present"]
Replays = Literal["unknown", "no", "yes"]
IndicatorKind = Literal["none", "onboard", "four_lamps", "rgb"]
DisplayKind = Literal["none", "png", "framebuffer", "st7789"]
ButtonsKind = Literal["none", "two"]

MODES = ("simulated", "hardware")
MARK_BUTTON = ("unknown", "covered", "disconnected", "not_present")
REPLAYS = ("unknown", "no", "yes")
INDICATOR_KINDS = ("none", "onboard", "four_lamps", "rgb")
DISPLAY_KINDS = ("none", "png", "framebuffer", "st7789")
BUTTONS_KINDS = ("none", "two")
ST7789_ROTATIONS = (0, 90, 180, 270)
"""As ``ui.display.ST7789_ROTATIONS`` counts them (a test holds the two together)."""
SPI_SPEED_HZ = (1_000_000, 64_000_000)
SPI0_PINS = frozenset({7, 8, 9, 10, 11})
"""SPI0's own pins (CE1, CE0, MISO, MOSI, SCLK): the screen's other pins must not be one."""

_STATION_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")
_MATERIAL = re.compile(r"[a-z0-9-]{1,40}")
_PASS_NAME = re.compile(r"[A-Za-z0-9 _-]{1,40}")
_PLAIN_40 = re.compile(r"[ -~]{1,40}")
_PLAIN_500 = re.compile(r"[ -~]{0,500}")
_HEX64 = re.compile(r"[0-9a-f]{64}")

_GATE_KEYS = (
    "arm_window_s",
    "arm_timeout_s",
    "warmup_s",
    "min_preview_s",
    "preview_timeout_s",
    "preview_status_max_age_s",
    "permit_ttl_s",
    "local_rearm_s",
    "max_tick_gap_s",
    "pedal_fault_clear_s",
    "release_window_s",
)
_PEDAL_SECONDS = (
    "debounce_s",
    "max_sample_gap_s",
    "up_before_s",
    "tap_min_s",
    "tap_max_s",
    "hold_s",
    "stuck_s",
)


# --------------------------------------------------------------------------- the types


@dataclass(frozen=True)
class OnboardLampSettings:
    """``[indicator.onboard]``: the Pi's own green lamp. Named as ``OnboardLampIndicator``'s
    arguments, so ``OnboardLampIndicator(**asdict(this))`` works."""

    led_dir: str


@dataclass(frozen=True)
class FourLampSettings:
    """``[indicator.four_lamps]``: BCM pin numbers, named as ``FourLampIndicator``'s
    arguments."""

    gold_pin: int
    black_pin: int
    laser_pin: int
    ok_pin: int
    buzzer_pin: int | None
    active_high: bool


@dataclass(frozen=True)
class RgbLampSettings:
    """``[indicator.rgb]``: BCM pin numbers, named as ``RgbLampIndicator``'s arguments."""

    red_pin: int
    green_pin: int
    blue_pin: int
    common_anode: bool
    buzzer_pin: int | None


@dataclass(frozen=True)
class IndicatorSettings:
    """Which indicator the station drives (``kind``), and the settings of each kind. Only
    the chosen kind's settings are used; the others are checked all the same."""

    kind: IndicatorKind
    onboard: OnboardLampSettings
    four_lamps: FourLampSettings
    rgb: RgbLampSettings


@dataclass(frozen=True)
class St7789Settings:
    """``[display.st7789]``: the Adafruit Mini PiTFT's panel, named as ``St7789Display``'s
    arguments, so ``St7789Display(**asdict(this))`` works."""

    spi_bus: int
    spi_device: int
    dc_pin: int
    backlight_pin: int | None
    reset_pin: int | None
    rotation: int
    speed_hz: int
    backlight_timeout_s: float
    backlight_idle: float


@dataclass(frozen=True)
class DisplaySettings:
    """Which display the station draws on: none, a PNG file (``PngFileDisplay(png_path)``),
    a framebuffer (``FramebufferDisplay(framebuffer_device)``) or the Mini PiTFT
    (``St7789Display(**asdict(st7789))``)."""

    kind: DisplayKind
    png_path: str
    framebuffer_device: str
    st7789: St7789Settings


@dataclass(frozen=True)
class ButtonSettings:
    """``[buttons]``: none, or the Mini PiTFT's two (``TwoButtons(a_pin=..., b_pin=...)``).
    They only change what the screen shows."""

    kind: ButtonsKind
    a_pin: int
    b_pin: int


@dataclass(frozen=True)
class StationConfig:
    """Everything ``station.toml`` says, already as the types the packages take."""

    source: str
    """The file it was read from, for messages."""
    station_id: str
    mode: Mode
    commissioned: bool
    mark_button: MarkButton
    replays_by_itself: Replays
    allow_no_correction: bool
    state_dir: Path
    spool_dir: Path
    run_dir: Path
    controller: ControllerSettings
    """In hardware mode the pedal values are None until commissioning has set them. In
    simulated mode they are never None (see the module docstring)."""
    stall_limit_s: float
    """``controller.stall_limit_s``: the longest gap between two of the laser link's USB
    transfers, while it engraves or shows the red dot, that is not a stall (interlock D1).
    It is ``SafeLink``'s ``stall_limit_s`` and is held to the link's own check."""
    field: FieldCalibration
    jig: JigCalibration
    plan_limits: PlanLimits
    mark_limits: MarkLimits
    gate: GateConfig
    pedal: PedalConfig | None
    """The pedal with its timing, or None while the pedal's bit, pressed level or resting
    word is unknown (hardware mode before ``doctor pedal-learn``)."""
    materials: Mapping[str, MaterialProfile]
    """By name, read-only, in the order of the file."""
    indicator: IndicatorSettings
    display: DisplaySettings
    buttons: ButtonSettings
    lenses: Mapping[str, LensSpec] = dataclass_field(default_factory=lambda: MappingProxyType({}))
    """Optional named lens profiles from ``[lenses.<id>]``, read-only."""

    @property
    def journal_path(self) -> Path:
        return self.state_dir / JOURNAL_NAME

    @property
    def journal_marker_path(self) -> Path:
        """``state_dir/journal-created`` (station-addendum, section 9)."""
        return self.state_dir / JOURNAL_MARKER_NAME

    @property
    def status_path(self) -> Path:
        return self.run_dir / STATUS_NAME


# ----------------------------------------------------------------------- entry points


def load_station_config(path: str | os.PathLike[str]) -> StationConfig:
    """Read and check ``station.toml``. Raises ``ConfigError`` with one plain sentence."""
    source = os.fspath(path)
    return station_config_from_dict(_read_toml(source), source=source)


def station_config_from_dict(document: Mapping[str, object], *, source: str) -> StationConfig:
    """Check a parsed ``station.toml`` (as ``tomllib`` returns it). ``source`` names it in
    messages. The document is not changed."""
    # Imported here, not at the top: see the module docstring.
    from laserstation.interlock import GateConfig, PedalConfig  # noqa: PLC0415
    from laserstation.jobs import planner  # noqa: PLC0415

    top = _Table(document, "", source)
    station_id = top.text("station_id", _STATION_ID, "must be 1 to 64 letters, digits, '_' or '-'")
    mode: Mode = top.choice("mode", MODES)  # type: ignore[assignment]
    commissioned = top.boolean("commissioned")
    mark_button: MarkButton = top.choice("mark_button", MARK_BUTTON)  # type: ignore[assignment]
    replays: Replays = top.choice("replays_by_itself", REPLAYS)  # type: ignore[assignment]
    allow_no_correction = top.boolean("allow_no_correction")
    state_dir = Path(top.path("state_dir"))
    spool_dir = Path(top.path("spool_dir"))
    run_dir = Path(top.path("run_dir"))

    controller, stall_limit_s = _controller(top.table("controller"), mode)
    field = _field(top.table("field"))
    _check_link_limits(controller, field, stall_limit_s, source)
    jig = _jig(top.table("jig"), field, planner)
    plan_limits = _plan_limits(top.table("plan_limits"), planner)
    mark_limits = _mark_limits(top.table("mark_limits"))
    gate = _gate(top.table("gate"), GateConfig, mode)
    pedal = _pedal(top.table("pedal"), controller, PedalConfig, gate, stall_limit_s)
    materials = _materials(top.table("materials"), plan_limits, planner)
    indicator = _indicator(top.table("indicator"))
    display = _display(top.table("display"))
    buttons = _buttons(top.table("buttons"))
    top_keys = top.keys()
    lenses = (
        _lenses(top.table("lenses"), controller, stall_limit_s, planner, source)
        if "lenses" in top_keys
        else MappingProxyType({})
    )
    top.done()
    _check_shared_pins(indicator, display, buttons, source)

    if field.cor_file is not None and allow_no_correction:
        raise ConfigError(
            f"In {source}, field.cor_file is set and allow_no_correction is true; keep only one."
        )
    if mode == "hardware" and commissioned:
        _check_commissioned(
            controller,
            field,
            allow_no_correction=allow_no_correction,
            mark_button=mark_button,
            replays=replays,
            source=source,
        )

    return StationConfig(
        source=source,
        station_id=station_id,
        mode=mode,
        commissioned=commissioned,
        mark_button=mark_button,
        replays_by_itself=replays,
        allow_no_correction=allow_no_correction,
        state_dir=state_dir,
        spool_dir=spool_dir,
        run_dir=run_dir,
        controller=controller,
        stall_limit_s=stall_limit_s,
        field=field,
        jig=jig,
        plan_limits=plan_limits,
        mark_limits=mark_limits,
        gate=gate,
        pedal=pedal,
        materials=materials,
        indicator=indicator,
        display=display,
        buttons=buttons,
        lenses=lenses,
    )


# ------------------------------------------------------------------- reading a table


class _Table:
    """One TOML table being read. Required keys are checked; extra/unknown keys are ignored."""

    def __init__(self, data: object, name: str, source: str) -> None:
        if type(data) is not dict:
            what = f"The table [{name}]" if name else "The configuration"
            raise ConfigError(f"{what} in {source} is not a table of settings.")
        self._data: dict[str, object] = data
        self._name = name
        self.source = source
        self._read: set[str] = set()

    def key(self, key: str) -> str:
        """The key as messages name it: ``controller.max_chunk_s``."""
        return f"{self._name}.{key}" if self._name else key

    def keys(self) -> list[str]:
        return list(self._data)

    def fail(self, key: str, problem: str) -> ConfigError:
        return ConfigError(f"The setting {self.key(key)} in {self.source} {problem}.")

    def raw(self, key: str) -> object:
        if key not in self._data:
            raise ConfigError(f"The setting {self.key(key)} is missing from {self.source}.")
        self._read.add(key)
        return self._data[key]

    def table(self, key: str) -> _Table:
        if key not in self._data:
            raise ConfigError(f"The table [{self.key(key)}] is missing from {self.source}.")
        self._read.add(key)
        value = self._data[key]
        if type(value) is not dict:
            raise self.fail(key, "must be a table of settings")
        return _Table(value, self.key(key), self.source)

    def done(self) -> None:
        return

    # Typed readers.

    def boolean(self, key: str) -> bool:
        value = self.raw(key)
        if type(value) is not bool:
            raise self.fail(key, "must be true or false")
        return value

    def integer(self, key: str, low: int, high: int) -> int:
        value = self.raw(key)
        if type(value) is not int or not low <= value <= high:
            raise self.fail(key, f"must be a whole number from {low} to {high}")
        return value

    def number(
        self,
        key: str,
        *,
        low: float | None = None,
        high: float | None = None,
        above: float | None = None,
    ) -> float:
        value = _as_number(self.raw(key))
        if value is None or not _in_range(value, low, high, above):
            raise self.fail(key, f"must be {_range_text(low, high, above)}")
        return value

    def numbers(
        self,
        key: str,
        count: int,
        *,
        low: float | None = None,
        high: float | None = None,
        above: float | None = None,
    ) -> tuple[float, ...]:
        value = self.raw(key)
        items = value if type(value) is list and len(value) == count else []
        numbers = [_as_number(item) for item in items]
        if len(numbers) != count or any(
            n is None or not _in_range(n, low, high, above) for n in numbers
        ):
            each = _range_text(low, high, above)
            raise self.fail(key, f"must be a list of {count} values, each {each}")
        return tuple(numbers)  # type: ignore[arg-type]

    def words(self, key: str, count: int) -> tuple[int, ...]:
        value = self.raw(key)
        if not _is_words(value, count):
            raise self.fail(key, f"must be a list of {count} whole numbers from 0 to {WORD}")
        return tuple(value)  # type: ignore[arg-type]

    def text(self, key: str, pattern: re.Pattern[str], problem: str) -> str:
        value = self.raw(key)
        if type(value) is not str or pattern.fullmatch(value) is None:
            raise self.fail(key, problem)
        return value

    def choice(self, key: str, options: tuple[str, ...]) -> str:
        value = self.raw(key)
        if type(value) is not str or value not in options:
            raise self.fail(key, f"must be one of {_quoted(options)}")
        return value

    def path(self, key: str) -> str:
        value = self.raw(key)
        if not _is_absolute(value):
            raise self.fail(key, "must be an absolute path, such as /var/lib/laser-station")
        return value  # type: ignore[return-value]

    # Readers that also take "unknown" or "none".

    def integer_or_unknown(self, key: str, low: int, high: int) -> int | None:
        value = self.raw(key)
        if value == UNKNOWN:
            return None
        if type(value) is not int or not low <= value <= high:
            raise self.fail(key, f'must be a whole number from {low} to {high}, or "unknown"')
        return value

    def words_or_unknown(self, key: str, count: int) -> tuple[int, ...] | None:
        value = self.raw(key)
        if value == UNKNOWN:
            return None
        if not _is_words(value, count):
            raise self.fail(
                key, f'must be a list of {count} whole numbers from 0 to {WORD}, or "unknown"'
            )
        return tuple(value)  # type: ignore[arg-type]

    def pin_or_none(self, key: str) -> int | None:
        value = self.raw(key)
        if value == NONE:
            return None
        low, high = GPIO_PINS
        if type(value) is not int or not low <= value <= high:
            raise self.fail(key, f'must be a pin number from {low} to {high}, or "none"')
        return value

    def path_or_none(self, key: str) -> str | None:
        value = self.raw(key)
        if value == NONE:
            return None
        if not _is_absolute(value):
            raise self.fail(key, 'must be an absolute path, or "none"')
        return value  # type: ignore[return-value]

    def text_or_none(self, key: str, pattern: re.Pattern[str], problem: str) -> str | None:
        value = self.raw(key)
        if value == NONE:
            return None
        if type(value) is not str or pattern.fullmatch(value) is None:
            raise self.fail(key, problem)
        return value


def _as_number(value: object) -> float | None:
    """A finite int or float (never a bool) as a float; None for anything else."""
    if type(value) not in (int, float):
        return None
    try:
        number = float(value)  # type: ignore[arg-type]
    except OverflowError:
        return None
    return number if math.isfinite(number) else None


def _in_range(value: float, low: float | None, high: float | None, above: float | None) -> bool:
    return (
        (above is None or value > above)
        and (low is None or value >= low)
        and (high is None or value <= high)
    )


def _range_text(low: float | None, high: float | None, above: float | None) -> str:
    if above is not None and high is not None:
        return f"a number above {above:g} and at most {high:g}"
    if above is not None:
        return f"a number above {above:g}"
    if low is not None and high is not None:
        return f"a number from {low:g} to {high:g}"
    if low is not None:
        return f"a number of at least {low:g}"
    return "a number"


def _is_words(value: object, count: int) -> bool:
    return (
        type(value) is list
        and len(value) == count
        and all(type(item) is int and 0 <= item <= WORD for item in value)
    )


def _is_absolute(value: object) -> bool:
    """An absolute path, POSIX (the Pi) or Windows (the tests on the dev PC)."""
    if type(value) is not str or not value or "\x00" in value:
        return False
    return PurePosixPath(value).is_absolute() or PureWindowsPath(value).is_absolute()


def _quoted(options: tuple[str, ...]) -> str:
    names = [f'"{option}"' for option in options]
    return ", ".join(names[:-1]) + " or " + names[-1]


def _located(exc: Exception, where: str) -> ConfigError:
    """Another package's sentence about a setting, with where in the file it came from."""
    return ConfigError(f"{str(exc).rstrip('.')} ({where}).")


def _read_toml(source: str) -> dict[str, object]:
    try:
        with open(source, "rb") as handle:
            data = handle.read(MAX_CONFIG_BYTES + 1)
    except FileNotFoundError:
        raise ConfigError(f"The configuration file {source} does not exist.") from None
    except OSError:
        raise ConfigError(f"The configuration file {source} cannot be read.") from None
    if len(data) > MAX_CONFIG_BYTES:
        raise ConfigError(f"The configuration file {source} is too large to be a configuration.")
    try:
        return tomllib.loads(data.decode("utf-8"))
    except UnicodeDecodeError:
        raise ConfigError(f"The configuration file {source} is not UTF-8 text.") from None
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"The configuration file {source} is not valid TOML: {exc}.") from None


# ------------------------------------------------------------------------- the tables


def _controller(t: _Table, mode: Mode) -> tuple[ControllerSettings, float]:
    """The controller's settings, and ``stall_limit_s``, which is the laser link's and not a
    field of ``ControllerSettings``. The link's own limits are checked once the field is
    known (``_check_link_limits``)."""
    dialect = t.choice("dialect", ("ezcad", "galvoplotter"))
    pedal_bit = t.integer_or_unknown("pedal_bit", 0, 15)
    pressed_level = t.integer_or_unknown("pedal_pressed_level", 0, 1)
    idle_word = t.integer_or_unknown("idle_input_word", 0, WORD)
    board_serial = t.words_or_unknown("board_serial", 4)
    red_light_bit = _red_light_bit(t)
    if mode == "simulated":
        pedal_bit = SIMULATED_PEDAL_BIT if pedal_bit is None else pedal_bit
        pressed_level = SIMULATED_PEDAL_PRESSED_LEVEL if pressed_level is None else pressed_level
        idle_word = SIMULATED_IDLE_INPUT_WORD if idle_word is None else idle_word
    settings = ControllerSettings(
        dialect=dialect,  # type: ignore[arg-type]
        pedal_bit=pedal_bit,
        pedal_pressed_level=pressed_level,
        idle_input_word=idle_word,
        board_serial=board_serial,  # type: ignore[arg-type]
        red_light_bit=red_light_bit,
        control_mode=t.integer("control_mode", 0, WORD),
        laser_mode=t.integer("laser_mode", 0, WORD),
        delay_mode=t.integer("delay_mode", 0, WORD),
        timing_mode=t.integer("timing_mode", 0, WORD),
        standby=t.words("standby", 2),  # type: ignore[arg-type]
        first_pulse_killer=t.integer("first_pulse_killer", 0, WORD),
        pwm_half_period=t.integer("pwm_half_period", 0, WORD),
        pwm_pulse_width=t.integer("pwm_pulse_width", 0, WORD),
        fpk_param2=t.words("fpk_param2", 4),  # type: ignore[arg-type]
        fly_res=t.words("fly_res", 4),  # type: ignore[arg-type]
        laser_on_delay_us=t.integer("laser_on_delay_us", -WORD, WORD),
        laser_off_delay_us=t.integer("laser_off_delay_us", 0, WORD),
        polygon_delay_us=t.integer("polygon_delay_us", 0, WORD),
        end_delay_us=t.integer("end_delay_us", 0, WORD),
        open_mo_delay_ms=t.number("open_mo_delay_ms", low=0, high=655),
        jump_delay=t.integer("jump_delay", 0, WORD),
        jump_speed_mm_s=t.number("jump_speed_mm_s", above=0, high=100_000),
        preview_speed_mm_s=t.number("preview_speed_mm_s", above=0, high=100_000),
        preview_mode=_preview_mode(t, dialect),  # type: ignore[arg-type]
        preview_outline=_preview_outline(t),
        preview_tolerance_mm=_preview_tolerance_mm(t),
        speed_tick_ms=t.number("speed_tick_ms", above=0, high=100),
        max_chunk_s=t.number("max_chunk_s", above=0, high=2.0),
        max_chunk_packets=t.integer("max_chunk_packets", 1, 16),
        max_job_chunks=t.integer("max_job_chunks", 1, 3600),
        min_frequency_khz=t.number("min_frequency_khz", low=1.0, high=4000.0),
        max_frequency_khz=t.number("max_frequency_khz", low=1.0, high=4000.0),
        usb_timeout_ms=t.integer("usb_timeout_ms", 1, MAX_USB_TIMEOUT_MS),
    )
    if settings.min_frequency_khz > settings.max_frequency_khz:
        raise t.fail("min_frequency_khz", "must not be above controller.max_frequency_khz")
    stall_limit_s = t.number("stall_limit_s", above=0)
    t.done()
    return settings, stall_limit_s


def _preview_mode(t: _Table, dialect: str) -> str:
    """``controller.preview_mode``. The one key that may be left out: a ``station.toml``
    from before 2026-11-20 has none, and then the preview is the two lists it always was.
    The streamed preview must be asked for by name, and is the ``ezcad`` dialect's only."""
    present = t.keys()
    if "preview_mode" not in present:
        return "two-list"
    mode = t.choice("preview_mode", ("two-list", "stream"))
    if mode == "stream" and dialect != "ezcad":
        raise t.fail("preview_mode", 'may be "stream" only with controller.dialect = "ezcad"')
    return mode


def _preview_outline(t: _Table) -> bool:
    """``controller.preview_outline`` (optional, default True for box + design outline)."""
    present = t.keys()
    if "preview_outline" not in present:
        return True
    return t.boolean("preview_outline")


def _preview_tolerance_mm(t: _Table) -> float:
    """``controller.preview_tolerance_mm`` (optional, default 0.25 mm)."""
    present = t.keys()
    if "preview_tolerance_mm" not in present:
        return 0.25
    return t.number("preview_tolerance_mm", low=0.05, high=3.0)


def _check_link_limits(
    controller: ControllerSettings, field: FieldCalibration, stall_limit_s: float, source: str
) -> None:
    """Refuse, in both modes, what ``SafeLink`` would refuse when it is made (lmc D4, D7,
    D5, and interlock D1): an open-oscillator wait under 4 ms, a speed tick outside 1.0 to
    1.5 ms, a jump speed whose harmless list would take longer than 125 ms, and a stall
    limit outside 0.05 to 0.5 s. The checks and their numbers are the lmc package's own,
    called here, so the file and the link can never disagree; each sentence names the key."""
    from laserstation.lmc import dialect, link  # noqa: PLC0415  (see the top)

    checks = (
        ("open_mo_delay_ms", lambda: dialect.open_mo_delay_count(controller.open_mo_delay_ms)),
        ("speed_tick_ms", lambda: dialect.speed_tick_ms(controller)),
        ("jump_speed_mm_s", lambda: link.check_stop_time(controller, field)),
        ("stall_limit_s", lambda: link.check_stall_limit(stall_limit_s)),
    )
    for key, check in checks:
        try:
            check()
        except (ConfigError, PlanError) as exc:
            raise _located(exc, f"controller.{key} in {source}") from exc


def _red_light_bit(t: _Table) -> int:
    value = t.raw("red_light_bit")
    if value == NONE:
        raise ConfigError(
            f'The setting {t.key("red_light_bit")} in {t.source} says "none", which is not '
            "supported yet: the station needs the output bit that switches the red pointer."
        )
    if type(value) is not int or not 1 <= value <= 15:
        raise t.fail("red_light_bit", "must be an output bit from 1 to 15")
    return value


def _field(t: _Table) -> FieldCalibration:
    size = t.number("field_size_mm", low=50, high=400)
    scale_x = t.number("scale_x", low=0.5, high=2.0)
    scale_y = t.number("scale_y", low=0.5, high=2.0)
    swap_xy = t.boolean("swap_xy")
    flip_x = t.boolean("flip_x")
    flip_y = t.boolean("flip_y")
    half = size / 2
    window = t.numbers("window_mm", 4, low=-half, high=half)
    if not (window[0] < window[2] and window[1] < window[3]):
        raise t.fail(
            "window_mm", "must be min x, min y, max x, max y, each minimum below its maximum"
        )
    red_offset = t.numbers("red_offset_mm", 2, low=-20, high=20)
    red_scale = t.numbers("red_scale", 2, low=0.5, high=2.0)
    cor_file = t.path_or_none("cor_file")
    cor_sha256 = t.text_or_none(
        "cor_sha256", _HEX64, 'must be 64 lowercase hex characters (a SHA-256), or "none"'
    )
    t.done()
    if cor_file is not None and cor_sha256 is None:
        raise t.fail(
            "cor_sha256", "must be the correction file's SHA-256 when field.cor_file is set"
        )
    if cor_file is None and cor_sha256 is not None:
        raise t.fail("cor_file", "must name the correction file when field.cor_sha256 is set")
    if cor_file is not None and _file_sha256(t, cor_file) != cor_sha256:
        raise t.fail("cor_sha256", f"is not the SHA-256 of {cor_file}")
    return FieldCalibration(
        field_size_mm=size,
        scale_x=scale_x,
        scale_y=scale_y,
        swap_xy=swap_xy,
        flip_x=flip_x,
        flip_y=flip_y,
        window_mm=window,  # type: ignore[arg-type]
        red_offset_mm=red_offset,  # type: ignore[arg-type]
        red_scale=red_scale,  # type: ignore[arg-type]
        cor_file=cor_file,
        cor_sha256=cor_sha256,
    )


def _file_sha256(t: _Table, path: str) -> str:
    try:
        with open(path, "rb") as handle:
            data = handle.read(MAX_COR_FILE_BYTES + 1)
    except OSError:
        raise t.fail("cor_file", f"names {path}, which cannot be read") from None
    if len(data) > MAX_COR_FILE_BYTES:
        raise t.fail("cor_file", f"names {path}, which is too large to be a correction file")
    return hashlib.sha256(data).hexdigest()


def _jig(t: _Table, field: FieldCalibration, planner: ModuleType) -> JigCalibration:
    width = t.number("face_width_mm", above=0, high=field.field_size_mm)
    height = t.number("face_height_mm", above=0, high=field.field_size_mm)
    centre = t.numbers("centre_mm", 2)
    rotation = t.number("rotation_deg", low=-360, high=360)
    window = t.numbers("engrave_window_mm", 4, low=0)
    t.done()
    if not (window[0] < window[2] <= width and window[1] < window[3] <= height):
        raise t.fail(
            "engrave_window_mm",
            f"must be min x, min y, max x, max y on the {width:g} x {height:g} mm face, each "
            "minimum below its maximum",
        )
    min_x, min_y, max_x, max_y = field.window_mm
    if not (min_x <= centre[0] <= max_x and min_y <= centre[1] <= max_y):
        raise t.fail("centre_mm", "must lie inside field.window_mm")
    jig = JigCalibration(
        face_width_mm=width,
        face_height_mm=height,
        centre_mm=centre,  # type: ignore[arg-type]
        rotation_deg=rotation,
        engrave_window_mm=window,  # type: ignore[arg-type]
    )
    try:
        planner.check_calibration(jig, field)
    except PlanError as exc:
        raise _located(exc, f"in [jig] of {t.source}") from exc
    return jig


def _lenses(
    table: _Table,
    controller: ControllerSettings,
    stall_limit_s: float,
    planner: ModuleType,
    source: str,
) -> Mapping[str, LensSpec]:
    """Optional ``[lenses.<name>]`` calibrated lens profiles."""
    result: dict[str, LensSpec] = {}
    lens_names = table.keys()
    for name in lens_names:
        if not _MATERIAL.fullmatch(name):
            raise table.fail(name, "must be 1 to 40 lowercase letters, digits or hyphens")
        sub = table.table(name)
        sub_keys = sub.keys()
        display_name = sub.text("display_name", _PLAIN_40, "must be 1 to 40 printable characters")
        focal = sub.number("focal_distance_mm", low=50.0, high=1000.0)
        note = (
            sub.text("note", _PLAIN_500, "must be at most 500 printable characters")
            if "note" in sub_keys
            else ""
        )
        size = sub.number("field_size_mm", low=50, high=400)
        scale_x = sub.number("scale_x", low=0.5, high=2.0)
        scale_y = sub.number("scale_y", low=0.5, high=2.0)
        swap_xy = sub.boolean("swap_xy")
        flip_x = sub.boolean("flip_x")
        flip_y = sub.boolean("flip_y")
        half = size / 2
        window = sub.numbers("window_mm", 4, low=-half, high=half)
        if not (window[0] < window[2] and window[1] < window[3]):
            raise sub.fail("window_mm", "must have minimums below maximums")
        red_offset = sub.numbers("red_offset_mm", 2, low=-20, high=20)
        red_scale = sub.numbers("red_scale", 2, low=0.5, high=2.0)
        cor_file = sub.path_or_none("cor_file")
        cor_sha256 = sub.text_or_none(
            "cor_sha256", _HEX64, 'must be 64 lowercase hex characters (a SHA-256), or "none"'
        )
        if cor_file is not None and cor_sha256 is None:
            raise sub.fail("cor_sha256", "must be set when cor_file is set")
        if cor_file is None and cor_sha256 is not None:
            raise sub.fail("cor_file", "must be set when cor_sha256 is set")
        if cor_file is not None and _file_sha256(sub, cor_file) != cor_sha256:
            raise sub.fail("cor_sha256", f"is not the SHA-256 of {cor_file}")
        lens_field = FieldCalibration(
            field_size_mm=size,
            scale_x=scale_x,
            scale_y=scale_y,
            swap_xy=swap_xy,
            flip_x=flip_x,
            flip_y=flip_y,
            window_mm=window,  # type: ignore[arg-type]
            red_offset_mm=red_offset,  # type: ignore[arg-type]
            red_scale=red_scale,  # type: ignore[arg-type]
            cor_file=cor_file,
            cor_sha256=cor_sha256,
        )
        _check_link_limits(controller, lens_field, stall_limit_s, source)
        width = sub.number("face_width_mm", above=0, high=size)
        height = sub.number("face_height_mm", above=0, high=size)
        centre = sub.numbers("centre_mm", 2)
        rotation = sub.number("rotation_deg", low=-360, high=360)
        engrave_win = sub.numbers("engrave_window_mm", 4, low=0)
        sub.done()
        if not (
            engrave_win[0] < engrave_win[2] <= width and engrave_win[1] < engrave_win[3] <= height
        ):
            raise sub.fail(
                "engrave_window_mm", f"must lie inside the {width:g} x {height:g} mm face"
            )
        if not (window[0] <= centre[0] <= window[2] and window[1] <= centre[1] <= window[3]):
            raise sub.fail("centre_mm", "must lie inside window_mm")
        lens_jig = JigCalibration(
            face_width_mm=width,
            face_height_mm=height,
            centre_mm=centre,  # type: ignore[arg-type]
            rotation_deg=rotation,
            engrave_window_mm=engrave_win,  # type: ignore[arg-type]
        )
        try:
            planner.check_calibration(lens_jig, lens_field)
        except PlanError as exc:
            raise _located(exc, f"in [lenses.{name}] of {source}") from exc
        result[name] = LensSpec(
            name=name,
            display_name=display_name,
            focal_distance_mm=focal,
            field=lens_field,
            jig=lens_jig,
            note=note,
            cor_label="none" if cor_file is None else Path(cor_file).name,
        )
    table.done()
    return MappingProxyType(result)


def _plan_limits(t: _Table, planner: ModuleType) -> PlanLimits:
    """Owner-configured plan limits bounded only by hardware-sane ceilings."""
    limits = planner.PlanLimits(
        max_seconds=t.number("max_seconds", above=0, high=3600),
        max_mark_length_mm=t.number("max_mark_length_mm", above=0, high=2_000_000),
        max_paths=t.integer("max_paths", 1, 1_000_000),
        max_power_pct=t.number("max_power_pct", low=1.0, high=100),
        min_power_pct=t.number("min_power_pct", low=1.0, high=100),
        min_frequency_khz=t.number("min_frequency_khz", low=1.0, high=4000.0),
        max_frequency_khz=t.number("max_frequency_khz", low=1.0, high=4000.0),
        max_dose_j_mm2=t.number("max_dose_j_mm2", above=0, high=100.0),
        rated_power_w=t.number("rated_power_w", low=1.0, high=500.0),
        jump_speed_mm_s=t.number("jump_speed_mm_s", above=0, high=100_000),
        max_line_energy_j_mm=t.number("max_line_energy_j_mm", above=0, high=5.0),
        min_speed_mm_s=t.number("min_speed_mm_s", low=10, high=20_000),
        max_speed_mm_s=t.number("max_speed_mm_s", above=0, high=20_000),
    )
    t.done()
    try:
        planner.check_limits(limits)
    except PlanError as exc:
        raise _located(exc, f"in [plan_limits] of {t.source}") from exc
    return limits


def _mark_limits(t: _Table) -> MarkLimits:
    limits = MarkLimits(
        max_power_pct=t.number("max_power_pct", above=0, high=100),
        max_seconds=t.number("max_seconds", above=0, high=3600),
    )
    t.done()
    return limits


def _gate(t: _Table, gate_config: type[GateConfig], mode: Mode) -> GateConfig:
    """The gate's settings. In hardware mode also the limits that keep a safety rule on
    (interlock D8). ``auto_arm`` and ``auto_preview`` are optional for compatibility with
    older station.toml files (defaulting to false when omitted)."""
    from laserstation.interlock import check_hardware_limits  # noqa: PLC0415  (see the top)

    values: dict[str, object] = {key: t.number(key, low=0) for key in _GATE_KEYS}
    present = t.keys()
    if "auto_arm" in present:
        values["auto_arm"] = t.boolean("auto_arm")
    if "auto_preview" in present:
        values["auto_preview"] = t.boolean("auto_preview")
    t.done()
    try:
        gate = gate_config(**values)  # type: ignore[arg-type]
        if mode == "hardware":
            check_hardware_limits(gate)
    except ConfigError as exc:
        raise _located(exc, f"in [gate] of {t.source}") from exc
    return gate


def _pedal(
    t: _Table,
    controller: ControllerSettings,
    pedal_config: type[PedalConfig],
    gate: GateConfig,
    stall_limit_s: float,
) -> PedalConfig | None:
    """The pedal, or None while its bit, level or resting word is unknown. The timing is
    checked against the floors either way, and against two settings of other tables, in
    every mode (whether or not the pedal is known yet): the gate's ``release_window_s`` must
    end before a foot kept down reads as stuck (``check_release_window``: less than
    ``stuck_s - hold_s``), and the link's ``controller.stall_limit_s`` must be above
    ``debounce_s``, or an ordinary gap between two pedal readings would count as a stall."""
    from laserstation.interlock import check_release_window  # noqa: PLC0415  (see the top)

    timing: dict[str, float | int] = {"check_mask": t.integer("check_mask", 0, WORD)}
    for key in _PEDAL_SECONDS:
        timing[key] = t.number(key, above=0)
    timing["max_glitches_per_minute"] = t.integer("max_glitches_per_minute", 0, 1000)
    t.done()

    known = (controller.pedal_bit, controller.pedal_pressed_level, controller.idle_input_word)
    wiring = known if None not in known else None
    probe = wiring or (
        SIMULATED_PEDAL_BIT,
        SIMULATED_PEDAL_PRESSED_LEVEL,
        SIMULATED_IDLE_INPUT_WORD,
    )
    bit, level, idle = probe
    try:
        pedal = pedal_config(bit=bit, pressed_level=level, idle_word=idle, **timing)  # type: ignore[arg-type]
    except ConfigError as exc:
        raise _located(exc, f"from [controller] and [pedal] of {t.source}") from exc
    try:
        check_release_window(gate, hold_s=pedal.hold_s, stuck_s=pedal.stuck_s)
    except ConfigError as exc:
        raise _located(exc, f"from [gate] and [pedal] of {t.source}") from exc
    if not stall_limit_s > pedal.debounce_s:
        raise ConfigError(
            f"The setting controller.stall_limit_s in {t.source} must be above "
            f"pedal.debounce_s ({pedal.debounce_s:g} s): a shorter one calls an ordinary gap "
            "between two pedal readings a stall."
        )
    return pedal if wiring is not None else None


def _materials(t: _Table, limits: PlanLimits, planner: ModuleType) -> Mapping[str, MaterialProfile]:
    names = t.keys()
    if not names:
        raise ConfigError(f"The table [materials] in {t.source} must hold at least one material.")
    profiles: dict[str, MaterialProfile] = {}
    for name in names:
        if _MATERIAL.fullmatch(name) is None:
            raise t.fail(name, "is not a material name: use 1 to 40 of a-z, 0-9 and '-'")
        profiles[name] = _material(t.table(name), name, limits, planner)
    t.done()
    return MappingProxyType(profiles)


def _material(t: _Table, name: str, limits: PlanLimits, planner: ModuleType) -> MaterialProfile:
    display_name = t.text("display_name", _PLAIN_40, "must be 1 to 40 plain characters")
    lamp = t.choice("lamp", ("gold", "black"))
    led_rgb = t.numbers("led_rgb", 3, low=0, high=1)
    calibrated = t.boolean("calibrated")
    note = t.text("calibration_note", _PLAIN_500, "must be at most 500 plain characters")
    items = t.raw("passes")
    if type(items) is not list or not 1 <= len(items) <= MAX_PASSES:
        raise t.fail("passes", f"must be 1 to {MAX_PASSES} [[{t.key('passes')}]] tables")
    passes = tuple(
        _pass(_Table(item, f"{t.key('passes')}[{index}]", t.source), name, limits, planner)
        for index, item in enumerate(items, start=1)
    )
    t.done()
    if len(passes) > 1:
        total = math.fsum(planner.pass_dose(spec, limits) for spec in passes)
        if not total <= limits.max_dose_j_mm2:
            raise ConfigError(
                f"Together the passes of the material {name} in {t.source} would put up to "
                f"{total:.3g} J per square millimetre into the part, above "
                f"plan_limits.max_dose_j_mm2 of {limits.max_dose_j_mm2:g}."
            )
    return MaterialProfile(
        name=name,
        display_name=display_name,
        lamp=lamp,
        led_rgb=led_rgb,  # type: ignore[arg-type]
        calibrated=calibrated,
        passes=passes,
        calibration_note=note,
    )


def _pass(t: _Table, material: str, limits: PlanLimits, planner: ModuleType) -> PassSpec:
    name = t.text("name", _PASS_NAME, "must be 1 to 40 letters, digits, spaces, '_' or '-'")
    kind = t.choice("kind", ("hatch", "contour"))
    params = LaserParams(
        power_pct=t.number("power_pct", above=0, high=100),
        speed_mm_s=t.number("speed_mm_s", above=0),
        frequency_khz=t.number("frequency_khz", above=0),
    )
    if kind == "hatch":
        spec = PassSpec(
            name=name,
            kind="hatch",
            params=params,
            line_spacing_mm=t.number("line_spacing_mm", above=0),
            angle_deg=t.number("angle_deg", low=-360, high=360),
            bidirectional=t.boolean("bidirectional"),
        )
    else:
        present = t.keys()
        for hatch_key in ("line_spacing_mm", "angle_deg", "bidirectional"):
            if hatch_key in present:
                raise t.fail(hatch_key, "applies only to a hatch pass")
        spec = PassSpec(name=name, kind="contour", params=params)
    t.done()
    try:
        planner.check_pass(spec, limits, f"Pass {name!r} of the material {material!r}")
    except PlanError as exc:
        raise _located(exc, f"in {t.source}") from exc
    return spec


def _indicator(t: _Table) -> IndicatorSettings:
    kind: IndicatorKind = t.choice("kind", INDICATOR_KINDS)  # type: ignore[assignment]

    onboard_table = t.table("onboard")
    onboard = OnboardLampSettings(led_dir=onboard_table.path("led_dir"))
    onboard_table.done()

    four = t.table("four_lamps")
    low, high = GPIO_PINS
    four_lamps = FourLampSettings(
        gold_pin=four.integer("gold_pin", low, high),
        black_pin=four.integer("black_pin", low, high),
        laser_pin=four.integer("laser_pin", low, high),
        ok_pin=four.integer("ok_pin", low, high),
        buzzer_pin=four.pin_or_none("buzzer_pin"),
        active_high=four.boolean("active_high"),
    )
    four.done()
    _distinct_pins(four, four_lamps)

    rgb_table = t.table("rgb")
    rgb = RgbLampSettings(
        red_pin=rgb_table.integer("red_pin", low, high),
        green_pin=rgb_table.integer("green_pin", low, high),
        blue_pin=rgb_table.integer("blue_pin", low, high),
        common_anode=rgb_table.boolean("common_anode"),
        buzzer_pin=rgb_table.pin_or_none("buzzer_pin"),
    )
    rgb_table.done()
    _distinct_pins(rgb_table, rgb)

    t.done()
    return IndicatorSettings(kind=kind, onboard=onboard, four_lamps=four_lamps, rgb=rgb)


def _distinct_pins(
    t: _Table, settings: FourLampSettings | RgbLampSettings | St7789Settings | ButtonSettings
) -> None:
    seen: dict[int, str] = {}
    for key, value in vars(settings).items():
        if not key.endswith("_pin") or value is None:
            continue
        if value in seen:
            raise ConfigError(
                f"The settings {t.key(seen[value])} and {t.key(key)} in {t.source} name the "
                f"same pin, {value}."
            )
        seen[value] = key


def _display(t: _Table) -> DisplaySettings:
    kind = t.choice("kind", DISPLAY_KINDS)
    png_path = t.path("png_path")
    framebuffer_device = t.path("framebuffer_device")
    st7789 = _st7789(t.table("st7789"))
    t.done()
    return DisplaySettings(
        kind=kind,  # type: ignore[arg-type]
        png_path=png_path,
        framebuffer_device=framebuffer_device,
        st7789=st7789,
    )


def _st7789(t: _Table) -> St7789Settings:
    low, high = GPIO_PINS
    rotation = t.raw("rotation")
    if type(rotation) is not int or rotation not in ST7789_ROTATIONS:
        raise t.fail("rotation", "must be 0, 90, 180 or 270")
    settings = St7789Settings(
        spi_bus=t.integer("spi_bus", 0, 6),
        spi_device=t.integer("spi_device", 0, 2),
        dc_pin=t.integer("dc_pin", low, high),
        backlight_pin=t.pin_or_none("backlight_pin"),
        reset_pin=t.pin_or_none("reset_pin"),
        rotation=rotation,
        speed_hz=t.integer("speed_hz", *SPI_SPEED_HZ),
        backlight_timeout_s=t.number("backlight_timeout_s", low=0, high=86_400),
        backlight_idle=t.number("backlight_idle", low=0, high=1),
    )
    t.done()
    _distinct_pins(t, settings)
    if settings.spi_bus == 0:
        for key in ("dc_pin", "backlight_pin", "reset_pin"):
            if getattr(settings, key) in SPI0_PINS:
                raise t.fail(key, "names one of SPI0's own pins (GPIO7 to GPIO11)")
    return settings


def _buttons(t: _Table) -> ButtonSettings:
    low, high = GPIO_PINS
    buttons = ButtonSettings(
        kind=t.choice("kind", BUTTONS_KINDS),  # type: ignore[arg-type]
        a_pin=t.integer("a_pin", low, high),
        b_pin=t.integer("b_pin", low, high),
    )
    t.done()
    _distinct_pins(t, buttons)
    return buttons


def _check_shared_pins(
    indicator: IndicatorSettings, display: DisplaySettings, buttons: ButtonSettings, source: str
) -> None:
    """The lamps, the screen and the buttons that are chosen may not share a pin, and with
    the Mini PiTFT on SPI0 none of them may be one of SPI0's own pins: gpiozero would make
    CE0 an input, and the panel would stop listening."""
    used: list[tuple[str, int]] = []
    if indicator.kind in ("four_lamps", "rgb"):
        lamps = indicator.four_lamps if indicator.kind == "four_lamps" else indicator.rgb
        used += [(f"indicator.{indicator.kind}.{k}", v) for k, v in vars(lamps).items()]
    if buttons.kind != "none":
        used += [(f"buttons.{k}", v) for k, v in vars(buttons).items()]
    on_spi0 = display.kind == "st7789" and display.st7789.spi_bus == 0
    for key, value in used:
        if on_spi0 and key.endswith("_pin") and value in SPI0_PINS:
            raise ConfigError(
                f"The setting {key} in {source} names GPIO{value}, one of SPI0's own pins "
                "(GPIO7 to GPIO11), which the screen uses."
            )
    if display.kind == "st7789":
        used += [(f"display.st7789.{k}", v) for k, v in vars(display.st7789).items()]
    seen: dict[int, str] = {}
    for key, value in used:
        if not key.endswith("_pin") or value is None:
            continue
        if value in seen:
            raise ConfigError(
                f"The settings {seen[value]} and {key} in {source} name the same pin, {value}."
            )
        seen[value] = key


# --------------------------------------------------------------------- commissioning


def commissioning_problem(config: StationConfig) -> str | None:
    """Why the station must not open the controller in hardware mode, in one sentence, or
    None when it may. The same rules as the file loader, checked again on the configuration
    itself, so a ``StationConfig`` made any other way is held to them too."""
    if not config.commissioned:
        return "The station has not been set up for this laser yet."
    try:
        _check_commissioned(
            config.controller,
            config.field,
            allow_no_correction=config.allow_no_correction,
            mark_button=config.mark_button,
            replays=config.replays_by_itself,
            source=config.source,
        )
    except ConfigError as error:
        return str(error)
    if config.pedal is None:
        return "The station has not been set up for this laser yet: the pedal is not learned."
    return None


def _check_commissioned(
    controller: ControllerSettings,
    field: FieldCalibration,
    *,
    allow_no_correction: bool,
    mark_button: str,
    replays: str,
    source: str,
) -> None:
    """What hardware mode with ``commissioned = true`` needs (station.md and the addendum)."""
    learned = (
        ("pedal_bit", controller.pedal_bit),
        ("pedal_pressed_level", controller.pedal_pressed_level),
        ("idle_input_word", controller.idle_input_word),
        ("board_serial", controller.board_serial),
    )
    for key, value in learned:
        if value is None:
            raise ConfigError(
                f"Hardware mode with commissioned = true needs controller.{key} in {source}, "
                'which still says "unknown"; doctor pedal-learn prints it.'
            )
    if field.cor_file is None and not allow_no_correction:
        raise ConfigError(
            f"Hardware mode with commissioned = true needs field.cor_file and field.cor_sha256 "
            f"in {source}, or allow_no_correction = true if the machine has no correction file."
        )
    if mark_button == "unknown":
        raise ConfigError(
            f"Hardware mode with commissioned = true needs mark_button in {source} to say what "
            'was done about the Mark button on the head, not "unknown".'
        )
    if replays == "yes":
        raise ConfigError(
            f'The setting replays_by_itself in {source} says "yes": the controller replays '
            "lists by itself, so the pedal must be rewired before the station may mark."
        )
    if replays != "no":
        raise ConfigError(
            f'Hardware mode with commissioned = true needs replays_by_itself = "no" in {source}, '
            'from doctor remark-test; it still says "unknown".'
        )
