"""FramebufferDisplay against a temporary file standing in for /dev/fbN, with fake sysfs."""

from __future__ import annotations

import logging
import struct
from pathlib import Path

import pytest
from PIL import Image

from laserstation.errors import ConfigError
from laserstation.ui.display import Display, FramebufferDisplay

RED, GREEN, BLUE, WHITE, AMBER = (
    (255, 0, 0),
    (0, 255, 0),
    (0, 0, 255),
    (255, 255, 255),
    (255, 176, 0),
)


def make_fb(
    tmp_path: Path, w: int, h: int, bpp: int, stride: int | None = None, name: str = "fb1"
) -> tuple[Path, Path]:
    """A fake /dev/fbN (a file of the right size) and /sys/class/graphics/fbN."""
    sysfs = tmp_path / "sys" / "class" / "graphics"
    (sysfs / name).mkdir(parents=True)
    (sysfs / name / "virtual_size").write_text(f"{w},{h}\n")
    (sysfs / name / "bits_per_pixel").write_text(f"{bpp}\n")
    if stride is not None:
        (sysfs / name / "stride").write_text(f"{stride}\n")
    device = tmp_path / "dev" / name
    device.parent.mkdir()
    device.write_bytes(b"\xaa" * ((stride or w * bpp // 8) * h))
    return device, sysfs


def quadrants(w: int, h: int) -> Image.Image:
    """Red, green / blue, white quadrants."""
    image = Image.new("RGB", (w, h), WHITE)
    image.paste(RED, (0, 0, w // 2, h // 2))
    image.paste(GREEN, (w // 2, 0, w, h // 2))
    image.paste(BLUE, (0, h // 2, w // 2, h))
    return image


def pixel565(data: bytes, stride: int, x: int, y: int) -> tuple[int, int, int]:
    (value,) = struct.unpack_from("<H", data, y * stride + x * 2)
    return (value >> 11) << 3, ((value >> 5) & 0x3F) << 2, (value & 0x1F) << 3


def pixel8888(data: bytes, stride: int, x: int, y: int) -> tuple[int, int, int]:
    b, g, r, _x = data[y * stride + x * 4 : y * stride + x * 4 + 4]
    return r, g, b


def test_rgb565(tmp_path: Path) -> None:
    device, sysfs = make_fb(tmp_path, 8, 6, 16)
    display = FramebufferDisplay(str(device), sysfs_root=str(sysfs))
    assert isinstance(display, Display)
    assert display.size == (8, 6)
    display.show(quadrants(8, 6))
    data = device.read_bytes()
    assert len(data) == 8 * 6 * 2
    assert pixel565(data, 16, 0, 0) == (248, 0, 0)
    assert pixel565(data, 16, 7, 0) == (0, 252, 0)
    assert pixel565(data, 16, 0, 5) == (0, 0, 248)
    assert pixel565(data, 16, 7, 5) == (248, 252, 248)
    display.close()


def test_rgb565_keeps_every_bit_of_each_channel(tmp_path: Path) -> None:
    device, sysfs = make_fb(tmp_path, 2, 1, 16)
    display = FramebufferDisplay(str(device), sysfs_root=str(sysfs))
    image = Image.new("RGB", (2, 1))
    image.putpixel((0, 0), AMBER)
    image.putpixel((1, 0), (0b10101111, 0b01011011, 0b11100111))
    display.show(image)
    data = device.read_bytes()
    assert struct.unpack("<2H", data) == (
        (255 >> 3) << 11 | (176 >> 2) << 5 | 0,
        (0b10101111 >> 3) << 11 | (0b01011011 >> 2) << 5 | (0b11100111 >> 3),
    )


def test_xrgb8888_with_a_padded_stride(tmp_path: Path) -> None:
    device, sysfs = make_fb(tmp_path, 8, 6, 32, stride=40)
    display = FramebufferDisplay(str(device), sysfs_root=str(sysfs))
    display.show(quadrants(8, 6))
    data = device.read_bytes()
    assert len(data) == 40 * 6
    assert pixel8888(data, 40, 0, 0) == RED
    assert pixel8888(data, 40, 7, 0) == GREEN
    assert pixel8888(data, 40, 0, 5) == BLUE
    assert pixel8888(data, 40, 7, 5) == WHITE
    assert data[32:40] == b"\0" * 8  # the padding at the end of each row


def test_the_frame_is_scaled_to_the_panel_keeping_its_shape(tmp_path: Path) -> None:
    device, sysfs = make_fb(tmp_path, 16, 16, 32)
    display = FramebufferDisplay(str(device), sysfs_root=str(sysfs))
    display.show(Image.new("RGB", (480, 240), WHITE))  # 2:1 on a square panel
    data = device.read_bytes()
    assert pixel8888(data, 64, 8, 0) == (0, 0, 0)  # black above
    assert pixel8888(data, 64, 8, 8) == WHITE  # the frame in the middle
    assert pixel8888(data, 64, 8, 15) == (0, 0, 0)  # black below


def test_close_blanks_the_panel(tmp_path: Path) -> None:
    device, sysfs = make_fb(tmp_path, 4, 4, 16)
    display = FramebufferDisplay(str(device), sysfs_root=str(sysfs))
    display.show(Image.new("RGB", (4, 4), WHITE))
    display.close()
    assert device.read_bytes() == b"\0" * 32
    display.close()


@pytest.mark.parametrize(
    "broken",
    ["no device", "no sysfs", "bad size", "bad depth", "24 bits"],
)
def test_a_wrong_or_missing_device_is_a_config_error(tmp_path: Path, broken: str) -> None:
    device, sysfs = make_fb(tmp_path, 8, 6, 16)
    if broken == "no device":
        device.unlink()
    elif broken == "no sysfs":
        (sysfs / "fb1" / "virtual_size").unlink()
    elif broken == "bad size":
        (sysfs / "fb1" / "virtual_size").write_text("eight by six\n")
    elif broken == "bad depth":
        (sysfs / "fb1" / "bits_per_pixel").write_text("\n")
    else:
        (sysfs / "fb1" / "bits_per_pixel").write_text("24\n")
    with pytest.raises(ConfigError):
        FramebufferDisplay(str(device), sysfs_root=str(sysfs))


def test_a_write_error_later_is_logged_once_and_not_raised(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    device, sysfs = make_fb(tmp_path, 4, 4, 16)
    display = FramebufferDisplay(str(device), sysfs_root=str(sysfs))
    device.unlink()
    device.mkdir()  # opening it for writing now fails everywhere
    with caplog.at_level(logging.WARNING, logger="laserstation.ui.display"):
        for _ in range(3):
            display.show(Image.new("RGB", (4, 4), WHITE))
        display.close()
    assert len([r for r in caplog.records if r.name == "laserstation.ui.display"]) == 1
