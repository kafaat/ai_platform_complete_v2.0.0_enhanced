"""The real water-balance worker, end to end: a calibrated probe reading changes today's entry.

SM-05/07/08 on a migrated PostgreSQL, through ``run_water_ledger_once`` itself (the harness of
``test_water_ledger_et0_provenance_live_pg.py``: weather and ET0 owners stubbed, the decision
bridge off). The root zone is stubbed to a canonical one with measured FC/WP, because building a
canonical soil profile is another module's subject; everything else is the production path:

- yesterday's row booked 30 mm of irrigation, from a run that stopped at 08:00;
- a sensor reading from yesterday evening, under an approved calibration, gives 57.0 mm;
- today's row starts from that measurement, names it, and names how the soil answered the water.

The second half moves the worker's clock over several days: archive rain, late bookings, farm
records and corrections of the reading arrive in every order, and no later pass may change a
measured start without saying why.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import functools
import itertools
import json
import os
import uuid

import pytest

# Switch read before any import (test_certification_switch_precedes_importorskip): the harness
# module below skips itself when asyncpg or the database is missing; on the certifying CI step
# that must fail instead.
_CERTIFICATION_REQUIRED = os.getenv("SOIL_CALIBRATION_CERTIFICATION_REQUIRED") == "1"
try:
    import asyncpg  # noqa: F401 - imported for the switch's sake; the harness uses it
except ImportError:
    if _CERTIFICATION_REQUIRED:
        raise
    pytest.importorskip("asyncpg")

from tests_v9.test_soil_moisture_calibration_live_pg import _Measured, _reading  # noqa: E402
from tests_v9.test_water_ledger_et0_provenance_live_pg import _WHY, TZ, _today, _World  # noqa: E402

if _WHY and _CERTIFICATION_REQUIRED:
    raise RuntimeError(
        f"SOIL_CALIBRATION_CERTIFICATION_REQUIRED=1 but the live database is unusable: {_WHY}"
    )

pytestmark = [
    pytest.mark.integration,
    pytest.mark.slow,
    # The harness module's skip does not carry over to its importers: declare it here.
    pytest.mark.skipif(bool(_WHY), reason=f"declared skip (not a pass): {_WHY}"),
]

ZONE = {
    "taw_mm": 90.0,
    "raw_mm": 45.0,
    "root_depth_m": 0.6,
    "field_capacity": 0.30,
    "wilting_point": 0.15,
    "source": "canonical_root_zone",
    "root_zone_texture_fallback": False,
    "depletion_fraction": 0.5,
    "depletion_fraction_default": False,
}


def _calibration(status="approved"):
    return {
        "slope": 0.9,
        "intercept": -2.0,
        "unit": "vwc_pct",
        "rmse_vwc_pct": 1.7,
        "sample_count": 6,
        "reference_method": "gravimetric_105C",
        "source_ids": ["probe-7"],
        "depth_from_cm": 10,
        "depth_to_cm": 30,
        "valid_from": "2026-01-01T00:00:00+03:00",
        "valid_until": "2027-12-31T00:00:00+03:00",
        "approved_by": "agronomist-1",
        "status": status,
    }


async def _canonical_zone(conn, **_kw):
    return dict(ZONE)


def _run(
    monkeypatch,
    *,
    yesterday_depletion,
    status="approved",
    reading_at=dt.time(18, 0),
    run=(dt.time(6, 0), dt.time(8, 0)),
    prior_age_days=1,
    calibration=None,
):
    async def go():
        from api import water_ledger_inputs

        monkeypatch.setattr(water_ledger_inputs, "ledger_root_zone", _canonical_zone)
        async with _World(monkeypatch, archive_rain=0.0) as w:
            today = _today()
            field = await w.field(elevation=2300.0, lat=15.35)
            yesterday = today - dt.timedelta(days=1)
            local = dt.timezone(dt.timedelta(hours=3))
            await w.ledger(
                field,
                today - dt.timedelta(days=prior_age_days),
                et0_mm=5.0,
                kc=1.0,
                etc_mm=5.0,
                rain_mm=0.0,
                irrigation_mm=30.0,
                depletion_mm=yesterday_depletion,
                deficit_mm=0.0,
                confidence=0.7,
                decision="auto:daily_balance",
                created_by="water-balance-auto",
                rain_source="observed",
                taw_mm=90.0,
                raw_mm=45.0,
            )
            if run is not None:
                await w.admin.execute(
                    "INSERT INTO irrigation_runs (tenant_id, field_id, started_at, stopped_at,"
                    " volume_mm, status) VALUES ($1::uuid, $2, $3, $4, 30, 'completed')",
                    w.tenant,
                    field,
                    dt.datetime.combine(
                        yesterday - dt.timedelta(days=prior_age_days - 1), run[0], tzinfo=local
                    ),
                    dt.datetime.combine(
                        yesterday - dt.timedelta(days=prior_age_days - 1), run[1], tzinfo=local
                    ),
                )
            evening = dt.datetime.combine(yesterday, reading_at, tzinfo=local)
            await w.admin.execute(
                "INSERT INTO soil_observations (observation_id, contract_version, tenant_id,"
                " field_id, property, value_json, unit, depth_from_cm, depth_to_cm, observed_at,"
                " received_at, source_type, source_id, quality_status, confidence,"
                " idempotency_key) VALUES ($1, 'soil-observation.v1', $2::uuid, $3,"
                " 'soil_moisture', '25.0'::jsonb, '%', 10, 30, $4, now(), 'sensor', 'probe-7',"
                " 'uncalibrated', 0.4, $1)",
                f"obs-{uuid.uuid4().hex[:12]}",
                w.tenant,
                field,
                evening,
            )
            await w.admin.execute(
                "INSERT INTO soil_regional_calibrations (calibration_id, tenant_id, field_id,"
                " governorate, product_type, status, payload) VALUES ($1, $2, $3, 'field',"
                " 'soil_moisture_sensor_linear', $4, $5::jsonb)",
                f"smc_{uuid.uuid4().hex[:12]}",
                w.tenant,
                field,
                status,
                json.dumps({**_calibration(status), **(calibration or {})}),
            )
            try:
                await w.workers.run_water_ledger_once(w.pool)
                return await w.row(field, today)
            finally:
                await w.admin.execute("DELETE FROM soil_observations WHERE field_id = $1", field)
                await w.admin.execute("DELETE FROM irrigation_runs WHERE field_id = $1", field)
                await w.admin.execute(
                    "DELETE FROM soil_regional_calibrations WHERE field_id = $1", field
                )

    return asyncio.run(go())


def test_an_approved_reading_starts_todays_balance_and_the_soil_answered_as_booked(monkeypatch):
    row = _run(monkeypatch, yesterday_depletion=40.0)  # 40 vs 57: within 2 sigma (20.4 mm)
    assert row is not None, "the worker wrote no entry"
    notes = row["decision"].removeprefix("auto:").split(";")
    assert "prior_depletion_from_calibrated_sensor" in notes
    assert "irrigation_response_as_expected" in notes
    assert "calibrated_sensor_disagrees_with_balance" not in notes
    # today = 57.0 measured + today's ETc (no rain, no irrigation), above RAW 45 mm
    assert float(row["depletion_mm"]) > 57.0 and float(row["deficit_mm"]) > 0


def test_a_probe_far_drier_than_booked_is_flagged_for_a_field_check(monkeypatch):
    row = _run(monkeypatch, yesterday_depletion=10.0)  # 10 vs 57: the water did not arrive
    notes = row["decision"].removeprefix("auto:").split(";")
    assert "calibrated_sensor_disagrees_with_balance" in notes
    assert "irrigation_response_less_than_booked" in notes


@pytest.mark.parametrize("rmse,compared", [(4.2, True), (7.5, False)])
def test_the_comparison_ends_at_the_root_zones_whole_water(monkeypatch, rmse, compared):
    """Twice the error is 50.4 mm, above RAW 45 and under TAW 90; then it is the 90 mm itself."""
    row = _run(monkeypatch, yesterday_depletion=0.0, calibration={"rmse_vwc_pct": rmse})
    notes = row["decision"].removeprefix("auto:").split(";")
    assert "prior_depletion_from_calibrated_sensor" in notes
    assert ("calibrated_sensor_disagrees_with_balance" in notes) is compared
    assert any(n.startswith("irrigation_response") for n in notes) is compared


def test_a_draft_calibration_leaves_the_carried_balance_alone(monkeypatch):
    row = _run(monkeypatch, yesterday_depletion=10.0, status="draft")
    notes = row["decision"].removeprefix("auto:").split(";")
    assert "prior_depletion_from_calibrated_sensor" not in notes
    assert not [n for n in notes if n.startswith("irrigation_response")]
    assert float(row["depletion_mm"]) < 45.0  # 10 mm carried + ETc, no measurement used


def test_the_flag_does_not_move_the_balance_the_probe_sets_it(monkeypatch):
    """Agreeing or not, today starts from the probe's 57.0 mm: the flag is a note only."""
    agree = _run(monkeypatch, yesterday_depletion=40.0)
    disagree = _run(monkeypatch, yesterday_depletion=10.0)
    assert "calibrated_sensor_disagrees_with_balance" in disagree["decision"]
    assert "calibrated_sensor_disagrees_with_balance" not in agree["decision"]
    assert float(agree["depletion_mm"]) == float(disagree["depletion_mm"])
    assert float(agree["deficit_mm"]) == float(disagree["deficit_mm"])


