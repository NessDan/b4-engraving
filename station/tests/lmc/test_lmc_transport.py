"""Tests for laserstation.lmc.transport.

No test here can reach a real USB device. ``UsbTransport`` is given a fake USB module
through its constructor; the fake has the same shape as pyusb's ``usb.core`` (``find``,
``USBError``, ``USBTimeoutError``, ``util.claim_interface`` and so on) and writes every
call into one ordered log. The tests of the lazy import plant a fake ``usb`` package in
``sys.modules``, so even those never load pyusb.

After every test the fakes it made are checked for the two calls that must never happen on
any path: ``reset()`` and ``attach_kernel_driver()``.
"""

from __future__ import annotations

import array
import subprocess
import sys
import types
from pathlib import Path

import pytest

import laserstation
from laserstation.errors import (
    ControllerError,
    ControllerNotFound,
    ControllerProtocolError,
    ControllerTimeout,
    StationError,
)
from laserstation.lmc import dialect
from laserstation.lmc import opcodes as op
from laserstation.lmc.link import LinkMode, SafeLink
from laserstation.lmc.transport import Transport, UsbTransport, controller_present
from laserstation.model import ControllerSettings, FieldCalibration

COMMAND = bytes.fromhex("2500 0000 0000 0000 0000 0000")  # ReadPort
REPLY = bytes.fromhex("0000 faff 0000 2002")
PACKET = (bytes.fromhex("0280") + bytes(10)) * 256


# --------------------------------------------------------------------- the fake pyusb


class FakeUSBError(OSError):
    """Same constructor and base class as pyusb's USBError."""

    def __init__(self, strerror, error_code=None, errno=None):
        super().__init__(errno, strerror)
        self.backend_error_code = error_code


class FakeUSBTimeoutError(FakeUSBError):
    pass


class FakeNoBackendError(ValueError):
    pass


class FakeDevice:
    def __init__(self, log, name):
        self._log = log
        self.name = name
        self.kernel_driver = False  # or True, or an exception for the query to raise
        self.configuration = None  # None: none yet; or an object; or an exception to raise
        self.fail = {}  # method name -> exception to raise
        self.write_results = []  # per write: a byte count to report, or an exception
        self.read_results = []  # per read: the bytes to return, or an exception
        self.written = []
        self.reads = 0

    def _call(self, method, *args):
        self._log.append((method, self.name, *args))
        if method in self.fail:
            raise self.fail[method]

    def get_active_configuration(self):
        # A query, not logged, like is_kernel_driver_active's answer: None for none yet.
        if isinstance(self.configuration, Exception):
            raise self.configuration
        return self.configuration

    def set_configuration(self, configuration=None):
        self._call("set_configuration")

    def is_kernel_driver_active(self, interface):
        self._call("is_kernel_driver_active", interface)
        if isinstance(self.kernel_driver, Exception):
            raise self.kernel_driver
        return self.kernel_driver

    def detach_kernel_driver(self, interface):
        self._call("detach_kernel_driver", interface)

    def attach_kernel_driver(self, interface):
        self._call("attach_kernel_driver", interface)

    def reset(self):
        self._call("reset")

    def write(self, endpoint, data, timeout=None):
        self._call("write", endpoint, len(data), timeout)
        self.written.append(bytes(data))
        result = self.write_results.pop(0) if self.write_results else len(data)
        if isinstance(result, Exception):
            raise result
        return result

    def read(self, endpoint, size_or_buffer, timeout=None):
        self._call("read", endpoint, size_or_buffer, timeout)
        self.reads += 1
        if not self.read_results:  # an empty IN endpoint: the read times out
            raise FakeUSBTimeoutError("Operation timed out", -7, 110)
        result = self.read_results.pop(0)
        if isinstance(result, Exception):
            raise result
        return array.array("B", result)  # pyusb returns an array, not bytes


class FakeUtil:
    def __init__(self, log):
        self._log = log
        self.fail = {}

    def _call(self, function, device, *args):
        self._log.append((function, device.name, *args))
        if function in self.fail:
            raise self.fail[function]

    def claim_interface(self, device, interface):
        self._call("claim_interface", device, interface)

    def release_interface(self, device, interface):
        self._call("release_interface", device, interface)

    def dispose_resources(self, device):
        self._call("dispose_resources", device)


