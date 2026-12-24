"""Corrective findings: a non-conformance from inspection to verified closure (v320, ADR-0057).

nginx maps ``/api/v1/field-tasks/...`` here (fm_gateway.py). A finding is raised from an inspection
evidence version that a reviewer approved and that is still the current one. Then:

    open -> plan -> action_planned -> complete -> action_done -> close -> closed
                                                              \\-> reopen -> reopened -> plan ...

Who may do what: a reviewer (``inspection:review``) raises, closes and reopens; a manager
(``field:edit``) plans, which names the owner and the due date; only that owner completes. The
person who completed the action, in any round, cannot close it, and closing names inspection
evidence recorded after the completion and approved by someone other than them. v320's triggers
hold these rules for every writer; this module checks the request and maps the refusals.

Work on equipment stays the platform's maintenance record (``POST /api/v1/equipment/{id}/
maintenance``, v23/v295): a finding on equipment, named by the evidence or by the asset, completes
only with a done record of it. After a reopen the record must be a new one.

The clause is what the person declared: soil-service owns the standards registry and nothing here
resolves a clause, so every answer says ``clause_basis: declared_not_checked``.
"""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query
from fm_farm_scope import account_role, db_refusal, require_field
from fm_gateway import (
    FIELD_EDIT,
    FIELD_VIEW,
    INSPECTION_REVIEW,
    OBSERVATION_RECORD,
    ROLE_PERMISSIONS,
    Caller,
    caller_connection,
    caller_dependency,
    require,
)
from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    model_validator,
)

router = APIRouter(prefix="/internal/field-tasks")

State = Literal["open", "action_planned", "action_done", "closed", "reopened"]
UserId = Annotated[int, Field(gt=0, le=2147483647)]
Note = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=4000)]

ACTION_PERMISSION = {
    "plan": FIELD_EDIT,
    "complete": OBSERVATION_RECORD,
    "close": INSPECTION_REVIEW,
    "reopen": INSPECTION_REVIEW,
}
# The actions each state accepts; v320's corrective_finding_event_guard holds the same table.
NEXT_ACTIONS: dict[str, tuple[str, ...]] = {
    "open": ("plan",),
    "action_planned": ("plan", "complete"),
    "action_done": ("close", "reopen"),
    "closed": ("reopen",),
    "reopened": ("plan",),
}


# ── requests ────────────────────────────────────────────────────────────────


class FindingRaise(BaseModel):
    model_config = ConfigDict(extra="forbid")
    client_operation_id: UUID
    source_task_id: UUID
    source_evidence_version: int = Field(gt=0, le=2147483647)
    severity: Literal["critical", "major", "minor"]
    title: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
    note: Note
    owner_user_id: UserId
    due_at: AwareDatetime
    asset_id: UUID | None = None
    # ``standard_id@version`` and the clause id, as soil-service's registry writes them.
    standard_ref: str | None = Field(default=None, pattern=r"^[^\s@][^@]{0,99}@[^\s@]{1,59}$")
    clause_id: str | None = Field(default=None, pattern=r"^\S{1,120}$")

    @model_validator(mode="after")
    def _clause_pair(self):
        if (self.standard_ref is None) != (self.clause_id is None):
            raise ValueError("a clause names its standard and version, and a standard its clause")
        return self


