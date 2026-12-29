"""What the offline geometry tools refuse: an undo nobody explains, and a field list that is not one.

Synthetic snapshots only; ``test_fv_geo.py`` holds what the tools compute.
"""

import json
import sqlite3
from copy import deepcopy

import pytest

from scripts.ops.fv_geo import HarvestReview
from scripts.ops.fv_geo_track import preview_track

pytestmark = pytest.mark.unit


def _box(x, y, size):
    return [[x, y], [x + size, y], [x + size, y + size], [x, y + size], [x, y]]


def test_a_review_is_not_withdrawn_without_who_and_why():
    fields = [("a", 44), ("b", 44.01)]
    job = HarvestReview(
        tenant_id="t",
        original_field="a",
        registry=[
            {
                "tenant_id": "t",
                "field_id": key,
                "season_id": key + "-26",
                "revision": "v1",
                "geometry": {"type": "Polygon", "coordinates": [_box(x, 15, 0.01)]},
            }
            for key, x in fields
        ],
        request={
            "source_name": "monitor",
            "season_id": "a-26",
            "source_format": "csv",
            "idempotency_key": "r1",
            "payload": "longitude,latitude,yield_kg_ha\n44.002,15.004,2000\n44.012,15.006,1200",
        },
    )
    said = {"expected": job.preview()["preview_sha256"], "operator": "u", "reason": "fix"}
    with sqlite3.connect(":memory:") as db:
        job.review(db, **said)
        for missing in (
            {"reason": " "},
            {"operator": ""},
            {"operator": " "},
            {"expected": "0" * 64},
        ):
            with pytest.raises(ValueError, match="operator and reason"):
                job.withdraw(db, **{**said, **missing})
        assert json.loads(json.dumps(job.withdraw(db, **said)))


@pytest.fixture
def track():
    scope = {
        "tenant_id": "t",
        "field_id": "a",
        "season_id": "s",
        "machine_id": "m",
        "operation_id": "o",
        "boundary_version": "v",
        "crs": "EPSG:32638",
    }
    ring, hole = _box(500000, 1000, 10), _box(500001, 1001, 1)
    samples = [
        {
            "sample_id": str(n),
            "xy": [500005 + n, 1005],
            "observed_at": f"2026-01-02T00:00:0{n}Z",
            "active": True,
            "accuracy_m": 0.5,
        }
        for n in range(3)
    ]
    return {
        "scope": scope,
        "registry": [{"scope": dict(scope), "field_ring": ring, "holes": [hole]}],
        "request": {
            "scope": dict(scope),
            "field_ring": ring,
            "holes": [hole],
            "as_of": "2026-01-02T00:00:03Z",
            "max_gap_s": 2,
            "max_age_s": 10,
            "max_accuracy_m": 1,
            "crop": "wheat",
            "operation": "seed",
            "unit": "seeds/ha",
            "passes": [
                {
                    "scope": dict(scope),
                    "pass_id": "p",
                    "unit": "seeds/ha",
                    "width_m": 2,
                    "samples": samples,
                }
            ],
        },
    }


def test_a_field_listed_twice_is_refused(track):
    assert preview_track(**track)["status"] == "preview_only"
    track["registry"].append(deepcopy(track["registry"][0]))
    with pytest.raises(ValueError, match="duplicate or foreign"):
        preview_track(**track)


@pytest.mark.parametrize(
    "foreign",
    [
        {"tenant_id": "another"},
        {"machine_id": "another"},
        {"operation_id": "another"},
        {"crs": "EPSG:32639"},  # the same numbers there are another place
    ],
    ids=lambda foreign: next(iter(foreign)),
)
def test_a_field_of_another_scope_beside_the_original_is_refused(track, foreign):
    other = deepcopy(track["registry"][0])
    other["scope"].update(field_id="b", **foreign)
    track["registry"].append(other)
    with pytest.raises(ValueError, match="duplicate or foreign"):
        preview_track(**track)


@pytest.mark.parametrize("holes", [[], [_box(500001, 1001, 2)]], ids=["none", "larger"])
def test_the_holes_of_the_original_field_are_the_requests(track, holes):
    track["registry"][0]["holes"] = holes
    with pytest.raises(ValueError, match="original field"):
        preview_track(**track)
