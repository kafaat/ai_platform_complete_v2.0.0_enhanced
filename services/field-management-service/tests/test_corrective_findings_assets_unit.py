"""Corrective findings, asset register and as-built (v320, ADR-0057) — what needs no database.

The rules themselves live in v320's triggers and are measured on PostgreSQL by
tests_v9/test_corrective_findings_assets_live_pg.py. Here: the request shapes, the finding as each
caller sees it, replay identity, the design comparison, geometry, and the refusal map.
"""

from __future__ import annotations

import re
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID, uuid4

import pytest

pytestmark = pytest.mark.unit

SERVICE_DIR = Path(__file__).resolve().parents[1]
ROOT = SERVICE_DIR.parents[1]
if str(SERVICE_DIR) not in sys.path:
    sys.path.append(str(SERVICE_DIR))

pytest.importorskip("fastapi")

import fm_as_built  # noqa: E402
import fm_corrective_findings as findings  # noqa: E402
import fm_farm_assets as assets  # noqa: E402
import fm_farm_scope  # noqa: E402
from fastapi import HTTPException  # noqa: E402
from fm_gateway import Caller  # noqa: E402
from pydantic import ValidationError  # noqa: E402

TENANT = "11111111-1111-4111-8111-111111111111"
NOW = datetime(2026, 12, 24, 8, tzinfo=UTC)
DUE = NOW + timedelta(days=3)
MIGRATION = (ROOT / "migrations/v320_corrective_findings_assets_as_built.sql").read_text(
    encoding="utf-8"
)


def caller(role="manager", user="7"):
    return Caller(TENANT, user, role)


def raise_body(**over):
    return {
        "client_operation_id": str(uuid4()),
        "source_task_id": str(uuid4()),
        "source_evidence_version": 1,
        "severity": "major",
        "title": "Valve leaks",
        "note": "Seen at the joint",
        "owner_user_id": 9,
        "due_at": DUE.isoformat(),
    } | over


def action(**over):
    return {"expected_revision": 1, "action": "reopen", "note": "n"} | over


# ── requests ────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "body",
    [
        raise_body(standard_ref="FAO-29@1985"),
        raise_body(clause_id="T1.boron"),
        raise_body(standard_ref="FAO-29", clause_id="T1.boron"),
        raise_body(title="   "),
        raise_body(severity="huge"),
        raise_body(due_at="2026-12-27T08:00:00"),
        raise_body(equipment_id="eqp_1"),  # read from the evidence, never declared here
    ],
)
def test_a_raise_that_is_incomplete_or_claims_too_much_is_refused(body):
    with pytest.raises(ValidationError):
        findings.FindingRaise.model_validate(body)


def test_every_standard_and_clause_of_the_registry_can_be_named():
    soil = str(ROOT / "services" / "soil-service")
    sys.path.insert(0, soil)
    try:
        import standards_registry
    finally:
        sys.path.remove(soil)
    registry, _ = standards_registry.catalog_registry()
    known = [s for key in registry.standards for s in registry.versions(_standard_id(key))]
    pairs = {(s.ref, c.clause_id) for s in known for c in s.clauses}
    assert pairs
    # Catalogue entries hold no evaluable clause; their reference must still be accepted.
    pairs |= {(s.ref, "5.1") for s in known}
    for ref, clause in pairs:
        findings.FindingRaise.model_validate(raise_body(standard_ref=ref, clause_id=clause))


def _standard_id(key):
    return key[0] if isinstance(key, tuple) else key.split("@")[0]


@pytest.mark.parametrize(
    "body",
    [
        action(action="plan"),
        action(action="plan", owner_user_id=9),
        action(action="complete", owner_user_id=9, due_at=DUE.isoformat()),
        action(action="close"),
        action(action="close", evidence_task_id=str(uuid4())),
        action(action="reopen", evidence_task_id=str(uuid4()), evidence_version=2),
        action(action="reopen", maintenance_id="mnt_1"),
        action(action="raise"),
        action(expected_revision=0),
    ],
)
def test_an_action_names_exactly_what_it_needs(body):
    with pytest.raises(ValidationError):
        findings.FindingAction.model_validate(body)


