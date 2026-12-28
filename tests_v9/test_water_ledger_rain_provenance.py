"""F06-L: weather identity survives rain correction, carry-forward and SQL writes.

No live provider/database: pure consumers run unchanged, and the worker is exercised
with an HTTP transport fixture and a recording connection at the persistence boundary.
"""

from __future__ import annotations

import json
import re
import sys
from contextlib import asynccontextmanager
from datetime import UTC, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx
import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "services/sahool-platform"))

from api import water_ledger_inputs as rain  # noqa: E402

pytestmark = pytest.mark.unit
TODAY = datetime.now(ZoneInfo("Asia/Aden")).date()
AUTO = "water-balance-auto"


def _ledger_zone_where_today_is_midday(now: datetime | None = None) -> str:
    """A fixed-offset zone in which the local date at ``now`` is ``TODAY``, near its noon.

    ``TODAY`` is fixed when the module is collected, while the worker reads the clock when it
    runs. A run whose collection and execution straddle midnight in Asia/Aden (21:00Z) used to
    give the worker the next day, so the forecast fixture no longer matched its ledger date
    (lab finding on main 08becc45). Pointing ``WATER_LEDGER_TIMEZONE`` at this zone keeps the
    worker's date equal to ``TODAY`` and at least six hours from either midnight.
    """
    now = now or datetime.now(UTC)
    noon = datetime.combine(TODAY, time(12), UTC)
    # Real offsets run from UTC-12 to UTC+14; the clamp still leaves local time near noon.
    hours = max(-12, min(14, round((noon - now).total_seconds() / 3600)))
    zone = f"Etc/GMT{-hours:+d}"  # Etc/GMT signs are inverted: Etc/GMT-3 is UTC+3.
    local = now.astimezone(ZoneInfo(zone))
    assert local.date() == TODAY and 6 <= local.hour <= 18, (zone, local, TODAY)
    return zone


# Moments at which this module can be collected or run: from the start of TODAY in Asia/Aden
# (21:00Z the day before) to past its end, when a run straddles midnight.
_DAY_START = datetime.combine(TODAY - timedelta(days=1), time(21), UTC)
_CLOCKS = {
    "aden-day-start": _DAY_START,
    "aden-noon": _DAY_START + timedelta(hours=12),
    "aden-just-past-midnight": _DAY_START + timedelta(days=1, minutes=30),
    "utc-day-end": datetime.combine(TODAY, time(23, 59), UTC),
}


@pytest.mark.parametrize("now", list(_CLOCKS.values()), ids=list(_CLOCKS))
def test_ledger_zone_keeps_today_near_noon_at_every_collection_moment(now):
    zone = _ledger_zone_where_today_is_midday(now)
    local = now.astimezone(ZoneInfo(zone))
    assert local.date() == TODAY and 6 <= local.hour <= 18


def _freeze_clock(monkeypatch, now: datetime) -> None:
    """Freeze ``datetime.datetime.now`` at ``now`` for ``run_water_ledger_once`` only.

    The worker imports ``datetime`` when it is called, so the class itself is replaced while the
    test runs. A module imported for the first time during the test keeps the replacement after
    monkeypatch restores it, so every other caller, then and later, gets the real clock.
    """
    import datetime as datetime_module
    import sys as _sys

    real = datetime_module.datetime

    class _Frozen(real):
        @classmethod
        def now(cls, tz=None):
            if _sys._getframe(1).f_code.co_name != "run_water_ledger_once":
                return real.now(tz)
            return now.astimezone(tz) if tz else now.replace(tzinfo=None)

    monkeypatch.setattr(datetime_module, "datetime", _Frozen)


def test_frozen_clock_is_seen_only_by_the_ledger_worker(monkeypatch):
    frozen = _CLOCKS["aden-just-past-midnight"]
    _freeze_clock(monkeypatch, frozen)
    import datetime as datetime_module

    def run_water_ledger_once():
        return datetime_module.datetime.now(UTC)

    assert run_water_ledger_once() == frozen
    assert abs(datetime_module.datetime.now(UTC) - datetime.now(UTC)) < timedelta(minutes=1)


