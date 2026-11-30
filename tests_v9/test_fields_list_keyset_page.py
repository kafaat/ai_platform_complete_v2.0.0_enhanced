"""R-DX04: GET /api/v1/fields offers a bounded keyset page without changing its default.

The defect this exists for (source audit 2026-11-30, measured on 435be0f6): the list took no
page, cursor or limit and returned every tenant row with its geometry (10/100/5000 synthetic
rows all returned, ordered by ``name`` alone, so equal names had no stable order).

``limit`` (1..500) and ``cursor`` now give a keyset page on (name, field_id); the next page's
cursor travels in the ``X-Next-Cursor`` header, so the body stays the bare list the web map and
the mobile pickers read. No parameter keeps the full list. These cases need no database: the
cursor codec, the request validation that runs before any connection, and the published
contract. The SQL itself is exercised on PostgreSQL in ``test_fields_list_keyset_live_pg.py``.
"""

from __future__ import annotations

import base64
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
PLATFORM = ROOT / "services/sahool-platform"
pytestmark = pytest.mark.unit

if str(PLATFORM) not in sys.path:
    sys.path.insert(0, str(PLATFORM))


def test_cursor_round_trips_including_arabic_names():
    from api.field_models import decode_field_list_cursor, encode_field_list_cursor

    for name, field_id in [("حقل القمح", "f-1"), ("a", "b"), ("", "x"), ("ü/+=", "id=2")]:
        assert decode_field_list_cursor(encode_field_list_cursor(name, field_id)) == (
            name,
            field_id,
        )


def _b64(raw: str) -> str:
    return base64.urlsafe_b64encode(raw.encode()).decode().rstrip("=")


@pytest.mark.parametrize(
    "cursor",
    [
        "%%%not-base64%%%",
        _b64("not json"),
        _b64(json.dumps({"name": "a"})),
        _b64(json.dumps(["a"])),
        _b64(json.dumps(["a", 7])),
        _b64(json.dumps(["a", "b", "c"])),
        "A" * 600,
    ],
)
def test_malformed_cursor_is_400_not_a_full_list(cursor):
    from api.field_models import decode_field_list_cursor
    from fastapi import HTTPException

    with pytest.raises(HTTPException) as err:
        decode_field_list_cursor(cursor)
    assert err.value.status_code == 400


@pytest.fixture
def client():
    from api.main import app, get_current_user
    from core.canonical_schemas import UserRole, UserSchema
    from fastapi.testclient import TestClient

    app.dependency_overrides[get_current_user] = lambda: UserSchema(
        user_id="u1",
        tenant_id="00000000-0000-0000-0000-000000000001",
        role=UserRole.OWNER,
        name_ar="u",
    )
    try:
        yield TestClient(app)
    finally:
        app.dependency_overrides.pop(get_current_user, None)


@pytest.mark.parametrize("limit", ["0", "501", "-1", "x"])
def test_limit_outside_bounds_is_rejected_before_any_connection(client, limit):
    response = client.get("/api/v1/fields", params={"limit": limit})
    assert response.status_code == 422


def test_bad_cursor_is_rejected_before_any_connection(client):
    response = client.get("/api/v1/fields", params={"cursor": "%%%"})
    assert response.status_code == 400
    assert response.json()["detail"] == "invalid_fields_cursor"


def test_published_contract_keeps_the_bare_list_and_adds_optional_paging():
    from api.main import app

    operation = app.openapi()["paths"]["/api/v1/fields"]["get"]
    params = {p["name"]: p for p in operation.get("parameters", [])}
    assert params["limit"]["required"] is False
    assert params["cursor"]["required"] is False
    limit_schema = params["limit"]["schema"]
    bounds = [s for s in limit_schema.get("anyOf", [limit_schema]) if s.get("type") == "integer"]
    assert bounds and bounds[0]["minimum"] == 1 and bounds[0]["maximum"] == 500
    body = operation["responses"]["200"]["content"]["application/json"]["schema"]
    assert body["type"] == "array", "the default response stays the bare list"
