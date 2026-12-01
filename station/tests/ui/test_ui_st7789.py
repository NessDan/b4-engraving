"""St7789Display: the Mini PiTFT's panel, driven over spidev, against a recording fake SPI.

The fake SPI records every transfer with the level of the data/command pin at that moment, so
the tests read back what the controller would have been told: a command byte with D/C low,
its parameters and the pixels with D/C high. The pins are gpiozero's mock pins. The driver
runs its own thread, so the tests wait (briefly) for it.
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable, Iterator
from typing import Any

import pytest
from gpiozero.pins.mock import MockFactory, MockPWMPin
from PIL import Image

from laserstation.errors import ConfigError
from laserstation.ui.display import (
    ST7789_ROTATIONS,
    Display,
    St7789Display,
    rgb565,
)

DC, BACKLIGHT, RESET = 25, 22, 27
LOGGER = "laserstation.ui.display"
SWRESET, SLPIN, SLPOUT, NORON, INVON = 0x01, 0x10, 0x11, 0x13, 0x21
DISPOFF, DISPON, CASET, RASET, RAMWR, MADCTL, COLMOD = 0x28, 0x29, 0x2A, 0x2B, 0x2C, 0x36, 0x3A


class RecordingSpi:
    """Stands in for ``spidev.SpiDev``: keeps (data/command level, bytes) for each transfer."""

    def __init__(self, dc_level: Callable[[], bool]) -> None:
        self.dc_level = dc_level
        self.writes: list[tuple[bool, bytes]] = []
        self.max_speed_hz = 0
        self.mode = -1
        self.closed = False
        self.lock = threading.Lock()

    def writebytes2(self, data: Any) -> None:
        with self.lock:
            self.writes.append((self.dc_level(), bytes(data)))

    def close(self) -> None:
        self.closed = True

    def commands(self) -> list[tuple[int, bytes]]:
        """The transfers as (command, everything sent with D/C high after it)."""
        with self.lock:
            writes = list(self.writes)
        out: list[tuple[int, bytes]] = []
        for is_data, data in writes:
            if is_data:
                assert out, "data before any command"
                out[-1] = (out[-1][0], out[-1][1] + data)
            else:
                assert len(data) == 1, "a command is one byte"
                out.append((data[0], b""))
        return out


class FailingSpi(RecordingSpi):
    """Every transfer raises, like a panel whose cable came loose."""

    def writebytes2(self, data: Any) -> None:
        raise OSError(5, "Input/output error")


class BlockingSpi(RecordingSpi):
    """Transfers wait until ``release`` is set, like an SD card stall holding the bus."""

    def __init__(self, dc_level: Callable[[], bool]) -> None:
        super().__init__(dc_level)
        self.release = threading.Event()
        self.blocked = threading.Event()

    def writebytes2(self, data: Any) -> None:
        self.blocked.set()
        self.release.wait(10)
        super().writebytes2(data)


class GateSpi(RecordingSpi):
    """Transfers pass while ``open`` is set and wait while it is clear, like a bus that
    hangs in the middle of the station's life."""

    def __init__(self, dc_level: Callable[[], bool]) -> None:
        super().__init__(dc_level)
        self.open = threading.Event()
        self.open.set()
        self.blocked = threading.Event()

    def writebytes2(self, data: Any) -> None:
        if not self.open.is_set():
            self.blocked.set()
            self.open.wait(10)
        super().writebytes2(data)


class FailOnceSpi(RecordingSpi):
    """When ``fail_next_pixels`` is set, the next block of pixels fails once, like a glitch on
    the cable."""

    def __init__(self, dc_level: Callable[[], bool]) -> None:
        super().__init__(dc_level)
        self.fail_next_pixels = False

    def writebytes2(self, data: Any) -> None:
        if self.fail_next_pixels and self.dc_level() and len(data) > 100:
            self.fail_next_pixels = False
            raise OSError(5, "Input/output error")
        super().writebytes2(data)


def wait_until(condition: Callable[[], bool], timeout: float = 3.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.005)
    return condition()


class FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def factory() -> MockFactory:
    return MockFactory(pin_class=MockPWMPin)


def make(
    factory: MockFactory,
    spi_class: type[RecordingSpi] = RecordingSpi,
    **settings: Any,
) -> tuple[St7789Display, RecordingSpi]:
    spi = spi_class(lambda: bool(factory.pin(DC).state))
    options: dict[str, Any] = {
        "dc_pin": DC,
        "backlight_pin": BACKLIGHT,
        "reset_pin": None,
        "rotation": 90,
        "speed_hz": 16_000_000,
        "backlight_timeout_s": 300.0,
        "backlight_idle": 0.2,
        "spi": spi,
        "pin_factory": factory,
        "sleep": lambda _s: None,
        "max_transfer": 4096,
    }
    options.update(settings)
    return St7789Display(**options), spi


