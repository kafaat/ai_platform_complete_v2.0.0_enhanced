"""ما تُنتِجه خدمةُ الطقس تقرؤه المنصّةُ فعلاً — الطرفُ الثالث للقفزة نفسِها.

**العطلُ المُتَّقى (P6):** مساران في مساحة الحقل (`irrigation-advice` ·
`disease-risk`) كانا يستوردان موصّلَ Open-Meteo **داخل الدالّة** فيخرجان إلى
المزوّد مباشرةً، بينما بقيّةُ مسارات الملفّ نفسِه تمرّ بـ`weather_service_client`.
والقاطعُ لم يكن متجاوَزاً (`open_meteo._fetch_json` يفحصه قبل كلّ طلب) — المتجاوَزُ
**عقدُ الواجهة P3.4** و**مخبّأُ خدمة الطقس** المشترك.

**ولمَ لزِم مُحوِّلٌ مُختبَر:** الموصّلُ يُعيد كائناتٍ مُصنَّفة (`CurrentWeather` ·
`list[DailyForecast]`) والعميلُ يُعيد **مشاهدةَ `CanonicalWeatherState` قاموساً**.
المفاتيحُ متطابقةٌ حرفيّاً، لكنّ **شكلَ الوصول يتغيّر** ومعه موضعُ القائمة:
أيّامُ التوقّع تحت `days` في غلافٍ يحمل الجودةَ والنَّسَب، لا في جذر الردّ.
والقيمةُ الناقصةُ تصل `None` مُسمّاةً في `missing_fields` — فتُقرَأ صفراً إن
جُمِعت بلا فحص.

**والصنفُ الذي يحرسه هذا الملفّ** هو الذي أصابنا مرّتين في أسبوع
(`WEATHER-CLIENT-ASKS-A-PATH-THE-SERVICE-NEVER-DECLARED-01` ·
`AN-ACCEPTED-HORIZON-IS-QUANTISED-TO-TWO-BUCKETS-01`): عقدٌ طرفاه في خدمتين، كلٌّ
مختبَرٌ وحدَه، والقفزةُ بلا شاهد. فلا يزيّف هذا الملفُّ استجابةً: يُشغّل **مُنتِجَ
الخدمة الحقيقيّ** (`normalize_current`/`normalize_daily` ⇒ `build_canonical_weather_state`
⇒ `current_view`/`forecast_view`) ويُطعِم ناتجَه **مُستهلِكَ المنصّة الحقيقيّ**.

**وحدُّ صدقٍ يُقال:** المُستهلِكُ يُستخرَج من الراوتر بـ`ast` لأنّ استيرادَه يجرّ
`fastapi` و`api.main`. فالمقيسُ هو **دالّتا التحويل** لا تصييرُ المسار كاملاً.
"""

from __future__ import annotations

import ast
import asyncio
import sys
from pathlib import Path
from typing import Any

import pytest
from fastapi import HTTPException

pytestmark = pytest.mark.unit

_ROOT = Path(__file__).resolve().parents[1]
_ROUTER = _ROOT / "services" / "sahool-platform" / "api" / "routers" / "field_workspace_weather.py"
_SERVICE = _ROOT / "services" / "weather-service"

# حمولةُ المزوّد كما تصل الخدمةَ فعلاً — بأسماء Open-Meteo الخام لا بأسمائنا.
_PROVIDER_CURRENT = {
    "temperature_2m": 33.4,
    "relative_humidity_2m": 61.0,
    "wind_speed_10m": 12.0,
    "precipitation": 0.6,
    "cloud_cover": 20,
    "surface_pressure": 1002.0,
    "time": "2026-08-27T09:00",
}
_PROVIDER_DAILY = {
    "daily": {
        "time": ["2026-08-27", "2026-08-28", "2026-08-29"],
        "et0_fao_evapotranspiration": [6.4, 6.1, 5.9],
        "precipitation_sum": [0.0, 2.5, 1.5],
        "temperature_2m_max": [41.0, 40.2, 39.8],
        "temperature_2m_min": [27.0, 26.4, 26.1],
    }
}


