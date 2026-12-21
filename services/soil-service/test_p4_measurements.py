"""Owner evidence is required at creation and at training replay."""

from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from p4_measurement_fixtures import verified_pair
from p4_measurements import load_measurements, measurement_exclusions

pytestmark = pytest.mark.unit


def pair(metric="ec", action="gypsum_rate"):
    e, v, o, rows = verified_pair("t", "f", metric=metric)
    return (
        SimpleNamespace(tenant_id="t", field_id="f", before={metric: 5}, after={metric: 4}, **v),
        SimpleNamespace(action_type=action, **e),
        SimpleNamespace(**o),
        rows,
    )


@pytest.mark.parametrize(
    "key,value",
    [
        ("field_id", "other"),
        ("tenant_id", "other"),
        ("observation_id", "other"),
        ("source_type", "model"),
        ("source_type", "sensor"),
        ("source_id", " "),
        ("source_id", None),
        ("quality_status", "rejected"),
        ("quality_flags", ["suspect"]),
        ("zone_id", "another"),
        ("depth_from_cm", 1),
        ("depth_to_cm", 2),
        ("value", 4.1),
        ("value", True),
        ("value", float("inf")),
        ("value", "4"),
        ("property", "bulk_ec"),
        ("unit", "uS/cm"),
        ("unit", None),
        ("observed_at", "2026-12-11T14:00:00"),
        ("received_at", "bad date"),
        ("provenance", {"method_code": "soil_water_1_5"}),
        ("procedure_id", "unrelated"),
    ],
)
def test_bad_row_cannot_corroborate_pair(key, value):
    v, e, o, rows = pair()
    assert measurement_exclusions(v, e, o, rows) == []
    rows[1][key] = value
    assert measurement_exclusions(v, e, o, rows)


@pytest.mark.parametrize(
    "case",
    [
        "missing",
        "extra",
        "duplicated",
        "before_only",
        "stale",
        "future",
        "early",
        "late",
        "no_start",
        "no_completion",
        "unknown_action",
        "wrong_action",
        "incomplete_values",
    ],
)
def test_fail_closed(case):
    v, e, o, rows = pair()
    if case == "missing":
        rows.pop()
    elif case == "extra":
        v.evidence_ids.append("unknown")
    elif case == "duplicated":
        rows[1] = rows[0]
    elif case == "before_only":
        v.after = {}
    elif case == "stale":
        rows[0]["observed_at"] -= timedelta(days=400)
    elif case == "future":
        rows[1]["observed_at"] = o.created_at + timedelta(days=1)
    elif case == "early":
        rows[1]["observed_at"] = e.started_at
    elif case == "late":
        rows[1]["received_at"] = o.created_at + timedelta(days=1)
    elif case == "no_start":
        e.started_at = None
    elif case == "no_completion":
        e.completed_at = None
    elif case == "unknown_action":
        e.action_type = "custom"
    elif case == "wrong_action":
        e.action_type = "fertilizer_rate"
    elif case == "incomplete_values":
        v.after["ph"] = 7
    assert measurement_exclusions(v, e, o, rows)


def test_laboratory_fertilizer_pair_and_zero():
    v, e, o, rows = pair("nitrogen", "fertilizer_rate")
    v.after["nitrogen"] = rows[1]["value"] = 0
    assert measurement_exclusions(v, e, o, rows[::-1]) == []
    rows[1]["provenance"]["method_code"] = "other"
    assert measurement_exclusions(v, e, o, rows)


@pytest.mark.parametrize("action", ["irrigation_guidance", "automatic_irrigation_execution"])
def test_irrigation_sensor_needs_calibration_and_short_ttl(action):
    v, e, o, rows = pair("soil_moisture", action)
    for row in rows:
        row.update(
            source_type="sensor",
            source_id="sensor-a",
            calibration_id="calibration-x",
            unit="vwc_pct",
            provenance={},
        )
    assert measurement_exclusions(v, e, o, rows) == []
    rows[0]["observed_at"] -= timedelta(hours=4)
    assert measurement_exclusions(v, e, o, rows)
    rows[0]["observed_at"] += timedelta(hours=4)
    rows[1]["calibration_id"] = None
    assert measurement_exclusions(v, e, o, rows)


@pytest.mark.asyncio
async def test_lookup_skips_empty_and_reads_only_named_active_observations():
    conn = AsyncMock()
    assert await load_measurements(conn, "t", "f", None) == []
    conn.fetch.assert_not_awaited()
    conn.fetch.return_value = [{"value_json": "0", "quality_flags": "[]", "provenance": "{}"}]
    rows = await load_measurements(conn, "t", "f", '{"evidence_ids":["a","b"]}')
    assert rows == [{"value": 0, "quality_flags": [], "provenance": {}}]
    sql, tenant, field, ids = conn.fetch.await_args.args
    assert (tenant, field, ids) == ("t", "f", ["a", "b"])
    assert "soil_observation_supersessions" in sql


def test_synthetic_observation_is_not_training_evidence():
    v, e, o, rows = pair()
    rows[0]["provenance"]["synthetic"] = True
    assert measurement_exclusions(v, e, o, rows)


def test_late_arrival_after_verification_cannot_be_used_retroactively():
    v, e, o, rows = pair()
    rows[1]["received_at"] = v.observed_at + timedelta(seconds=1)
    assert rows[1]["received_at"] < o.created_at
    assert measurement_exclusions(v, e, o, rows)


def test_postgres_numeric_depth():
    from decimal import Decimal

    v, e, o, rows = pair()
    for row in rows:
        row.update(depth_from_cm=Decimal("0.00"), depth_to_cm=Decimal("30.00"))
    assert not measurement_exclusions(v, e, o, rows)
