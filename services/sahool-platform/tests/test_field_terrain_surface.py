"""The surface of a field's terrain is asked of raster only when somebody asks to see it.

What the route answers is measured on a real database in
``tests_v9/test_farm_scope_remaining_live_pg.py``.
"""

from __future__ import annotations

import asyncio

import pytest
from api import raster_service_client

pytestmark = pytest.mark.unit


@pytest.mark.parametrize("asked", [True, False])
def test_the_client_sends_the_question_only_when_asked(monkeypatch, asked):
    sent = {}

    async def get_json(path, *, params=None, **_):
        sent.update(params or {})
        return {}

    monkeypatch.setattr(raster_service_client, "raster_get_json", get_json)
    asyncio.run(
        raster_service_client.get_field_terrain("f1", tenant_id="t1", include_surface=asked)
    )
    assert sent == ({"include_surface": "true"} if asked else {})
