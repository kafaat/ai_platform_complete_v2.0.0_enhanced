"""Per-farm scope from server-side grants (Service Center SC-1, owner decision C).

``tenant_connection`` calls :func:`load_farm_scope` after it sets the tenant GUCs. Two switches
must both hold before anything changes:

* ``SAHOOL_FARM_SCOPE_ENFORCE`` is on (default off). While it is off nothing is queried, the
  user stays unhydrated and ``app.enforce_farm_scope`` is never set, so the v287 policies pass
  every row and visibility is what it was before v287;
* the v287 objects exist (``farm_access_grants`` and ``sc_farm_visible(text)``). A merge
  deploys the platform while migrations are applied later, with owner approval, so the platform
  must keep working on a database without them. The catalog is asked with ``to_regclass`` /
  ``to_regprocedure``, which every role may read and which never raise, so the probe cannot
  abort the caller's transaction. Only presence is cached, for the process lifetime: an applied
  migration is picked up without a restart, but after v287 down the process still believes the
  objects exist. So switch the flag off before v287 down and restart before switching it on
  again (the down file says so). No error is caught to detect absence (that would abort the
  RLS transaction); a failed grant read fails the request instead of widening access.

Grants are keyed by the JWT ``sub`` (``user.user_id``), the AUTH service's users.id as text,
never the platform database's users.id (decision C).

Before ``SAHOOL_FARM_SCOPE_ENFORCE`` is ever switched on (owner decisions, not code):

* only requests that go through ``tenant_connection`` get farm scope. These modules set the
  tenant GUC themselves and query farms/fields/seasons, so with the flag on they still see every
  farm of the tenant (a text scan of SQL literals, 2026-11-22; re-measure before switching on):
  user requests: ``api/onboarding.py``, ``api/field_state_projection.py``,
  ``api/persisted_canonical_repositories.py`` (also the canonical execution learning worker),
  ``api/irrigation_runtime_orchestrator.py`` and ``api/routers/irrigation_mpc.py``,
  ``api/imagery_automation.py`` (also the scheduler); operator: ``api/routers/break_glass.py``;
  service-to-service: ``api/routers/internal_service.py``; worker:
  ``api/phase_runtime_workers.py``. Each either moves to ``tenant_connection`` or is declared
  tenant-wide on purpose, as ``run_settlement_sweep`` is (``api/irrigation_closed_loop_runtime.py``):
  it does go through ``tenant_connection``, as ``system-scheduler`` with the owner's role;
* going through ``tenant_connection`` is not enough where the table has no farm policy, and does
  nothing where decision-service answers: those routes ask with the helpers below. What still does
  not ask is listed by name in ADR-0053, "Not covered, open before the switch goes on";
* a row that names no field (an alert, a device, a document) is the owner's: neither shown nor
  counted for anyone else;
* under enforcement a non-owner cannot write a ``farm_ledger_entries`` row with ``farm_id`` NULL
  (the restrictive write policies require a writable farm);
* field-management-service writes the tasks and reads the same switch for its public routes
  (``fm_gateway``): one value in both services. Its service-to-service
  ``POST /internal/field-tasks/scouting`` names no user and stays tenant-wide;
* the six preconditions recorded on #1579 (legacy farm-less rows, no automatic grants, backfill
  as the migration owner, colliding grant keys, non-composite FK, owner-only bypass).
"""

from __future__ import annotations

import logging
import os
import re
from functools import cache
from uuid import NAMESPACE_URL, uuid5

from core.authorization import Permission, authorize, farm_restriction
from fastapi import HTTPException

from shared.agronomy.agronomic_settings import enabled_links

logger = logging.getLogger(__name__)

FLAG = "SAHOOL_FARM_SCOPE_ENFORCE"
MIGRATION = "v287"
_ON = frozenset({"1", "true", "on", "yes"})

_PROBE = (
    "SELECT to_regclass('public.farm_access_grants') IS NOT NULL "
    "AND to_regprocedure('public.sc_farm_visible(text)') IS NOT NULL"
)
_GRANTS = (
    "SELECT farm_id FROM farm_access_grants "
    "WHERE tenant_id = $1::uuid AND user_id = $2 AND is_active ORDER BY farm_id"
)

_present = False

_UUID = re.compile(r"[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}", re.IGNORECASE)


def person_uuid(tenant_id, user_id) -> str:
    """The person as a ``uuid`` column can hold them.

    An account's id is the integer of ``users.id``. Some columns that name a person are ``uuid``
    (v114, v185, v186), and an integer sent to one is an error, not a person. The same person always
    gives the same value, and two people never share one, so a lock or a session still belongs to
    whoever took it and an author can be recognised by computing it again. An id that is a UUID is
    kept.
    """
    if _UUID.fullmatch(str(user_id)):
        return str(user_id).lower()
    return str(uuid5(NAMESPACE_URL, f"sahool:user:{tenant_id}:{user_id}"))


def enforcement_requested() -> bool:
    """Whether the operator switched farm scope on. Read per call: no restart to switch off."""
    return os.getenv(FLAG, "").strip().lower() in _ON


async def schema_present(conn) -> bool:
    """Whether v287's objects exist. Presence is cached; absence is asked again."""
    global _present
    if _present:
        return True
    if await conn.fetchval(_PROBE) is True:
        _present = True
        return True
    return False


async def load_farm_scope(conn, user) -> bool:
    """Hydrate ``user``'s farm scope from its active grants; True when the caller must set
    ``app.enforce_farm_scope`` to 'on' inside its transaction.

    Called with the tenant GUCs already set (the grant read is under RLS). An owner keeps every
    farm of the tenant, as ``sc_farm_visible`` does; any other role gets exactly its grants, and
    no grant means no farm.
    """
    if not enforcement_requested():
        return False
    if not await schema_present(conn):
        logger.warning("%s is on but %s is not applied: farm scope stays off", FLAG, MIGRATION)
        return False
    role = user.role.value if hasattr(user.role, "value") else str(user.role)
    rows = await conn.fetch(_GRANTS, str(user.tenant_id), str(user.user_id))
    user.farm_ids_access = [str(r["farm_id"]) for r in rows]
    user.farm_access_all = role == "owner"
    user.farm_scope_loaded = True
    return True


