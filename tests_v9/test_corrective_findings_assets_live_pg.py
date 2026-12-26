"""Corrective findings, asset register and as-built records on a live PostgreSQL (v320, ADR-0057).

field-management-service's real app over HTTP, with the identity headers nginx injects, on a
migrated database through the restricted NOBYPASSRLS role; and raw SQL as that same role, to show
that the database refuses what the service would refuse. The inspection evidence behind every
finding is produced by the service's own hand-off routes, never inserted.

Covered: another tenant, another farm, the same person doing and verifying, closing without later
evidence, a request sent twice, two concurrent transitions, a second round after a reopen, the
farm of a referenced row, designs that are not the asset's, and v320 applied twice.

The schema owner seeds only what other services write (users, farms, fields, pins, grants,
equipment and its maintenance, irrigation rows).
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

pytestmark = [pytest.mark.integration]

# Read before any import: on a certifying runner a missing dependency fails, it does not skip.
_REQUIRED = os.getenv("CORRECTIVE_FINDINGS_CERTIFICATION_REQUIRED") == "1"

try:
    import asyncpg
    import fastapi
    import httpx
except ImportError:
    if _REQUIRED:
        raise
    asyncpg = pytest.importorskip("asyncpg")
    httpx = pytest.importorskip("httpx")
    fastapi = pytest.importorskip("fastapi")

ROOT = Path(__file__).resolve().parents[1]
FM_MAIN = ROOT / "services" / "field-management-service" / "main.py"
MIGRATION = ROOT / "migrations" / "v320_corrective_findings_assets_as_built.sql"
DSN = os.getenv(
    "TEST_DATABASE_URL", "postgresql://sahool_app_test:app_test_password@127.0.0.1:5433/sahool_test"
)
ADMIN_DSN = os.getenv("TEST_DATABASE_ADMIN_URL", DSN)
TOKEN = "corrective-live-" + uuid.uuid4().hex
DONE_REQUIRED = "done_maintenance_required"
TABLES = (
    "corrective_findings",
    "corrective_finding_events",
    "farm_assets",
    "farm_asset_revisions",
    "asset_as_built_versions",
)
PEOPLE = {
    "owner": "owner",
    "manager": "manager",
    "reviewer": "agronomist",
    "reviewer2": "agronomist",
    "worker": "worker",
    "inspector": "worker",
    "stranger": "manager",  # active in the tenant, holds no grant on the farm
}


async def _probe() -> str:
    try:
        admin = await asyncpg.connect(ADMIN_DSN, timeout=5)
        app = await asyncpg.connect(DSN, timeout=5)
    except Exception as exc:  # noqa: BLE001 - any failure means "no database here"
        return f"{type(exc).__name__}: {exc}"
    flags = "SELECT rolsuper OR rolbypassrls FROM pg_roles WHERE rolname = current_user"
    try:
        for table in TABLES:
            if await admin.fetchval("SELECT to_regclass($1)", f"public.{table}") is None:
                return f"schema not migrated ({table} missing)"
        if not await admin.fetchval(flags):
            return "TEST_DATABASE_ADMIN_URL must name the schema owner"
        if await app.fetchval(flags):
            return "TEST_DATABASE_URL must name the restricted NOBYPASSRLS role"
    finally:
        await admin.close()
        await app.close()
    return ""


_WHY = asyncio.run(_probe())
if _WHY and _REQUIRED:
    raise RuntimeError(f"CORRECTIVE_FINDINGS_CERTIFICATION_REQUIRED=1 but: {_WHY}")
pytestmark.append(pytest.mark.skipif(bool(_WHY), reason=f"declared skip (not a pass): {_WHY}"))


def run(coro):
    return asyncio.run(coro)


def due(days=3):
    return (datetime.now(UTC) + timedelta(days=days)).replace(microsecond=0).isoformat()


class Live:
    """Two tenants, two farms in the first, and the service wired to the restricted role."""

    async def __aenter__(self):
        self.admin = await asyncpg.connect(ADMIN_DSN)
        self.tenant, self.other = str(uuid.uuid4()), str(uuid.uuid4())
        tag = uuid.uuid4().hex[:8]
        self.farm, self.farm2, self.farmx = (f"cf-farm{n}-{tag}" for n in ("", "2", "x"))
        self.field, self.field2, self.fieldx = (f"cf-field{n}-{tag}" for n in ("", "2", "x"))
        self.equipment, self.equipment2 = f"cf-eq-{tag}", f"cf-eq2-{tag}"
        self.users = {}
        try:
            await self._seed()
        except BaseException:
            await self._clean()
            raise
        self._env = pytest.MonkeyPatch()
        self._env.setenv("DATABASE_URL", DSN)
        self._env.setenv("FIELD_TASKS_SERVICE_TOKEN", TOKEN)
        spec = importlib.util.spec_from_file_location("fm_corrective_live_main", FM_MAIN)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        self.http = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=module.app, raise_app_exceptions=False),
            base_url="http://fm/internal/field-tasks",
            timeout=60,
        )
        return self

    async def _seed(self):
        a = self.admin
        for tenant in (self.tenant, self.other):
            for name, role in PEOPLE.items():
                self.users[(tenant, name)] = str(
                    await a.fetchval(
                        "INSERT INTO users (email, password_hash, full_name, role, tenant_id, active)"
                        " VALUES ($1, 'x', $2, $3, $4::uuid, true) RETURNING id",
                        f"{name}.{uuid.uuid4().hex[:10]}@example.org",
                        name,
                        role,
                        tenant,
                    )
                )
        for farm, field, tenant in (
            (self.farm, self.field, self.tenant),
            (self.farm2, self.field2, self.tenant),
            (self.farmx, self.fieldx, self.other),
        ):
            await a.execute(
                "INSERT INTO farms (farm_id, tenant_id, name) VALUES ($1, $2::uuid, $1)",
                farm,
                tenant,
            )
            await a.execute(
                "INSERT INTO fields (field_id, name, farm_id, tenant_id) VALUES ($1,$1,$2,$3::uuid)",
                field,
                farm,
                tenant,
            )
        for tenant, farm in ((self.tenant, self.farm), (self.other, self.farmx)):
            for name in PEOPLE:
                if name not in ("owner", "stranger"):
                    await a.execute(
                        "INSERT INTO farm_access_grants (tenant_id, user_id, farm_id, granted_by)"
                        " VALUES ($1::uuid, $2, $3, 'test-seed')",
                        tenant,
                        self.users[(tenant, name)],
                        farm,
                    )
        for equipment in (self.equipment, self.equipment2):
            await a.execute(
                "INSERT INTO equipment (equipment_id, tenant_id, name, type)"
                " VALUES ($1, $2::uuid, 'Pump A', 'pump')",
                equipment,
                self.tenant,
            )

    async def _clean(self):
        a = self.admin
        await a.execute("SET session_replication_role = replica")
        for table in (
            "asset_as_built_versions",
            "corrective_finding_events",
            "corrective_findings",
            "farm_asset_revisions",
            "farm_assets",
            "inspection_handoffs",
            "inspection_evidence_versions",
            "task_cost_history",
            "field_tasks",
            "scouting_pins",
            "irrigation_system_specifications",
            "irrigation_hydraulic_nodes",
            "irrigation_wells",
            "irrigation_water_sources",
            "irrigation_projects",
            "equipment_maintenance",
            "equipment",
            "farm_access_grants",
            "fields",
            "farms",
            "users",
        ):
            await a.execute(
                f"DELETE FROM {table} WHERE tenant_id = ANY($1::uuid[])", [self.tenant, self.other]
            )
        await a.execute("SET session_replication_role = DEFAULT")
        await a.close()

    async def __aexit__(self, *exc):
        await self.http.aclose()
        self._env.undo()
        await self._clean()

    def uid(self, name, tenant=None):
        return self.users[(tenant or self.tenant, name)]

    def headers(self, name, tenant=None):
        return {
            "X-Field-Tasks-Token": TOKEN,
            "X-Tenant-Id": tenant or self.tenant,
            "X-User-Id": self.uid(name, tenant),
            "X-User-Role": PEOPLE[name],
        }

    async def post(self, name, path, body, *, status=200, tenant=None):
        res = await self.http.post(path, json=body, headers=self.headers(name, tenant))
        assert res.status_code == status, f"{res.status_code} {res.text}"
        return res.json()

    async def get(self, name, path, *, status=200, tenant=None):
        res = await self.http.get(path, headers=self.headers(name, tenant))
        assert res.status_code == status, f"{res.status_code} {res.text}"
        return res.json()

    @staticmethod
    async def refused(call, detail):
        body = await call
        assert body["detail"] == detail, body

    async def inspection(
        self, *, equipment=None, inspector="inspector", approve_by="reviewer", field=None
    ):
        """(task_id, version) of an inspection evidence version made by the hand-off routes."""
        field = field or self.field
        pin = f"cf-pin-{uuid.uuid4().hex[:10]}"
        await self.admin.execute(
            "INSERT INTO scouting_pins (pin_id, tenant_id, field_id, lat, lng, issue_category)"
            " VALUES ($1, $2::uuid, $3, 15.3, 44.2, 'pest')",
            pin,
            self.tenant,
            field,
        )
        assigned = await self.post(
            "manager",
            f"/fields/{field}/pins/{pin}/inspection-task",
            {"assigned_to": int(self.uid(inspector)), "due_at": due()},
        )
        task = assigned["task"]["task_id"]
        base = f"/fields/{field}/tasks/{task}/handoff"
        await self.post(inspector, f"{base}/accept", {"expected_revision": 0})
        finding = {"expected_revision": 1, "action": "submit", "reason": "visited", "notes": pin}
        if equipment:
            finding["equipment_id"] = equipment
        await self.post(inspector, f"{base}/finding", finding)
        if approve_by:
            await self.post(
                approve_by,
                f"{base}/finding",
                {
                    "expected_revision": 2,
                    "action": "approve",
                    "reason": "agreed",
                    "evidence_version": 1,
                },
            )
        return task, 1

    def raise_body(self, evidence, **over):
        task, version = evidence
        return {
            "client_operation_id": str(uuid.uuid4()),
            "source_task_id": task,
            "source_evidence_version": version,
            "severity": "major",
            "title": "Joint leaks",
            "note": "Water at the flange",
            "owner_user_id": int(self.uid("worker")),
            "due_at": due(),
        } | over

    @property
    def findings(self):
        return f"/fields/{self.field}/corrective-findings"

    async def finding(self, *, equipment=None, **over):
        evidence = await self.inspection(equipment=equipment)
        return await self.post("reviewer", self.findings, self.raise_body(evidence, **over))

    async def act(self, name, finding, action, *, status=200, **fields):
        body = {
            "expected_revision": finding["revision"],
            "action": action,
            "note": action,
        } | fields
        return await self.post(
            name, f"{self.findings}/{finding['finding_id']}/actions", body, status=status
        )

    async def planned(self, finding, owner="worker", **over):
        return await self.act(
            "manager",
            finding,
            "plan",
            owner_user_id=int(self.uid(owner)),
            **{"due_at": due()} | over,
        )

    async def copy_findings_to_the_other_tenant(self):
        """The same findings there, on its own field; only a pass over two tenants needs them."""
        async with self.admin.transaction():
            await self.admin.execute("SET LOCAL session_replication_role = replica")
            for table in ("corrective_findings", "corrective_finding_events"):
                columns = await self.admin.fetchval(
                    "SELECT string_agg(quote_ident(attname), ', ' ORDER BY attnum)"
                    " FROM pg_attribute WHERE attrelid = $1::text::regclass AND attnum > 0"
                    " AND NOT attisdropped AND attgenerated = '' AND attidentity = ''",
                    table,
                )
                await self.admin.execute(
                    f"INSERT INTO {table} ({columns}) SELECT {columns} FROM"
                    f" (SELECT (jsonb_populate_record(t, jsonb_build_object('tenant_id', $2::text,"
                    f" 'field_id', $3::text, 'farm_id', $4::text,"
                    f" 'finding_id', md5(t.finding_id::text)::uuid))).* FROM {table} t"
                    " WHERE tenant_id = $1::uuid) copied",
                    self.tenant,
                    self.other,
                    self.fieldx,
                    self.farmx,
                )

    async def done(self, owner="worker"):
        finding = await self.planned(await self.finding(), owner)
        return await self.act(owner, finding, "complete")

    async def maintenance(self, equipment, status="done", days_ago=0):
        """A row of the platform's maintenance log, which this service only reads."""
        name = f"cf-m-{uuid.uuid4().hex[:10]}"
        await self.admin.execute(
            "INSERT INTO equipment_maintenance (maintenance_id, tenant_id, equipment_id, kind,"
            " status, performed_date) VALUES ($1,$2::uuid,$3,'repair',$4,$5)",
            name,
            self.tenant,
            equipment,
            status,
            datetime.now(UTC).date() - timedelta(days=days_ago) if status == "done" else None,
        )
        return name

    async def as_role(self, name, statement, *args, enforce=False, tenant=None):
        """One statement as the restricted role with the caller's GUCs, rolled back."""
        conn = await asyncpg.connect(DSN)
        try:
            tx = conn.transaction()
            await tx.start()
            try:
                await conn.execute(
                    "SELECT set_config('app.current_tenant', $1, true),"
                    " set_config('app.current_user_id', $2, true),"
                    " set_config('app.current_role', $3, true),"
                    " set_config('app.enforce_farm_scope', $4, true)",
                    tenant or self.tenant,
                    self.uid(name, tenant),
                    PEOPLE[name],
                    "on" if enforce else "",
                )
                return await conn.fetch(statement, *args)
            finally:
                await tx.rollback()
        finally:
            await conn.close()

    async def sql_refused(self, name, code, statement, *args, **kw):
        with pytest.raises(asyncpg.PostgresError) as err:
            await self.as_role(name, statement, *args, **kw)
        assert code in (err.value.sqlstate, str(err.value)), (err.value.sqlstate, str(err.value))


