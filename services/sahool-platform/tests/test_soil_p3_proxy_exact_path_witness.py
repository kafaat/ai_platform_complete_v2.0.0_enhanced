"""P3 read allowlist entries match the whole path, never a prefix.

Hospital review of carrier #1795 (mutation (c)): turning the P3 GET pattern into
a prefix match survived because no test sent a suffixed path.
"""

from __future__ import annotations

import pytest
from core.canonical_schemas import UserRole
from test_soil_proxy_authorization import request_as

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    "path",
    [
        "v1/fields/f1/soil/reclamation-economics/history",
        "v1/fields/f1/soil/reclamation-economics-draft",
        "v1/fields/f1/soil/drainage-assessment/raw",
        "v1/fields/f1/soil/reclamation-assessmentx",
        # Lab 1795-v1 P05: the field segment must stay a single path segment.
        "v1/fields/f1/x/soil/reclamation-economics",
    ],
)
def test_suffixed_p3_paths_never_receive_a_service_token(monkeypatch, path):
    response, forwarded = request_as(monkeypatch, UserRole.OWNER, "GET", path)
    assert response.status_code == 404
    assert forwarded == []
