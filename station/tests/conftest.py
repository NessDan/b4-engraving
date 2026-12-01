"""Test-suite guard: no test may ever reach a real USB device.

The laser controller obeys whoever writes to its USB endpoint. This suite also runs on
the Raspberry Pi, where the real laser may be plugged in and powered. So, for every
test, without exception:

1. ``LASERSTATION_FORBID_USB=1`` makes ``UsbTransport.open()`` refuse.
2. ``usb.core.find`` raises, which also stops the galvoplotter test oracle (and anything
   else) from finding a device by itself.

Tests of the USB transport pass a fake USB module to its constructor instead.

The screen gets the same guard (added 2026-11-16 with the Mini PiTFT): with
``LASERSTATION_FORBID_SPI=1`` ``St7789Display`` refuses to open a real ``/dev/spidev``, so a
test run on the Pi never draws on the panel the station is using. Its tests pass a fake SPI.
"""

from __future__ import annotations

import os

import pytest

os.environ["LASERSTATION_FORBID_USB"] = "1"
os.environ["LASERSTATION_FORBID_SPI"] = "1"


class RealUsbForbidden(RuntimeError):
    """Raised when a test tries to look for a real USB device."""


def _refuse(*args: object, **kwargs: object) -> None:
    raise RealUsbForbidden("tests must never touch real USB; inject a fake transport instead")


@pytest.fixture(autouse=True)
def _no_real_usb(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LASERSTATION_FORBID_USB", "1")
    monkeypatch.setenv("LASERSTATION_FORBID_SPI", "1")
    try:
        import usb.core
    except ImportError:
        return
    monkeypatch.setattr(usb.core, "find", _refuse)
