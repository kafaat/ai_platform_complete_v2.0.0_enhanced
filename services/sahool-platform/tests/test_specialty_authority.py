"""F180-N04 (ADR-0052): specialty separate from role, separation of duties, specialist approval.

Unit tier: the pure rules (shared.security.specialty_authority and core.authorization), the
owner-only grant refusal that happens before any database call, the v317 vocabulary parity, and
the decision review route with SAHOOL_SPECIALTY_ENFORCE on. The decision-service facade and the
grant read are replaced by plain functions; the grant store itself is proven on PostgreSQL in
tests_v9/test_specialty_grants_live_pg.py.
"""

from __future__ import annotations

import asyncio
import re
from pathlib import Path

import api.decision_service_client as facade
import api.main  # noqa: F401
import api.routers.decision_review as routes
import api.routers.rbac as rbac
import pytest
from core.authorization import (
    AuthorityRefused,
    can_manage_specialties,
    has_specialty,
    require_distinct_approver,
    require_specialty,
    specialty_for_decision,
)
from core.canonical_schemas import UserRole, UserSchema
from fastapi import FastAPI
from fastapi.testclient import TestClient

from shared.security import specialty_authority as sa

pytestmark = pytest.mark.unit
ROOT = Path(__file__).resolve().parents[3]
TENANT = "00000000-0000-0000-0000-0000000000a1"


def _user(uid="u-approver", role=UserRole.AGRONOMIST, specialties=None, active=True):
    return UserSchema(
        user_id=uid,
        tenant_id=TENANT,
        role=role,
        name_ar="x",
        specialties=specialties,
        is_active=active,
    )


# ─── separation of duties ────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("recorded_by", "approver", "prior", "code"),
    [
        ("42", "42", (), sa.SOD_SELF_APPROVAL),
        (" Alice ", "alice", (), sa.SOD_SELF_APPROVAL),
        (None, "42", (), sa.SOD_RECORDER_UNKNOWN),
        ("", "42", (), sa.SOD_RECORDER_UNKNOWN),
        ("42", "  ", (), sa.SOD_APPROVER_UNKNOWN),
        ("41", "43", ("43",), sa.SOD_SAME_APPROVER),
    ],
)
def test_distinct_approver_refusals(recorded_by, approver, prior, code):
    with pytest.raises(AuthorityRefused) as refused:
        require_distinct_approver(recorded_by, approver, prior_approvers=prior)
    assert refused.value.code == code
    assert isinstance(refused.value, PermissionError)


def test_distinct_approver_passes_for_another_person():
    require_distinct_approver("41", "42", prior_approvers=("40",))


def test_same_actor_is_the_decision_service_predicate():
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "_ds_persistence_for_sod", ROOT / "services" / "decision-service" / "persistence.py"
    )
    ds = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(ds)
    for a, b in [("x", "x"), ("X ", "x"), (None, None), ("", ""), ("x", "y"), (None, "x")]:
        assert ds.same_actor(a, b) is sa.same_actor(a, b)


# ─── specialty ───────────────────────────────────────────────────────────────────────


def test_vocabulary_matches_the_check_in_force():
    # v336 (ADR-0061) wrote v317's list again with two names more; no later file touches it.
    writers = [
        path.name
        for path in sorted((ROOT / "migrations").glob("v*.sql"))
        if ".down." not in path.name and "specialty IN (" in path.read_text(encoding="utf-8")
    ]
    assert writers == ["v317_user_specialty_grants.sql", "v336_drone_quality_records.sql"]
    sql = (ROOT / "migrations" / writers[-1]).read_text(encoding="utf-8")
    listed = re.search(r"specialty IN \(([^)]*)\)", sql).group(1)
    assert set(re.findall(r"'([a-z_]+)'", listed)) == set(sa.SPECIALTIES)


def test_not_loaded_is_refused_not_granted():
    user = _user(specialties=None)
    assert has_specialty(user, "irrigation") is False
    with pytest.raises(AuthorityRefused) as refused:
        require_specialty(user, "irrigation")
    assert refused.value.code == sa.SPECIALTY_NOT_LOADED


def test_loaded_without_the_specialty_is_refused():
    user = _user(specialties=frozenset({"soil"}))
    assert has_specialty(user, "irrigation") is False
    with pytest.raises(AuthorityRefused) as refused:
        require_specialty(user, "irrigation")
    assert refused.value.detail() == {"error": sa.SPECIALTY_REQUIRED, "specialty": "irrigation"}