FARM_SCOPE_UNAVAILABLE = "farm_scope_unavailable"


async def require_server_farm_scope(conn, user, *, refresh: bool = False) -> None:
    """Hydrate ``user``'s farm scope from the server for a reader that limits by farm, whatever
    ``SAHOOL_FARM_SCOPE_ENFORCE`` says (F180-N06, ADR-0053).

    An absent scope never means every farm: the owner keeps every farm of the tenant (as
    :func:`load_farm_scope` and ``sc_farm_visible`` define it), any other role gets exactly its
    active grants, and no grant means no farm. Without v287 a non-owner's farms cannot be known,
    so the request is refused (503) rather than widened. Called inside ``tenant_connection``
    (the grant read is under RLS). It does not set ``app.enforce_farm_scope``: the RLS switch
    stays with the operator flag.
    """
    # A grant cached before an external call may since have been revoked.
    if user.farm_scope_loaded and not refresh:
        return
    role = user.role.value if hasattr(user.role, "value") else str(user.role)
    if role == "owner":
        user.farm_ids_access = []
        user.farm_access_all = True
        user.farm_scope_loaded = True
        return
    if not await schema_present(conn):
        raise HTTPException(503, FARM_SCOPE_UNAVAILABLE)
    rows = await conn.fetch(_GRANTS, str(user.tenant_id), str(user.user_id))
    user.farm_ids_access = [str(r["farm_id"]) for r in rows]
    user.farm_access_all = False
    user.farm_scope_loaded = True


async def water_source_scopes(conn, user, *, source_id: str | None, field_id: str | None):
    """Read all fields affected by a source, even those outside the selected field's farm.

    A field selector requires a *current assignment*. A project field alone cannot stand in
    for a binding. Keep the left join to fields so a hidden field denies the entire source.
    The list and the write/replay boundary resolve exactly the same scope in database time.
    """
    rows = await conn.fetch(
        """WITH active AS (
               SELECT water_source_id, field_id FROM field_irrigation_source_assignments
               WHERE tenant_id=$1::uuid AND ($2::uuid IS NULL OR water_source_id=$2::uuid)
                 AND status='active' AND valid_from<=statement_timestamp()
                 AND (valid_to IS NULL OR valid_to>statement_timestamp())
           ), project AS (
               SELECT s.id, s.name, s.source_type, s.maximum_allowed_ec_ds_m,
                      p.id AS project_id, p.farm_id, p.field_id
               FROM irrigation_water_sources s
               JOIN irrigation_projects p ON p.id=s.project_id AND p.tenant_id=s.tenant_id
               WHERE s.tenant_id=$1::uuid AND ($2::uuid IS NULL OR s.id=$2::uuid)
                 AND ($3::text IS NULL OR s.id IN (
                     SELECT water_source_id FROM active WHERE field_id=$3))
           ), targets AS (
               SELECT id, field_id FROM project WHERE field_id IS NOT NULL
               UNION
               SELECT a.water_source_id, a.field_id
               FROM active a JOIN project p ON p.id=a.water_source_id
           )
           SELECT p.id, p.name, p.source_type, p.maximum_allowed_ec_ds_m,
                  p.project_id, p.farm_id AS project_farm, t.field_id,
                  f.farm_id AS field_farm, f.name AS field_name
           FROM project p LEFT JOIN targets t ON t.id=p.id
           LEFT JOIN fields f ON f.tenant_id=$1::uuid AND f.field_id=t.field_id
           ORDER BY p.name, p.id, t.field_id""",
        str(user.tenant_id),
        source_id,
        field_id,
    )
    await require_server_farm_scope(conn, user, refresh=True)
    groups: dict[str, list] = {}
    for row in rows:
        groups.setdefault(str(row["id"]), []).append(row)
    return groups


def water_source_accessible(user, rows) -> bool:
    if user.farm_access_all:
        return True
    farms = {row["field_farm"] for row in rows if row["field_id"] is not None}
    if rows[0]["project_farm"]:
        farms.add(rows[0]["project_farm"])
    return bool(farms) and None not in farms and farms.issubset(user.farm_ids_access)


async def require_water_source_access(conn, user, source_id: str) -> None:
    """Under scoped access a legacy command also needs all affected farms on replay."""
    if not enforcement_requested():
        return
    scopes = await water_source_scopes(conn, user, source_id=source_id, field_id=None)
    if source_id not in scopes:
        raise HTTPException(404, "water source not found")
    if not water_source_accessible(user, scopes[source_id]):
        raise HTTPException(403, "water_source_farm_access_denied")


async def refuse_unwritable_field(conn, user, field_id: str) -> None:
    """403 when ``user``'s farm scope does not let it write a row of ``field_id``.

    Call it before asking field-management-service to create a task (DATA-01): that service writes
    with its own connection and knows no farm scope, so v287's ``sc_farm_scope`` on
    ``field_tasks`` no longer refuses the row (a field with no farm, for a non-owner). Same rule,
    ``sc_field_writable``, asked before anything is written. Off ``SAHOOL_FARM_SCOPE_ENFORCE``
    nothing is asked or refused. A field the caller cannot see is the caller's own 404, earlier.
    The row lock keeps the field on its farm until the caller's transaction, which ends after the
    task's owner has answered. An edit of the field that is still open is waited for, a little
    (``idempotency.take_lock``: 503).
    """
    from api.idempotency import take_lock

    if not user.farm_scope_loaded:
        return
    await take_lock(conn, "SELECT 1 FROM fields WHERE field_id = $1 FOR SHARE", field_id)
    if not await conn.fetchval("SELECT public.sc_field_writable($1)", field_id):
        raise HTTPException(
            403,
            {
                "reason_code": "farm_access_denied",
                "message_ar": "لا تملك صلاحية الكتابة على مزرعة هذا الحقل؛ لا يُحفَظ شيء.",
            },
        )


