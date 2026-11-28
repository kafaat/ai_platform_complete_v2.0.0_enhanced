import asyncio
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime, timedelta
from importlib.util import find_spec

import pytest


class Row(dict):
    __getattr__ = dict.__getitem__


class FakeConn:
    def __init__(self, *, ledger=True, soil=True, ledger_values=None, elevation=350.0):
        self.ledger = ledger
        self.soil = soil
        self.ledger_values = ledger_values or {}
        self.elevation = elevation

    async def fetchval(self, sql, *args):
        assert "SELECT elevation_m FROM fields" in sql
        return self.elevation

    async def fetchrow(self, sql, *args):
        if "SELECT lat, lon, crop FROM fields" in sql:
            return Row(lat=15.5, lon=44.2, crop="maize")
        if "SELECT crops, sowing_date FROM seasons" in sql:
            return Row(crops=["maize"], sowing_date=date.today())
        if "SELECT season_id, sowing_date, crops, cultivar FROM seasons" in sql:
            return Row(season_id="sea-1", sowing_date=date.today(), crops=["maize"], cultivar=None)
        if "FROM water_ledger" in sql:
            return (
                Row(
                    dict(
                        ledger_date=datetime.now(UTC).date(),
                        depletion_mm=20.0,
                        confidence=0.9,
                        et0_mm=5.0,
                        kc=0.4,
                        etc_mm=2.0,
                        rain_mm=0.0,
                    ),
                    **self.ledger_values,
                )
                if self.ledger
                else None
            )
        if "FROM soil_lab_tests" in sql:
            return Row(result={"texture": "loam"}, sampled_on=date.today()) if self.soil else None
        raise AssertionError(sql)


@pytest.fixture
def canonical_patches(monkeypatch):
    import api.canonical_water_state as c

    async def forecast(*args, **kwargs):
        n = kwargs["days"]
        return {
            "source": "weather-engine",
            "days": [
                {
                    "date": (datetime.now(UTC).date() + timedelta(days=i)).isoformat(),
                    "temp_min_c": 18,
                    "temp_max_c": 32,
                    "precipitation_mm": 0,
                    "solar_radiation_mj_m2": 24,
                    "wind_max_ms": 3,
                }
                for i in range(n)
            ],
        }

    async def et0(**kwargs):
        return {"daily_et0_mm": [6.0] * len(kwargs["daily_t_min"])}

    monkeypatch.setattr(c, "get_weather_forecast", forecast)
    monkeypatch.setattr(c, "get_et0_series", et0)

    async def root_zone(*args, **kwargs):
        from api.canonical_root_zone_profile import CanonicalRootZoneProfile

        return CanonicalRootZoneProfile(
            schema_version="canonical_root_zone_profile.v1",
            product_version="root-zone-hydraulics/1.0.0",
            tenant_id="tenant-1",
            field_id="fld-1",
            season_id="sea-1",
            crop="maize",
            root_policy_id="rp-1",
            root_policy_version="maize-roots.v1",
            soil_hydraulic_profile_id="shp-1",
            source_soil_profile_hash="soil-hash",
            generated_at="2026-07-13T00:00:00+00:00",
            effective_at="2026-07-13T00:00:00+00:00",
            root_depth_m=0.6,
            effective_root_zone_m=0.48,
            taw_mm=100.0,
            raw_fraction=0.5,
            raw_mm=50.0,
            root_zone_refill_cap_mm=50.0,
            field_capacity_weighted=0.30,
            wilting_point_weighted=0.12,
            available_water_capacity_weighted=0.18,
            infiltration_mm_h=12.0,
            ksat_mm_h=20.0,
            soil_ec_ds_m=1.2,
            layer_contributions=[],
            evidence={},
            quality_status="verified",
            operational_eligible=True,
            limitations=[],
            profile_digest="c" * 64,
        )

    monkeypatch.setattr(c, "resolve_canonical_root_zone_profile", root_zone)


def test_canonical_state_uses_server_truth_and_digests(canonical_patches):
    from api.canonical_water_state import resolve_canonical_water_state

    out = asyncio.run(
        resolve_canonical_water_state(
            FakeConn(), tenant_id="tenant-1", field_id="fld-1", horizon_days=3
        )
    )
    assert out.operational_eligible is True
    assert out.depletion_mm == 20.0
    assert out.soil_texture == "governed_hydraulic_profile"
    assert len(out.forecast) == 3
    assert len(out.water_state_digest) == 64
    assert len(out.weather_snapshot_digest) == 64