def test_held_specialty_passes_and_unknown_name_never_does():
    user = _user(specialties=frozenset({"irrigation"}))
    assert has_specialty(user, " Irrigation ") is True
    require_specialty(user, "irrigation")
    assert has_specialty(user, "irrigation_plus") is False
    with pytest.raises(AuthorityRefused) as refused:
        require_specialty(user, "irrigation_plus")
    assert refused.value.code == sa.SPECIALTY_UNKNOWN


def test_inactive_user_holds_nothing():
    user = _user(specialties=frozenset({"irrigation"}), active=False)
    assert has_specialty(user, "irrigation") is False
    with pytest.raises(AuthorityRefused):
        require_specialty(user, "irrigation")


@pytest.mark.parametrize("role", list(UserRole))
def test_no_role_implies_a_specialty(role):
    user = _user(role=role, specialties=frozenset())
    assert not any(has_specialty(user, s) for s in sa.SPECIALTIES)


@pytest.mark.parametrize(
    ("decision_type", "specialty"),
    [
        # every type the repository records today (explicit map)
        ("irrigation", "irrigation"),
        ("irrigation_plan", "irrigation"),
        ("irrigation_mpc", "irrigation"),
        ("irrigation_deficit", "irrigation"),
        ("soil_execution", "soil"),
        ("crop_decision_candidate", None),
        ("crop_twin", None),
        ("remote_sensing_diagnosis_referral", None),
        ("weather_operation_plan", None),
        ("recommendation", None),
        ("other", None),
        # families for types to come (prefix, not substring)
        ("herbicide_application", "pesticides"),
        ("fungicide", "pesticides"),
        ("insecticide_spray", "pesticides"),
        ("pesticide_application", "pesticides"),
        ("spray_window", "pesticides"),
        ("fertilizer_rate", "soil"),
        ("fertiliser", "soil"),
        ("fertility_plan", "soil"),
        ("fertigation", "soil"),
        ("nutrient_plan", "soil"),
        ("water_quality_sample", "water_quality"),
        ("pump_energy_plan", "energy"),
        (" Irrigation_Plan ", "irrigation"),
    ],
)
def test_decision_type_policy(decision_type, specialty):
    assert specialty_for_decision(decision_type) == specialty


@pytest.mark.parametrize(
    "decision_type", ["drone_release", "", None, "harvest_authorize", "x_irrigation", "my_soil"]
)
def test_type_outside_the_policy_is_refused_not_free(decision_type):
    with pytest.raises(AuthorityRefused) as refused:
        specialty_for_decision(decision_type)
    assert refused.value.code == sa.SPECIALTY_POLICY_UNKNOWN_TYPE


@pytest.mark.parametrize(
    ("value", "specialty"),
    [
        ({"operation_type": "herbicide_spot"}, "pesticides"),
        ({"action_type": "fungicide"}, "pesticides"),
        ({"category": "fertilizer_topdress"}, "soil"),
        ({"operation_type": "irrigation"}, "irrigation"),
        ({"operation_type": "scouting"}, None),
        ({}, None),
        (None, None),
    ],
)
def test_generic_types_follow_the_declared_operation(value, specialty):
    assert specialty_for_decision("recommendation", value) == specialty
    assert specialty_for_decision("other", value) == specialty


def test_the_signed_identity_hook_is_accepted_by_user_id():
    class Signed:  # the shape verified_approver(request) returns: (user_id, role)
        user_id = "u-7"
        role = "agronomist"

    with pytest.raises(AuthorityRefused) as refused:
        require_distinct_approver("u-7", Signed())
    assert refused.value.code == sa.SOD_SELF_APPROVAL
    require_distinct_approver("u-6", {"user_id": "u-7", "role": "agronomist"})
    with pytest.raises(AuthorityRefused):
        require_distinct_approver("u-6", Signed(), prior_approvers=({"user_id": "u-7"},))
    assert sa.specialist_approval_problem(
        {"decision_type": "irrigation", "created_by": "u-7"}, Signed()
    ).detail() == {"error": sa.SOD_SELF_APPROVAL, "specialty": "irrigation"}