def allowed_on_server_farm(user, permission, farm_id: str | None) -> bool:
    """``permission`` on ``farm_id`` with the farm scope the server gave ``user``.

    F180-N06 (ADR-0053): a farm is decided only on a scope hydrated from the server
    (:func:`require_server_farm_scope`); an absent scope is a refusal, never "every farm".
    """
    if farm_id is not None and not user.farm_scope_loaded:
        return False
    return authorize(user, permission, farm_id=farm_id).allowed


def allowed_on_stored_farm(user, permission, farm_id: str | None) -> bool:
    """:func:`allowed_on_server_farm` for a stored field, which may be a legacy one with no farm.

    There is no grant to ask for then: it is the owner's once ``SAHOOL_FARM_SCOPE_ENFORCE`` is on
    (as ``sc_field_writable`` has it), and nobody loses it before that.
    """
    if not farm_id:
        return user.farm_access_all or not enforcement_requested()
    return allowed_on_server_farm(user, permission, farm_id)


async def on_the_fields_farm(user, req):
    """``req`` with the farm its field is stored on, after checking the caller may ask for it.

    F180-N06: the farm is derived from ``field_id`` on the server, so leaving it out, or naming
    another farm the caller holds, never opens a field. The scope is the server's grants whatever
    ``SAHOOL_FARM_SCOPE_ENFORCE`` says; the owner keeps every farm. A legacy field with no farm
    recorded is decided on the farm the request names. No database: the scope stays absent and
    the core refuses a named farm; one that is left out is refused here, except for the owner.
    A field this tenant does not have is 404, but not for the owner: the request goes on under
    that ``field_id`` in the owner's own tenant.
    """
    from api import platform_runtime  # it imports this module

    farm_id = req.farm_id or ""
    owner = getattr(user.role, "value", user.role) == "owner"
    if platform_runtime._DB_POOL is None:
        if not farm_id and not owner:
            raise HTTPException(503, FARM_SCOPE_UNAVAILABLE)
        return req
    async with platform_runtime.tenant_connection(user) as conn:
        await require_server_farm_scope(conn, user)
        field = await conn.fetchrow(
            "SELECT farm_id FROM fields WHERE field_id = $1 AND tenant_id = $2::uuid",
            req.field_id,
            str(user.tenant_id),
        )
    if field is None:
        if not owner:
            raise HTTPException(404, "field_not_found")
        return req
    stored = field["farm_id"]
    if stored is None:
        return req
    if not allowed_on_server_farm(user, Permission.RECOMMENDATION_REQUEST, stored):
        raise HTTPException(403, "farm_access_denied")
    if farm_id and farm_id != stored:
        raise HTTPException(422, "field_not_in_farm")
    return req.model_copy(update={"farm_id": stored})


async def farm_scoped(conn, user, where: str, args: list, farm_sql: str) -> tuple[str, list]:
    """Limit a read to the farms the server gives ``user`` (F180-N06, ADR-0053).

    ``farm_sql`` is the row's farm, a constant of the calling module. The scope is hydrated from
    ``farm_access_grants`` whatever the operator flag says; an absent scope never reads as every
    farm. The owner keeps every farm; any other role sees exactly its granted farms (none: no
    farm). Farm-less rows are not farm-scoped (v287) and stay.
    """
    await require_server_farm_scope(conn, user)
    allowed = farm_restriction(user)
    if allowed is None:
        return where, args
    args = [*args, sorted(f for f in allowed if f)]
    return f"{where} AND ({farm_sql} IS NULL OR {farm_sql} = ANY(${len(args)}::text[]))", args


async def insert_tenant_grants(conn, tenant_id: str, grants: list[tuple[str, str, str]]) -> int:
    """Insert one tenant's ``(user_id, farm_id, granted_by)`` grants; return how many were new.

    The platform is the only writer of farm_access_grants (owner decision A); the operator
    backfill (scripts/ops/farm_access_backfill.py) calls this instead of carrying its own SQL.
    One transaction with the tenant context and an owner role set, so the grant table's
    policies (tenant isolation, owner-only writes) hold for a NOBYPASSRLS role too. An existing
    row, active or revoked, is left as it is (ON CONFLICT DO NOTHING).
    """
    written = 0
    async with conn.transaction():
        await conn.execute(
            "SELECT set_config('app.current_tenant', $1, true), "
            "       set_config('app.current_user_id', 'farm-access-backfill', true), "
            "       set_config('app.current_role', 'owner', true)",
            str(tenant_id),
        )
        for user_id, farm_id, granted_by in grants:
            status = await conn.execute(
                "INSERT INTO farm_access_grants (tenant_id, user_id, farm_id, is_active, "
                "granted_by) VALUES ($1::uuid, $2, $3, true, $4) "
                "ON CONFLICT (tenant_id, user_id, farm_id) DO NOTHING",
                str(tenant_id),
                user_id,
                farm_id,
                granted_by,
            )
            written += int(status.rsplit(" ", 1)[-1])
    return written


# ── Decisions on a field, their review and manual irrigation (F180-N06, ADR-0053) ──
# Their tables carry tenant RLS only, and decision-service uses its own connection, so the caller's
# farm is asked of the row's field, under the v287 policy on ``fields``. All of it is silent while
# the operator flag is off, and for the owner. A read leaves out, or answers as missing, what is on
# a farm that was not granted; a write is refused before its first row, the platform's own with
# its field locked until it is done. A row whose field cannot be resolved is the owner's.
OWNER_PAGE = 200  # the longest page decision-service returns
# decision-service's own answers for an unknown decision and outcome, as its client passes them on.
DECISION_NOT_FOUND = {"detail": "decision not found"}
OUTCOME_NOT_FOUND = {"detail": "verified outcome not found"}


_NOT_SCOPED = (
    "(current_setting('app.enforce_farm_scope', true) IS DISTINCT FROM 'on' "
    "OR current_setting('app.current_role', true) = 'owner' OR "
)


