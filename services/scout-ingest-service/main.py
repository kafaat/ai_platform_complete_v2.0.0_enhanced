#!/usr/bin/env python3
"""SAHOOL scout-ingest-service — owner of external field-submission ingest (SCOUT-INGEST-01 / B1.2b).

**لماذا خدمة مستقلّة لا مسار منصّة (تصحيح قرار (ج)):** حُرّاس المنصّة الأربعة (route-budget-does-not-grow،
route-budget-reduced، route-ownership، mutating-auth) رفضت إضافة مسار للمنصّة — الانضباط: المنصّة تُقلّص
مساراتها. السابقة #201 (field-management-service) حسمت النمط: **مدخل خارجيّ ⇒ خدمة مالكة**. فهذه الخدمة
تملك مسار الإدخال + جدول ``external_submissions`` (db_ownership.yml).

**عقد الأمان (fail-closed، بلا fallback):**
  • **اعتماد لكلّ مصدر لا توكن مشترك:** ``X-Scout-Ingest-Token`` → sha256 → ``resolve_ingest_source``
    (SECURITY DEFINER، v198) → المستأجِر. لا ``SAHOOL_AGENT_TOKEN`` ولا JWT هنا. بلا توكن ⇒ 401 ·
    مصدر مجهول/معطَّل ⇒ 403 (إبطال مصدر = سطر لا يمسّ غيره).
  • **الهويّة لا من المُرسِل:** tenant/provider/server/form من السجلّ المُحلَّل.
  • **RLS فعّال:** الدور المقيَّد ``sahool_ingest`` (NOBYPASSRLS)؛ كلّ عمليّة تضبط ``app.current_tenant``
    (session-scoped ``false`` — نمط raster-service، اتّصال قصير لكلّ عمليّة).
  • DATABASE_URL غير مضبوط ⇒ 503. أيّ خطأ asyncpg ⇒ 503 (لا 500، لا اختلاق).
  • خلف ``SCOUT_INGEST_ENABLED`` (افتراضيّ off ⇒ 404).

المنطق النقيّ (المحوّل + قرار الإدخال) في ``shared/contracts/ingest`` (مُختبَر في tests_v9) — تستهلكه هذه
الخدمة عبر Dockerfile (``COPY shared/`` + PYTHONPATH). لا تكرار منطق.
"""

from __future__ import annotations

import hashlib
import json
import os
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from shared.contracts.ingest.ingest_handler import IngestPorts, process_submission
from shared.contracts.ingest.kobo_adapter import build_envelope_from_kobo
from shared.contracts.ingest.odk_adapter import build_envelope_from_odk
from shared.refused_request import refused_request
from shared.security.trusted_tenant import service_token_ok

VERSION = os.getenv("SERVICE_VERSION", "9.1.0-scout-ingest")
DATABASE_URL = os.getenv("DATABASE_URL", "")
# قناة قراءة نموذج B1.3 المملوك: توكن خدمة **مخصّص** (لا SAHOOL_AGENT_TOKEN المشترك) — يستهلكه
# المستهلك الداخليّ عبر /internal، فلا يكتشف أحدٌ الجدول عبر SQL مباشر (مرض direct-DB في p4).
READ_TOKEN = os.getenv("SCOUT_INGEST_READ_TOKEN", "")
_ENABLED_TRUE = {"1", "true", "yes", "on"}

app = FastAPI(title="SAHOOL Scout Ingest Service", version=VERSION)
app.add_exception_handler(RequestValidationError, refused_request)

# SEASON-RECORD-ENTRY-01: النقاط الستّ لإدخال سجلّ الموسم (خلف SEASON_ENTRY_ENABLED، صفر مسار منصّة).
from season_api import router as season_router  # noqa: E402

app.include_router(season_router)

# SCOUT-PHOTO (v260): صورة المشاهدة دليلٌ في جدولها المملوك scout_photo_evidence (خلف SCOUT_MEDIA_ENABLED).
from media_api import router as media_router  # noqa: E402

app.include_router(media_router)

# Owner phases 6-11: explicit evidence links, specialist review, tissue custody, treatment plan
# review, retention, and the tenant-owner admin API for grants and governance. Each is behind its
# own flag (default 0); none authorises a diagnosis, a pesticide or a deletion.
from detection_link_api import router as detection_link_router  # noqa: E402
from evidence_retention_api import router as evidence_retention_router  # noqa: E402
from grants_admin_api import router as grants_admin_router  # noqa: E402
from human_review_api import router as human_review_router  # noqa: E402
from lab_link_api import router as lab_link_router  # noqa: E402
from tissue_samples_api import router as tissue_samples_router  # noqa: E402
from treatment_review_api import router as treatment_review_router  # noqa: E402

