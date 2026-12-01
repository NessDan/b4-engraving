"""The USB link to the laser controller, and nothing more.

A transport moves bytes: a 12-byte command or a 3,072-byte list packet out, an 8-byte reply
in. It knows nothing about opcodes. ``UsbTransport`` is strict on purpose (contract,
docs/superpowers/specs/contracts/lmc.md, "transport.py"):

* No retry, no reconnect, no re-send.
* No USB device reset, on any path.
* A short write, a short read, a timeout or any other failure raises and leaves the
  transport closed. Closed means the pyusb device object is forgotten, because pyusb
  quietly re-opens a disposed device on the next transfer.
* ``open()`` reads the IN endpoint empty before anything is sent: a few reads with a short
  timeout. A reply carries no command id, so a reply left unread by an earlier session (a
  read that timed out, a write reported failed that arrived) would make every later reply
  be read one late, and the pedal check would read the poll before it. Draining sends
  nothing and is not a retry. A board that still has replies to give after
  ``DRAIN_LIMIT`` reads is sending what nobody asked for: ``open()`` gives up with
  ``ControllerProtocolError`` and, alone among its failures, leaves the device claimed and
  the transport open (lmc D6): a board that keeps answering can still be written to, so
  whoever opened it (SafeLink) sends it the safe state and closes the transport.

pyusb is imported only inside ``open()`` and ``controller_present()``, and not at all when
a USB module is passed in, which is how the tests supply a fake. With
``LASERSTATION_FORBID_USB=1`` in the environment and no module passed in, both refuse
before importing anything.
"""

from __future__ import annotations

import logging
import os
from typing import Any, Protocol, runtime_checkable

from laserstation.errors import (
    ControllerError,
    ControllerNotFound,
    ControllerProtocolError,
    ControllerTimeout,
)
from laserstation.lmc.packets import COMMAND_BYTES, LIST_BYTES, REPLY_BYTES

VENDOR_ID = 0x9588
PRODUCT_ID = 0x9899
ENDPOINT_OUT = 0x02
"""Bulk OUT endpoint for commands and list packets."""
ENDPOINT_IN = 0x88
"""Bulk IN endpoint for replies."""
INTERFACE = 0
DEFAULT_TIMEOUT_MS = 250
MAX_TIMEOUT_MS = 5000
"""A timeout of 0 would mean "wait for ever" to libusb, so the range is 1 to this."""
DRAIN_TIMEOUT_MS = 10
"""How long ``open()`` waits for a left-over reply before it takes the endpoint as empty."""
DRAIN_LIMIT = 8
"""More left-over replies than this is not a left-over but a board that answers when
nobody asked: ``open()`` gives up. One failed transfer leaves one reply behind."""
FORBID_USB_ENV = "LASERSTATION_FORBID_USB"

_log = logging.getLogger(__name__)


@runtime_checkable
class Transport(Protocol):
    """What SafeLink needs from the wire. ``UsbTransport`` and ``SimLmc`` both are one."""

    def open(self) -> None:
        """Connect, and discard any reply an earlier session left unread.
        ``ControllerNotFound`` if the controller is absent, else ``ControllerError``."""

    def close(self) -> None:
        """Disconnect. Never raises, and may be called at any time."""

    @property
    def is_open(self) -> bool: ...

    def write(self, data: bytes) -> None:
        """Send exactly 12 or exactly 3,072 bytes."""

    def read(self) -> bytes:
        """Receive exactly 8 bytes."""