def on_visible_field(row_field: str, more: str = "") -> str:
    """SQL condition: the caller may see the farm of ``row_field`` (a qualified column or
    expression, a constant of the calling module). An unknown or absent field is the owner's."""
    if "." not in row_field:  # inside the sub-select a bare field_id would be the field's own
        raise ValueError("row_field must be qualified")
    return (
        f"{_NOT_SCOPED}EXISTS (SELECT 1 FROM fields seen WHERE seen.field_id = {row_field}{more}))"
    )


def on_visible_operation(row: str) -> str:
    """:func:`on_visible_field` for a farm ledger operation: one that names no field may name its
    farm. One that names neither (a production unit alone) is the owner's."""
    return (
        f"({on_visible_field(f'{row}.field_id')} OR ({row}.field_id IS NULL AND EXISTS "
        f"(SELECT 1 FROM farms g WHERE g.farm_id = {row}.farm_id)))"
    )


# A row that names no field (an alert, a device) is the owner's: showing it, or counting it, to a
# manager would tell him of a row whose farm nobody can say.
ON_VISIBLE_ALERT = on_visible_field("alerts.field_id")
ON_VISIBLE_DEVICE = on_visible_field("iot_devices.field_id")
ON_VISIBLE_RASTER = on_visible_field("raster_registry.field_id")
ON_VISIBLE_ROTATION = on_visible_field("crop_rotations.field_id")
ON_VISIBLE_LEDGER = on_visible_field("execution_ledger.field_id")
ON_VISIBLE_MANUAL = on_visible_field("irrigation_manual_executions.field_id")
ON_VISIBLE_RECOMMENDATION = on_visible_field("recommendations.field_id")
_ON_VISIBLE_RUN = on_visible_field("as_applied_irrigation_runs.field_id")


async def refuse_ungranted_field(conn, user, field_id: str | None, missing=None) -> None:
    """:func:`refuse_unwritable_field` (same lock, same rule), saying no more than the route does.

    A field on a farm the caller was not given answers 404, exactly like a field or a row that
    does not exist: ``missing`` is the route's own not-found detail for a stored row, and a stored
    row whose field cannot be resolved is not found either. 403 ``farm_access_denied`` stays for a
    field with no farm, and for a new row that names no field.
    """
    if not enforcement_requested() or not user.farm_scope_loaded or user.farm_access_all:
        return
    from api.idempotency import take_lock

    await take_lock(conn, "SELECT 1 FROM fields WHERE field_id = $1 FOR SHARE", field_id)
    new_row_names_none = missing is None and field_id is None
    if not new_row_names_none and not await conn.fetchval(
        "SELECT EXISTS (SELECT 1 FROM fields WHERE field_id = $1)", field_id
    ):
        raise HTTPException(404, missing or "field_not_found")
    await refuse_unwritable_field(conn, user, field_id)


async def refuse_ungranted_row(conn, user, field_sql: str, row_id: str, missing) -> None:
    """:func:`refuse_ungranted_field` for a stored row: ``field_sql`` reads its field by its id
    (``$1``), and ``missing`` is the route's own 404. Asked before anything is replayed, compared or
    written. Nothing is asked with the switch off."""
    if enforcement_requested() and user.farm_scope_loaded:
        field_id = await conn.fetchval(field_sql, row_id)
        await refuse_ungranted_field(conn, user, field_id, missing)


async def decision_of_outcome(conn, user, decision_id: str | None, field_id: str | None):
    """The stored decision a new outcome names (None: it names none), after both farms were
    asked: the decision's, and the field the outcome itself names. An advisory decision is not
    always stored: an outcome of one is on the field it names."""
    from api.routers.decision_record import stored_decision

    stored = None
    if decision_id:
        stored = await stored_decision(conn, decision_id)
        if stored is not None or not field_id:
            field = stored["field_id"] if stored is not None else None
            await refuse_ungranted_field(conn, user, field, DECISION_NOT_FOUND)
    if field_id or not decision_id:
        await refuse_ungranted_field(conn, user, field_id)
    return stored


async def refuse_ungranted_recommendation_outcome(conn, user, req) -> None:
    """Before the outcome of a recommendation is compared, repeated or stored. With the switch on,
    the field it names is written (:func:`refuse_ungranted_field`), and the recommendation it
    names, with the outcome already kept for that recommendation, is one the caller may see: 404
    otherwise. The server's grant on the field's farm is asked whatever the switch says."""
    from api.learning_feedback import HIDDEN_RECOMMENDATION_OUTCOME, require_outcome_farm

    if _limited(user) and user.farm_scope_loaded:
        await refuse_ungranted_field(conn, user, req.field_id)
        if req.recommendation_id and await conn.fetchval(
            "SELECT EXISTS (SELECT 1 FROM recommendations "
            f"WHERE rec_id = $1 AND NOT {ON_VISIBLE_RECOMMENDATION}) "
            f"OR {HIDDEN_RECOMMENDATION_OUTCOME}",
            req.recommendation_id,
        ):
            raise HTTPException(404, "recommendation not found")
    # The requesting actor must be entitled to the original recommendation
    # before the command store can answer even a key-conflict question.
    issued_farm = None
    if req.recommendation_id and not user.farm_access_all:
        issued_farm = await conn.fetchval(
            "SELECT farm_id FROM recommendations WHERE tenant_id=$1::uuid "
            "AND rec_id=$2 AND field_id=$3",
            str(user.tenant_id),
            req.recommendation_id,
            req.field_id,
        )
    await require_outcome_farm(conn, user, req.field_id, issued_farm)


