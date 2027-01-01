"""Private evidence under an existing alert. A decision never releases inventory."""

from __future__ import annotations

from datetime import datetime
from typing import Literal
from uuid import UUID

from core.authorization import Permission, has_permission
from core.canonical_schemas import UserRole
from core.farm_operations_ledger import LAB_STORAGE_DIGEST_SQL
from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field

from api.alert_models import AlertSummary
from api.farm_scope import ON_VISIBLE_ALERT, on_visible_field


class CaseEntry(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    event_id: UUID
    expected_revision: int = Field(strict=True, ge=0, le=3)
    action: Literal["open", "confirm", "dismiss", "appeal", "uphold", "reverse"]
    note: str = Field(min_length=1, max_length=1200)
    doc_id: str = Field(min_length=1, max_length=50)
    doc_version: int = Field(strict=True, ge=1, le=2147483647)


class CaseRecord(CaseEntry):
    actor_id: str
    recorded_at: datetime
    reference_current: bool


class InvestigatedAlert(AlertSummary):
    investigation: list[CaseRecord]


def require_case_access(user):
    if user.role != UserRole.OWNER or not has_permission(user, Permission.DOCUMENT_VIEW):
        raise HTTPException(403, "alert_investigation_owner_required")


async def history(conn, user, alert_id):
    require_case_access(user)
    rows = await conn.fetch(
        f"""
        SELECT i.event_id,i.revision-1 AS expected_revision,i.action,i.actor_id,
          i.note,i.doc_id,i.doc_version,i.recorded_at,
          EXISTS(SELECT 1 FROM documents d
             WHERE d.tenant_id=i.tenant_id AND d.doc_id=i.doc_id
               AND d.version=i.doc_version AND d.field_id IS NOT DISTINCT FROM alerts.field_id
               AND {on_visible_field("d.field_id")}
               AND {LAB_STORAGE_DIGEST_SQL}=i.reference_digest FOR SHARE) AS reference_current
        FROM alert_investigations i
        JOIN alerts USING(tenant_id,alert_id)
        WHERE i.tenant_id=$1::uuid AND i.alert_id=$2 AND {ON_VISIBLE_ALERT}
        ORDER BY i.revision""",
        str(user.tenant_id),
        alert_id,
    )
    return [CaseRecord(**dict(r)) for r in rows]


async def record_case(conn, user, alert_id, entry):
    """Serialize per alert. Replay the same event, refuse altered or stale commands."""
    require_case_access(user)
    tenant, actor = str(user.tenant_id), str(user.user_id)
    alert = await conn.fetchrow(
        f"""SELECT field_id FROM alerts
        WHERE tenant_id=$1::uuid AND alert_id=$2 AND {ON_VISIBLE_ALERT} FOR UPDATE""",
        tenant,
        alert_id,
    )
    if alert is None:
        raise HTTPException(404, "alert_not_found")
    prior = await history(conn, user, alert_id)
    for old in prior:
        if old.event_id == entry.event_id:
            if (
                old.actor_id != actor
                or old.model_dump(include=set(CaseEntry.model_fields)) != entry.model_dump()
            ):
                raise HTTPException(409, "alert_investigation_event_conflict")
            return prior
    revision = len(prior)
    actions = ({"open"}, {"confirm", "dismiss"}, {"appeal"}, {"uphold", "reverse"})
    if revision != entry.expected_revision or entry.action not in actions[revision]:
        raise HTTPException(409, "alert_investigation_transition")
    if revision in (1, 3):
        if any(r.actor_id == actor for r in prior):
            raise HTTPException(403, "alert_investigation_independent_review_required")
        if not all(r.reference_current for r in prior):
            raise HTTPException(409, "alert_investigation_stale_evidence")
    digest = await conn.fetchval(
        f"""SELECT {LAB_STORAGE_DIGEST_SQL} FROM documents
        WHERE tenant_id=$1::uuid AND doc_id=$2 AND version=$3
        AND field_id IS NOT DISTINCT FROM $4::varchar
        AND {on_visible_field("documents.field_id")} AND storage_ref ~ '[^[:space:]]'
        FOR SHARE""",
        tenant,
        entry.doc_id,
        entry.doc_version,
        alert["field_id"],
    )
    if not digest:
        raise HTTPException(422, "alert_investigation_document_unavailable")
    await conn.execute(
        """INSERT INTO alert_investigations
        (tenant_id,alert_id,event_id,revision,actor_id,action,note,doc_id,doc_version,reference_digest)
        VALUES($1::uuid,$2,$3,$4,$5,$6,$7,$8,$9,$10)""",
        tenant,
        alert_id,
        entry.event_id,
        revision + 1,
        actor,
        entry.action,
        entry.note,
        entry.doc_id,
        entry.doc_version,
        digest,
    )
    return await history(conn, user, alert_id)