for _router in (
    detection_link_router,
    lab_link_router,
    human_review_router,
    tissue_samples_router,
    treatment_review_router,
    evidence_retention_router,
    grants_admin_router,
):
    app.include_router(_router)


def _enabled() -> bool:
    return os.getenv("SCOUT_INGEST_ENABLED", "0").strip().lower() in _ENABLED_TRUE


async def _connect():
    """اتّصال قصير لكلّ عمليّة (نمط raster-service/field-management — لا pool عبر حلقات أحداث).

    DATABASE_URL غير مضبوط ⇒ 503 fail-closed. ``statement_cache_size=0`` آمن خلف pgbouncer.
    """
    if not DATABASE_URL:
        raise HTTPException(
            status_code=503, detail="ingest database not configured (DATABASE_URL unset)"
        )
    import asyncpg

    return await asyncpg.connect(DATABASE_URL, statement_cache_size=0)


def _normalize_odk(raw: dict[str, Any]) -> dict[str, Any]:
    """تعيين v1 (مُصدَّر، أدنى): field_id + خاصّية/قيمة رصد. لا اختلاق: ما غاب يبقى غائباً."""
    out: dict[str, Any] = {}
    fid = raw.get("field_id") or raw.get("fieldId")
    if isinstance(fid, str) and fid.strip():
        out["field_id"] = fid.strip()
    for k in ("observed_property", "value", "note", "observed_at"):
        if k in raw:
            out[k] = raw[k]
    return out


def _normalize_kobo(raw: dict[str, Any]) -> dict[str, Any]:
    """تعيين Kobo v1: نفس الحقول، مع دعم مفاتيح Kobo المسطّحة بالمجموعة (group/field_id)."""
    out: dict[str, Any] = {}
    fid = raw.get("field_id") or raw.get("fieldId")
    if not (isinstance(fid, str) and fid.strip()):
        # Kobo يسطّح المجموعات بـ"/": ابحث عن مفتاح ينتهي بـ.../field_id
        for k, v in raw.items():
            if k.endswith("/field_id") and isinstance(v, str) and v.strip():
                fid = v
                break
    if isinstance(fid, str) and fid.strip():
        out["field_id"] = fid.strip()
    for k in ("observed_property", "value", "note", "observed_at"):
        if k in raw:
            out[k] = raw[k]
    return out


async def _resolve_source(token_hash: str) -> dict[str, Any] | None:
    conn = await _connect()  # بلا سياق مستأجِر — resolve_ingest_source SECURITY DEFINER يتجاوز RLS
    try:
        row = await conn.fetchrow("SELECT * FROM resolve_ingest_source($1)", token_hash)
    finally:
        await conn.close()
    return dict(row) if row else None


def _ports(tenant_id: UUID) -> IngestPorts:
    async def _tenant_conn():
        conn = await _connect()
        await conn.execute("SELECT set_config('app.current_tenant', $1, false)", str(tenant_id))
        return conn

    async def fetch_existing(t: UUID, key: str) -> str | None:
        conn = await _tenant_conn()
        try:
            return await conn.fetchval(
                "SELECT content_hash FROM external_submissions "
                "WHERE tenant_id = $1 AND idempotency_key = $2",
                t,
                key,
            )
        finally:
            await conn.close()

    async def fetch_existing_trust(t: UUID, key: str) -> tuple[str, tuple[str, ...]] | None:
        """D05 — حالةُ السجلّ المحفوظ، كي يعيد الإيصالُ حقيقتَه لا تطابقَ بصمته."""
        conn = await _tenant_conn()
        try:
            row = await conn.fetchrow(
                "SELECT trust_status, quarantine_reasons FROM external_submissions "
                "WHERE tenant_id = $1 AND idempotency_key = $2",
                t,
                key,
            )
        finally:
            await conn.close()
        if row is None:
            return None
        return str(row["trust_status"]), tuple(row["quarantine_reasons"] or ())

    async def field_in_tenant(_t: UUID, field_id: str) -> bool:
        conn = await _tenant_conn()
        try:
            return bool(await conn.fetchval("SELECT 1 FROM fields WHERE field_id = $1", field_id))
        finally:
            await conn.close()

    async def bounds_ok(_payload: dict[str, Any]) -> bool:
        return True  # v1: حدود المجال الأدنى (تُشدَّد في تعيين مُصدَّر لاحق)

    async def store(row: dict[str, Any]) -> bool:
        conn = await _tenant_conn()
        try:
            inserted = await conn.fetchval(
                "INSERT INTO external_submissions "
                "(tenant_id, submission_id, provider, server, form_id, instance_id, content_hash, "
                " idempotency_key, submitted_at, received_at, raw_ref, raw_payload, mapping_version, "
                " normalized_payload, trust_status, quarantine_reasons) "
                "VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12::jsonb,$13,$14::jsonb,$15,$16) "
                "ON CONFLICT (tenant_id, idempotency_key) DO NOTHING "
                # D06 — `RETURNING` يفصل «أُدرِج» عن «ابتلعه تعارض»: بلا هذا
                # يعود المتزامنان بقبولٍ وأحدُهما لم يُحفَظ صفُّه.
                "RETURNING submission_id",
                row["tenant_id"],
                row["submission_id"],
                row["provider"],
                row["server"],
                row["form_id"],
                row["instance_id"],
                row["content_hash"],
                row["idempotency_key"],
                row["submitted_at"],
                row["received_at"],
                row["raw_ref"],
                json.dumps(row["raw_payload"], ensure_ascii=False),
                row["mapping_version"],
                json.dumps(row["normalized_payload"], ensure_ascii=False),
                row["trust_status"],
                row["quarantine_reasons"],
            )
            return inserted is not None
        finally:
            await conn.close()

    return IngestPorts(
        fetch_existing_content_hash=fetch_existing,
        field_resolves_in_tenant=field_in_tenant,
        values_within_bounds=bounds_ok,
        store_row=store,
        fetch_existing_trust=fetch_existing_trust,
    )


