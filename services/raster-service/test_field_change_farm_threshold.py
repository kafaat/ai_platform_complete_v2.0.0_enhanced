"""Who set the smallest change the map classifies (ADR-0064), and what is said when it is unread.

Without a database, so whoever looks the farm's value up has to say that it was not read. The value
itself is read in ``test_drone_quality_record_pg.py``.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import db_persist
import field_pair_review
import pytest


@pytest.mark.parametrize(
    ("asked", "source"),
    [
        ({}, "service_default_farm_value_unread"),
        ({"index": "ndmi"}, "service_default"),  # the setting is NDVI's alone
        ({"tenant": None}, "service_default"),
        ({"said": ["slight_threshold"]}, "request"),
    ],
)
def test_the_farms_value_is_looked_up_for_ndvi_alone_and_said_when_unread(
    monkeypatch, asked, source
):
    monkeypatch.setattr(db_persist, "DATABASE_URL", "")
    request = SimpleNamespace(
        index=asked.get("index", "ndvi"),
        slight_threshold=0.1,
        model_fields_set={"index", *asked.get("said", ())},
    )
    found = asyncio.run(field_pair_review.change_from(asked.get("tenant", "t-1"), "f-1", request))
    assert found == (request, source) and request.slight_threshold == 0.1