def test_a_reading_before_yesterdays_irrigation_does_not_erase_the_booked_water(monkeypatch):
    """F2: a morning reading taken before the 07:00-09:00 run is not the end of the day."""
    row = _run(
        monkeypatch,
        yesterday_depletion=10.0,
        reading_at=dt.time(6, 0),
        run=(dt.time(7, 0), dt.time(9, 0)),
    )
    notes = row["decision"].removeprefix("auto:").split(";")
    assert "prior_depletion_from_calibrated_sensor" not in notes
    assert float(row["depletion_mm"]) < 45.0  # 10 mm carried + ETc: the water still counts


@pytest.mark.parametrize("age_days", [3, 6])
def test_an_older_balance_is_not_compared_with_yesterdays_probe(monkeypatch, age_days):
    """F7: days of unbooked use lie between a balance from day -3 or -6 and the probe."""
    row = _run(monkeypatch, yesterday_depletion=10.0, prior_age_days=age_days, run=None)
    notes = row["decision"].removeprefix("auto:").split(";")
    assert "prior_depletion_from_calibrated_sensor" in notes
    assert "calibrated_sensor_disagrees_with_balance" not in notes
    assert not [n for n in notes if n.startswith("irrigation_response")]
    # The probe already holds the skipped days' use: today adds its own ETc to the measured
    # 57.0 mm and nothing for the gap (62.43 mm, not 73.29 after 3 days or 89.58 after 6).
    assert float(row["depletion_mm"]) == pytest.approx(57.0 + float(row["etc_mm"]), abs=0.02)


@pytest.mark.parametrize(
    "calibration",
    [
        {"valid_until": "2026-01-02T00:00:00+03:00"},  # expired before the reading
        {"depth_from_cm": 30, "depth_to_cm": 60},  # another depth
        {"source_ids": ["probe-9"]},  # another probe
    ],
)
def test_a_calibration_out_of_scope_leaves_the_chain_through_the_worker(monkeypatch, calibration):
    row = _run(monkeypatch, yesterday_depletion=10.0, calibration=calibration)
    notes = row["decision"].removeprefix("auto:").split(";")
    assert "prior_depletion_from_calibrated_sensor" not in notes
    assert float(row["depletion_mm"]) < 45.0


assert TZ == "Asia/Aden"

# ── several days of the real worker: what comes later must not undo a measurement in silence ──
_LOCAL = dt.timezone(dt.timedelta(hours=3))
#: N-1 (the probe's day), N (anchored on it) and N+1, ending today.
_D0, _D1, _D2 = (_today() - dt.timedelta(days=k) for k in (2, 1, 0))
_RUN_MM = 1.2 * 0.8  # what ``_Measured.automatic`` books


def _clock(day, hour, minute=0):
    return dt.datetime.combine(day, dt.time(hour, minute), tzinfo=_LOCAL)


