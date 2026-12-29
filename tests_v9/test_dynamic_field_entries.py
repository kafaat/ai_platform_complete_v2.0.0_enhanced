"""Integration-inventory regression, restricted to the affected dynamic entries."""

import importlib
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit


def test_discovered_field_tools_and_lifecycle_probe(monkeypatch):
    from scripts.ci import platform_module_reachability_guard as guard

    root = Path(__file__).resolve().parents[1]
    platform = root / "services/sahool-platform"
    monkeypatch.syspath_prepend(str(platform))
    files = {
        path.relative_to(platform).as_posix(): path
        for path in (platform / "core/agri_tools").rglob("*.py")
    }
    files["core/agri_tools/tools/_internal.py"] = Path(__file__)
    reached = guard.import_graph(files)["core/agri_tools/registry.py"]
    assert "core/agri_tools/tools/_internal.py" not in reached
    registry = importlib.import_module("core.agri_tools")
    for tool in ("pivot_coverage", "irrigation_volume", "polygon_area", "index_explorer"):
        assert f"core/agri_tools/tools/{tool}.py" in reached
        assert (
            registry.get_tool("vegetation_index_explorer" if tool == "index_explorer" else tool)
            is not None
        )
    assert registry.run_tool("pivot_coverage", {"radius_m": 112})["effective_radius_m"] == 112
    target = "api.irrigation_reservation_lifecycle_worker"
    assert f"python -m {target} --probe" in guard._compose_service_commands(
        root / "docker-compose.v9.yml"
    )
    worker = importlib.import_module(target)
    monkeypatch.setattr(worker, "run_probe", lambda: 17)
    assert worker.main(["--probe"]) == 17


def test_read_only_archive_flags_incomplete_and_changed_rows(monkeypatch):
    import json
    import os
    import subprocess
    import sys

    root = Path(__file__).resolve().parents[1]
    monkeypatch.syspath_prepend(str(root / "services/sahool-platform"))
    from core.execution_ledger_entry import build_ledger_entry

    row = {"decision_id": "private", "exec_status": "executed", "tenant_id": "tenant"}
    receipt = build_ledger_entry(row, outcome="executed", recorded_at="2026-02-03T02:00:00Z")
    receipt["tenant_id"] = "tenant"
    lines = [
        {"decision": row, "ledger": receipt},
        {"decision": row, "ledger": {**receipt, "detail": {"changed": True}}},
        {"decision": {**row, "exec_status": "queued"}},
    ]
    result = subprocess.run(
        [sys.executable, str(root / "scripts/ops/audit_dispatch_history.py")],
        input="".join(json.dumps(r) + "\n" for r in lines),
        capture_output=True,
        encoding="utf-8",
        env={**os.environ, "PYTHONIOENCODING": "utf-8"},
        timeout=10,
    )
    assert result.returncode == 1 and not result.stderr
    assert "private" not in result.stdout
    assert [json.loads(line) for line in result.stdout.splitlines()] == [
        {"line": 2, "findings": ["receipt_digest_mismatch"]},
        {"line": 3, "findings": ["unresolved_at_retirement"]},
        {"rows": 3, "flagged": 2},
    ]