def test_the_same_request_has_one_digest_and_another_does_not():
    req = findings.FindingRaise.model_validate(raise_body())
    again = req.model_copy(update={"client_operation_id": uuid4()})
    shifted = req.model_copy(update={"due_at": req.due_at.astimezone(tz=None)})
    base = findings.request_digest("f1", caller(), req)
    assert findings.request_digest("f1", caller(), again) == base
    assert findings.request_digest("f1", caller(), shifted) == base
    assert findings.request_digest("f2", caller(), req) != base
    assert findings.request_digest("f1", caller(user="8"), req) != base
    other = req.model_copy(update={"severity": "minor"})
    assert findings.request_digest("f1", caller(), other) != base


# ── the finding as a caller sees it ─────────────────────────────────────────


def event(revision, name, state, actor="7", owner="9", due=DUE, **over):
    return {
        "revision": revision,
        "action": name,
        "state": state,
        "owner_user_id": owner,
        "due_at": due,
        "actor": actor,
        "note": "n",
        "maintenance_id": None,
        "evidence_task_id": None,
        "evidence_version": None,
        "occurred_at": NOW,
    } | over


HEADER = {"finding_id": "x", "clause_id": None, "request_digest": "d", "client_operation_id": "c"}


def seen(events, who, now=NOW):
    return findings.view(HEADER, events, who, now)


def test_each_state_offers_only_what_the_caller_may_do():
    opened = [event(1, "raise", "open")]
    planned = [*opened, event(2, "plan", "action_planned")]
    done = [*planned, event(3, "complete", "action_done", actor="9")]
    closed = [*done, event(4, "close", "closed", actor="5")]
    reopened = [*done, event(4, "reopen", "reopened", actor="5")]
    manager, reviewer = caller(), caller("agronomist", "5")
    owner, worker = caller("worker", "9"), caller("worker", "8")
    assert seen(opened, manager)["allowed_actions"] == ["plan"]
    assert seen(opened, reviewer)["allowed_actions"] == []
    assert seen(planned, owner)["allowed_actions"] == ["complete"]
    assert seen(planned, worker)["allowed_actions"] == []
    assert seen(done, reviewer)["allowed_actions"] == ["close", "reopen"]
    # The person who did the action never verifies it, whatever their role.
    assert seen(done, caller("owner", "9"))["allowed_actions"] == ["reopen"]
    assert seen(closed, reviewer)["allowed_actions"] == ["reopen"]
    assert seen(reopened, manager)["allowed_actions"] == ["plan"]


def test_overdue_is_about_open_findings_only_and_ids_of_the_request_stay_inside():
    late = DUE + timedelta(seconds=1)
    opened = [event(1, "raise", "open")]
    assert seen(opened, caller())["overdue"] is False
    assert seen(opened, caller(), late)["overdue"] is True
    assert seen([*opened, event(2, "close", "closed")], caller(), late)["overdue"] is False
    assert "request_digest" not in seen(opened, caller())
    assert "clause_basis" not in seen(opened, caller())
    named = findings.view(HEADER | {"clause_id": "T1.boron"}, opened, caller(), NOW)
    assert named["clause_basis"] == "declared_not_checked"


def test_the_transition_table_is_the_databases():
    """NEXT_ACTIONS is what the caller is offered; v320's guard is what is enforced."""
    states = {"raise": "open", "plan": "action_planned", "complete": "action_done"}
    states |= {"close": "closed", "reopen": "reopened"}
    offered = {(state, name) for state, names in findings.NEXT_ACTIONS.items() for name in names}
    enforced = set()
    for name, prior in re.findall(
        r"WHEN '(\w+)' THEN v_prior\.action (IN \([^)]*\)|= '\w+')", MIGRATION
    ):
        enforced |= {(states[p], name) for p in re.findall(r"'(\w+)'", prior)}
    assert offered == enforced
    for name, state in states.items():
        assert f"WHEN '{name}' THEN '{state}'" in MIGRATION or f"ELSE '{state}'" in MIGRATION


def test_a_replayed_action_is_recognised_only_when_nothing_differs():
    req = findings.FindingAction.model_validate(
        action(action="plan", owner_user_id=9, due_at=DUE.isoformat())
    )
    stored = event(2, "plan", "action_planned")
    assert findings.same_event(stored, req, caller())
    assert not findings.same_event(stored, req, caller(user="8"))
    for change in ({"note": "x"}, {"owner_user_id": "8"}, {"maintenance_id": "m"}):
        assert not findings.same_event(stored | change, req, caller()), change
    assert not findings.same_event(stored | {"due_at": NOW}, req, caller())