class _Season(_World):
    """Fields whose rows are all written by the worker, on a clock the test moves."""

    def __init__(self, monkeypatch):
        super().__init__(monkeypatch)
        self.live: dict[str, _Measured] = {}
        self.forecast_mm: dict[tuple[float, dt.date], float] = {}
        self.archive_mm: dict[tuple[float, dt.date], float] = {}
        self.latitude: dict[str, float] = {}

    async def __aenter__(self):
        await super().__aenter__()
        # Hundreds of fields: do not wait for the disk on each seed statement.
        await self.admin.execute("SET synchronous_commit = off")
        from api import irrigation_closed_loop_runtime, water_ledger_inputs, weather_service_client

        self.runtime = irrigation_closed_loop_runtime
        self.mp.setattr(water_ledger_inputs, "ledger_root_zone", _canonical_zone)
        for name in ("crop_kc_profile", "resolve_crop_id"):  # the crop cards are parsed once
            self.mp.setattr(
                water_ledger_inputs, name, functools.lru_cache(getattr(water_ledger_inputs, name))
            )

        async def forecast(lat, lon, *, days=7, model="best_match"):
            return {
                "source": "open-meteo",
                "days": [
                    {
                        "date": day.isoformat(),
                        "temp_max_c": 28.0,
                        "temp_min_c": 12.0,
                        "precipitation_mm": self.forecast_mm.get((lat, day), 0.0),
                        "rh_mean_pct": 30.0,
                        "wind_mean_10m_ms": 3.0,
                        "solar_radiation_mj_m2": 24.0,
                    }
                    for day in (_D0 - dt.timedelta(days=1), _D0, _D1, _D2)
                ],
            }

        async def historical(lat, lon, *, start_date, end_date, tenant_id=None):
            return {
                "source": "open-meteo-archive",
                "model": "era5",
                "days": [
                    {"date": day.isoformat(), "precipitation_mm": mm}
                    for (at, day), mm in self.archive_mm.items()
                    if at == lat and start_date <= day.isoformat() <= end_date
                ],
            }

        self.mp.setattr(weather_service_client, "get_weather_forecast", forecast)
        self.mp.setattr(weather_service_client, "get_weather_historical", historical)
        return self

    async def __aexit__(self, *exc):
        # Evidence tables are append-only; the fields are unique to this run, so it stays.
        for table in ("soil_observation_supersessions", "irrigation_runs"):
            await self.admin.execute(f"DELETE FROM {table} WHERE tenant_id = $1::uuid", self.tenant)
        await super().__aexit__(*exc)

    async def start(self, *, depletion=10.0, calibrated=True):
        """A field with one computed balance two days before the anchored day."""
        latitude = 15.0 + len(self.fields) / 1000
        field = await self.field(elevation=2300.0, lat=latitude)
        self.latitude[field] = latitude
        await self.admin.execute(
            "UPDATE fields SET area_ha = 5, irrigation_efficiency_pct = 80 WHERE field_id = $1",
            field,
        )
        await self.ledger(
            field,
            _D0 - dt.timedelta(days=1),
            et0_mm=5.0,
            kc=1.0,
            etc_mm=5.0,
            rain_mm=0.0,
            irrigation_mm=0.0,
            depletion_mm=depletion,
            deficit_mm=0.0,
            confidence=0.7,
            decision="auto:daily_balance",
            created_by="water-balance-auto",
            rain_source="reanalysis",
            taw_mm=90.0,
            raw_mm=45.0,
        )
        if calibrated:
            await self.admin.execute(
                "INSERT INTO soil_regional_calibrations (calibration_id, tenant_id, field_id,"
                " governorate, product_type, status, payload) VALUES ($1, $2, $3, 'field',"
                " 'soil_moisture_sensor_linear', 'approved', $4::jsonb)",
                f"smc_{uuid.uuid4().hex[:12]}",
                self.tenant,
                field,
                json.dumps(_calibration()),
            )
        # The run harness of the other live file, on this world's field and connection.
        live = _Measured()
        live.tenant, live.field, live.admin = self.tenant, field, self.admin
        from api import canonical_as_applied_irrigation

        live.builders, live.runtime = canonical_as_applied_irrigation, self.runtime
        self.live[field] = live
        return field

    async def read(self, field, when, value=25.0, **over):
        return await _reading(
            self.admin, self.tenant, field, observed_at=when.isoformat(), value=value, **over
        )

    async def correct(self, field, reading, when, value):
        """A replacement reading and its link, as ``soil_store.persist_observation`` stores them."""
        await self.admin.execute(
            "INSERT INTO soil_observation_supersessions (tenant_id, superseded_observation_id,"
            " replacement_observation_id, reason) VALUES ($1::uuid, $2, $3, 'correction')",
            self.tenant,
            reading,
            await self.read(field, when, value),
        )

    async def at(self, moment, call):
        """``call`` with the platform's clock at ``moment``."""

        class _Clock(dt.datetime):
            @classmethod
            def now(cls, tz=None):
                return moment.astimezone(tz)

        with self.mp.context() as patch:
            patch.setattr(self.runtime, "datetime", _Clock)
            patch.setattr(dt, "datetime", _Clock)
            return await call()

    async def run(self, day, hour=12):
        await self.at(_clock(day, hour), lambda: self.workers.run_water_ledger_once(self.pool))

    async def irrigate(self, field, start, booked_at):
        """A 20-minute measured run, reconciled (and so booked) at ``booked_at``."""
        await self.at(booked_at, lambda: self.live[field].automatic(start))

    async def rows(self):
        """field ⇒ day ⇒ row, for every day computed so far."""
        out: dict[str, dict] = {field: {} for field in self.fields}
        for row in await self.admin.fetch(
            "SELECT * FROM water_ledger WHERE field_id = ANY($1::text[])", self.fields
        ):
            out[row["field_id"]][row["ledger_date"]] = row
        return out


def _notes(row):
    return row["decision"].removeprefix("auto:").split(";")


def _start(row):
    """The stored measured start, or None."""
    return next(
        (float(n.split(":")[1]) for n in _notes(row) if n.startswith("calibrated_start:")), None
    )


def _stated(row):
    return [
        n
        for n in _notes(row)
        if n.startswith(("calibrated_sensor_not_used:", "calibrated_sensor_anchor_withdrawn:"))
    ]


def _effective(mm):
    from api.water_balance import _effective_rain

    return _effective_rain(mm)


def _check_no_silent_change(before, after):
    for field, days in before.items():
        for day, row in days.items():
            if (start := _start(row)) is not None:
                now = after[field][day]
                assert _start(now) == start or _stated(now), (field, day, row, now)


#: When an event reaches the platform, relative to the worker's passes on N and N+1.
_SLOTS = ("before N", "during N", "between N and N+1", "after N+1 began")


async def test_the_balance_is_the_same_in_whatever_order_the_evidence_comes(monkeypatch):
    """Rain, a booking and a correction of the reading, each at every moment or never.

    The probe read 57.0 mm at 20:00 of N-1. Whatever came first, the final rows are those of a
    platform that knew everything from the start: anchored on 57.0 unless it rained on N-1,
    water went in after 20:00, or the reading was rejected; the day before and its water else.
    """
    times = (None, *range(len(_SLOTS)))
    cases = [
        (rain, booking, run_hour, correction)
        for rain, booking, correction in itertools.product(times, times, times)
        for run_hour in ((6, 21) if booking is not None else (6,))
    ]
    async with _Season(monkeypatch) as w:
        plan = {}
        for case in cases:
            field = await w.start()
            plan[field] = (*case, await w.read(field, _clock(_D0, 20)))
        await w.run(_D0)

        async def arrive(slot, now):
            for field, (rain, booking, run_hour, correction, reading) in plan.items():
                if rain == slot:
                    w.archive_mm[(w.latitude[field], _D0)] = 20.0
                if booking == slot:
                    await w.irrigate(field, _clock(_D0, run_hour), now)
                if correction == slot:
                    rejected = await _reading(
                        w.admin,
                        w.tenant,
                        field,
                        observed_at=_clock(_D0, 20, 5).isoformat(),
                        quality="rejected",
                    )
                    await w.admin.execute(
                        "INSERT INTO soil_observation_supersessions (tenant_id,"
                        " superseded_observation_id, replacement_observation_id, reason)"
                        " VALUES ($1::uuid, $2, $3, 'correction')",
                        w.tenant,
                        reading,
                        rejected,
                    )

        seen = await w.rows()
        for slot, (day, hour) in enumerate([(_D1, 6), (_D1, 18), (_D2, 6), (_D2, 18)]):
            await arrive(slot, _clock(day, hour - 1))
            await w.run(day, hour)
            now = await w.rows()
            _check_no_silent_change(seen, now)
            seen = now

        anchored = 0
        for field, (rain, booking, run_hour, correction, _) in plan.items():
            label = (rain, booking, run_hour, correction)
            days = seen[field]
            chain = 10.0 + days[_D0]["etc_mm"]
            chain -= _effective(20.0) if rain is not None else 0.0
            chain -= _RUN_MM if booking is not None else 0.0
            assert days[_D0]["depletion_mm"] == pytest.approx(max(chain, 0.0), abs=0.011), label
            holds = rain is None and correction is None and (booking is None or run_hour == 6)
            anchored += holds
            assert _start(days[_D1]) == (57.0 if holds else None), label
            assert bool(_stated(days[_D1])) != holds, label
            start = 57.0 if holds else days[_D0]["depletion_mm"]
            assert days[_D1]["depletion_mm"] == pytest.approx(
                start + days[_D1]["etc_mm"], abs=0.011
            ), label
            # No reading on N: N+1 is N carried forward, in every order, and says why.
            assert days[_D2]["depletion_mm"] == pytest.approx(
                days[_D1]["depletion_mm"] + days[_D2]["etc_mm"], abs=0.011
            ), label
            assert _stated(days[_D2]) == ["calibrated_sensor_not_used:no_sensor_reading"], label
        assert anchored == 5  # no event, or the 06:00 run at each of the four moments