async def store_manual_source(conn, user, source_args: tuple) -> None:
    """Store the approved manual irrigation plan (``manual_source_args``) as the one source a
    manual execution may name, on a field the caller may write, or 409 when a different row
    already holds the plan's place."""
    await refuse_ungranted_field(conn, user, source_args[5])
    inserted = await conn.execute(
        """INSERT INTO irrigation_manual_execution_sources (
               tenant_id, execution_plan_id, decision_id, review_id, candidate_lineage_id,
               field_id, season_id, system_id, target_depth_mm, target_volume_m3,
               nominal_flow_m3_h, valid_from, valid_until, water_truth_digest,
               plan_digest, source_payload, created_by
           ) VALUES ($1::uuid,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13,$14,$15,$16::jsonb,$17)
           ON CONFLICT (tenant_id,execution_plan_id) DO NOTHING""",
        *source_args,
    )
    # The source is append-only. A retry may find a row created by an older
    # producer; never report success unless it still matches the owner plan.
    if inserted != "INSERT 0 1":
        matched = await conn.fetchval(
            """SELECT EXISTS (
                SELECT 1 FROM irrigation_manual_execution_sources
                WHERE tenant_id=$1::uuid AND execution_plan_id=$2::text
                  AND (decision_id, review_id, candidate_lineage_id, field_id,
                       season_id, system_id, target_depth_mm, target_volume_m3,
                       nominal_flow_m3_h, valid_from, valid_until, water_truth_digest,
                       plan_digest, source_payload, created_by)
                      IS NOT DISTINCT FROM
                      ($3::text,$4::text,$5::text,$6::text,$7::text,$8::text,
                       $9::numeric,$10::numeric,$11::numeric,$12::timestamptz,
                       $13::timestamptz,$14::char(64),$15::char(64),$16::jsonb,$17::text)
            )""",
            *source_args,
        )
        if matched is not True:
            raise HTTPException(
                status_code=409, detail="authoritative manual execution source conflict"
            )


async def locked_manual_execution(conn, user, execution_id: str):
    """The manual execution, locked with its field, or the route's 404."""
    row = await conn.fetchrow(
        "SELECT * FROM irrigation_manual_executions WHERE execution_id=$1::uuid FOR UPDATE",
        execution_id,
    )
    if row is None:
        raise HTTPException(status_code=404, detail="MANUAL_EXECUTION_NOT_FOUND")
    await refuse_ungranted_field(conn, user, row["field_id"], "MANUAL_EXECUTION_NOT_FOUND")
    return row


def _limited(user) -> bool:
    """Whether a decision-service answer must be cut to the caller's farms."""
    return enforcement_requested() and getattr(user.role, "value", user.role) != "owner"


def refuse_dead_letter(user) -> None:
    """403 ``dead_letter_owner_only`` for anyone but the owner. A failed event cannot always be tied
    to a farm (some name no field, some name it where it is not looked for), so none is shown or
    requeued on a guess, not even one on the caller's own farm. Asked inside
    ``tenant_connection``; off ``SAHOOL_FARM_SCOPE_ENFORCE`` nothing is refused."""
    if _limited(user) and user.farm_scope_loaded:
        raise HTTPException(
            403,
            {
                "reason_code": "dead_letter_owner_only",
                "message_ar": "الأحداث الفاشلة وإعادة جدولتها لمالك المستأجِر وحده "
                "عند تفعيل نطاق المزارع.",
            },
        )


async def visible_fields(user, field_ids) -> set[str] | None:
    """Those of ``field_ids`` the caller may see; None means every one (owner, flag off)."""
    from api import platform_runtime

    if not _limited(user):
        return None
    async with platform_runtime.tenant_connection(user) as conn:
        if not user.farm_scope_loaded:  # v287 is not applied: the scope stays off
            return None
        named = sorted({str(f) for f in field_ids if f})
        rows = await conn.fetch(
            "SELECT field_id FROM fields WHERE field_id = ANY($1::text[])", named
        )
    return {r["field_id"] for r in rows}


def counted_for(user) -> str | None:
    """Whose waiting operations a queue count may tell the caller: their own; None means everyone's
    (owner, flag off)."""
    return str(user.user_id) if _limited(user) else None


async def refused_sync(user, operations: list[tuple[str, dict]]) -> list[bool]:
    """Which offline operations (kind, payload) the caller's farms refuse: one that names a field
    they may not see or, for ``field.update``, not write (as ``PATCH /api/v1/fields/{id}``). One
    that names no field is left to the queue."""
    from api import platform_runtime

    names = [
        str(payload["field_id"]) if payload.get("field_id") else None for _, payload in operations
    ]
    if not (_limited(user) and any(names)):
        return [False] * len(names)
    async with platform_runtime.tenant_connection(user) as conn:
        if not user.farm_scope_loaded:  # v287 is not applied: the scope stays off
            return [False] * len(names)
        rows = await conn.fetch(
            "SELECT field_id, public.sc_field_writable(field_id) AS writable FROM fields"
            " WHERE field_id = ANY($1::text[])",
            sorted({name for name in names if name}),
        )
    writable = {row["field_id"]: row["writable"] is True for row in rows}
    return [
        name is not None
        and (name not in writable or (kind == "field.update" and not writable[name]))
        for name, (kind, _) in zip(names, operations, strict=True)
    ]


def syncs_with(user, operation) -> bool:
    """Whether a waiting offline operation may be carried out in the caller's request. With the farm
    scope on, an edit of a field waits for the person who made it: under someone else's farms it
    touches no row and would be closed as a conflict, and under the owner's it would pass a farm
    its author has lost."""
    return (
        not enforcement_requested()
        or operation.kind != "field.update"
        or str(operation.user_id) == str(user.user_id)
    )


def own_first(user, waiting: list) -> list:
    """The caller's own waiting operations before the others', each in their order: an edit only its
    author can carry out is not cut off behind other people's records. Unchanged with the flag off."""
    if not enforcement_requested():
        return waiting
    return sorted(waiting, key=lambda op: str(op.user_id) != str(user.user_id))


async def visible_rows(user, rows: list, field=lambda row: row.get("field_id")) -> list:
    """``rows`` read from another service, without those on a field the caller may not see."""
    seen = await visible_fields(user, [field(row) for row in rows])
    return rows if seen is None else [row for row in rows if field(row) in seen]


