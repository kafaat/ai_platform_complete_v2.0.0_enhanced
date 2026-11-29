"""Approved inspection -> one maintenance work order (Madar #321, v294, live PG, restricted role).

v292 binds the inspector's equipment declaration into the immutable evidence version owned by
field-management-service. v294 links a maintenance work order (an ``equipment_maintenance`` row,
owned by the platform) to that version and its digest, once. This file drives the real code:
field-management-service's hand-off routes produce the approved inspection, and the platform's
``POST /api/v1/equipment/{equipment_id}/maintenance`` with an ``inspection`` reference opens the
work order, over HTTP into both FastAPI apps on a NOBYPASSRLS login role.

Measured here:
* an approved current version opens exactly one work order that carries the version and digest;
  a replay and a concurrent double submit return that same work order and write nothing more;
* a version that was never approved, one superseded by a newer version, and one whose approval no
  longer stands (the task was closed and reopened; the pin's photo changed after the approval)
  are refused with named 409s and leave no row behind;
* equipment of another tenant is invisible (404); equipment other than the declared one, another
  field of the same tenant, a wrong digest, and another tenant's inspection are refused (409);
* the database refuses a second link for the same version (UNIQUE) and an unapproved link (the
  v294 guard) for a direct writer too, and the link is append-only. Negative controls drop the
  constraint / disable the guard inside a rolled-back owner transaction and show the refused
  writes then pass, so the refusals measured here come from them.

The fixture (two tenants, a temporary NOBYPASSRLS role when the URL is privileged, both apps
wired) is the one of ``test_field_task_inspection_live_pg``; equipment rows are seeded by the
schema owner.
"""

from __future__ import annotations

import asyncio
import os
import uuid

import pytest

pytestmark = [pytest.mark.integration]

# Switch read before any import: on a certifying runner a missing dependency must fail the
# module, not importorskip it into a green skip (certification-switch-before-importorskip).
_CERTIFICATION_REQUIRED = os.getenv("INSPECTION_WORK_ORDER_CERTIFICATION_REQUIRED") == "1"

try:
    import asyncpg
    import fastapi  # noqa: F401
    import httpx  # noqa: F401
except ImportError:
    if _CERTIFICATION_REQUIRED:
        raise
    asyncpg = pytest.importorskip("asyncpg")
    pytest.importorskip("httpx")
    pytest.importorskip("fastapi")

from tests_v9 import test_field_task_inspection_live_pg as inspection  # noqa: E402

ADMIN_DSN = inspection.ADMIN_DSN
LINKS = "equipment_maintenance_inspection_links"


async def _probe() -> str:
    if inspection._WHY:
        return inspection._WHY
    conn = await asyncpg.connect(ADMIN_DSN, timeout=5)
    try:
        if await conn.fetchval("SELECT to_regclass($1)", f"public.{LINKS}") is None:
            return f"schema not migrated ({LINKS} missing, v294)"
    finally:
        await conn.close()
    return ""


_WHY = asyncio.run(_probe())
if _WHY and _CERTIFICATION_REQUIRED:
    raise RuntimeError(
        f"INSPECTION_WORK_ORDER_CERTIFICATION_REQUIRED=1 but the live database is unusable: {_WHY}"
    )
pytestmark.append(pytest.mark.skipif(bool(_WHY), reason=f"declared skip (not a pass): {_WHY}"))


