"""Workbench delta: exercise routes together, not the effect helper in isolation."""

import json
import sys
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from api import field_context, irrigation_state_guard  # noqa: E402
from api.calibration import apply_region_override  # noqa: E402
from api.calibration_ingest import evidence_digest  # noqa: E402
from api.platform_runtime import get_current_user  # noqa: E402
from api.routers import calibration as routes  # noqa: E402
from core.canonical_schemas import UserRole, UserSchema  # noqa: E402

pytestmark = pytest.mark.unit
READ = "/api/v1/calibration/ibb/resolved?raw_field_id=f1"
WRITE = "/api/v1/calibration/fields/f1/irrigation-raw"
ADAPT = "/api/v1/calibration/ibb/adapt-from-evidence"


class Records:
    def __init__(self):
        self.now = datetime.now(UTC)
        self.audit = []
        self.draft = {"raw_fraction": 0.46}
        self.mode = "drip"
        self.ledger = None
        self.stage = "mid"
        self.fault = None

    async def execute(self, sql, *args):
        assert "advisory_xact_lock" in sql

    async def fetchrow(self, sql, *args):
        if "FROM fields" in sql:
            return {
                "farm_id": "farm",
                "lat": 14.0,
                "lon": 44.0,
                "elevation_m": 100,
                "crop": "wheat",
            }
        if "FROM calibration_override" in sql:
            return {
                "id": "override",
                "override_values": self.draft,
                "updated_at": self.now,
                "source_ar": "source",
            }
        if "stress_cohort_reviewed" in sql:
            days = -1 if self.fault == "expired" else 1
            return {
                "actor": "expert",
                "new_values": {
                    "valid_until": (self.now + timedelta(days=days)).isoformat(),
                    "baseline_digest": evidence_digest(apply_region_override("ibb", self.draft)),
                    "observation_refs": {"o": "original"},
                    "cohort_digest": "before",
                },
            }
        if "FROM calibration_audit" in sql:
            return self.audit[-1] if self.audit else None
        raise AssertionError(sql)

    async def fetchval(self, sql, *args):
        if "SELECT EXISTS" in sql:
            return self.fault == "consumed"
        if "stress_cohort_consumed" in sql:
            return {
                "override_digest": evidence_digest(self.draft),
                "cohort_digest": "a" * 64,
                "valid_until": (self.now + timedelta(days=2)).isoformat(),
                "decision_id": "d",
            }
        assert "INSERT INTO calibration_audit" in sql
        version = str(uuid4())
        self.audit.append(
            {
                "action": args[2],
                "new_values": json.loads(args[3]),
                "actor": args[5],
                "audit_id": version,
            }
        )
        return version


@pytest.fixture
def flow(monkeypatch):
    db = Records()

    @asynccontextmanager
    async def connect(user):
        yield db

    async def context(*args):
        return None, None, "wheat", db.stage, None

    async def season(*args):
        return {"season_id": "s1"}

    async def scope(conn, tenant, field, season, crop, stage):
        return {
            "field_id": field,
            "season_id": "s1",
            "stage": stage,
            "crop": crop,
            "region": "ibb",
            "cultivar": None,
        }

    async def ledger(*args):
        return db.ledger

    async def mode(*args):
        return db.mode

    async def cohort(*args):
        return {}, 1.0, "after"

    monkeypatch.setattr(routes, "tenant_connection", connect)
    monkeypatch.setattr(routes, "_field_season_context", context)
    monkeypatch.setattr(routes, "active_season_row", season)
    monkeypatch.setattr(routes, "irrigation_calibration_scope", scope)
    monkeypatch.setattr(routes, "read_stress_cohort", cohort)
    monkeypatch.setattr(field_context, "field_irrigation_type", mode)
    monkeypatch.setattr(irrigation_state_guard, "fetch_latest_ledger_row", ledger)
    app = FastAPI()
    app.include_router(routes.router)
    db.user = UserSchema("owner", "tenant", UserRole.OWNER, "owner")
    app.dependency_overrides[get_current_user] = lambda: db.user
    with TestClient(app) as client:
        yield db, client