class FakeUsbCore:
    """Stands in for the ``usb.core`` module."""

    USBError = FakeUSBError
    USBTimeoutError = FakeUSBTimeoutError
    NoBackendError = FakeNoBackendError

    def __init__(self, device_count=1):
        self.log = []
        self.util = FakeUtil(self.log)
        self.devices = [FakeDevice(self.log, f"dev{index}") for index in range(device_count)]
        self.find_error = None

    @property
    def device(self):
        (only,) = self.devices
        return only

    def find(self, find_all=False, backend=None, custom_match=None, **args):
        self.log.append(("find", find_all, tuple(sorted(args.items()))))
        if self.find_error is not None:
            raise self.find_error
        if find_all:
            return iter(list(self.devices))
        return self.devices[0] if self.devices else None

    def calls(self, name):
        return [entry for entry in self.log if entry[0] == name]


FIND = ("find", True, (("idProduct", 0x9899), ("idVendor", 0x9588)))
DRAIN = ("read", "dev0", 0x88, 8, 10)
"""One short read of the IN endpoint, to discard what an earlier session left unread."""
CLAIMING = [
    FIND,
    ("set_configuration", "dev0"),
    ("is_kernel_driver_active", "dev0", 0),
    ("claim_interface", "dev0", 0),
]
OPENING = [*CLAIMING, DRAIN]  # the one drain read finds the endpoint empty
CLOSING = [("release_interface", "dev0", 0), ("dispose_resources", "dev0")]
WRITE_COMMAND = ("write", "dev0", 0x02, 12, 250)
WRITE_PACKET = ("write", "dev0", 0x02, 3072, 250)
READ = ("read", "dev0", 0x88, 8, 250)


@pytest.fixture
def fake_usb():
    """Makes fake USB modules, and afterwards checks none of their devices was ever reset
    or handed back to a kernel driver."""
    made: list[FakeUsbCore] = []

    def make(device_count=1) -> FakeUsbCore:
        core = FakeUsbCore(device_count)
        made.append(core)
        return core

    yield make
    for core in made:
        assert core.calls("reset") == []
        assert core.calls("attach_kernel_driver") == []


def opened(core: FakeUsbCore, **kwargs) -> UsbTransport:
    transport = UsbTransport(usb_core=core, **kwargs)
    transport.open()
    core.log.clear()
    return transport


def plant_usb_package(monkeypatch, core) -> None:
    """Make ``import usb.core`` give the fake, without pyusb being involved at all."""
    package = types.ModuleType("usb")
    package.core = core
    monkeypatch.setitem(sys.modules, "usb", package)
    monkeypatch.setitem(sys.modules, "usb.core", core)


def assert_failed_and_closed(core: FakeUsbCore, transport: UsbTransport, transfer) -> None:
    """After a failed transfer: closed, handle released, nothing sent again, close is silent."""
    assert transport.is_open is False
    assert core.log == [transfer, *CLOSING]
    writes, reads = len(core.device.written), core.device.reads

    with pytest.raises(ControllerError, match="not open"):
        transport.write(COMMAND)
    with pytest.raises(ControllerError, match="not open"):
        transport.read()
    transport.close()
    transport.close()

    assert core.log == [transfer, *CLOSING]
    assert (len(core.device.written), core.device.reads) == (writes, reads)


# ------------------------------------------------------------------------------ open


def test_open_finds_configures_and_claims_in_that_order(fake_usb):
    core = fake_usb()
    transport = UsbTransport(usb_core=core)
    assert transport.is_open is False
    assert core.log == []  # constructing touches nothing

    assert transport.open() is None

    assert transport.is_open is True
    assert core.log == OPENING


def test_open_detaches_a_kernel_driver_that_holds_the_interface(fake_usb):
    core = fake_usb()
    core.device.kernel_driver = True
    UsbTransport(usb_core=core).open()
    assert core.log == [
        FIND,
        ("set_configuration", "dev0"),
        ("is_kernel_driver_active", "dev0", 0),
        ("detach_kernel_driver", "dev0", 0),
        ("claim_interface", "dev0", 0),
        DRAIN,
    ]


