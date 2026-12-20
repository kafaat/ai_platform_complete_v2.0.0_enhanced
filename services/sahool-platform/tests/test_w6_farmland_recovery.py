"""Replay a serialized assessment using the design, inspection and sensor exports."""

import json
from datetime import datetime

import pytest
from api.farmland_review import Delivery, Observation, Scope, compare
from api.feasibility_models import LifecycleScenario
from test_farmland_review import fixture


def archive(data):
    return {
        "at": data["at"].isoformat(),
        "annotations": data["annotations"],
        "geometry": data["geometry"],
        **{
            key: data[key].model_dump(mode="json")
            for key in ("current", "delivery", "observation", "scenario")
        },
    }


def restore(raw):
    return compare(
        LifecycleScenario.model_validate(raw["scenario"]),
        Delivery.model_validate(raw["delivery"]),
        Scope.model_validate(raw["current"]),
        Observation.model_validate(raw["observation"]),
        at=datetime.fromisoformat(raw["at"]),
        geometry=raw["geometry"],
        annotations=raw["annotations"],
    )


def test_review_round_trip_and_changed_design():
    original = fixture()
    raw = json.loads(json.dumps(archive(original)))
    assert restore(raw) == compare(**original)
    raw["scenario"]["shared_unit_rates"][0]["unit_price"] += 1
    with pytest.raises(ValueError):
        restore(raw)