EVENT = (
    "INSERT INTO corrective_finding_events (tenant_id, field_id, finding_id, revision, action,"
    " owner_user_id, due_at, actor, note, evidence_task_id, evidence_version, evidence_digest)"
    " SELECT e.tenant_id, e.field_id, e.finding_id, e.revision + 1, $2, e.owner_user_id, e.due_at,"
    " $3, 'raw', v.task_id, v.version, v.digest FROM corrective_finding_events e"
    " LEFT JOIN inspection_evidence_versions v ON v.task_id = $4::uuid"
    " WHERE e.finding_id = $1::uuid ORDER BY e.revision DESC LIMIT 1"
)


# ── the whole path ──────────────────────────────────────────────────────────


def test_a_finding_goes_from_reviewed_evidence_to_verified_closure_and_back():
    async def target():
        async with Live() as s:
            finding = await s.finding(standard_ref="FAO-29@1985", clause_id="T1.boron")
            assert (finding["state"], finding["revision"]) == ("open", 1)
            assert finding["farm_id"] == s.farm
            assert finding["clause_basis"] == "declared_not_checked"
            planned = await s.planned(finding)
            assert planned["state"] == "action_planned"
            assert planned["owner_user_id"] == s.uid("worker")
            done = await s.act("worker", planned, "complete")
            assert done["allowed_actions"] == []

            later, version = await s.inspection()
            closed = await s.act(
                "reviewer2", done, "close", evidence_task_id=later, evidence_version=version
            )
            assert closed["state"] == "closed"
            assert closed["events"][-1]["evidence_digest"]
            again = await s.act("reviewer", closed, "reopen")
            assert again["state"] == "reopened"
            # A second round needs its own action and its own later evidence.
            done = await s.act("worker", await s.planned(again), "complete")
            await s.refused(
                s.act(
                    "reviewer2",
                    done,
                    "close",
                    evidence_task_id=later,
                    evidence_version=version,
                    status=409,
                ),
                "closing_evidence_predates_action",
            )
            read = await s.get("worker", f"{s.findings}/{finding['finding_id']}")
            assert [e["action"] for e in read["events"]] == [
                "raise",
                "plan",
                "complete",
                "close",
                "reopen",
                "plan",
                "complete",
            ]
            listed = await s.get("worker", f"{s.findings}?state=action_done")
            assert [f["finding_id"] for f in listed["findings"]] == [finding["finding_id"]]
            assert (await s.get("worker", f"{s.findings}?overdue=true"))["findings"] == []

    run(target())


def test_a_finding_needs_the_current_approved_evidence():
    async def target():
        async with Live() as s:
            unreviewed = await s.inspection(approve_by=None)
            await s.refused(
                s.post("reviewer", s.findings, s.raise_body(unreviewed), status=409),
                "finding_source_not_reviewed",
            )
            # A newer version, still unreviewed, supersedes the approved one.
            task, _ = await s.inspection()
            base = f"/fields/{s.field}/tasks/{task}/handoff"
            await s.post(
                "inspector",
                f"{base}/finding",
                {"expected_revision": 3, "action": "submit", "reason": "again", "notes": "v2"},
            )
            await s.refused(
                s.post("reviewer", s.findings, s.raise_body((task, 1)), status=409),
                "finding_source_not_reviewed",
            )
            # The worker's role does not raise findings, and an owner must be able to act.
            await s.post("worker", s.findings, s.raise_body((task, 1)), status=403)
            approved = await s.inspection()
            await s.refused(
                s.post(
                    "reviewer",
                    s.findings,
                    s.raise_body(approved, owner_user_id=2147483600),
                    status=422,
                ),
                "action_owner_not_available",
            )

    run(target())


# ── separation of duties and later evidence ─────────────────────────────────


def test_the_person_who_did_the_action_cannot_verify_it():
    async def target():
        async with Live() as s:
            done = await s.done(owner="reviewer")
            task, version = await s.inspection(approve_by="reviewer2")
            named = {"evidence_task_id": task, "evidence_version": version}
            await s.refused(
                s.act("reviewer", done, "close", status=403, **named), "self_verification_refused"
            )
            # Nor does evidence that this person approved count, whoever closes.
            own, version = await s.inspection(approve_by="reviewer")
            await s.refused(
                s.act(
                    "reviewer2",
                    done,
                    "close",
                    status=403,
                    evidence_task_id=own,
                    evidence_version=version,
                ),
                "closing_evidence_reviewed_by_action_owner",
            )
            # The database refuses the same without the service.
            fid = done["finding_id"]
            await s.sql_refused(
                "reviewer",
                "self_verification_refused",
                EVENT,
                fid,
                "close",
                s.uid("reviewer"),
                task,
            )
            # And nobody writes an event in someone else's name.
            await s.sql_refused("reviewer", "42501", EVENT, fid, "close", s.uid("reviewer2"), task)
            closed = await s.act("reviewer2", done, "close", **named)
            assert closed["state"] == "closed"

    run(target())


def test_only_the_named_owner_completes_and_only_in_order():
    async def target():
        async with Live() as s:
            finding = await s.finding()
            await s.refused(
                s.act("worker", finding, "complete", status=409), "finding_transition_not_allowed"
            )
            planned = await s.planned(finding)
            await s.refused(
                s.act("inspector", planned, "complete", status=403), "action_owner_required"
            )
            await s.sql_refused(
                "inspector",
                "action_owner_required",
                EVENT,
                finding["finding_id"],
                "complete",
                s.uid("inspector"),
                None,
            )
            await s.act("worker", planned, "plan", owner_user_id=1, due_at=due(), status=403)

    run(target())


def test_closing_needs_reviewed_evidence_recorded_after_the_action():
    async def target():
        async with Live() as s:
            early, version = await s.inspection()
            done = await s.done()
            source = {
                "evidence_task_id": done["source_task_id"],
                "evidence_version": done["source_evidence_version"],
            }
            await s.refused(
                s.act("reviewer", done, "close", status=409, **source),
                "closing_evidence_predates_action",
            )
            await s.refused(
                s.act(
                    "reviewer",
                    done,
                    "close",
                    status=409,
                    evidence_task_id=early,
                    evidence_version=version,
                ),
                "closing_evidence_predates_action",
            )
            await s.sql_refused(
                "reviewer",
                "closing_evidence_predates_action",
                EVENT,
                done["finding_id"],
                "close",
                s.uid("reviewer"),
                early,
            )
            # The table itself refuses a close that names no evidence at all.
            await s.sql_refused(
                "reviewer",
                "closing_evidence_not_reviewed",
                EVENT,
                done["finding_id"],
                "close",
                s.uid("reviewer"),
                None,
            )
            raw, version = await s.inspection(approve_by=None)
            await s.refused(
                s.act(
                    "reviewer",
                    done,
                    "close",
                    status=409,
                    evidence_task_id=raw,
                    evidence_version=version,
                ),
                "closing_evidence_not_reviewed",
            )
            # Another field's evidence is not this finding's.
            await s.admin.execute(
                "INSERT INTO farm_access_grants (tenant_id, user_id, farm_id, granted_by)"
                " VALUES ($1::uuid, $2, $3, 'test-seed')",
                s.tenant,
                s.uid("reviewer"),
                s.farm2,
            )
            elsewhere, version = await s.inspection(field=s.field2)
            await s.refused(
                s.act(
                    "reviewer",
                    done,
                    "close",
                    status=404,
                    evidence_task_id=elsewhere,
                    evidence_version=version,
                ),
                "inspection_evidence_not_found",
            )

    run(target())


# ── maintenance stays the platform's record ─────────────────────────────────


