"""api/routers/documents.py — إدارة المستندات (Document Metadata)
==================================================================
شريحة من تفكيك ``api/main.py`` إلى وحدات ``APIRouter`` (نمط P0).

سلوك محفوظ بالكامل: مسارات/أذونات/مخرجات/مخطّط OpenAPI مطابقة تماماً لما كان
في ``main.py`` — نُقلت الدوالّ الثلاث حرفيّاً مع تغيير ``@app`` إلى ``@router``.

⚠️ سجلّ بيانات وصفيّة فقط: لا يخزّن الملفّ الثنائيّ (blob).

الاعتماديّات المشتركة (التبعيات/النماذج/المساعِدات) تبقى مُعرَّفة في ``api.main``
وتُستورَد من هنا تفادياً لكسر ``_rebuild_pydantic_models`` واستيرادات الاختبارات.
لتفادي الاستيراد الدائريّ: ``api.main`` يستورد هذا الموجِّه في نهايته فقط (بعد
تعريف كلّ التبعيات/النماذج)، فيُحلّ الاستيراد.
"""

from __future__ import annotations

from importlib import import_module

from core.authorization import Permission
from core.canonical_schemas import UserSchema
from fastapi import APIRouter, Depends, HTTPException

from api.command_store import CommandStore
from api.document_models import DocumentRequest
from api.farm_scope import on_visible_field, refuse_ungranted_field
from api.idempotency import _idem_key, _idempotent, model_digest
from api.platform_runtime import get_pool, require_permission, tenant_connection

document_commands = import_module("services.rag-retrieval.document_commands")

router = APIRouter()

# Farm scope (ADR-0053): a document that names no field is the owner's.
_ON_VISIBLE_DOCUMENT = on_visible_field("documents.field_id")


@router.post("/api/v1/documents", status_code=201)
async def register_document(
    req: DocumentRequest,
    idem: str | None = Depends(_idem_key),
    user: UserSchema = Depends(require_permission(Permission.DOCUMENT_MANAGE)),
):
    """يسجّل بيانات مستند وصفيّة (لا blob — storage_ref يشير لتخزين الكائنات).

    idempotent عند توفّر Idempotency-Key (UUID): يُسجَّل الأمر مرّة واحدة في
    command_store (نوع `document.register`)؛ إعادة الموبايل (offline) تُعيد النتيجة
    المخزّنة بلا إعادة إدراج — موحِّداً مسار الكتابة مع create_activity/update_field.
    بلا مفتاح ⇒ سلوك سابق حرفيّاً (توافق خلفيّ كامل).
    """
    import uuid as _uuid

    doc_id = "doc_" + _uuid.uuid4().hex[:12]
    async with tenant_connection(user) as conn:
        await refuse_ungranted_field(conn, user, req.field_id)

        async def _work():
            await document_commands.register(
                conn,
                tenant=str(user.tenant_id),
                doc_id=doc_id,
                category=req.category,
                field_id=req.field_id,
                title=req.title,
                storage_ref=req.storage_ref,
                content_type=req.content_type,
                size_bytes=req.size_bytes,
                uploaded_by=user.user_id,
            )
            return {"doc_id": doc_id, "title": req.title, "message_ar": "سُجّل المستند"}

        # idempotent عند توفّر مفتاح (إعادة الموبايل لا تُكرّر)؛ وإلّا تنفيذ عاديّ.
        if idem:
            result = await _idempotent(
                CommandStore(get_pool(), conn=conn),
                idem,
                _work,
                command_type="document.register",
                actor_id=str(user.user_id),
                tenant_id=str(user.tenant_id),
                payload={"doc_id": doc_id, "title": req.title},
                request_digest=model_digest(req),
            )
        else:
            result = await _work()
    return result


@router.get("/api/v1/documents")
async def list_documents(
    category: str | None = None,
    field_id: str | None = None,
    user: UserSchema = Depends(require_permission(Permission.DOCUMENT_VIEW)),
):
    """سجلّ المستندات (مُرشَّح اختياريّاً بالفئة و/أو الحقل) — معزول بالمستأجر."""
    clauses = [_ON_VISIBLE_DOCUMENT]
    params: list = []
    if category:
        params.append(category)
        clauses.append(f"category = ${len(params)}")
    if field_id:
        params.append(field_id)
        clauses.append(f"field_id = ${len(params)}")
    where = " AND ".join(clauses)
    async with tenant_connection(user) as conn:
        rows = await conn.fetch(
            "SELECT doc_id, category, field_id, title, storage_ref, content_type, "
            "size_bytes, version, uploaded_by, created_at "
            f"FROM documents WHERE {where} ORDER BY created_at DESC",
            *params,
        )
    return [
        {
            "doc_id": r["doc_id"],
            "category": r["category"],
            "field_id": r["field_id"],
            "title": r["title"],
            "storage_ref": r["storage_ref"],
            "content_type": r["content_type"],
            "size_bytes": r["size_bytes"],
            "version": r["version"],
            "uploaded_by": r["uploaded_by"],
            "created_at": r["created_at"].isoformat() if r["created_at"] else None,
        }
        for r in rows
    ]


@router.get("/api/v1/documents/{doc_id}")
async def get_document(
    doc_id: str,
    user: UserSchema = Depends(require_permission(Permission.DOCUMENT_VIEW)),
):
    """بيانات مستند مفرد (404 إن غير موجود) — معزول بالمستأجر."""
    async with tenant_connection(user) as conn:
        r = await conn.fetchrow(
            "SELECT doc_id, category, field_id, title, storage_ref, content_type, "
            "size_bytes, version, uploaded_by, created_at "
            f"FROM documents WHERE doc_id = $1 AND {_ON_VISIBLE_DOCUMENT}",
            doc_id,
        )
    if r is None:
        raise HTTPException(status_code=404, detail="المستند غير موجود")
    return {
        "doc_id": r["doc_id"],
        "category": r["category"],
        "field_id": r["field_id"],
        "title": r["title"],
        "storage_ref": r["storage_ref"],
        "content_type": r["content_type"],
        "size_bytes": r["size_bytes"],
        "version": r["version"],
        "uploaded_by": r["uploaded_by"],
        "created_at": r["created_at"].isoformat() if r["created_at"] else None,
    }
