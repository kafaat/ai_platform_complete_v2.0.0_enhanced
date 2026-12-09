"""Direct contracts for the dated-imagery helpers in the advisor runtime.

The publication tests in ``test_v25_advisory_publication.py`` reach these helpers
through the full advisor path, where later checks also block a foreign context
pack. These tests pin each helper on its own, so removing one of its conditions
fails here even when a downstream check would still hide it.
"""

from __future__ import annotations

import pytest

from services.ai_agronomist.ai_evidence_runtime import (
    _acquisition_day,
    _dated_spectral_paths,
    _scene_indices_on_date,
)

pytestmark = pytest.mark.unit

DAY = "2026-09-14"
FIELD = "field-a"
TENANT = "tenant-a"


def pack(**overrides):
    value = {
        "field_id": FIELD,
        "tenant_id": TENANT,
        "imagery_timeline": {
            "available": True,
            "per_indicator": {
                "ndvi": {"available": True, "dates": [f"{DAY}T05:10:00Z"]},
                "ndmi": {"available": True, "dates": ["2026-09-12"]},
            },
        },
    }
    value.update(overrides)
    return value


def test_scene_on_the_day_for_the_same_tenant_and_field_is_found():
    assert _scene_indices_on_date(pack(), DAY, field_id=FIELD, tenant_id=TENANT) == {"ndvi"}


@pytest.mark.parametrize(
    "overrides,field_id",
    [
        ({"field_id": "field-b"}, FIELD),
        ({"tenant_id": "tenant-b"}, FIELD),
        ({}, None),
        ({}, ""),
    ],
    ids=["other_field", "other_tenant", "no_field", "empty_field"],
)
def test_a_pack_for_another_tenant_or_field_dates_nothing(overrides, field_id):
    assert (
        _scene_indices_on_date(pack(**overrides), DAY, field_id=field_id, tenant_id=TENANT) == set()
    )


def test_a_pack_without_a_tenant_dates_nothing():
    value = pack()
    del value["tenant_id"]
    assert _scene_indices_on_date(value, DAY, field_id=FIELD, tenant_id=TENANT) == set()


def test_the_legacy_top_level_acquisition_date_dates_ndvi_alone():
    spectral = {"indices": {"ndvi": 0.7, "ndmi": 0.4}, "acquisition_date": DAY}
    paths = _dated_spectral_paths({"spectral": spectral}, DAY, {"ndvi", "ndmi"})
    assert paths == {"/spectral/indices/ndvi"}


def test_each_index_needs_its_own_acquisition_date_on_the_day():
    spectral = {
        "indices": {"ndvi": 0.7, "ndmi": 0.4},
        "acquisition_date": DAY,
        "index_provenance": {
            "ndvi": {"acquisition_date": "2026-09-11"},
            "ndmi": {"acquisition_date": DAY},
        },
    }
    paths = _dated_spectral_paths({"spectral": spectral}, DAY, {"ndvi", "ndmi"})
    assert paths == {"/spectral/indices/ndmi"}


def test_an_indicator_block_marked_unavailable_dates_nothing():
    """Lab 1790-v1 E4: a block with available=False must not date the scene, even on the day."""
    value = pack()
    value["imagery_timeline"]["per_indicator"]["ndvi"]["available"] = False
    assert _scene_indices_on_date(value, DAY, field_id=FIELD, tenant_id=TENANT) == set()


@pytest.mark.parametrize("value", ["20260914", "2026-09-14"], ids=["basic_format", "extended"])
def test_only_the_extended_calendar_day_is_read_as_that_day(value):
    """Lab 1790-v1 E1: ISO basic format parses to the same date but is not the day's prefix."""
    assert _acquisition_day(value) == (DAY if value == DAY else None)
