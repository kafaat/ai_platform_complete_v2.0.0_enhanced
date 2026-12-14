"""Read-projection integrity: an incomplete chain must not be presented as complete."""

import asyncio
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

SERVICE_DIR = Path(__file__).resolve().parents[1]
if str(SERVICE_DIR) not in sys.path:
    sys.path.insert(0, str(SERVICE_DIR))


@pytest.mark.parametrize(
    ("pin", "manifest_hash", "linked", "present", "matches", "expected"),
    [
        ("a" * 64, "a" * 64, False, False, True, True),
        ("a" * 64, "a" * 64, True, True, True, True),
        ("b" * 64, "a" * 64, False, False, False, False),
        (None, "a" * 64, False, False, False, False),
        ("a" * 64, "a" * 64, True, False, True, False),
        ("A" * 64, "a" * 64, False, False, True, True),
        ("aA" * 32, "a" * 64, False, False, True, True),
        ("a" * 64, "A" * 64, True, True, True, True),
        ("B" * 64, "a" * 64, False, False, False, False),
        ("", "a" * 64, False, False, False, False),
        ("g" * 64, "g" * 64, False, False, False, False),
        ("a" * 63, "a" * 63, False, False, False, False),
        ("a" * 63 + " ", "a" * 63 + " ", False, False, False, False),
        # Equal on both sides and holding a valid digest, but not a digest: only a
        # whole-value match refuses them (prefix match, substring search and `$` do not).
        ("a" * 65, "a" * 65, False, False, False, False),
        ("x" + "a" * 64, "x" + "a" * 64, False, False, False, False),
        ("a" * 64 + "\n", "a" * 64 + "\n", False, False, False, False),
    ],
)
def test_projection_completeness_requires_pinned_manifest_and_linked_vegetation(
    monkeypatch, pin, manifest_hash, linked, present, matches, expected
):
    import persistence

    stamp = "2026-01-10T00:00:00+00:00"
    tenant = "00000000-0000-0000-0000-000000009191"
    decision = {
        "decision_id": "dec",
        "field_id": "field",
        "season_id": "season",
        "decision_value": {},
        "created_at": stamp,
        "context_contract_version": "v1",
        "agronomic_context_snapshot_id": "ctx",
        "field_historical_context_snapshot_id": "hist",
        "feature_manifest_id": "manifest",
        "feature_manifest_hash": pin,
        "vegetation_snapshot_id": "veg" if linked else None,
    }
    rows = {
        "decision_record": decision,
        "decision_agronomic_context_snapshots": {
            "snapshot_id": "ctx",
            "field_id": "field",
            "season_id": "season",
            "context": {},
            "as_of_time": stamp,
            "created_at": stamp,
        },
        "decision_field_historical_context_snapshots": {
            "historical_snapshot_id": "hist",
            "field_id": "field",
            "season_id": "season",
            "history": {},
            "as_of_time": stamp,
            "history_from": "2026-01-01T00:00:00+00:00",
            "history_to": stamp,
            "created_at": stamp,
        },
        "decision_feature_manifests": {
            "feature_manifest_id": "manifest",
            "field_id": "field",
            "content_hash": manifest_hash,
            "as_of_time": stamp,
            "decision_cutoff_time": stamp,
            "created_at": stamp,
        },
        "decision_vegetation_snapshots": (
            {
                "snapshot_id": "veg",
                "field_id": "field",
                "season_id": "season",
                "quality_gate": {},
                "acquisition_at": stamp,
                "data_available_at": stamp,
                "created_at": stamp,
            }
            if present
            else None
        ),
    }

    class Connection:
        execute = AsyncMock()
        close = AsyncMock()

        @asynccontextmanager
        async def transaction(self):
            yield

        async def fetchrow(self, sql, scope, identity):
            assert scope == tenant
            table = sql.split("FROM ", 1)[1].split()[0]
            return rows[table]

        async def fetch(self, sql, scope, identity):
            assert scope == tenant and identity == "manifest"
            return [{"name": "ndvi", "value": 0.6, "observed_at": stamp, "available_at": stamp}]

    conn = Connection()
    monkeypatch.setattr(persistence, "_connect", AsyncMock(return_value=conn))
    ev = asyncio.run(
        persistence.get_decision_agronomic_evidence(tenant_id=tenant, decision_id="dec")
    )
    conn.execute.assert_awaited_once_with(
        "SELECT set_config('app.current_tenant', $1, true)", tenant
    )
    conn.close.assert_awaited_once()
    assert ev["status"] == "ok" and ev["read_only"] is True
    assert ev["evidence_complete"] is expected
    assert ev["feature_manifest"]["hash_matches_decision"] is matches
    assert ev["decision"]["feature_manifest_hash"] == pin
    assert ev["feature_manifest"]["content_hash"] == manifest_hash
    assert (ev["vegetation_snapshot"] is not None) is present
