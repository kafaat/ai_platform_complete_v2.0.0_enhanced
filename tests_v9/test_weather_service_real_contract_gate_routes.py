"""The weather real-contract gate reads registered routes, not literal text.

`scripts/ci/weather_service_real_contract_gate.py` used to require the literal
`app.get("/v1/weather/historical")`. Once main.py registered that route with keyword
arguments (`app.get("/v1/weather/historical", responses=...)`), the gate failed although the
route existed, and field-workspace-closure went red on main. The gate now collects the first
argument of every `app.get(...)` call from main.py's syntax tree.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

pytestmark = [pytest.mark.unit]

ROOT = Path(__file__).resolve().parents[1]
GATE = ROOT / "scripts" / "ci" / "weather_service_real_contract_gate.py"


def _gate():
    spec = importlib.util.spec_from_file_location("weather_real_contract_gate", GATE)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_call_style_with_keyword_arguments_and_decorators_both_count():
    source = (
        'app.get("/v1/weather/historical", responses=rt.HISTORICAL_RESPONSES)(rt.historical)\n'
        'app.get("/v1/weather/current")(rt.current)\n'
        '@app.get("/v1/weather/forecast", tags=["w"])\n'
        "def forecast():\n"
        "    return None\n"
    )
    assert _gate().registered_get_paths(source) == {
        "/v1/weather/historical",
        "/v1/weather/current",
        "/v1/weather/forecast",
    }


def test_other_receivers_and_mentions_do_not_count():
    source = (
        'router.get("/v1/weather/historical")(handler)\n'
        'session.get("/v1/weather/current")\n'
        "DOC = 'app.get(\"/v1/weather/forecast\")'\n"
        "app.get(PATH)(handler)\n"
    )
    assert _gate().registered_get_paths(source) == set()


def test_every_required_route_is_registered_in_the_real_service():
    gate = _gate()
    registered = gate.registered_get_paths(
        (ROOT / "services" / "weather-service" / "main.py").read_text(encoding="utf-8")
    )
    assert [r for r in gate.REQUIRED_ROUTES if r not in registered] == []