def _row(days=1, **overrides):
    return {
        "ledger_date": TODAY - timedelta(days=days),
        "created_by": AUTO,
        "decision": "auto:irrigation_unobserved",
        "depletion_mm": 20.0,
        "etc_mm": 6.0,
        "irrigation_mm": 0.0,
        "rain_mm": 10.0,
        "rain_source": "forecast",
        "rain_provenance": None,
        "taw_mm": 120.0,
        "raw_mm": 60.0,
        **overrides,
    }


def _archive(model="best_match", *, source="open-meteo-archive", kind="model_grid_cell"):
    return {
        "source": source,
        "model": model,
        "source_kind": kind,
        "source_snapshot_id": "weather-archive-snapshot",
        "timezone": "Asia/Aden",
        "days": [{"date": (TODAY - timedelta(days=1)).isoformat(), "precipitation_mm": 2.0}],
    }


@pytest.mark.parametrize(
    "model,expected",
    [("era5", "reanalysis"), ("best_match", "model_archive"), (None, "model_archive")],
)
def test_archive_model_is_not_discarded_or_assumed_to_be_era5(model, expected):
    rows = [_row(2, rain_source="reanalysis"), _row()]
    updates, _ = rain.rebuild_rain_chain(
        rows, rain.observed_rain_by_date(_archive(model)), TODAY, AUTO
    )
    assert updates[0]["rain_source"] == expected
    provenance = updates[0]["rain_provenance"]
    assert provenance["source"] == "open-meteo-archive"
    assert provenance["model"] == model
    assert provenance["source_snapshot_id"] == "weather-archive-snapshot"
    assert provenance["valid_date"] == (TODAY - timedelta(days=1)).isoformat()


@pytest.mark.parametrize("kind", ["station_observed", "field_measured"])
def test_declared_gauge_rain_is_not_relabelled_as_a_model(kind):
    payload = _archive(None, source="gauge-7", kind=kind)
    updates, _ = rain.rebuild_rain_chain(
        [_row(2), _row()], rain.observed_rain_by_date(payload), TODAY, AUTO
    )
    assert updates[0]["rain_source"] == kind
    assert updates[0]["rain_provenance"]["source"] == "gauge-7"


@pytest.mark.parametrize("second_mm, known", [(2.0, True), (3.0, False)])
def test_one_total_told_twice_is_no_conflict(second_mm, known):
    payload = _archive()
    again = payload["days"][0] | {
        "precipitation_mm": second_mm,
        "source_snapshot_id": "another-snapshot",
    }
    payload["days"].append(again)
    assert bool(rain.observed_rain_by_date(payload)) is known


def test_missing_metadata_cannot_certify_reanalysis_or_measurement():
    from api.water_ledger_auto import ledger_chain_forecast_rain

    payload = {"days": _archive()["days"]}
    parsed = rain.observed_rain_by_date(payload)
    value = parsed[TODAY - timedelta(days=1)]
    assert value.rain_source is None
    assert value.provenance["source"] is value.provenance["model"] is None
    rows = [_row(2, rain_source="reanalysis"), _row()]
    updates, _ = rain.rebuild_rain_chain(rows, parsed, TODAY, AUTO)
    after = {row["ledger_date"]: dict(row) for row in rows}
    for update in updates:
        after[update["ledger_date"]].update(update)
    limitation = ledger_chain_forecast_rain(list(reversed(list(after.values()))))
    assert limitation == {
        "forecast_rain_days": [(TODAY - timedelta(days=1)).isoformat()],
        "forecast_rain_mm": 10.0,
    }
    assert updates == [], "Unknown rain identity must not retire the forecast uncertainty guard"


@pytest.mark.parametrize(
    "source,provenance",
    [
        ("field_measured", {"schema_version": 1, "source": "gauge-7", "model": None}),
        ("reanalysis", None),
        ("observed", None),
    ],
)
def test_rebuilding_a_later_balance_preserves_its_rain_identity(source, provenance):
    rows = [_row(3), _row(2), _row(1, rain_source=source, rain_provenance=provenance)]
    payload = _archive()
    payload["days"][0]["date"] = (TODAY - timedelta(days=2)).isoformat()
    updates, _ = rain.rebuild_rain_chain(rows, rain.observed_rain_by_date(payload), TODAY, AUTO)
    assert updates[-1]["rain_source"] == source
    assert updates[-1]["rain_provenance"] == provenance