def test_unmodelled_runoff_is_declared_not_reported_as_a_measured_zero(canonical_patches):
    """صفرٌ صريح يُقرأ قياساً، والجريانُ غيرُ منمذَجٍ أصلاً في هذا المُنتِج.

    والأثرُ اتّجاهيّ لا عشوائيّ: كلُّ المطر يُحتسَب فعّالاً ⇒ يُبخَس الاستنزافُ ويُنقَص
    الريّ، وأشدُّه على المنحدرات. والمستهلكون يُبدِلون صفراً عند الغياب، فالحسابُ لا
    يتغيّر — يتغيّر ادّعاؤه، ويصير النقصُ ظاهراً في `limitations` بدل أن يختفي في رقم.
    """
    from api.canonical_water_state import resolve_canonical_water_state

    out = asyncio.run(
        resolve_canonical_water_state(
            FakeConn(), tenant_id="tenant-1", field_id="fld-1", horizon_days=3
        )
    )
    assert all("runoff_mm" not in day for day in out.forecast), (
        "عاد الصفرُ المختلَق إلى التنبّؤ القانونيّ — وهو يمرّ إلى "
        "`daily_runoff_mm_by_date` فيدخل حسابَ المطر الفعّال بوصفه قياساً."
    )
    assert any("runoff" in limitation for limitation in out.limitations), (
        "الجريانُ غيرُ منمذَج ولا يُعلَن — وهو النقصُ الذي يُخفيه الصفر."
    )


@pytest.mark.parametrize("bad", [None, -1, True, "0", float("nan"), float("inf")])
@pytest.mark.parametrize("source", ["rain", "et0"])
def test_invalid_weather_cannot_be_verified(monkeypatch, canonical_patches, source, bad):
    import api.canonical_water_state as c

    forecast, et0 = c.get_weather_forecast, c.get_et0_series

    async def weather(*args, **kwargs):
        out = await forecast(*args, **kwargs)
        out["days"][0]["precipitation_mm"] = bad
        return out

    async def series(**kwargs):
        out = await et0(**kwargs)
        out["daily_et0_mm"][0] = bad
        return out

    monkeypatch.setattr(
        c,
        "get_weather_forecast" if source == "rain" else "get_et0_series",
        weather if source == "rain" else series,
    )
    out = asyncio.run(
        c.resolve_canonical_water_state(
            FakeConn(), tenant_id="tenant-1", field_id="fld-1", horizon_days=1
        )
    )
    assert out["status"] == "blocked"
    assert out["reason"] == (
        "canonical_rain_incomplete" if source == "rain" else "canonical_et0_incomplete"
    )


def test_missing_rain_is_not_a_dry_day(monkeypatch, canonical_patches):
    import api.canonical_water_state as c

    forecast = c.get_weather_forecast

    async def weather(*args, **kwargs):
        out = await forecast(*args, **kwargs)
        del out["days"][0]["precipitation_mm"]
        return out

    monkeypatch.setattr(c, "get_weather_forecast", weather)
    out = asyncio.run(
        c.resolve_canonical_water_state(
            FakeConn(), tenant_id="tenant-1", field_id="fld-1", horizon_days=1
        )
    )
    assert out["status"] == "blocked"
    assert out["reason"] == "canonical_rain_incomplete"


def test_explicit_zero_weather_and_real_elevation_survive(monkeypatch, canonical_patches):
    import api.canonical_water_state as c

    async def et0(**kwargs):
        assert kwargs["elevation_m"] == -50.0
        return {"daily_et0_mm": [0.0]}

    monkeypatch.setattr(c, "get_et0_series", et0)
    out = asyncio.run(
        c.resolve_canonical_water_state(
            FakeConn(elevation=-50.0), tenant_id="tenant-1", field_id="fld-1", horizon_days=1
        )
    )
    assert out.operational_eligible is True
    assert out.forecast[0]["rain_mm"] == 0.0
    assert out.forecast[0]["et0_mm"] == 0.0
    assert out.evidence["location"]["elevation_m"] == -50.0