class Live(inspection.Live):
    """The inspection fixture plus equipment in both tenants and the v294 rows in cleanup."""

    async def _seed(self):
        await super()._seed()
        suffix = uuid.uuid4().hex[:8]
        self.pump, self.tractor = f"iwo-pump-{suffix}", f"iwo-tractor-{suffix}"
        self.foreign_pump = f"iwo-pumpx-{suffix}"
        for equipment, tenant, kind in (
            (self.pump, self.tenant, "pump"),
            (self.tractor, self.tenant, "tractor"),
            (self.foreign_pump, self.other_tenant, "pump"),
        ):
            await self.admin.execute(
                "INSERT INTO equipment (equipment_id, tenant_id, name, type)"
                " VALUES ($1, $2::uuid, $1, $3)",
                equipment,
                tenant,
                kind,
            )

    async def __aexit__(self, *exc):
        try:
            await self.admin.execute("SET session_replication_role = replica")
            for table in (LINKS, "equipment_maintenance", "equipment", "farm_access_grants"):
                await self.admin.execute(
                    f"DELETE FROM {table} WHERE tenant_id = ANY($1::uuid[])",
                    [self.tenant, self.other_tenant],
                )
            await self.admin.execute("SET session_replication_role = DEFAULT")
        finally:
            await super().__aexit__(*exc)

    async def submit(self, task: str, revision: int, notes: str, equipment: str | None):
        body = {"expected_revision": revision, "action": "submit", "reason": "seen", "notes": notes}
        if equipment is not None:
            body["equipment_id"] = equipment
        res = await self.handoff(task, "finding", "inspector", body)
        assert res.status_code == 200, res.text
        return res.json()["current_evidence"]

    async def approve(self, task: str, revision: int, version: int):
        res = await self.handoff(
            task,
            "finding",
            "reviewer",
            {
                "expected_revision": revision,
                "action": "approve",
                "reason": "pump needs service",
                "evidence_version": version,
            },
        )
        assert res.status_code == 200, res.text
        return res.json()

    async def approved(self, equipment: str | None = None) -> tuple[str, dict]:
        """A pin inspection task whose evidence version 1 declares ``equipment`` and is approved."""
        task = await self.assign()
        accepted = await self.handoff(task, "accept", "inspector", {"expected_revision": 0})
        assert accepted.status_code == 200, accepted.text
        evidence = await self.submit(task, 1, "worn seal", equipment or self.pump)
        await self.approve(task, 2, evidence["version"])
        return task, evidence

    def ref(self, task: str, evidence: dict, **change) -> dict:
        return {
            "field_id": self.field,
            "task_id": task,
            "evidence_version": evidence["version"],
            "evidence_digest": evidence["digest"],
        } | change

    async def work_order(self, equipment: str, ref: dict, *, tenant: str | None = None):
        from core.canonical_schemas import UserRole, UserSchema

        tenant = tenant or self.tenant
        self.acting["user"] = UserSchema(
            user_id=self.users[(tenant, "manager")],
            tenant_id=tenant,
            role=UserRole("manager"),
            name_ar="u",
        )
        return await self.platform.post(
            f"/api/v1/equipment/{equipment}/maintenance",
            json={"kind": "repair", "notes": "from inspection", "inspection": ref},
        )

    async def rows(self, tenant: str | None = None) -> tuple[int, int]:
        tenant = tenant or self.tenant
        maint = await self.admin.fetchval(
            "SELECT count(*) FROM equipment_maintenance WHERE tenant_id=$1::uuid", tenant
        )
        links = await self.admin.fetchval(
            f"SELECT count(*) FROM {LINKS} WHERE tenant_id=$1::uuid", tenant
        )
        return maint, links


def run(coro):
    return asyncio.run(coro)


def _error(res) -> str:
    return res.json()["detail"]["error"]


# ── catalog ─────────────────────────────────────────────────────────────────


def test_link_table_forces_rls_has_the_unique_version_key_and_both_triggers():
    async def target():
        conn = await asyncpg.connect(ADMIN_DSN)
        try:
            rls = await conn.fetchrow(
                "SELECT relrowsecurity, relforcerowsecurity FROM pg_class WHERE oid = $1::regclass",
                LINKS,
            )
            unique = await conn.fetchval(
                "SELECT pg_get_constraintdef(oid) FROM pg_constraint"
                " WHERE conrelid = $1::regclass AND conname = 'inspection_work_order_once_uq'",
                LINKS,
            )
            triggers = await conn.fetch(
                "SELECT tgname FROM pg_trigger WHERE tgrelid = $1::regclass AND NOT tgisinternal",
                LINKS,
            )
            return rls, unique, {t["tgname"] for t in triggers}
        finally:
            await conn.close()

    rls, unique, triggers = run(target())
    assert (rls["relrowsecurity"], rls["relforcerowsecurity"]) == (True, True)
    assert unique == "UNIQUE (tenant_id, task_id, evidence_version)"
    assert triggers == {"inspection_work_order_link_guard", "inspection_work_order_link_immutable"}


# ── the route ───────────────────────────────────────────────────────────────