@pytest.fixture
def panel(factory: MockFactory) -> Iterator[tuple[St7789Display, RecordingSpi]]:
    display, spi = make(factory)
    yield display, spi
    display.close()


def solid(size: tuple[int, int], rgb: tuple[int, int, int]) -> Image.Image:
    return Image.new("RGB", size, rgb)


def frame_writes(spi: RecordingSpi) -> list[tuple[int, bytes]]:
    """Every RAMWR with its pixels, in order."""
    return [(cmd, data) for cmd, data in spi.commands() if cmd == RAMWR]


# ------------------------------------------------------------------------------ basics


def test_it_is_a_display(panel: tuple[St7789Display, RecordingSpi]) -> None:
    display, _spi = panel
    assert isinstance(display, Display)


def test_rgb565_is_red_in_the_top_five_bits_sent_high_byte_first() -> None:
    picture = Image.new("RGB", (4, 1))
    picture.putdata([(255, 0, 0), (0, 255, 0), (0, 0, 255), (255, 255, 255)])
    assert rgb565(picture) == bytes([0xF8, 0x00, 0x07, 0xE0, 0x00, 0x1F, 0xFF, 0xFF])


def test_rgb565_drops_the_low_bits_of_each_colour() -> None:
    picture = Image.new("RGB", (1, 1), (0b10101111, 0b11001111, 0b01011111))
    value = (0b10101 << 11) | (0b110011 << 5) | 0b01011
    assert rgb565(picture) == value.to_bytes(2, "big")


def test_the_spi_bus_is_set_to_mode_0_at_the_asked_speed(
    panel: tuple[St7789Display, RecordingSpi],
) -> None:
    _display, spi = panel
    assert spi.max_speed_hz == 16_000_000
    assert spi.mode == 0


# ------------------------------------------------------------------------------- init


def test_the_init_sequence_follows_the_datasheet(factory: MockFactory) -> None:
    display, spi = make(factory, rotation=90)
    try:
        assert wait_until(lambda: display.healthy)
        sent = spi.commands()
    finally:
        display.close()
    names = [cmd for cmd, _ in sent]
    first = names[:5]
    assert first == [SWRESET, SLPOUT, COLMOD, MADCTL, INVON]
    assert sent[2] == (COLMOD, b"\x55")  # 16 bits a pixel, RGB565
    assert sent[3] == (MADCTL, b"\x60")
    assert names[5] == NORON
    # The memory is cleared to black before the display is switched on.
    on = names.index(DISPON)
    clear = [data for cmd, data in sent[:on] if cmd == RAMWR]
    assert clear == [bytes(240 * 135 * 2)]


def test_a_reset_pin_is_pulsed_low_before_the_init(factory: MockFactory) -> None:
    display, _spi = make(factory, reset_pin=RESET)
    try:
        assert wait_until(lambda: display.healthy)
        states = [s.state for s in factory.pin(RESET).states]
    finally:
        display.close()
    assert any(not state for state in states)  # pulsed low
    assert states[-1]  # and left high: the controller runs


def test_the_init_waits_as_the_datasheet_asks(factory: MockFactory) -> None:
    sleeps: list[float] = []
    display, _spi = make(factory, sleep=sleeps.append)
    try:
        assert wait_until(lambda: display.healthy)
    finally:
        display.close()
    assert sleeps[0] >= 0.120  # after SWRESET: 5 ms, 120 ms if it was asleep
    assert sleeps[1] >= 0.120  # after SLPOUT: 5 ms, 120 ms before any SLPIN


# --------------------------------------------------------------------------- rotations


