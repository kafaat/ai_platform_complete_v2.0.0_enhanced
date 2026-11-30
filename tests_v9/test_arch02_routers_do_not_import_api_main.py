"""ARCH-02: no platform router depends on the bootstrap module ``api.main``.

Routers used to import their shared dependencies from ``api.main``, which made the bootstrap a
provider for every router and required the late-registration cycle
``main -> router_registry -> router -> main``. The shared dependencies now live in
``api.platform_runtime``. This guard keeps the reverse direction at zero.
"""

from __future__ import annotations

import ast
import os
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[1]
PLATFORM = ROOT / "services" / "sahool-platform"
ROUTERS = PLATFORM / "api" / "routers"
RUNTIME = PLATFORM / "api" / "platform_runtime.py"


def _imports_of_api_main(source: str) -> list[int]:
    """Line numbers of every static or dynamic import of ``api.main`` in ``source``."""
    hits: list[int] = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.ImportFrom) and node.level == 0:
            if node.module == "api.main" or (
                node.module == "api" and any(a.name == "main" for a in node.names)
            ):
                hits.append(node.lineno)
        elif isinstance(node, ast.ImportFrom) and node.level > 0:
            if node.module == "main" or (
                node.module is None and any(a.name == "main" for a in node.names)
            ):
                hits.append(node.lineno)
        elif isinstance(node, ast.Import):
            if any(a.name == "api.main" for a in node.names):
                hits.append(node.lineno)
        elif isinstance(node, ast.Call) and node.args:
            first = node.args[0]
            if isinstance(first, ast.Constant) and first.value == "api.main":
                hits.append(node.lineno)
    return sorted(hits)


def test_the_detector_sees_every_spelling_of_the_import():
    spellings = [
        "from api.main import get_pool",
        "from api import main",
        "from api import main as m",
        "import api.main",
        "import api.main as m",
        "from ..main import get_pool",
        "from .. import main",
        '__import__("api.main", fromlist=["x"])',
        'importlib.import_module("api.main")',
        "def f():\n    from api.main import get_pool",
    ]
    for spelling in spellings:
        assert _imports_of_api_main(spelling), spelling
    assert not _imports_of_api_main("from api.platform_runtime import get_pool")
    assert not _imports_of_api_main("from api.main_models import X")


def test_no_router_imports_api_main():
    offenders = {
        path.name: lines
        for path in sorted(ROUTERS.glob("*.py"))
        if (lines := _imports_of_api_main(path.read_text(encoding="utf-8")))
    }
    assert not offenders, (
        "routers must take shared dependencies from api.platform_runtime (or the module that "
        f"defines them), not from api.main: {offenders}"
    )


def test_the_runtime_module_depends_on_neither_the_bootstrap_nor_a_router():
    tree = ast.parse(RUNTIME.read_text(encoding="utf-8"))
    assert not _imports_of_api_main(RUNTIME.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module:
            assert not node.module.startswith("api.routers"), node.lineno
            assert node.module != "api.router_registry", node.lineno


def test_every_router_imports_and_mounts_without_loading_api_main():
    """Executed, not read: a fresh interpreter imports and mounts every router module."""
    script = """
import importlib, pathlib, sys
from fastapi import FastAPI
app = FastAPI()
mounted = 0
for path in sorted(pathlib.Path("api/routers").glob("*.py")):
    if path.stem == "__init__":
        continue
    module = importlib.import_module(f"api.routers.{path.stem}")
    assert "api.main" not in sys.modules, path.stem
    router = getattr(module, "router", None)
    if router is not None:
        app.include_router(router)
        mounted += 1
assert "api.main" not in sys.modules
print(mounted, len(app.routes))
"""
    env = {**os.environ, "PYTHONPATH": os.pathsep.join([str(PLATFORM), str(ROOT)])}
    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=PLATFORM,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=300,
    )
    assert proc.returncode == 0, proc.stderr[-2000:]
    mounted, routes = (int(v) for v in proc.stdout.strip().splitlines()[-1].split())
    assert mounted >= 140 and routes >= 500, proc.stdout


def test_assigning_a_moved_name_on_api_main_reaches_the_module_routers_read():
    """The transitional alias: a replacement set on ``api.main`` must not silently not apply."""
    script = """
import api.main as main
from api import platform_runtime as runtime
sentinel = object()
original = runtime._DB_POOL
main._DB_POOL = sentinel
assert runtime._DB_POOL is sentinel and main._DB_POOL is sentinel
main._DB_POOL = original
assert runtime._DB_POOL is original and main._DB_POOL is original
replacement = lambda user: None
keep = runtime.tenant_connection
main.tenant_connection = replacement
assert runtime.tenant_connection is replacement
main.tenant_connection = keep
assert runtime.tenant_connection is keep
print("ok")
"""
    env = {**os.environ, "PYTHONPATH": os.pathsep.join([str(PLATFORM), str(ROOT)])}
    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=PLATFORM,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=300,
    )
    assert proc.returncode == 0, proc.stderr[-2000:]
    assert proc.stdout.strip().endswith("ok")
