"""The web page's service:
``python -m laserstation.webd [--config PATH] [serve | set-password | clear-password]``.

``serve`` (the default) loads ``web.toml`` (``web.settings``), opens the page's own database in
``state_dir``, follows the station once a second (``web.tracker``) and serves the page
(``web.server``) until SIGTERM or SIGINT (on Windows also CTRL_BREAK, which is how a test stops
it there). It has the network and no laser: nothing it imports reaches the laser side, and its
systemd unit (``deploy/laser-web.service``) gives it no devices.

``set-password`` asks for the page's password twice (or reads one line when standard input is
not a terminal) and keeps its scrypt hash in the page's database. ``clear-password`` removes any
stored password hash and switches the studio to passwordless mode. Run either as the page's own
user (``laserweb``).

- Logging goes to standard output, one line per record, for journald.
- A configuration that cannot be used ends it at once with one sentence on standard error and
  exit code 2; systemd starts it again later.
"""

from __future__ import annotations

import argparse
import getpass
import logging
import os
import signal
import sqlite3
import sys
import threading
import time
from collections.abc import Sequence
from types import FrameType

from laserstation import __version__
from laserstation.errors import ConfigError
from laserstation.spool import Spool
from laserstation.web.auth import LoginThrottle, Sessions, hash_password, password_problem
from laserstation.web.runner import ChildRunner
from laserstation.web.server import WebApp, make_server
from laserstation.web.settings import (
    DEFAULT_WEB_CONFIG,
    WebConfig,
    load_web_config,
    station_config_path,
)
from laserstation.web.stationfile import SettingsFile
from laserstation.web.store import WebStore
from laserstation.web.tracker import LatestView, Tracker

CONFIG_ERROR_EXIT = 2
REFUSED_EXIT = 1
DATABASE_NAME = "web.db"
POLL_S = 1.0
COMPLAIN_EVERY_S = 60.0

_LOG = logging.getLogger("laserstation.webd")
"""Named, not ``__name__``: run with ``-m`` this module is ``__main__``."""


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m laserstation.webd",
        description="The engraving station's web page (no laser: only the pedal fires).",
    )
    parser.add_argument("--config", default=DEFAULT_WEB_CONFIG, help="the page's configuration")
    parser.add_argument(
        "command",
        nargs="?",
        default="serve",
        choices=("serve", "set-password", "clear-password", "reset-auth"),
    )
    args = parser.parse_args(argv)
    try:
        config = load_web_config(args.config)
    except ConfigError as exc:
        sys.stderr.write(f"{exc}\n")
        return CONFIG_ERROR_EXIT
    if args.command == "set-password":
        return _set_password(config)
    if args.command == "clear-password":
        return _clear_password(config)
    if args.command == "reset-auth":
        return _reset_auth(config)
    return _serve(config)


def _set_password(config: WebConfig) -> int:
    if sys.stdin.isatty():
        try:
            password = getpass.getpass("The web page's password: ")
            again = getpass.getpass("The same again: ")
        except (KeyboardInterrupt, EOFError):
            sys.stderr.write("\nNothing was changed.\n")
            return REFUSED_EXIT
        if again != password:
            sys.stderr.write("The two passwords differ; nothing was changed.\n")
            return REFUSED_EXIT
    else:
        password = sys.stdin.readline().rstrip("\r\n")
    problem = password_problem(password)
    if problem is not None:
        sys.stderr.write(f"{problem}\n")
        return REFUSED_EXIT
    try:
        config.state_dir.mkdir(parents=True, exist_ok=True)
        store = WebStore(config.state_dir / DATABASE_NAME)
    except (OSError, sqlite3.Error) as exc:
        sys.stderr.write(f"The page's folder {config.state_dir} cannot be used: {exc}.\n")
        return CONFIG_ERROR_EXIT
    try:
        store.set_password_hash(hash_password(password))
    finally:
        store.close()
    sys.stdout.write("The web page's password is set.\n")
    return 0


def _clear_password(config: WebConfig) -> int:
    try:
        config.state_dir.mkdir(parents=True, exist_ok=True)
        store = WebStore(config.state_dir / DATABASE_NAME)
    except (OSError, sqlite3.Error) as exc:
        sys.stderr.write(f"The page's folder {config.state_dir} cannot be used: {exc}.\n")
        return CONFIG_ERROR_EXIT
    try:
        store.set_passwordless()
    finally:
        store.close()
    sys.stdout.write("The web page now runs without a password.\n")
    return 0