def test_open_goes_on_where_the_platform_has_no_kernel_drivers_to_ask_about(fake_usb):
    core = fake_usb()
    core.device.kernel_driver = NotImplementedError("not supported on this platform")
    transport = UsbTransport(usb_core=core)
    transport.open()
    assert transport.is_open is True
    assert core.calls("detach_kernel_driver") == []
    assert core.log[-2:] == [("claim_interface", "dev0", 0), DRAIN]


def test_open_looks_for_the_ids_it_was_given(fake_usb):
    core = fake_usb()
    UsbTransport(vendor_id=0x1234, product_id=0x5678, usb_core=core).open()
    assert core.log[0] == ("find", True, (("idProduct", 0x5678), ("idVendor", 0x1234)))


def test_open_with_no_device_is_controller_not_found(fake_usb):
    core = fake_usb(device_count=0)
    transport = UsbTransport(usb_core=core)
    with pytest.raises(ControllerNotFound):
        transport.open()
    assert transport.is_open is False
    assert core.log == [FIND]  # looked once, did nothing else
    transport.close()
    assert core.log == [FIND]


def test_open_with_two_devices_refuses_and_touches_neither(fake_usb):
    core = fake_usb(device_count=2)
    transport = UsbTransport(usb_core=core)
    with pytest.raises(ControllerError, match=r"\b2 laser controllers") as caught:
        transport.open()
    assert not isinstance(caught.value, ControllerNotFound)
    assert transport.is_open is False
    assert core.log == [FIND]
    transport.close()
    assert core.log == [FIND]


@pytest.mark.parametrize(
    "error",
    [
        FakeUSBError("Access denied", -3, 13),
        FakeNoBackendError("No backend available"),
        RuntimeError("anything else"),
    ],
)
def test_open_when_the_search_itself_fails(fake_usb, error):
    core = fake_usb()
    core.find_error = error
    transport = UsbTransport(usb_core=core)
    with pytest.raises(ControllerError) as caught:
        transport.open()
    assert not isinstance(caught.value, ControllerNotFound)  # we do not know it is absent
    assert caught.value.__cause__ is error
    assert transport.is_open is False
    assert core.log == [FIND]


def test_open_when_set_configuration_fails(fake_usb):
    core = fake_usb()
    error = FakeUSBError("Input/Output Error", -1, 5)
    core.device.fail["set_configuration"] = error
    transport = UsbTransport(usb_core=core)

    with pytest.raises(ControllerError) as caught:
        transport.open()

    assert not isinstance(caught.value, ControllerNotFound)
    assert caught.value.__cause__ is error
    assert transport.is_open is False
    # Not claimed, not tried again, and the handle is given back.
    assert core.log == [FIND, ("set_configuration", "dev0"), ("dispose_resources", "dev0")]
    transport.close()  # after the failure: silent, and nothing more happens
    assert len(core.log) == 3


def test_open_leaves_an_existing_configuration_alone(fake_usb):
    # Commissioning B6, 2026-11-18: setting the configuration the board already had, at
    # the second open after power-on, lost the board's first reply.
    core = fake_usb()
    core.device.configuration = object()
    transport = UsbTransport(usb_core=core)
    transport.open()

    assert core.calls("set_configuration") == []
    assert core.log == [entry for entry in OPENING if entry[0] != "set_configuration"]
    transport.close()


def test_open_sets_the_configuration_when_the_query_fails(fake_usb):
    core = fake_usb()
    core.device.configuration = FakeUSBError("Input/Output Error", -1, 5)
    transport = UsbTransport(usb_core=core)
    transport.open()

    assert core.calls("set_configuration") == [("set_configuration", "dev0")]
    assert core.log == OPENING
    transport.close()


