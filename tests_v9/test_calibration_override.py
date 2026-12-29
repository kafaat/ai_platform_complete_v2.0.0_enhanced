"""اختبار المعايرة الإقليميّة المُدارة DB-backed (البند 3) — الجزء النقيّ + حارس الهجرة.

apply_region_override يطبّق تجاوزات مُتحقَّقة فوق القاعدة (get_calibration) نقيّاً؛ ومسار
الإدامة (calibration_override، RLS) تكامليّ يتطلّب Postgres. هنا نتحقّق من المنطق الحتميّ
وبنية الهجرة بلا قاعدة.
"""

from __future__ import annotations

import os
import sys

import pytest

pytestmark = pytest.mark.unit

_PLATFORM = os.path.join(os.path.dirname(__file__), "..", "services/sahool-platform")
if _PLATFORM not in sys.path:
    sys.path.insert(0, _PLATFORM)

from api.calibration import apply_region_override  # noqa: E402

ROOT = os.path.join(os.path.dirname(__file__), "..")


def _read(rel: str) -> str:
    with open(os.path.join(ROOT, rel), encoding="utf-8") as f:
        return f.read()


def test_no_override_is_inherited():
    """تجاوزات فارغة ⇒ القاعدة الموروثة كما هي (validated=false، لا تطبيق)."""
    out = apply_region_override("ibb", {})
    assert out["override_source"] == "inherited"
    assert out["override_applied"] == []
    assert out["validated"] is False


def test_override_applies_only_passed_fields():
    """يطبّق الحقول المُمرَّرة فقط ويضبط validated + evidence_level + المصدر (لا تلفيق)."""
    out = apply_region_override(
        "jawf",
        {"raw_fraction": 0.55, "root_depth_m": 1.2},
        source_ar="قياس حقول الجوف 2026",
    )
    assert out["raw_fraction"] == 0.55
    assert out["root_depth_m"] == 1.2
    assert out["validated"] is True
    assert out["override_source"] == "db_override"
    assert set(out["override_applied"]) == {"raw_fraction", "root_depth_m"}
    assert out["evidence_level"] == "expert_opinion"  # كان none ⇒ يُرفَع برأي خبير
    assert out["source_ar"] == "قياس حقول الجوف 2026"


def test_override_ignores_none_values():
    """قيمة None لا تُطبَّق (صدق: لا تطغى على القاعدة بقيمة غائبة)."""
    out = apply_region_override("ibb", {"raw_fraction": None, "kc_dyn_max": 1.15})
    assert out["override_applied"] == ["kc_dyn_max"]
    assert out["kc_dyn_max"] == 1.15


def test_v80_migration_table_and_rls():
    """v80: جدول calibration_override بـUNIQUE(tenant,region) + RLS صريح معزول."""
    sql = _read("migrations/v80_calibration_override.sql")
    assert "CREATE TABLE IF NOT EXISTS calibration_override" in sql
    assert "UNIQUE (tenant_id, region)" in sql
    assert "override_values JSONB        NOT NULL" in sql
    # عزل المستأجِر الصريح (يطابق sahool_inspector/test_rls).
    assert "ALTER TABLE calibration_override ENABLE ROW LEVEL SECURITY" in sql
    assert "ALTER TABLE calibration_override FORCE ROW LEVEL SECURITY" in sql
    assert "CREATE POLICY tenant_isolation ON calibration_override" in sql
    assert "current_setting('app.current_tenant', true)" in sql