class UsbTransport:
    """The real controller over pyusb.

    ``usb_core`` is the module to use in place of pyusb's ``usb.core``. It must offer what
    ``usb.core`` offers: ``find``, ``USBTimeoutError``, and ``util`` with
    ``claim_interface``, ``release_interface`` and ``dispose_resources``.
    """

    def __init__(
        self,
        *,
        vendor_id: int = VENDOR_ID,
        product_id: int = PRODUCT_ID,
        timeout_ms: int = DEFAULT_TIMEOUT_MS,
        usb_core: Any = None,
    ) -> None:
        if (
            isinstance(timeout_ms, bool)
            or not isinstance(timeout_ms, int)
            or not 1 <= timeout_ms <= MAX_TIMEOUT_MS
        ):
            raise ValueError(
                f"The USB timeout must be a whole number of milliseconds from 1 to "
                f"{MAX_TIMEOUT_MS}, not {timeout_ms!r}."
            )
        self._vendor_id = vendor_id
        self._product_id = product_id
        self._timeout_ms = timeout_ms
        self._given_usb_core = usb_core
        self._usb: Any = None  # the USB module in use while open
        self._device: Any = None  # the pyusb device while open; None means closed

    @property
    def is_open(self) -> bool:
        return self._device is not None

    def open(self) -> None:
        """Find the one controller, set its configuration, claim interface 0 and read
        the IN endpoint empty.

        Raises ``ControllerNotFound`` when no controller is on USB, and ``ControllerError``
        for everything else: more than one controller, USB forbidden, or any step failing.
        After a failure the transport is closed, with one exception (lmc D6): a board that
        still has replies to give after ``DRAIN_LIMIT`` reads raises
        ``ControllerProtocolError`` and stays claimed, the transport open, so that the
        caller can still send it the safe state; the caller must then close it. Nothing is
        tried twice.
        """
        if self._device is not None:
            raise ControllerError("The laser controller is already open.")
        usb_core = _usb_core(self._given_usb_core)
        devices = _find(usb_core, self._vendor_id, self._product_id)
        if len(devices) == 0:
            raise ControllerNotFound("No laser controller is on USB.")
        if len(devices) > 1:
            raise ControllerError(
                f"{len(devices)} laser controllers are on USB, and exactly one is allowed."
            )
        device = devices[0]
        try:
            if not _has_configuration(device):
                device.set_configuration()
            if _kernel_driver_active(device):
                device.detach_kernel_driver(INTERFACE)
            usb_core.util.claim_interface(device, INTERFACE)
        except Exception as exc:
            _dispose(usb_core, device)
            raise ControllerError(
                "The laser controller is on USB but could not be opened."
            ) from exc
        try:
            _drain(usb_core, device)
        except ControllerProtocolError:
            # The board answers whether asked or not; it can still be written to. Kept
            # claimed, so that the caller can switch it off before it closes the transport.
            self._usb = usb_core
            self._device = device
            raise
        except Exception as exc:
            _release(usb_core, device)
            _dispose(usb_core, device)
            raise ControllerError(
                "The laser controller is on USB, but replies left from before could not be "
                "cleared from it."
            ) from exc
        self._usb = usb_core
        self._device = device

    def close(self) -> None:
        """Release the interface and the device. Never raises. Never resets the device."""
        usb_core, device = self._usb, self._device
        self._usb = None
        self._device = None
        if device is None:
            return
        _release(usb_core, device)
        _dispose(usb_core, device)

    def write(self, data: bytes) -> None:
        """Send one command (12 bytes) or one list packet (3,072 bytes), once.

        Anything else is a ``ValueError`` and nothing is sent. A timeout raises
        ``ControllerTimeout``; a short write or any other failure raises
        ``ControllerError``. After either the transport is closed.
        """
        if not isinstance(data, bytes):
            raise ValueError(f"A write takes bytes, not {type(data).__name__}.")
        if len(data) not in (COMMAND_BYTES, LIST_BYTES):
            raise ValueError(
                f"A write must be exactly {COMMAND_BYTES} or {LIST_BYTES} bytes, not {len(data)}."
            )
        usb_core, device = self._require_open()
        try:
            written = device.write(ENDPOINT_OUT, data, self._timeout_ms)
        except Exception as exc:
            self.close()
            raise _transfer_error(usb_core, exc, "accept what was sent") from exc
        if written != len(data):
            self.close()
            raise ControllerError(
                f"The laser controller took {written} of {len(data)} bytes that were sent."
            )

    def read(self) -> bytes:
        """Receive one 8-byte reply, once.

        A timeout raises ``ControllerTimeout``; a reply of any other length or any other
        failure raises ``ControllerError``. After either the transport is closed.
        """
        usb_core, device = self._require_open()
        try:
            data = bytes(device.read(ENDPOINT_IN, REPLY_BYTES, self._timeout_ms))
        except Exception as exc:
            self.close()
            raise _transfer_error(usb_core, exc, "answer") from exc
        if len(data) != REPLY_BYTES:
            self.close()
            raise ControllerError(
                f"The laser controller answered with {len(data)} bytes where "
                f"{REPLY_BYTES} were expected."
            )
        return data

    def _require_open(self) -> tuple[Any, Any]:
        if self._device is None:
            raise ControllerError("The laser controller is not open.")
        return self._usb, self._device