def test_an_equipment_finding_completes_only_with_its_done_maintenance():
    async def target():
        async with Live() as s:
            plan = await s.maintenance(s.equipment, "planned")
            other = await s.maintenance(s.equipment2)
            stale = await s.maintenance(s.equipment, days_ago=9)
            repair = await s.maintenance(s.equipment)

            finding = await s.finding(equipment=s.equipment)
            assert finding["equipment_id"] == s.equipment
            planned = await s.planned(finding, maintenance_id=plan)
            assert planned["maintenance"]["status"] == "planned"
            for named in ({}, {"maintenance_id": plan}, {"maintenance_id": stale}):
                await s.refused(
                    s.act("worker", planned, "complete", status=409, **named),
                    "done_maintenance_required",
                )
            await s.refused(
                s.act("worker", planned, "complete", status=422, maintenance_id=other),
                "maintenance_not_for_finding_equipment",
            )
            done = await s.act("worker", planned, "complete", maintenance_id=repair)
            assert done["maintenance"]["maintenance_id"] == repair
            # Verification looks at the same equipment.
            task, version = await s.inspection()
            await s.refused(
                s.act(
                    "reviewer",
                    done,
                    "close",
                    status=422,
                    evidence_task_id=task,
                    evidence_version=version,
                ),
                "closing_evidence_other_equipment",
            )
            task, version = await s.inspection(equipment=s.equipment)
            closed = await s.act(
                "reviewer", done, "close", evidence_task_id=task, evidence_version=version
            )
            assert closed["state"] == "closed"
            # A finding without equipment has no maintenance record to name.
            plain = await s.finding()
            await s.refused(
                s.act(
                    "manager",
                    plain,
                    "plan",
                    status=422,
                    owner_user_id=int(s.uid("worker")),
                    due_at=due(),
                    maintenance_id=repair,
                ),
                "maintenance_not_for_finding_equipment",
            )

    run(target())


def test_a_finding_on_an_asset_takes_the_equipment_the_asset_stands_for():
    async def target():
        async with Live() as s:
            pump = await register(
                s, "Pump", "pump", reference={"type": "equipment", "id": s.equipment}
            )
            # The inspection names no equipment; the asset does.
            finding = await s.finding(asset_id=pump["asset_id"])
            assert finding["equipment_id"] == s.equipment
            planned = await s.planned(finding)
            await s.refused(s.act("worker", planned, "complete", status=409), DONE_REQUIRED)
            repair = await s.maintenance(s.equipment)
            done = await s.act("worker", planned, "complete", maintenance_id=repair)
            assert done["state"] == "action_done"
            # The database refuses a finding that leaves the asset's equipment out.
            await s.sql_refused(
                "reviewer",
                "finding_equipment_mismatch",
                "INSERT INTO corrective_findings (tenant_id, field_id, farm_id, source_task_id,"
                " source_evidence_version, source_evidence_digest, asset_id, severity, title,"
                " client_operation_id, request_digest, raised_by) SELECT tenant_id, field_id,"
                " farm_id, source_task_id, source_evidence_version, source_evidence_digest,"
                " asset_id, severity, title, gen_random_uuid(), request_digest, raised_by"
                " FROM corrective_findings WHERE finding_id = $1::uuid",
                finding["finding_id"],
            )
            # Evidence about one machine and an asset that is another one do not go together.
            evidence = await s.inspection(equipment=s.equipment2)
            await s.refused(
                s.post(
                    "reviewer",
                    s.findings,
                    s.raise_body(evidence, asset_id=pump["asset_id"]),
                    status=422,
                ),
                "finding_equipment_mismatch",
            )

    run(target())


def test_a_reopened_finding_needs_maintenance_of_its_own_round():
    async def target():
        async with Live() as s:
            first = await s.maintenance(s.equipment)
            between = await s.maintenance(s.equipment, days_ago=2)
            finding = await s.finding(equipment=s.equipment)
            done = await s.act("worker", await s.planned(finding), "complete", maintenance_id=first)
            # The first round happened days ago; only the schema owner can move its clock.
            await s.admin.execute("SET session_replication_role = replica")
            for table, column in (
                ("corrective_findings", "raised_at"),
                ("corrective_finding_events", "occurred_at"),
            ):
                await s.admin.execute(
                    f"UPDATE {table} SET {column} = {column} - interval '5 days'"
                    " WHERE finding_id = $1::uuid",
                    finding["finding_id"],
                )
            await s.admin.execute("SET session_replication_role = DEFAULT")
            planned = await s.planned(await s.act("reviewer", done, "reopen"))
            await s.refused(
                s.act("worker", planned, "complete", status=409, maintenance_id=first),
                "maintenance_already_used",
            )
            # Performed after the finding was raised, but before it was reopened.
            await s.refused(
                s.act("worker", planned, "complete", status=409, maintenance_id=between),
                DONE_REQUIRED,
            )
            again = await s.maintenance(s.equipment)
            done = await s.act("worker", planned, "complete", maintenance_id=again)
            assert done["state"] == "action_done"

    run(target())


def test_whoever_completed_any_round_verifies_none():
    async def target():
        async with Live() as s:
            done = await s.done(owner="reviewer")
            planned = await s.planned(await s.act("reviewer2", done, "reopen"))
            done = await s.act("worker", planned, "complete")
            task, version = await s.inspection(approve_by="reviewer2")
            named = {"evidence_task_id": task, "evidence_version": version}
            read = await s.get("reviewer", f"{s.findings}/{done['finding_id']}")
            assert read["allowed_actions"] == ["reopen"]
            await s.refused(
                s.act("reviewer", done, "close", status=403, **named), "self_verification_refused"
            )
            own, version = await s.inspection(approve_by="reviewer")
            await s.refused(
                s.act(
                    "reviewer2",
                    done,
                    "close",
                    status=403,
                    evidence_task_id=own,
                    evidence_version=version,
                ),
                "closing_evidence_reviewed_by_action_owner",
            )
            closed = await s.act("reviewer2", done, "close", **named)
            assert closed["state"] == "closed"

    run(target())


# ── isolation ───────────────────────────────────────────────────────────────


def test_another_tenant_sees_and_changes_nothing():
    async def target():
        async with Live() as s:
            finding = await s.planned(await s.finding())
            asset = await register(s, "Well 1", "well")
            one = f"{s.findings}/{finding['finding_id']}"
            await s.get("owner", one, status=404, tenant=s.other)
            await s.get("owner", f"/farms/{s.farm}/assets", status=404, tenant=s.other)
            # Its own field, this tenant's finding and asset: still nothing.
            mine = f"/fields/{s.fieldx}/corrective-findings/{finding['finding_id']}"
            await s.get("owner", mine, status=404, tenant=s.other)
            await s.get(
                "owner", f"/farms/{s.farmx}/assets/{asset['asset_id']}", status=404, tenant=s.other
            )
            for table in TABLES:
                rows = await s.as_role("owner", f"SELECT 1 FROM {table}", tenant=s.other)
                assert rows == [], table
            for table in TABLES[:4]:
                assert await s.as_role("owner", f"SELECT 1 FROM {table}"), table
            # Naming this tenant's equipment from the other tenant is a missing reference.
            body = asset_body("Pump", "pump", reference={"type": "equipment", "id": s.equipment})
            await s.refused(
                s.post("owner", f"/farms/{s.farmx}/assets", body, status=422, tenant=s.other),
                "reference_not_found",
            )
            # A row of this tenant cannot be written from the other tenant's session.
            await s.sql_refused(
                "owner",
                "42501",
                "INSERT INTO farm_assets (tenant_id, farm_id, kind, client_operation_id,"
                " request_digest, registered_by) VALUES ($1::uuid, $2, 'road', gen_random_uuid(),"
                " repeat('a', 64), $3)",
                s.tenant,
                s.farm,
                s.uid("owner", s.other),
                tenant=s.other,
            )

    run(target())


def test_a_farm_without_a_grant_is_closed_to_everyone_but_the_owner():
    async def target():
        async with Live() as s:
            finding = await s.finding()
            asset = await register(s, "Well 1", "well")
            one = f"{s.findings}/{finding['finding_id']}"
            for path in (s.findings, one, f"/farms/{s.farm}/assets"):
                await s.refused(s.get("stranger", path, status=403), "farm_access_denied")
                await s.get("owner", path)
            await s.refused(
                s.act(
                    "stranger",
                    finding,
                    "plan",
                    status=403,
                    owner_user_id=int(s.uid("worker")),
                    due_at=due(),
                ),
                "farm_access_denied",
            )
            await s.refused(
                s.post(
                    "manager", f"/farms/{s.farm2}/assets", asset_body("Road", "road"), status=403
                ),
                "farm_access_denied",
            )
            # The asset of one farm is not found through another.
            await s.get("owner", f"/farms/{s.farm2}/assets/{asset['asset_id']}", status=404)
            # The row policies agree once the farm scope is enforced in the session (v287).
            for table in TABLES[:4]:
                assert await s.as_role("stranger", f"SELECT 1 FROM {table}"), table
                assert not await s.as_role("stranger", f"SELECT 1 FROM {table}", enforce=True)
                assert await s.as_role("manager", f"SELECT 1 FROM {table}", enforce=True), table

    run(target())


def test_an_inactive_account_writes_nothing():
    async def target():
        async with Live() as s:
            finding = await s.finding()
            await s.admin.execute(
                "UPDATE users SET active=false WHERE id::text=$1", s.uid("manager")
            )
            await s.refused(
                s.act(
                    "manager",
                    finding,
                    "plan",
                    status=403,
                    owner_user_id=int(s.uid("worker")),
                    due_at=due(),
                ),
                "account_inactive_or_role_changed",
            )

    run(target())


def test_an_inactive_owner_writes_nothing_on_a_field_without_a_farm():
    async def target():
        async with Live() as s:
            body = s.raise_body(await s.inspection())
            await s.admin.execute("UPDATE fields SET farm_id=NULL WHERE field_id=$1", s.field)
            await s.refused(s.post("reviewer", s.findings, body, status=403), "farm_access_denied")
            await s.admin.execute("UPDATE users SET active=false WHERE id::text=$1", s.uid("owner"))
            await s.refused(
                s.post("owner", s.findings, body, status=403), "account_inactive_or_role_changed"
            )
            await s.admin.execute("UPDATE users SET active=true WHERE id::text=$1", s.uid("owner"))
            raised = await s.post("owner", s.findings, body)
            assert raised["farm_id"] is None

    run(target())


def test_a_finding_on_a_farm_without_a_grant_is_refused():
    async def target():
        async with Live() as s:
            body = s.raise_body(await s.inspection())
            away = f"/fields/{s.field2}/corrective-findings"
            await s.refused(s.post("reviewer", away, body, status=403), "farm_access_denied")
            # An owner reaches the field, and the evidence of another field is still not its own.
            await s.refused(
                s.post("owner", away, body, status=404), "inspection_evidence_not_found"
            )

    run(target())


# ── replay and concurrency ──────────────────────────────────────────────────