async def test_rain_and_water_of_the_anchored_day_are_applied_to_its_measured_start(monkeypatch):
    """B1: the archive's rain for N, then a late booking for N, on two rows of the real worker."""
    async with _Season(monkeypatch) as w:
        dry, wet, lone = [await w.start() for _ in range(3)]
        for field in (dry, wet, lone):
            await w.read(field, _clock(_D0, 20))
        await w.run(_D0)
        await w.run(_D1)
        first = (await w.rows())[dry][_D1]
        assert _start(first) == 57.0
        w.archive_mm[(w.latitude[dry], _D1)] = 0.0
        w.archive_mm[(w.latitude[wet], _D1)] = 10.0
        await w.run(_D2, 6)
        await w.irrigate(wet, _clock(_D1, 9), _clock(_D2, 7))
        await w.irrigate(lone, _clock(_D1, 9), _clock(_D2, 7))
        await w.run(_D2, 18)
        rows = await w.rows()
        assert rows[dry][_D1]["rain_source"] == "reanalysis"
        expected = {dry: 0.0, wet: _effective(10.0) + _RUN_MM, lone: _RUN_MM}
        for field, water in expected.items():
            day = rows[field][_D1]
            assert _start(day) == 57.0 and not _stated(day)
            assert day["depletion_mm"] == pytest.approx(57.0 + day["etc_mm"] - water, abs=0.011)
            assert rows[field][_D2]["depletion_mm"] == pytest.approx(
                day["depletion_mm"] + rows[field][_D2]["etc_mm"], abs=0.011
            )


async def test_each_day_with_its_own_reading_starts_from_it(monkeypatch):
    """Three days, a reading on each: a late booking on N-1 moves none of the later starts."""
    async with _Season(monkeypatch) as w:
        field = await w.start()
        await w.read(field, _clock(_D0, 20))
        await w.read(field, _clock(_D1, 20), value=30.0)  # 25 % corrected: 30.0 mm
        for day in (_D0, _D1, _D2):
            await w.run(day)
        before = (await w.rows())[field]
        assert (_start(before[_D1]), _start(before[_D2])) == (57.0, 30.0)
        await w.irrigate(field, _clock(_D0, 21), _clock(_D2, 13))  # after the reading of N-1
        await w.run(_D2, 14)
        after = (await w.rows())[field]
        assert _start(after[_D1]) is None and _start(after[_D2]) == 30.0
        assert after[_D2]["depletion_mm"] == before[_D2]["depletion_mm"]
        assert "irrigation_after_reading:as_applied:" in _stated(after[_D1])[0]


async def test_the_reading_itself_is_asked_about_again_not_another_of_its_day(monkeypatch):
    """Corrected by a sound reading of the same day: the old start still goes, and says why.

    A reading no longer stored is no evidence against the start that was taken from it.
    """
    async with _Season(monkeypatch) as w:
        corrected, deleted = [await w.start() for _ in range(2)]
        first = {field: await w.read(field, _clock(_D0, 20)) for field in (corrected, deleted)}
        await w.run(_D0)
        await w.run(_D1)
        replacement = await w.read(corrected, _clock(_D0, 21), value=30.0)
        await w.admin.execute(
            "INSERT INTO soil_observation_supersessions (tenant_id, superseded_observation_id,"
            " replacement_observation_id, reason) VALUES ($1::uuid, $2, $3, 'correction')",
            w.tenant,
            first[corrected],
            replacement,
        )
        await w.admin.execute(
            "DELETE FROM soil_observations WHERE observation_id = $1", first[deleted]
        )
        await w.run(_D2)
        rows = await w.rows()
        assert _stated(rows[corrected][_D1]) == [
            "calibrated_sensor_anchor_withdrawn:57.0:no_sensor_reading:reading_superseded"
        ]
        assert _start(rows[deleted][_D1]) == 57.0 and not _stated(rows[deleted][_D1])


@pytest.mark.parametrize(
    "minutes,other_probe",
    [(0, False), (1, True), (1, False)],
    ids=["the-same-instant", "another-probe-at-that-instant", "a-minute-later"],
)
async def test_a_superseded_reading_does_not_stay_because_another_has_its_instant(
    monkeypatch, minutes, other_probe
):
    """25 % (57.0 mm) corrected to 40 % (field capacity: 0 mm), before, during and after N.

    What is asked about again is the observation the day was anchored on, not its time.
    """
    async with _Season(monkeypatch) as w:
        before, during, late = [await w.start() for _ in range(3)]
        # The id is free text up to 80 characters: the note must carry any of them back.
        first = {
            field: await w.read(
                field, _clock(_D0, 20), observation_id=f"obs:{uuid.uuid4().hex[:8]}:;%3A/ حقل"
            )
            for field in (before, during, late)
        }

        async def correct(field):
            if other_probe:
                await w.read(field, _clock(_D0, 20), 24.0, source_id="probe-8")
            await w.correct(field, first[field], _clock(_D0, 20, minutes), 40.0)

        await w.run(_D0)
        await correct(before)
        await w.run(_D1, 6)
        anchored = (await w.rows())[late][_D1]
        assert _start(anchored) == 57.0
        await correct(during)
        await w.run(_D1, 18)
        await correct(late)
        await w.run(_D2)
        rows = await w.rows()
        etc = anchored["etc_mm"]
        # Known while N is still today: N starts from the replacement.
        for field in (before, during):
            assert _start(rows[field][_D1]) == 0.0 and not _stated(rows[field][_D1])
            assert rows[field][_D1]["depletion_mm"] == pytest.approx(etc, abs=0.011)
        # Known when N is past: the start goes, with its reason, and N follows the day before. A
        # past day is not anchored anew: the root zone it was computed with is not stored.
        day = rows[late][_D1]
        assert _stated(day) == [
            "calibrated_sensor_anchor_withdrawn:57.0:no_sensor_reading:reading_superseded"
        ]
        assert _start(day) is None
        assert day["depletion_mm"] == pytest.approx(
            rows[late][_D0]["depletion_mm"] + etc, abs=0.011
        )
        assert "irrigation_unknown_inherited" not in _notes(day)  # no water is missing


