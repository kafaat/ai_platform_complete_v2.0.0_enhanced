"""Validate binding before the transactional outbox insert."""

import asyncio
from unittest.mock import AsyncMock

import db_persist
import observation_outbox
import pytest

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    "changed",
    ["field_id", "tenant_id", "product_identity_key", "cog_uri", "indicator", "digest", None],
)
def test_atomic_owner_binding(changed):
    payload = dict(
        tenant_id="t", field_id="f", product_identity_key="k", indicator="ndvi", cog_uri="c"
    )
    if changed:
        payload[changed] = "wrong"
    provenance = dict(
        observation_payload=payload,
        observation_payload_sha256=observation_outbox.payload_sha256(payload),
    )
    if changed == "digest":
        provenance["observation_payload_sha256"] = "0" * 64
    conn = AsyncMock()
    conn.fetchrow.return_value = {"id": 1, "status": "pending"}
    command = db_persist._queue_ready(conn, "t", "f", "k", "c", provenance, "ndvi")
    if changed:
        with pytest.raises(ValueError):
            asyncio.run(command)
        conn.fetchrow.assert_not_awaited()
    else:
        asyncio.run(command)
        conn.fetchrow.assert_awaited_once()
