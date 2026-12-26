"""A device stands on the map where its survey says, or it is said why not."""

import asyncio
import json
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from api.routers import devices

T = "e018d2e7-bbbb-4444-8111-333333333333"
POINT = dict(lat=15.3, lon=44.2, height_m=2)
SURVEY = dict(tenant_id=T, device_id="d1", field_id="f1", verified=True, crs="EPSG:4326", **POINT)


@pytest.mark.parametrize(
    "change",
    [
        {"tenant_id": "other"},
        {"device_id": "other"},
        {"field_id": "other"},
        {"verified": 1},
        {"verified": False},
        {"crs": "EPSG:3857"},
        {"lat": 91},
        {"lon": -181},
        {"height_m": 0},
        {"height_m": -1},
        {"height_m": None},
        {"height_m": 10**400},
        {"lat": True},
        {"lon": "44"},
        {"lat": float("nan")},
        {"lon": float("inf")},
    ],
)
def test_invalid_installation(change):
    assert devices._surveyed_point(json.dumps({**SURVEY, **change}), T, "f1", "d1") is None


@pytest.mark.parametrize("raw", ["bad", "null", "[]", "{}", json.dumps(json.dumps(SURVEY))])
def test_no_implicit_installation(raw):
    assert devices._surveyed_point(raw, T, "f1", "d1") is None


def test_unassigned_device():
    assert devices._surveyed_point(json.dumps(SURVEY), T, None, "d1") is None


OUTER = [[44, 15], [45, 15], [45, 16], [44, 16], [44, 15]]
HOLE = [[44.1, 15.1], [44.3, 15.1], [44.3, 15.4], [44.1, 15.4], [44.1, 15.1]]
OTHER = [[46, 15], [47, 15], [47, 16], [46, 16], [46, 15]]
FIELD = {"type": "Polygon", "coordinates": [OUTER]}


@pytest.fixture
def device_rows(monkeypatch):
    user = SimpleNamespace(tenant_id=T)
    device = dict(
        device_id="d1",
        field_id="f1",
        type="actuator",
        name="Valve",
        online=False,
        last_seen_at=None,
        firmware_version=None,
        status="unknown",
    )
    row = dict(
        device,
        installation=json.dumps(dict(SURVEY, private_notes="sensitive")),
        field_geometry=json.dumps(FIELD),
    )
    conn = SimpleNamespace(rows=[row])

    async def fetch(sql, *args):
        if "FROM iot_devices" in sql:
            return conn.rows
        # What the fields table holds of the fields asked for.
        fields = {r["field_id"]: r["field_geometry"] for r in conn.rows}
        assert args[1] == T and "tenant_id = $2" in sql
        return [{"field_id": f, "geometry": fields[f]} for f in args[0]]

    conn.fetch = AsyncMock(side_effect=fetch)

    @asynccontextmanager
    async def tenant_connection(actor):
        assert actor is user
        yield conn

    monkeypatch.setattr(devices, "tenant_connection", tenant_connection)
    return conn, user, device, row


def test_scope_and_opt_in(device_rows):
    conn, user, device, row = device_rows
    assert asyncio.run(devices.list_devices(user)) == [device]
    assert conn.fetch.await_count == 1  # no boundary is read for a list that asks for no position
    result = asyncio.run(devices.list_devices(user, include_installation=True))
    assert result == [dict(device, installation=POINT, installation_refused=False)]
    sql, _, enabled = conn.fetch.await_args_list[-2].args
    assert devices.ON_VISIBLE_DEVICE in sql and enabled is True


@pytest.mark.parametrize("stored", [None, "null"])
def test_a_device_without_a_record_is_not_a_refused_one(device_rows, stored):
    conn, user, device, row = device_rows
    row["installation"] = stored
    assert asyncio.run(devices.list_devices(user, True)) == [
        dict(device, installation=None, installation_refused=False)
    ]
    assert conn.fetch.await_count == 1  # nor for a device that has none


def test_a_device_of_no_field_does_not_break_the_list_of_the_others(device_rows):
    conn, user, _, row = device_rows
    conn.rows = [dict(row, device_id="loose", field_id=None), row]
    loose, placed = asyncio.run(devices.list_devices(user, True))
    assert (loose["installation"], loose["installation_refused"]) == (None, True)
    assert placed["installation"] == POINT