async def test_a_start_withdrawn_for_water_its_balance_lacks_reads_as_an_upper_bound(monkeypatch):
    """What reached N-1 after N was anchored. The next pass puts water of a known depth in the
    balance of N-1, so N lacks none of it; without a depth nobody can, and N is an upper bound."""
    from api.water_ledger_auto import applied_water_status

    async with _Season(monkeypatch) as w:

        async def edit(field, what):
            await w.admin.execute(
                f"UPDATE water_ledger SET {what} WHERE field_id = $1 AND ledger_date = $2",
                field,
                _D0,
            )

        async def farm(field):
            name = f"op-{uuid.uuid4().hex[:10]}"
            await w.admin.execute(
                "INSERT INTO farm_operation_ledger (operation_id, tenant_id, field_id,"
                " operation_type, operation_date, status)"
                " VALUES ($1, $2::uuid, $3, 'irrigation', $4, 'completed')",
                name,
                w.tenant,
                field,
                _D0,
            )

        live = w.live
        events = {
            "edited irrigation": lambda f: edit(
                f, "irrigation_mm = 12, irrigation_reported_by = 'farmer-1'"
            ),
            "edited rain": lambda f: edit(f, "rain_mm = 20, rain_source = NULL"),
            "late valve run": lambda f: live[f].valve(_clock(_D0, 21), _clock(_D0, 22), mm=12),
            "no volume": lambda f: live[f].valve(_clock(_D0, 21), _clock(_D0, 22), mm=None),
            "farm irrigation": farm,
            # Booked on N-1 with its balance rebuilt: N lacks none of it.
            "booked run": lambda f: w.irrigate(f, _clock(_D0, 21), _clock(_D1, 14)),
        }
        fields = {name: await w.start() for name in events}
        for field in fields.values():
            await w.read(field, _clock(_D0, 20))
            await live[field].valve(_clock(_D1, 6), _clock(_D1, 7), mm=3)  # N's own is recorded
        await w.run(_D0)
        await w.run(_D1)
        for name, field in fields.items():
            assert applied_water_status(_notes((await w.rows())[field][_D1])) == "recorded"
            await events[name](field)
        await w.run(_D2)
        rows = await w.rows()
        for name, field in fields.items():
            day = rows[field][_D1]
            assert _stated(day)[0].startswith("calibrated_sensor_anchor_withdrawn:57.0:"), name
            assert day["depletion_mm"] == pytest.approx(
                rows[field][_D0]["depletion_mm"] + day["etc_mm"] - 3, abs=0.011
            ), name
            assert applied_water_status(_notes(day)) == (
                "inherited_unknown" if name in ("no volume", "farm irrigation") else "recorded"
            ), (name, day["decision"])
        dry = rows[fields["no volume"]][_D0]["depletion_mm"]
        for name, water in {
            "edited irrigation": 12,
            "edited rain": 20 * (125 - 0.2 * 20) / 125,  # the effective part of 20 mm
            "late valve run": 12,
        }.items():
            assert rows[fields[name]][_D0]["depletion_mm"] == pytest.approx(
                max(dry - water, 0.0), abs=0.011
            ), name


async def test_forecast_rain_withholds_the_anchor_until_the_archive_says_dry(monkeypatch):
    async with _Season(monkeypatch) as w:
        field = await w.start()
        await w.read(field, _clock(_D0, 20))
        w.forecast_mm[(w.latitude[field], _D0)] = 8.0
        await w.run(_D0)
        await w.run(_D1, 6)
        row = (await w.rows())[field][_D1]
        assert _start(row) is None
        assert _stated(row) == ["calibrated_sensor_not_used:rain_time_unknown"]
        w.archive_mm[(w.latitude[field], _D0)] = 0.0
        await w.run(_D1, 18)
        assert _start((await w.rows())[field][_D1]) == 57.0


async def test_a_farm_record_after_the_anchor_withdraws_it_at_the_next_pass(monkeypatch):
    """B3: hours and no volume, through the real POST; it projects nothing onto the ledger."""
    from types import SimpleNamespace

    from api import platform_runtime
    from api.routers import farm_operations_ledger as farm

    async with _Season(monkeypatch) as w:
        early, late, measured, other = [await w.start() for _ in range(4)]
        for field in (early, late, measured, other):
            await w.read(field, _clock(_D0, 20))
        await w.run(_D0)
        monkeypatch.setattr(platform_runtime, "_DB_POOL", w.pool)
        monkeypatch.setattr(farm, "_require_enabled", lambda: None)
        route = next(
            r
            for r in farm.router.routes
            if r.path.endswith("/farm-ledger/operations") and "POST" in r.methods
        )
        body = next(t for t in route.endpoint.__annotations__.values() if "Operation" in str(t))
        body = getattr(farm, body) if isinstance(body, str) else body

        async def post(field, volume=None):
            out = await route.endpoint(
                req=body(
                    field_id=field,
                    operation_type="irrigation",
                    operation_date=_D0,
                    status="completed",
                    water={"hours_operated": 6, "water_volume_m3": volume},
                ),
                idem=None,
                user=SimpleNamespace(
                    user_id="farmer-1", tenant_id=w.tenant, role="manager", name_ar="m"
                ),
            )
            return out["water_ledger"]

        try:
            assert (await post(early))["reason"] == "unmeasured_water_record"
            await w.run(_D1)
            rows = await w.rows()
            assert _start(rows[early][_D1]) is None and _start(rows[late][_D1]) == 57.0
            assert _stated(rows[early][_D1])[0].startswith(
                "calibrated_sensor_not_used:irrigation_time_unknown:farm_operation:"
            )
            # With a volume it is projected, and that booking ends the next day's anchor at once.
            assert (await post(measured, volume=500))["status"] == "projected"
            row = (await w.rows())[measured]
            assert _stated(row[_D1]) == [
                "calibrated_sensor_anchor_withdrawn:57.0:irrigation_time_unknown:farm_ledger"
            ]
            assert row[_D1]["depletion_mm"] == pytest.approx(
                row[_D0]["depletion_mm"] + row[_D1]["etc_mm"]
            )
            await post(late)
            await w.run(_D2)
            rows = await w.rows()
            assert _stated(rows[late][_D1])[0].startswith(
                "calibrated_sensor_anchor_withdrawn:57.0:irrigation_time_unknown:farm_operation:"
            )
            assert rows[late][_D1]["depletion_mm"] == rows[early][_D1]["depletion_mm"]
            assert _start(rows[other][_D1]) == 57.0
        finally:
            await w.admin.execute("SET session_replication_role = replica")
            for table in ("farm_water_records", "farm_operation_ledger"):
                await w.admin.execute(f"DELETE FROM {table} WHERE tenant_id = $1::uuid", w.tenant)
            await w.admin.execute("SET session_replication_role = DEFAULT")


@pytest.mark.parametrize("calibrated", [True, False])
@pytest.mark.parametrize(
    "table",
    [
        "soil_regional_calibrations",
        "soil_observations",
        "farm_water_records",
        "irrigation_manual_executions",
    ],
)
async def test_a_missing_table_costs_the_anchor_not_the_days_row(monkeypatch, table, calibrated):
    """The worker's own role loses the table; every other statement of the pass must go on."""
    async with _Season(monkeypatch) as w:
        field = await w.start(calibrated=calibrated)
        await w.read(field, _clock(_D0, 20))
        await w.run(_D0)
        await w.admin.execute(f'REVOKE ALL ON {table} FROM "{w.role}"')
        await w.run(_D1)
        row = (await w.rows())[field][_D1]
        assert _start(row) is None
        assert row["depletion_mm"] == pytest.approx(
            (await w.rows())[field][_D0]["depletion_mm"] + row["etc_mm"], abs=0.011
        )
        read = calibrated or table == "soil_regional_calibrations"
        assert _stated(row) == (
            ["calibrated_sensor_not_used:sensor_read_failed:InsufficientPrivilegeError"]
            if read
            else []
        )
        await w.admin.execute(f'GRANT ALL ON {table} TO "{w.role}"')
        await w.run(_D1, 18)
        measured = (await w.rows())[field][_D1]
        assert _start(measured) == (57.0 if calibrated else None)
        # A failed read later is no evidence against the stored measurement: not on that day ...
        await w.admin.execute(f'REVOKE ALL ON {table} FROM "{w.role}"')
        for hour in (20, 21):
            await w.run(_D1, hour)
            row = (await w.rows())[field][_D1]
            assert row["depletion_mm"] == measured["depletion_mm"]
            if calibrated:
                failed = "calibrated_sensor_not_checked:sensor_read_failed:"
                assert _notes(row)[:4] == [
                    *_notes(measured)[:3],
                    f"{failed}InsufficientPrivilegeError",
                ]
                assert set(_notes(row)) - {_notes(row)[3]} == set(_notes(measured))
        # ... and not on the next one.
        await w.run(_D2)
        rows = (await w.rows())[field]
        assert _start(rows[_D1]) == (57.0 if calibrated else None)
        # ... and it does not cost the field its row of the day either.
        assert rows[_D2]["depletion_mm"] == pytest.approx(
            rows[_D1]["depletion_mm"] + rows[_D2]["etc_mm"], abs=0.011
        )


