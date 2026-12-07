from __future__ import annotations

import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
FRONTEND = ROOT / "frontend" / "src"
WEATHER_MAIN = ROOT / "services" / "weather-service" / "main.py"
WEATHER_RUNTIME = (
    ROOT / "services" / "weather-service" / "weather_runtime.py"
)  # P2 shell: المنطق هنا
WEATHER_CLIENT = ROOT / "services" / "sahool-platform" / "api" / "weather_service_client.py"
WEATHER_ROUTER = ROOT / "services" / "sahool-platform" / "api" / "routers" / "weather.py"
DECISION_MAIN = ROOT / "services" / "decision-service" / "main.py"
LAYER_REGISTRY = FRONTEND / "lib" / "layerRegistry.ts"
SETTINGS_PAGE = FRONTEND / "sections" / "SettingsPage.tsx"


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8", errors="ignore")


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


def test_weather_service_is_runtime_not_documented_as_501_stub() -> None:
    """Weather-service must not regress to the old stub+platform-fallback narrative."""
    main = _read(WEATHER_MAIN) + _read(WEATHER_RUNTIME)
    assert '"implemented_runtime": True' in main
    registered = _registered_routes(WEATHER_MAIN)
    for path in (
        "/v1/weather/current",
        "/v1/weather/forecast",
        "/v1/weather/historical",
        "/v1/weather/operation-window",
        "/v1/weather/tile-data/{z}/{x}/{y}",
        "/v1/weather/wind-grid/{z}/{x}/{y}",
    ):
        assert ("GET", path) in registered, path

    stale_claims = []
    for path in (FRONTEND / "hooks" / "useApi.ts", FRONTEND / "services" / "api.ts"):
        text = _read(path)
        if "weather-service جذعي" in text or "501 لأيّ مسار طقس" in text:
            stale_claims.append(str(path.relative_to(ROOT)))
    assert stale_claims == [], "stale weather-service stub comments remain: " + repr(stale_claims)


def test_platform_weather_is_bff_over_weather_service_not_duplicate_provider_logic() -> None:
    client = _read(WEATHER_CLIENT)
    router = _read(WEATHER_ROUTER)
    assert "weather-service owns provider calls" in client
    assert "weather_get_json" in client
    assert "get_current_weather" in router
    assert "get_weather_forecast" in router
    assert "get_weather_historical" in router
    assert "BFF facade: weather-service owns" in router


def test_decision_service_is_honest_non_authoritative_until_sor_migration() -> None:
    text = _read(DECISION_MAIN)
    assert "persisted: false" in text or '"persisted": False' in text
    assert "authoritative" in text
    assert "False" in text or "false" in text
    # persisted=True is allowed only after the explicit SoR gate proves a real DB write.
    if '"persisted": True' in text:
        assert "if sor_enabled():" in text
        assert "await persist_decision_record" in text
        assert "DECISION_SERVICE_SOR_ENABLED" in text
        assert "DATABASE_URL" in text
    assert "persisted: true" not in text
    assert "sahool-platform" in text
    assert "non-authoritative" in text or "best-effort mirror" in text


def test_raster_layer_contract_declares_backfill_availability_and_fallback() -> None:
    text = _read(LAYER_REGISTRY)
    for field in ("sourceService", "requiresBackfill", "availabilityEndpoint", "fallbackLayerId"):
        assert field in text
    assert "id: 'truecolor'" in text
    assert "sourceService: 'raster-service'" in text
    assert "requiresBackfill: true" in text
    assert "availabilityEndpoint: '/api/v1/fields/{field_id}/available-dates'" in text
    assert "fallbackLayerId: 'satellite'" in text
    assert "layersRequiringBackfill" in text
    assert "requiresLayerAvailabilityCheck" in text


def test_settings_page_no_longer_hardcodes_weather_service_as_down() -> None:
    text = _read(SETTINGS_PAGE)
    assert "weather-service (:8092)',  ok:false" not in text
    assert "weather-service (:8092)" in text