@pytest.fixture(scope="module")
def platform_adapter() -> dict[str, Any]:
    """مُحوِّلا المنصّة مُستخرَجان من الراوتر — بلا `fastapi` ولا `api.main`."""
    tree = ast.parse(_ROUTER.read_text(encoding="utf-8"))
    wanted = (
        "_forecast_days",
        "_reading",
        "_complete_precipitation_total",
        "_precipitation_incomplete",
    )
    body = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name in wanted]
    assert len(body) == len(wanted), (
        f"لم يُعثَر على مُحوِّلَي المنصّة {wanted} في الراوتر — تغيّر شكلُهما والفحصُ صار أعمى"
    )
    ns: dict[str, Any] = {"Any": Any, "HTTPException": HTTPException}
    exec(compile(ast.Module(body=body, type_ignores=[]), "<router>", "exec"), ns)  # noqa: S102
    return ns


@pytest.fixture(scope="module")
def service_views():
    """مُنتِجُ الخدمة الحقيقيّ — لا استجابةٌ مُزيَّفة."""
    sys.path.insert(0, str(_SERVICE))
    from canonical_weather_state import build_canonical_weather_state, current_view, forecast_view
    from open_meteo import normalize_current, normalize_daily

    def current(payload: dict[str, Any]) -> dict[str, Any]:
        observation = normalize_current(payload, lat=24.7, lon=46.7)
        state = build_canonical_weather_state(
            lat_deg=24.7, valid_time=observation.get("time"), current_observation=observation
        )
        return current_view(state)

    def forecast(payload: dict[str, Any]) -> dict[str, Any]:
        series = normalize_daily(
            payload, lat=24.7, lon=46.7, source="open-meteo", model="best_match"
        )
        state = build_canonical_weather_state(
            lat_deg=24.7,
            valid_time=(series.get("range") or {}).get("start"),
            forecast_series=series,
        )
        return forecast_view(state)

    return {"current": current, "forecast": forecast}


def test_both_ends_were_actually_loaded(platform_adapter, service_views) -> None:
    """فحصٌ يقرأ صفراً يمرّ أخضر عن سؤالٍ لم يطرحه — يُغلَق قبل الفحص نفسه."""
    assert callable(platform_adapter["_forecast_days"])
    assert callable(platform_adapter["_reading"])
    assert service_views["forecast"](_PROVIDER_DAILY).get("days"), "المُنتِجُ لم يُنتِج أيّاماً"


def test_the_platform_finds_the_forecast_days_where_the_service_puts_them(
    platform_adapter, service_views
) -> None:
    """`forecast_view` غلافٌ: القائمةُ تحت `days` لا في الجذر — وقراءةُ الجذر فراغٌ صامت."""
    view = service_views["forecast"](_PROVIDER_DAILY)
    days = platform_adapter["_forecast_days"](view)

    assert len(days) == 3, (
        f"ضاعت أيّامٌ في القفزة: أنتجت الخدمةُ {view.get('day_count')} وقُرِئ {len(days)}"
    )
    assert [d["date"] for d in days] == ["2026-08-27", "2026-08-28", "2026-08-29"]


def test_the_irrigation_inputs_arrive_with_their_values(platform_adapter, service_views) -> None:
    """ET₀ ومطرُ التوقّع — المُدخَلان اللذان يبني عليهما `irrigation_advice` كمّيّةَ الريّ."""
    reading = platform_adapter["_reading"]
    days = platform_adapter["_forecast_days"](service_views["forecast"](_PROVIDER_DAILY))

    assert reading(days[0], "et0_mm") == pytest.approx(6.4)
    # نفسُ الشريحة التي يجمعها المسار: `days[1:3]`.
    forecast_rain, missing = platform_adapter["_complete_precipitation_total"](
        days[1:3], expected_count=2
    )
    assert missing == []
    assert forecast_rain == pytest.approx(4.0)

    current = service_views["current"](_PROVIDER_CURRENT)
    assert reading(current, "precipitation_mm") == pytest.approx(0.6)


def test_the_disease_risk_inputs_arrive_with_their_values(platform_adapter, service_views) -> None:
    reading = platform_adapter["_reading"]
    current = service_views["current"](_PROVIDER_CURRENT)

    assert reading(current, "temperature_c") == pytest.approx(33.4)
    assert reading(current, "humidity_pct") == pytest.approx(61.0)