@pytest.mark.parametrize("bad", [None, True, "2000", float("nan"), float("inf")])
def test_elevation_is_never_invented(canonical_patches, bad):
    from api.canonical_water_state import resolve_canonical_water_state

    out = asyncio.run(
        resolve_canonical_water_state(
            FakeConn(elevation=bad), tenant_id="tenant-1", field_id="fld-1", horizon_days=1
        )
    )
    assert out["status"] == "blocked"
    assert out["reason"] == "canonical_field_elevation_missing"


@pytest.mark.parametrize("offsets", [[-1, 0], [1, 2], [0, 0], [0, 2], [0, None]])
def test_forecast_must_cover_current_contiguous_dates(monkeypatch, canonical_patches, offsets):
    import api.canonical_water_state as c

    forecast = c.get_weather_forecast

    async def weather(*args, **kwargs):
        out = await forecast(*args, **kwargs)
        for day, offset in zip(out["days"], offsets, strict=True):
            day["date"] = (
                None
                if offset is None
                else (datetime.now(UTC).date() + timedelta(days=offset)).isoformat()
            )
        return out

    monkeypatch.setattr(c, "get_weather_forecast", weather)
    out = asyncio.run(
        c.resolve_canonical_water_state(
            FakeConn(), tenant_id="tenant-1", field_id="fld-1", horizon_days=2
        )
    )
    assert out["status"] == "blocked"
    assert out["reason"] == "weather_forecast_dates_invalid"


def test_forecast_uses_provider_calendar_at_utc_date_boundary(monkeypatch, canonical_patches):
    import api.canonical_water_state as c

    today = datetime.now(UTC).date()

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime.combine(today, datetime.min.time(), tzinfo=UTC).replace(hour=22)

    forecast = c.get_weather_forecast

    async def weather(*args, **kwargs):
        out = await forecast(*args, **kwargs)
        out["timezone"] = "Asia/Aden"
        out["days"][0]["date"] = (today + timedelta(days=1)).isoformat()
        return out

    monkeypatch.setattr(c, "datetime", Clock)
    monkeypatch.setattr(c, "get_weather_forecast", weather)
    out = asyncio.run(
        c.resolve_canonical_water_state(
            FakeConn(), tenant_id="tenant-1", field_id="fld-1", horizon_days=1
        )
    )
    assert out.operational_eligible is True
    assert out.forecast[0]["date"] == (today + timedelta(days=1)).isoformat()
    # One Aden day ends at Aden midnight (UTC+3), i.e. 21:00 UTC on the same date.
    assert (
        out.forecast_window_end_utc
        == datetime.combine(today + timedelta(days=1), datetime.min.time(), UTC)
        .replace(hour=21)
        .isoformat()
    )


@pytest.mark.parametrize(
    "key,bad,reason",
    [
        ("depletion_mm", -1, "invalid_ground_truth_depletion"),
        ("depletion_mm", float("nan"), "invalid_ground_truth_depletion"),
        ("depletion_mm", float("inf"), "invalid_ground_truth_depletion"),
        ("confidence", float("nan"), "invalid_depletion_confidence"),
        ("confidence", 1.1, "invalid_depletion_confidence"),
        ("ledger_date", None, "invalid_water_ledger_date"),
    ],
)
def test_invalid_ledger_is_blocked(canonical_patches, key, bad, reason):
    from api.canonical_water_state import resolve_canonical_water_state

    out = asyncio.run(
        resolve_canonical_water_state(
            FakeConn(ledger_values={key: bad}),
            tenant_id="tenant-1",
            field_id="fld-1",
            horizon_days=1,
        )
    )
    assert out["status"] == "blocked"
    assert out["reason"] == reason


def test_future_ledger_is_not_fresh(canonical_patches):
    from api.canonical_water_state import resolve_canonical_water_state

    out = asyncio.run(
        resolve_canonical_water_state(
            FakeConn(ledger_values={"ledger_date": datetime.now(UTC).date() + timedelta(days=20)}),
            tenant_id="tenant-1",
            field_id="fld-1",
            horizon_days=1,
        )
    )
    assert out["status"] == "blocked"
    assert out["reason"] == "water_ledger_date_in_future"


def test_stale_ledger_remains_degraded(canonical_patches):
    from api.canonical_water_state import resolve_canonical_water_state

    out = asyncio.run(
        resolve_canonical_water_state(
            FakeConn(ledger_values={"ledger_date": datetime.now(UTC).date() - timedelta(days=4)}),
            tenant_id="tenant-1",
            field_id="fld-1",
            horizon_days=1,
        )
    )
    assert out.operational_eligible is False
    assert out.quality_status == "degraded"