@cache
def _seen() -> dict[str, str]:
    """SQL per kind of entity: whether the caller may see its stored row $1, which says where it
    is now; not true when there is none. The decision tables are leaving the platform (S5): each
    is asked by the router that owns its reads, imported on use because it imports this module."""
    from api.routers.decision_dispatch import DISPATCH_SEEN
    from api.routers.decision_record import DECISION_SEEN, OUTCOME_SEEN

    return {
        "field": "EXISTS (SELECT 1 FROM fields WHERE field_id = $1)",
        "farm": "EXISTS (SELECT 1 FROM farms WHERE farm_id = $1)",
        "decision_record": DECISION_SEEN,
        "outcome_record": OUTCOME_SEEN,
        "dispatch_decision": DISPATCH_SEEN,
        "irrigation_manual_execution": f"(SELECT {ON_VISIBLE_MANUAL} "
        "FROM irrigation_manual_executions WHERE execution_id::text = $1)",
        # Its completion event is a pointer without a field: the stored run says where it is.
        "irrigation_execution_plan": f"(SELECT bool_and({_ON_VISIBLE_RUN}) "
        "FROM as_applied_irrigation_runs WHERE execution_plan_id = $1)",
    }


_NAMES_HIDDEN_FIELD = (
    "payload->>'field_id' IS NOT NULL "
    "AND NOT EXISTS (SELECT 1 FROM fields seen WHERE seen.field_id = payload->>'field_id')"
)
_HIDDEN_EVENT = (
    "SELECT EXISTS (SELECT 1 FROM events "
    f"WHERE entity_type = $1 AND entity_id = $2 AND {_NAMES_HIDDEN_FIELD})"
)
# Commands are found by id alone, whatever type was asked: so are the rows the id may be of.
_HIDDEN_COMMAND = (
    "EXISTS (SELECT 1 FROM commands "
    "WHERE (payload->>'field_id' = $1 OR payload->>'entity_id' = $1) "
    f"AND {_NAMES_HIDDEN_FIELD})"
)


def _hidden_id() -> str:
    seen = _seen()
    return (
        f"SELECT {seen['decision_record']} IS FALSE OR {seen['outcome_record']} IS FALSE "
        f"OR {seen['dispatch_decision']} IS FALSE "
        f"OR {seen['irrigation_manual_execution']} IS FALSE OR {_HIDDEN_COMMAND}"
    )


async def history_visible(user, entity_type: str, entity_id: str, commands: bool = False) -> bool:
    """Whether the caller may read the events of an entity (``commands``: and the commands that
    name it): those of a field, a farm, a decision, its outcome, its dispatch or a manual
    irrigation by its stored row, as its other reads; of any other entity by the fields its own
    events name. What is hidden is answered as an unknown entity's."""
    from api import platform_runtime

    if not _limited(user):
        return True
    async with platform_runtime.tenant_connection(user) as conn:
        if not user.farm_scope_loaded:  # v287 is not applied: the scope stays off
            return True
        visible = (
            _links_are_visible() if entity_type == "lineage_link" else _seen().get(entity_type)
        )
        if visible is not None and not await conn.fetchval(f"SELECT {visible}", entity_id):
            return False
        if await conn.fetchval(_HIDDEN_EVENT, entity_type, entity_id):
            return False
        return not (commands and await conn.fetchval(_hidden_id(), entity_id))


_ON_VISIBLE_COMMAND = on_visible_field("(commands.payload->>'field_id')")
_KNOWN_COMMAND = (
    "SELECT EXISTS (SELECT 1 FROM commands WHERE command_id = $1::uuid "
    f"AND (actor_id = $2 OR {_ON_VISIBLE_COMMAND}))"
)


async def command_known(conn, user, command_id: str) -> bool:
    """Whether the caller may know that a stored command exists: its sender, the owner, and who may
    see the field its payload names. Many name none; those stay with the sender and the owner."""
    if not _limited(user) or not user.farm_scope_loaded:
        return True
    return await conn.fetchval(_KNOWN_COMMAND, command_id, str(user.user_id))


@cache
def on_visible_link() -> str:
    """SQL condition: a ``lineage_link`` row is on the farm of what it refers to. A reference with
    no row in the platform's own tables is the owner's to link and to read."""
    seen = {k: sql.replace("$1", "lineage_link.ref_id") for k, sql in _seen().items()}
    return (
        f"{_NOT_SCOPED}CASE lineage_link.ref_type "
        f"WHEN 'decision' THEN {seen['decision_record']} IS TRUE "
        f"OR {seen['dispatch_decision']} IS TRUE "
        f"WHEN 'dispatch' THEN {seen['dispatch_decision']} IS TRUE "
        f"WHEN 'outcome' THEN {seen['outcome_record']} IS TRUE "
        f"WHEN 'execution' THEN {seen['irrigation_manual_execution']} IS TRUE "
        "OR EXISTS (SELECT 1 FROM execution_ledger "
        f"WHERE ledger_id = lineage_link.ref_id AND {ON_VISIBLE_LEDGER}) "
        "WHEN 'command' THEN EXISTS (SELECT 1 FROM commands "
        "WHERE command_id::text = lineage_link.ref_id AND "
        f"{_ON_VISIBLE_COMMAND}) END)"
    )


def link_is_visible() -> str:
    """SQL: whether the caller may see the reference ($1 its type, $2 its id)."""
    return (
        f"SELECT {on_visible_link()} "
        "FROM (SELECT $1::text, $2::text) lineage_link (ref_type, ref_id)"
    )


def _links_are_visible() -> str:
    """The events of a chain name each reference it was given: read when all are visible."""
    return (
        "NOT EXISTS (SELECT 1 FROM (SELECT payload->>'ref_type', payload->>'ref_id' "
        "FROM events WHERE entity_type = 'lineage_link' AND entity_id = $1) "
        f"lineage_link (ref_type, ref_id) WHERE ({on_visible_link()}) IS NOT TRUE)"
    )


async def require_visible_fields(user, field_ids: list, missing: str = "field_not_found") -> None:
    """404 unless the caller may see every one of ``field_ids``; an absent field is not seen."""
    if field_ids:
        seen = await visible_fields(user, field_ids)
        if seen is not None and not all(f in seen for f in field_ids):
            raise HTTPException(404, missing)