@pytest.mark.asyncio
@pytest.mark.parametrize("persisted", [True, None])
async def test_adaptation_writes_against_existing_override(monkeypatch, persisted):
    import json
    from contextlib import asynccontextmanager
    from types import SimpleNamespace
    from uuid import uuid4

    from api.routers import calibration
    from fastapi import HTTPException

    old = {"raw_fraction": 0.55, "root_depth_m": 1.2}
    expected = {"raw_fraction": 0.51, "root_depth_m": 1.2}
    events = []

    class Connection:
        async def fetch(self, sql, region):
            return []

        async def fetchrow(self, sql, region):
            return {"override_values": old}

        async def fetchval(self, sql, tenant, region, values, source, actor, previous):
            assert json.loads(values) == expected
            assert json.loads(previous) == old
            return persisted

    @asynccontextmanager
    async def connection(user):
        yield Connection()

    async def event(*args, **kwargs):
        events.append(args[2])

    async def audit(*args):
        assert args[4:6] == (old, expected)

    monkeypatch.setattr(calibration, "tenant_connection", connection)
    monkeypatch.setattr(calibration, "_emit_domain_event", event)
    monkeypatch.setattr(calibration, "_append_calibration_audit", audit)

    async def resolve(*args):
        return {"evidence_level": "field_verified", "sample_count": 30}, 2.0, {"reviewed": True}

    async def consume(*args):
        events.append("consumed")

    monkeypatch.setattr(calibration, "resolve_stress_review", resolve)
    monkeypatch.setattr(calibration, "consume_stress_review", consume)
    user = SimpleNamespace(tenant_id="tenant-a", user_id="reviewer")
    from api.api_models import AdaptApplyRequest

    request = AdaptApplyRequest(confirm=True, review_id=uuid4())
    if persisted is None:
        with pytest.raises(HTTPException) as error:
            await calibration.apply_region_adaptation_from_evidence("jawf", request, user)
        assert error.value.status_code == 409
        assert events == []
    else:
        result = await calibration.apply_region_adaptation_from_evidence("jawf", request, user)
        assert result["persisted_override"] == expected
        assert events == ["consumed", "CALIBRATION_OVERRIDE_SET"]


@pytest.mark.asyncio
async def test_review_derives_signal_from_unique_stored_stress_pairs():
    from datetime import UTC, datetime

    from api.routers.calibration import read_stress_cohort
    from fastapi import HTTPException

    rows = [
        {
            "outcome_id": f"out-{i}",
            "decision_id": f"decision-{i}",
            "field_id": f"field-{i % 3}",
            # Writers do not normalize outcome_record.region: the field outcome form sends
            # none, others store the Arabic name. All of them belong to the reviewed region.
            "region": (None, "إب", "ibb")[i % 3],
            "gov": "إب",
            "created_at": datetime(2026, 1, 1, tzinfo=UTC),
            "planned": {"predicted_stress_days": 2},
            "actual": {"observed_stress_days": 4},
            "metrics": {
                "outcome_provenance": {
                    "planned_sources": {"predicted_stress_days": "decision_record"}
                }
            },
        }
        for i in range(30)
    ]
    refs = {row["outcome_id"]: f"measurement-{i}" for i, row in enumerate(rows)}

    class Conn:
        async def fetch(self, sql, tenant, ids):
            assert (tenant, ids) == ("test-tenant", sorted(refs))
            assert "o.region" in sql and "o.region=" not in sql.replace(" ", "")
            return rows

    ev, delta, digest = await read_stress_cohort(Conn(), "test-tenant", "ibb", refs)
    assert ev["evidence_level"] == "field_verified"
    assert ev["sample_count"] == 30
    assert delta == 2.0
    rows[0]["actual"]["observed_stress_days"] = 5
    _, _, changed_digest = await read_stress_cohort(Conn(), "test-tenant", "ibb", refs)
    assert changed_digest != digest
    rows[1]["region"] = "sanaa"  # a stored region that does not normalize to the review's
    with pytest.raises(HTTPException, match="review_outcome_region_mismatch"):
        await read_stress_cohort(Conn(), "test-tenant", "ibb", refs)
    rows[1]["region"] = "إب"
    bound = rows[1]["metrics"]
    for unproven in (
        None,
        {},
        {"outcome_provenance": {"planned_sources": {"predicted_stress_days": "client_unverified"}}},
    ):
        rows[1]["metrics"] = unproven
        with pytest.raises(HTTPException, match="review_requires_prediction_from_the_decision"):
            await read_stress_cohort(Conn(), "test-tenant", "ibb", refs)
    rows[1]["metrics"] = bound
    rows[-1]["decision_id"] = rows[0]["decision_id"]
    with pytest.raises(HTTPException, match="review_requires_distinct_decisions"):
        await read_stress_cohort(Conn(), "test-tenant", "ibb", refs)