async def test_an_open_run_is_stated_every_day_until_its_close_arrives(monkeypatch):
    """The stated limit: a confirmed open with no confirmed close has no time bound."""
    async with _Season(monkeypatch) as w:
        field = await w.start()
        live = w.live[field]
        run = await live.plan(_clock(_D0 - dt.timedelta(days=1), 6))
        await live.receipt(run, "running", _clock(_D0 - dt.timedelta(days=1), 6))
        for day in (_D0, _D1, _D2):
            await w.read(field, _clock(day - dt.timedelta(days=1), 20))
        for day in (_D0, _D1, _D2):
            await w.run(day)
        said = f"calibrated_sensor_not_used:irrigation_end_unknown:as_applied_run:{run['id']}"
        rows = (await w.rows())[field]
        assert [_stated(rows[d]) for d in (_D0, _D1, _D2)] == [[said]] * 3
        await live.receipt(run, "completed", _clock(_D0 - dt.timedelta(days=1), 7))
        await w.run(_D2, 18)
        assert _start((await w.rows())[field][_D2]) == 57.0


# ── what an independent review of the worker found after the first version ──
_UPPER = "irrigation_unknown_inherited"
_WITHDRAWN = "calibrated_sensor_anchor_withdrawn:"


@pytest.mark.parametrize(
    "table",
    [
        "soil_regional_calibrations",
        "soil_observations",
        "farm_water_records",
        "irrigation_manual_executions",
    ],
)
async def test_a_failed_read_keeps_no_start_that_the_day_before_now_refuses(monkeypatch, table):
    """The pass stores the archive's rain for N-1, or finds late water there, and then cannot
    read the probe. N does not keep a start that what it can read already rules out."""
    async with _Season(monkeypatch) as w:
        rain, late, early, corrected, dry = [await w.start() for _ in range(5)]
        fields = (rain, late, early, corrected, dry)
        read = {field: await w.read(field, _clock(_D0, 20)) for field in fields}
        for field in fields:
            await w.live[field].valve(_clock(_D1, 1), _clock(_D1, 2), mm=3)
        await w.run(_D0)
        await w.run(_D1, 6)
        first = await w.rows()
        assert {_start(first[f][_D1]) for f in fields} == {57.0}
        assert {first[f][_D1]["confidence"] for f in fields} == {0.7}
        w.archive_mm[(w.latitude[rain], _D0)] = 20.0
        await w.irrigate(late, _clock(_D0, 19, 40), _clock(_D1, 7))  # stopped as the probe read
        await w.irrigate(early, _clock(_D0, 6), _clock(_D1, 7))
        await w.correct(corrected, read[corrected], _clock(_D0, 21), 40.0)

        await w.admin.execute(f'REVOKE ALL ON {table} FROM "{w.role}"')
        await w.run(_D1, 18)
        rows = await w.rows()
        failed = "calibrated_sensor_not_used:sensor_read_failed:InsufficientPrivilegeError"
        # The runs say when the water of N-1 stopped, and the probe's own row that it was
        # corrected: each is known only while its table can be read.
        gone = {rain: "rain_time_unknown", late: "", corrected: ""}
        if table == "irrigation_manual_executions":
            del gone[late]
        if table == "soil_observations":
            del gone[corrected]
        for field, why in gone.items():
            day = rows[field][_D1]
            assert _start(day) is None, day["decision"]
            if table == "soil_observations" and field == rain:  # refused before the probe is read
                assert _stated(day) == ["calibrated_sensor_not_used:rain_time_unknown"]
            else:
                assert _stated(day)[0].startswith(f"{_WITHDRAWN}57.0:{why}")
                assert _stated(day)[1:] == [failed]
            assert day["depletion_mm"] == pytest.approx(
                rows[field][_D0]["depletion_mm"] + day["etc_mm"] - 3, abs=0.011
            )
        assert rows[rain][_D0]["depletion_mm"] == 0.0
        for field in {late, early, corrected, dry} - set(gone):
            day = rows[field][_D1]
            assert _start(day) == 57.0 and not _stated(day)
            # Kept, unchecked: less certain than a day whose evidence was read.
            assert day["confidence"] == 0.4 and "calibrated_sensor_not_checked:" in day["decision"]
            assert day["depletion_mm"] == first[field][_D1]["depletion_mm"]
        await w.run(_D1, 20)
        again = await w.rows()
        for field in fields:
            for key in ("depletion_mm", "confidence", "decision"):
                assert again[field][_D1][key] == rows[field][_D1][key]


async def test_a_day_not_checked_is_checked_by_the_next_good_pass(monkeypatch):
    async with _Season(monkeypatch) as w:
        field, wet = [await w.start() for _ in range(2)]
        for f in (field, wet):
            await w.read(f, _clock(_D0, 20))
            await w.live[f].valve(_clock(_D1, 1), _clock(_D1, 2), mm=3)
        await w.run(_D0)
        await w.run(_D1, 6)
        before = (await w.rows())[field][_D1]
        await w.admin.execute(f'REVOKE ALL ON soil_observations FROM "{w.role}"')
        await w.run(_D1, 18)
        await w.run(_D2, 6)  # still unreadable: still not checked
        for f in (field, wet):
            day = (await w.rows())[f][_D1]
            assert _start(day) == 57.0 and day["confidence"] == 0.4
            assert "calibrated_sensor_not_checked:sensor_read_failed:" in day["decision"]
        await w.irrigate(wet, _clock(_D0, 21), _clock(_D2, 7))
        await w.admin.execute(f'GRANT ALL ON soil_observations TO "{w.role}"')
        for hour in (12, 13):
            await w.run(_D2, hour)
            rows = await w.rows()
            day = rows[field][_D1]
            assert (day["decision"], day["confidence"]) == (before["decision"], 0.7)
            assert day["depletion_mm"] == before["depletion_mm"]
            # The start did not hold: nothing is left to check.
            assert _stated(rows[wet][_D1]) and "not_checked" not in rows[wet][_D1]["decision"]