def test_approved_inspection_opens_one_work_order_that_carries_version_and_digest():
    async def target():
        async with Live() as live:
            task, evidence = await live.approved()
            ref = live.ref(task, evidence)
            first = await live.work_order(live.pump, ref)
            assert first.status_code == 201, first.text
            body = first.json()
            assert body["replayed"] is False
            assert body["inspection"] == ref
            link = await live.admin.fetchrow(
                f"SELECT * FROM {LINKS} WHERE maintenance_id=$1", body["maintenance_id"]
            )
            assert link["tenant_id"] == uuid.UUID(live.tenant)
            assert (link["equipment_id"], link["field_id"], str(link["task_id"])) == (
                live.pump,
                live.field,
                task,
            )
            assert link["evidence_version"] == evidence["version"]
            assert link["evidence_digest"].strip() == evidence["digest"]
            assert link["created_by"] == live.users[(live.tenant, "manager")]
            maint = await live.admin.fetchrow(
                "SELECT equipment_id, kind, status, performed_date FROM equipment_maintenance"
                " WHERE maintenance_id=$1",
                body["maintenance_id"],
            )
            assert dict(maint) == {
                "equipment_id": live.pump,
                "kind": "repair",
                "status": "planned",
                "performed_date": None,
            }
            replay = await live.work_order(live.pump, ref)
            assert replay.status_code == 201, replay.text
            assert replay.json()["maintenance_id"] == body["maintenance_id"]
            assert replay.json()["replayed"] is True
            assert await live.rows() == (1, 1)
            # The read path carries the link too; a work order without one keeps the old shape.
            plain = await live.platform.post(
                f"/api/v1/equipment/{live.pump}/maintenance",
                json={"kind": "inspection", "notes": "routine"},
            )
            assert plain.status_code == 201, plain.text
            listed = await live.platform.get(f"/api/v1/equipment/{live.pump}/maintenance")
            assert listed.status_code == 200, listed.text
            by_id = {row["maintenance_id"]: row for row in listed.json()}
            assert by_id[body["maintenance_id"]]["inspection"] == ref
            assert "inspection" not in by_id[plain.json()["maintenance_id"]]
            await live.admin.execute(
                "DELETE FROM equipment_maintenance WHERE maintenance_id=$1",
                plain.json()["maintenance_id"],
            )
            # A replay naming the same version with another digest is a conflict, not a replay.
            other = await live.work_order(
                live.pump, live.ref(task, evidence, evidence_digest="0" * 64)
            )
            assert other.status_code == 409, other.text
            assert _error(other) == "inspection_work_order_reference_mismatch"
            assert await live.rows() == (1, 1)

    run(target())


def test_concurrent_double_submit_opens_one_work_order():
    async def target():
        async with Live() as live:
            task, evidence = await live.approved()
            ref = live.ref(task, evidence)
            results = await asyncio.gather(*(live.work_order(live.pump, ref) for _ in range(2)))
            assert [r.status_code for r in results] == [201, 201], [r.text for r in results]
            ids = {r.json()["maintenance_id"] for r in results}
            assert len(ids) == 1
            assert sorted(r.json()["replayed"] for r in results) == [False, True]
            assert await live.rows() == (1, 1)

    run(target())


def test_unapproved_and_superseded_versions_are_refused():
    async def target():
        async with Live() as live:
            task = await live.assign()
            accepted = await live.handoff(task, "accept", "inspector", {"expected_revision": 0})
            assert accepted.status_code == 200, accepted.text
            v1 = await live.submit(task, 1, "worn seal", live.pump)
            pending = await live.work_order(live.pump, live.ref(task, v1))
            assert pending.status_code == 409, pending.text
            assert _error(pending) == "inspection_approval_required"
            await live.approve(task, 2, v1["version"])
            # The inspector records a newer finding after the approval: v1 is superseded.
            v2 = await live.submit(task, 3, "seal and bearing", live.pump)
            assert v2["version"] == v1["version"] + 1
            stale = await live.work_order(live.pump, live.ref(task, v1))
            assert stale.status_code == 409, stale.text
            assert _error(stale) == "inspection_version_superseded"
            unreviewed = await live.work_order(live.pump, live.ref(task, v2))
            assert _error(unreviewed) == "inspection_approval_required"
            assert await live.rows() == (0, 0)
            await live.approve(task, 4, v2["version"])
            ok = await live.work_order(live.pump, live.ref(task, v2))
            assert ok.status_code == 201, ok.text
            assert await live.rows() == (1, 1)

    run(target())