@pytest.mark.asyncio
@pytest.mark.parametrize("matches", [True, False])
async def test_field_activation_uses_the_applied_review_receipt(matches):
    from datetime import UTC, datetime, timedelta
    from uuid import uuid4

    from api.calibration_ingest import (
        IrrigationCalibrationRequest,
        evidence_digest,
        record_irrigation_calibration,
    )
    from fastapi import HTTPException

    now = datetime.now(UTC)
    review_id = uuid4()
    version = uuid4()
    draft = {"raw_fraction": 0.46, "root_depth_m": 0.8}
    receipt = {
        "override_digest": evidence_digest(draft if matches else {"raw_fraction": 0.48}),
        "valid_until": (now + timedelta(days=2)).isoformat(),
        "cohort_digest": "a" * 64,
        "decision_id": "decision-1",
    }

    latest = [None]
    saved_at = [now - timedelta(hours=1)]
    override_id = uuid4()

    class Conn:
        async def execute(self, *args):
            pass

        async def fetchrow(self, sql, *args):
            if "calibration_override" in sql:
                if not draft:
                    return None
                return {
                    "id": override_id,
                    "updated_at": saved_at[0],
                    "override_values": draft,
                    "source_ar": "expert",
                }
            if "calibration_audit" in sql:
                return latest[0]
            return None

        async def fetchval(self, sql, *args):
            if "stress_cohort_consumed" in sql:
                assert args == ("tenant-1", "ibb", str(review_id))
                return receipt
            assert matches
            return version

    req = IrrigationCalibrationRequest(
        action="activate", review_id=review_id, valid_until=now + timedelta(days=1)
    )
    scope = {"region": "ibb", "field_id": "f1", "season_id": "s1"}
    if not matches:
        with pytest.raises(HTTPException, match="calibration_review_draft_mismatch"):
            await record_irrigation_calibration(Conn(), "tenant-1", "expert", scope, req, now=now)
        return
    result = await record_irrigation_calibration(Conn(), "tenant-1", "expert", scope, req, now=now)
    assert result["version"] == str(version)
    assert result["raw_fraction"] == 0.46
    assert result["evidence_sha256"] == "a" * 64
    assert result["adaptation_decision_id"] == "decision-1"
    assert result["override_revision"] == f"{override_id}@{saved_at[0].isoformat()}"

    # The activation steers irrigation only while the regional override still holds its
    # fraction: a new value or a revert retires it before valid_until (audit pr1766-02).
    from api.calibration_ingest import resolve_irrigation_calibration

    stored = {k: v for k, v in result.items() if k not in ("version", "action")}
    latest[0] = {
        "action": "irrigation_raw_activated",
        "new_values": stored,
        "audit_id": version,
        "actor": "expert",
    }
    active = await resolve_irrigation_calibration(Conn(), "tenant-1", scope, now=now)
    assert active and active["raw_fraction"] == 0.46
    draft = {"raw_fraction": 0.50, "root_depth_m": 0.8}
    assert await resolve_irrigation_calibration(Conn(), "tenant-1", scope, now=now) is None
    draft = {}
    assert await resolve_irrigation_calibration(Conn(), "tenant-1", scope, now=now) is None
    # Reverting and saving the same fraction again is a new revision: the old approval does
    # not come back without a new activation (Devin #1766).
    draft = {"raw_fraction": 0.46, "root_depth_m": 0.8}
    saved_at[0] = now
    assert await resolve_irrigation_calibration(Conn(), "tenant-1", scope, now=now) is None
    # An activation recorded before revisions were bound is not trusted either.
    latest[0] = {
        **latest[0],
        "new_values": {k: v for k, v in stored.items() if k != "override_revision"},
    }
    assert await resolve_irrigation_calibration(Conn(), "tenant-1", scope, now=now) is None