def test_canonical_state_blocks_without_ledger(canonical_patches):
    from api.canonical_water_state import resolve_canonical_water_state

    out = asyncio.run(
        resolve_canonical_water_state(
            FakeConn(ledger=False), tenant_id="tenant-1", field_id="fld-1"
        )
    )
    assert out["status"] == "blocked"
    assert out["reason"] == "no_ground_truth_depletion"


def test_canonical_state_blocks_without_root_zone(monkeypatch, canonical_patches):
    import api.canonical_water_state as c
    from api.canonical_water_state import resolve_canonical_water_state

    async def blocked(*args, **kwargs):
        return {"status": "blocked", "reason": "governed_soil_hydraulic_profile_missing"}

    monkeypatch.setattr(c, "resolve_canonical_root_zone_profile", blocked)
    out = asyncio.run(
        resolve_canonical_water_state(
            FakeConn(), tenant_id="tenant-1", field_id="fld-1", horizon_days=2
        )
    )
    assert out["status"] == "blocked"
    assert out["reason"] == "governed_soil_hydraulic_profile_missing"


def test_operational_route_carries_source_digests(monkeypatch, canonical_patches):
    from types import SimpleNamespace

    import api.routers.irrigation_mpc as route
    from api.canonical_water_state import resolve_canonical_water_state

    aquifer_checks = []
    season_graph_checks = []

    class FieldConnection(FakeConn):
        async def fetchval(self, sql, *args):
            if "FROM field_irrigation_source_assignments" in sql:
                assert "s.source_type = 'well'" in sql
                field_id, start, end, tenant_id = args
                assert (field_id, tenant_id) == ("fld-1", "tenant-1")
                # The plan covers today's local (here UTC) calendar day, so the well window
                # ends at the next local midnight, never a full 24 h past "now".
                today = datetime.now(UTC).date()
                assert end == datetime.combine(today + timedelta(days=1), datetime.min.time(), UTC)
                assert start < end <= start + timedelta(days=1)
                aquifer_checks.append(field_id)
                return False  # This field has no overlapping well binding.
            if "FROM canonical_irrigation_capability_graphs" in sql:
                assert args == ("tenant-1", "fld-1", "sea-1")
                assert len(snapshots) == 1
                season_graph_checks.append(args)
                return False  # No well graph exists in this canonical season.
            return await super().fetchval(sql, *args)

        async def fetchrow(self, sql, *args):
            if "SELECT 1 FROM fields" in sql:
                assert args == ("fld-1",)
                return Row(field_id="fld-1")
            return await super().fetchrow(sql, *args)

        async def fetch(self, sql, field_id, now, sample_qualities):
            assert "FROM field_irrigation_source_assignments" in sql
            assert "q.quality = ANY($3::text[])" in sql
            assert field_id == "fld-1"
            assert sample_qualities == ["certified", "field_validated", "laboratory_verified"]
            return []

    user = SimpleNamespace(tenant_id="tenant-1")
    conn = FieldConnection()

    @asynccontextmanager
    async def tenant_connection(actor):
        assert actor is user
        yield conn

    snapshots = []

    async def observe_resolution(connection, *, tenant_id, field_id, horizon_days):
        assert connection is conn
        assert (tenant_id, field_id, horizon_days) == ("tenant-1", "fld-1", 1)
        # The window comes from the resolved forecast, so resolution precedes the check.
        assert aquifer_checks == []
        assert season_graph_checks == []
        snapshot = await resolve_canonical_water_state(
            connection, tenant_id=tenant_id, field_id=field_id, horizon_days=horizon_days
        )
        snapshots.append(snapshot)
        return snapshot

    monkeypatch.setattr(route, "tenant_connection", tenant_connection)
    monkeypatch.setattr(route, "resolve_canonical_water_state", observe_resolution)
    request = route.RecommendationRequest(horizon_days=1)
    out = asyncio.run(route.irrigation_mpc_recommendation("fld-1", request, user=user))

    assert aquifer_checks == ["fld-1"]
    assert season_graph_checks == [("tenant-1", "fld-1", "sea-1")]
    (snapshot,) = snapshots
    assert out["mode"] == "operational"
    provenance = out["facts_provenance"]
    assert provenance["ledger_snapshot_hash"] == snapshot.water_state_digest
    assert provenance["weather_snapshot_hash"] == snapshot.weather_snapshot_digest
    assert provenance["soil_snapshot_hash"] == snapshot.soil_profile_digest


