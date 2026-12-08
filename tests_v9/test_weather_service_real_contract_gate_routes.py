"""The weather real-contract gate reads registered routes, not literal text.

`scripts/ci/weather_service_real_contract_gate.py` used to require the literal
`app.get("/v1/weather/historical")`. Once main.py registered that route with keyword
arguments (`app.get("/v1/weather/historical", responses=...)`), the gate failed although the
route existed, and field-workspace-closure went red on main. The gate now reads the first
argument (or `path=`) of the `app.get(...)` registrations directly in main.py's module body,
the same rule as the weather guards' `services/sahool-platform/tests/_weather_service_routes.py`.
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


def test_the_path_keyword_counts():
    source = 'app.get(path="/v1/weather/operation-plan")(rt.plan)\n'
    assert _gate().registered_get_paths(source) == {"/v1/weather/operation-plan"}


def test_other_receivers_mentions_and_non_module_registrations_do_not_count():
    """The guards' W4/W5 rule (#1777): a commented-out or conditional registration is absent."""
    source = (
        'router.get("/v1/weather/historical")(handler)\n'
        'session.get("/v1/weather/current")\n'
        "DOC = 'app.get(\"/v1/weather/forecast\")'\n"
        "app.get(PATH)(handler)\n"
        '# app.get("/v1/weather/operation-window")(rt.window)\n'
        "if False:\n"
        '    app.get("/v1/weather/operation-plan")(rt.plan)\n'
        "def later():\n"
        '    app.get("/v1/weather/tile-data/{z}/{x}/{y}")(rt.tile)\n'
    )
    assert _gate().registered_get_paths(source) == set()


def test_every_required_route_is_registered_in_the_real_service():
    gate = _gate()
    registered = gate.registered_get_paths(
        (ROOT / "services" / "weather-service" / "main.py").read_text(encoding="utf-8")
    )
    assert [r for r in gate.REQUIRED_ROUTES if r not in registered] == []