@pytest.mark.parametrize(
    "table",
    [
        "irrigation_runs",
        "as_applied_irrigation_runs",
        "as_applied_irrigation_receipts",
        "as_applied_irrigation_observations",
        "canonical_as_applied_irrigation_truths",
        "irrigation_water_ledger_reconciliations",
        "irrigation_manual_executions",
        "irrigation_manual_ledger_reconciliations",
        "farm_operation_ledger",
        "farm_water_records",
        "soil_observations",
        "soil_observation_supersessions",
        "soil_regional_calibrations",
    ],
)
async def test_an_unreadable_table_across_midnight_costs_no_start_and_hides_no_reason(
    monkeypatch, table
):
    """N is not measured again once it is over. "Could not read" is not "there is none": a start
    whose booked water the lost table explains is still there when the reads work again. What the
    other tables say withdraws a start meanwhile, and what the lost one says does so after it."""
    async with _Season(monkeypatch) as w:
        measured, valve, dry, late, soaked, corrected = [await w.start() for _ in range(6)]
        fields = (measured, valve, dry, late, soaked, corrected)
        read = {field: await w.read(field, _clock(_D0, 20)) for field in fields}
        for field in fields:
            await w.live[field].valve(_clock(_D1, 1), _clock(_D1, 2), mm=3)
        await w.irrigate(measured, _clock(_D0, 6), _clock(_D0, 7))
        await w.live[valve].valve(_clock(_D0, 6), _clock(_D0, 7), mm=5)
        await w.run(_D0)
        for hour in (5, 12, 22):
            await w.run(_D1, hour)
        before = await w.rows()
        assert {(_start(before[f][_D1]), before[f][_D1]["confidence"]) for f in fields} == {
            (57.0, 0.7)
        }
        assert [before[f][_D0]["irrigation_mm"] for f in (measured, valve)] == [
            pytest.approx(_RUN_MM),
            5.0,
        ]

        await w.admin.execute(f'REVOKE ALL ON {table} FROM "{w.role}"')
        if table == "irrigation_runs":  # the worker's own booking of the day needs the others
            await w.admin.execute(
                "GRANT SELECT (tenant_id, field_id, started_at, volume_mm, status)"
                f' ON {table} TO "{w.role}"'
            )
        await w.irrigate(late, _clock(_D0, 21), _clock(_D1, 22, 30))
        await w.correct(corrected, read[corrected], _clock(_D0, 21), 40.0)
        await w.run(_D1, 23)
        await w.live[soaked].valve(_clock(_D0, 21), _clock(_D0, 22), mm=30)
        kept = await w.rows()
        await w.run(_D2, 4)  # the outage lasts over midnight
        outage = await w.rows()
        for rows in (kept, outage):
            for field in (measured, valve, dry):
                day = rows[field][_D1]
                assert _start(day) == 57.0 and not _stated(day), day["decision"]
                assert day["depletion_mm"] == before[field][_D1]["depletion_mm"]
                assert day["confidence"] == 0.4
                assert "calibrated_sensor_not_checked:" in day["decision"]
        # The valve's 30 mm are in no figure of N-1: known at once, unless it is that table.
        assert (_start(outage[soaked][_D1]) is None) is (table != "irrigation_runs")

        await w.admin.execute(f'GRANT ALL ON {table} TO "{w.role}"')
        for hour in (5, 6, 12, 22):
            await w.run(_D2, hour)
            rows = await w.rows()
            for field in (measured, valve, dry):
                for key in ("depletion_mm", "confidence", "decision"):
                    assert rows[field][_D1][key] == before[field][_D1][key]
                assert rows[field][_D2]["depletion_mm"] == pytest.approx(
                    57.0 + rows[field][_D1]["etc_mm"] - 3 + rows[field][_D2]["etc_mm"], abs=0.011
                )
            for field in (late, soaked, corrected):
                day = rows[field][_D1]
                assert _start(day) is None and _stated(day)[0].startswith(f"{_WITHDRAWN}57.0:")
                assert day["depletion_mm"] == pytest.approx(
                    rows[field][_D0]["depletion_mm"] + day["etc_mm"] - 3, abs=0.011
                )
                assert "not_checked" not in day["decision"]
            # The 30 mm are in the balance of N-1 since its table could be read, so N, which now
            # starts from it, lacks no water.
            assert rows[soaked][_D0]["irrigation_mm"] == 30.0
            assert rows[soaked][_D0]["depletion_mm"] == 0.0
            assert (rows[soaked][_D1]["confidence"], _UPPER in _notes(rows[soaked][_D1])) == (
                0.7,
                False,
            )
        if table != "irrigation_runs":
            for key in ("depletion_mm", "confidence", "decision"):
                assert outage[soaked][_D1][key] == rows[soaked][_D1][key]


async def test_a_run_across_midnight_that_no_row_has_makes_the_next_start_an_upper_bound(
    monkeypatch,
):
    """23:00 of N-2 to 21:00 of N-1, stored after N was anchored.

    The worker books a run on the day it started, and only while that day is today: this one is
    in the row of neither day. One whose start day reports the water is not missing.
    """
    before = _D0 - dt.timedelta(days=1)
    async with _Season(monkeypatch) as w:
        lost, booked, part, untold = [await w.start() for _ in range(4)]
        for field in (lost, booked, part, untold):
            await w.read(field, _clock(_D0, 20))
            await w.live[field].valve(_clock(_D1, 6), _clock(_D1, 7), mm=3)
        await w.run(_D0)
        await w.run(_D1)
        for field in (lost, booked, part, untold):
            mm = None if field == untold else 30  # no volume: no figure can hold it
            await w.live[field].valve(_clock(before, 23), _clock(_D0, 21), mm=mm)
        for field in (part, untold):
            await w.live[field].valve(_clock(before, 5), _clock(before, 6), mm=30)
        for field in (booked, part, untold):
            await w.admin.execute(
                "UPDATE water_ledger SET irrigation_mm = 30 WHERE field_id = $1"
                " AND ledger_date = $2",
                field,
                before,
            )
        await w.run(_D2)
        rows = await w.rows()
        for field, missing in ((lost, True), (booked, False), (part, True), (untold, True)):
            assert rows[field][_D0]["irrigation_mm"] == 0.0  # it is in no figure of N-1
            day = rows[field][_D1]
            assert _stated(day)[0].startswith(
                f"{_WITHDRAWN}57.0:no_sensor_reading:reading_not_after_irrigation_stop:valve_run:"
            )
            assert (_UPPER in _notes(day)) is missing
            assert day["confidence"] == (0.4 if missing else 0.7)


async def test_two_late_events_say_the_same_of_the_day_in_either_order(monkeypatch):
    """Water no row has, and what withdraws the start by itself: together or a pass apart."""
    async with _Season(monkeypatch) as w:
        reading = {}

        async def lost(field, now):  # recorded without a volume, before the reading
            await w.live[field].valve(_clock(_D0, 9), _clock(_D0, 10), mm=None)

        async def booked(field, now):
            await w.irrigate(field, _clock(_D0, 21), now)

        async def corrected(field, now):
            await w.correct(field, reading[field], _clock(_D0, 21), 30.0)

        plan = {}
        for other in (booked, corrected):
            for passes in ((lost, other), (other, lost), ((lost, other),), ((other, lost),)):
                plan[await w.start()] = (other, passes)
        alone = {await w.start(): other for other in (booked, corrected)}
        for field in (*plan, *alone):
            reading[field] = await w.read(field, _clock(_D0, 20))
            await w.live[field].valve(_clock(_D1, 6), _clock(_D1, 7), mm=3)
        await w.run(_D0)
        await w.run(_D1)
        for turn, hour in enumerate((6, 9)):
            now = _clock(_D2, hour - 1)
            for field, (_other, passes) in plan.items():
                step = passes[turn] if turn < len(passes) else ()
                for event in step if isinstance(step, tuple) else (step,):
                    await event(field, now)
            if turn == 0:
                for field, event in alone.items():
                    await event(field, now)
            await w.run(_D2, hour)
        rows = await w.rows()
        for other in (booked, corrected):
            same = [rows[field][_D1] for field, (which, _) in plan.items() if which is other]
            assert {(d["depletion_mm"], d["confidence"]) for d in same} == {
                (same[0]["depletion_mm"], 0.4)
            }
            assert all(_notes(d).count(_UPPER) == 1 and _start(d) is None for d in same)
        for field in alone:  # nothing is missing from its balance
            assert _UPPER not in _notes(rows[field][_D1]) and rows[field][_D1]["confidence"] == 0.7
        await w.run(_D2, 12)
        for field, days in (await w.rows()).items():
            for key in ("depletion_mm", "confidence", "decision", "updated_at"):  # not rewritten
                assert days[_D1][key] == rows[field][_D1][key]