def test_variety_comes_from_cultivar_only_never_seed_variety_source(monkeypatch, canonical_patches):
    """F1 contract: cultivar=NULL + seed_variety_source='XYZ' ⇒ variety=None (generic
    tier), never 'XYZ'. seed_variety_source is the seed supplier (v42), not a variety."""
    import inspect

    import api.canonical_water_state as c
    from api.canonical_water_state import resolve_canonical_water_state

    captured = {}

    async def root_zone(*args, **kwargs):
        captured.update(kwargs)
        return {"status": "blocked", "reason": "stop_here"}

    monkeypatch.setattr(c, "resolve_canonical_root_zone_profile", root_zone)

    class SupplierConn(FakeConn):
        async def fetchrow(self, sql, *args):
            if "FROM seasons" in sql and "season_id" in sql:
                assert "seed_variety_source" not in sql, (
                    "variety path must not read the supplier column"
                )
                # The row may still physically carry the column; it must be ignored.
                return Row(
                    season_id="sea-1",
                    sowing_date=date.today(),
                    crops=["maize"],
                    cultivar=None,
                    seed_variety_source="XYZ",
                )
            return await super().fetchrow(sql, *args)

    asyncio.run(
        resolve_canonical_water_state(
            SupplierConn(), tenant_id="tenant-1", field_id="fld-1", horizon_days=1
        )
    )
    assert "variety" in captured
    assert captured["variety"] is None
    # No CODE line (comments excluded — the source contract comment names the
    # column deliberately) may reference the supplier column in this module.
    code_lines = [ln for ln in inspect.getsource(c).splitlines() if not ln.lstrip().startswith("#")]
    assert not any("seed_variety_source" in ln for ln in code_lines)


# canonical_water_state transitively imports platform runtime modules (field_context /
# weather_service_client) that require fastapi. The root "Unit Tests" CI job runs pure-logic
# tests_v9 without fastapi installed, so skip this module there (same precedent as the MPC
# route tests). It still runs anywhere fastapi is present.
pytestmark = [
    pytest.mark.unit,
    pytest.mark.skipif(find_spec("fastapi") is None, reason="requires fastapi (platform runtime)"),
]


# CANONICAL-WATER-STATE-ET0-INPUT-KEYS-01 — شاهدٌ تنفيذيّ من مُخرَج الطقس الحقيقيّ إلى نواة ET0 الحقيقيّة:
# حمولةُ مزوّدٍ بشكل Open-Meteo ⇒ ``normalize_daily`` ⇒ ``build_canonical_weather_state`` ⇒ ``forecast_view``
# (ما يُرجِعه ``/v1/weather/forecast`` فعلاً) ⇒ ``resolve_canonical_water_state`` ⇒ ``et0_series_product``
# (نواة المحرّك نفسها، بلا HTTP). لا يُزيَّف طرفٌ يحمل أسماءَ الحقول.
_WEATHER_SERVICE = (
    __import__("pathlib").Path(__file__).resolve().parents[1] / "services/weather-service"
)


def _provider_daily(n, *, with_rh=True, with_mean_wind=True):
    start = datetime.now(UTC).date()
    daily = {
        "time": [(start + timedelta(days=i)).isoformat() for i in range(n)],
        "temperature_2m_max": [32.0] * n,
        "temperature_2m_min": [18.0] * n,
        "precipitation_sum": [0.0] * n,
        "et0_fao_evapotranspiration": [6.1] * n,
        "wind_speed_10m_max": [36.0] * n,  # كم/س ⇒ 10 م/ث — القصوى، لا تُستعمَل
        "shortwave_radiation_sum": [24.0] * n,
    }
    if with_rh:
        daily["relative_humidity_2m_mean"] = [40.0] * n
    if with_mean_wind:
        daily["wind_speed_10m_mean"] = [10.8] * n  # كم/س ⇒ 3 م/ث على 10م
    return {"daily": daily, "timezone": "UTC"}


