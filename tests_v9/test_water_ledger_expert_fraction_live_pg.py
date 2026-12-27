"""An expert's activated RAW fraction sets the threshold of the days computed after it.

Through the real worker (``run_water_ledger_once``), the real activation writer and the real
recommendation effect, on a migrated PostgreSQL. The harness is the one of
``test_water_ledger_et0_provenance_live_pg.py``: weather and ET0 owners stubbed, bridge off.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import json
import os

import pytest

# Switch read before any import (test_certification_switch_precedes_importorskip).
_CERTIFICATION_REQUIRED = os.getenv("SOIL_CALIBRATION_CERTIFICATION_REQUIRED") == "1"
try:
    import asyncpg  # noqa: F401 - imported for the switch's sake; the harness uses it
except ImportError:
    if _CERTIFICATION_REQUIRED:
        raise
    pytest.importorskip("asyncpg")

from tests_v9.test_water_ledger_et0_provenance_live_pg import _WHY, _today, _World  # noqa: E402

if _WHY and _CERTIFICATION_REQUIRED:
    raise RuntimeError(
        f"SOIL_CALIBRATION_CERTIFICATION_REQUIRED=1 but the live database is unusable: {_WHY}"
    )

pytestmark = [
    pytest.mark.integration,
    pytest.mark.slow,
    pytest.mark.skipif(bool(_WHY), reason=f"declared skip (not a pass): {_WHY}"),
]


async def _field(w, *, irrigation="drip"):
    field = await w.field(elevation=2300.0)
    await w.admin.execute(
        "UPDATE fields SET gov = 'إب', irrigation_type = $2 WHERE field_id = $1",
        field,
        irrigation,
    )
    await w.ledger(
        field,
        _today() - dt.timedelta(days=1),
        et0_mm=5.0,
        kc=1.0,
        etc_mm=5.0,
        rain_mm=0.0,
        irrigation_mm=0.0,
        depletion_mm=30.0,
        deficit_mm=0.0,
        confidence=0.4,
        decision="auto:irrigation_unobserved",
        created_by="water-balance-auto",
        rain_source="observed",
        taw_mm=96.0,
        raw_mm=52.8,
    )
    return field


async def _change(w, field, action, fraction=0.3, *, days=30, now=None):
    """The expert's change through the production writer, in one tenant transaction."""
    from api.calibration_ingest import (
        IrrigationCalibrationRequest,
        irrigation_calibration_effect,
        irrigation_calibration_scope,
        record_irrigation_calibration,
    )
    from api.field_context import _field_season_context, active_season_row

    async with w.pool.acquire() as conn, conn.transaction():
        await conn.execute("SELECT set_config('app.current_tenant', $1, true)", w.tenant)
        _, _, crop, stage, _ = await _field_season_context(conn, field)
        season = await active_season_row(conn, field)
        scope = await irrigation_calibration_scope(conn, w.tenant, field, season, crop, stage)
        assert scope is not None, "the field has no calibration scope"
        if action == "activate":
            await conn.execute(
                "INSERT INTO calibration_override (tenant_id, region, override_values, source_ar,"
                " validated, created_by) VALUES ($1::uuid, $2, $3::jsonb, 'تجربة حقلية', true, 'x')"
                " ON CONFLICT (tenant_id, region) DO UPDATE SET"
                " override_values = EXCLUDED.override_values, updated_at = clock_timestamp()",
                w.tenant,
                scope["region"],
                json.dumps({"raw_fraction": fraction}),
            )
        await record_irrigation_calibration(
            conn,
            w.tenant,
            "expert-1",
            scope,
            IrrigationCalibrationRequest(
                action=action,
                raw_fraction=fraction if action == "activate" else None,
                evidence_ref="trial-7",
                evidence_sha256="a" * 64,
                valid_until=(now or dt.datetime.now(dt.UTC)) + dt.timedelta(days=days)
                if action == "activate"
                else None,
            ),
            now=now,
        )
        return await irrigation_calibration_effect(conn, field, season, crop)