def test_a_request_sent_twice_changes_things_once():
    async def target():
        async with Live() as s:
            body = s.raise_body(await s.inspection())
            first, second = await asyncio.gather(
                s.post("reviewer", s.findings, body), s.post("reviewer", s.findings, body)
            )
            assert first["finding_id"] == second["finding_id"]
            await s.refused(
                s.post("reviewer", s.findings, body | {"severity": "minor"}, status=409),
                "client_operation_id_reused_with_another_request",
            )
            plan = {"owner_user_id": int(s.uid("worker")), "due_at": due()}
            planned = await s.act("manager", first, "plan", **plan)
            assert (await s.act("manager", first, "plan", **plan))["revision"] == 2
            done = await s.act("worker", planned, "complete")
            # Still the same command slot, even though the finding moved on.
            assert (await s.act("manager", first, "plan", **plan))["revision"] == 3
            await s.refused(
                s.act("manager", first, "plan", status=409, **(plan | {"due_at": due(9)})),
                "finding_revision_conflict",
            )
            assert done["revision"] == 3

    run(target())


def test_of_two_concurrent_transitions_one_wins():
    async def target():
        async with Live() as s:
            done = await s.done()
            task, version = await s.inspection()
            path = f"{s.findings}/{done['finding_id']}/actions"
            close = {
                "expected_revision": 3,
                "action": "close",
                "note": "ok",
                "evidence_task_id": task,
                "evidence_version": version,
            }
            reopen = {"expected_revision": 3, "action": "reopen", "note": "still leaks"}
            answers = await asyncio.gather(
                s.http.post(path, json=close, headers=s.headers("reviewer")),
                s.http.post(path, json=reopen, headers=s.headers("reviewer2")),
            )
            assert sorted(r.status_code for r in answers) == [200, 409]
            read = await s.get("reviewer", f"{s.findings}/{done['finding_id']}")
            assert read["revision"] == 4

            # The same race without the service's lock: the primary key decides.
            other = await s.finding()
            insert = (
                "INSERT INTO corrective_finding_events (tenant_id, field_id, finding_id, revision,"
                " action, owner_user_id, due_at, actor, note)"
                " VALUES ($1::uuid,$2,$3::uuid,2,'plan',$4,now(),$4,'raw')"
            )
            conns = [await asyncpg.connect(DSN) for _ in range(2)]
            try:
                txs = [c.transaction() for c in conns]
                for c, tx in zip(conns, txs, strict=True):
                    await tx.start()
                    await c.execute(
                        "SELECT set_config('app.current_tenant', $1, true),"
                        " set_config('app.current_user_id', $2, true)",
                        s.tenant,
                        s.uid("manager"),
                    )
                args = (s.tenant, s.field, uuid.UUID(other["finding_id"]), s.uid("manager"))
                await conns[0].execute(insert, *args)
                waiting = asyncio.create_task(conns[1].execute(insert, *args))
                await asyncio.sleep(0.3)
                assert not waiting.done()
                await txs[0].commit()
                with pytest.raises(asyncpg.UniqueViolationError):
                    await waiting
                await txs[1].rollback()
            finally:
                for c in conns:
                    await c.close()

    run(target())


# ── asset register ──────────────────────────────────────────────────────────


def asset_body(name, kind, **over):
    return {
        "client_operation_id": str(uuid.uuid4()),
        "kind": kind,
        "name": name,
        "status": "in_service",
        "parent_asset_id": None,
        "geometry": None,
        "reason": "register",
    } | over


async def register(s, name, kind, *, status=200, who="manager", **over):
    return await s.post(
        who, f"/farms/{s.farm}/assets", asset_body(name, kind, **over), status=status
    )


async def node(s, node_type, farm, field=None):
    project = await s.admin.fetchval(
        "INSERT INTO irrigation_projects (tenant_id, farm_id, field_id, name)"
        " VALUES ($1::uuid,$2,$3,'p') RETURNING id",
        s.tenant,
        farm,
        field,
    )
    return str(
        await s.admin.fetchval(
            "INSERT INTO irrigation_hydraulic_nodes (tenant_id, project_id, node_type, elevation_m)"
            " VALUES ($1::uuid,$2,$3,10) RETURNING id",
            s.tenant,
            project,
            node_type,
        )
    )


def test_an_asset_references_the_existing_row_and_keeps_its_history():
    async def target():
        async with Live() as s:
            point = {"type": "Point", "coordinates": [44.2, 15.3]}
            well = await register(s, "Well 1", "well", geometry=point)
            body = asset_body(
                "Pump 1",
                "pump",
                parent_asset_id=well["asset_id"],
                reference={"type": "equipment", "id": s.equipment},
            )
            pump = await s.post("manager", f"/farms/{s.farm}/assets", body)
            assert (await s.post("manager", f"/farms/{s.farm}/assets", body))["asset_id"] == pump[
                "asset_id"
            ]
            assert pump["geometry"] is None  # not known, and said so
            # The equipment row is read, never copied: its status changes here when it changes there.
            await s.admin.execute(
                "UPDATE equipment SET status='broken' WHERE equipment_id=$1", s.equipment
            )
            read = await s.get("worker", f"/farms/{s.farm}/assets/{pump['asset_id']}")
            assert read["reference"]["current"]["status"] == "broken"

            state = {
                "expected_revision": 1,
                "name": "Well 1",
                "status": "out_of_service",
                "parent_asset_id": None,
                "geometry": point,
                "reason": "dry",
            }
            path = f"/farms/{s.farm}/assets/{well['asset_id']}/revisions"
            revised = await s.post("manager", path, state)
            assert [r["status"] for r in revised["revisions"]] == ["in_service", "out_of_service"]
            assert (await s.post("manager", path, state))["revision"] == 2
            await s.refused(
                s.post("manager", path, state | {"name": "X"}, status=409),
                "asset_revision_conflict",
            )
            await s.refused(
                s.post(
                    "manager",
                    path,
                    state | {"expected_revision": 2, "parent_asset_id": pump["asset_id"]},
                    status=422,
                ),
                "asset_parent_cycle",
            )
            await s.post("worker", path, state | {"expected_revision": 2}, status=403)
            await s.post("manager", path, state | {"expected_revision": 2, "status": "retired"})
            await s.refused(
                s.post("manager", path, state | {"expected_revision": 3}, status=409),
                "asset_retired",
            )
            listed = await s.get("worker", f"/farms/{s.farm}/assets?status=in_service")
            assert [a["name"] for a in listed["assets"]] == ["Pump 1"]

    run(target())


def test_an_asset_cannot_reference_what_is_not_its_own():
    async def target():
        async with Live() as s:
            valve, junction = await node(s, "valve", s.farm), await node(s, "junction", None)
            foreign = await node(s, "valve", s.farm2)

            def ref(value):
                return {"reference": {"type": "hydraulic_node", "id": value}}

            await register(s, "Valve 1", "valve", **ref(valve))
            for value, code, status in (
                (valve, "asset_reference_already_registered", 409),
                (junction, "asset_reference_kind_mismatch", 422),
                (foreign, "asset_reference_other_farm", 422),
                (str(uuid.uuid4()), "reference_not_found", 422),
            ):
                await s.refused(register(s, "V", "valve", status=status, **ref(value)), code)
            await s.refused(
                register(s, "Road", "road", status=422, **ref(junction)),
                "asset_reference_kind_mismatch",
            )
            # A parent of another farm is not a parent here.
            away = await s.post("owner", f"/farms/{s.farm2}/assets", asset_body("W", "well"))
            await s.refused(
                register(s, "P", "pump", status=422, parent_asset_id=away["asset_id"]),
                "reference_not_found",
            )
            bow = [[44, 15], [45, 16], [45, 15], [44, 16], [44, 15]]
            await s.refused(
                register(
                    s, "T", "tank", status=422, geometry={"type": "Polygon", "coordinates": [bow]}
                ),
                "geometry_not_valid",
            )
            # A finding can name the asset it is about, of its own farm only.
            evidence = await s.inspection()
            tank = await register(s, "Tank", "tank")
            found = await s.post(
                "reviewer", s.findings, s.raise_body(evidence, asset_id=tank["asset_id"])
            )
            assert found["asset_id"] == tank["asset_id"]
            await s.refused(
                s.post(
                    "reviewer",
                    s.findings,
                    s.raise_body(evidence, asset_id=away["asset_id"]),
                    status=422,
                ),
                "reference_not_found",
            )

    run(target())


def test_a_row_registered_at_a_farm_the_caller_cannot_see_is_still_taken(monkeypatch):
    """The farm-scope switch hides the other farm's asset, not the fact that its row is taken."""
    monkeypatch.setenv("SAHOOL_FARM_SCOPE_ENFORCE", "1")

    async def target():
        async with Live() as s:

            def pump(equipment):
                ref = {"type": "equipment", "id": equipment}
                return asset_body("Pump", "pump", reference=ref)

            await s.post("owner", f"/farms/{s.farm}/assets", pump(s.equipment))
            manager = s.users[(s.tenant, "manager")]
            await s.admin.execute(
                "UPDATE farm_access_grants SET is_active = false WHERE user_id = $1", manager
            )
            await s.admin.execute(
                "INSERT INTO farm_access_grants (tenant_id, user_id, farm_id, granted_by)"
                " VALUES ($1::uuid, $2, $3, 'test-seed')",
                s.tenant,
                manager,
                s.farm2,
            )
            there = f"/farms/{s.farm2}/assets"
            await s.refused(
                s.post("manager", there, pump(s.equipment), status=409),
                "asset_reference_already_registered",
            )
            await s.post("manager", there, pump(s.equipment2))
            # The caller's own scope is back after the check, within the statement and after a
            # refusal: the first farm stays closed to it.
            insert = (
                "INSERT INTO farm_assets (tenant_id, farm_id, kind, equipment_id,"
                " client_operation_id, request_digest, registered_by) SELECT $1::uuid, $2, 'pump',"
                " $4, gen_random_uuid(), repeat('a', 64), $3"
            )
            look = "SELECT current_setting('app.enforce_farm_scope'), array_agg(farm_id) FROM farms"
            scoped = ("on", [s.farm2])
            conn = await asyncpg.connect(DSN)
            try:
                tx = conn.transaction()
                await tx.start()
                await conn.execute(
                    "SELECT set_config('app.current_tenant', $1, true),"
                    " set_config('app.current_user_id', $2, true),"
                    " set_config('app.current_role', 'manager', true),"
                    " set_config('app.enforce_farm_scope', 'on', true)",
                    s.tenant,
                    manager,
                )
                put = await conn.fetchrow(
                    f"{insert} RETURNING current_setting('app.enforce_farm_scope')",
                    *(s.tenant, s.farm2, manager, None),
                )
                assert put[0] == "on" and tuple(await conn.fetchrow(look)) == scoped
                for farm, equipment, code in (
                    (s.farm2, s.equipment, "SH030"),
                    (s.farm, None, "42501"),
                ):
                    with pytest.raises(asyncpg.PostgresError) as err:
                        async with conn.transaction():
                            await conn.execute(insert, s.tenant, farm, manager, equipment)
                    assert err.value.sqlstate == code
                    assert tuple(await conn.fetchrow(look)) == scoped
                await tx.rollback()
            finally:
                await conn.close()

    run(target())


