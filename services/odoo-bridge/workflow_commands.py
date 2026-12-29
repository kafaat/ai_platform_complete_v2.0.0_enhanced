"""ERP workflow writes. State and lease change together, guarded by the same worker identity."""

from typing import Any

from shared.owner_calls import owner_db


class WorkflowLeasedError(RuntimeError):
    """يُرفَع حين يكون workflow محجوزاً بعقد حيّ (single-writer lease) لعامل آخر.

    حارس الكاتب-الواحد: workflow قابل للاستئناف بلا عقد كان يسمح لعاملَين
    باستئناف نفس workflow_id فينفّذان الخطوات معاً (تنفيذ مزدوج لأثر جانبيّ).
    استثناء واضح قابل للالتقاط (لا يُعطّل العمليّة) — على المتّصل أن يلتقطه
    ويتخطّى/يؤجّل (عامل آخر يملك التنفيذ الآن). عقد منتهٍ قابل لإعادة المطالبة.
    """

    def __init__(self, workflow_id: str, owner: str | None = None) -> None:
        self.workflow_id = workflow_id
        self.owner = owner
        super().__init__(
            f"workflow '{workflow_id}' محجوز بعقد حيّ لعامل آخر"
            + (f" (owner={owner})" if owner else "")
            + " — حارس الكاتب-الواحد يمنع التنفيذ المزدوج."
        )


def _lease_refuses(lease_owner: Any, lease_live: Any, worker_id: str) -> bool:
    """قرار الرفض النقيّ (DB-less، قابل للاختبار وحدويّاً): عقد حيّ بيد مالك مختلف
    يمنع التنفيذ. عقد فارغ/منتهٍ (lease_live=False) أو بيد نفس العامل ⇒ لا رفض
    (قابل للمطالبة/التجديد). مصدر واحد لمنطق الرفض بين claim والاختبارات."""
    return bool(lease_live) and lease_owner is not None and lease_owner != worker_id


_WORKFLOW_UPSERT_SQL = """
    INSERT INTO workflow_state
      (workflow_id, tenant_id, status, completed_steps, step_results, context,
       current_step, error, compensated_steps, workflow_version, correlation_id,
       compensation_failures, updated_at)
    VALUES ($1,$2::uuid,$3,$4::jsonb,$5::jsonb,$6::jsonb,$7,$8,$9::jsonb,$10,$11,$12::jsonb,NOW())
    ON CONFLICT (workflow_id) DO UPDATE SET
      status=EXCLUDED.status, completed_steps=EXCLUDED.completed_steps,
      step_results=EXCLUDED.step_results, context=EXCLUDED.context,
      current_step=EXCLUDED.current_step, error=EXCLUDED.error,
      compensated_steps=EXCLUDED.compensated_steps,
      workflow_version=EXCLUDED.workflow_version,
      correlation_id=EXCLUDED.correlation_id,
      compensation_failures=EXCLUDED.compensation_failures, updated_at=NOW()
    WHERE workflow_state.tenant_id=EXCLUDED.tenant_id
      AND (workflow_state.lease_owner IS NULL OR workflow_state.lease_owner=$13
           OR workflow_state.lease_expires_at IS NULL OR workflow_state.lease_expires_at<=NOW())
"""


def _state_insert_args(state: dict) -> tuple:
    """يحوّل الحالة إلى وسائط upsert (بترتيب _WORKFLOW_UPSERT_SQL). JSON يُسلسَل."""
    import json

    d = state
    return (
        d["workflow_id"],
        d["tenant_id"],
        d["status"],
        json.dumps(d["completed_steps"]),
        json.dumps(d["step_results"]),
        json.dumps(d["context"]),
        d["current_step"],
        d["error"],
        json.dumps(d["compensated_steps"]),
        d["workflow_version"],
        d["correlation_id"],
        json.dumps(d["compensation_failures"]),
    )


async def _take_lease(conn, workflow_id: str, worker: str, seconds: int) -> None:
    await owner_db(conn).execute(
        "UPDATE workflow_state SET lease_owner=$2, "
        "lease_expires_at=NOW()+make_interval(secs=>$3::float8) "
        "WHERE workflow_id=$1",
        workflow_id,
        worker,
        float(seconds),
    )


async def save(conn, state: dict, worker: str, seconds: int) -> None:
    """Never allow a stale worker to complete or alter a newly leased row."""
    if not state.get("tenant_id"):
        raise ValueError("workflow_tenant_missing")
    async with conn.transaction():
        await conn.execute(
            "SELECT set_config('app.current_tenant', $1, true)", str(state["tenant_id"])
        )
        written = await owner_db(conn).execute(
            _WORKFLOW_UPSERT_SQL, *_state_insert_args(state), worker
        )
        if written == "INSERT 0 0":
            raise WorkflowLeasedError(state["workflow_id"])
        if state["status"] == "running":
            await _take_lease(conn, state["workflow_id"], worker, seconds)
        else:
            await owner_db(conn).execute(
                "UPDATE workflow_state SET lease_owner=NULL, lease_expires_at=NULL WHERE workflow_id=$1",
                state["workflow_id"],
            )


async def claim(conn, workflow_id: str, tenant: str | None, worker: str, seconds: int):
    """Refuse a locked row; an unlocked terminal row does not need a lease."""
    async with conn.transaction():
        await conn.execute("SELECT set_config('app.current_tenant', $1, true)", str(tenant or ""))
        row = await owner_db(conn).fetchrow(
            "SELECT *, (lease_owner IS NOT NULL AND lease_expires_at IS NOT NULL "
            "AND lease_expires_at > NOW()) AS lease_live "
            "FROM workflow_state WHERE workflow_id=$1 FOR UPDATE SKIP LOCKED",
            workflow_id,
        )
        if row is None:
            if (
                await conn.fetchrow(
                    "SELECT 1 FROM workflow_state WHERE workflow_id=$1", workflow_id
                )
                is not None
            ):
                raise WorkflowLeasedError(workflow_id)
            return None
        if _lease_refuses(row["lease_owner"], row["lease_live"], worker):
            raise WorkflowLeasedError(workflow_id, row["lease_owner"])
        if row["status"] not in ("completed", "compensated", "compensation_failed"):
            await _take_lease(conn, workflow_id, worker, seconds)
        return row