# ── refusals ────────────────────────────────────────────────────────────────


class Refused(Exception):
    def __init__(self, sqlstate, message=""):
        super().__init__(message)
        self.sqlstate, self.message = sqlstate, message


def test_database_refusals_keep_their_code_and_anything_else_is_503():
    def answer(*args):
        err = fm_farm_scope.db_refusal(Refused(*args))
        return err.status_code, err.detail

    assert answer("SH030", "self_verification_refused") == (403, "self_verification_refused")
    assert answer("SH030", "finding_revision_conflict") == (409, "finding_revision_conflict")
    assert answer("23503", "fk") == (422, "reference_not_found")
    assert answer("42P01", 'relation "x" does not exist') == (
        503,
        "field_management_store_unavailable",
    )
    assert fm_farm_scope.db_refusal(OSError("down")).status_code == 503


def test_every_mapped_refusal_is_one_the_migration_raises():
    raised = set(re.findall(r"RAISE EXCEPTION '(\w+)' USING ERRCODE = 'SH030'", MIGRATION))
    assert set(fm_farm_scope._REFUSAL_STATUS) <= raised


# ── geometry and assets ─────────────────────────────────────────────────────

SQUARE = [[44.0, 15.0], [44.1, 15.0], [44.1, 15.1], [44.0, 15.0]]


@pytest.mark.parametrize(
    ("kind", "coordinates"),
    [
        ("Point", [44.2]),
        ("Point", [44.2, 95.0]),
        ("Point", [15.3, float("nan")]),
        ("Point", [True, 1]),
        ("Point", "44,15"),
        ("LineString", [[44.0, 15.0]]),
        ("LineString", [44.0, 15.0]),
        ("Polygon", [SQUARE[:3]]),
        ("Polygon", [[*SQUARE[:3], [44.0, 15.01]]]),
        ("Polygon", []),
        ("LineString", [[44.0, 15.0]] * (fm_as_built.MAX_POSITIONS + 1)),
    ],
)
def test_a_malformed_geometry_is_refused(kind, coordinates):
    with pytest.raises(ValidationError):
        fm_as_built.Geometry(type=kind, coordinates=coordinates)


def test_geometry_types_follow_the_asset_kind():
    point = fm_as_built.Geometry(type="Point", coordinates=[44.2, 15.3])
    area = fm_as_built.Geometry(type="Polygon", coordinates=[SQUARE])
    assets.check_geometry_kind("well", point)
    assets.check_geometry_kind("tank", area)
    assets.check_geometry_kind("road", None)
    for kind, geometry in (("road", point), ("well", area)):
        with pytest.raises(HTTPException) as err:
            assets.check_geometry_kind(kind, geometry)
        assert err.value.status_code == 422
    kinds = set(
        re.search(r"kind text NOT NULL CHECK \(kind IN\s*\(([^)]*)\)", MIGRATION)[1].split()
    )
    assert {k.strip("',") for k in kinds} == set(fm_as_built.GEOMETRY_OF_KIND)


def test_a_revision_names_every_field_so_nothing_is_cleared_by_omission():
    full = {
        "expected_revision": 1,
        "name": "Well 1",
        "status": "in_service",
        "parent_asset_id": None,
        "geometry": None,
        "reason": "moved",
    }
    assets.AssetRevision.model_validate(full)
    for key in full:
        with pytest.raises(ValidationError):
            assets.AssetRevision.model_validate({k: v for k, v in full.items() if k != key})


def test_a_reference_is_an_existing_row_id_of_its_type():
    node = str(uuid4())
    assert assets.Reference(type="equipment", id="eqp_1").stored() == "eqp_1"
    assert assets.Reference(type="hydraulic_node", id=node).stored() == UUID(node)
    with pytest.raises(ValidationError):
        assets.Reference(type="well", id="eqp_1")
    for column, sql in assets.REFERENCES.values():
        assert f"    {column} " in MIGRATION
        assert "tenant_id=$1::uuid" in sql


# ── as-built against the design ─────────────────────────────────────────────