def test_an_unobserved_field_reads_as_missing_not_as_zero(platform_adapter, service_views) -> None:
    """الحقلُ غيرُ المرصود يصل **`None` مُسمّى في `missing_fields`** — لا صفراً.

    **وتصحيحٌ لقياسٍ لي:** ظننتُ أوّلاً أنّ المفتاحَ **يغيب** من القاموس، وبنيتُ
    عليه حُجّةَ الفحص. القياسُ على المسار الحقيقيّ نقضه: `normalize_current` يُصدِر
    تسعةَ عشرَ مفتاحاً **دائماً** بـ`.get()`، فالمفتاحُ حاضرٌ وقيمتُه `None`. وأصلُ
    الخطأ أنّني قِستُ على قاموسٍ بنيتُه بيدي فتخطّيتُ المُطبِّعَ نفسَه — وهو حرفيّاً
    الصنفُ الذي يحرسه هذا الملفّ: **قياسُ طرفٍ وحدَه ليس قياسَ القفزة**.

    وصفرٌ هنا كذبٌ مُكلِف: `humidity_pct = 0` رطوبةٌ معدومة تخفض خطرَ الأمراض،
    و`precipitation_mm = 0` «لا مطر» ترفع كمّيّةَ الريّ الموصى بها. فالمُحوِّلُ
    يُعيد `None` ويقرّر المسارُ (٥٠٣ صريح) بدل أن يُحسَب الغيابُ قيمةً.
    """
    degraded = {k: v for k, v in _PROVIDER_CURRENT.items() if k != "relative_humidity_2m"}
    view = service_views["current"](degraded)

    assert view.get("humidity_pct") is None
    assert "humidity_pct" in (view.get("missing_fields") or []), (
        "الخدمةُ لا تُسمّي المفقود — فيصير الغيابُ استنتاجاً لا تصريحاً"
    )
    assert view.get("quality_status") == "degraded"
    assert platform_adapter["_reading"](view, "humidity_pct") is None
    # والمرصودُ بجانبه يبقى مقروءاً — الغيابُ لا يُعمي القراءةَ كلَّها.
    assert platform_adapter["_reading"](view, "temperature_c") == pytest.approx(33.4)


def test_the_adapter_also_survives_a_key_that_is_absent_entirely(platform_adapter) -> None:
    """`None` هو الشكلُ المقيس اليوم، والغيابُ الكاملُ شكلٌ ثانٍ لا يُستبعَد.

    `current_view` يُمرّر ما في خانة الحالة كما هو، فمُنتِجٌ أضيقُ (أو تغيّرٌ في
    المُطبِّع) يُسقِط المفتاحَ رأساً. والمُحوِّلُ يُعطي الجوابَ نفسَه في الحالتين،
    فلا يعتمد المسارُ على أيّهما وقع.
    """
    reading = platform_adapter["_reading"]

    assert reading({"temperature_c": 30.0}, "humidity_pct") is None
    assert reading({"humidity_pct": None}, "humidity_pct") is None
    assert reading(None, "humidity_pct") is None
    assert reading({"humidity_pct": "غير رقميّ"}, "humidity_pct") is None


def test_a_real_zero_is_not_confused_with_absence(platform_adapter, service_views) -> None:
    """`0.0 mm` قراءةٌ فيزيائيّة مشروعة — تمييزُها من الغياب هو كلُّ الفائدة."""
    reading = platform_adapter["_reading"]
    days = platform_adapter["_forecast_days"](service_views["forecast"](_PROVIDER_DAILY))

    assert reading(days[0], "precipitation_mm") == 0.0
    assert reading(days[0], "precipitation_mm") is not None


def test_missing_precipitation_never_becomes_a_zero_total(platform_adapter) -> None:
    total, missing = platform_adapter["_complete_precipitation_total"](
        [{"precipitation_mm": 0.0}, {"precipitation_mm": None}], expected_count=2
    )

    assert total is None
    assert missing == [1]


def test_a_short_forecast_is_incomplete_not_a_shorter_valid_window(platform_adapter) -> None:
    total, missing = platform_adapter["_complete_precipitation_total"](
        [{"precipitation_mm": 0.0}], expected_count=3
    )

    assert total is None
    assert missing == [1, 2]