# ── RAW activation must say when it cannot take effect (hospital/Devin #1766) ──


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("irrigation", "row", "expected", "field"),
    [
        *(
            ("drip", row, expected, field)
            for row in (None, {"taw_mm": 100.0, "raw_mm": 50.0, "depletion_mm": 12.0})
            for field, expected in (
                ({"crop": "ذرة شامية"}, (False, "field_crop_differs")),
                ({"crop": None}, (False, "field_crop_differs")),
                ({"elevation_m": None}, (False, "field_elevation_missing")),
                ({"lat": None}, (False, "field_location_missing")),
            )
        ),
        (
            "drip",
            {"taw_mm": 100.0, "raw_mm": 50.0, "depletion_mm": 12.0, "decision": "auto:x"},
            (True, "next_ledger_run"),
            {},
        ),
        # A person's note on the worker's row: the worker still computes it on its next pass.
        (
            "drip",
            {"taw_mm": 100.0, "raw_mm": 50.0, "depletion_mm": 12.0, "decision": "الحقل رطب"},
            (True, "next_ledger_run"),
            {},
        ),
        ("drip", {"taw_mm": None, "raw_mm": None, "depletion_mm": 12.0}, (True, None), {}),
        (
            "drip",
            {"taw_mm": None, "raw_mm": None, "depletion_mm": None},
            (None, "ledger_depletion_unavailable"),
            {},
        ),
        ("drip", None, (None, "no_water_ledger"), {}),
        ("rainfed", {"taw_mm": None, "raw_mm": None}, (False, "rainfed_field"), {}),
    ],
)
async def test_raw_activation_reports_whether_the_recommendation_will_use_it(
    monkeypatch, irrigation, row, expected, field
):
    from api import calibration_ingest, field_context, irrigation_state_guard

    class Conn:
        async def fetchrow(self, sql, *args):
            assert "FROM fields" in sql
            return {"crop": "القمح", "elevation_m": 2200, "lat": 15.3, "lon": 44.2} | field

    sentinel = Conn()

    async def irrigation_type(conn, field_id, season):
        assert conn is sentinel and field_id == "fld_1"
        return irrigation

    async def latest(conn, field_id):
        assert conn is sentinel
        return row

    monkeypatch.setattr(field_context, "field_irrigation_type", irrigation_type)
    monkeypatch.setattr(irrigation_state_guard, "fetch_latest_ledger_row", latest)
    effect = await calibration_ingest.irrigation_calibration_effect(
        sentinel, "fld_1", None, "wheat"
    )
    assert (effect["takes_effect"], effect["reason"]) == expected


# ── Inputs the server no longer honours are refused, not dropped (audit #1766) ──


def test_review_based_adaptation_refuses_a_client_stress_delta():
    from api.api_models import AdaptApplyRequest, AdaptFromEvidenceRequest
    from pydantic import ValidationError

    for model in (AdaptApplyRequest, AdaptFromEvidenceRequest):
        with pytest.raises(ValidationError, match="derived from the reviewed cohort"):
            model(mean_stress_delta=-20.0)
        assert model().mean_stress_delta is None


@pytest.mark.parametrize("field", ["predicted_stress_days", "observed_stress_days"])
def test_outcome_stress_days_cannot_be_negative(field):
    from api.routers.decision_record import OutcomeActualIn, OutcomePlannedIn
    from pydantic import ValidationError

    model = OutcomePlannedIn if field.startswith("predicted") else OutcomeActualIn
    assert getattr(model(**{field: 0}), field) == 0
    with pytest.raises(ValidationError):
        model(**{field: -1})


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["activate", "revoke"])
async def test_raw_revocation_reports_no_effect(monkeypatch, action):
    """A revocation never reports an active effect (Devin #1766)."""
    from contextlib import asynccontextmanager
    from types import SimpleNamespace

    from api.calibration_ingest import IrrigationCalibrationRequest
    from api.routers import calibration as router

    @asynccontextmanager
    async def connection(user):
        yield object()

    async def season_context(conn, field_id):
        return None, None, "wheat", "mid", None

    async def anything(*args, **kwargs):
        return {"field_id": "f1"}

    async def record(conn, tenant, actor, scope, req):
        return {"version": "1", "action": req.action}

    async def effect(conn, field_id, season, crop):
        assert crop == "wheat"
        return {"takes_effect": True, "reason": None}

    monkeypatch.setattr(router, "tenant_connection", connection)
    monkeypatch.setattr(router, "_field_season_context", season_context)
    monkeypatch.setattr(router, "active_season_row", anything)
    monkeypatch.setattr(router, "irrigation_calibration_scope", anything)
    monkeypatch.setattr(router, "record_irrigation_calibration", record)
    monkeypatch.setattr(router, "_authorize_raw_field", anything)
    monkeypatch.setattr(router, "irrigation_calibration_effect", effect)
    user = SimpleNamespace(tenant_id="t1", user_id="u1")
    req = IrrigationCalibrationRequest.model_construct(action=action)
    out = await router.change_field_irrigation_calibration("f1", req, user=user)
    if action == "revoke":
        assert out["effect"] == {"takes_effect": False, "reason": "revoked"}
    else:
        assert out["effect"] == {"takes_effect": True, "reason": None}
