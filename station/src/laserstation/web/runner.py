"""Runs the web page's child process (``web.child``), one at a time, with a time limit.

The server never parses an upload itself: it hands the bytes to a fresh child process in a
temporary folder and reads back a small JSON answer, strictly. The child's own refusal comes
back as ``ChildError`` with its sentence; a child that is too slow, crashes or answers
nonsense is ``ChildError`` with a fixed sentence, and its folder is removed either way.

One child at a time: the Pi has 1 GB and the station's own worker may be preparing a job.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import threading
from collections.abc import Mapping
from pathlib import Path

import laserstation
from laserstation.errors import ArtworkError
from laserstation.web.stationfile import StationSettings

DEFAULT_TIMEOUT_S = 60.0
MAX_RESULT_BYTES = 8_000_000
MAX_PROFILE_BYTES = 1_000_000
TOO_SLOW = "This design took too long to prepare."
CRASHED = "This design could not be prepared."


class ChildError(ArtworkError):
    """The upload could not be inspected or converted. The message is one plain sentence."""


class ChildRunner:
    def __init__(self, *, work_dir: Path | None = None, timeout_s: float = DEFAULT_TIMEOUT_S):
        self._work_dir = work_dir
        self._timeout_s = timeout_s
        self._lock = threading.Lock()

    def inspect(self, data: bytes, settings: StationSettings) -> dict[str, object]:
        """The upload's natural size and colours (``web.child``). Raises ``ChildError``."""
        result, _profile = self._run("inspect", data, {}, settings)
        return result

    def convert(
        self, data: bytes, params: Mapping[str, object], settings: StationSettings
    ) -> tuple[dict[str, object], bytes | None]:
        """The upload placed and converted: (result, profile or None). A refusal by the
        converter, the profile or the planner is in ``result["refusal"]``; only a child that
        failed raises ``ChildError``."""
        return self._run("convert", data, params, settings)

    def testgrid(
        self, params: Mapping[str, object], settings: StationSettings
    ) -> tuple[dict[str, object], bytes | None]:
        """Validate, auto-center and preview a test grid: (result, thumbnail SVG or None)."""
        return self._run("testgrid", b"", params, settings)

    def _run(
        self,
        op: str,
        data: bytes,
        params: Mapping[str, object],
        settings: StationSettings,
    ) -> tuple[dict[str, object], bytes | None]:
        request = {"op": op, "params": dict(params), "station": settings.to_json()}
        with self._lock, tempfile.TemporaryDirectory(dir=self._work_dir) as name:
            folder = Path(name)
            (folder / "request.json").write_text(json.dumps(request), encoding="ascii")
            (folder / "upload.svg").write_bytes(data)
            env = dict(os.environ)
            env["PYTHONPATH"] = str(Path(laserstation.__file__).resolve().parent.parent)
            env["OPENBLAS_NUM_THREADS"] = "1"
            env["OMP_NUM_THREADS"] = "1"
            env["PYTHONDONTWRITEBYTECODE"] = "1"
            with open(folder / "stderr.txt", "wb") as errors:
                try:
                    finished = subprocess.run(
                        [sys.executable, "-P", "-m", "laserstation.web.child", str(folder)],
                        cwd=folder,
                        env=env,
                        stdin=subprocess.DEVNULL,
                        stdout=subprocess.DEVNULL,
                        stderr=errors,
                        timeout=self._timeout_s,
                        check=False,
                    )
                except subprocess.TimeoutExpired:
                    raise ChildError(TOO_SLOW) from None
            if finished.returncode != 0:
                raise ChildError(CRASHED)
            result = _read_result(folder / "result.json")
            profile_path = folder / "profile.svg"
            profile = None
            if profile_path.is_file():
                profile = profile_path.read_bytes()
                if len(profile) > MAX_PROFILE_BYTES:
                    raise ChildError("The converted design is larger than the station accepts.")
        if result.get("ok") is not True:
            refusal = result.get("refusal")
            raise ChildError(refusal if isinstance(refusal, str) and refusal else CRASHED)
        del result["ok"]
        return result, profile


def _read_result(path: Path) -> dict[str, object]:
    try:
        data = path.read_bytes()
    except OSError:
        raise ChildError(CRASHED) from None
    if len(data) > MAX_RESULT_BYTES or not data.isascii():
        raise ChildError(CRASHED)
    try:
        result = json.loads(data.decode("ascii"))
    except ValueError:
        raise ChildError(CRASHED) from None
    if not isinstance(result, dict):
        raise ChildError(CRASHED)
    return result