def test_explicit_zeroes_are_complete_measurements(platform_adapter) -> None:
    total, missing = platform_adapter["_complete_precipitation_total"](
        [{"precipitation_mm": 0.0}, {"precipitation_mm": 0}], expected_count=2
    )

    assert total == 0.0
    assert missing == []


def test_incomplete_rain_has_a_stable_machine_readable_503(platform_adapter) -> None:
    error = platform_adapter["_precipitation_incomplete"](
        context="irrigation_advice", missing_intervals=[0, 2]
    )

    assert error.status_code == 503
    assert error.detail == {
        "code": "WEATHER_PRECIPITATION_INCOMPLETE",
        "message_ar": "بيانات المطر غير مكتملة؛ لا يمكن إصدار تقدير زراعي آمن.",
        "context": "irrigation_advice",
        "missing_intervals": [0, 2],
    }


def test_a_malformed_envelope_yields_no_days_rather_than_raising(platform_adapter) -> None:
    """تدهورُ الخدمة لا يصير `TypeError` عند المستهلك — يصير صفرَ أيّامٍ ثمّ ٥٠٣ صريحاً."""
    forecast_days = platform_adapter["_forecast_days"]

    assert forecast_days({}) == []
    assert forecast_days({"days": None}) == []
    assert forecast_days({"days": ["not-a-day", {"date": "2026-08-27"}]}) == [
        {"date": "2026-08-27"}
    ]