def test_open_when_the_kernel_driver_will_not_detach(fake_usb):
    core = fake_usb()
    core.device.kernel_driver = True
    core.device.fail["detach_kernel_driver"] = FakeUSBError("Resource busy", -6, 16)
    transport = UsbTransport(usb_core=core)
    with pytest.raises(ControllerError):
        transport.open()
    assert transport.is_open is False
    assert core.calls("claim_interface") == []
    assert core.log[-1] == ("dispose_resources", "dev0")


@pytest.mark.parametrize(
    "error",
    [FakeUSBError("Resource busy", -6, 16), NotImplementedError("claim"), RuntimeError("odd")],
)
def test_open_when_the_claim_fails(fake_usb, error):
    core = fake_usb()
    core.util.fail["claim_interface"] = error
    transport = UsbTransport(usb_core=core)

    with pytest.raises(ControllerError) as caught:
        transport.open()

    assert caught.value.__cause__ is error
    assert transport.is_open is False
    assert core.log == [*CLAIMING, ("dispose_resources", "dev0")]
    with pytest.raises(ControllerError):
        transport.write(COMMAND)
    assert core.calls("write") == []
    transport.close()
    assert core.log == [*CLAIMING, ("dispose_resources", "dev0")]


def test_a_failed_open_survives_a_failing_dispose(fake_usb):
    core = fake_usb()
    core.device.fail["set_configuration"] = FakeUSBError("Input/Output Error", -1, 5)
    core.util.fail["dispose_resources"] = FakeUSBError("No such device", -4, 19)
    transport = UsbTransport(usb_core=core)
    with pytest.raises(ControllerError, match="could not be opened"):
        transport.open()
    assert transport.is_open is False


def test_open_twice_is_refused_without_touching_usb(fake_usb):
    core = fake_usb()
    transport = opened(core)
    with pytest.raises(ControllerError, match="already open"):
        transport.open()
    assert core.log == []
    assert transport.is_open is True


def test_the_caller_may_open_again_after_a_close(fake_usb):
    core = fake_usb(device_count=0)
    transport = UsbTransport(usb_core=core)
    with pytest.raises(ControllerNotFound):
        transport.open()
    core.devices.append(FakeDevice(core.log, "dev0"))  # the laser is switched on
    core.log.clear()

    transport.open()
    assert transport.is_open is True
    transport.close()
    assert transport.is_open is False
    transport.open()
    assert transport.is_open is True
    assert core.log == [*OPENING, *CLOSING, *OPENING]


# ------------------------------------------------- replies left from an earlier session
#
# A read that timed out, or a write that was reported failed but arrived, leaves a reply on
# the board's IN endpoint. Nothing resets the device, so it is still there at the next
# open(), and every reply of the new session would be read one late: the pedal check would
# see the poll before it. open() therefore reads the endpoint empty before anything is sent.


def test_open_discards_replies_an_earlier_session_left_unread(fake_usb):
    core = fake_usb()
    stale = bytes.fromhex("0000 0000 0000 2002")  # an old poll: inputs 0, "pedal pressed"
    core.device.read_results = [stale, stale, stale]
    transport = UsbTransport(usb_core=core)

    transport.open()

    assert transport.is_open is True
    assert core.log == [*CLAIMING, DRAIN, DRAIN, DRAIN, DRAIN]  # three replies, then empty
    assert core.device.written == []  # draining sends nothing
    core.device.read_results = [REPLY]
    transport.write(COMMAND)
    assert transport.read() == REPLY  # the first reply read is the first command's own


def test_open_drains_with_a_short_timeout_whatever_the_transfer_timeout_is(fake_usb):
    core = fake_usb()
    UsbTransport(usb_core=core, timeout_ms=5000).open()
    assert core.calls("read") == [DRAIN]


@pytest.mark.parametrize(
    "error", [FakeUSBError("Input/Output Error", -1, 5), RuntimeError("anything else")]
)
def test_open_when_the_drain_fails_otherwise_than_by_timing_out(fake_usb, error):
    core = fake_usb()
    core.device.read_results = [error]
    transport = UsbTransport(usb_core=core)

    with pytest.raises(ControllerError, match="left from before") as caught:
        transport.open()

    assert not isinstance(caught.value, ControllerNotFound)
    assert caught.value.__cause__ is error
    assert transport.is_open is False
    assert core.log == [*CLAIMING, DRAIN, *CLOSING]  # claimed, so released and given back
    assert core.device.written == []