def _live(monkeypatch, body):
    async def go():
        async with _World(monkeypatch, archive_rain=0.0) as w:
            try:
                return await body(w)
            finally:
                # calibration_audit is append-only; the tenant of this world is its own.
                await w.admin.execute(
                    "DELETE FROM calibration_override WHERE tenant_id = $1::uuid", w.tenant
                )

    return asyncio.run(go())


def _fraction(row):
    return round(float(row["raw_mm"]) / float(row["taw_mm"]), 3)


def test_the_threshold_follows_the_expert_from_the_next_pass_and_returns_after_revocation(
    monkeypatch,
):
    async def body(w):
        from api.irrigation_state_guard import ledger_expert_fraction
        from api.water_ledger_auto import expert_fraction_version

        today, yesterday = _today(), _today() - dt.timedelta(days=1)
        field, other = await _field(w), await _field(w)
        before = await w.row(field, yesterday)
        await w.workers.run_water_ledger_once(w.pool)
        table = await w.row(field, today)
        assert expert_fraction_version(table["decision"]) is None
        assert _fraction(table) > 0.4

        effect = await _change(w, field, "activate")
        assert effect == {"takes_effect": True, "reason": "next_ledger_run"}
        await w.workers.run_water_ledger_once(w.pool)
        expert = await w.row(field, today)
        assert _fraction(expert) == pytest.approx(0.3, abs=0.001)
        assert ledger_expert_fraction(expert) == pytest.approx(0.3, abs=0.001)
        version = await w.admin.fetchval(
            "SELECT audit_id::text FROM calibration_audit WHERE tenant_id = $1::uuid", w.tenant
        )
        assert expert_fraction_version(expert["decision"]) == version
        # Same water, an earlier threshold: only the deficit moves.
        assert expert["depletion_mm"] == table["depletion_mm"]
        assert expert["confidence"] == table["confidence"]
        # The rest of the day's notes are the day's own.
        named = f";depletion_fraction_expert:{version}"
        assert expert["decision"].replace(named, "") == table["decision"]
        assert float(expert["deficit_mm"]) == pytest.approx(
            max(float(expert["depletion_mm"]) - float(expert["raw_mm"]), 0.0), abs=0.01
        )
        # A stored day and the farm's other field are left as they were.
        assert dict(await w.row(field, yesterday)) == dict(before)
        assert _fraction(await w.row(other, today)) == _fraction(table)

        await _change(w, field, "revoke")
        await w.workers.run_water_ledger_once(w.pool)
        after = await w.row(field, today)
        assert _fraction(after) == _fraction(table)
        assert expert_fraction_version(after["decision"]) is None

    _live(monkeypatch, body)


def test_a_rainfed_field_keeps_the_table_threshold_and_the_expert_is_told(monkeypatch):
    async def body(w):
        from api.water_ledger_auto import expert_fraction_version

        field = await _field(w, irrigation="rainfed")
        effect = await _change(w, field, "activate")
        assert effect == {"takes_effect": False, "reason": "rainfed_field"}
        await w.workers.run_water_ledger_once(w.pool)
        assert expert_fraction_version((await w.row(field, _today()))["decision"]) is None

    _live(monkeypatch, body)


def test_a_withdrawn_override_leaves_the_table_threshold(monkeypatch):
    async def body(w):
        from api.water_ledger_auto import expert_fraction_version

        field = await _field(w)
        await _change(w, field, "activate")
        await w.admin.execute(
            "UPDATE calibration_override SET validated = false WHERE tenant_id = $1::uuid",
            w.tenant,
        )
        await w.workers.run_water_ledger_once(w.pool)
        assert expert_fraction_version((await w.row(field, _today()))["decision"]) is None
        await w.admin.execute(
            "UPDATE calibration_override SET validated = true WHERE tenant_id = $1::uuid", w.tenant
        )
        await w.workers.run_water_ledger_once(w.pool)
        assert expert_fraction_version((await w.row(field, _today()))["decision"]) is not None

    _live(monkeypatch, body)