def test_a_validated_owner_reading_binds_into_the_canonical_field_state(
    service_views, monkeypatch
) -> None:
    """القفزةُ الثالثة: مشاهدةُ «الآن» الحقيقيّة ⇒ مُحوِّلُ المنصّة ⇒ ``canonical_field_state``.

    **المقيس حيّاً (2026-09-29):** الحالةُ القانونيّة للحقل رفضت طقساً ``validated`` بوصفه
    ``weather_noncanonical_schema``. المالكُ يُصدِر ``canonical_state_version`` = semver
    (``1.0.0``)، والمُحوِّلُ كان يضعه في ``schema_version`` بينما المُركِّبُ يقبل عائلةَ
    المخطَّط (``wx10/canonical-weather-state/``). وشاهدُ المُحوِّل القديم مرّ لأنّ قاموسَه
    المنسوخ باليد وضع اسمَ العائلة في ``canonical_state_version`` — قيمةٌ لا يُصدِرها المالك.
    هنا لا قاموسَ منسوخاً: الاستجابةُ هي ناتجُ ``current_view`` نفسِه.
    """
    from api import weather_service_client as client
    from canonical_weather_state import SCHEMA_VERSION, STATE_VERSION
    from core.canonical_field_state import compose_canonical_field_state

    view = service_views["current"](_PROVIDER_CURRENT)
    assert view["quality_status"] == "validated", "المُنتِجُ لم يُصدِر مشاهدةً سليمة — الشاهدُ أعمى"

    async def _owner_response(path, **_kwargs):
        assert path == "/v1/weather/current"
        return view

    monkeypatch.setattr(client, "weather_get_json", _owner_response)
    product = asyncio.run(client.get_canonical_field_weather(24.7, 46.7, tenant_id="t-1"))

    assert product is not None, "المُحوِّلُ أسقط مشاهدةَ المالك الصالحة"
    assert product["schema_version"] == SCHEMA_VERSION
    assert product["state_version"] == STATE_VERSION
    state = compose_canonical_field_state(
        field_id="fld_1", season_id=None, as_of_time="2026-08-27T09:00:00Z", weather=product
    )
    assert state.availability["weather"] is True
    assert "weather_noncanonical_schema" not in state.limitations
    assert "required_weather_unavailable" not in state.limitations


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("scenario", "allowed"),
    [
        ("calm", True),
        ("null", True),
        ("invalid", False),
        ("overflow", False),
        ("wind", False),
        ("rain_next", False),
        ("nearest", False),
        ("stale", False),
    ],
)
async def test_spray_plan_survives_the_hop_to_alert_and_task(monkeypatch, scenario, allowed):
    """Send the owner's actual, JSON-serialized forecast through the platform's dry run."""
    import json
    from types import SimpleNamespace

    monkeypatch.syspath_prepend(str(_ROOT / "services" / "sahool-platform"))
    monkeypatch.syspath_prepend(str(_SERVICE))
    import weather_runtime
    from api import weather_service_client as client
    from api.routers import weather
    from api.weather_alerts import derive_weather_alerts
    from open_meteo import normalize_tile_sample

    calm = {**_PROVIDER_CURRENT, "temperature_2m": 23, "wind_gusts_10m": 14, "precipitation": 0}
    current = {**calm, "time": "2026-08-27T09:15"}
    current["wind_speed_10m"] = {
        "null": None,
        "invalid": "40",
        "wind": 40,
        "overflow": 10**400,
    }.get(scenario, 12)
    hours = [calm, {**calm, "time": "2026-08-27T10:00"}]
    if scenario == "nearest":
        hours.pop()
    if scenario == "rain_next":
        hours[1]["precipitation"] = 4
    hourly = {key: [row[key] for row in hours] for key in calm}

    async def cached(lat, lon, time, model, _key):
        sample = normalize_tile_sample(
            {"current": current, "hourly": hourly}, lat=lat, lon=lon, time_key=time, model=model
        )
        state = "stale_fallback" if scenario == "stale" else "fresh"
        return sample, state, 0, None

    async def transport(path, *, params):
        assert path == "/v1/weather/operation-plan"
        response = await weather_runtime.operation_plan(**params)
        return json.loads(json.dumps(response, allow_nan=False))

    monkeypatch.setattr(weather_runtime, "_cached_sample", cached)
    monkeypatch.setattr(client, "weather_get_json", transport)
    request = weather.WeatherTaskFromPlanRequest(
        field_id="field", lat=24.7, lon=46.7, operation="spraying", hours="0,1", dry_run=True
    )
    result = await weather.weather_create_task_from_operation_plan(request, SimpleNamespace())
    plan = result["operation_plan"]
    (item,) = plan["operations"]
    now, following = item["frames"]
    assert now["hour_offset"] == 0 and following["hour_offset"] == 1
    point = client.platform_sample_from_service(now["sample"])
    alerts = {alert["type"] for alert in derive_weather_alerts(point, plan)}
    assert ("excellent_spray_window" in alerts) is allowed
    assert item["recommended"] is allowed and result["save_gate"]["allowed"] is allowed
    assert result["created"] is False and (result["task"] is not None) is allowed


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("operation", "speed_ms", "fresh", "timed", "safe"),
    [
        ("spraying", 2, True, True, True),
        ("spraying", 2, True, False, False),
        ("spraying", 8, True, True, False),
        ("spraying", 2, False, True, False),
        ("harvesting", 8, True, True, True),
    ],
)
async def test_operation_tile_preserves_the_owners_spray_veto(
    monkeypatch, operation, speed_ms, fresh, timed, safe
):
    """A positive quality score must not turn an unsafe or stale tile into a spray signal."""
    monkeypatch.syspath_prepend(str(_ROOT / "services" / "sahool-platform"))
    monkeypatch.syspath_prepend(str(_SERVICE))
    import weather_runtime
    from api import weather_service_client as client

    async def cached(*args):
        sample = dict(
            temperature_c=22,
            humidity_pct=55,
            wind_speed_ms=speed_ms,
            wind_gusts_10m_kmh=28,
            precipitation_mm=0,
        )
        if timed:
            sample["time"] = "2026-08-27T09:15"
        return sample, "fresh" if fresh else "stale_fallback", 0, None

    async def transport(path, *, params):
        assert path == "/v1/weather/operation-tile-data/1/0/0"
        return await weather_runtime.operation_tile_data(1, 0, 0, **params)

    monkeypatch.setattr(weather_runtime, "_cached_sample", cached)
    monkeypatch.setattr(client, "weather_get_json", transport)
    tile = await client.get_operation_tile_data(1, 0, 0, operation=operation)
    assert tile["operation"]["score"] > 0
    assert tile["operation"]["safe"] is safe
    assert (tile["value"] > 0) is safe