def test_a_replay_stays_idempotent_after_the_version_is_superseded_or_revoked():
    """Pinned on purpose: the replay is answered from the link before the guard, so a work order
    opened while its version was current and approved is returned again (201, replayed) after a
    newer version or a reopen; no second work order, and the new version opens its own once
    approved. The response carries no "current" flag (the platform reads no inspection table)."""

    async def target():
        async with Live() as live:
            task, v1 = await live.approved()
            first = await live.work_order(live.pump, live.ref(task, v1))
            assert first.status_code == 201, first.text
            v2 = await live.submit(task, 3, "seal and bearing", live.pump)
            stale = await live.work_order(live.pump, live.ref(task, v1))
            assert stale.status_code == 201, stale.text
            assert (stale.json()["maintenance_id"], stale.json()["replayed"]) == (
                first.json()["maintenance_id"],
                True,
            )
            assert "current" not in stale.json()
            assert await live.rows() == (1, 1)
            await live.approve(task, 4, v2["version"])
            second = await live.work_order(live.pump, live.ref(task, v2))
            assert second.status_code == 201, second.text
            assert second.json()["maintenance_id"] != first.json()["maintenance_id"]
            assert await live.rows() == (2, 2)

        async with Live() as live:
            task, evidence = await live.approved()
            ref = live.ref(task, evidence)
            first = await live.work_order(live.pump, ref)
            assert first.status_code == 201, first.text
            assert (await live.patch(task, {"status": "completed"})).status_code == 200
            assert (await live.patch(task, {"status": "pending"})).status_code == 200
            revoked = await live.work_order(live.pump, ref)
            assert revoked.status_code == 201, revoked.text
            assert revoked.json()["maintenance_id"] == first.json()["maintenance_id"]
            assert revoked.json()["replayed"] is True
            assert await live.rows() == (1, 1)

    run(target())


def test_revoked_approvals_are_refused():
    async def target():
        async with Live() as live:
            task, evidence = await live.approved()
            ref = live.ref(task, evidence)
            # Closed on the approval, then reopened: v277 appends 'reopen', the approval no
            # longer stands for a work order either.
            closed = await live.patch(task, {"status": "completed"})
            assert closed.status_code == 200, closed.text
            reopened = await live.patch(task, {"status": "pending"})
            assert reopened.status_code == 200, reopened.text
            revoked = await live.work_order(live.pump, ref)
            assert revoked.status_code == 409, revoked.text
            assert _error(revoked) == "inspection_approval_revoked"
            assert await live.rows() == (0, 0)

        async with Live() as live:
            task, evidence = await live.approved()
            # A photo added to the pin after the approval: v277's SH002 condition.
            await live.photo("c" * 64)
            changed = await live.work_order(live.pump, live.ref(task, evidence))
            assert changed.status_code == 409, changed.text
            assert _error(changed) == "inspection_approval_revoked"
            assert await live.rows() == (0, 0)

    run(target())


def test_foreign_tenant_and_foreign_field_equipment_are_refused():
    async def target():
        async with Live() as live:
            # The declaration is the inspector's word only: another tenant's equipment id
            # is invisible to this tenant, so no work order is opened on it.
            task, evidence = await live.approved(equipment=live.foreign_pump)
            foreign = await live.work_order(live.foreign_pump, live.ref(task, evidence))
            assert foreign.status_code == 404, foreign.text
            assert await live.rows() == (0, 0)
            assert await live.rows(live.other_tenant) == (0, 0)

        async with Live() as live:
            task, evidence = await live.approved()
            cases = {
                "other_equipment": (live.tractor, live.ref(task, evidence), None),
                "other_field": (live.pump, live.ref(task, evidence, field_id=live.field2), None),
                "wrong_digest": (
                    live.pump,
                    live.ref(task, evidence, evidence_digest="f" * 64),
                    None,
                ),
                "other_tenant_caller": (
                    live.foreign_pump,
                    live.ref(task, evidence),
                    live.other_tenant,
                ),
            }
            for name, (equipment, ref, tenant) in cases.items():
                res = await live.work_order(equipment, ref, tenant=tenant)
                assert res.status_code == 409, (name, res.text)
                assert _error(res) == "inspection_work_order_reference_mismatch", name
            assert await live.rows() == (0, 0)
            assert await live.rows(live.other_tenant) == (0, 0)

    run(target())