@app.get("/healthz")
async def healthz():
    return {"status": "alive", "service": "scout-ingest-service", "version": VERSION}


@app.get("/readyz")
async def readyz():
    # Slice 3: جاهزيّة حقيقيّة — فحص DB فعليّ (SELECT 1) مع 503 fail-closed بدل
    # الجاهزيّة الإيجابيّة الكاذبة (DATABASE_URL مضبوط ≠ DB قابلة للوصول).
    if not DATABASE_URL:
        raise HTTPException(status_code=503, detail="DATABASE_URL not configured")
    try:
        conn = await _connect()
        try:
            await conn.fetchval("SELECT 1")
        finally:
            await conn.close()
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(status_code=503, detail="database not ready") from None
    return {
        "status": "ready",
        "service": "scout-ingest-service",
        "ingest_enabled": _enabled(),
        # W3-12: visible, not gating. Each missing token makes its channel answer 503.
        # Booleans only, never a value; the same non-empty test the endpoints apply.
        "service_tokens": {
            name: bool(os.getenv(name))
            for name in ("SCOUT_MEDIA_SERVICE_TOKEN", "SCOUT_INGEST_READ_TOKEN")
        },
    }


def _require_read_token(token: str | None) -> None:
    """قناة قراءة B1.3: توكن خدمة مخصّص fail-closed. غير مضبوط ⇒ 503 · غير مطابق/غائب ⇒ 401.

    المقارنةُ ثابتةُ الزمن عبر ``service_token_ok`` — وهي تبتلع الغائبَ والفارغَ
    (``str(provided or "")``) فلا يحتاج الشرطُ فحصَ ``not token`` قبلها.
    """
    if not READ_TOKEN:
        raise HTTPException(
            status_code=503, detail="read channel not configured (SCOUT_INGEST_READ_TOKEN)"
        )
    if not service_token_ok(token, READ_TOKEN):
        raise HTTPException(status_code=401, detail="X-Scout-Ingest-Read-Token required")


@app.get("/internal/scouting/external-observations")
async def read_external_observations(
    field_id: str | None = None,
    x_scout_ingest_read_token: str | None = Header(None, alias="X-Scout-Ingest-Read-Token"),
    x_tenant_id: str | None = Header(None, alias="X-Tenant-Id"),
):
    """نموذج القراءة المملوك لـscout-ingest — توكن خدمة + المستأجِر من الترويسة، RLS يقصّ.

    عقد مُعلَن (شرط المالك): المستهلك الداخليّ يقرأ عبر هذا المسار لا عبر SQL مباشر على الجدول.
    """
    _require_read_token(x_scout_ingest_read_token)
    if not x_tenant_id:
        raise HTTPException(status_code=400, detail="X-Tenant-Id required")
    try:
        tenant = str(UUID(x_tenant_id))
    except (ValueError, AttributeError):
        raise HTTPException(status_code=400, detail="X-Tenant-Id must be a UUID") from None
    conn = await _connect()
    try:
        await conn.execute("SELECT set_config('app.current_tenant', $1, false)", tenant)
        if field_id:
            rows = await conn.fetch(
                "SELECT observation_id, field_id, observed_property, value, severity, lat, lng, "
                "observed_at, projected_at FROM external_field_observations "
                "WHERE field_id = $1 ORDER BY projected_at DESC LIMIT 500",
                field_id,
            )
        else:
            rows = await conn.fetch(
                "SELECT observation_id, field_id, observed_property, value, severity, lat, lng, "
                "observed_at, projected_at FROM external_field_observations "
                "ORDER BY projected_at DESC LIMIT 500"
            )
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001 — DB error ⇒ 503, never 500
        raise HTTPException(status_code=503, detail="observations store unavailable") from exc
    finally:
        await conn.close()
    return {"observations": [dict(r) for r in rows], "count": len(rows)}