def measure(**values):
    return {k: fm_as_built.Measurement(value=v) for k, v in values.items()}


DESIGN = {
    "name": "Pivot 1",
    "manufacturer": "Acme",
    "design_flow_lps": 30.0,
    "length_m": 400,
    "elevation_change_m": 0.0,
    "supply_voltage_v": None,
}


def rows(design, measurements, geometry=None, registered=None):
    return {r["key"]: r for r in fm_as_built.compare(design, measurements, geometry, registered)}


def test_missing_values_stay_unknown_and_differences_are_shown():
    found = rows(
        DESIGN,
        measure(
            design_flow_lps=27.0,
            elevation_change_m=1.5,
            supply_voltage_v=380,
            manufacturer="Other",
        )
        | {"pipe_wall_mm": fm_as_built.Measurement(value=4, unit="mm")},
    )
    assert found["length_m"] == {
        "key": "length_m",
        "design": 400,
        "as_built": None,
        "status": "as_built_unknown",
    }
    flow = found["design_flow_lps"]
    assert (flow["status"], flow["difference"], flow["difference_pct"]) == ("differs", -3.0, -10.0)
    # A design of zero has no percentage; the absolute difference is still there.
    assert found["elevation_change_m"]["difference"] == 1.5
    assert found["elevation_change_m"]["difference_pct"] is None
    assert found["supply_voltage_v"]["status"] == "design_unknown"
    assert found["manufacturer"]["status"] == "differs"
    assert found["pipe_wall_mm"]["status"] == "not_in_design"
    assert found["geometry"]["status"] == "as_built_unknown"
    assert "name" not in found


def test_equal_values_match_and_an_explicit_null_is_unknown():
    found = rows(DESIGN, measure(length_m=400.0, design_flow_lps=None, manufacturer="Acme"))
    assert found["length_m"]["status"] == found["manufacturer"]["status"] == "matches"
    assert found["design_flow_lps"]["status"] == "as_built_unknown"


def test_a_measured_point_reports_its_offset_from_the_register():
    here = {"type": "Point", "coordinates": [44.2, 15.3]}
    there = {"type": "Point", "coordinates": [44.2, 15.301]}
    assert rows(None, {}, here, None)["geometry"]["status"] == "register_unknown"
    assert rows(None, {}, here, here)["geometry"]["status"] == "matches"
    moved = rows(None, {}, there, here)["geometry"]
    assert moved["status"] == "differs"
    assert moved["offset_m"] == pytest.approx(111.2, abs=0.1)


def test_a_design_key_fixes_the_unit_and_any_other_number_must_state_one():
    m = fm_as_built.Measurement
    given = {
        "design_flow_lps": m(value=30, unit="l/min"),
        "length_m": m(value=400),
        "depth_m": m(value=9),
        "wall_mm": m(value=4, unit="mm"),
        "material": m(value="PVC"),
    }
    assert fm_as_built.unit_errors(DESIGN, given) == ["depth_m", "design_flow_lps"]


def test_measured_values_are_finite_numbers_text_or_null():
    for bad in (float("inf"), float("nan"), True, [1], ""):
        with pytest.raises(ValidationError):
            fm_as_built.Measurement(value=bad)


def test_an_as_built_record_holds_something():
    evidence = {"field_id": "f1", "task_id": str(uuid4()), "version": 1}
    with pytest.raises(ValidationError):
        assets.AsBuilt.model_validate({"expected_version": 0, "design": None, "evidence": evidence})


def test_the_routes_are_mounted_under_the_gateway_prefix():
    paths = {r.path for r in (*findings.router.routes, *assets.router.routes)}
    assert paths == {
        "/internal/field-tasks/fields/{field_id}/corrective-findings",
        "/internal/field-tasks/fields/{field_id}/corrective-findings/{finding_id}",
        "/internal/field-tasks/fields/{field_id}/corrective-findings/{finding_id}/actions",
        "/internal/field-tasks/farms/{farm_id}/assets",
        "/internal/field-tasks/farms/{farm_id}/assets/{asset_id}",
        "/internal/field-tasks/farms/{farm_id}/assets/{asset_id}/revisions",
        "/internal/field-tasks/farms/{farm_id}/assets/{asset_id}/as-built",
    }
