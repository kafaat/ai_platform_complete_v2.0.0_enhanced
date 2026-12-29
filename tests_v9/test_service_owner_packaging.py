"""Import each caller's vendored commands with neither checkout nor site-packages visible."""

import shlex
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit
ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize(
    ("caller", "exports"),
    [
        ("auth", {"sahool-platform.owner_commands.identity": "register_founder"}),
        ("actuator-service", {"sahool-platform.owner_commands.automation": "record_trigger"}),
        (
            "raster-service",
            {
                "sahool-platform.owner_commands.imagery": "record_scene",
                "field-management-service.owner_commands.geometry_versions": "append_version",
            },
        ),
        (
            "weather-signal-engine",
            {
                "weather-service.owner_commands.weather_signals": "replace",
                "weather-service.overlay_archive": "ingest",
            },
        ),
    ],
)
def test_import_vendored_owner_commands(tmp_path, caller, exports):
    dockerfile = ROOT / "services" / caller / "Dockerfile"
    for line in dockerfile.read_text(encoding="utf-8").splitlines():
        if line == "COPY shared/ /app/shared/":
            shutil.copytree(
                ROOT / "shared", tmp_path / "shared", ignore=shutil.ignore_patterns("__pycache__")
            )
            continue
        if not line.startswith("COPY ") or not line.endswith(".py"):
            continue
        _, source, destination = shlex.split(line)
        if not destination.startswith(("/app/core/", "/app/services/", "/app/shared/")):
            continue
        target = tmp_path / Path(destination).relative_to("/app")
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ROOT / source, target)
    script = f"""
import importlib,sys
sys.path.insert(0,'.')
for module, symbol in {exports!r}.items():
    assert callable(getattr(importlib.import_module('services.' + module), symbol))
"""
    subprocess.run([sys.executable, "-I", "-S", "-c", script], cwd=tmp_path, check=True, timeout=10)
