"""Only the two affected edges and their concrete clients."""

from __future__ import annotations

import ast
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

pytestmark = pytest.mark.unit

PLATFORM = Path(__file__).resolve().parents[1] / "services/sahool-platform"


@pytest.mark.parametrize("reverse", [False, True])
def test_freshness_contract_both_import_orders(reverse):
    modules = ["api.freshness_store", "api.routers.field_ai_context"]
    source = "\n".join("import " + m for m in modules[:: -1 if reverse else 1])
    source += """
from api.routers import field_ai_context as route, operational_truth
from api import freshness_store as store
assert route._freshness_score is store._freshness_score
assert store.HistoricalWeatherIn is operational_truth.HistoricalWeatherIn
assert store.HistoricalWeatherPayload is operational_truth.HistoricalWeatherPayload
score = store._freshness_score
assert score([{}, {"d": "bad"}], ("d",)) is None
assert score([{"d": "2000-01-01"}], ("d",)) == 0.0
from datetime import UTC, datetime, timedelta
assert score([{"t": datetime.now(UTC)-timedelta(days=365)}], ("d","t")) == 0.5
"""
    env = dict(os.environ, PYTHONPATH=str(PLATFORM) + os.pathsep + os.environ.get("PYTHONPATH", ""))
    subprocess.run([sys.executable, "-c", source], check=True, env=env, timeout=30)


def test_freshness_dependency_and_field_reader_injection(monkeypatch):
    monkeypatch.syspath_prepend(str(PLATFORM))
    from core.field_intelligence_adapters import build_live_adapters

    tree = ast.parse((PLATFORM / "api/freshness_store.py").read_text(encoding="utf-8"))
    assert not any(
        isinstance(n, ast.ImportFrom) and (n.module or "").startswith("api.routers")
        for n in ast.walk(tree)
    )
    calls = []

    async def soil(**kwargs):
        calls.append(kwargs)
        return None

    def raster(field, **kwargs):
        calls.append({"field_id": field, "tenant_id": kwargs["tenant_id"]})
        return {"ndvi": 0.0}

    readers = build_live_adapters(soil_reader=soil, indices_reader=raster)
    request = SimpleNamespace(field_id="f1", tenant_id="t1", lat=15.4, lon=44.3)
    assert readers["soil_fn"](request) is None
    assert readers["sensing_fn"](request)["ndvi"] == 0.0
    request.tenant_id = None
    assert readers["soil_fn"](request) is readers["sensing_fn"](request) is None
    assert calls == [{"field_id": "f1", "tenant_id": "t1"}] * 2