class _Connection:
    def __init__(self):
        self.updates = []
        self.inserts = []
        self.rows = [_row(2, rain_source="reanalysis"), _row()]

    @asynccontextmanager
    async def transaction(self):
        yield

    async def fetch(self, sql, *args):
        if "SELECT DISTINCT ON (f.field_id)" in sql:
            return [
                {
                    "field_id": "field-1",
                    "tenant_id": "11111111-1111-1111-1111-111111111111",
                    "lat": 15.0,
                    "lon": 44.0,
                    "elevation_m": 1000.0,
                    "field_crop": "wheat",
                    "sowing_date": TODAY - timedelta(days=30),
                    "season_id": None,
                    "cultivar": None,
                }
            ]
        if "FROM water_ledger" in sql and "rain_source" in sql:
            return self.rows
        return []

    async def fetchrow(self, sql, *args):
        if "SELECT depletion_mm, ledger_date" in sql:
            return self.rows[-1]
        if "FROM irrigation_runs" in sql:
            return {"mm": 0.0, "untracked": 0, "runs": 0}
        return None

    async def execute(self, sql, *args):
        if "UPDATE water_ledger SET rain_mm" in sql:
            record = {
                col: args[int(index) - 1] for col, index in re.findall(r"(\w+)\s*=\s*\$(\d+)", sql)
            }
            if isinstance(record.get("rain_provenance"), str):
                record["rain_provenance"] = json.loads(record["rain_provenance"])
            self.updates.append(record)
            return "UPDATE 1"
        return "SELECT 1"

    async def fetchval(self, sql, *args):
        if "INSERT INTO water_ledger" in sql:
            columns, values = re.search(
                r"INSERT INTO water_ledger\s*\((.*?)\)\s*VALUES\s*\((.*?)\)\s*ON CONFLICT",
                sql,
                re.S,
            ).groups()
            record = {}
            for col, value in zip(columns.split(","), values.split(","), strict=True):
                param = re.match(r"\s*\$(\d+)", value)
                if param:
                    record[col.strip()] = args[int(param.group(1)) - 1]
            if isinstance(record.get("rain_provenance"), str):
                record["rain_provenance"] = json.loads(record["rain_provenance"])
            self.inserts.append(record)
            return 1
        return None


class _Pool:
    def __init__(self, conn):
        self.conn = conn

    @asynccontextmanager
    async def acquire(self):
        yield self.conn