def test_open_gives_up_on_a_controller_that_never_stops_answering(fake_usb):
    # Changed by lmc D6 (the review of 2026-11-16): until then open() closed the device
    # here, and nothing was sent to a board that still answers, though ruling 11 says that
    # once the device is claimed a failed open still tries the oscillator off, the outputs
    # off and the harmless list. Now open() keeps the device claimed and raises
    # ControllerProtocolError, so that SafeLink.open() can send the exit sequence and close
    # it (next test). The transport itself still sends nothing.
    core = fake_usb()
    core.device.read_results = [REPLY] * 1000
    transport = UsbTransport(usb_core=core)

    with pytest.raises(ControllerProtocolError, match="keeps sending replies"):
        transport.open()

    assert transport.is_open is True  # claimed, for whoever opened it to make it safe
    assert len(core.calls("read")) == 8  # bounded: a few reads, then it is a fault
    assert core.log[-1] == DRAIN  # not released yet
    assert core.device.written == []
    transport.close()
    assert core.log[-2:] == CLOSING
    assert transport.is_open is False


def test_link_whose_open_gives_up_in_the_drain_makes_the_board_safe_and_closes(fake_usb):
    # lmc D6, the reviewer's r9_drain_failure.py: a fake board whose IN endpoint always has
    # a reply. Until D6 nothing was written to it after the claim. Now SafeLink.open() sends
    # the exit sequence, without running the harmless list (init never ran), then closes.
    core = fake_usb()
    core.device.read_results = [REPLY] * 1000
    link = SafeLink(
        UsbTransport(usb_core=core), ControllerSettings(), FieldCalibration(), cor=None,
        redeem=lambda *args: False,
    )  # fmt: skip

    with pytest.raises(ControllerProtocolError, match="keeps sending replies"):
        link.open()

    commands = [data[:2] for data in core.device.written if len(data) == 12]
    first = int.from_bytes(commands[0], "little")
    assert first == op.Fiber_SetMo  # the oscillator off first
    assert op.StopExecute in [int.from_bytes(code, "little") for code in commands]
    assert op.ExecuteList not in [int.from_bytes(code, "little") for code in commands]
    assert int.from_bytes(commands[-1], "little") == op.WritePort  # the outputs off last
    assert [data for data in core.device.written if len(data) == 3072] == [
        dialect.harmless_packet(ControllerSettings(), FieldCalibration())
    ]
    assert core.log[-2:] == CLOSING
    assert link.mode is LinkMode.CLOSED


# ---------------------------------------------------------------------- write, read


def test_write_sends_a_command_once_to_the_out_endpoint(fake_usb):
    core = fake_usb()
    transport = opened(core)
    assert transport.write(COMMAND) is None
    assert core.log == [WRITE_COMMAND]
    assert core.device.written == [COMMAND]


def test_write_sends_a_list_packet_whole(fake_usb):
    core = fake_usb()
    transport = opened(core)
    transport.write(PACKET)
    assert core.log == [WRITE_PACKET]
    assert core.device.written == [PACKET]


def test_read_returns_the_eight_bytes_from_the_in_endpoint(fake_usb):
    core = fake_usb()
    transport = opened(core)
    core.device.read_results = [REPLY]
    data = transport.read()
    assert data == REPLY
    assert type(data) is bytes
    assert core.log == [READ]


def test_the_timeout_given_is_the_timeout_used(fake_usb):
    core = fake_usb()
    transport = opened(core, timeout_ms=100)
    core.device.read_results = [REPLY]
    transport.write(COMMAND)
    transport.read()
    assert core.log == [("write", "dev0", 0x02, 12, 100), ("read", "dev0", 0x88, 8, 100)]


@pytest.mark.parametrize("timeout_ms", [0, -1, 5001, 10**9, 2.5, 250.0, "250", None, True])
def test_a_timeout_that_could_hang_is_refused_at_construction(fake_usb, timeout_ms):
    with pytest.raises(ValueError, match="timeout"):
        UsbTransport(timeout_ms=timeout_ms, usb_core=fake_usb())