def test_the_farm_of_a_reference_is_read_through_its_project_and_its_field():
    async def target():
        async with Live() as s:
            for farm, field, code in (
                (None, s.field2, "asset_reference_other_farm"),
                (s.farm, s.field2, "asset_reference_other_farm"),
                (s.farm2, s.field, "asset_reference_other_farm"),
                (None, None, "asset_reference_farm_unknown"),
                (None, "no-such-field", "asset_reference_farm_unknown"),
                (s.farm, "no-such-field", "asset_reference_farm_unknown"),
            ):
                valve = await node(s, "valve", farm, field)
                reference = {"type": "hydraulic_node", "id": valve}
                await s.refused(register(s, "V", "valve", status=422, reference=reference), code)
            # A machine names a field of its own: it counts beside its project's farm.
            await node(s, "valve", s.farm)
            for field, status in ((s.field2, 422), (s.field, 200)):
                machine = await s.admin.fetchval(
                    "INSERT INTO irrigation_machines (tenant_id, project_id, field_id, name,"
                    " machine_type) SELECT tenant_id, id, $3, 'm', 'center_pivot'"
                    " FROM irrigation_projects WHERE tenant_id=$1::uuid AND farm_id=$2"
                    " AND field_id IS NULL RETURNING id",
                    s.tenant,
                    s.farm,
                    field,
                )
                got = await register(
                    s,
                    "M",
                    "pivot",
                    status=status,
                    reference={"type": "machine", "id": str(machine)},
                )
                assert status == 200 or got["detail"] == "asset_reference_other_farm"
            for farm, field in ((None, s.field), (s.farm, None), (s.farm, s.field)):
                valve = await node(s, "valve", farm, field)
                await register(s, "V", "valve", reference={"type": "hydraulic_node", "id": valve})

    run(target())


def test_a_retired_asset_frees_its_row_and_takes_nothing_new():
    async def target():
        async with Live() as s:
            reference = {"type": "equipment", "id": s.equipment}
            wrong = await register(s, "Pump A", "pump", reference=reference)
            child = await register(s, "Valve", "valve", parent_asset_id=wrong["asset_id"])
            state = {
                "expected_revision": 1,
                "name": "Pump A",
                "status": "retired",
                "parent_asset_id": None,
                "geometry": None,
                "reason": "wrong row",
            }
            base = f"/farms/{s.farm}/assets"
            await s.post("manager", f"{base}/{wrong['asset_id']}/revisions", state)
            right = await register(s, "Pump A", "pump", reference=reference)
            assert right["asset_id"] != wrong["asset_id"]
            await s.refused(
                register(s, "New", "valve", status=409, parent_asset_id=wrong["asset_id"]),
                "asset_parent_retired",
            )
            # A child it already had can still be described, or moved to the new asset.
            moved = state | {"name": "Valve", "status": "out_of_service", "reason": "r"}
            path = f"{base}/{child['asset_id']}/revisions"
            await s.post("manager", path, moved | {"parent_asset_id": wrong["asset_id"]})
            await s.post(
                "manager",
                path,
                moved | {"expected_revision": 2, "parent_asset_id": right["asset_id"]},
            )
            task, version = await s.inspection()
            await s.refused(
                s.post(
                    "reviewer",
                    f"{base}/{wrong['asset_id']}/as-built",
                    as_built(s, task, version, None, {"depth_m": {"value": 9, "unit": "m"}}),
                    status=409,
                ),
                "asset_retired",
            )

    run(target())


def test_an_asset_answers_with_its_latest_revisions_only():
    async def target():
        async with Live() as s:
            road = await register(s, "Road", "road")
            await s.admin.execute("SET session_replication_role = replica")
            await s.admin.execute(
                "INSERT INTO farm_asset_revisions (tenant_id, farm_id, asset_id, revision, name,"
                " status, reason, recorded_by) SELECT tenant_id, farm_id, asset_id, n, name,"
                " status, 'r' || n, recorded_by FROM farm_asset_revisions,"
                " generate_series(2, 130) n WHERE asset_id = $1::uuid",
                road["asset_id"],
            )
            await s.admin.execute("SET session_replication_role = DEFAULT")
            path = f"/farms/{s.farm}/assets/{road['asset_id']}"
            read = await s.get("worker", path)
            assert (read["revision"], len(read["revisions"])) == (130, 100)
            assert [read["revisions"][n]["revision"] for n in (0, -1)] == [31, 130]
            assert read["revisions_truncated"] is True
            assert read["as_built_truncated"] is False
            state = {
                "expected_revision": 130,
                "name": "Road",
                "status": "in_service",
                "parent_asset_id": None,
                "geometry": None,
                "reason": "graded",
            }
            assert (await s.post("manager", f"{path}/revisions", state))["revision"] == 131
            assert (await s.post("manager", f"{path}/revisions", state))["revision"] == 131

    run(target())


# ── as-built ────────────────────────────────────────────────────────────────


async def design(s, field, tenant=None):
    """A specification as the platform stores it (build_manual_source in
    irrigation_engineering_workspace.py): two quantities, then identity and provenance."""
    sid, digest = f"cf-spec-{uuid.uuid4().hex[:8]}", uuid.uuid4().hex * 2
    tenant = tenant or s.tenant
    specification = {
        "tenant_id": tenant,
        "field_id": field,
        "season_id": "s1",
        "system_id": sid,
        "irrigated_area_ha": 4.0,
        "application_efficiency": 0.8,
        "evidence_level": "user_declared",
        "source_reference": "drawing 7",
        "observed_at": "2026-12-01T00:00:00+00:00",
    }
    await s.admin.execute(
        "INSERT INTO irrigation_system_specifications (specification_id, tenant_id, field_id,"
        " system_id, specification, content_digest) VALUES ($1,$2::uuid,$3,$1,$4::jsonb,$5)",
        sid,
        tenant,
        field,
        json.dumps(specification),
        digest,
    )
    return {"specification_id": sid, "digest": digest}


def as_built(s, task, version, named, measurements, **over):
    return {
        "expected_version": 0,
        "design": named,
        "measurements": measurements,
        "evidence": {"field_id": s.field, "task_id": task, "version": version},
    } | over


FLOW = {"flow_lps": {"value": 27.0, "unit": "l/s", "method": "flow meter"}}
RAW_AS_BUILT = (
    "INSERT INTO asset_as_built_versions (tenant_id, farm_id, asset_id, version,"
    " design_specification_id, design_digest, measurements, comparison, difference_reason,"
    " evidence_field_id, evidence_task_id, evidence_version, evidence_digest, recorded_by)"
    " SELECT tenant_id, farm_id, asset_id, version + 1, design_specification_id, design_digest,"
    " measurements, {comparison}, {reason}, evidence_field_id, evidence_task_id,"
    " evidence_version, evidence_digest, recorded_by FROM asset_as_built_versions"
    " WHERE asset_id = $1::uuid ORDER BY version DESC LIMIT 1"
)


def test_as_built_shows_the_differences_from_the_design_and_keeps_the_unknown():
    async def target():
        async with Live() as s:
            named = await design(s, s.field)
            point = {"type": "Point", "coordinates": [44.2, 15.3]}
            pivot = await register(s, "Pivot 1", "pivot", geometry=point)
            task, version = await s.inspection()
            path = f"/farms/{s.farm}/assets/{pivot['asset_id']}/as-built"
            body = as_built(s, task, version, named, {"irrigated_area_ha": {"value": 3.6}} | FLOW)
            refused = await s.post("reviewer", path, body, status=422)
            assert refused["detail"]["code"] == "difference_reason_required"
            assert [d["key"] for d in refused["detail"]["differences"]] == ["irrigated_area_ha"]
            body["difference_reason"] = "the last span is not built"
            asset = await s.post("reviewer", path, body)
            assert (await s.post("reviewer", path, body))["as_built"] == asset["as_built"]
            [built] = asset["as_built"]
            assert built["design_digest"] == named["digest"]
            status = {row["key"]: row["status"] for row in built["comparison"]}
            assert status == {
                "irrigated_area_ha": "differs",
                "application_efficiency": "as_built_unknown",
                "flow_lps": "not_in_design",
                "geometry": "as_built_unknown",
            }
            assert built["design_comparison"] == {
                "result": "differs",
                "measured": 2,
                "compared": 1,
                "not_compared": ["flow_lps"],
            }
            # Nothing links this pivot to a field, so the record says nobody checked the design.
            assert built["design_relation"] == "not_checkable"
            # The register is not moved by what was measured.
            assert asset["geometry"] == point

            for change, code, answer in (
                ({"design": named | {"digest": "0" * 64}}, "design_reference_mismatch", 409),
                ({"design": await design(s, s.field2)}, "design_not_found", 404),
                ({"expected_version": 5}, "as_built_version_conflict", 409),
            ):
                await s.refused(
                    s.post(
                        "reviewer", path, body | {"expected_version": 1} | change, status=answer
                    ),
                    code,
                )
            raw, version = await s.inspection(approve_by=None)
            evidence = {"field_id": s.field, "task_id": raw, "version": version}
            await s.refused(
                s.post(
                    "reviewer",
                    path,
                    body | {"expected_version": 1, "evidence": evidence},
                    status=409,
                ),
                "as_built_evidence_not_reviewed",
            )
            # The table refuses a stored difference without a reason, whoever writes it, and a
            # comparison that leaves the difference out.
            one = uuid.UUID(pivot["asset_id"])
            for comparison, reason, code in (
                ("comparison", "NULL", "23514"),
                ("'[]'::jsonb", "NULL", "as_built_comparison_incomplete"),
                (
                    "replace(comparison::text, 'differs', 'matches')::jsonb",
                    "NULL",
                    "as_built_comparison_incomplete",
                ),
            ):
                await s.sql_refused(
                    "reviewer",
                    code,
                    RAW_AS_BUILT.format(comparison=comparison, reason=reason),
                    one,
                )
            # The control: the same row with its reason is accepted.
            copy = RAW_AS_BUILT.format(comparison="comparison", reason="difference_reason")
            await s.as_role("reviewer", copy, one)

    run(target())


def test_a_version_none_of_whose_quantities_are_in_the_design_is_not_a_match():
    async def target():
        async with Live() as s:
            pivot = await register(s, "Pivot 1", "pivot")
            task, version = await s.inspection()
            path = f"/farms/{s.farm}/assets/{pivot['asset_id']}/as-built"
            asset = await s.post(
                "reviewer", path, as_built(s, task, version, await design(s, s.field), FLOW)
            )
            assert asset["as_built"][0]["design_comparison"] == {
                "result": "nothing_compared",
                "measured": 1,
                "compared": 0,
                "not_compared": ["flow_lps"],
            }
            asset = await s.post(
                "reviewer", path, as_built(s, task, version, None, FLOW, expected_version=1)
            )
            assert asset["as_built"][1]["design_comparison"]["result"] == "no_design"
            assert asset["as_built"][1]["design_relation"] is None

    run(target())


