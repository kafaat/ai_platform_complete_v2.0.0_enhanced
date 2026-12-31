#!/usr/bin/env python3
"""اختبارات نقيّة لإحكام سلامة طبقة التنفيذ الفيزيائيّ (Actuator Safety Hardening).

يقفل: **آمن افتراضيّاً** — بلا متغيّرات بيئة ⇒ ACTUATOR_MODE=simulation وكلّ أعلام المسارات
معطّلة (لا نشر فيزيائيّ). الأعلام تُفعَّل بتعيين صريح فقط. /safety-status لا يكشف أسراراً.
نفس فلسفة test_dispatch_bridge: دوالّ قرار نقيّة + تحميل main.py عبر importlib مع تمويه aiomqtt.
"""

from __future__ import annotations

import importlib.util
import os
import sys
import types
from pathlib import Path

import pytest

if "asyncpg" not in sys.modules:
    _asyncpg_stub = types.ModuleType("asyncpg")
    _asyncpg_stub.Pool = object

    async def _create_pool(*_args, **_kwargs):  # pragma: no cover - import stub only
        raise RuntimeError("asyncpg is stubbed in actuator safety unit tests")

    _asyncpg_stub.create_pool = _create_pool
    sys.modules["asyncpg"] = _asyncpg_stub

if "jwt" not in sys.modules:
    _jwt_stub = types.ModuleType("jwt")

    def _decode(*_args, **_kwargs):  # pragma: no cover - dependency override avoids this
        return {}

    _jwt_stub.decode = _decode
    sys.modules["jwt"] = _jwt_stub

if "aiomqtt" not in sys.modules:
    try:
        import aiomqtt  # noqa: F401
    except ImportError:
        _stub = types.ModuleType("aiomqtt")
        _stub.Client = object
        sys.modules["aiomqtt"] = _stub

# حاسم: لا نضبط ACTUATOR_MODE كي نختبر الافتراضيّ الآمن (simulation).
os.environ.pop("ACTUATOR_MODE", None)
os.environ.pop("FEATURE_AUTOMATION_RULES_ACTUATION", None)
os.environ.pop("FEATURE_MANUAL_ACTUATOR_COMMANDS", None)
os.environ.pop("FEATURE_DISPATCH_ACTUATOR", None)

_MAIN_PATH = Path(__file__).resolve().parent / "main.py"
_spec = importlib.util.spec_from_file_location("actuator_main_safety_test", _MAIN_PATH)
main = importlib.util.module_from_spec(_spec)
# حاسم بعد التفكيك: سجّل الوحدة باسم ``main`` قبل التنفيذ كي يستورد ``routers/*``
# (عبر register_routers) **نفس النسخة** — وإلّا نسخة ثانية من main فتفشل
# dependency_overrides[main._verify_token] لعدم تطابق كائن الدالّة (نمط عزل soil-service).
# أخْلِ وحدات الراوتر المخبّأة (من خدمة/اختبار سابق في نفس العمليّة) كي يُعيد
# register_routers استيرادها مقابل نسختنا من ``main`` — وإلّا تبقى routes مربوطة بـ
# _verify_token من نسخة أخرى فتفشل dependency_overrides (تصادُم main/routers، monorepo).
# **حاسم:** نحفظ ثمّ نستعيد sys.modules بعد التنفيذ كي لا نُلوّث ``main``/``routers`` على
# اختبارات الخدمات اللاحقة (app مبنيّ بالكامل ومرجعنا ``main`` مثبَّت — الاستعادة آمنة).
_saved = {
    k: sys.modules.get(k)
    for k in ["main", "router_registry"] + [m for m in sys.modules if m.startswith("routers")]
}
for _m in [m for m in sys.modules if m == "router_registry" or m.startswith("routers")]:
    sys.modules.pop(_m, None)
sys.modules["actuator_main_safety_test"] = main
sys.modules["main"] = main
_spec.loader.exec_module(main)
# استعادة sys.modules لحالتها قبلنا (منع تلوّث عبر-الخدمات في التشغيل المجمّع).
for _m in [
    m for m in sys.modules if m == "main" or m == "router_registry" or m.startswith("routers")
]:
    sys.modules.pop(_m, None)
for _k, _v in _saved.items():
    if _v is not None:
        sys.modules[_k] = _v


# ── الادّعاء المركزيّ: آمن افتراضيّاً ────────────────────────────────
def test_default_mode_is_simulation_not_real():
    """بلا ACTUATOR_MODE ⇒ simulation (لا real مُستنتَج من وجود الوسيط) — fail-safe."""
    assert main.ACTUATOR_MODE == "simulation"


def test_all_path_flags_default_off():
    """كلّ أعلام المسارات معطّلة افتراضيّاً (لا تنفيذ بلا تفعيل صريح)."""
    for off in (None, "", "0", "off", "false", "no", "nope", " "):
        assert main._automation_actuation_enabled(off) is False
        assert main._manual_commands_enabled(off) is False
        assert main._dispatch_consumer_enabled(off) is False


def test_path_flags_require_explicit_opt_in():
    """التفعيل بقيم صريحة فقط."""
    for on in ("1", "true", "TRUE", "yes", "on", " on "):
        assert main._automation_actuation_enabled(on) is True
        assert main._manual_commands_enabled(on) is True