def test_an_activation_steers_the_day_only_while_it_holds_and_for_its_own_crop(monkeypatch):
    async def body(w):
        from api.water_ledger_auto import expert_fraction_version

        async def named(field):
            await w.workers.run_water_ledger_once(w.pool)
            row = await w.row(field, _today())
            return expert_fraction_version(row["decision"]) is not None

        # Approved two hours ago for one hour.
        expired = await _field(w)
        past = dt.datetime.now(dt.UTC) - dt.timedelta(hours=2)
        await _change(w, expired, "activate", days=1 / 24, now=past)
        assert await named(expired) is False

        # The season is rainfed though the field is not.
        season = await _field(w)
        await _change(w, season, "activate")
        assert await named(season) is True
        await w.admin.execute(
            "UPDATE seasons SET irrigation_type = 'rainfed' WHERE field_id = $1", season
        )
        assert await named(season) is False

        # The day's Kc is another crop's: the fraction was not approved for it.
        other = await _field(w)
        await _change(w, other, "activate")
        assert await named(other) is True
        crop = await w.admin.fetchval("SELECT crop FROM fields WHERE field_id = $1", other)
        changed = "potato" if crop != "potato" else "wheat"
        await w.admin.execute("UPDATE fields SET crop = $2 WHERE field_id = $1", other, changed)
        assert await named(other) is False

    _live(monkeypatch, body)


def test_a_worker_that_cannot_read_the_activations_still_writes_the_day(monkeypatch):
    async def body(w):
        from api import calibration_ingest

        field = await _field(w)

        async def denied(conn, **_):
            await conn.execute("SELECT 1 FROM a_table_that_is_not_there")

        monkeypatch.setattr(calibration_ingest, "active_raw_activation", denied)
        await w.workers.run_water_ledger_once(w.pool)
        row = await w.row(field, _today())
        assert row["depletion_mm"] is not None and _fraction(row) > 0.4
        assert "depletion_fraction_expert_unread" in row["decision"]

    _live(monkeypatch, body)


def test_the_expert_is_told_when_there_is_no_balance_to_steer_yet(monkeypatch):
    async def body(w):
        field = await _field(w)
        await w.admin.execute("DELETE FROM water_ledger WHERE field_id = $1", field)
        effect = await _change(w, field, "activate")
        assert effect == {"takes_effect": None, "reason": "no_water_ledger"}
        await w.workers.run_water_ledger_once(w.pool)
        assert _fraction(await w.row(field, _today())) == pytest.approx(0.3, abs=0.001)

    _live(monkeypatch, body)


def test_the_expert_is_told_when_the_worker_will_not_apply_the_fraction(monkeypatch):
    async def body(w):
        from api.water_ledger_auto import expert_fraction_version

        async def named(field):
            await w.workers.run_water_ledger_once(w.pool)
            return expert_fraction_version((await w.row(field, _today()))["decision"]) is not None

        # The season grows another crop than the one stored with the field.
        rotated = await _field(w)
        await w.workers.run_water_ledger_once(w.pool)
        crop = await w.admin.fetchval("SELECT crop FROM fields WHERE field_id = $1", rotated)
        changed = "potato" if crop != "potato" else "wheat"
        await w.admin.execute("UPDATE fields SET crop = $2 WHERE field_id = $1", rotated, changed)
        effect = await _change(w, rotated, "activate")
        assert effect == {"takes_effect": False, "reason": "field_crop_differs"}
        assert await named(rotated) is False

        # The worker skips a field without an elevation.
        flat = await _field(w)
        await w.workers.run_water_ledger_once(w.pool)
        await w.admin.execute("UPDATE fields SET elevation_m = NULL WHERE field_id = $1", flat)
        effect = await _change(w, flat, "activate")
        assert effect == {"takes_effect": False, "reason": "field_elevation_missing"}
        assert await named(flat) is False

    _live(monkeypatch, body)