def visible_lineage(user, read):
    """``read`` returns decisions and outcomes from decision-service: cut to the caller's farms,
    from the service's longest page. Counts are recomputed; an outcome that names no field is on
    the field of the decision it came with."""
    if not _limited(user):
        return read

    async def scoped(path, caller, params, **kwargs):
        result = dict(await read(path, caller, {**params, "limit": OWNER_PAGE}, **kwargs))
        limit, parent = params["limit"], (result.get("decision") or {}).get("field_id")
        if any(len(result.get(k) or []) >= OWNER_PAGE for k in ("decisions", "outcomes")):
            result["truncated"] = True  # the service's page was full: there may be more
        if result.get("decision") is not None:
            kept = await visible_rows(user, [result["decision"]])
            result["decision"] = kept[0] if kept else None
        if "outcomes" in result:
            seen = await visible_rows(
                user, result["outcomes"] or [], lambda o: o.get("field_id") or parent
            )
            present = (("decision", result.get("decision")), ("outcome", seen))
            result["outcomes"], result["outcome_count"] = seen[:limit], len(seen[:limit])
            result["stages_present"] = [stage for stage, found in present if found]
        if "orphan_outcomes" in result:
            result["orphan_outcomes"] = await visible_rows(user, result["orphan_outcomes"] or [])
        if "decisions" in result:
            seen = await visible_rows(user, result["decisions"] or [])
            result["decisions"], result["count"] = seen[:limit], len(seen[:limit])
        return result

    return scoped


def visible_dataset(user, read):
    """The verified calibration rows (``read``) of the caller's farms. When any was left out the
    totals are recomputed and the fingerprints, which prove the tenant's whole set, are absent:
    an evaluation run cannot be recorded from a part of it."""
    if not _limited(user):
        return read

    async def scoped(**kwargs):
        result = await read(**kwargs)
        rows = result.get("items") or []
        kept = await visible_rows(user, rows)
        if len(kept) == len(rows) == result.get("count"):
            return result
        kinds: dict[str, dict[str, int]] = {}
        for row in kept:
            bucket = kinds.setdefault(
                str(row.get("decision_type") or "unknown"),
                {"verified_success": 0, "verified_failure": 0, "sample": 0},
            )
            bucket["sample"] += 1
            bucket["verified_success" if row.get("success") else "verified_failure"] += 1
        total = sum(row["weight"] for row in kept)
        good = sum(row["weight"] for row in kept if row.get("success"))
        return {
            **result,
            "items": kept,
            "count": len(kept),
            "weighted_success_rate": good / total if total else None,
            "by_decision_type": kinds,
            "dataset_fingerprint": None,
            "agronomic_cohorts": None,
            "agronomic_cohort_fingerprint": None,
        }

    return scoped


async def _decision_field(user, decision_id: str) -> str | None:
    """The field decision-service stores for ``decision_id``; its 404 when there is none."""
    from api.decision_service_client import get_decision_agronomic_evidence

    tenant = str(user.tenant_id)
    result = await get_decision_agronomic_evidence(decision_id, tenant_id=tenant)
    decision = result.get("decision")
    if not (
        result.get("authoritative") is True
        and result.get("tenant_id") == tenant
        and isinstance(decision, dict)
        and decision.get("decision_id") == decision_id
    ):
        raise HTTPException(503, FARM_SCOPE_UNAVAILABLE)
    return decision.get("field_id")


async def _stored_decision(user, decision_id: str) -> dict | None:
    """decision-service's row for ``decision_id``; None when it stores none."""
    from urllib.parse import quote

    from api.decision_service_client import read_decision_owner

    path = f"/v1/decisions/{quote(decision_id, safe='')}/lineage"
    result = await read_decision_owner(path, user, {"limit": 1}, decision_id=decision_id)
    return result.get("decision")


async def require_visible_decision(user, decision_id: str, stored: dict | None = None) -> None:
    """404 for a decision on a farm the caller was not given (``stored``: its row, if read)."""
    if _limited(user):
        field = stored.get("field_id") if stored else await _decision_field(user, decision_id)
        await require_visible_fields(user, [field], DECISION_NOT_FOUND)


async def require_visible_opening(user, req) -> None:
    """404 when a water opening names a field the caller may not see: the water check that follows
    reads that field's hazards and names them."""
    from api.irrigation_runtime_orchestrator import water_opening_fields

    await require_visible_fields(user, water_opening_fields(req))


async def _outcome_field(user, outcome_id: str) -> str | None:
    """The field of the decision ``outcome_id`` is of; None when there is no such outcome."""
    from api.decision_service_client import decision_get_json

    tenant = str(user.tenant_id)
    result = await decision_get_json(
        "/v1/decisions", tenant_id=tenant, params={"outcome_id": outcome_id, "limit": 1}
    )
    if not (
        result.get("authoritative") is True
        and result.get("tenant_id") == tenant
        and result.get("outcome_id") == outcome_id  # an older service ignores the filter
    ):
        raise HTTPException(503, FARM_SCOPE_UNAVAILABLE)
    return next((d.get("field_id") for d in result.get("decisions") or []), None)


async def refuse_hidden_replay(user, outcome_id: str) -> None:
    """409 when an idempotency key was already used for an outcome on a farm the caller was not
    given: decision-service answers with the stored outcome, whichever decision it is of."""
    if _limited(user):
        field = await _outcome_field(user, outcome_id)
        if await visible_fields(user, [field]) == set():
            raise HTTPException(409, "idempotency_key_in_use")


_HANDED_ON = ("constraints", "command_payload")


def _handed_on(args) -> list[str]:
    """The fields a plan (``constraints``) or an execution request (``command_payload``) names for
    whoever carries it out, in the two layers decision-service reads. It compares them with the
    decision's field for equipment and manual irrigation only."""
    bodies = [a.get(k) for a in args if isinstance(a, dict) for k in _HANDED_ON]
    layers = [b for b in bodies if isinstance(b, dict)]
    layers += [b["payload"] for b in layers if isinstance(b.get("payload"), dict)]
    return sorted({str(la["field_id"]).strip() for la in layers if la.get("field_id")})