@pytest.mark.parametrize(
    ("rotation", "madctl", "size", "columns", "rows"),
    [
        (0, 0xC0, (135, 240), (53, 187), (40, 279)),
        (90, 0x60, (240, 135), (40, 279), (53, 187)),
        (180, 0x00, (135, 240), (52, 186), (40, 279)),
        (270, 0xA0, (240, 135), (40, 279), (52, 186)),
    ],
)
def test_each_rotation_sets_its_own_madctl_and_window(
    factory: MockFactory,
    rotation: int,
    madctl: int,
    size: tuple[int, int],
    columns: tuple[int, int],
    rows: tuple[int, int],
) -> None:
    display, spi = make(factory, rotation=rotation)
    try:
        assert display.size == size
        assert wait_until(lambda: display.healthy)
        display.show(solid(size, (255, 0, 0)))
        assert wait_until(lambda: len(frame_writes(spi)) >= 2)
        sent = spi.commands()
    finally:
        display.close()
    assert (MADCTL, bytes([madctl])) in sent
    window = [(cmd, data) for cmd, data in sent if cmd in (CASET, RASET)]
    caset = (CASET, columns[0].to_bytes(2, "big") + columns[1].to_bytes(2, "big"))
    raset = (RASET, rows[0].to_bytes(2, "big") + rows[1].to_bytes(2, "big"))
    assert window[-2:] == [caset, raset]
    assert frame_writes(spi)[1] == (RAMWR, b"\xf8\x00" * (size[0] * size[1]))


def test_the_rotation_table_covers_the_panel_inside_the_controllers_memory() -> None:
    for rotation, (madctl, x_offset, y_offset) in ST7789_ROTATIONS.items():
        exchanged = bool(madctl & 0x20)
        width, height = (240, 135) if exchanged else (135, 240)
        assert rotation in (0, 90, 180, 270)
        # Memory is 240 columns by 320 rows; with rows and columns exchanged, x runs along rows.
        assert x_offset + width <= (320 if exchanged else 240)
        assert y_offset + height <= (240 if exchanged else 320)


def test_a_rotation_that_is_not_a_quarter_turn_is_a_config_error(factory: MockFactory) -> None:
    with pytest.raises(ConfigError, match="rotation"):
        make(factory, rotation=45)


# ------------------------------------------------------------------------------ frames


def test_a_frame_is_one_window_write_in_transfers_spidev_can_take(factory: MockFactory) -> None:
    display, spi = make(factory, max_transfer=4096)
    try:
        assert wait_until(lambda: display.healthy)
        start = len(spi.writes)
        display.show(solid((240, 135), (0, 0, 255)))
        assert wait_until(lambda: len(frame_writes(spi)) >= 2)
        writes = spi.writes[start:]
    finally:
        display.close()
    commands = [data[0] for is_data, data in writes if not is_data]
    assert commands == [CASET, RASET, RAMWR]
    pixels = [data for is_data, data in writes[5:]]
    assert all(is_data for is_data, _data in writes[5:])
    assert all(len(chunk) <= 4096 for chunk in pixels)
    assert b"".join(pixels) == b"\x00\x1f" * (240 * 135)


def test_the_transfer_size_follows_what_the_system_allows(factory: MockFactory) -> None:
    display, spi = make(factory, max_transfer=65536)
    try:
        assert wait_until(lambda: display.healthy)
        display.show(solid((240, 135), (255, 255, 255)))
        assert wait_until(lambda: len(frame_writes(spi)) >= 2)
    finally:
        display.close()
    assert max(len(data) for is_data, data in spi.writes if is_data) == 240 * 135 * 2


def test_a_frame_of_another_size_is_fitted_onto_the_panel(factory: MockFactory) -> None:
    display, spi = make(factory)
    try:
        assert wait_until(lambda: display.healthy)
        display.show(solid((480, 320), (255, 255, 255)))
        assert wait_until(lambda: len(frame_writes(spi)) >= 2)
    finally:
        display.close()
    _cmd, pixels = frame_writes(spi)[1]
    assert len(pixels) == 240 * 135 * 2
    assert b"\xff\xff" in pixels
    assert pixels[:2] == b"\x00\x00"  # black bars at the sides: 480 x 320 is not 240 x 135's shape


def test_the_same_frame_is_not_sent_twice(factory: MockFactory) -> None:
    display, spi = make(factory)
    try:
        assert wait_until(lambda: display.healthy)
        for _ in range(3):
            display.show(solid((240, 135), (0, 255, 0)))
            time.sleep(0.05)
        display.show(solid((240, 135), (255, 0, 0)))
        assert wait_until(lambda: len(frame_writes(spi)) >= 3)
        time.sleep(0.1)
    finally:
        display.close()
    shown = [data[:2] for _cmd, data in frame_writes(spi)]
    assert shown[:3] == [b"\x00\x00", b"\x07\xe0", b"\xf8\x00"]


