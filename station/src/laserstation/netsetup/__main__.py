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
    daemon = NetsetupDaemon(config, network=network, auth=auth)
    _install_signal_handlers(daemon)
    daemon.run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
