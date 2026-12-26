"""A device stands on the map where its survey says, or it is said why not.

The judgement alone: what is read, for whom and how often is measured on a real database in
``tests_v9/test_farm_scope_remaining_live_pg.py``.
"""

import json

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


def placed(geometry=FIELD, **row) -> dict:
    """What is told of a device whose field ``f1`` has this stored boundary."""
    installation = json.dumps(dict(SURVEY, private_notes="sensitive"))
    row = {"device_id": "d1", "field_id": "f1", "installation": installation} | row
    raw = json.dumps(geometry) if geometry is not None else None
    return devices._installation(row, T, {"f1": devices._survey_boundary(raw)})


REFUSED = {"installation": None, "installation_refused": True}


def test_a_surveyed_place_is_told_without_the_rest_of_its_record():
    assert placed() == {"installation": POINT, "installation_refused": False}


@pytest.mark.parametrize("stored", [None, "null"])
def test_a_device_without_a_record_is_not_a_refused_one(stored):
    assert placed(installation=stored) == {"installation": None, "installation_refused": False}


@pytest.mark.parametrize("field_id", [None, "f2"], ids=["no field", "a field that was not read"])
def test_a_record_without_its_field_is_refused(field_id):
    record = json.dumps(dict(SURVEY, field_id=field_id))
    assert placed(field_id=field_id, installation=record) == REFUSED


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
def test_missing_invalid_outside_or_hole_omits_location_only(geometry):
    assert placed(geometry) == REFUSED


@pytest.mark.parametrize("lon,inside", [(44, True), (44.1, True), (44.2, False), (45, True)])
def test_a_device_on_the_fence_is_in_the_field_and_one_in_the_hole_is_not(lon, inside):
    got = placed(
        dict(FIELD, coordinates=[OUTER, HOLE]), installation=json.dumps({**SURVEY, "lon": lon})
    )
    assert got["installation"] == (dict(POINT, lon=lon) if inside else None)
    assert got["installation_refused"] is not inside


@pytest.mark.parametrize("lon", [44.2, 46.5])
def test_a_device_stands_in_any_part_of_a_field_of_two_parts(lon):
    parts = {"type": "MultiPolygon", "coordinates": [[OTHER], [OUTER]]}
    got = placed(parts, installation=json.dumps({**SURVEY, "lon": lon}))
    assert got == {"installation": dict(POINT, lon=lon), "installation_refused": False}
