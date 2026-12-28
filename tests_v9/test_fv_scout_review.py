import hashlib

import pytest

from scripts.ops.fv_scout_review import Boundary, Signal, Visit, review

pytestmark = pytest.mark.unit


@pytest.fixture
def case():
    scope = dict(tenant_id="t", field_id="f", season_id="s", revision="r")
    b = Boundary(
        **scope,
        geometry={
            "type": "Polygon",
            "coordinates": [[[44, 15], [44.01, 15], [44.01, 15.01], [44, 15.01], [44, 15]]],
        },
    )
    s = Signal(
        **scope,
        crop="wheat",
        calibration="c",
        scene="scene",
        observed="2025-01-01T10:00:00Z",
        longitude=44.001,
        latitude=15.001,
        ndvi=0.4,
        field_median=0.7,
        reference_floor=0.3,
        reference_id="ref",
        minimum_drop=0.30,
    )
    photo = b"offline-test"
    v = Visit(
        task_id=review(b, s)["task_id"],
        recorded="2025-01-02T10:00:00Z",
        photo_sha256=hashlib.sha256(photo).hexdigest(),
        note="wheat",
        after={
            **s.model_dump(),
            "scene": "later",
            "observed": "2025-01-03T10:00:00Z",
            "ndvi": 0.55,
        },
    )
    return b, s, photo, v


def test_separate_relative_and_absolute(case):
    b, s, photo, v = case
    r = review(b, s, visit=v, photo=photo)
    assert r["below_field"] and not r["below_reference"]
    assert r["ndvi_change"] == pytest.approx(0.15) and not r["verified"]
    assert r["state"] == "human_review_required"
    assert review(b, s.model_copy(update={"ndvi": 0.7}))["state"] == "no_trigger"


@pytest.mark.parametrize(
    "k", ["field_id", "revision", "season_id", "calibration", "reference_id", "tenant_id"]
)
def test_foreign(case, k):
    b, s, photo, v = case
    with pytest.raises(ValueError):
        review(
            b,
            s,
            photo=photo,
            visit=v.model_copy(update={"after": v.after.model_copy(update={k: "changed"})}),
        )


def test_changed_photo(case):
    b, s, _, v = case
    with pytest.raises(ValueError, match="attachment"):
        review(b, s, photo=b"changed", visit=v)