def _reset_auth(config: WebConfig) -> int:
    try:
        config.state_dir.mkdir(parents=True, exist_ok=True)
        store = WebStore(config.state_dir / DATABASE_NAME)
    except (OSError, sqlite3.Error) as exc:
        sys.stderr.write(f"The page's folder {config.state_dir} cannot be used: {exc}.\n")
        return CONFIG_ERROR_EXIT
    try:
        store.reset_auth()
    finally:
        store.close()
    sys.stdout.write("The web page's access choice is reset to first-boot onboarding.\n")
    return 0


def _serve(config: WebConfig) -> int:
    if not config.spool_dir.is_dir():
        sys.stderr.write(f"The spool folder {config.spool_dir} does not exist.\n")
        return CONFIG_ERROR_EXIT
    try:
        config.state_dir.mkdir(parents=True, exist_ok=True)
        store = WebStore(config.state_dir / DATABASE_NAME)
    except (OSError, sqlite3.Error) as exc:
        sys.stderr.write(f"The page's folder {config.state_dir} cannot be used: {exc}.\n")
        return CONFIG_ERROR_EXIT
    _log_to_standard_output()
    spool = Spool(config.spool_dir)
    tracker = Tracker(spool, store, spool_dir=config.spool_dir, run_status=config.run_status)
    latest = LatestView()
    station_file = station_config_path(config, os.environ)
    app = WebApp(
        config,
        store=store,
        runner=ChildRunner(),
        spool=spool,
        settings=SettingsFile(station_file).get,
        sessions=Sessions(),
        throttle=LoginThrottle(),
        view=latest.get,
    )
    try:
        server = make_server(app, config)
    except OSError as exc:
        sys.stderr.write(
            f"The web page could not listen on {config.listen} port {config.port}: "
            f"{exc.strerror or exc}.\n"
        )
        store.close()
        return CONFIG_ERROR_EXIT
    stop = threading.Event()
    _stop_on_signals(stop)
    _poll_once(tracker, latest, {})
    follower = threading.Thread(target=_follow, args=(tracker, latest, stop), daemon=True)
    serving = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.5})
    follower.start()
    serving.start()
    _LOG.info(
        "The web page started (version %s) on %s port %d, with the station's settings from %s%s.",
        __version__,
        config.listen,
        config.port,
        station_file,
        "" if config.require_password else " with passwords disabled (require_password = false)",
    )
    try:
        while not stop.is_set():
            stop.wait(0.5)
    finally:
        server.shutdown()
        server.server_close()
        serving.join(10)
        follower.join(10)
        store.close()
    _LOG.info("The web page stopped.")
    return 0


def _follow(tracker: Tracker, latest: LatestView, stop: threading.Event) -> None:
    said: dict[str, float] = {}
    while not stop.wait(POLL_S):
        _poll_once(tracker, latest, said)


def _poll_once(tracker: Tracker, latest: LatestView, said: dict[str, float]) -> None:
    try:
        latest.set(tracker.poll())
    except Exception:
        now = time.monotonic()
        if now - said.get("poll", -COMPLAIN_EVERY_S) >= COMPLAIN_EVERY_S:
            said["poll"] = now
            _LOG.exception("Following the station failed; the page keeps trying.")


def _log_to_standard_output() -> None:
    root = logging.getLogger()
    if not any(isinstance(h.formatter, _OneLine) for h in root.handlers):
        handler = logging.StreamHandler(sys.stdout)
        handler.setFormatter(_OneLine("%(levelname)s %(name)s: %(message)s"))
        root.addHandler(handler)
    root.setLevel(logging.INFO)


class _OneLine(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        return super().format(record).replace("\r", "\\r").replace("\n", "\\n")


def _stop_on_signals(stop: threading.Event) -> None:
    """Each stop signal only sets ``stop``: nothing that takes a lock runs in the handler."""

    def ask_to_stop(_signum: int, _frame: FrameType | None) -> None:
        stop.set()

    for name in ("SIGTERM", "SIGINT", "SIGBREAK"):
        number = getattr(signal, name, None)
        if number is not None:
            signal.signal(number, ask_to_stop)


if __name__ == "__main__":
    sys.exit(main())