def test_show_returns_at_once_while_a_transfer_blocks(factory: MockFactory) -> None:
    display, spi = make(factory, spi_class=BlockingSpi)
    assert isinstance(spi, BlockingSpi)
    try:
        assert wait_until(spi.blocked.is_set)
        started = time.monotonic()
        for value in range(50):
            display.show(solid((240, 135), (value, 0, 0)))
        took = time.monotonic() - started
        assert took < 0.5
        spi.release.set()
        last = solid((240, 135), (0, 0, 255))
        display.show(last)
        assert wait_until(lambda: any(d[:2] == b"\x00\x1f" for _c, d in frame_writes(spi)))
    finally:
        spi.release.set()
        display.close()
    # Only the newest frame matters: the 50 in between are never all sent.
    assert len(frame_writes(spi)) < 10


def test_a_transfer_that_hangs_makes_the_display_unhealthy(factory: MockFactory) -> None:
    display, spi = make(factory, spi_class=BlockingSpi)
    assert isinstance(spi, BlockingSpi)
    try:
        assert wait_until(spi.blocked.is_set)
        display.HANG_S = 0.1  # type: ignore[misc]
        time.sleep(0.2)
        assert not display.healthy
    finally:
        spi.release.set()
        display.close()


def test_a_transfer_that_hangs_switches_the_backlight_off_until_it_returns(
    factory: MockFactory,
) -> None:
    """A hang must not leave the old picture lit: the caller's next frame finds it."""
    display, spi = make(factory, spi_class=GateSpi)
    assert isinstance(spi, GateSpi)
    try:
        display.show(solid((240, 135), (10, 10, 10)))
        assert wait_until(lambda: backlight(factory) == 1.0)
        display.HANG_S = 0.1  # type: ignore[misc]
        spi.open.clear()
        display.show(solid((240, 135), (20, 20, 20)))
        assert wait_until(spi.blocked.is_set)
        time.sleep(0.2)
        display.show(solid((240, 135), (30, 30, 30)))
        assert backlight(factory) == 0.0
        assert not display.healthy
        spi.open.set()
        assert wait_until(lambda: backlight(factory) == 1.0)
    finally:
        spi.open.set()
        display.close()


def test_the_backlight_goes_off_when_no_new_frame_comes(factory: MockFactory) -> None:
    """The station sends a frame at least every 5 s; silence means its feeder stopped, and
    the last picture must not stay lit."""
    clock = FakeClock()
    display, _spi = make(factory, clock=clock, stale_after_s=15.0)
    try:
        display.show(solid((240, 135), (10, 10, 10)))
        assert wait_until(lambda: backlight(factory) == 1.0)
        clock.now += 14
        time.sleep(0.4)
        assert backlight(factory) == 1.0
        clock.now += 2
        assert wait_until(lambda: backlight(factory) == 0.0)
        display.show(solid((240, 135), (10, 10, 10)))  # the same picture, but fed again
        assert wait_until(lambda: backlight(factory) == 1.0)
    finally:
        display.close()


def test_a_frame_that_cannot_be_converted_switches_the_backlight_off(factory: MockFactory) -> None:
    display, _spi = make(factory)
    try:
        display.show(solid((240, 135), (10, 10, 10)))
        assert wait_until(lambda: backlight(factory) == 1.0)
        display.show("not a picture")  # type: ignore[arg-type]
        assert wait_until(lambda: backlight(factory) == 0.0)
        display.show(solid((240, 135), (10, 10, 10)))
        assert wait_until(lambda: backlight(factory) == 1.0)
    finally:
        display.close()


def test_go_dark_switches_the_backlight_off_at_once_and_for_good(factory: MockFactory) -> None:
    """For a process about to end without close(): no SPI needed, from any thread."""
    display, spi = make(factory, spi_class=GateSpi)
    assert isinstance(spi, GateSpi)
    try:
        display.show(solid((240, 135), (10, 10, 10)))
        assert wait_until(lambda: backlight(factory) == 1.0)
        spi.open.clear()  # the bus is stuck: going dark must not need it
        display.show(solid((240, 135), (20, 20, 20)))
        assert wait_until(spi.blocked.is_set)
        display.go_dark()
        assert backlight(factory) == 0.0
        spi.open.set()
        display.show(solid((240, 135), (30, 30, 30)))
        time.sleep(0.4)
        assert backlight(factory) == 0.0
    finally:
        spi.open.set()
        display.close()