def test_every_transfer_goes_out_once_and_in_order(fake_usb):
    core = fake_usb()
    transport = opened(core)
    second = bytes.fromhex("1f00 0000 0000 0000 0000 0000")
    core.device.read_results = [REPLY, REPLY]
    transport.write(COMMAND)
    transport.read()
    transport.write(PACKET)
    transport.write(second)
    transport.read()
    assert core.device.written == [COMMAND, PACKET, second]
    assert [entry[0] for entry in core.log] == ["write", "read", "write", "write", "read"]


@pytest.mark.parametrize("length", [0, 1, 8, 11, 13, 24, 3060, 3071, 3073, 6144])
def test_write_refuses_a_wrong_length_before_anything_is_sent(fake_usb, length):
    core = fake_usb()
    transport = opened(core)
    with pytest.raises(ValueError, match=rf"not {length}\b"):
        transport.write(bytes(length))
    assert core.log == []
    assert transport.is_open is True


@pytest.mark.parametrize("data", ["x" * 12, list(COMMAND), bytearray(COMMAND), None, 12])
def test_write_refuses_what_is_not_bytes(fake_usb, data):
    core = fake_usb()
    transport = opened(core)
    with pytest.raises(ValueError, match="bytes"):
        transport.write(data)
    assert core.log == []


def test_write_and_read_on_a_transport_that_was_never_opened(fake_usb):
    core = fake_usb()
    transport = UsbTransport(usb_core=core)
    with pytest.raises(ControllerError, match="not open"):
        transport.write(COMMAND)
    with pytest.raises(ControllerError, match="not open"):
        transport.read()
    assert core.log == []


@pytest.mark.parametrize("accepted", [0, 5, 11, 13])
def test_a_short_write_of_a_command_is_an_error_and_closes(fake_usb, accepted):
    core = fake_usb()
    transport = opened(core)
    core.device.write_results = [accepted]
    with pytest.raises(ControllerError, match=rf"\b{accepted} of 12\b"):
        transport.write(COMMAND)
    assert_failed_and_closed(core, transport, WRITE_COMMAND)


@pytest.mark.parametrize("accepted", [0, 512, 3071])
def test_a_short_write_of_a_list_packet_is_an_error_and_closes(fake_usb, accepted):
    core = fake_usb()
    transport = opened(core)
    core.device.write_results = [accepted]
    with pytest.raises(ControllerError, match=rf"\b{accepted} of 3072\b"):
        transport.write(PACKET)
    assert_failed_and_closed(core, transport, WRITE_PACKET)


def test_a_write_timeout_is_controller_timeout_and_closes(fake_usb):
    core = fake_usb()
    transport = opened(core)
    error = FakeUSBTimeoutError("Operation timed out", -7, 110)
    core.device.write_results = [error]
    with pytest.raises(ControllerTimeout) as caught:
        transport.write(COMMAND)
    assert caught.value.__cause__ is error
    assert_failed_and_closed(core, transport, WRITE_COMMAND)


@pytest.mark.parametrize(
    "error",
    [
        FakeUSBError("No such device (it may have been disconnected)", -4, 19),
        FakeUSBError("Pipe error", -9, 32),
        RuntimeError("something inside the USB library"),
    ],
)
def test_a_usb_error_in_write_is_controller_error_and_closes(fake_usb, error):
    core = fake_usb()
    transport = opened(core)
    core.device.write_results = [error]
    with pytest.raises(ControllerError) as caught:
        transport.write(PACKET)
    assert not isinstance(caught.value, ControllerTimeout)
    assert caught.value.__cause__ is error
    assert_failed_and_closed(core, transport, WRITE_PACKET)


@pytest.mark.parametrize("got", [b"", REPLY[:1], REPLY[:5], REPLY[:7], REPLY + b"\x00"])
def test_a_reply_that_is_not_eight_bytes_is_an_error_and_closes(fake_usb, got):
    core = fake_usb()
    transport = opened(core)
    core.device.read_results = [got]
    with pytest.raises(ControllerError, match=rf"\b{len(got)} bytes"):
        transport.read()
    assert_failed_and_closed(core, transport, READ)