@pytest.mark.parametrize(
    "model,expected", [("era5", "reanalysis"), ("best_match", "model_archive")]
)
@pytest.mark.parametrize("clock", ["real", "aden-just-past-midnight"])
async def test_real_worker_keeps_archive_and_forecast_provenance_at_sql_boundary(
    monkeypatch, model, expected, clock
):
    from api.phase_runtime_workers import run_water_ledger_once

    monkeypatch.setenv("WATER_LEDGER_AUTO_ENABLED", "true")
    monkeypatch.setenv("WATER_DEFICIT_DECISION_BRIDGE_ENABLED", "false")
    # The frozen clock replays a run that straddles midnight in Asia/Aden, so the worker would
    # date the ledger TODAY + 1 without the pinned zone. It fails on any clock if the pin goes.
    now = None if clock == "real" else _CLOCKS[clock]
    zone = _ledger_zone_where_today_is_midday(now)
    if now is not None:
        _freeze_clock(monkeypatch, now)
    monkeypatch.setenv("WATER_LEDGER_TIMEZONE", zone)
    requests = []

    def handle(request):
        requests.append(request)
        if request.url.path.endswith("/historical"):
            return httpx.Response(200, json=_archive(model))
        if request.url.path.endswith("/forecast"):
            return httpx.Response(
                200,
                json={
                    "source": "open-meteo",
                    "model": "best_match",
                    "source_kind": "model_grid_cell",
                    "source_snapshot_id": "forecast-snapshot",
                    "timezone": "Asia/Aden",
                    "days": [
                        {
                            "date": TODAY.isoformat(),
                            "temp_max_c": 28.0,
                            "temp_min_c": 15.0,
                            "precipitation_mm": 0.0,
                        }
                    ],
                },
            )
        assert request.url.path.endswith("/agro/et0")
        return httpx.Response(
            200,
            json={
                "product": "et0",
                "unit": "mm/day",
                "et0_mm": 5.0,
                "method": "fao56_penman_monteith",
                "quality_status": "validated",
                "formula_version": "fao56-test",
                "weather_snapshot_id": "et0-snapshot",
                "valid_time": TODAY.isoformat(),
                "input_completeness": 1.0,
                "missing_inputs": [],
                "invalid_inputs": [],
                "limitations": [],
            },
        )

    client = httpx.AsyncClient
    monkeypatch.setattr(
        httpx, "AsyncClient", lambda **kw: client(transport=httpx.MockTransport(handle), **kw)
    )
    conn = _Connection()
    assert await run_water_ledger_once(_Pool(conn)) == 1
    assert len(requests) == 3
    assert conn.updates[0]["rain_source"] == expected
    assert conn.updates[0]["rain_provenance"]["model"] == model
    assert conn.updates[0]["rain_provenance"]["source_snapshot_id"] == "weather-archive-snapshot"
    assert conn.inserts[0]["rain_source"] == "forecast"
    assert conn.inserts[0]["rain_provenance"]["source_snapshot_id"] == "forecast-snapshot"
    assert conn.inserts[0]["rain_provenance"]["model"] == "best_match"


def test_public_projection_keeps_legacy_provenance_unknown():
    from api.water_ledger_compute import row_to_ledger_entry

    row = {
        key: None
        for key in (
            "field_id",
            "ledger_date",
            "created_at",
            "et0_mm",
            "kc",
            "etc_mm",
            "rain_mm",
            "irrigation_mm",
            "soil_moisture_pct",
            "depletion_mm",
            "deficit_mm",
            "stage",
            "decision",
            "confidence",
            "created_by",
        )
    }
    row.update(rain_source="reanalysis", rain_provenance=None)
    result = row_to_ledger_entry(row)
    assert result["rain_source"] == "reanalysis"
    assert result["rain_provenance"] is None
    row["rain_provenance"] = json.dumps(
        {"schema_version": 1, "source": "open-meteo-archive", "model": "best_match"}
    )
    assert row_to_ledger_entry(row)["rain_provenance"]["model"] == "best_match"


def test_legacy_number_only_callers_cannot_establish_a_weather_model():
    updates, _ = rain.rebuild_rain_chain(
        [_row(2), _row()], {TODAY - timedelta(days=1): 2.0}, TODAY, AUTO
    )
    assert updates == []
    fixed = rain.reconcile_forecast_rain(
        _row(), start_depletion_mm=20.0, observed_rain_mm=2.0, taw_mm=120.0, raw_mm=60.0
    )
    assert fixed is None


def test_a_persons_rain_replaces_the_identity_and_other_partial_writes_keep_it():
    from api.water_ledger_compute import LEDGER_SELECT_COLS, LEDGER_UPSERT_SQL

    # SQL boundary contract; PostgreSQL execution is separately exercised by the optional PG suite.
    assert "rain_source, rain_provenance" in LEDGER_SELECT_COLS
    assert (
        "rain_provenance = CASE WHEN NOT 'rain_mm' = ANY($17::text[]) OR" in LEDGER_UPSERT_SQL
        and "ELSE jsonb_build_object('stated_at', now()) END" in LEDGER_UPSERT_SQL
    )


@pytest.mark.parametrize("value", [None, "null", "[]", '"legacy-label"', [], 42])
def test_non_object_stored_provenance_is_not_evidence(value):
    assert rain.stored_rain_provenance({"rain_provenance": value}) is None


def test_malformed_jsonb_text_is_a_contract_error_not_fabricated_evidence():
    with pytest.raises(json.JSONDecodeError):
        rain.stored_rain_provenance({"rain_provenance": "not-json"})