# ─── who manages specialties ─────────────────────────────────────────────────────────


def test_only_the_tenant_owner_manages_specialties():
    allowed = {r for r in UserRole if can_manage_specialties(_user(role=r))}
    assert allowed == {UserRole.OWNER}


@pytest.mark.parametrize(
    "role",
    [
        UserRole.MANAGER,
        UserRole.AGRONOMIST,
        UserRole.WORKER,
        UserRole.VIEWER,
        UserRole.PLATFORM_ADMIN,
    ],
)
def test_non_owner_grant_is_refused_before_any_database_call(role):
    actor = _user(uid="u-actor", role=role)
    with pytest.raises(AuthorityRefused) as refused:
        # conn=None: the refusal must come before the store is touched.
        asyncio.run(
            rbac.grant_specialty(None, actor, "u-other", "soil", reason="field survey 2026")
        )
    assert refused.value.code == "specialty_grant_requires_owner"


def test_owner_cannot_grant_itself():
    actor = _user(uid="u-owner", role=UserRole.OWNER)
    with pytest.raises(AuthorityRefused) as refused:
        asyncio.run(rbac.grant_specialty(None, actor, " U-OWNER ", "soil", reason="self service"))
    assert refused.value.code == "specialty_self_grant_refused"


def test_owner_grant_needs_a_known_specialty_and_a_reason():
    actor = _user(uid="u-owner", role=UserRole.OWNER)
    with pytest.raises(AuthorityRefused) as unknown:
        asyncio.run(rbac.grant_specialty(None, actor, "u-x", "astrology", reason="ten chars ok"))
    assert unknown.value.code == sa.SPECIALTY_UNKNOWN
    with pytest.raises(AuthorityRefused) as short:
        asyncio.run(rbac.grant_specialty(None, actor, "u-x", "soil", reason="short"))
    assert short.value.code == "specialty_reason_required"


# ─── transport: never a header ───────────────────────────────────────────────────────


def test_no_platform_code_reads_a_specialty_from_a_header_or_claim():
    platform = ROOT / "services" / "sahool-platform"
    pattern = re.compile(
        r"Header\([^)]*speciali|X-[A-Za-z-]*Speciali|payload\.get\(\"speciali", re.I
    )
    offenders = [
        str(p.relative_to(ROOT))
        for p in platform.rglob("*.py")
        if "/tests/" not in str(p)
        and pattern.search(p.read_text(encoding="utf-8", errors="ignore"))
    ]
    assert offenders == []


# ─── the decision review route ───────────────────────────────────────────────────────

GRANTS: dict[str, frozenset[str] | None] = {}


def _client(monkeypatch, approver: UserSchema, *, decision_type: str, created_by):
    monkeypatch.setenv(rbac.SPECIALTY_FLAG, "1")
    reviewed = []

    async def evidence(decision_id, *, tenant_id=None):
        return {
            "authoritative": True,
            "persisted": True,
            "read_only": True,
            "tenant_id": tenant_id,
            "decision_id": decision_id,
            "decision": {
                "decision_id": decision_id,
                "decision_type": decision_type,
                "created_by": created_by,
            },
        }

    async def review(decision_id, payload, *, tenant_id=None, reviewed_by=None):
        reviewed.append(reviewed_by)
        return {
            "authoritative": True,
            "persisted": True,
            "decision_id": decision_id,
            "previous_state": "pending_approval",
            "state": "approved" if payload["action"] == "approve" else "rejected",
            "tenant_id": tenant_id,
            "review_id": "r1",
            "reviewed_by": reviewed_by,
            "reviewed_at": "2026-12-23T00:00:00Z",
            "candidate_lineage_id": payload["candidate_lineage_id"],
            "decision_value_digest": payload["decision_value_digest"],
        }

    async def held(user, approver):  # the server-side grant read (v317, by JWT sub)
        return GRANTS.get(approver.user_id)

    monkeypatch.setattr(facade, "get_decision_agronomic_evidence", evidence)
    monkeypatch.setattr(routes, "ds_review_decision", review)
    monkeypatch.setattr(rbac, "_held_specialties", held)
    app = FastAPI()
    app.include_router(routes.router)
    for route in routes.router.routes:
        for dependency in route.dependant.dependencies:
            if dependency.name == "user":
                app.dependency_overrides[dependency.call] = lambda: approver
    return TestClient(app), reviewed