class FindingAction(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_revision: int = Field(ge=1, le=2147483646)
    action: Literal["plan", "complete", "close", "reopen"]
    note: Note
    owner_user_id: UserId | None = None
    due_at: AwareDatetime | None = None
    maintenance_id: str | None = Field(default=None, pattern=r"^[A-Za-z0-9_-]{1,50}$")
    evidence_task_id: UUID | None = None
    evidence_version: int | None = Field(default=None, gt=0, le=2147483647)

    @model_validator(mode="after")
    def _shape(self):
        planned = (self.owner_user_id is not None, self.due_at is not None)
        evidence = (self.evidence_task_id is not None, self.evidence_version is not None)
        if planned != ((self.action == "plan"),) * 2:
            raise ValueError("a plan, and only a plan, names the action's owner and due date")
        if evidence != ((self.action == "close"),) * 2:
            raise ValueError("a close, and only a close, names the new inspection evidence")
        if self.maintenance_id is not None and self.action not in ("plan", "complete"):
            raise ValueError("a maintenance record is named by a plan or a completion")
        return self


def request_digest(field_id: str, caller: Caller, req: FindingRaise) -> str:
    """What a repeated client_operation_id must repeat to be the same request."""
    body = req.model_dump(mode="json", exclude={"client_operation_id"})
    body |= {"field_id": field_id, "actor": caller.user_id, "due_at": _utc(req.due_at)}
    return hashlib.sha256(json.dumps(body, sort_keys=True).encode("utf-8")).hexdigest()


def _utc(value: datetime) -> str:
    return value.astimezone(UTC).isoformat()


# ── the finding as the caller sees it (pure) ────────────────────────────────


def allowed_actions(state: str, owner_user_id: str, done_by: set[str], caller: Caller):
    """What this caller may try next. A close still needs its evidence, a completion its record."""
    return [
        action
        for action in NEXT_ACTIONS[state]
        if caller.can(ACTION_PERMISSION[action])
        and not (action == "complete" and caller.user_id != owner_user_id)
        and not (action == "close" and caller.user_id in done_by)
    ]


def view(finding: dict, events: list[dict], caller: Caller, now: datetime | None = None) -> dict:
    last = events[-1]
    done_by = {e["actor"] for e in events if e["action"] == "complete"}
    return _header(finding) | {
        "state": last["state"],
        "revision": last["revision"],
        "owner_user_id": last["owner_user_id"],
        "due_at": last["due_at"],
        "overdue": last["state"] != "closed" and last["due_at"] < (now or datetime.now(UTC)),
        "allowed_actions": allowed_actions(last["state"], last["owner_user_id"], done_by, caller),
        "events": events,
    }


def _header(finding: dict) -> dict:
    row = {k: v for k, v in finding.items() if k not in ("request_digest", "client_operation_id")}
    if row["clause_id"] is not None:
        row["clause_basis"] = "declared_not_checked"
    return row


def same_event(event: dict, req: FindingAction, caller: Caller) -> bool:
    """Whether a stored event is this request, sent again by the same person."""
    planned = req.action != "plan" or (
        event["owner_user_id"] == str(req.owner_user_id) and event["due_at"] == req.due_at
    )
    return planned and (
        event["actor"],
        event["action"],
        event["note"],
        event["maintenance_id"],
        event["evidence_task_id"],
        event["evidence_version"],
    ) == (
        caller.user_id,
        req.action,
        req.note,
        req.maintenance_id,
        req.evidence_task_id,
        req.evidence_version,
    )


# ── store ───────────────────────────────────────────────────────────────────

_FINDING_COLUMNS = (
    "finding_id, field_id, farm_id, source_task_id, source_evidence_version, "
    "source_evidence_digest, equipment_id, asset_id, standard_ref, clause_id, severity, title, "
    "raised_by, raised_at"
)


async def _lock(conn, name: str) -> None:
    """One writer per finding: a second one reads what the first committed, then decides."""
    await conn.execute("SELECT pg_advisory_xact_lock(hashtextextended($1, 0))", name)


async def _load(conn, caller: Caller, field_id: str, finding_id: UUID):
    row = await conn.fetchrow(
        f"SELECT {_FINDING_COLUMNS} FROM corrective_findings "
        "WHERE tenant_id=$1::uuid AND field_id=$2 AND finding_id=$3",
        caller.tenant_id,
        field_id,
        finding_id,
    )
    if row is None:
        raise HTTPException(404, "finding_not_found")
    events = await conn.fetch(
        "SELECT revision, action, state, owner_user_id, due_at, actor, note, maintenance_id, "
        "evidence_task_id, evidence_version, evidence_digest, occurred_at "
        "FROM corrective_finding_events "
        "WHERE tenant_id=$1::uuid AND field_id=$2 AND finding_id=$3 ORDER BY revision",
        caller.tenant_id,
        field_id,
        finding_id,
    )
    return dict(row), [dict(e) for e in events]


async def _with_maintenance(conn, caller: Caller, body: dict) -> dict:
    """The named maintenance record as the platform stores it now, never a copy kept here."""
    named = next(
        (e["maintenance_id"] for e in reversed(body["events"]) if e["maintenance_id"]), None
    )
    row = named and await conn.fetchrow(
        "SELECT maintenance_id, kind, status, scheduled_date, performed_date "
        "FROM equipment_maintenance WHERE tenant_id=$1::uuid AND maintenance_id=$2",
        caller.tenant_id,
        named,
    )
    return body | {"maintenance": dict(row) if row else None}


async def _evidence_digest(conn, caller: Caller, field_id: str, task_id, version: int):
    row = await conn.fetchrow(
        "SELECT digest, equipment_id FROM inspection_evidence_versions "
        "WHERE tenant_id=$1::uuid AND field_id=$2 AND task_id=$3 AND version=$4",
        caller.tenant_id,
        field_id,
        task_id,
        version,
    )
    if row is None:
        raise HTTPException(404, "inspection_evidence_not_found")
    return row


async def _require_owner_account(conn, caller: Caller, owner_user_id: int, due_at) -> None:
    role = await account_role(conn, caller, str(owner_user_id))
    if OBSERVATION_RECORD not in ROLE_PERMISSIONS.get(role, frozenset()):
        raise HTTPException(422, "action_owner_not_available")
    if due_at <= datetime.now(UTC):
        raise HTTPException(422, "due_date_not_in_the_future")


_INSERT_EVENT = """INSERT INTO corrective_finding_events
    (tenant_id, field_id, finding_id, revision, action, owner_user_id, due_at, actor, note,
     maintenance_id, evidence_task_id, evidence_version, evidence_digest)
    VALUES ($1::uuid,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13)"""


async def _raise(conn, caller: Caller, field_id: str, req: FindingRaise) -> dict:
    farm_id = await require_field(conn, caller, field_id, write=True)
    digest = request_digest(field_id, caller, req)
    await _lock(conn, f"corrective-raise:{caller.tenant_id}:{req.client_operation_id}")
    prior = await conn.fetchrow(
        "SELECT finding_id, field_id, request_digest FROM corrective_findings "
        "WHERE tenant_id=$1::uuid AND client_operation_id=$2",
        caller.tenant_id,
        req.client_operation_id,
    )
    if prior is not None:
        if str(prior["request_digest"]) != digest:
            raise HTTPException(409, "client_operation_id_reused_with_another_request")
        return view(*await _load(conn, caller, field_id, prior["finding_id"]), caller)
    evidence = await _evidence_digest(
        conn, caller, field_id, req.source_task_id, req.source_evidence_version
    )
    await _require_owner_account(conn, caller, req.owner_user_id, req.due_at)
    equipment_id = evidence["equipment_id"] or await conn.fetchval(
        "SELECT equipment_id FROM farm_assets WHERE tenant_id=$1::uuid AND asset_id=$2",
        caller.tenant_id,
        req.asset_id,
    )
    finding_id = await conn.fetchval(
        """INSERT INTO corrective_findings
            (tenant_id, field_id, farm_id, source_task_id, source_evidence_version,
             source_evidence_digest, equipment_id, asset_id, standard_ref, clause_id, severity,
             title, client_operation_id, request_digest, raised_by)
           VALUES ($1::uuid,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13,$14,$15)
           RETURNING finding_id""",
        caller.tenant_id,
        field_id,
        farm_id,
        req.source_task_id,
        req.source_evidence_version,
        evidence["digest"],
        equipment_id,
        req.asset_id,
        req.standard_ref,
        req.clause_id,
        req.severity,
        req.title,
        req.client_operation_id,
        digest,
        caller.user_id,
    )
    await conn.execute(
        _INSERT_EVENT,
        caller.tenant_id,
        field_id,
        finding_id,
        1,
        "raise",
        str(req.owner_user_id),
        req.due_at,
        caller.user_id,
        req.note,
        None,
        None,
        None,
        None,
    )
    return view(*await _load(conn, caller, field_id, finding_id), caller)


async def _act(conn, caller: Caller, field_id: str, finding_id: UUID, req: FindingAction) -> dict:
    await require_field(conn, caller, field_id, write=True)
    await _lock(conn, f"corrective-finding:{caller.tenant_id}:{finding_id}")
    finding, events = await _load(conn, caller, field_id, finding_id)
    if req.expected_revision != len(events):
        # A revision names one command slot: the same command again answers the current state.
        if req.expected_revision < len(events) and same_event(
            events[req.expected_revision], req, caller
        ):
            return view(finding, events, caller)
        raise HTTPException(409, "finding_revision_conflict")
    last = events[-1]
    if req.action == "plan":
        await _require_owner_account(conn, caller, req.owner_user_id, req.due_at)
    evidence = (
        await _evidence_digest(conn, caller, field_id, req.evidence_task_id, req.evidence_version)
        if req.action == "close"
        else None
    )
    await conn.execute(
        _INSERT_EVENT,
        caller.tenant_id,
        field_id,
        finding_id,
        last["revision"] + 1,
        req.action,
        str(req.owner_user_id) if req.action == "plan" else last["owner_user_id"],
        req.due_at if req.action == "plan" else last["due_at"],
        caller.user_id,
        req.note,
        req.maintenance_id,
        req.evidence_task_id,
        req.evidence_version,
        evidence and evidence["digest"],
    )
    return view(*await _load(conn, caller, field_id, finding_id), caller)


# ── routes ──────────────────────────────────────────────────────────────────


@router.post("/fields/{field_id}/corrective-findings")
async def raise_finding(
    field_id: str,
    req: FindingRaise,
    caller: Caller = Depends(caller_dependency(INSPECTION_REVIEW)),
):
    """Raise a finding from the approved, current version of an inspection's evidence."""
    try:
        async with caller_connection(caller) as conn:
            return await _raise(conn, caller, field_id, req)
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001 - a named refusal, or the documented 503
        raise db_refusal(exc) from exc


@router.get("/fields/{field_id}/corrective-findings")
async def list_findings(
    field_id: str,
    state: State | None = None,
    overdue: bool = False,
    limit: Annotated[int, Query(ge=1, le=200)] = 100,
    caller: Caller = Depends(caller_dependency(FIELD_VIEW)),
):
    """The field's findings, open ones first, then by due date."""
    try:
        async with caller_connection(caller) as conn:
            await require_field(conn, caller, field_id)
            rows = await conn.fetch(
                """SELECT f.finding_id, f.field_id, f.farm_id, f.source_task_id,
                          f.source_evidence_version, f.equipment_id, f.asset_id, f.standard_ref,
                          f.clause_id, f.severity, f.title, f.raised_by, f.raised_at,
                          e.state, e.revision, e.owner_user_id, e.due_at,
                          (e.state <> 'closed' AND e.due_at < now()) AS overdue
                     FROM corrective_findings f
                     JOIN LATERAL (
                         SELECT v.state, v.revision, v.owner_user_id, v.due_at
                           FROM corrective_finding_events v
                          WHERE v.tenant_id=f.tenant_id AND v.field_id=f.field_id
                            AND v.finding_id=f.finding_id
                          ORDER BY v.revision DESC LIMIT 1) e ON true
                    WHERE f.tenant_id=$1::uuid AND f.field_id=$2
                      AND ($3::text IS NULL OR e.state=$3)
                      AND (NOT $4 OR (e.state <> 'closed' AND e.due_at < now()))
                    ORDER BY (e.state = 'closed'), e.due_at, f.finding_id LIMIT $5""",
                caller.tenant_id,
                field_id,
                state,
                overdue,
                limit + 1,
            )
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001
        raise db_refusal(exc) from exc
    return {"findings": [_header(dict(r)) for r in rows[:limit]], "truncated": len(rows) > limit}


@router.get("/fields/{field_id}/corrective-findings/{finding_id}")
async def read_finding(
    field_id: str, finding_id: UUID, caller: Caller = Depends(caller_dependency(FIELD_VIEW))
):
    try:
        async with caller_connection(caller) as conn:
            await require_field(conn, caller, field_id)
            body = view(*await _load(conn, caller, field_id, finding_id), caller)
            return await _with_maintenance(conn, caller, body)
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001
        raise db_refusal(exc) from exc


@router.post("/fields/{field_id}/corrective-findings/{finding_id}/actions")
async def act_on_finding(
    field_id: str,
    finding_id: UUID,
    req: FindingAction,
    caller: Caller = Depends(caller_dependency(FIELD_VIEW)),
):
    """Plan, complete, close or reopen; ``expected_revision`` is the revision the caller saw."""
    require(caller, ACTION_PERMISSION[req.action])
    try:
        async with caller_connection(caller) as conn:
            body = await _act(conn, caller, field_id, finding_id, req)
            return await _with_maintenance(conn, caller, body)
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001
        raise db_refusal(exc) from exc
