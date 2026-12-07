from __future__ import annotations

import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
WEATHER_SERVICE = ROOT / "services" / "weather-service"
MAIN = WEATHER_SERVICE / "main.py"
RUNTIME = WEATHER_SERVICE / "weather_runtime.py"  # P2 shell: المنطق هنا
REQ = WEATHER_SERVICE / "requirements.txt"


def _registered_routes(path: Path) -> set[tuple[str, str]]:
    """(METHOD, path) for every route weather-service registers when its module is imported.

    Parsed, not matched as text: only top-level ``app.<method>("<path>", ...)(handler)``
    statements and ``@app.<method>("<path>", ...)`` decorators count. A commented-out line,
    a call inside an ``if`` or a function, and the keyword arguments (``responses=`` and the
    like, the change that broke the text match after #1767) do not affect the result.
    """
    tree = ast.parse(path.read_text(encoding="utf-8"))
    calls: list[ast.expr] = []
    for node in tree.body:
        if isinstance(node, ast.Expr) and isinstance(node.value, ast.Call):
            calls.append(node.value.func)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            calls.extend(node.decorator_list)
    routes: set[tuple[str, str]] = set()
    for call in calls:
        if (
            isinstance(call, ast.Call)
            and isinstance(call.func, ast.Attribute)
            and isinstance(call.func.value, ast.Name)
            and call.func.value.id == "app"
            and call.args
            and isinstance(call.args[0], ast.Constant)
            and isinstance(call.args[0].value, str)
        ):
            routes.add((call.func.attr.upper(), call.args[0].value))
    return routes


def test_p3_1_weather_service_core_is_real_not_stub():
    text = MAIN.read_text(encoding="utf-8", errors="ignore") + RUNTIME.read_text(
        encoding="utf-8", errors="ignore"
    )
    assert '"implemented_runtime": True' in text
    registered = _registered_routes(MAIN)
    for path in ("/v1/weather/current", "/v1/weather/forecast", "/v1/weather/historical"):
        assert ("GET", path) in registered, path
    assert "not_implemented_here" not in text


def test_p3_2_operation_window_runtime_exists():
    text = MAIN.read_text(encoding="utf-8", errors="ignore") + RUNTIME.read_text(
        encoding="utf-8", errors="ignore"
    )
    assert 'app.get("/v1/weather/operation-window")' in text
    assert 'app.get("/v1/weather/operation-plan")' in text
    assert 'app.get("/v1/weather/operation-tile-data/{z}/{x}/{y}")' in text
    assert "operation_suitability" in text


def test_p3_3_tiles_and_wind_grid_runtime_exists():
    text = MAIN.read_text(encoding="utf-8", errors="ignore") + RUNTIME.read_text(
        encoding="utf-8", errors="ignore"
    )
    assert 'app.get("/v1/weather/tile-data/{z}/{x}/{y}")' in text
    assert 'app.get("/v1/weather/tile-series/{z}/{x}/{y}")' in text
    assert 'app.get("/v1/weather/wind-grid/{z}/{x}/{y}")' in text
    assert "sahool-client-gridlayer" in text


def test_weather_service_runtime_dependencies_include_httpx():
    req = REQ.read_text(encoding="utf-8", errors="ignore")
    assert "httpx" in req