@pytest.fixture
def real_weather_chain(monkeypatch, canonical_patches):
    import sys

    import api.canonical_water_state as c

    sys.path.insert(0, str(_WEATHER_SERVICE))
    from canonical_weather_state import build_canonical_weather_state, forecast_view
    from et0 import et0_series_product
    from open_meteo import normalize_daily

    seen = {}

    def install(**provider_kw):
        async def forecast(lat, lon, *, days, **_):
            series = normalize_daily(
                _provider_daily(days, **provider_kw),
                lat=lat,
                lon=lon,
                source="open-meteo",
                model="best_match",
            )
            state = build_canonical_weather_state(
                lat_deg=lat, valid_time=series["range"]["start"], forecast_series=series
            )
            return forecast_view(state)

        async def et0(**kwargs):
            seen.update(kwargs)
            kwargs.pop("tenant_id", None)
            return et0_series_product(**kwargs)

        monkeypatch.setattr(c, "get_weather_forecast", forecast)
        monkeypatch.setattr(c, "get_et0_series", et0)
        return seen

    return install


def _resolve(horizon=3):
    from api.canonical_water_state import resolve_canonical_water_state

    return asyncio.run(
        resolve_canonical_water_state(
            FakeConn(), tenant_id="tenant-1", field_id="fld-1", horizon_days=horizon
        )
    )


def test_the_real_forecast_reaches_penman_monteith_with_converted_wind(real_weather_chain):
    seen = real_weather_chain()
    out = _resolve()
    # المفاتيحُ التي يُصدِرها المُطبِّع فعلاً تصل إلى المحرّك.
    assert seen["daily_rh_mean_pct"] == [40.0] * 3
    # 10.8 كم/س ⇒ 3.0 م/ث على 10م ⇒ ×4.87/ln(67.8·10−5.42) ≈ 0.748 ⇒ 2.244 م/ث على 2م.
    assert seen["daily_wind_2m_ms"] == [pytest.approx(2.244, abs=1e-3)] * 3
    # لا القصوى (10 م/ث) ولا المتوسّطُ غيرُ المحوَّل (3 م/ث).
    assert all(w not in (10.0, 3.0) for w in seen["daily_wind_2m_ms"])
    assert [d["et0_method"] for d in out.forecast] == ["fao56_penman_monteith"] * 3
    assert out.quality_status == "verified"
    assert not any("et0_reference_unavailable" in x for x in out.limitations)


@pytest.mark.parametrize(
    "provider_kw", [{"with_rh": False}, {"with_mean_wind": False}], ids=["no-rh", "no-mean-wind"]
)
def test_a_missing_pm_input_degrades_and_never_borrows_the_max_wind(
    real_weather_chain, provider_kw
):
    seen = real_weather_chain(**provider_kw)
    out = _resolve()
    assert [d["et0_method"] for d in out.forecast] == ["hargreaves_fallback"] * 3
    if not provider_kw.get("with_mean_wind", True):
        assert seen["daily_wind_2m_ms"] == [None] * 3  # القصوى لا تملأ الغياب
    assert out.quality_status == "degraded"
    assert out.operational_eligible is True  # ET0 متدهورٌ لا غائب
    assert any("et0_reference_unavailable: 3/3" in x for x in out.limitations)


def test_an_engine_that_does_not_declare_its_method_is_not_reference(canonical_patches):
    """مُنتِجٌ لا يُعلِن ``methods`` (كالبديل في الحزمة أعلاه) يُعدّ متدهوراً — لا «verified» افتراضاً."""
    out = _resolve(horizon=1)
    assert out.forecast[0]["et0_method"] is None
    assert out.quality_status == "degraded"


def _window_state(end):
    from types import SimpleNamespace

    return SimpleNamespace(forecast_window_end_utc=end)


@pytest.mark.parametrize(
    "raw",
    [None, "", "not-a-time", "2026-11-29T00:00:00", "2026-11-28T11:00:00+00:00"],
)
def test_daily_well_window_never_narrows_without_a_later_bound(raw):
    from api.routers.irrigation_mpc import daily_well_window_end

    now = datetime(2026, 11, 28, 12, 0, tzinfo=UTC)
    state = None if raw is None else _window_state(raw)
    # Missing, unparsable, naive or past bounds keep the wider now + horizon window.
    assert daily_well_window_end(state, now, 2) == now + timedelta(days=2)


