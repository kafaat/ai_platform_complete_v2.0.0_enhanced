"""
services/sahool-platform/api/field_lifecycle.py — Field Lifecycle Engine

State machine للحقل (موسم واحد):

    CREATED → PREPARED → PLANTED → GROWING → MATURE → HARVESTED → POST_HARVEST
                                                                       ↓
                                                                  (يعود إلى PREPARED للموسم التالي)

الـSQL trigger في migrations/v10 يفرض الانتقالات. هذه الـPython API هي
واجهة داخلية مستقلة عن مسار التحقق من الانتقال.

ملاحظة منهجيّة (صادقة):
  المستند الخارجي زعم أنّ هذا يُحوّل النظام إلى "Temporal Agricultural Operating
  Kernel". هذا تأطير مُضخَّم. الواقع: state machine بسيط يمنع انتقالات غير
  منطقيّة (مثل "حصاد حقل لم يُزرع"). هذا مفيد لكنّه ليس "operating kernel".
"""

from __future__ import annotations

import logging
import uuid
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime
from enum import Enum
from typing import TYPE_CHECKING

from api.field_aggregate_ports import lifecycle as commands
from shared.owner_calls import owner_db

if TYPE_CHECKING:
    import asyncpg

logger = logging.getLogger(__name__)


# ─── Stages ─────────────────────────────────────────────────────


class LifecycleStage(str, Enum):  # noqa: UP042 (intentional str-mixin for JSON/Pydantic value serialization)
    CREATED = "CREATED"
    PREPARED = "PREPARED"
    PLANTED = "PLANTED"
    GROWING = "GROWING"
    MATURE = "MATURE"
    HARVESTED = "HARVESTED"
    POST_HARVEST = "POST_HARVEST"


VALID_TRANSITIONS: dict[LifecycleStage, list[LifecycleStage]] = {
    LifecycleStage.CREATED: [LifecycleStage.PREPARED],
    LifecycleStage.PREPARED: [LifecycleStage.PLANTED],
    LifecycleStage.PLANTED: [LifecycleStage.GROWING],
    LifecycleStage.GROWING: [LifecycleStage.MATURE],
    LifecycleStage.MATURE: [LifecycleStage.HARVESTED],
    LifecycleStage.HARVESTED: [LifecycleStage.POST_HARVEST],
    LifecycleStage.POST_HARVEST: [LifecycleStage.PREPARED],  # موسم جديد
}


def is_valid_transition(from_stage: LifecycleStage, to_stage: LifecycleStage) -> bool:
    """نظير SQL function `valid_lifecycle_transition` للتحقّق المسبق."""
    return to_stage in VALID_TRANSITIONS.get(from_stage, [])


# ─── Types ──────────────────────────────────────────────────────


@dataclass
class FieldLifecycle:
    lifecycle_id: str
    field_id: str
    tenant_id: str
    season_id: str | None
    current_stage: LifecycleStage
    stage_entered_at: datetime


@dataclass
class LifecycleTransition:
    transition_id: str
    lifecycle_id: str
    from_stage: LifecycleStage | None
    to_stage: LifecycleStage
    transitioned_at: datetime
    changed_by: str
    command_id: str | None
    reason: str | None


# ─── Engine ─────────────────────────────────────────────────────


class LifecycleError(Exception):
    """خطأ في الـlifecycle (انتقال غير صالح، lifecycle مفقود، إلخ)."""