def test_a_design_of_something_else_is_refused():
    async def target():
        async with Live() as s:
            other = f"cf-field3-{uuid.uuid4().hex[:8]}"
            await s.admin.execute(
                "INSERT INTO fields (field_id, name, farm_id, tenant_id) VALUES ($1,$1,$2,$3::uuid)",
                other,
                s.farm,
                s.tenant,
            )
            task, version = await s.inspection()
            valve = await register(
                s,
                "Valve",
                "valve",
                reference={"type": "hydraulic_node", "id": await node(s, "valve", None, s.field)},
            )
            path = f"/farms/{s.farm}/assets/{valve['asset_id']}/as-built"
            await s.refused(
                s.post(
                    "reviewer",
                    path,
                    as_built(s, task, version, await design(s, other), FLOW),
                    status=422,
                ),
                "design_not_for_asset",
            )
            asset = await s.post(
                "reviewer", path, as_built(s, task, version, await design(s, s.field), FLOW)
            )
            assert asset["as_built"][0]["design_relation"] == "same_field"
            # An irrigation specification is not the design of a road, whatever its field.
            road = await register(s, "Road", "road")
            await s.refused(
                s.post(
                    "reviewer",
                    f"/farms/{s.farm}/assets/{road['asset_id']}/as-built",
                    as_built(s, task, version, await design(s, s.field), FLOW),
                    status=422,
                ),
                "design_not_for_asset",
            )

    run(target())


class Platform:
    """sahool-platform's own route on the same database: it is the one that writes a design."""

    URL = "/api/v1/irrigation/engineering/commissioning/certificates"

    def __init__(self, live, patch):
        self.live, self.patch = live, patch

    async def __aenter__(self):
        self.patch.syspath_prepend(str(ROOT / "services" / "sahool-platform"))
        from api import main, platform_runtime
        from api.routers import irrigation_engineering

        self.runtime = platform_runtime
        self.pool = await asyncpg.create_pool(DSN, min_size=1, max_size=3)
        for module in (main, platform_runtime):
            self.patch.setattr(module, "_DB_POOL", self.pool, raising=False)
        self.app = fastapi.FastAPI()
        self.app.include_router(irrigation_engineering.router)
        return self

    async def __aexit__(self, *exc):
        await self.pool.close()

    async def design(self, asset_id, field, *, status=200, tenant=None, **over):
        from core.canonical_schemas import UserRole, UserSchema

        user = UserSchema(
            user_id=self.live.uid("manager"),
            tenant_id=tenant or self.live.tenant,
            role=UserRole.MANAGER,
            name_ar="مدير",
        )
        self.app.dependency_overrides[self.runtime.get_current_user] = lambda: user
        body = {
            "record": "asset_design",
            "asset_id": str(asset_id),
            "field_id": field,
            "quantities": {"flow_lps": 27, "length_m": 412.5},
            "source_reference": "drawing 7, sheet 2",
            "observed_at": "2026-12-01T00:00:00+03:00",
        } | over
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.app), base_url="http://platform"
        ) as http:
            reply = await http.post(self.URL, json=body)
        assert reply.status_code == status, reply.text
        return reply.json()

    async def refused(self, code, status, *args, **over):
        assert (await self.design(*args, status=status, **over))["detail"] == {"error": code}


def test_what_was_measured_is_compared_with_the_design_the_platform_stored(monkeypatch):
    async def target():
        async with Live() as s, Platform(s, monkeypatch) as platform:
            line = await register(s, "Main line", "main_line")
            path = f"/farms/{s.farm}/assets/{line['asset_id']}"
            assert line["designs"] == []
            first = await platform.design(line["asset_id"], s.field)
            assert first["quantities"] == {"flow_lps": 27, "length_m": 412.5}
            assert first["newer_design_exists"] is False
            from api.farm_scope import person_uuid

            level, author = await s.admin.fetchrow(
                "SELECT specification ->> 'evidence_level', created_by::text"
                " FROM irrigation_system_specifications WHERE specification_id = $1",
                first["specification_id"],
            )
            assert level == "user_declared", "a drawing is what somebody says, not a measurement"
            assert author == person_uuid(s.tenant, s.uid("manager"))
            assert await platform.design(line["asset_id"], s.field) == first, "sent again"
            (shown,) = (await s.get("reviewer", path))["designs"]
            assert shown["design"] == {
                "specification_id": first["specification_id"],
                "digest": first["content_digest"],
            }
            assert shown["quantities"] == first["quantities"] and shown["field_id"] == s.field
            assert shown["source_reference"] == "drawing 7, sheet 2"

            task, version = await s.inspection()
            measured = {
                "flow_lps": {"value": 27, "method": "flow meter"},
                "length_m": {"value": 405.0, "method": "tape"},
                "pressure_bar": {"value": 3.1, "unit": "bar", "method": "gauge"},
            }
            built = as_built(s, task, version, shown["design"], measured)
            refusal = await s.post("reviewer", f"{path}/as-built", built, status=422)
            assert refusal["detail"]["code"] == "difference_reason_required"
            built["difference_reason"] = "The trench turned at the old well"
            asset = await s.post("reviewer", f"{path}/as-built", built)
            (stored,) = asset["as_built"]
            rows = {r["key"]: r for r in stored["comparison"]}
            assert rows["flow_lps"]["status"] == "matches"
            assert (rows["length_m"]["status"], rows["length_m"]["difference"]) == ("differs", -7.5)
            assert rows["pressure_bar"]["status"] == "not_in_design"
            assert set(rows) == {"flow_lps", "length_m", "pressure_bar", "geometry"}
            assert stored["design_comparison"]["compared"] == 2
            assert stored["newer_design_exists"] is False

            second = await platform.design(
                line["asset_id"], s.field, quantities={"flow_lps": 30, "pressure_bar": 3}
            )
            asset = await s.get("reviewer", path)
            assert asset["as_built"][0]["newer_design_exists"] is True
            assert [d["quantities"] for d in asset["designs"]] == [
                first["quantities"],
                second["quantities"],
            ]
            again = await platform.design(line["asset_id"], s.field)
            assert again == first | {"newer_design_exists": True}

            # Another asset of the same field does not take this one's design, nor list it.
            pump = await register(s, "Pump", "pump")
            other = f"/farms/{s.farm}/assets/{pump['asset_id']}"
            await s.refused(
                s.post("reviewer", f"{other}/as-built", built, status=422), "design_not_for_asset"
            )
            assert (await s.get("reviewer", other))["designs"] == []

    run(target())


def test_only_the_designs_of_the_asset_are_listed_or_make_one_older(monkeypatch):
    """A plan of the field that calls its system by the asset's id is not the asset's design."""

    async def target():
        async with Live() as s, Platform(s, monkeypatch) as platform:
            line = (await register(s, "Main line", "main_line"))["asset_id"]
            path = f"/farms/{s.farm}/assets/{line}"
            first = await platform.design(line, s.field)
            named = {
                "specification_id": first["specification_id"],
                "digest": first["content_digest"],
            }
            task, version = await s.inspection()
            measured = {"flow_lps": {"value": 27, "method": "flow meter"}}
            built = as_built(s, task, version, named, measured)
            await s.post("reviewer", f"{path}/as-built", built)
            await s.admin.execute(
                "INSERT INTO irrigation_system_specifications (specification_id, tenant_id,"
                " field_id, system_id, specification, content_digest)"
                " SELECT 'plan-' || specification_id, tenant_id, field_id, system_id,"
                " specification - 'asset_id', md5(content_digest) || md5(system_id)"
                " FROM irrigation_system_specifications WHERE specification_id = $1",
                first["specification_id"],
            )
            asset = await s.get("reviewer", path)
            assert [d["design"] for d in asset["designs"]] == [named]
            assert asset["as_built"][0]["newer_design_exists"] is False
            assert (await platform.design(line, s.field))["newer_design_exists"] is False
            # The field and its drawings now belong to another farm; what was installed does not.
            await s.admin.execute(
                "UPDATE fields SET farm_id = $2 WHERE field_id = $1", s.field, s.farm2
            )
            asset = await s.get("reviewer", path)
            assert (asset["designs"], len(asset["as_built"])) == ([], 1)

    run(target())


def test_a_newer_plan_of_a_field_makes_the_plan_an_as_built_names_older():
    """What was built from a plan of the field, before the asset had a design of its own."""

    async def target():
        async with Live() as s:
            line = (await register(s, "Main line", "main_line"))["asset_id"]
            path = f"/farms/{s.farm}/assets/{line}"
            plan = await design(s, s.field)
            task, version = await s.inspection()
            await s.post("reviewer", f"{path}/as-built", as_built(s, task, version, plan, FLOW))
            assert (await s.get("reviewer", path))["as_built"][0]["newer_design_exists"] is False
            await s.admin.execute(
                "INSERT INTO irrigation_system_specifications (specification_id, tenant_id,"
                " field_id, system_id, specification, content_digest, created_at)"
                " SELECT 'later-' || specification_id, tenant_id, field_id, system_id,"
                " specification, md5(content_digest) || md5(system_id), created_at + interval '1 s'"
                " FROM irrigation_system_specifications WHERE specification_id = $1",
                plan["specification_id"],
            )
            assert (await s.get("reviewer", path))["as_built"][0]["newer_design_exists"] is True

    run(target())


def test_an_asset_answers_with_its_latest_designs_and_says_when_there_are_more(monkeypatch):
    async def target():
        async with Live() as s, Platform(s, monkeypatch) as platform:
            line = (await register(s, "Main line", "main_line"))["asset_id"]
            path = f"/farms/{s.farm}/assets/{line}"
            first = await platform.design(line, s.field)
            assert (await s.get("reviewer", path))["designs_truncated"] is False
            # All of one moment: their order is still the same at every reading.
            await s.admin.execute(
                "INSERT INTO irrigation_system_specifications (specification_id, tenant_id,"
                " field_id, system_id, specification, content_digest, created_at)"
                " SELECT 'd' || lpad(((n * 37) % 131)::text, 3, '0') || '-' || field_id, tenant_id,"
                " field_id, system_id, specification, md5(n::text) || md5(system_id),"
                " created_at + interval '1 s'"
                " FROM irrigation_system_specifications, generate_series(1, 130) n"
                " WHERE specification_id = $1",
                first["specification_id"],
            )
            asset = await s.get("reviewer", path)
            assert asset["designs_truncated"] is True
            shown = [d["design"]["specification_id"] for d in asset["designs"]]
            assert shown == [f"d{n:03d}-{s.field}" for n in range(100, 0, -1)]

    run(target())


def test_a_design_before_v320_is_refused_by_name(monkeypatch):
    async def target():
        async with Live() as s, Platform(s, monkeypatch) as platform:
            tank = (await register(s, "Tank", "tank"))["asset_id"]
            await s.admin.execute("ALTER TABLE farm_assets RENAME TO farm_assets_away")
            try:
                await platform.refused("asset_register_not_migrated", 503, tank, s.field)
            finally:
                await s.admin.execute("ALTER TABLE farm_assets_away RENAME TO farm_assets")
            await platform.design(tank, s.field)

    run(target())


