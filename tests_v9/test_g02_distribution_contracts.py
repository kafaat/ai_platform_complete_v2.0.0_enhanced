"""Evidence outside the platform-only route/worker graph for the G02 candidates."""

from __future__ import annotations

import ast
import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    "service,module,symbol,command",
    [
        (
            "rag-retrieval",
            "core.rag.production_qdrant",
            "HybridQdrantRetriever",
            ["python", "-m", "uvicorn", "main:app"],
        ),
        (
            "weather-signal-engine",
            "core.weather_overlay_pipeline",
            "build_signal_records",
            ["python", "main.py"],
        ),
    ],
)
def test_other_image_executes_a_platform_module(tmp_path, service, module, symbol, command):
    """Prove the COPY destination and import without inheriting the checkout's sys.path."""
    spec = yaml.safe_load((ROOT / "docker-compose.v9.yml").read_text(encoding="utf-8"))["services"][
        "sahool-" + service
    ]
    assert not spec.get("entrypoint") and not spec.get("command")
    build = spec["build"]
    assert build["context"] == "."
    lines = (ROOT / build["dockerfile"]).read_text(encoding="utf-8").splitlines()
    assert "WORKDIR /app" in lines
    (cmd,) = [json.loads(line[4:]) for line in lines if line.startswith("CMD ")]
    assert cmd[: len(command)] == command

    # Materialize only the Python sources needed by these two entry points.
    for line in lines:
        if not line.startswith("COPY "):
            continue
        _, src, dest = line.split()
        if not dest.startswith("/app/"):
            continue
        target = tmp_path / dest.removeprefix("/app/")
        if src == "services/sahool-platform/core":
            for item in ("__init__.py", "rag/__init__.py", "rag/production_qdrant.py"):
                (target / item).parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(ROOT / src / item, target / item)
        elif src.startswith("services/sahool-platform/core/") or (
            src.startswith("shared/") and src.endswith(".py")
        ):
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(ROOT / src, target)
        elif src.startswith("services/" + service + "/"):
            if src.endswith("/"):
                shutil.copyfile(ROOT / src / "main.py", target / "main.py")
            elif target == tmp_path / "main.py":
                shutil.copyfile(ROOT / src, target)
    entry = ast.parse((tmp_path / "main.py").read_text(encoding="utf-8"))
    assert any(
        isinstance(n, ast.ImportFrom)
        and n.module == module
        and any(a.name == symbol for a in n.names)
        for n in entry.body
    )
    assert any(
        isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id == symbol
        for n in ast.walk(entry)
    )
    subprocess.run(
        [
            sys.executable,
            "-I",
            "-S",
            "-c",
            f"import sys; sys.path.insert(0, {str(tmp_path)!r}); from {module} import {symbol}; assert callable({symbol})",
        ],
        cwd=tmp_path,
        check=True,
    )


def test_workspace_read_contract_catches_duplicates_and_missing_query():
    from scripts.ci.field_workspace_production_closure_gate import check_workspace_reads

    path = "/api/v1/irrigation/schedules?field_id={field_id}"
    source = (ROOT / "frontend/src/sections/fieldWorkspaceCompletionContract.ts").read_text(
        encoding="utf-8"
    )
    assert path in source
    measurement = "/api/v1/fields/{field_id}/workspace?section=measurements"
    assert measurement in source
    check_workspace_reads(source)
    for mutation in (
        source.replace(measurement, measurement.split("?")[0]),
        source.replace(measurement, measurement.replace("measurements", "overview")),
        source.replace(path, path.split("?")[0]),
        source.replace(path, f"{path}', '{path}"),
    ):
        with pytest.raises(SystemExit):
            check_workspace_reads(mutation)
