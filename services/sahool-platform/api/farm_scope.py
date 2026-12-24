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
  tenant-wide on purpose;
* going through ``tenant_connection`` is not enough where the table has no farm policy, and does
  nothing where decision-service answers. With the flag on, a manager granted farm A alone could
  still act on farm B (measured 2026-12-24) through all manual irrigation routes, and record,
  review and approve decisions and see their review queue. The follow-up that puts these under
  the scope holds the full list; the flag stays off until it is deployed;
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

from core.authorization import Permission, authorize, farm_restriction
from fastapi import HTTPException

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


async def require_server_farm_scope(conn, user) -> None:
    """Hydrate ``user``'s farm scope from the server for a reader that limits by farm, whatever
    ``SAHOOL_FARM_SCOPE_ENFORCE`` says (F180-N06, ADR-0053).

    An absent scope never means every farm: the owner keeps every farm of the tenant (as
    :func:`load_farm_scope` and ``sc_farm_visible`` define it), any other role gets exactly its
    active grants, and no grant means no farm. Without v287 a non-owner's farms cannot be known,
    so the request is refused (503) rather than widened. Called inside ``tenant_connection``
    (the grant read is under RLS). It does not set ``app.enforce_farm_scope``: the RLS switch
    stays with the operator flag.
    """
    if user.farm_scope_loaded:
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