def activate(db, state):
    return {
        "action": "activate",
        "expected_scope": state["scope"],
        "expected_version": state["version"],
        "review_id": str(uuid4()),
        "valid_until": (db.now + timedelta(hours=1)).isoformat(),
    }


@pytest.mark.parametrize("expected", ["next_ledger_run", None, "no_water_ledger", "rainfed_field"])
def test_save_reload_revoke_and_reload(flow, expected):
    db, client = flow
    if expected == "next_ledger_run":
        db.ledger = {"taw_mm": 100, "raw_mm": 50, "depletion_mm": 12}
    elif expected is None:
        db.ledger = {"taw_mm": None, "raw_mm": None, "depletion_mm": 12}
    elif expected == "rainfed_field":
        db.mode = "rainfed"
    state = client.get(READ).json()
    result = client.post(WRITE, json=activate(db, state))
    assert result.status_code == 200, result.text
    current = client.get(READ).json()
    assert current["version"] == result.json()["version"]
    assert current["effect"] == result.json()["effect"]
    assert current["effect"]["reason"] == expected
    revoke = {
        "action": "revoke",
        "evidence_ref": "report",
        "evidence_sha256": "b" * 64,
        "expected_scope": current["scope"],
        "expected_version": current["version"],
    }
    assert client.post(WRITE, json=revoke).json()["effect"]["reason"] == "revoked"
    assert client.get(READ).json()["version"] is None
    assert client.post(WRITE, json=revoke).status_code == 409
    assert len(db.audit) == 2


def test_updated_stage_requires_a_fresh_confirmation(flow):
    db, client = flow
    state = client.get(READ).json()
    db.stage = "late"
    response = client.post(WRITE, json=activate(db, state))
    assert response.status_code == 409 and response.json()["detail"] == "calibration_scope_changed"
    assert not db.audit


@pytest.mark.parametrize(
    "fault,reason",
    [
        ("expired", "stress_cohort_review_expired"),
        ("consumed", "stress_cohort_review_consumed"),
        ("changed", "stress_cohort_changed"),
    ],
)
def test_apply_rechecks_the_review_before_writing(flow, fault, reason):
    db, client = flow
    db.fault = fault
    response = client.post(ADAPT + "/apply", json={"confirm": True, "review_id": str(uuid4())})
    assert response.status_code == 409 and response.json()["detail"] == reason
    assert not db.audit


def test_read_and_write_do_not_leave_the_granted_farm(flow):
    db, client = flow
    data = activate(db, client.get(READ).json())
    db.user = UserSchema("m", "tenant", UserRole.MANAGER, "manager")
    db.user.farm_scope_loaded = True
    db.user.farm_ids_access = ["elsewhere"]
    assert client.get(READ).status_code == client.post(WRITE, json=data).status_code == 404
    assert not db.audit


def test_manager_can_read_granted_scope_but_not_another_region(flow):
    db, client = flow
    db.user = UserSchema("m", "tenant", UserRole.MANAGER, "manager")
    db.user.farm_scope_loaded = True
    db.user.farm_ids_access = ["farm"]
    assert client.get(READ).json()["scope"]["field_id"] == "f1"
    mismatch = client.get(READ.replace("/ibb/", "/jawf/"))
    assert (
        mismatch.status_code == 409 and mismatch.json()["detail"] == "review_field_region_mismatch"
    )


def test_an_existing_activation_cannot_be_revoked_with_a_stale_version(flow):
    db, client = flow
    state = client.get(READ).json()
    assert client.post(WRITE, json=activate(db, state)).status_code == 200
    stale = {
        "action": "revoke",
        "expected_scope": state["scope"],
        "expected_version": "older",
        "evidence_ref": "report",
        "evidence_sha256": "c" * 64,
    }
    assert client.post(WRITE, json=stale).json()["detail"] == "calibration_activation_changed"
    assert len(db.audit) == 1
