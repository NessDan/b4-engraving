"""Telling systemd how the station service is doing, with the standard library only.

The station service is ``Type=notify`` with a watchdog (``deploy/laser-station.service``,
station-addendum.md section 1). systemd gives the address of its socket in
``$NOTIFY_SOCKET``; each message is one datagram such as ``READY=1``. An address that starts
with ``@`` is in Linux's abstract namespace. When ``$NOTIFY_SOCKET`` is not set (the dev PC,
the tests, a run by hand) nothing is sent and nothing is said.

A message that cannot be sent is logged once and never raised: systemd's watchdog notices a
station that has stopped talking, which is what it is for.
"""

from __future__ import annotations

import logging
import os
import socket
from collections.abc import Mapping

READY = "READY=1"
WATCHDOG = "WATCHDOG=1"
STOPPING = "STOPPING=1"

_LOG = logging.getLogger(__name__)


class Notifier:
    """Sends notifications to the systemd that started this process, if one did."""

    def __init__(self, environ: Mapping[str, str] | None = None) -> None:
        source = os.environ if environ is None else environ
        self._address = source.get("NOTIFY_SOCKET", "")
        self._warned = False

    @property
    def enabled(self) -> bool:
        return self._address != ""

    def ready(self) -> bool:
        return self.send(READY)

    def watchdog(self) -> bool:
        return self.send(WATCHDOG)

    def stopping(self) -> bool:
        return self.send(STOPPING)

    def status(self, text: str) -> bool:
        return self.send("STATUS=" + " ".join(text.split()))

    def send(self, message: str) -> bool:
        """Send one notification. True if it went; False if there is no systemd to tell or
        it could not be sent."""
        if not self._address:
            return False
        address = self._address
        if address.startswith("@"):
            address = "\0" + address[1:]
        family = getattr(socket, "AF_UNIX", None)
        try:
            if family is None:
                raise OSError("this system has no Unix sockets")
            with socket.socket(family, socket.SOCK_DGRAM) as sock:
                sock.connect(address)
                sock.sendall(message.encode("utf-8"))
        except OSError as error:
            if not self._warned:
                self._warned = True
                _LOG.warning("Could not tell systemd how the station is doing: %s", error)
            return False
        return True