def test_after_a_failed_write_the_waiting_frame_is_drawn_once_the_panel_is_back(
    factory: MockFactory,
) -> None:
    clock = FakeClock()
    display, spi = make(factory, spi_class=FailOnceSpi, clock=clock)
    assert isinstance(spi, FailOnceSpi)
    try:
        assert wait_until(lambda: display.healthy)
        spi.fail_next_pixels = True
        display.show(solid((240, 135), (255, 0, 0)))
        assert wait_until(lambda: not display.healthy)
        clock.now += display.RETRY_S + 0.1
        # No new show(): the red frame comes back by itself once the panel is started again.
        assert wait_until(lambda: any(d[:2] == b"\xf8\x00" for _c, d in frame_writes(spi)))
        assert wait_until(lambda: display.healthy)
        assert backlight(factory) == 1.0
    finally:
        display.close()


def test_the_panel_is_set_up_again_and_its_frame_resent_every_minute(
    factory: MockFactory,
) -> None:
    """A panel that lost its settings or its picture (a loose board, a static spark) is
    right again within a minute, even when nothing on the screen changes."""
    clock = FakeClock()
    display, spi = make(factory, clock=clock)
    try:
        display.show(solid((240, 135), (255, 0, 0)))
        assert wait_until(lambda: len(frame_writes(spi)) >= 2)
        assert wait_until(lambda: backlight(factory) == 1.0)
        count = len(spi.commands())
        clock.now += display.REFRESH_S + 1
        assert wait_until(lambda: DISPON in [cmd for cmd, _ in spi.commands()[count:]])
        again = spi.commands()[count:]
    finally:
        display.close()
    names = [cmd for cmd, _ in again]
    assert SWRESET not in names  # nothing visible: no reset and no clearing to black
    for command in (SLPOUT, COLMOD, MADCTL, INVON, NORON, DISPON):
        assert command in names, hex(command)
    assert (MADCTL, b"\x60") in again
    assert [data for cmd, data in again if cmd == RAMWR] == [b"\xf8\x00" * (240 * 135)]


def test_an_spi_error_is_logged_once_never_raised(
    factory: MockFactory, caplog: pytest.LogCaptureFixture
) -> None:
    clock = FakeClock()
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        display, _spi = make(factory, spi_class=FailingSpi, clock=clock)
        try:
            for step in range(20):
                display.show(solid((240, 135), (step, step, step)))
                clock.now += 10  # past every retry
                time.sleep(0.02)
            assert not display.healthy
        finally:
            display.close()
    warnings = [r for r in caplog.records if r.name == LOGGER and r.levelno >= logging.WARNING]
    assert len(warnings) == 1, [r.getMessage() for r in warnings]


def test_a_frame_that_cannot_be_converted_is_logged_once(
    panel: tuple[St7789Display, RecordingSpi], caplog: pytest.LogCaptureFixture
) -> None:
    display, _spi = panel
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        for _ in range(3):
            display.show("not a picture")  # type: ignore[arg-type]
            time.sleep(0.05)
    assert len([r for r in caplog.records if r.name == LOGGER]) == 1


def test_a_missing_spi_device_is_a_config_error_and_frees_the_pins(factory: MockFactory) -> None:
    def no_spi(bus: int, device: int) -> object:
        raise FileNotFoundError(f"/dev/spidev{bus}.{device}")

    with pytest.raises(ConfigError, match=r"spidev0\.0"):
        St7789Display(dc_pin=DC, backlight_pin=BACKLIGHT, pin_factory=factory, open_spi=no_spi)
    # The pins are free again: they can be claimed at once.
    display, _spi = make(factory)
    display.close()


def test_tests_may_never_open_the_real_spi_device(factory: MockFactory) -> None:
    with pytest.raises(ConfigError, match="real SPI"):
        St7789Display(dc_pin=DC, backlight_pin=BACKLIGHT, pin_factory=factory)


# ---------------------------------------------------------------------------- backlight


def backlight(factory: MockFactory) -> float:
    return float(factory.pin(BACKLIGHT).state)


def test_the_backlight_comes_on_with_the_first_frame_and_dims_when_quiet(
    factory: MockFactory,
) -> None:
    clock = FakeClock()
    display, _spi = make(factory, clock=clock, backlight_timeout_s=60.0, backlight_idle=0.2)
    try:
        assert backlight(factory) == 0.0
        display.show(solid((240, 135), (10, 10, 10)))
        assert wait_until(lambda: backlight(factory) == 1.0)
        clock.now += 61
        display.show(solid((240, 135), (10, 10, 10)))  # the same picture: nothing changed
        assert wait_until(lambda: backlight(factory) == pytest.approx(0.2))
        display.show(solid((240, 135), (20, 20, 20)))  # a change wakes it
        assert wait_until(lambda: backlight(factory) == 1.0)
        clock.now += 61
        assert wait_until(lambda: backlight(factory) == pytest.approx(0.2))
        display.wake()  # a button press
        assert wait_until(lambda: backlight(factory) == 1.0)
    finally:
        display.close()