def test_farm_scope_hides_the_link_from_a_caller_who_cannot_see_the_field(monkeypatch):
    """v287's farm scope reaches the link as it reaches field_tasks (RESTRICTIVE policy).

    Under enforcement a manager without a grant for the field's farm cannot replay the work
    order into existence, nor read its inspection reference from the maintenance list; the
    work order itself (equipment is tenant-wide) stays listed without it. With a grant the
    replay returns the same work order.
    """

    async def target():
        async with Live() as live:
            task, evidence = await live.approved()
            ref = live.ref(task, evidence)
            first = await live.work_order(live.pump, ref)
            assert first.status_code == 201, first.text
            work_order = first.json()["maintenance_id"]
            monkeypatch.setenv("SAHOOL_FARM_SCOPE_ENFORCE", "1")
            blind = await live.work_order(live.pump, ref)
            assert blind.status_code == 409, blind.text
            assert _error(blind) == "inspection_work_order_reference_mismatch"
            assert "maintenance_id" not in blind.json()["detail"]
            listed = await live.platform.get(f"/api/v1/equipment/{live.pump}/maintenance")
            assert listed.status_code == 200, listed.text
            assert [row["maintenance_id"] for row in listed.json()] == [work_order]
            assert "inspection" not in listed.json()[0]
            assert await live.rows() == (1, 1)
            await live.admin.execute(
                "INSERT INTO farm_access_grants (tenant_id, user_id, farm_id, granted_by)"
                " VALUES ($1::uuid, $2, $3, 'iwo-test')",
                live.tenant,
                live.users[(live.tenant, "manager")],
                live.farm,
            )
            granted = await live.work_order(live.pump, ref)
            assert granted.status_code == 201, granted.text
            assert (granted.json()["maintenance_id"], granted.json()["replayed"]) == (
                work_order,
                True,
            )
            listed = await live.platform.get(f"/api/v1/equipment/{live.pump}/maintenance")
            assert listed.json()[0]["inspection"] == ref
            assert await live.rows() == (1, 1)

    run(target())


def test_link_table_carries_the_farm_scope_policy_with_a_negative_control():
    """The restricted role under enforcement and without a grant sees no link; with the
    policy dropped (owner transaction, rolled back) the same role sees it."""

    async def target():
        async with Live() as live:
            task, evidence = await live.approved()
            assert (await live.work_order(live.pump, live.ref(task, evidence))).status_code == 201
            policy = await live.admin.fetchrow(
                "SELECT permissive, cmd FROM pg_policies"
                " WHERE tablename = $1 AND policyname = 'sc_farm_scope'",
                LINKS,
            )
            assert dict(policy) == {"permissive": "RESTRICTIVE", "cmd": "ALL"}
            check = await asyncpg.connect(live.app_dsn)
            try:
                app_role = await check.fetchval("SELECT current_user")
            finally:
                await check.close()

            async def visible(conn, enforce: str) -> int:
                await conn.execute(
                    "SELECT set_config('app.current_tenant', $1, true),"
                    " set_config('app.current_user_id', $2, true),"
                    " set_config('app.current_role', 'manager', true),"
                    " set_config('app.enforce_farm_scope', $3, true)",
                    live.tenant,
                    live.users[(live.tenant, "manager")],
                    enforce,
                )
                return await conn.fetchval(f"SELECT count(*) FROM {LINKS}")

            app = await asyncpg.connect(live.app_dsn)
            try:
                async with app.transaction():
                    assert await visible(app, "off") == 1
                async with app.transaction():
                    assert await visible(app, "on") == 0
            finally:
                await app.close()
            tx = live.admin.transaction()
            await tx.start()
            try:
                await live.admin.execute(f"DROP POLICY sc_farm_scope ON {LINKS}")
                await live.admin.execute(f'SET LOCAL ROLE "{app_role}"')
                assert await visible(live.admin, "on") == 1
            finally:
                await tx.rollback()

    run(target())