class FieldLifecycleEngine:
    """
    Operations:
        - get_or_create(field_id, season_id) → FieldLifecycle
        - transition(lifecycle_id, to_stage, changed_by, command_id=None, reason=None) → LifecycleTransition
        - get_history(lifecycle_id) → List[LifecycleTransition]
        - get_state(field_id, season_id) → FieldLifecycle | None
    """

    def __init__(self, pool: asyncpg.Pool, *, tenant_id: str | None = None):
        self.pool = pool
        self.tenant_id = str(uuid.UUID(str(tenant_id))) if tenant_id else None

    @asynccontextmanager
    async def _scope(self, tenant_id: str | None):
        """Use transaction-local tenant context like tenant_connection. Never
        carry a previous request's tenant in a pooled connection or instance.
        """
        supplied = str(uuid.UUID(str(tenant_id))) if tenant_id else None
        if self.tenant_id and supplied and self.tenant_id != supplied:
            raise LifecycleError("tenant mismatch")
        tenant = self.tenant_id or supplied
        if not tenant:
            raise LifecycleError("tenant required for lifecycle access")
        async with self.pool.acquire() as conn, conn.transaction():
            bound = await conn.fetchval("SELECT current_setting('app.current_tenant',true)")
            if bound and bound != tenant:
                raise LifecycleError("connection tenant mismatch")
            await conn.execute("SELECT set_config('app.current_tenant',$1,true)", tenant)
            yield conn, tenant

    async def get_or_create(
        self, field_id: str, tenant_id: str, season_id: str | None = None
    ) -> FieldLifecycle:
        async with self._scope(tenant_id) as (conn, tenant):
            row = await commands.get_or_create(conn, tenant, field_id, season_id)
            if row is None:
                raise LifecycleError("field or season not found")
            return self._row_to_lifecycle(row)

    async def transition(
        self,
        lifecycle_id: str,
        to_stage: LifecycleStage,
        changed_by: str,
        command_id: str | None = None,
        reason: str | None = None,
        occurred_at: datetime | None = None,
        enforcement_mode: str = "LIVE",
        *,
        tenant_id: str | None = None,
    ) -> LifecycleTransition:
        if enforcement_mode not in {"LIVE", "REPLAY"}:
            raise LifecycleError("invalid lifecycle enforcement mode")
        if occurred_at is not None and occurred_at.utcoffset() is None:
            raise LifecycleError("timezone required")
        async with self._scope(tenant_id) as (conn, tenant):
            lc_row = await owner_db(conn).fetchrow(
                """SELECT l.current_stage,l.tenant_id FROM field_lifecycle l
                   JOIN fields f ON f.tenant_id = l.tenant_id AND f.field_id=l.field_id
                   WHERE l.lifecycle_id=$1 AND l.tenant_id=$2::uuid
                   AND sc_field_writable(f.field_id) FOR UPDATE OF l""",
                uuid.UUID(lifecycle_id),
                tenant,
            )
            result = await self._transition_locked(
                conn,
                lc_row,
                lifecycle_id,
                to_stage,
                changed_by,
                command_id,
                reason,
                occurred_at,
                enforcement_mode,
            )
        # Exit the transaction first, so the rejection record is durable.
        if isinstance(result, LifecycleError):
            raise result
        return result

    async def _transition_locked(
        self,
        conn,
        lc_row,
        lifecycle_id: str,
        to_stage: LifecycleStage,
        changed_by: str,
        command_id: str | None,
        reason: str | None,
        occurred_at: datetime | None,
        enforcement_mode: str,
    ) -> LifecycleTransition | LifecycleError:
        """منطق الانتقال بعد قفل الصفّ (FOR UPDATE). يفترض conn داخل معاملة.

        فُصِل عن transition() كي يدوم قفل الصفّ من القراءة حتّى الإدراج ضمن
        نفس المعاملة، فيُسلسِل المتزامنين على نفس الـlifecycle حتميّاً.
        """
        # (منطق مقفول بـFOR UPDATE ضمن المعاملة أعلاه)
        current = lc_row["current_stage"] if lc_row else None
        if current is None:
            raise LifecycleError(f"lifecycle {lifecycle_id} not found")
        lifecycle_tenant_id = lc_row["tenant_id"]

        if command_id:
            command = uuid.UUID(command_id)
            if not await conn.fetchval(
                "SELECT 1 FROM commands WHERE command_id=$1 AND tenant_id=$2",
                command,
                lifecycle_tenant_id,
            ):
                raise LifecycleError("command not found")
            previous = await conn.fetchrow(
                """
                SELECT * FROM field_lifecycle_transitions
                WHERE lifecycle_id=$1 AND command_id=$2 AND to_stage=$3 ORDER BY seq LIMIT 1
                """,
                uuid.UUID(lifecycle_id),
                command,
                to_stage.value,
            )
            if previous:
                if (
                    previous["changed_by"] != changed_by
                    or previous["reason"] != reason
                    or (occurred_at is not None and previous["occurred_at"] != occurred_at)
                ):
                    raise LifecycleError("command replay conflict")
                return self._receipt(previous)

        current_stage = LifecycleStage(current)
        if not is_valid_transition(current_stage, to_stage):
            allowed = VALID_TRANSITIONS.get(current_stage, [])
            raise LifecycleError(
                f"Invalid transition: {current_stage.value} → {to_stage.value}. "
                f"Allowed from {current_stage.value}: {[s.value for s in allowed]}"
            )

        # Temporal Invariant (مراجعة 10): امنع الانتقال المتأخّر/خارج الترتيب.
        # المقارنة ضدّ آخر occurred_at (وقت الحقيقة) لا transitioned_at (NOW).
        # mode=LIVE يرفض الـregression؛ mode=REPLAY يسمح (إعادة بناء تاريخيّة).
        # الرفض لا يُفقَد — يُسجَّل في lifecycle_temporal_rejections للتسوية.
        if occurred_at is not None and enforcement_mode == "LIVE":
            last = await conn.fetchrow(
                """SELECT occurred_at, seq FROM field_lifecycle_transitions
                   WHERE lifecycle_id = $1 AND occurred_at IS NOT NULL
                   ORDER BY occurred_at DESC, seq DESC LIMIT 1""",
                uuid.UUID(lifecycle_id),
            )
            if last and last["occurred_at"] is not None and occurred_at < last["occurred_at"]:
                # احفظ سبب رفض الانتقال مع المستأجر على المعاملة ذاتها.
                await conn.execute(
                    """INSERT INTO lifecycle_temporal_rejections
                         (tenant_id, lifecycle_id, to_stage, occurred_at,
                          last_occurred_at, reason)
                       VALUES ($1, $2, $3, $4, $5, $6)""",
                    lifecycle_tenant_id,
                    uuid.UUID(lifecycle_id),
                    to_stage.value,
                    occurred_at,
                    last["occurred_at"],
                    "temporal regression: occurred_at أقدم من آخر انتقال",
                )
                return LifecycleError(
                    f"Temporal regression مرفوض (LIVE): occurred_at "
                    f"({occurred_at.isoformat()}) أقدم من آخر occurred_at "
                    f"({last['occurred_at'].isoformat()}). سُجِّل للتسوية، لم يُفقَد."
                )

        import asyncpg

        try:
            row = await commands.record_transition(
                conn,
                lifecycle_id=uuid.UUID(lifecycle_id),
                to_stage=to_stage.value,
                changed_by=changed_by,
                command_id=uuid.UUID(command_id) if command_id else None,
                reason=reason,
                occurred_at=occurred_at,
            )
        except asyncpg.PostgresError as exc:
            raise LifecycleError("DB rejected transition") from exc
        return self._receipt(row)

    @staticmethod
    def _receipt(row) -> LifecycleTransition:
        return LifecycleTransition(
            transition_id=str(row["transition_id"]),
            lifecycle_id=str(row["lifecycle_id"]),
            from_stage=LifecycleStage(row["from_stage"]) if row["from_stage"] else None,
            to_stage=LifecycleStage(row["to_stage"]),
            transitioned_at=row["transitioned_at"],
            changed_by=row["changed_by"],
            command_id=str(row["command_id"]) if row["command_id"] else None,
            reason=row["reason"],
        )

    async def get_history(
        self, lifecycle_id: str, *, tenant_id: str | None = None
    ) -> list[LifecycleTransition]:
        async with self._scope(tenant_id) as (conn, tenant):
            rows = await conn.fetch(
                """
                SELECT tr.* FROM field_lifecycle_transitions tr JOIN field_lifecycle l USING(lifecycle_id)
                WHERE l.lifecycle_id=$1 AND l.tenant_id=$2::uuid AND sc_field_visible(l.field_id)
                ORDER BY tr.transitioned_at,tr.seq
                """,
                uuid.UUID(lifecycle_id),
                tenant,
            )
            return [self._receipt(row) for row in rows]

    async def get_state(
        self, field_id: str, season_id: str | None = None, *, tenant_id: str | None = None
    ) -> FieldLifecycle | None:
        async with self._scope(tenant_id) as (conn, tenant):
            row = await conn.fetchrow(
                """
                SELECT * FROM field_lifecycle WHERE field_id=$1 AND tenant_id=$2::uuid
                AND season_id IS NOT DISTINCT FROM $3::text AND sc_field_visible(field_id)
                """,
                field_id,
                tenant,
                season_id,
            )
            return self._row_to_lifecycle(row) if row else None

    def _row_to_lifecycle(self, row) -> FieldLifecycle:
        return FieldLifecycle(
            lifecycle_id=str(row["lifecycle_id"]),
            field_id=str(row["field_id"]),
            tenant_id=str(row["tenant_id"]),
            season_id=str(row["season_id"]) if row["season_id"] else None,
            current_stage=LifecycleStage(row["current_stage"]),
            stage_entered_at=row["stage_entered_at"],
        )