def test_the_same_design_from_several_people_at_once_is_one_design(monkeypatch):
    async def target():
        async with Live() as s, Platform(s, monkeypatch) as platform:
            line = (await register(s, "Main line", "main_line"))["asset_id"]
            stored = await asyncio.gather(*(platform.design(line, s.field) for _ in range(6)))
            assert stored == [stored[0]] * 6
            # They may meet on either unique key. A row with the same id alone stands for the other.
            from api.irrigation_state_guard import persist_manual_specification

            source = {
                "specification": {"tenant_id": s.tenant},
                "specification_digest": stored[0]["content_digest"],
                "field_id": s.field,
                "season_id": None,
                "system_id": "another key",
            }
            await persist_manual_specification(s.admin, source, s.uid("manager"))
            assert await s.admin.fetchval(
                "SELECT count(*) = 1 FROM irrigation_system_specifications"
                " WHERE tenant_id = $1::uuid",
                s.tenant,
            )

    run(target())


def test_a_design_is_stored_only_for_an_asset_it_can_be_of(monkeypatch):
    async def target():
        async with Live() as s, Platform(s, monkeypatch) as platform:
            other = f"cf-field3-{uuid.uuid4().hex[:8]}"
            await s.admin.execute(
                "INSERT INTO fields (field_id, name, farm_id, tenant_id) VALUES ($1,$1,$2,$3::uuid)",
                other,
                s.farm,
                s.tenant,
            )
            of_field = {"type": "hydraulic_node", "id": await node(s, "valve", None, s.field)}
            valve = (await register(s, "Valve", "valve", reference=of_field))["asset_id"]
            road = (await register(s, "Road", "road"))["asset_id"]
            tank = await register(s, "Tank", "tank")
            well_row = await s.admin.fetchval(
                "WITH p AS (INSERT INTO irrigation_projects (tenant_id, field_id, name)"
                " VALUES ($1::uuid, $2, 'p') RETURNING tenant_id, id),"
                " w AS (INSERT INTO irrigation_water_sources (tenant_id, project_id, source_type,"
                " name) SELECT tenant_id, id, 'well', 'w' FROM p RETURNING tenant_id, id)"
                " INSERT INTO irrigation_wells (tenant_id, water_source_id, name)"
                " SELECT tenant_id, id, 'w' FROM w RETURNING id::text",
                s.tenant,
                s.field,
            )
            of_well = {"type": "well", "id": well_row}
            well = (await register(s, "Well", "well", reference=of_well))["asset_id"]
            shed = (await register(s, "Shed", "building"))["asset_id"]
            await platform.refused("design_not_for_asset", 422, valve, other)
            await platform.refused("design_not_for_asset", 422, well, other)
            for unbuilt in (road, shed):
                await platform.refused("design_not_for_asset", 422, unbuilt, s.field)
            await platform.refused("asset_not_found", 404, valve, s.field2)
            await platform.refused("asset_not_found", 404, uuid.uuid4(), s.field)
            await platform.refused("asset_not_found", 404, valve, s.fieldx, tenant=s.other)
            await platform.design(valve, s.fieldx, status=404)
            for wrong in (
                {},
                {"flow_lps": None},
                {"flow_lps": 0},
                {"flow_lps": -1},
                {"flow_lps": "27"},
                {"flow_lps": True},
                {"flow": 27},
                {"application_efficiency": 80},
                {"volume_m3": 1e-307},
                {"length_m": 1e300},
            ):
                await platform.design(valve, s.field, status=422, quantities=wrong)
            for wrong in (
                "0001-01-01T00:00:00+14:00",
                "9999-12-31T23:59:59-14:00",
                "2099-01-01T00:00:00Z",
                "2026-12-01T00:00:00",
            ):
                await platform.design(valve, s.field, status=422, observed_at=wrong)
            await platform.design(tank["asset_id"], s.field, quantities={"volume_m3": 500})
            await s.post(
                "manager",
                f"/farms/{s.farm}/assets/{tank['asset_id']}/revisions",
                {
                    "expected_revision": 1,
                    "name": "Tank",
                    "status": "retired",
                    "parent_asset_id": None,
                    "geometry": None,
                    "reason": "cracked",
                },
            )
            await platform.refused("asset_retired", 409, tank["asset_id"], s.field)
            assert (
                await s.admin.fetchval(
                    "SELECT count(*) FROM irrigation_system_specifications WHERE tenant_id=$1::uuid",
                    s.tenant,
                )
                == 1
            )

    run(target())


def test_as_built_takes_no_evidence_of_another_farm_and_no_design_of_another_tenant():
    async def target():
        async with Live() as s:
            tank = await register(s, "Tank", "tank")
            path = f"/farms/{s.farm}/assets/{tank['asset_id']}/as-built"
            task, version = await s.inspection()
            foreign = await design(s, s.fieldx, s.other)
            await s.refused(
                s.post("reviewer", path, as_built(s, task, version, foreign, FLOW), status=404),
                "design_not_found",
            )
            await s.admin.execute(
                "INSERT INTO farm_access_grants (tenant_id, user_id, farm_id, granted_by)"
                " VALUES ($1::uuid, $2, $3, 'test-seed')",
                s.tenant,
                s.uid("reviewer"),
                s.farm2,
            )
            away, away_version = await s.inspection(field=s.field2)
            evidence = {"field_id": s.field2, "task_id": away, "version": away_version}
            await s.refused(
                s.post(
                    "reviewer",
                    path,
                    as_built(s, task, version, None, FLOW, evidence=evidence),
                    status=409,
                ),
                "as_built_evidence_not_reviewed",
            )
            await s.post("reviewer", path, as_built(s, task, version, None, FLOW))
            await s.sql_refused(
                "reviewer",
                "design_reference_mismatch",
                RAW_AS_BUILT.format(comparison="comparison", reason="NULL").replace(
                    "design_specification_id, design_digest, measurements, comparison, NULL",
                    f"'{foreign['specification_id']}', '{foreign['digest']}', measurements,"
                    " comparison, NULL",
                ),
                uuid.UUID(tank["asset_id"]),
            )

    run(target())


@pytest.mark.parametrize(
    "literal",
    ["1" + "0" * 400, "1e308", "-1e308", "Infinity", "NaN"],
    ids=["int-10e400", "1e308", "-1e308", "inf", "nan"],
)
def test_a_number_nobody_can_measure_is_refused_by_name_not_by_a_crash(literal):
    async def target():
        async with Live() as s:
            tank = await register(s, "Tank", "tank")
            base = f"/farms/{s.farm}/assets"
            headers = s.headers("reviewer") | {"content-type": "application/json"}
            task, version = await s.inspection()
            named = await design(s, s.field)
            body = as_built(s, task, version, named, {"irrigated_area_ha": {"value": 424242}})
            text = json.dumps(body | {"difference_reason": "r"}).replace("424242", literal)
            res = await s.http.post(
                f"{base}/{tank['asset_id']}/as-built", content=text, headers=headers
            )
            assert res.status_code == 422, (res.status_code, res.text[:300])
            point = {"type": "Point", "coordinates": [424242, 15]}
            text = json.dumps(asset_body("T", "tank", geometry=point)).replace("424242", literal)
            res = await s.http.post(
                base,
                content=text,
                headers=s.headers("manager") | {"content-type": "application/json"},
            )
            assert res.status_code == 422, (res.status_code, res.text[:300])

    run(target())


# ── the tables ──────────────────────────────────────────────────────────────


def test_history_cannot_be_changed_by_anyone():
    async def target():
        async with Live() as s:
            finding = await s.finding()
            well = await register(s, "Well", "well")
            task, version = await s.inspection()
            await s.post(
                "reviewer",
                f"/farms/{s.farm}/assets/{well['asset_id']}/as-built",
                as_built(s, task, version, None, FLOW),
            )
            for table, column in (
                ("corrective_findings", "title"),
                ("corrective_finding_events", "note"),
                ("farm_assets", "kind"),
                ("farm_asset_revisions", "name"),
                ("asset_as_built_versions", "difference_reason"),
            ):
                for statement in (
                    f"UPDATE {table} SET {column}={column}",
                    f"DELETE FROM {table}",
                ):
                    # The restricted role: no privilege, or the trigger where a broad grant ran.
                    with pytest.raises(asyncpg.PostgresError) as err:
                        await s.as_role("owner", statement)
                    assert err.value.sqlstate in ("42501", "55000"), (table, err.value)
                    # The schema owner bypasses RLS and privileges, not the trigger.
                    with pytest.raises(asyncpg.ObjectNotInPrerequisiteStateError):
                        await s.admin.execute(statement)
                with pytest.raises(asyncpg.ObjectNotInPrerequisiteStateError):
                    await s.admin.execute(f"TRUNCATE {table} CASCADE")
            assert (await s.get("worker", f"{s.findings}/{finding['finding_id']}"))["revision"] == 1

    run(target())


def test_v320_applied_twice_changes_nothing_and_keeps_the_rows():
    catalog = """
        SELECT 'policy', tablename, policyname, permissive || cmd || coalesce(qual, '')
               || coalesce(with_check, '')
          FROM pg_policies WHERE tablename = ANY($1::text[])
        UNION ALL
        SELECT 'trigger', c.relname, t.tgname, pg_get_triggerdef(t.oid)
          FROM pg_trigger t JOIN pg_class c ON c.oid = t.tgrelid
         WHERE NOT t.tgisinternal AND c.relname = ANY($1::text[])
        UNION ALL
        SELECT 'constraint', c.relname, k.conname, pg_get_constraintdef(k.oid)
          FROM pg_constraint k JOIN pg_class c ON c.oid = k.conrelid
         WHERE c.relname = ANY($1::text[] || ARRAY['farms', 'irrigation_system_specifications'])
        UNION ALL
        SELECT 'rls', relname, '', relrowsecurity::text || relforcerowsecurity::text
          FROM pg_class WHERE relname = ANY($1::text[])
        ORDER BY 1, 2, 3"""

    async def target():
        async with Live() as s:
            finding = await s.finding()
            before = await s.admin.fetch(catalog, list(TABLES))
            assert {r[3] for r in before if r[0] == "rls"} == {"truetrue"}
            for _ in range(2):
                await s.admin.execute(MIGRATION.read_text(encoding="utf-8"))
            assert await s.admin.fetch(catalog, list(TABLES)) == before
            privileges = await s.admin.fetch(
                "SELECT c.relname, a.privilege_type FROM pg_class c, aclexplode(c.relacl) a"
                " WHERE c.relname = ANY($1::text[]) AND a.grantee <> c.relowner"
                " AND a.privilege_type IN ('UPDATE', 'DELETE', 'TRUNCATE')",
                list(TABLES),
            )
            assert privileges == []
            assert (await s.planned(finding))["state"] == "action_planned"

    run(target())


# ── a due date that passes ──────────────────────────────────────────────────
#
# The platform's hourly job reads these findings and tells the people of the field. "Later" is
# given to it: neither the service nor the table takes a due date that is already past.


