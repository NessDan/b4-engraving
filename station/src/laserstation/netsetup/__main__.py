"""CLI entrypoint for the Wi-Fi auto-hotspot service: ``python -m laserstation.netsetup``."""

from __future__ import annotations

import argparse
import logging
import signal
import sys
from collections.abc import Sequence
from pathlib import Path
from types import FrameType

from laserstation.errors import ConfigError
from laserstation.netsetup.config import (
    DEFAULT_NETSETUP_CONFIG,
    NetsetupConfig,
    load_netsetup_config,
)
from laserstation.netsetup.daemon import NetsetupDaemon
from laserstation.netsetup.nm import NmcliBackend, WebdAuthBackend

CONFIG_ERROR_EXIT = 2


class _OneLine(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        return super().format(record).replace("\r", "\\r").replace("\n", "\\n")


def _configure_logging() -> None:
    root = logging.getLogger()
    if not any(isinstance(h.formatter, _OneLine) for h in root.handlers):
        handler = logging.StreamHandler(sys.stdout)
        handler.setFormatter(_OneLine("%(levelname)s %(name)s: %(message)s"))
        root.addHandler(handler)
    root.setLevel(logging.INFO)


def _install_signal_handlers(daemon: NetsetupDaemon) -> None:
    def _handle(_signum: int, _frame: FrameType | None) -> None:
        daemon.request_stop()

    for name in ("SIGTERM", "SIGINT", "SIGBREAK"):
        sig = getattr(signal, name, None)
        if sig is not None:
            signal.signal(sig, _handle)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m laserstation.netsetup",
        description="Wi-Fi auto-hotspot and captive portal for the engraving station.",
    )
    parser.add_argument(
        "--config",
        default=None,
        help=f"path to netsetup.toml (default: {DEFAULT_NETSETUP_CONFIG} if present)",
    )
    parser.add_argument(
        "command",
        nargs="?",
        default="serve",
        choices=("serve", "forget-wifi"),
        help="run the auto-hotspot daemon (default) or forget saved Wi-Fi profiles",
    )
    parser.add_argument(
        "--reset-studio-access",
        action="store_true",
        help="with forget-wifi, also reset Studio Access back to first-boot onboarding",
    )
    args = parser.parse_args(argv)

    try:
        if args.config is not None:
            config = load_netsetup_config(args.config)
        elif Path(DEFAULT_NETSETUP_CONFIG).exists():
            config = load_netsetup_config(DEFAULT_NETSETUP_CONFIG)
        else:
            config = NetsetupConfig()
    except ConfigError as exc:
        sys.stderr.write(f"{exc}\n")
        return CONFIG_ERROR_EXIT

    _configure_logging()
    network = NmcliBackend(config)
    auth = WebdAuthBackend(config.web_config, config.web_user)

    if args.command == "forget-wifi":
        if args.reset_studio_access:
            ok, err = auth.reset_access()
            if not ok:
                sys.stderr.write(f"{err}\n")
                return 1
            sys.stdout.write("Studio access reset to first-boot onboarding.\n")
        removed = network.forget_all_wifi()
        if removed:
            sys.stdout.write(f"Cleared {len(removed)} Wi-Fi profile(s): {', '.join(removed)}.\n")
        else:
            sys.stdout.write("No saved Wi-Fi profiles found (cloud-init/netplan cleaned).\n")
        sys.stdout.write(
            f"Reboot (or unplug Ethernet) to start the {config.hotspot_ssid} setup hotspot.\n"
        )
        return 0

    daemon = NetsetupDaemon(config, network=network, auth=auth)
    _install_signal_handlers(daemon)
    daemon.run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