def test_daily_well_window_ends_at_the_forecast_local_midnight():
    from api.routers.irrigation_mpc import daily_well_window_end

    now = datetime(2026, 11, 28, 12, 0, tzinfo=UTC)
    end = daily_well_window_end(_window_state("2026-11-28T21:00:00+00:00"), now, 1)
    assert end == datetime(2026, 11, 28, 21, 0, tzinfo=UTC)
    # A bound beyond now + horizon is capped: the window can only shrink, never widen.
    capped = daily_well_window_end(_window_state("2026-12-09T00:00:00+00:00"), now, 1)
    assert capped == now + timedelta(days=1)


def test_tomorrows_well_no_longer_blocks_todays_daily_plan(monkeypatch, canonical_patches):
    """IRR-DAILY-MPC-WELL-WINDOW-OVERREACH-01: an assignment that starts after the forecast's
    last local day is outside a one-day plan; one that overlaps today still blocks."""
    from types import SimpleNamespace

    import api.routers.irrigation_mpc as route

    today = datetime.now(UTC).date()
    local_midnight = datetime.combine(today + timedelta(days=1), datetime.min.time(), UTC)

    def connection(well_from):
        class Conn(FakeConn):
            async def fetchval(self, sql, *args):
                if "FROM field_irrigation_source_assignments" in sql:
                    _field, start, end, _tenant = args
                    return well_from < end  # SQL: valid_from < $3 AND open-ended
                if "FROM canonical_irrigation_capability_graphs" in sql:
                    return False
                return await super().fetchval(sql, *args)

        return Conn()

    user = SimpleNamespace(tenant_id="tenant-1")
    for well_from, blocked in (
        (local_midnight + timedelta(hours=6), False),  # tomorrow morning
        (local_midnight - timedelta(seconds=1), True),  # still today
    ):
        conn = connection(well_from)

        @asynccontextmanager
        async def tenant_connection(actor, _conn=conn):
            yield _conn

        monkeypatch.setattr(route, "tenant_connection", tenant_connection)
        out = asyncio.run(route._source_canonical_water(user, "fld-1", 1))
        if blocked:
            assert out == {
                "status": "blocked",
                "reason": "AQUIFER_ALLOCATION_UNVERIFIED",
                "field_id": "fld-1",
            }
        else:
            assert getattr(out, "season_id", None) == "sea-1", out


@pytest.mark.parametrize(
    "status,blocker,expected_status",
    [
        (422, "AQUIFER_ALLOCATION_UNVERIFIED", None),
        (422, "water_source_binding_unresolved", None),
        (422, None, 422),
        (404, "AQUIFER_ALLOCATION_UNVERIFIED", 404),
        (503, "AQUIFER_ALLOCATION_UNVERIFIED", 503),
    ],
)
def test_missing_weather_context_preserves_aquifer_denial(
    monkeypatch, status, blocker, expected_status
):
    from types import SimpleNamespace

    from fastapi import HTTPException

    import api.routers.irrigation_mpc as route

    conn = object()
    calls = []
    error = HTTPException(status_code=status, detail="synthetic context error")

    @asynccontextmanager
    async def tenant_connection(user):
        assert user.tenant_id == "tenant-1"
        yield conn

    async def resolve(connection, **kwargs):
        assert connection is conn
        assert kwargs == {
            "tenant_id": "tenant-1",
            "field_id": "fld-1",
            "horizon_days": 2,
        }
        raise error

    async def gate(connection, field_id, **kwargs):
        assert connection is conn
        assert field_id == "fld-1"
        assert kwargs["tenant_id"] == "tenant-1"
        assert kwargs["season_id"] is None
        assert kwargs["end"] - kwargs["start"] == timedelta(days=2)
        calls.append(kwargs)
        return blocker

    monkeypatch.setattr(route, "tenant_connection", tenant_connection)
    monkeypatch.setattr(route, "resolve_canonical_water_state", resolve)
    monkeypatch.setattr(route, "aquifer_allocation_blocker", gate)
    user = SimpleNamespace(tenant_id="tenant-1")
    if expected_status is None:
        assert asyncio.run(route._source_canonical_water(user, "fld-1", 2)) == {
            "status": "blocked",
            "reason": blocker,
            "field_id": "fld-1",
        }
    else:
        with pytest.raises(HTTPException) as failure:
            asyncio.run(route._source_canonical_water(user, "fld-1", 2))
        assert failure.value is error
        assert failure.value.status_code == expected_status
    assert len(calls) == (1 if status == 422 else 0)