class Overdue:
    """The platform's job on the same database: its discovery pool as the owner, the rest as RLS."""

    def __init__(self, live, patch):
        self.live, self.patch = live, patch

    async def __aenter__(self):
        self.patch.syspath_prepend(str(ROOT / "services" / "sahool-platform"))
        from api import main, platform_runtime, scheduler

        self.scheduler = scheduler
        self.jobs = await asyncpg.create_pool(ADMIN_DSN, min_size=1, max_size=2)
        # A server that keeps local time: what people read says UTC all the same.
        self.app = await asyncpg.create_pool(
            DSN, min_size=1, max_size=4, server_settings={"timezone": "Asia/Aden"}
        )
        for module in (main, platform_runtime):
            self.patch.setattr(module, "_DB_POOL", self.app, raising=False)
        return self

    async def __aexit__(self, *exc):
        await self.live.admin.execute(
            "DELETE FROM alerts WHERE tenant_id = ANY($1::uuid[])",
            [self.live.tenant, self.live.other],
        )
        await self.jobs.close()
        await self.app.close()

    async def pass_(self, days):
        await self.scheduler.alert_overdue_findings(
            self.jobs, now=datetime.now(UTC) + timedelta(days=days)
        )

    async def alerts(self):
        rows = await self.live.admin.fetch(
            "SELECT status, severity, alert_type, field_id, title_ar, message_ar, alert_id"
            " FROM alerts WHERE tenant_id = ANY($1::uuid[]) ORDER BY created_at",
            [self.live.tenant, self.live.other],
        )
        return [dict(r) for r in rows]

    async def told(self):
        return await self.live.admin.fetch(
            "SELECT e.entity_id, e.payload FROM events e JOIN event_outbox o USING (event_id)"
            " WHERE e.tenant_id = $1::uuid AND e.event_type = 'alert.created'",
            self.live.tenant,
        )


def overdue_case(monkeypatch, case):
    async def target():
        async with Live() as s, Overdue(s, monkeypatch) as job:
            await case(s, job)

    run(target())


@pytest.mark.parametrize(
    "severity,shown", [("critical", "critical"), ("major", "warning"), ("minor", "info")]
)
def test_an_overdue_finding_is_told_once(monkeypatch, severity, shown):
    async def case(s, job):
        finding = await s.finding(severity=severity)
        await job.pass_(days=2)
        assert await job.alerts() == [], "its date has not passed"
        await asyncio.gather(job.pass_(days=4), job.pass_(days=4))
        await job.pass_(days=5)
        (alert,) = await job.alerts()
        assert (alert["status"], alert["severity"], alert["alert_type"]) == (
            "active",
            shown,
            "other",
        )
        assert alert["field_id"] == s.field and finding["title"] in alert["message_ar"]
        shown_at = datetime.fromisoformat(finding["due_at"]).strftime("%Y-%m-%d %H:%M (UTC)")
        assert shown_at in alert["message_ar"]
        ((name, payload),) = await job.told()
        assert name == alert["alert_id"]
        assert json.loads(payload) == {
            "alert_type": "other",
            "field_id": s.field,
            "severity": shown,
        }
        # Work on it does not repeat the alert, and neither does a person who has seen it.
        await s.admin.execute(
            "UPDATE alerts SET status = 'acknowledged' WHERE alert_id = $1", alert["alert_id"]
        )
        same_date = await s.planned(finding, due_at=finding["due_at"])
        await s.act("worker", same_date, "complete")
        await job.pass_(days=5)
        assert [a["status"] for a in await job.alerts()] == ["acknowledged"]
        # Resolved by a person: that delay is not told again until the finding changes.
        planned = await s.finding(severity=severity)
        await job.pass_(days=4)
        await s.admin.execute(
            "UPDATE alerts SET status = 'resolved' WHERE tenant_id = $1::uuid", s.tenant
        )
        await job.pass_(days=5)
        assert sum(a["status"] == "active" for a in await job.alerts()) == 1
        await s.planned(planned)
        await job.pass_(days=5)
        assert sum(a["status"] == "active" for a in await job.alerts()) == 2

    overdue_case(monkeypatch, case)


def test_an_earlier_date_settles_the_old_alert_too(monkeypatch):
    async def case(s, job):
        finding = await s.finding()
        await job.pass_(days=4)
        await s.planned(finding, due_at=due(1))
        await job.pass_(days=5)
        old, new = await job.alerts()
        assert (old["status"], new["status"]) == ("resolved", "active")
        assert due(1)[:10] in new["message_ar"]

    overdue_case(monkeypatch, case)


def test_overdue_findings_are_told_while_farm_grants_are_enforced(monkeypatch):
    """Nobody granted the job a farm; it has to see every field of the tenant all the same."""
    monkeypatch.setenv("SAHOOL_FARM_SCOPE_ENFORCE", "1")

    async def case(s, job):
        finding = await s.finding()
        await job.pass_(days=4)
        assert [a["status"] for a in await job.alerts()] == ["active"]
        assert len(await job.told()) == 1
        await s.planned(finding, due_at=due(9))
        await job.pass_(days=5)
        assert [a["status"] for a in await job.alerts()] == ["resolved"]

    overdue_case(monkeypatch, case)


def test_the_job_is_quiet_before_v320_and_loud_when_it_sees_no_tenant(monkeypatch, caplog):
    async def case(s, job):
        await s.finding()
        empty = await asyncpg.create_pool(ADMIN_DSN, database="postgres", min_size=1, max_size=1)
        try:
            assert await job.scheduler.alert_overdue_findings(empty) == 0
        finally:
            await empty.close()
        assert await job.scheduler.alert_overdue_findings(None) == 0
        assert "overdue_corrective_findings" not in caplog.text
        # The restricted role reads no tenant's findings: a wrong setting, not a day without delays.
        assert await job.scheduler.alert_overdue_findings(job.app) == 0
        assert "overdue_corrective_findings" in caplog.text and "NOBYPASSRLS" in caplog.text
        assert await job.alerts() == []

    overdue_case(monkeypatch, case)


def test_a_new_date_settles_the_alert_and_a_second_delay_is_told_again(monkeypatch):
    async def case(s, job):
        finding = await s.finding()
        await job.pass_(days=4)
        planned = await s.act(
            "manager",
            finding,
            "plan",
            owner_user_id=int(s.uid("worker")),
            due_at=due(9),
        )
        await job.pass_(days=5)
        assert [a["status"] for a in await job.alerts()] == ["resolved"]
        await job.pass_(days=10)
        assert [a["status"] for a in await job.alerts()] == ["resolved", "active"]
        assert len(await job.told()) == 2
        assert planned["revision"] == 2

    overdue_case(monkeypatch, case)


@pytest.mark.parametrize("seen", ["active", "acknowledged"])
def test_a_new_date_that_passes_between_two_runs_is_told_too(monkeypatch, seen):
    async def case(s, job):
        finding = await s.finding()
        await job.pass_(days=4)
        await s.admin.execute(
            "UPDATE alerts SET status = $2 WHERE tenant_id = $1::uuid", s.tenant, seen
        )
        await s.planned(finding, due_at=due(9))
        await job.pass_(days=10)
        await job.pass_(days=11)
        old, new = await job.alerts()
        assert (old["status"], new["status"]) == ("resolved", "active")
        assert due(9)[:10] in new["message_ar"] and len(await job.told()) == 2

    overdue_case(monkeypatch, case)


def test_an_overdue_finding_that_waits_for_its_reviewer_says_so(monkeypatch):
    async def case(s, job):
        await s.done()
        await job.pass_(days=4)
        (alert,) = await job.alerts()
        assert "تنتظر مراجعاً" in alert["message_ar"] and "عالِجها" not in alert["message_ar"]

    overdue_case(monkeypatch, case)


def test_closing_a_finding_settles_its_alert_and_only_its_own(monkeypatch):
    async def case(s, job):
        first, second = await s.finding(title="First"), await s.finding(title="Second")
        await job.pass_(days=4)
        planned = await s.planned(first, due_at=first["due_at"])
        done = await s.act("worker", planned, "complete")
        task, version = await s.inspection()
        closed = await s.act(
            "reviewer2", done, "close", evidence_task_id=task, evidence_version=version
        )
        assert closed["state"] == "closed"
        await job.pass_(days=5)
        assert {
            a["message_ar"].split("«")[1].split("»")[0]: a["status"] for a in await job.alerts()
        } == {"First": "resolved", "Second": "active"}
        assert second["state"] == "open"
        # Reopened with the date it had: overdue again.
        await s.act("reviewer", closed, "reopen")
        await job.pass_(days=5)
        assert sorted(a["status"] for a in await job.alerts()) == ["active", "active", "resolved"]

    overdue_case(monkeypatch, case)


def test_the_alerts_of_this_job_say_nothing_about_thresholds(monkeypatch):
    async def case(s, job):
        from api.routers import policy_learning
        from core.canonical_schemas import UserRole, UserSchema

        owner = UserSchema(
            user_id="1", tenant_id=str(s.tenant), role=UserRole.OWNER, name_ar="مالك"
        )
        closed = await s.finding()
        await s.finding()
        await job.pass_(days=4)
        await s.planned(closed, due_at=due(10))
        await job.pass_(days=1)
        assert sorted(a["status"] for a in await job.alerts()) == ["active", "resolved"]
        await s.admin.execute(
            "INSERT INTO alerts (alert_id, tenant_id, field_id, alert_type, severity, status)"
            " SELECT start || left(md5(random()::text), 15), $1::uuid, $2, 'other', 'info',"
            " 'acknowledged' FROM unnest(ARRAY['alr_', 'alr_cf']) start",
            s.tenant,
            s.field,
        )
        said = await policy_learning.threshold_suggestions(user=owner)
        assert said["outcomes_considered"] == 2
        assert said["per_type"]["other"]["useful"] == 2

    overdue_case(monkeypatch, case)


@pytest.mark.parametrize("failing", ["tenant", "other"])
def test_a_tenant_that_fails_does_not_hold_back_the_others(monkeypatch, failing):
    async def case(s, job):
        from api.event_bus import EventBus

        await s.finding()
        await s.copy_findings_to_the_other_tenant()
        real, broken = EventBus.emit, {getattr(s, failing)}

        async def emit(self, **event):
            if event["tenant_id"] in broken:
                raise ConnectionError("the database is away for a moment")
            return await real(self, **event)

        monkeypatch.setattr(EventBus, "emit", emit)
        with pytest.raises(RuntimeError, match="not read for 1 tenant"):
            await job.pass_(days=4)
        (kept,) = await job.alerts()
        told_field = s.fieldx if failing == "tenant" else s.field
        assert kept["field_id"] == told_field, "an alert nobody was told of is not kept"
        broken.clear()
        await job.pass_(days=4)
        assert {a["field_id"] for a in await job.alerts()} == {s.field, s.fieldx}
        assert len(await job.alerts()) == 2 and len(await job.told()) == 1

    overdue_case(monkeypatch, case)