def test_a_read_timeout_is_controller_timeout_and_closes(fake_usb):
    core = fake_usb()
    transport = opened(core)
    error = FakeUSBTimeoutError("Operation timed out", -7, 110)
    core.device.read_results = [error]
    with pytest.raises(ControllerTimeout) as caught:
        transport.read()
    assert caught.value.__cause__ is error
    assert_failed_and_closed(core, transport, READ)


@pytest.mark.parametrize(
    "error",
    [
        FakeUSBError("No such device (it may have been disconnected)", -4, 19),
        FakeUSBError("Overflow", -8, 75),
        RuntimeError("something inside the USB library"),
    ],
)
def test_a_usb_error_in_read_is_controller_error_and_closes(fake_usb, error):
    core = fake_usb()
    transport = opened(core)
    core.device.read_results = [error]
    with pytest.raises(ControllerError) as caught:
        transport.read()
    assert not isinstance(caught.value, ControllerTimeout)
    assert caught.value.__cause__ is error
    assert_failed_and_closed(core, transport, READ)


def test_transport_errors_are_station_errors_not_os_errors(fake_usb):
    # galvoplotter's "except OSError" swallowed a USB error and uploaded no correction
    # table. Ours must never be caught that way.
    core = fake_usb()
    transport = opened(core)
    core.device.write_results = [FakeUSBError("Input/Output Error", -1, 5)]
    with pytest.raises(StationError) as caught:
        transport.write(COMMAND)
    assert not isinstance(caught.value, OSError)


# ----------------------------------------------------------------------------- close


def test_close_releases_then_disposes_and_is_idempotent(fake_usb):
    core = fake_usb()
    transport = opened(core)
    assert transport.close() is None
    assert transport.is_open is False
    assert core.log == CLOSING
    transport.close()
    assert core.log == CLOSING


def test_close_on_a_transport_that_was_never_opened_does_nothing(fake_usb):
    core = fake_usb()
    UsbTransport(usb_core=core).close()
    assert core.log == []


@pytest.mark.parametrize("failing", ["release_interface", "dispose_resources"])
@pytest.mark.parametrize("error", [FakeUSBError("No such device", -4, 19), RuntimeError("odd")])
def test_close_never_raises_and_still_does_the_other_step(fake_usb, failing, error):
    core = fake_usb()
    transport = opened(core)
    core.util.fail[failing] = error
    transport.close()
    assert transport.is_open is False
    assert core.log == CLOSING


def test_a_closed_transport_no_longer_touches_the_device_it_had(fake_usb):
    # pyusb re-opens a disposed device by itself on the next transfer, so the transport
    # must forget the device object, not just mark itself closed.
    core = fake_usb()
    transport = opened(core)
    transport.close()
    core.log.clear()
    with pytest.raises(ControllerError):
        transport.write(COMMAND)
    with pytest.raises(ControllerError):
        transport.read()
    assert core.log == []


# ---------------------------------------------------------------------- the USB guard


def test_with_usb_forbidden_and_no_module_given_open_refuses_without_looking(fake_usb, monkeypatch):
    planted = fake_usb()
    plant_usb_package(monkeypatch, planted)
    monkeypatch.setenv("LASERSTATION_FORBID_USB", "1")
    transport = UsbTransport()
    with pytest.raises(ControllerError, match="LASERSTATION_FORBID_USB"):
        transport.open()
    assert transport.is_open is False
    assert planted.log == []


def test_with_usb_forbidden_a_module_given_to_the_constructor_is_still_used(fake_usb, monkeypatch):
    monkeypatch.setenv("LASERSTATION_FORBID_USB", "1")
    core = fake_usb()
    transport = UsbTransport(usb_core=core)
    transport.open()
    assert transport.is_open is True