def test_the_backlight_can_switch_off_when_quiet(factory: MockFactory) -> None:
    clock = FakeClock()
    display, _spi = make(factory, clock=clock, backlight_timeout_s=30.0, backlight_idle=0.0)
    try:
        display.show(solid((240, 135), (10, 10, 10)))
        assert wait_until(lambda: backlight(factory) == 1.0)
        clock.now += 31
        assert wait_until(lambda: backlight(factory) == 0.0)
    finally:
        display.close()


def test_stay_lit_keeps_the_backlight_bright_however_long_nothing_changes(
    factory: MockFactory,
) -> None:
    """Added 2026-11-18: while the pedal is live, during the hold and while the laser fires,
    the screen is the only indicator and must not dim, whatever the idle timeout says."""
    clock = FakeClock()
    display, _spi = make(factory, clock=clock, backlight_timeout_s=30.0, backlight_idle=0.0)
    try:
        page = solid((240, 135), (10, 10, 10))
        display.show(page)
        assert wait_until(lambda: backlight(factory) == 1.0)
        display.stay_lit(True)
        clock.now += 10_000
        display.show(page)  # the feeder sends the same page again and again
        time.sleep(0.4)
        assert backlight(factory) == 1.0
        display.stay_lit(False)  # calm again: the idle timeout counts as before
        assert wait_until(lambda: backlight(factory) == 0.0)
    finally:
        display.close()


def test_stay_lit_never_keeps_an_old_or_bad_picture_lit(factory: MockFactory) -> None:
    """Only the idle timeout is suspended: a silent feeder, an unconvertible frame and
    go_dark still switch the backlight off."""
    clock = FakeClock()
    display, _spi = make(factory, clock=clock, stale_after_s=15.0)
    try:
        page = solid((240, 135), (10, 10, 10))
        display.show(page)
        assert wait_until(lambda: backlight(factory) == 1.0)
        display.stay_lit(True)
        clock.now += 16  # no frame since: the feeder has stopped
        assert wait_until(lambda: backlight(factory) == 0.0)
        display.show(page)
        assert wait_until(lambda: backlight(factory) == 1.0)
        display.show("not a picture")  # type: ignore[arg-type]
        assert wait_until(lambda: backlight(factory) == 0.0)
        display.show(page)
        assert wait_until(lambda: backlight(factory) == 1.0)
        display.go_dark()
        display.show(page)
        time.sleep(0.4)
        assert backlight(factory) == 0.0
    finally:
        display.close()


def test_a_backlight_pulled_low_from_outside_is_driven_again_within_a_second(
    factory: MockFactory,
) -> None:
    """Added 2026-11-18, after review: while ``laserctl rehearse`` holds the screen, each
    failed start of the service runs screenoff, which pulls GPIO22 low with pinctrl. The
    panel drives the level it has decided again every REASSERT_S. (Tested against gpiozero's
    mock pins only, not against pinctrl.)"""
    clock = FakeClock()
    display, _spi = make(factory, clock=clock, backlight_timeout_s=0.0, backlight_idle=0.0)
    try:
        display.show(solid((240, 135), (10, 10, 10)))
        assert wait_until(lambda: backlight(factory) == 1.0)
        factory.pin(BACKLIGHT).state = 0  # what pinctrl does from outside
        assert backlight(factory) == 0.0
        clock.now += St7789Display.REASSERT_S + 0.01
        display.show(solid((240, 135), (10, 10, 10)))  # the feeder's next frame, unchanged
        assert wait_until(lambda: backlight(factory) == 1.0)
    finally:
        display.close()


def test_driving_again_never_lights_a_dark_panel(factory: MockFactory) -> None:
    """Only the level just decided is driven again: after go_dark it stays off."""
    clock = FakeClock()
    display, _spi = make(factory, clock=clock, backlight_timeout_s=0.0, backlight_idle=0.0)
    try:
        display.show(solid((240, 135), (10, 10, 10)))
        assert wait_until(lambda: backlight(factory) == 1.0)
        display.go_dark()
        for _ in range(4):
            clock.now += St7789Display.REASSERT_S + 0.01
            display.show(solid((240, 135), (10, 10, 10)))
            time.sleep(0.3)
            assert backlight(factory) == 0.0
    finally:
        display.close()