def _approve(client, action="approve", headers=None):
    return client.post(
        "/api/v1/decisions/dec_1/review",
        json={
            "action": action,
            "candidate_lineage_id": "lin_1",
            "decision_value_digest": "a" * 64,
            "idempotency_key": "k1",
            "policy_version": "p1",
        },
        headers=headers or {},
    )


def test_specialist_approval_passes_for_an_independent_holder(monkeypatch):
    GRANTS.clear()
    GRANTS["u-approver"] = frozenset({"irrigation"})
    client, reviewed = _client(
        monkeypatch, _user(), decision_type="irrigation_plan", created_by="u-recommender"
    )
    response = _approve(client)
    assert response.status_code == 200, response.text
    assert reviewed == ["u-approver"]


def test_self_approval_of_a_specialist_decision_is_refused(monkeypatch):
    GRANTS.clear()
    GRANTS["u-approver"] = frozenset({"irrigation"})
    client, reviewed = _client(
        monkeypatch, _user(), decision_type="irrigation", created_by="U-Approver"
    )
    response = _approve(client)
    assert response.status_code == 403
    assert response.json()["detail"]["error"] == sa.SOD_SELF_APPROVAL
    assert reviewed == []


def test_unknown_creator_is_refused(monkeypatch):
    GRANTS.clear()
    GRANTS["u-approver"] = frozenset({"irrigation"})
    client, reviewed = _client(monkeypatch, _user(), decision_type="irrigation", created_by=None)
    assert _approve(client).json()["detail"]["error"] == sa.SOD_RECORDER_UNKNOWN
    assert reviewed == []


def test_missing_specialty_is_refused(monkeypatch):
    GRANTS.clear()
    GRANTS["u-approver"] = frozenset({"soil"})
    client, reviewed = _client(monkeypatch, _user(), decision_type="irrigation", created_by="u-r")
    response = _approve(client)
    assert response.status_code == 403
    assert response.json()["detail"] == {"error": sa.SPECIALTY_REQUIRED, "specialty": "irrigation"}
    assert reviewed == []


def test_unloaded_grants_are_refused(monkeypatch):
    GRANTS.clear()  # load returns None: v317 absent
    client, reviewed = _client(monkeypatch, _user(), decision_type="irrigation", created_by="u-r")
    assert _approve(client).json()["detail"]["error"] == sa.SPECIALTY_NOT_LOADED
    assert reviewed == []


@pytest.mark.parametrize(
    "header", ["X-User-Specialties", "X-Specialty", "X-User-Specialty", "X-Specialties"]
)
def test_a_client_specialty_header_is_not_honoured(monkeypatch, header):
    GRANTS.clear()
    GRANTS["u-approver"] = frozenset()
    client, reviewed = _client(monkeypatch, _user(), decision_type="irrigation", created_by="u-r")
    response = _approve(client, headers={header: "irrigation"})
    assert response.status_code == 403
    assert reviewed == []


def test_type_without_a_specialty_is_left_to_decision_service(monkeypatch):
    GRANTS.clear()
    client, reviewed = _client(
        monkeypatch, _user(), decision_type="recommendation", created_by="u-approver"
    )
    # decision-service keeps its own separation of duties (and single-operator exception).
    assert _approve(client).status_code == 200
    assert reviewed == ["u-approver"]


def test_reject_needs_no_specialty(monkeypatch):
    GRANTS.clear()
    client, reviewed = _client(monkeypatch, _user(), decision_type="irrigation", created_by="u-a")
    response = client.post(
        "/api/v1/decisions/dec_1/review",
        json={
            "action": "reject",
            "candidate_lineage_id": "lin_1",
            "decision_value_digest": "a" * 64,
            "idempotency_key": "k1",
            "policy_version": "p1",
        },
    )
    assert response.status_code == 200, response.text


def test_enforcement_off_reads_nothing_extra(monkeypatch):
    GRANTS.clear()
    client, reviewed = _client(monkeypatch, _user(), decision_type="irrigation", created_by=None)
    monkeypatch.setenv(rbac.SPECIALTY_FLAG, "0")

    async def must_not_read(*args, **kwargs):
        raise AssertionError("enforcement off must not read the candidate")

    monkeypatch.setattr(facade, "get_decision_agronomic_evidence", must_not_read)
    assert _approve(client).status_code == 200