@pytest.mark.parametrize("first,replacement", [(40.0, 25.0), (25.0, 40.0)])
async def test_a_first_row_whose_reading_was_wrong_does_not_say_which_way(
    monkeypatch, first, replacement
):
    """0.0 mm corrected to 57.0 is no upper bound; 57.0 corrected to 0.0 is the other case."""
    async with _Season(monkeypatch) as w:
        wrong, wet = [await w.start() for _ in range(2)]
        reading = {}
        for field in (wrong, wet):
            await w.admin.execute("DELETE FROM water_ledger WHERE field_id = $1", field)
            reading[field] = await w.read(field, _clock(_D0, 20), first)
            await w.live[field].valve(_clock(_D1, 6), _clock(_D1, 7), mm=3)
        await w.run(_D1)
        start = {40.0: 0.0, 25.0: 57.0}[first]
        before = (await w.rows())[wrong][_D1]
        assert _start(before) == start
        await w.correct(wrong, reading[wrong], _clock(_D0, 21), replacement)
        await w.live[wet].valve(_clock(_D0, 21), _clock(_D0, 22), mm=None)
        for hour in (6, 12):
            await w.run(_D2, hour)
            rows = await w.rows()
            for field, note, other in (
                (wrong, "depletion_direction_unknown", _UPPER),
                (wet, _UPPER, "depletion_direction_unknown"),  # water only lowers it
            ):
                day = rows[field][_D1]
                assert day["depletion_mm"] == before["depletion_mm"] and day["confidence"] == 0.4
                assert note in _notes(day) and other not in _notes(day)
                assert _stated(day)[0].startswith(f"{_WITHDRAWN}{start}:no_sensor_reading:")


async def test_a_calibration_deleted_during_the_day_says_why_the_start_went(monkeypatch):
    async with _Season(monkeypatch) as w:
        field, never = await w.start(), await w.start(calibrated=False)
        await w.read(field, _clock(_D0, 20), 40.0)
        await w.run(_D0)
        await w.run(_D1, 6)
        assert _start((await w.rows())[field][_D1]) == 0.0
        await w.admin.execute("DELETE FROM soil_regional_calibrations WHERE field_id = $1", field)
        for hour in (12, 18):
            await w.run(_D1, hour)
            rows = await w.rows()
            day = rows[field][_D1]
            assert _stated(day) == [f"{_WITHDRAWN}0.0:no_calibration"] and _start(day) is None
            assert day["depletion_mm"] == pytest.approx(
                rows[field][_D0]["depletion_mm"] + day["etc_mm"], abs=0.011
            )
            assert not _stated(rows[never][_D1])


async def test_a_past_start_goes_with_the_approval_of_its_calibration(monkeypatch):
    """The day is over and is not measured again: its start stands on the stored evidence."""
    async with _Season(monkeypatch) as w:
        kept, deleted, revoked = [await w.start() for _ in range(3)]
        for field in (kept, deleted, revoked):
            await w.read(field, _clock(_D0, 20))
        await w.run(_D0)
        await w.run(_D1)
        before = await w.rows()
        table = "soil_regional_calibrations"
        await w.admin.execute(f"DELETE FROM {table} WHERE field_id = $1", deleted)
        await w.admin.execute(
            f"UPDATE {table} SET status = 'rejected' WHERE field_id = $1", revoked
        )
        for hour in (6, 12):
            await w.run(_D2, hour)
            rows = await w.rows()
            assert _start(rows[kept][_D1]) == 57.0
            for field, why in ((deleted, "no_calibration"), (revoked, "calibration_not_approved")):
                day = rows[field][_D1]
                assert _stated(day) == [f"{_WITHDRAWN}57.0:{why}"] and _start(day) is None
                assert day["depletion_mm"] == pytest.approx(
                    rows[field][_D0]["depletion_mm"] + day["etc_mm"], abs=0.011
                )
                assert day["depletion_mm"] != before[field][_D1]["depletion_mm"]
                assert rows[field][_D2]["depletion_mm"] == pytest.approx(
                    day["depletion_mm"] + rows[field][_D2]["etc_mm"], abs=0.011
                )


async def test_a_start_stands_on_its_own_calibration_not_on_another_that_covers_the_reading(
    monkeypatch,
):
    """v2 (81.0 mm) made the start; v1 covers the same reading and gives 57.0 mm."""
    async with _Season(monkeypatch) as w:
        fields = kept, revoked, deleted, unread = [await w.start() for _ in range(4)]
        table = "soil_regional_calibrations"
        for field in fields:
            await w.admin.execute(
                f"INSERT INTO {table} (calibration_id, tenant_id, field_id, governorate,"
                " product_type, status, payload) SELECT 'v2@' || calibration_id, tenant_id,"
                " field_id, governorate, product_type, status, payload ||"
                """ '{"intercept": -6.0, "valid_from": "2026-02-01T00:00:00+03:00"}'"""
                f" FROM {table} WHERE field_id = $1",
                field,
            )
        readings = {field: await w.read(field, _clock(_D0, 20)) for field in fields}
        await w.run(_D0)
        await w.run(_D1)
        assert {_start((await w.rows())[f][_D1]) for f in fields} == {81.0}
        reject = f"UPDATE {table} SET status = 'rejected' WHERE field_id = $1 AND calibration_id"
        await w.admin.execute(f"{reject} NOT LIKE 'v2@%'", kept)  # not the one it stands on
        await w.admin.execute(f"{reject} LIKE 'v2@%'", revoked)
        await w.admin.execute(
            f"DELETE FROM {table} WHERE field_id = $1 AND calibration_id LIKE 'v2@%'", deleted
        )
        # The reading is gone as well: the calibration still answers for itself.
        await w.admin.execute(f"{reject} LIKE 'v2@%'", unread)
        await w.admin.execute(
            "DELETE FROM soil_observations WHERE observation_id = $1", readings[unread]
        )
        await w.run(_D2)
        rows = await w.rows()
        assert _start(rows[kept][_D1]) == 81.0 and not _stated(rows[kept][_D1])
        for field, why in (
            (revoked, "calibration_not_approved"),
            (deleted, "no_calibration"),
            (unread, "calibration_not_approved"),
        ):
            day = rows[field][_D1]
            assert _stated(day) == [f"{_WITHDRAWN}81.0:{why}"] and _start(day) is None
            assert day["depletion_mm"] == pytest.approx(
                rows[field][_D0]["depletion_mm"] + day["etc_mm"], abs=0.011
            )


async def test_another_tenants_correction_does_not_withdraw_the_start(monkeypatch):
    """The link's foreign keys are on the observation alone; the reading keeps to its tenant."""
    async with _Season(monkeypatch) as w:
        field = await w.start()
        reading = await w.read(field, _clock(_D0, 20))
        await w.run(_D0)
        stranger = str(uuid.uuid4())
        await w.admin.execute(
            "INSERT INTO soil_observation_supersessions (tenant_id, superseded_observation_id,"
            " replacement_observation_id, reason) VALUES ($1::uuid, $2, $3, 'correction')",
            stranger,
            reading,
            await w.read(field, _clock(_D0, 5), 40.0),
        )
        try:
            await w.run(_D1)
            await w.run(_D2)
            assert _start((await w.rows())[field][_D1]) == 57.0
        finally:
            await w.admin.execute(
                "DELETE FROM soil_observation_supersessions WHERE tenant_id = $1::uuid", stranger
            )