def test_showing_and_healthy_say_whether_the_screen_can_be_relied_on(
    factory: MockFactory,
) -> None:
    """For the screen's part in arming (2026-11-18): showing after the first frame, not after
    a frame that cannot be converted, a silent feeder or go_dark; a dim backlight is still
    showing. healthy is False after go_dark too."""
    clock = FakeClock()
    display, _spi = make(
        factory, clock=clock, backlight_timeout_s=30.0, backlight_idle=0.0, stale_after_s=15.0
    )
    try:
        assert not display.showing
        display.show(solid((240, 135), (10, 10, 10)))
        assert wait_until(lambda: display.showing and display.healthy)
        clock.now += 31  # dimmed for want of a change: still showing
        display.show(solid((240, 135), (10, 10, 10)))
        assert wait_until(lambda: backlight(factory) == 0.0)
        assert display.showing
        clock.now += 16  # no frame since: the feeder has stopped
        assert not display.showing
        display.show(solid((240, 135), (10, 10, 10)))
        assert display.showing
        display.show("not a picture")  # type: ignore[arg-type]
        assert wait_until(lambda: not display.showing)
        display.show(solid((240, 135), (10, 10, 10)))
        assert wait_until(lambda: display.showing)
        display.go_dark()
        assert not display.showing
        assert not display.healthy
    finally:
        display.close()


def test_while_told_to_stay_lit_a_short_silence_darkens_the_panel(factory: MockFactory) -> None:
    """M1 of the review of 1289113: a feeder that froze with HOLD up kept it lit for 15 s.
    Given ``stale_live_s``, a silence that long while ``stay_lit`` holds is stale. The feeder
    sends its page again on its beat, the same frame, and that keeps it lit."""
    clock = FakeClock()
    display, _spi = make(factory, clock=clock, stale_after_s=15.0, stale_live_s=1.0)
    try:
        page = solid((240, 135), (10, 10, 10))
        display.show(page)
        assert wait_until(lambda: backlight(factory) == 1.0)
        display.stay_lit(True)
        for _ in range(8):  # the feeder's beat: the same frame every 0.25 s
            clock.now += 0.25
            display.show(page)
            time.sleep(0.03)
            assert backlight(factory) == 1.0
            assert display.showing
        clock.now += 1.1  # silence: the feeder has stopped
        assert wait_until(lambda: backlight(factory) == 0.0)
        assert not display.showing
        display.show(page)
        assert wait_until(lambda: backlight(factory) == 1.0)
        display.stay_lit(False)  # calm again: 15 s
        clock.now += 5.0
        time.sleep(0.4)
        assert backlight(factory) == 1.0
        assert display.showing
    finally:
        display.close()


def test_without_a_live_bound_stay_lit_keeps_the_long_one(factory: MockFactory) -> None:
    """``laserctl rehearse`` builds the panel without ``stale_live_s`` and shows each page for
    seconds: only ``stale_after_s`` applies."""
    clock = FakeClock()
    display, _spi = make(factory, clock=clock, stale_after_s=15.0)
    try:
        display.show(solid((240, 135), (10, 10, 10)))
        assert wait_until(lambda: backlight(factory) == 1.0)
        display.stay_lit(True)
        clock.now += 5.0
        time.sleep(0.4)
        assert backlight(factory) == 1.0
        assert display.showing
    finally:
        display.close()


def test_turning_stay_lit_on_never_darkens_the_page_about_to_be_drawn(
    factory: MockFactory,
) -> None:
    """At arming the feeder tells the panel to stay lit just before it draws the live page,
    and the last calm frame may be seconds old. The live bound counts from that moment."""
    clock = FakeClock()
    display, _spi = make(factory, clock=clock, stale_after_s=15.0, stale_live_s=1.0)
    try:
        display.show(solid((240, 135), (10, 10, 10)))
        assert wait_until(lambda: backlight(factory) == 1.0)
        clock.now += 4.0  # a calm page, 4 s old
        display.stay_lit(True)
        time.sleep(0.4)
        assert backlight(factory) == 1.0
        assert display.showing
        clock.now += 1.1  # and still nothing came
        assert wait_until(lambda: backlight(factory) == 0.0)
    finally:
        display.close()