@pytest.mark.parametrize("value", [None, "", "0"])
def test_without_the_guard_usb_core_is_imported_only_when_open_is_called(
    fake_usb, monkeypatch, value
):
    planted = fake_usb()
    plant_usb_package(monkeypatch, planted)
    if value is None:
        monkeypatch.delenv("LASERSTATION_FORBID_USB", raising=False)
    else:
        monkeypatch.setenv("LASERSTATION_FORBID_USB", value)

    transport = UsbTransport()
    assert planted.log == []
    transport.open()
    planted.device.read_results = [REPLY]
    transport.write(COMMAND)

    assert transport.read() == REPLY
    assert planted.log == [*OPENING, WRITE_COMMAND, READ]


def test_without_pyusb_open_is_a_controller_error(monkeypatch):
    monkeypatch.delenv("LASERSTATION_FORBID_USB", raising=False)
    monkeypatch.setitem(sys.modules, "usb", None)  # makes "import usb.core" fail
    monkeypatch.setitem(sys.modules, "usb.core", None)
    transport = UsbTransport()
    with pytest.raises(ControllerError, match="pyusb") as caught:
        transport.open()
    assert not isinstance(caught.value, ControllerNotFound)
    assert transport.is_open is False


# ---------------------------------------------------------------- controller_present


@pytest.mark.parametrize(("device_count", "expected"), [(0, False), (1, True), (2, True)])
def test_controller_present_looks_and_never_claims(fake_usb, device_count, expected):
    core = fake_usb(device_count)
    assert controller_present(usb_core=core) is expected
    assert core.log == [FIND]


def test_controller_present_looks_for_the_ids_it_was_given(fake_usb):
    core = fake_usb()
    controller_present(0x1234, 0x5678, usb_core=core)
    assert core.log == [("find", True, (("idProduct", 0x5678), ("idVendor", 0x1234)))]


@pytest.mark.parametrize(
    "error", [FakeUSBError("Access denied", -3, 13), FakeNoBackendError("No backend available")]
)
def test_controller_present_does_not_call_a_failed_search_absent(fake_usb, error):
    core = fake_usb()
    core.find_error = error
    with pytest.raises(ControllerError) as caught:
        controller_present(usb_core=core)
    assert not isinstance(caught.value, ControllerNotFound)
    assert caught.value.__cause__ is error


def test_controller_present_obeys_the_usb_guard(fake_usb, monkeypatch):
    planted = fake_usb()
    plant_usb_package(monkeypatch, planted)
    monkeypatch.setenv("LASERSTATION_FORBID_USB", "1")
    with pytest.raises(ControllerError, match="LASERSTATION_FORBID_USB"):
        controller_present()
    assert planted.log == []


def test_controller_present_imports_usb_core_lazily_without_the_guard(fake_usb, monkeypatch):
    planted = fake_usb()
    plant_usb_package(monkeypatch, planted)
    monkeypatch.delenv("LASERSTATION_FORBID_USB", raising=False)
    assert controller_present() is True
    assert planted.log == [FIND]


# ------------------------------------------------------------------------- the shape


def test_usb_transport_is_a_transport(fake_usb):
    assert isinstance(UsbTransport(usb_core=fake_usb()), Transport)


def test_importing_the_module_does_not_import_pyusb():
    # In a fresh interpreter, because this one has pyusb loaded already (by conftest).
    code = (
        "import sys; import laserstation.lmc.transport; "
        "sys.exit(1 if any(n == 'usb' or n.startswith('usb.') for n in sys.modules) else 0)"
    )
    src = Path(laserstation.__file__).resolve().parents[1]
    result = subprocess.run([sys.executable, "-c", code], cwd=src, check=False)
    assert result.returncode == 0


def test_real_pyusb_has_the_shape_the_fake_has():
    """The fake above is only worth something if pyusb really looks like it."""
    core = pytest.importorskip("usb.core")
    util = pytest.importorskip("usb.util")
    assert core.util is util
    for name in ("claim_interface", "release_interface", "dispose_resources"):
        assert callable(getattr(core.util, name))
    assert issubclass(core.USBTimeoutError, core.USBError)
    assert issubclass(core.USBError, OSError)
    assert not issubclass(core.NoBackendError, core.USBError)
    for name in (
        "set_configuration",
        "is_kernel_driver_active",
        "detach_kernel_driver",
        "write",
        "read",
    ):
        assert callable(getattr(core.Device, name))