def controller_present(
    vendor_id: int = VENDOR_ID, product_id: int = PRODUCT_ID, *, usb_core: Any = None
) -> bool:
    """Whether at least one controller is on USB. It looks; it never opens or claims.

    Raises ``ControllerError`` when USB is forbidden or cannot be searched, so that a
    broken USB set-up is not mistaken for a laser that is switched off.
    """
    return len(_find(_usb_core(usb_core), vendor_id, product_id)) > 0


def _usb_core(given: Any) -> Any:
    """The USB module to use: the one given, else pyusb's, unless USB is forbidden."""
    if given is not None:
        return given
    if os.environ.get(FORBID_USB_ENV) == "1":
        raise ControllerError(
            f"USB is switched off here by {FORBID_USB_ENV}=1, so the laser controller "
            "cannot be reached."
        )
    try:
        import usb.core  # noqa: PLC0415  (lazy on purpose: see the module docstring)
    except ImportError as exc:
        raise ControllerError("The USB library pyusb is not installed.") from exc
    return usb.core


def _find(usb_core: Any, vendor_id: int, product_id: int) -> list[Any]:
    try:
        return list(usb_core.find(find_all=True, idVendor=vendor_id, idProduct=product_id))
    except Exception as exc:
        raise ControllerError("USB could not be searched for the laser controller.") from exc


def _has_configuration(device: Any) -> bool:
    """Whether the device already has a configuration.

    Setting the configuration a device already has is, on Linux, a lightweight reset that
    puts the host's data toggles back to DATA0, and the B4's board does not follow: the
    reply to the first command of the second session after power-on was lost
    (commissioning B6, 2026-11-18). So the configuration is set only on a device that has
    none. A query that fails counts as none, as before this change.
    """
    try:
        return device.get_active_configuration() is not None
    except Exception:
        return False


def _kernel_driver_active(device: Any) -> bool:
    try:
        return bool(device.is_kernel_driver_active(INTERFACE))
    except NotImplementedError:
        # Windows and macOS cannot be asked and have no kernel driver to detach. Linux,
        # where the station runs, answers. If a driver did hold the interface, the claim
        # that follows fails and open() raises.
        return False


def _drain(usb_core: Any, device: Any) -> None:
    """Read and discard what is waiting on the IN endpoint, until a read times out, which
    is how an empty endpoint answers. Nothing is written. Any other failure is raised on;
    an endpoint that is still not empty after ``DRAIN_LIMIT`` reads raises
    ``ControllerProtocolError``."""
    timeout_type = getattr(usb_core, "USBTimeoutError", None)
    for _ in range(DRAIN_LIMIT):
        try:
            left_over = bytes(device.read(ENDPOINT_IN, REPLY_BYTES, DRAIN_TIMEOUT_MS))
        except Exception as exc:
            if timeout_type is not None and isinstance(exc, timeout_type):
                return
            raise
        _log.warning("A reply left from an earlier session was discarded: %s", left_over.hex())
    raise ControllerProtocolError("The laser controller keeps sending replies nobody asked for.")


def _transfer_error(usb_core: Any, exc: Exception, action: str) -> ControllerError:
    timeout_type = getattr(usb_core, "USBTimeoutError", None)
    if timeout_type is not None and isinstance(exc, timeout_type):
        return ControllerTimeout(f"The laser controller did not {action} in time.")
    return ControllerError(f"The laser controller did not {action}: USB reported an error.")


def _release(usb_core: Any, device: Any) -> None:
    try:
        usb_core.util.release_interface(device, INTERFACE)
    except Exception:
        _log.debug("Releasing the USB interface failed while closing.", exc_info=True)


def _dispose(usb_core: Any, device: Any) -> None:
    try:
        usb_core.util.dispose_resources(device)
    except Exception:
        _log.debug("Disposing of the USB device failed while closing.", exc_info=True)