def test_on_glass_is_the_frame_written_and_lit(factory: MockFactory) -> None:
    """M1: the station's feeder asks the panel which frame it shows, and the laser fires on a
    lift only while that frame is LIFT. It is the frame written, lit: never one still being
    written, nothing while a write has hung past HANG_S, and nothing while the panel is
    dark (a stale picture, a frame that cannot be converted, go_dark, close)."""
    clock = FakeClock()
    display, spi = make(
        factory, spi_class=GateSpi, clock=clock, stale_after_s=15.0, stale_live_s=1.0
    )
    assert isinstance(spi, GateSpi)
    try:
        assert display.on_glass is None  # nothing yet
        hold = solid((240, 135), (10, 10, 10))
        display.show(hold)
        assert wait_until(lambda: display.on_glass is hold)
        spi.open.clear()  # the next write waits
        lift = solid((240, 135), (200, 200, 0))
        display.show(lift)
        assert spi.blocked.wait(3)
        assert display.on_glass is hold  # LIFT is not on the glass yet
        display.HANG_S = 0.1  # type: ignore[misc]
        time.sleep(0.2)
        assert display.on_glass is None  # a write hangs: nothing is sure
        spi.open.set()
        assert wait_until(lambda: display.on_glass is lift)
        again = solid((240, 135), (200, 200, 0))  # the same picture, another object
        display.show(again)
        assert wait_until(lambda: display.on_glass is again)
        display.stay_lit(True)
        clock.now += 1.1  # a silence while lit: stale, dark
        assert display.on_glass is None
        display.show(again)
        assert wait_until(lambda: display.on_glass is again)
        display.show("not a picture")  # type: ignore[arg-type]
        assert wait_until(lambda: display.on_glass is None)
        display.show(again)
        assert wait_until(lambda: display.on_glass is again)
        display.go_dark()
        assert display.on_glass is None
    finally:
        spi.open.set()
        display.close()
    assert display.on_glass is None


def test_a_timeout_of_zero_keeps_the_backlight_on(factory: MockFactory) -> None:
    clock = FakeClock()
    display, _spi = make(factory, clock=clock, backlight_timeout_s=0.0, backlight_idle=0.0)
    try:
        display.show(solid((240, 135), (10, 10, 10)))
        assert wait_until(lambda: backlight(factory) == 1.0)
        clock.now += 100_000
        time.sleep(0.4)
        assert backlight(factory) == 1.0
    finally:
        display.close()


# -------------------------------------------------------------------------------- close


def test_close_blanks_the_panel_switches_the_backlight_off_and_releases_everything(
    factory: MockFactory,
) -> None:
    display, spi = make(factory)
    assert wait_until(lambda: display.healthy)
    display.show(solid((240, 135), (255, 255, 255)))
    assert wait_until(lambda: backlight(factory) == 1.0)
    count = len(spi.commands())
    display.close()
    after = spi.commands()[count:]
    assert [cmd for cmd, _ in after] == [CASET, RASET, RAMWR, DISPOFF, SLPIN]
    assert after[2][1] == bytes(240 * 135 * 2)
    assert backlight(factory) == 0.0
    assert spi.closed
    assert not display.healthy
    # The pins are free again.
    display, _spi = make(factory)
    display.close()


def test_close_returns_within_a_second_even_if_a_transfer_hangs(factory: MockFactory) -> None:
    display, spi = make(factory, spi_class=BlockingSpi)
    assert isinstance(spi, BlockingSpi)
    try:
        assert wait_until(spi.blocked.is_set)
        started = time.monotonic()
        display.close()
        assert time.monotonic() - started < 2.0
        assert backlight(factory) == 0.0
    finally:
        spi.release.set()


def test_show_after_close_does_nothing(factory: MockFactory) -> None:
    display, spi = make(factory)
    display.close()
    count = len(spi.writes)
    display.show(solid((240, 135), (255, 0, 0)))
    display.wake()
    display.close()
    time.sleep(0.05)
    assert len(spi.writes) == count


def test_go_dark_cannot_be_undone_by_concurrent_set_backlight(factory: MockFactory) -> None:
    """Once go_dark() runs, a concurrent _set_backlight(1.0) on the screen thread must never
    turn the backlight back on."""
    display, _spi = make(factory)
    try:
        display.show(solid((240, 135), (255, 255, 255)))
        assert wait_until(lambda: backlight(factory) == 1.0)
        barrier = threading.Barrier(2)
        errors: list[BaseException] = []

        def writer() -> None:
            try:
                barrier.wait(2.0)
                for _ in range(200):
                    display._set_backlight(1.0, time.monotonic())
            except BaseException as exc:  # pragma: no cover
                errors.append(exc)

        helper = threading.Thread(target=writer)
        helper.start()
        barrier.wait(2.0)
        display.go_dark()
        helper.join(2.0)

        assert errors == []
        assert backlight(factory) == 0.0
        assert display.on_glass is None
    finally:
        display.close()
