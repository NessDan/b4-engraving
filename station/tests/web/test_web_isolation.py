"""The web page's server must not be able to reach the laser: it imports nothing of the laser
side, nothing that parses artwork, and never the demo. Only its child process (Task 3) may load
the geometry and the planner, and that child has no laser either."""

from __future__ import annotations

import ast
import json
import os
import subprocess
import sys
from pathlib import Path

import laserstation

PACKAGE = Path(laserstation.__file__).resolve().parent
WEB = PACKAGE / "web"

FORBIDDEN = (
    "usb",
    "laserstation.lmc",
    "laserstation.interlock",
    "laserstation.jobs",
    "laserstation.geometry",
    "laserstation.ui",
    "laserstation.config",
    "laserstation.station",
    "laserstation.stationd",
    "laserstation.laserloop",
    "laserstation.commands",
    "laserstation.webdemo",
    "svgelements",
    "numpy",
    "shapely",
    "PIL",
)
"""What the server process must never load. The child (``web/child.py``) is checked apart."""

ALLOWED_OWN = ("laserstation.errors", "laserstation.model", "laserstation.spool")
"""Besides ``laserstation`` itself (``__version__``) and the web package."""

SCRIPT = """
import importlib, json, sys
for name in json.loads(sys.argv[1]):
    importlib.import_module(name)
forbidden = json.loads(sys.argv[2])
found = sorted(
    name for name in sys.modules
    if any(name == f or name.startswith(f + ".") for f in forbidden)
)
print(json.dumps(found))
"""


def server_modules() -> list[str]:
    names = ["laserstation.web"]
    names += [
        f"laserstation.web.{path.stem}"
        for path in sorted(WEB.glob("*.py"))
        if path.stem not in ("__init__", "child")
    ]
    if (PACKAGE / "webd.py").exists():
        names.append("laserstation.webd")
    return names


def server_files() -> list[Path]:
    files = [path for path in sorted(WEB.glob("*.py")) if path.stem != "child"]
    if (PACKAGE / "webd.py").exists():
        files.append(PACKAGE / "webd.py")
    return files


def imports_of(source: str, package: str) -> set[str]:
    """Every module a file imports, and each name it takes from one, as dotted names."""
    names: set[str] = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                base = package.rsplit(".", node.level - 1)[0] if node.level > 1 else package
                module = f"{base}.{node.module}" if node.module else base
            else:
                module = node.module or ""
            names.add(module)
            names.update(f"{module}.{alias.name}" for alias in node.names)
    return names


def own_name_allowed(name: str) -> bool:
    if name in ("laserstation", "laserstation.__version__"):
        return True
    if name == "laserstation.web" or name.startswith("laserstation.web."):
        return not name.startswith("laserstation.web.child")
    return any(name == own or name.startswith(own + ".") for own in ALLOWED_OWN)


def test_importing_the_server_side_in_a_fresh_process_loads_nothing_of_the_laser() -> None:
    env = dict(os.environ)
    env["PYTHONPATH"] = str(PACKAGE.parent)
    result = subprocess.run(
        [sys.executable, "-c", SCRIPT, json.dumps(server_modules()), json.dumps(FORBIDDEN)],
        capture_output=True,
        text=True,
        env=env,
        timeout=120,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == []


def test_web_files_import_only_the_standard_library_and_allowed_modules() -> None:
    files = server_files()
    assert files
    for path in files:
        for name in imports_of(path.read_text(encoding="utf-8"), "laserstation.web"):
            top = name.split(".")[0]
            if top == "laserstation":
                assert own_name_allowed(name), f"{path.name} imports {name}"
            elif top != "__future__":
                assert top in sys.stdlib_module_names, f"{path.name} imports {name}"


def test_nothing_but_webdemo_starts_the_demo() -> None:
    for path in sorted(PACKAGE.rglob("*.py")):
        if path.name == "webdemo.py" or "tests" in path.parts:
            continue
        names = imports_of(path.read_text(encoding="utf-8"), "laserstation")
        assert not any(name.startswith("laserstation.webdemo") for name in names), path


def test_the_import_check_can_see_a_forbidden_import() -> None:
    source = "from laserstation.lmc import link\nimport numpy\nfrom . import child\n"
    names = imports_of(source, "laserstation.web")
    assert "laserstation.lmc.link" in names
    assert "numpy" in names
    assert not own_name_allowed("laserstation.lmc.link")
    assert not own_name_allowed("laserstation.web.child")
    assert own_name_allowed("laserstation.spool")
    assert own_name_allowed("laserstation.web.settings")