# ── /safety-status: حالة فقط، لا أسرار ──────────────────────────────
def test_safety_status_default_all_off():
    """الافتراضيّ: simulation + كلّ المسارات معطّلة + physical_execution_enabled=false."""
    s = main._safety_status("simulation", False, False, False)
    assert s["actuator_mode"] == "simulation"
    assert s["physical_execution_enabled"] is False
    assert s["dispatch_bridge_enabled"] is False
    assert s["automation_rules_enabled"] is False
    assert s["manual_command_enabled"] is False
    assert "warning" not in s  # لا تحذير ما لم يكن real


def test_safety_status_real_sets_physical_and_warning():
    """real ⇒ physical_execution_enabled=true + تحذير صاخب صريح."""
    s = main._safety_status("real", True, True, True)
    assert s["physical_execution_enabled"] is True
    assert "PHYSICAL ACTUATION ENABLED" in s["warning"]


def test_safety_status_exposes_no_secrets():
    """صدق أمنيّ: لا يكشف broker/tokens/tenant/secrets — حالة فقط."""
    s = main._safety_status("real", True, False, True)
    allowed = {
        "actuator_mode",
        "physical_execution_enabled",
        "dispatch_bridge_enabled",
        "automation_rules_enabled",
        "manual_command_enabled",
        "warning",
    }
    assert set(s).issubset(allowed)
    blob = repr(s).lower()
    for leak in ("mqtt://", "broker", "token", "secret", "tenant", "password"):
        assert leak not in blob


@pytest.mark.parametrize(
    "mode,flags,expected",
    [
        ("simulation", (None, None, None), (False, False, False)),
        ("disabled", ("off", "0", "unexpected"), (False, False, False)),
        ("simulation", (" YES ", "false", "no"), (True, False, False)),
        ("real", (None, "1", "false"), (False, True, False)),
        ("real", ("false", "0", " On "), (False, False, True)),
        ("real", (None, None, None), (False, False, False)),
    ],
)
def test_mounted_safety_status_reports_runtime_flags_only(monkeypatch, mode, flags, expected):
    from fastapi.testclient import TestClient

    def unexpected_io(*args, **kwargs):
        pytest.fail("The configuration probe must not contact a database or a device")

    runtime = main._runtime
    monkeypatch.setattr(runtime, "ACTUATOR_MODE", mode)
    monkeypatch.setattr(runtime, "FEATURE_DISPATCH_ACTUATOR", flags[0])
    monkeypatch.setattr(runtime, "FEATURE_AUTOMATION_RULES_ACTUATION", flags[1])
    monkeypatch.setattr(runtime, "FEATURE_MANUAL_ACTUATOR_COMMANDS", flags[2])
    monkeypatch.setattr(runtime, "MQTT_BROKER_URL", "mqtt://private.invalid")
    monkeypatch.setattr(runtime, "ACTUATOR_END_CLOSE_TENANT_IDS", "private-tenant")
    monkeypatch.setattr(runtime, "_db", unexpected_io)
    monkeypatch.setattr(runtime, "send_mqtt_command", unexpected_io)
    # Never run the service lifespan or start MQTT tasks when simulating real mode.
    response = TestClient(main.app).get("/safety-status")
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    body = response.json()
    if mode == "real":
        assert (
            body.pop("warning") == "⚠️ PHYSICAL ACTUATION ENABLED — REAL MQTT COMMANDS MAY BE SENT ⚠️"
        )
    assert body == {
        "actuator_mode": mode,
        "physical_execution_enabled": mode == "real",
        "dispatch_bridge_enabled": expected[0],
        "automation_rules_enabled": expected[1],
        "manual_command_enabled": expected[2],
    }


def test_safety_status_is_read_only():
    from fastapi.testclient import TestClient

    assert set(main.app.openapi()["paths"]["/safety-status"]) == {"get"}
    assert TestClient(main.app).post("/safety-status").status_code == 405


def test_health_does_not_expose_mqtt_broker_url():
    """/health يعلن أن MQTT مُهيّأ فقط، ولا يكشف broker URL."""
    import asyncio

    payload = asyncio.run(main.health())
    assert payload["mqtt_configured"] is True
    assert "mqtt" not in payload
    assert "mqtt://" not in repr(payload).lower()


def test_command_endpoint_flag_off_returns_explicit_safety_403():
    """POST /command بلا FEATURE_MANUAL_ACTUATOR_COMMANDS ⇒ 403 صريح قبل أي تشغيل."""
    from fastapi.testclient import TestClient

    async def _claims_override():
        return {
            "tenant_id": "11111111-1111-1111-1111-111111111111",
            "sub": "u1",
            "role": "owner",
            "iss": "sahool-auth",
        }

    main.app.dependency_overrides[main._verify_token] = _claims_override
    try:
        with TestClient(main.app) as client:
            response = client.post(
                "/v1/command",
                json={"device_id": "pump-1", "command": "start", "payload": {}},
            )
        assert response.status_code == 403
        body = response.json()
        assert body["detail"]["error"] == "manual_actuator_commands_disabled_by_safety_policy"
    finally:
        main.app.dependency_overrides.clear()


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-v"]))