def _instance_for_raw_ref(raw: dict[str, Any], provider_kind: str) -> str:
    """هويّة النسخة لِـURN النَّسَب فقط (المظروف يعيد اشتقاقها داخليّاً بمحوّله)."""
    if provider_kind == "kobo":
        meta = raw.get("meta") if isinstance(raw.get("meta"), dict) else {}
        return str(
            raw.get("meta/instanceID")
            or meta.get("instanceID")
            or raw.get("_uuid")
            or raw.get("_id")
            or "unknown"
        )
    meta = raw.get("meta") if isinstance(raw.get("meta"), dict) else {}
    return str(meta.get("instanceID") or raw.get("__id") or "unknown")


async def _handle_submission(raw: Any, token: str | None, provider_kind: str) -> JSONResponse:
    """المسار المشترك (ODK/Kobo): توكن لكلّ مصدر → resolve → مظروف بمحوّل المزوّد → تخزين بحالته."""
    if not _enabled():
        raise HTTPException(status_code=404, detail="SCOUT-INGEST disabled (SCOUT_INGEST_ENABLED)")
    if not token:
        raise HTTPException(status_code=401, detail="X-Scout-Ingest-Token required")
    if not isinstance(raw, dict):
        raise HTTPException(status_code=400, detail="submission payload must be an object")

    token_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
    try:
        source = await _resolve_source(token_hash)
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001 — DB error ⇒ 503, never 500
        raise HTTPException(status_code=503, detail="ingest source registry unavailable") from exc
    if source is None:
        raise HTTPException(status_code=403, detail="unknown or disabled ingest source")

    tenant_id: UUID = source["tenant_id"]
    instance = _instance_for_raw_ref(raw, provider_kind)
    raw_ref = f"urn:sahool:ingest:{tenant_id}:{instance}"
    common = dict(
        raw=raw,
        tenant_id=tenant_id,
        provider=source["provider"],
        server=source["server"],
        form_id=source["form_id"],
        mapping_version=source["mapping_version"],
        received_at=datetime.now(UTC),
        raw_ref=raw_ref,
    )
    if provider_kind == "kobo":
        envelope = build_envelope_from_kobo(normalized_payload=_normalize_kobo(raw), **common)
    else:
        envelope = build_envelope_from_odk(normalized_payload=_normalize_odk(raw), **common)
    try:
        result = await process_submission(envelope, raw, _ports(tenant_id))
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=503, detail="ingest store unavailable") from exc

    code = 202 if result.outcome == "quarantined" else 200
    return JSONResponse(
        status_code=code,
        content={
            "outcome": result.outcome,
            "submission_id": result.submission_id,
            "trust_status": result.trust_status,
            "quarantine_reasons": list(result.quarantine_reasons),
        },
    )


async def _parse_body(request: Request) -> Any:
    try:
        return await request.json()
    except Exception:  # noqa: BLE001
        raise HTTPException(status_code=400, detail="invalid JSON body") from None


@app.post("/internal/ingest/submissions/odk")
async def ingest_odk_submission(
    request: Request,
    x_scout_ingest_token: str | None = Header(None, alias="X-Scout-Ingest-Token"),
):
    """يستقبل إدخال ODK، يحلّ المصدر لكلّ توكن، يخزّن بحالته (accepted/quarantined). خلف الراية."""
    return await _handle_submission(await _parse_body(request), x_scout_ingest_token, "odk")


@app.post("/internal/ingest/submissions/kobo")
async def ingest_kobo_submission(
    request: Request,
    x_scout_ingest_token: str | None = Header(None, alias="X-Scout-Ingest-Token"),
):
    """يستقبل إدخال KoboToolbox (مزوّد ثانٍ، B1.4) — نفس المسار المُصادَق، محوّل Kobo. خلف الراية."""
    return await _handle_submission(await _parse_body(request), x_scout_ingest_token, "kobo")


# GAP-FIELD-FORMS-01: النماذج الميدانيّة الديناميكية فوق B1 (خلف FIELD_FORMS_ENABLED).
from field_forms_api import router as field_forms_router  # noqa: E402

app.include_router(field_forms_router)