@pytest.mark.parametrize(
    "geometry",
    [
        None,
        {},
        {"type": "Point", "coordinates": [44.2, 15.3]},
        {**FIELD, "crs": "EPSG:3857"},
        {**FIELD, "coordinates": [OTHER]},
        {**FIELD, "coordinates": [OUTER, HOLE]},
        {**FIELD, "coordinates": [OUTER[:-1]]},
        {**FIELD, "coordinates": [OUTER, HOLE[:-1]]},
        {**FIELD, "coordinates": [OUTER, OTHER]},
        {**FIELD, "coordinates": [OUTER, []]},
        {**FIELD, "coordinates": [[[44, 15], [45, 16], [44, 16], [45, 15], [44, 15]]]},
        {**FIELD, "coordinates": [[[True, 15], *OUTER[1:-1], [True, 15]]]},
        {**FIELD, "coordinates": [[[44, 15], ["45", 15], *OUTER[2:]]]},
        {**FIELD, "coordinates": [[[44, 15], [181, 15], *OUTER[2:]]]},
        {**FIELD, "coordinates": [[[44, 15], [float("inf"), 15], *OUTER[2:]]]},
        # A field over the date line, written with both signs, would be the rest of the globe.
        {**FIELD, "coordinates": [[[-179, 15], [179, 15], [179, 16], [-179, 16], [-179, 15]]]},
        {"type": "MultiPolygon", "coordinates": [[OUTER, HOLE], [OTHER]]},
        {"type": "MultiPolygon", "coordinates": [[OUTER], []]},
        {"type": "MultiPolygon", "coordinates": [[OUTER], [HOLE]]},
    ],
)
def test_missing_invalid_outside_or_hole_omits_location_only(device_rows, geometry):
    _, user, device, row = device_rows
    row["field_geometry"] = json.dumps(geometry) if geometry is not None else None
    assert asyncio.run(devices.list_devices(user, True)) == [
        dict(device, installation=None, installation_refused=True)
    ]


@pytest.mark.parametrize("lon,inside", [(44, True), (44.1, True), (44.2, False), (45, True)])
def test_a_device_on_the_fence_is_in_the_field_and_one_in_the_hole_is_not(device_rows, lon, inside):
    _, user, device, row = device_rows
    row["installation"] = json.dumps(dict(SURVEY, lon=lon))
    row["field_geometry"] = json.dumps(dict(FIELD, coordinates=[OUTER, HOLE]))
    (got,) = asyncio.run(devices.list_devices(user, True))
    assert got["installation"] == (dict(POINT, lon=lon) if inside else None)
    assert got["installation_refused"] is not inside


def test_disjoint_parts_and_geometry_edits_are_observed_per_request(device_rows):
    conn, user, device, row = device_rows
    row["field_geometry"] = json.dumps({"type": "MultiPolygon", "coordinates": [[OTHER], [OUTER]]})
    second = dict(
        row, device_id="d2", installation=json.dumps(dict(SURVEY, device_id="d2", lon=46.5))
    )
    conn.rows = [row, second]
    result = asyncio.run(devices.list_devices(user, True))
    assert result == [
        dict(device, installation=POINT, installation_refused=False),
        dict(
            device, device_id="d2", installation=dict(POINT, lon=46.5), installation_refused=False
        ),
    ]
    # Two devices of one field: its boundary is asked for once.
    assert [call.args[1] for call in conn.fetch.await_args_list[1:]] == [["f1"]]
    row["field_geometry"] = second["field_geometry"] = json.dumps(dict(FIELD, coordinates=[OTHER]))
    changed = asyncio.run(devices.list_devices(user, True))
    assert changed[0]["installation"] is None and changed[1] == result[1]
    assert conn.fetch.await_count == 4


def test_each_device_is_judged_by_its_own_field(device_rows):
    conn, user, device, row = device_rows
    other = dict(row, device_id="d2", field_id="f2")
    other["installation"] = json.dumps(dict(SURVEY, device_id="d2", field_id="f2"))
    other["field_geometry"] = json.dumps(dict(FIELD, coordinates=[OTHER]))
    conn.rows = [row, other]
    result = asyncio.run(devices.list_devices(user, True))
    assert [r["installation"] for r in result] == [POINT, None]