_CANDIDATE = {"decision_id": "dec_1", "decision_type": "irrigation", "created_by": "u-r"}


@pytest.mark.parametrize(
    ("wrong", "status"),
    [
        ({}, 200),  # the control: this very read, with nothing wrong, is approved
        ({"authoritative": False}, 503),
        ({"authoritative": None}, 503),
        ({"tenant_id": "someone-else"}, 503),
        ({"decision_id": "dec_2"}, 503),
        ({"decision": None}, 503),
        ({"decision": {**_CANDIDATE, "decision_id": "dec_2"}}, 503),
    ],
)
def test_non_authoritative_candidate_read_fails_closed(monkeypatch, wrong, status):
    GRANTS.clear()
    GRANTS["u-approver"] = frozenset({"irrigation"})
    client, reviewed = _client(monkeypatch, _user(), decision_type="irrigation", created_by="u-r")

    async def read(decision_id, *, tenant_id=None):
        candidate = {"tenant_id": tenant_id, "decision_id": decision_id, "decision": _CANDIDATE}
        return {"authoritative": True, **candidate, **wrong}

    monkeypatch.setattr(facade, "get_decision_agronomic_evidence", read)
    response = _approve(client)
    assert response.status_code == status, response.text
    if status == 503:
        assert "non-authoritative candidate read" in response.json()["detail"]
    assert reviewed == (["u-approver"] if status == 200 else [])


def test_platform_route_refuses_a_type_outside_the_policy(monkeypatch):
    GRANTS.clear()
    GRANTS["u-approver"] = frozenset(sa.SPECIALTIES)
    client, reviewed = _client(
        monkeypatch, _user(), decision_type="drone_release", created_by="u-r"
    )
    response = _approve(client)
    assert response.status_code == 403
    assert response.json()["detail"]["error"] == sa.SPECIALTY_POLICY_UNKNOWN_TYPE
    assert reviewed == []


def test_the_candidate_is_read_once_for_both_checks_and_never_with_both_switches_off(monkeypatch):
    """The specialty and an automatic run's evidence (ADR-0060) come from one read of the owner."""
    from api import irrigation_state_guard

    from shared.automatic_irrigation_run import SOURCE_KEY

    GRANTS.clear()
    GRANTS["u-approver"] = frozenset({"irrigation"})
    client, reviewed = _client(monkeypatch, _user(), decision_type="irrigation", created_by="u-r")
    reads, checked = [], []
    state = {"review_state": "pending_approval", "field_id": "f"}

    async def read(decision_id, *, tenant_id=None):
        reads.append(decision_id)
        decision = {**_CANDIDATE, **state, "decision_value": {SOURCE_KEY: {"field_id": "f"}}}
        candidate = {"tenant_id": tenant_id, "decision_id": decision_id, "decision": decision}
        return {"authoritative": True, **candidate}

    async def changed(_connect, _source, **where):
        checked.append(where)
        return ["flow_evidence"]

    monkeypatch.setattr(facade, "get_decision_agronomic_evidence", read)
    monkeypatch.setattr(irrigation_state_guard, "changed_run_evidence", changed)
    refused = {"error": "automatic_run_evidence_not_in_force", "changed": ["flow_evidence"]}
    for specialty, automatic, status, count in (
        ("1", "1", 409, 1),
        ("0", "1", 409, 1),
        ("1", "0", 200, 1),
        ("0", "0", 200, 0),
    ):
        reads.clear()
        checked.clear()
        monkeypatch.setenv(rbac.SPECIALTY_FLAG, specialty)
        monkeypatch.setenv("AUTOMATIC_IRRIGATION_RUN_ENABLED", automatic)
        answer = _approve(client)
        assert (answer.status_code, len(reads)) == (status, count), answer.text
        assert len(checked) == int(status == 409)
        assert status == 200 or answer.json()["detail"] == refused
    # Turning it down, and an approval sent again after it was given, need no evidence.
    monkeypatch.setenv("AUTOMATIC_IRRIGATION_RUN_ENABLED", "1")
    checked.clear()
    assert _approve(client, action="reject").status_code == 200
    state["review_state"] = "approved"
    assert _approve(client).status_code == 200
    assert checked == []
    assert len(reviewed) == 4