# ── the database, for any writer ────────────────────────────────────────────


async def _direct_link(conn, live, task: str, evidence: dict, maintenance_id: str):
    await conn.execute(
        "INSERT INTO equipment_maintenance (maintenance_id, tenant_id, equipment_id, kind)"
        " VALUES ($1, $2::uuid, $3, 'repair')",
        maintenance_id,
        live.tenant,
        live.pump,
    )
    await conn.execute(
        f"INSERT INTO {LINKS} (maintenance_id, tenant_id, equipment_id, field_id, task_id,"
        " evidence_version, evidence_digest, created_by)"
        " VALUES ($1, $2::uuid, $3, $4, $5::uuid, $6, $7, $8)",
        maintenance_id,
        live.tenant,
        live.pump,
        live.field,
        task,
        evidence["version"],
        evidence["digest"],
        live.users[(live.tenant, "manager")],
    )


def test_database_refuses_a_second_link_and_an_unapproved_link_with_negative_controls():
    async def target():
        async with Live() as live:
            task, evidence = await live.approved()
            first = await live.work_order(live.pump, live.ref(task, evidence))
            assert first.status_code == 201, first.text
            app = await asyncpg.connect(live.app_dsn)
            try:
                tx = app.transaction()
                await tx.start()
                try:
                    await app.execute(
                        "SELECT set_config('app.current_tenant', $1, true),"
                        " set_config('app.current_user_id', $2, true)",
                        live.tenant,
                        live.users[(live.tenant, "manager")],
                    )
                    # The restricted role sees its tenant's one link, and a direct second
                    # work order for the same version is refused by the database itself.
                    assert await app.fetchval(f"SELECT count(*) FROM {LINKS}") == 1
                    with pytest.raises(asyncpg.UniqueViolationError) as twice:
                        await _direct_link(app, live, task, evidence, "mnt_direct_second")
                    assert twice.value.constraint_name == "inspection_work_order_once_uq"
                finally:
                    await tx.rollback()
            finally:
                await app.close()
            with pytest.raises(asyncpg.PostgresError) as frozen:
                await live.admin.execute(
                    f"UPDATE {LINKS} SET evidence_version = evidence_version WHERE task_id=$1::uuid",
                    task,
                )
            assert frozen.value.sqlstate == "55000"
            # Negative control: without the UNIQUE constraint the same second link passes.
            tx = live.admin.transaction()
            await tx.start()
            try:
                await live.admin.execute(
                    f"ALTER TABLE {LINKS} DROP CONSTRAINT inspection_work_order_once_uq"
                )
                await _direct_link(live.admin, live, task, evidence, "mnt_control_second")
                assert (
                    await live.admin.fetchval(
                        f"SELECT count(*) FROM {LINKS} WHERE task_id=$1::uuid", task
                    )
                    == 2
                )
            finally:
                await tx.rollback()
            assert await live.rows() == (1, 1)

        async with Live() as live:
            task = await live.assign()
            accepted = await live.handoff(task, "accept", "inspector", {"expected_revision": 0})
            assert accepted.status_code == 200, accepted.text
            unapproved = await live.submit(task, 1, "worn seal", live.pump)
            tx = live.admin.transaction()
            await tx.start()
            try:
                with pytest.raises(asyncpg.PostgresError) as guarded:
                    async with live.admin.transaction():
                        await _direct_link(live.admin, live, task, unapproved, "mnt_guarded")
                assert guarded.value.sqlstate == "SH009"
                # Negative control: with the guard disabled the same unapproved link passes.
                await live.admin.execute(
                    f"ALTER TABLE {LINKS} DISABLE TRIGGER inspection_work_order_link_guard"
                )
                await _direct_link(live.admin, live, task, unapproved, "mnt_unguarded")
                assert (
                    await live.admin.fetchval(
                        f"SELECT count(*) FROM {LINKS} WHERE task_id=$1::uuid", task
                    )
                    == 1
                )
            finally:
                await tx.rollback()
            assert await live.rows() == (0, 0)

    run(target())
