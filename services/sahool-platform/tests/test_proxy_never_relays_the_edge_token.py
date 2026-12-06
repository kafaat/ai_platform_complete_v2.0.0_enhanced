"""DT-07: the edge token nginx sends to the platform must not travel further.

nginx sets ``X-Sahool-Edge-Token`` on platform locations so the platform can trust
X-Forwarded-For. The platform's BFF proxy forwards most client headers to soil, edge,
field-forms and segmentation; without a drop it relayed the edge secret to all of them
(Devin review on #1764).
"""

from __future__ import annotations

import pytest
from api.routers import service_proxy
from core.canonical_schemas import UserRole, UserSchema

pytestmark = pytest.mark.unit


class _Req:
    def __init__(self, headers):
        self.headers = type("H", (), {"items": lambda _self: list(headers.items())})()


def test_the_edge_token_is_not_forwarded_to_internal_services(monkeypatch):
    monkeypatch.setenv("SAHOOL_AGENT_TOKEN", "t" * 40)
    user = UserSchema(
        user_id="u-1",
        tenant_id="11111111-1111-4111-8111-111111111111",
        role=list(UserRole)[0],
        name_ar="t",
        is_active=True,
    )
    out = service_proxy._filtered_headers(
        _Req({"X-Sahool-Edge-Token": "e" * 48, "Accept": "application/json"}), user
    )
    assert "x-sahool-edge-token" not in {k.lower() for k in out}
    assert out.get("Accept") == "application/json"
