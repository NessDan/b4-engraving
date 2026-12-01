"""Small shared file helpers for the station side: the station's lock file and atomic writes.

Kept out of ``spool``, ``net`` and ``web`` so their import boundaries stay untouched.
"""

from __future__ import annotations

import contextlib
import os
import secrets
import time
from pathlib import Path

LOCK_NAME = "stationd.lock"
"""The station's lock in ``run_dir``, shared by ``stationd``, ``safeoff`` and ``doctor``."""


class Lock:
    """An exclusive non-blocking lock on ``run_dir/stationd.lock``."""

    def __init__(self, fd: int) -> None:
        self._fd: int | None = fd

    def release(self) -> None:
        fd, self._fd = self._fd, None
        if fd is None:
            return
        with contextlib.suppress(OSError):
            if os.name == "nt":
                import msvcrt  # noqa: PLC0415  (Windows only: the dev PC)

                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
            else:
                import fcntl  # noqa: PLC0415  (POSIX only)

                fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def take_lock(run_dir: str | os.PathLike[str]) -> Lock | None:
    """Take ``run_dir/stationd.lock``; None if another process holds it.

    Raises ``OSError`` if ``run_dir`` does not exist or the lock file cannot be opened.
    """
    fd = os.open(Path(run_dir) / LOCK_NAME, os.O_RDWR | os.O_CREAT, 0o644)
    try:
        if os.name == "nt":
            import msvcrt  # noqa: PLC0415  (Windows only: the dev PC)

            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        else:
            import fcntl  # noqa: PLC0415  (POSIX only)

            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(fd)
        return None
    return Lock(fd)


def replace_file(temporary: Path, final: Path) -> None:
    """Atomically replace ``final`` with ``temporary``, retrying transient Windows locks."""
    for attempt in range(50):
        try:
            os.replace(temporary, final)
            return
        except PermissionError:
            if os.name != "nt" or attempt == 49:
                raise
            time.sleep(0.005)


def write_atomic(path: Path, data: bytes, *, mode: int | None = None) -> None:
    """Write ``data`` to ``path`` whole or not at all: a hidden synced sibling, then a rename."""
    temporary = path.with_name(f".{path.name}.{secrets.token_hex(4)}.tmp")
    try:
        with open(temporary, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        if mode is not None:
            os.chmod(temporary, mode)
        replace_file(temporary, path)
    finally:
        with contextlib.suppress(FileNotFoundError):
            temporary.unlink()
