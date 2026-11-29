"""Wave 1 readiness & safety contract tests (PR 1).

Covers:
1. Open-Meteo commercial-mode fail-closed policy, dot-anchored host matching, apikey attachment, and log/error redaction.
2. Mobile iOS deployment target (15.5) alignment across Podfile, Runner.xcodeproj, and AppFrameworkInfo.plist.
3. Fail-closed checksum drift detection in scripts_v9/migrate.py.
4. No new BYPASSRLS / JOBS_DATABASE_URL usage in HTTP routers.
"""

from __future__ import annotations

import ast
import importlib.util
import re
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[1]


def _load_open_meteo_module():
    path = ROOT / "services" / "weather-service" / "open_meteo.py"
    spec = importlib.util.spec_from_file_location("sahool_test_open_meteo", path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_open_meteo_commercial_mode_rejects_free_host(monkeypatch: pytest.MonkeyPatch) -> None:
    mod = _load_open_meteo_module()
    monkeypatch.setenv("OPEN_METEO_COMMERCIAL_MODE", "1")
    monkeypatch.setenv("OPEN_METEO_API_KEY", "secret-key-123")
    with pytest.raises(RuntimeError, match="commercial or self-hosted"):
        mod.prepare_open_meteo_request("https://api.open-meteo.com/v1/forecast", {"latitude": 15.0})


def test_open_meteo_commercial_mode_requires_key_for_customer_host(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mod = _load_open_meteo_module()
    monkeypatch.setenv("OPEN_METEO_COMMERCIAL_MODE", "true")
    monkeypatch.delenv("OPEN_METEO_API_KEY", raising=False)
    with pytest.raises(RuntimeError, match="OPEN_METEO_API_KEY"):
        mod.prepare_open_meteo_request(
            "https://customer-api.open-meteo.com/v1/forecast", {"latitude": 15.0}
        )


def test_open_meteo_attaches_and_redacts_api_key(monkeypatch: pytest.MonkeyPatch) -> None:
    mod = _load_open_meteo_module()
    monkeypatch.setenv("OPEN_METEO_COMMERCIAL_MODE", "1")
    monkeypatch.setenv("OPEN_METEO_API_KEY", "sk_live_weather_999")
    url, params = mod.prepare_open_meteo_request(
        "https://customer-api.open-meteo.com/v1/forecast", {"latitude": 15.3}
    )
    assert url == "https://customer-api.open-meteo.com/v1/forecast"
    assert params["apikey"] == "sk_live_weather_999"

    leaked = "GET https://customer-api.open-meteo.com/v1/forecast?latitude=15&apikey=sk_live_weather_999 failed"
    redacted = mod.redact_api_key(leaked)
    assert redacted is not None
    assert "sk_live_weather_999" not in redacted
    assert "apikey=REDACTED" in redacted


def test_open_meteo_all_callers_support_env_override_and_key() -> None:
    targets = [
        ROOT / "services" / "weather-service" / "open_meteo.py",
        ROOT / "services" / "sahool-platform" / "api" / "connectors" / "openmeteo.py",
        ROOT / "services" / "mcp_servers" / "weather_server.py",
        ROOT / "shared" / "wofost" / "engine.py",
    ]
    for path in targets:
        text = path.read_text(encoding="utf-8")
        assert "OPEN_METEO_API_KEY" in text, f"{path} missing OPEN_METEO_API_KEY support"
        assert "OPEN_METEO_ARCHIVE_URL" in text or "OPEN_METEO_FORECAST_URL" in text, (
            f"{path} missing Open-Meteo URL env override"
        )


def test_mobile_ios_podfile_deployment_target_and_modular_headers() -> None:
    podfile = (ROOT / "mobile" / "sahool_app" / "ios" / "Podfile").read_text(encoding="utf-8")
    m = re.search(r"platform\s+:ios,\s*'(\d+\.\d+)'", podfile)
    assert m is not None, "Podfile missing platform :ios declaration"
    major, minor = (int(x) for x in m.group(1).split("."))
    assert (major, minor) >= (15, 5), f"iOS platform must be >= 15.5, got {m.group(1)}"
    assert "IPHONEOS_DEPLOYMENT_TARGET'] = '15.5'" in podfile
    assert "CLANG_ALLOW_NON_MODULAR_INCLUDES_IN_FRAMEWORK_MODULES'] = 'YES'" in podfile
    pbxproj = (
        ROOT / "mobile" / "sahool_app" / "ios" / "Runner.xcodeproj" / "project.pbxproj"
    ).read_text(encoding="utf-8")
    assert "IPHONEOS_DEPLOYMENT_TARGET = 13.0;" not in pbxproj, (
        "Runner target must match Podfile iOS 15.5 deployment target."
    )
    assert pbxproj.count("IPHONEOS_DEPLOYMENT_TARGET = 15.5;") >= 3
    plist = (
        ROOT / "mobile" / "sahool_app" / "ios" / "Flutter" / "AppFrameworkInfo.plist"
    ).read_text(encoding="utf-8")
    assert "<string>15.5</string>" in plist


def test_open_meteo_host_matching_is_dot_anchored_and_httpx_logs_redacted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import logging

    mod = _load_open_meteo_module()
    monkeypatch.setenv("OPEN_METEO_COMMERCIAL_MODE", "true")
    # The key is set: deleting it here hid OPEN-METEO-KEY-SENT-TO-ANY-HOST, since a
    # self-hosted URL then had nothing to leak (tests_v9/test_open_meteo_key_scope.py).
    monkeypatch.setenv("OPEN_METEO_API_KEY", "test-sentinel-key-not-real-0002")
    # A self-hosted domain merely ending in "open-meteo.com" without a dot boundary
    # must NOT be mistaken for an official open-meteo.com host, nor receive the key.
    url, params = mod.prepare_open_meteo_request(
        "https://my-open-meteo.com/v1/forecast", {"latitude": 15.3}
    )
    assert url == "https://my-open-meteo.com/v1/forecast"
    assert "apikey" not in params
    # Verify httpx logger has the redacting filter installed and strips apikey values.
    httpx_logger = logging.getLogger("httpx")
    rec = logging.LogRecord(
        name="httpx",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg='HTTP Request: %s %s "%s"',
        args=(
            "GET",
            "https://customer-api.open-meteo.com/v1/forecast?apikey=secret999&lat=15",
            "200",
        ),
        exc_info=None,
    )
    for flt in httpx_logger.filters:
        flt.filter(rec)
    rendered = rec.getMessage()
    assert "secret999" not in rendered, "httpx INFO log must never expose OPEN_METEO_API_KEY."
    assert "apikey=REDACTED" in rendered


def test_no_bypassrls_jobs_pool_imports_in_http_routers() -> None:
    routers_dir = ROOT / "services" / "sahool-platform" / "api" / "routers"
    violations: list[str] = []
    for path in sorted(routers_dir.glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Name) and node.id in {"JOBS_DATABASE_URL", "sahool_jobs"}:
                violations.append(f"{path.name}:{node.lineno}:{node.id}")
            elif isinstance(node, ast.Constant) and isinstance(node.value, str):
                if "JOBS_DATABASE_URL" in node.value:
                    violations.append(f"{path.name}:{node.lineno}:JOBS_DATABASE_URL")
    assert not violations, f"HTTP routers must not reference BYPASSRLS jobs pool: {violations}"


def test_migrate_cmd_up_refuses_checksum_drift(monkeypatch: pytest.MonkeyPatch) -> None:
    path = ROOT / "scripts_v9" / "migrate.py"
    spec = importlib.util.spec_from_file_location("sahool_migrate_runner", path)
    assert spec is not None and spec.loader is not None
    migrate = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migrate)
    first_migration = migrate.MIGRATION_ORDER[0]
    monkeypatch.setattr(migrate, "_applied", lambda _url: {first_migration: "0000000000000000"})
    with pytest.raises(SystemExit) as exc:
        migrate.cmd_up("postgresql://unused", dry_run=True)
    assert exc.value.code == 1