async def refuse_ungranted_write(
    user, decision_id=None, field_id=None, outcome_id=None, handed_on=()
) -> None:
    """Ask the scope right before a write through decision-service, which knows none: for the
    stored decision's or outcome's field, the field the new row names, or both, then the fields it
    hands on. A new row that names nothing is refused. Nothing is read or locked for the owner or
    with the flag off.

    The field is locked while it is asked, so a move under way is waited for, and no platform
    connection is held while the service answers: its client may need one itself (an advice
    receipt), and requests that each hold one and wait for another use up the pool. A move or a
    revoked grant that lands between this check and the service's commit leaves what the same
    write made a moment earlier leaves; the user's next step, if there is one, is asked again."""
    from api import platform_runtime

    if not _limited(user):
        return
    fields = []
    if decision_id and field_id:  # an outcome, whose advisory decision may not be stored
        stored = await _stored_decision(user, decision_id)
        if stored is not None:
            fields.append((stored.get("field_id"), DECISION_NOT_FOUND))
    elif decision_id:
        fields.append((await _decision_field(user, decision_id), DECISION_NOT_FOUND))
    if outcome_id:
        fields.append((await _outcome_field(user, outcome_id), OUTCOME_NOT_FOUND))
    if field_id or not fields:
        fields.append((field_id, None))
    fields += [(named, None) for named in handed_on]
    async with platform_runtime.tenant_connection(user) as conn:
        for field, missing in fields:
            await refuse_ungranted_field(conn, user, field, missing)


def granted(user, call, **about):
    """``call``, after :func:`refuse_ungranted_write`."""

    async def scoped(*args, **kwargs):
        await refuse_ungranted_write(user, **about, handed_on=_handed_on(args))
        return await call(*args, **kwargs)

    return scoped


_OF_ANOTHER_DECISION = {
    "decision_id_mismatch",
    "execution_plan_id_mismatch",
    "dispatch_authorization_id_mismatch",
}


def refuse_mismatch(user, exc: HTTPException, missing: str) -> None:
    """The service's not-found answer (``missing``) in place of its 409 for a plan, authorization
    or request that is another decision's: the 409 tells that such a row exists."""
    detail = exc.detail.get("detail") if isinstance(exc.detail, dict) else exc.detail
    if _limited(user) and exc.status_code == 409 and detail in _OF_ANOTHER_DECISION:
        raise HTTPException(404, {"detail": missing}) from exc


def visible_queue(user, call):
    """The review queue without the decisions of farms the caller was not given. The service is
    asked for its longest page, so that its cut is not made on the other farms' decisions; when
    that page was full there may be more, and the answer says ``truncated``."""
    if not _limited(user):
        return call

    async def scoped(*, limit: int, **kwargs):
        result = await call(limit=OWNER_PAGE, **kwargs)
        items = result.get("items")
        if not isinstance(items, list) or result.get("count") != len(items):
            return result  # the route refuses it
        cut = {"truncated": True} if len(items) >= OWNER_PAGE else {}
        items = (await visible_rows(user, items))[:limit]
        return {**result, "items": items, "count": len(items), **cut}

    return scoped


GIS_PERMISSIONS = {
    "gis_catalog": Permission.RECOMMENDATION_VIEW,
    "gis_analysis": Permission.RECOMMENDATION_VIEW,
    "gis_export": Permission.FIELD_EDIT,
    "gis_edit": Permission.FIELD_EDIT,
    "gis_cog": Permission.FIELD_EDIT,
}


def gis_allowed(user, farm, link):
    permissions = {Permission.FIELD_VIEW, Permission.RECOMMENDATION_VIEW, GIS_PERMISSIONS[link]}
    return all(allowed_on_server_farm(user, permission, farm) for permission in permissions)


async def visible_workspace_farm(conn, user, field):
    """A farm-specific choice needs an accessible field with an assigned farm."""
    await require_server_farm_scope(conn, user)
    farm = await conn.fetchval(
        "SELECT farm_id FROM fields WHERE tenant_id=$1::uuid AND field_id=$2",
        str(user.tenant_id),
        field,
    )
    if not farm or not allowed_on_server_farm(user, Permission.FIELD_VIEW, farm):
        raise HTTPException(404, "field unavailable")
    return farm


async def require_gis_link(conn, user, field, link):
    farm = await visible_workspace_farm(conn, user, field)
    if (
        not gis_allowed(user, farm, link)
        or not (await enabled_links(conn, str(user.tenant_id), field, [link]))[link]
    ):
        raise HTTPException(403, "GIS operation unavailable")


async def require_workspace_link(user, field, link):
    """Authorize a field before passing a command to its external owner."""
    from api import platform_runtime

    async with platform_runtime.tenant_connection(user) as conn:
        await require_gis_link(conn, user, field, link)


def match_workspace_field(workspace_field, field):
    if workspace_field is not None and (not workspace_field.strip() or workspace_field != field):
        raise HTTPException(422, "GIS field mismatch")


async def require_gis_editor(conn, user, field, workspace_field, *, acquiring=False):
    match_workspace_field(workspace_field, field)
    await refuse_ungranted_field(conn, user, field)
    # Retain personal drafts on farms with no workspace decision (ADR-0064).
    # Once configured, omitting the web parameter must never bypass a decision or lock.
    if workspace_field is None:
        from shared.agronomy.agronomic_settings import read_settings

        bad = set()
        configured = await read_settings(
            conn,
            user.tenant_id,
            field,
            ["links.gis_edit"],
            broken=bad,
        )
        if not configured and not bad:
            return
    await require_gis_link(conn, user, field, "gis_edit")
    if not acquiring and not await conn.fetchval(
        "SELECT 1 FROM geometry_locks WHERE tenant_id=$1::uuid AND field_id=$2 "
        "AND locked_by=$3::uuid AND expires_at>clock_timestamp() FOR UPDATE",
        str(user.tenant_id),
        field,
        person_uuid(user.tenant_id, user.user_id),
    ):
        raise HTTPException(409, "An active lock is required")
