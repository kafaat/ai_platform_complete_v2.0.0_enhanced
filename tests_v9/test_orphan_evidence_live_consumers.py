"""Source gates must follow the live consumer, not a retired implementation.

These are static wiring witnesses. They deliberately do not certify a running
weather worker, broker, crop engine, or the execution of a registered plugin.
"""

from __future__ import annotations

import ast
import json
from pathlib import Path

import pytest

from scripts.ci import execution_dependency_audit as audit
from scripts.ci import platform_module_reachability_guard as reachability
from scripts.ci import runtime_contract_gate as runtime

pytestmark = pytest.mark.unit
ROOT = Path(__file__).resolve().parents[1]
BRIEF_ROUTE = "services/sahool-platform/api/routers/productivity.py"


def test_daily_brief_witness_uses_the_mounted_product_consumer():
    assert runtime.daily_brief_consumer_failures(ROOT) == []


def test_unused_import_and_old_weather_token_cannot_hide_a_disconnected_brief(tmp_path):
    source = (ROOT / BRIEF_ROUTE).read_text(encoding="utf-8")
    source = source.replace("out = build_daily_ai_brief(", "out = disconnected_brief(")
    path = tmp_path / BRIEF_ROUTE
    path.parent.mkdir(parents=True)
    path.write_text(source, encoding="utf-8")
    old = tmp_path / "services/sahool-platform/core/daily_ai_brief.py"
    old.parent.mkdir(parents=True)
    old.write_text("weather_signal = 'still present in the retired owner'\n", encoding="utf-8")
    assert runtime.daily_brief_consumer_failures(tmp_path)


@pytest.mark.parametrize(
    ("before", "after"),
    [
        ("signals=payload.signals", "signals={}"),
        ("tasks=payload.tasks", "tasks=[]"),
        ('@router.post("/api/v1/fields/{field_id}/daily-ai-brief")', ""),
        (
            'out["input_source"] = "caller_supplied_signals_and_tasks"\n    return out',
            'out["input_source"] = "caller_supplied_signals_and_tasks"\n    return out\n\nrouter = APIRouter()',
        ),
        ("return out", "return {}"),
        ('out["input_source"]', 'out = {}\n    out["input_source"]'),
        ("out = build_daily_ai_brief(", "return {}\n    out = build_daily_ai_brief("),
        (
            '@router.post("/api/v1/fields/{field_id}/daily-ai-brief")',
            '@other.post("/api/v1/fields/{field_id}/daily-ai-brief")',
        ),
    ],
)
def test_missing_registration_forwarding_or_return_fails(tmp_path, before, after):
    path = tmp_path / BRIEF_ROUTE
    path.parent.mkdir(parents=True)
    path.write_text(
        (ROOT / BRIEF_ROUTE).read_text(encoding="utf-8").replace(before, after), encoding="utf-8"
    )
    assert runtime.daily_brief_consumer_failures(tmp_path)


def test_agriai_consumer_is_declared_without_claiming_model_certification():
    contracts = json.loads(
        (ROOT / "config/service_feature_ui_contracts.json").read_text(encoding="utf-8")
    )
    row = next(item for item in contracts["services"] if item["service"] == "agriai-engine")
    assert row["wiring_disposition"] == "consumed"
    assert any(
        "services/supervisor-agent/skills/crop_model_skill.py" in group["roots"]
        and "/v1/simulate" in group["patterns"]
        for group in row["evidence"]
    )
    assert row["classification"] == "experimental-model-runtime"
    assert any(group["kind"] == "activation-safety-contract" for group in row["evidence"])


def test_healed_modules_are_no_longer_exempt_from_reachability():
    verdicts = reachability.classify()
    assert not {
        name
        for name in reachability.FROZEN_UNREACHABLE | reachability.INHERITED_UNREACHABLE
        if verdicts.get(name) in reachability.COUNTABLE
    }


def test_tool_registration_references_the_actual_registry_and_callback():
    tools_dir = ROOT / "services/sahool-platform/core/agri_tools/tools"
    for name in (
        "fertilizer",
        "index_explorer",
        "irrigation_volume",
        "pivot_coverage",
        "polygon_area",
    ):
        path = tools_dir / f"{name}.py"
        _, _, _, _, edges = audit.symbol_index({path: ast.parse(path.read_text(encoding="utf-8"))})
        registrations = [edge for edge in edges if edge.get("edge_kind") == "registration"]
        assert len(registrations) == 1, name
        assert registrations[0]["source"] == "<module>"
        assert registrations[0]["target"] == "register"
        assert registrations[0]["callback"] == "compute"
        assert not any(edge["target"] == "compute" for edge in edges)


def test_decorator_applications_distinguish_registration_from_review_and_transforms():
    path = ROOT / "services/example/registered.py"
    tree = ast.parse(
        "from dataclasses import dataclass as record\n"
        "from functools import lru_cache\n"
        "from fastapi import APIRouter\n"
        "router = APIRouter()\n"
        "@router.post('/crop')\n"
        "def crop_tool():\n"
        "    return calculate()\n"
        "@unresolved.register('x')\n"
        "def plugin(): pass\n"
        "@record\n"
        "class DailyTemp: pass\n"
        "@lru_cache(maxsize=4)\n"
        "def cached(): pass\n"
        "def discover(): return importlib.import_module('tools.crop')\n"
    )
    definitions, _, _, _, edges = audit.symbol_index({path: tree})
    defs = {row["symbol"]: row for row in definitions}
    by_target = {edge["target"]: edge for edge in edges}
    assert by_target["post"]["edge_kind"] == "registration"
    assert by_target["import_module"]["edge_kind"] == "dynamic_import"
    assert "edge_kind" not in by_target["calculate"]
    assert by_target["register"]["edge_kind"] == "unresolved_decorator"
    assert defs["crop_tool"]["has_registration_decorator"]
    assert defs["plugin"]["has_unresolved_decorator"]
    for symbol in ("DailyTemp", "cached", "plugin"):
        assert not defs[symbol]["has_registration_decorator"]
    for symbol in ("DailyTemp", "cached"):
        assert not defs[symbol]["has_unresolved_decorator"]
