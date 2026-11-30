"""ARCH-04 — pure domain modules under ``core/`` do not depend on the API or on I/O libraries.

``core.economic_scenarios`` imported ``api.economic_state`` and
``core.historical_season_context`` imported ``api.season_simulation``: two pure calculations
owned by the outer layer. They now live in ``core``.

The rule is not applied to everything named ``core``. ``ADAPTERS`` lists the modules that
are HTTP/storage adapters by design and may import ``api``; a module joins that list by
being classified here, with its reason, not by default.
"""

from __future__ import annotations

import ast
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

PLATFORM = Path(__file__).resolve().parents[2] / "services" / "sahool-platform"
CORE = PLATFORM / "core"

# module (relative to core/) -> why it is an adapter and not domain logic
ADAPTERS = {
    "field_intelligence_adapters.py": "HTTP adapters to raster/soil owners; injected as "
    "callables into the field-intelligence coordinator",
}
PURE_AFTER_ARCH04 = (
    "core.economic_state",
    "core.economic_scenarios",
    "core.historical_season_context",
)
FORBIDDEN_AT_IMPORT = ("api", "fastapi", "httpx", "asyncpg", "redis")


def _api_imports(path: Path) -> list[str]:
    found = []
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            names = [node.module]
        elif isinstance(node, ast.Import):
            names = [alias.name for alias in node.names]
        else:
            continue
        found += [f"{n} (line {node.lineno})" for n in names if n == "api" or n.startswith("api.")]
    return found


def test_only_classified_adapters_under_core_import_the_api_layer():
    offenders = {
        str(path.relative_to(CORE)): imports
        for path in sorted(CORE.rglob("*.py"))
        if (imports := _api_imports(path)) and str(path.relative_to(CORE)) not in ADAPTERS
    }
    assert offenders == {}, offenders


def test_every_classified_adapter_still_exists_and_still_needs_its_exemption():
    for name in ADAPTERS:
        assert _api_imports(CORE / name), f"{name} no longer imports api: remove it from ADAPTERS"


@pytest.mark.parametrize("module", PURE_AFTER_ARCH04)
def test_the_moved_calculations_import_without_the_api_or_io_libraries(module):
    # A fresh interpreter: an earlier test in this process may already have loaded api.
    probe = (
        f"import sys, importlib; importlib.import_module({module!r}); "
        f"bad = sorted(m for m in sys.modules if m.split('.')[0] in {FORBIDDEN_AT_IMPORT!r}); "
        "print(bad); sys.exit(1 if bad else 0)"
    )
    result = subprocess.run(
        [sys.executable, "-c", probe],
        cwd=PLATFORM,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=120,
    )
    assert result.returncode == 0, result.stdout + result.stderr[-600:]
