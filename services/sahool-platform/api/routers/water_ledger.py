"""api/routers/water_ledger.py — دفتر المياه اليوميّ المُخزَّن القابل للتدقيق
==============================================================================
الفجوة #1 من إلهام IrriPro / FAO-56 (``sahool-brain/decisions/water-intelligence
-direction.md``): SAHOOL يملك نواة ريّ شبه كاملة لكنّ قرار الريّ يُحسَب ويُعرَض
ويُنسى — **لا دفتر يوميّ مُسجَّل/مُدقَّق**. هذا الموجِّه يُدِيم «دفتر مياه يوميّ»
لكلّ حقل: صفّ لكلّ (حقل، يوم) يحمل ET0/Kc/ETc/مطر/ريّ/رطوبة/عجز/مرحلة/قرار/ثقة،
فيجعل قرار الريّ قابلاً للتدقيق والتكرار.

صدق منهجيّ صارم (نمط ``decision_record``): هذا **تخزين/تدقيق** لقيم تُمرَّر من
المستدعي (أو محسوبة بمحرّكات FAO-56 القائمة ``core/engines/``) — **لا اختراع
أرقام**. الحقول الناقصة ⇒ ``NULL`` (لا تلفيق). لا نُعيد بناء نواة الريّ هنا.

النقاط (v98، جدول ``water_ledger`` معزول بالمستأجِر، RLS):
  • POST /api/v1/fields/{field_id}/water-ledger — upsert صفّ يوميّ (FIELD_EDIT)،
    idempotent عبر ``ON CONFLICT (field_id, ledger_date) DO UPDATE``، جزئيّ: لا يُكتَب
    عند التعارض إلّا ما أُرسِل (W0-13).
  • GET  /api/v1/fields/{field_id}/water-ledger?from=&to= — سلسلة مرتّبة بالتاريخ
    (FIELD_VIEW)، معزولة RLS.

نمط الاستيراد من ``api.main`` يطابق ``routers/prescriptions.py`` تماماً: التبعيّات
(``get_current_user``/``UserSchema``/RLS) تبقى في ``main`` ويستوردها هذا الموجِّه؛
و``api.main`` يستورد هذا الموجِّه في نهايته فقط (بعد تعريف كلّ التبعيّات) فيُحلّ
الاستيراد الدائريّ. SQL بارامتريّ بالكامل (لا حقن).
"""

from __future__ import annotations

import logging
from typing import Literal

from core.authorization import Permission, has_permission
from core.canonical_schemas import UserSchema
from fastapi import APIRouter, Depends, HTTPException, Path, Query
from pydantic import Field, model_validator

from api import platform_runtime
from api.api_models import KeepsUndeclaredKeys, refuse_unbound_advice
from api.canonical_well_capability import list_measurement_sources
from api.idempotency import _idem_key
from api.irrigation_source_binding import (
    RegisterWaterSource,
    ReplaceSourceMix,
    change_field_sources,
    field_source_view,
)
from api.platform_runtime import (
    _assert_field_in_tenant,
    _db_unavailable,
    require_permission,
    tenant_connection,
)
from api.water_efficiency import compute_water_efficiency
from api.water_ledger_auto import AUTO_CREATED_BY, keep_report_times
from api.water_ledger_compute import (
    LEDGER_SELECT_COLS,
    LEDGER_UPSERT_SQL,
    carry_entry,
    day_before_entry,
    is_irrigation_report,
    last_entry_day,
    ledger_write_columns,
    normalize_ledger_input,
    parse_ledger_date,
    row_to_ledger_entry,
    takes_new_day,
)
from api.water_ledger_inputs import BOOKED_WATER_OF_DAY_SQL

logger = logging.getLogger(__name__)

router = APIRouter()


# ─── النماذج ─────────────────────────────────────────────────────


class WaterLedgerUpsertRequest(KeepsUndeclaredKeys):
    """قيد دفتر مياه يوميّ واحد. ``ledger_date`` (YYYY-MM-DD) مفتاح idempotency.

    كلّ القيم الرقميّة اختياريّة: الناقص يبقى ``None`` ⇒ ``NULL`` (لا تلفيق).
    """

    @model_validator(mode="before")
    @classmethod
    def separate_source_commands(cls, data):
        if isinstance(data, dict) and "source_action" in data:
            raise ValueError("source commands cannot also write a daily balance")
        return data

    ledger_date: str = Field(..., min_length=1, description="يوم الدفتر (YYYY-MM-DD)")
    et0_mm: float | None = None
    kc: float | None = None
    etc_mm: float | None = None
    rain_mm: float | None = None
    irrigation_mm: float | None = None
    soil_moisture_pct: float | None = None
    depletion_mm: float | None = None
    deficit_mm: float | None = None
    stage: str | None = None
    decision: str | None = None
    confidence: float | None = None


async def _refuse_less_than_booked(conn, user, field_id: str, norm: dict, columns) -> None:
    """A day's reported water is its total, so it may not be less than what was measured on it.

    The daily «no irrigation today» would otherwise take a metered run out of the balance, and the
    next advice would irrigate for it again. Whoever knows better than the meter states the day's
    depletion, which carries no such doubt. Asked after the row is written and so locked: a run
    booked meanwhile is seen.
    """
    if "irrigation_mm" not in columns or norm["depletion_mm"] is not None:
        return
    booked = await conn.fetchval(
        BOOKED_WATER_OF_DAY_SQL, str(user.tenant_id), field_id, norm["ledger_date"]
    )
    if (norm["irrigation_mm"] or 0) + 5e-3 + 1e-9 < booked:  # as told: to the hundredth
        raise HTTPException(
            status_code=409,
            detail={
                "error": "irrigation_below_measured_water",
                "booked_mm": round(booked, 2),
                "message_ar": (
                    f"سُجِّل لهذا اليوم ريٌّ مقيس قدره {booked:.2f} مم، ولا يُستبدَل برقمٍ أقلّ. "
                    "إن رُوي الحقل زيادةً عليه فأدخِل مجموع اليوم كلّه، وإن كان القياس خطأً فأدخِل "
                    "استنزاف اليوم المقيس."
                ),
            },
        )


async def _refuse_figures_without_balance(conn, user, field_id: str, norm, columns) -> None:
    """A confidence or a deficit says something of a balance that a person stated, now or earlier
    that day.

    On the worker's row it would stand beside the worker's balance: a deficit there is read as
    the field's need. On a day without a row, a note opens the day for the worker, and the figure
    would be stored under the worker's name. The answer is the same whichever of the two came
    first. An empty figure is refused only where it would erase the worker's. The caller holds
    the field lock.
    """
    figures = [name for name in ("confidence", "deficit_mm") if name in columns]
    if not figures or norm["depletion_mm"] is not None:
        return
    given = any(norm[name] is not None for name in figures)
    day = await conn.fetchval(
        "SELECT CASE WHEN created_by = $4 AND ($5 OR 'confidence' = ANY($6::text[])"
        " AND confidence IS NOT NULL OR 'deficit_mm' = ANY($6::text[])"
        " AND deficit_mm IS NOT NULL) THEN 'worker'"
        " WHEN depletion_mm IS NOT NULL THEN 'stated' END FROM water_ledger"
        " WHERE tenant_id=$1::uuid AND field_id=$2 AND ledger_date=$3 FOR UPDATE",
        str(user.tenant_id),
        field_id,
        norm["ledger_date"],
        AUTO_CREATED_BY,
        given,
        figures,
    )
    stays = day == "stated" and "depletion_mm" not in columns  # this entry may be clearing it
    if day == "worker" or (given and not stays):
        raise HTTPException(
            status_code=409,
            detail={
                "error": "figure_without_balance",
                "fields": figures,
                "message_ar": (
                    "الثقة والعجز يصفان رصيداً يذكره صاحبهما. أدخِل معهما استنزاف اليوم المقيس، "
                    "أو أرسِل القيد بدونهما."
                ),
            },
        )


@router.post("/api/v1/fields/{field_id}/water-ledger")
async def upsert_water_ledger(
    req: RegisterWaterSource | ReplaceSourceMix | WaterLedgerUpsertRequest,
    field_id: str = Path(..., description="معرّف الحقل لتسجيل قيد دفتره اليوميّ"),
    user: UserSchema = Depends(require_permission(Permission.FIELD_EDIT)),
    idem: str | None = Depends(_idem_key),
):
    """يُدِيم (upsert) قيد دفتر مياه يوميّاً للحقل (معزول بالمستأجِر، RLS).

    يتحقّق أوّلاً أنّ الحقل يخصّ المستأجِر (404 وإلّا)، ثمّ يُدرِج/يُحدِّث القيد في
    ``water_ledger`` (v98). idempotent عبر ``ON CONFLICT (field_id, ledger_date)
    DO UPDATE`` (إعادة الإرسال تُحدِّث لا تُكرّر). **جزئيّ (W0-13):** عند التعارض لا
    يُكتَب إلّا ما أرسله المستدعي؛ العمود الغائب يبقى كما هو. وبلاغ ريٍّ وحده
    (``{ledger_date, irrigation_mm}``) على يومٍ يحسبه العامل يُغيِّر الماء المضاف فقط،
    ويعيد العامل حساب الميزان حوله. واستنزافٌ يكتبه إنسانٌ يُحمَل في المعاملة نفسها إلى أيّام
    العامل بعده (``ledger_recomputed_dates``)، أو يُسمّى أوّلُ يومٍ لم يبلغه. صدق: القاعدة غير مفعّلة (``DATABASE_URL``) ⇒ 503
    موثَّق (لا ادّعاء حفظ)؛ مدخل غير صالح أو بلا عمود واحد ⇒ 422؛ لا اختراع أرقام —
    الناقص في قيدٍ جديد يُحفَظ NULL.
    """
    if isinstance(req, (RegisterWaterSource, ReplaceSourceMix)):
        try:
            async with tenant_connection(user) as conn:
                return await change_field_sources(conn, user, field_id, req, idem)
        except HTTPException:
            raise
        except Exception as exc:
            raise _db_unavailable("تحديث مصادر ماء الحقل", exc) from exc
    # The day's balance is what the next proposal to irrigate is computed from (ADR-0055).
    await refuse_unbound_advice(req)
    try:
        norm = normalize_ledger_input(req.model_dump())
    except ValueError as e:
        raise HTTPException(status_code=422, detail=f"مدخل دفتر غير صالح: {e}") from e
    columns = ledger_write_columns(req.model_fields_set)
    if not columns:
        # An empty write used to insert a person-owned row of NULLs that also blocked the worker.
        raise HTTPException(status_code=422, detail="مدخل دفتر غير صالح: لا عمود للكتابة")
    report = is_irrigation_report(columns)
    if report and norm["irrigation_mm"] is None:
        raise HTTPException(status_code=422, detail="مدخل دفتر غير صالح: irrigation_mm فارغ")
    # A figure of a later day is a mistyped date. Clearing such a day stays possible.
    if norm["ledger_date"] > last_entry_day() and any(
        norm[column] is not None for column in columns
    ):
        raise HTTPException(
            status_code=422,
            detail="مدخل دفتر غير صالح: التاريخ بعد الغد. راجِع التاريخ.",
        )
    if platform_runtime._DB_POOL is None:
        raise HTTPException(
            status_code=503,
            detail="تعذّر حفظ قيد الدفتر (القاعدة غير مفعّلة DATABASE_URL أو الهجرات غير مطبّقة).",
        )
    try:
        async with tenant_connection(user) as conn:
            await _assert_field_in_tenant(conn, field_id)
            await keep_report_times(conn, field_id)
            before = await day_before_entry(conn, field_id=field_id, entry=norm, columns=columns)
            await _refuse_figures_without_balance(conn, user, field_id, norm, columns)
            await conn.execute(
                LEDGER_UPSERT_SQL,
                str(user.tenant_id),
                field_id,
                norm["ledger_date"],
                norm["et0_mm"],
                norm["kc"],
                norm["etc_mm"],
                norm["rain_mm"],
                norm["irrigation_mm"],
                norm["soil_moisture_pct"],
                norm["depletion_mm"],
                norm["deficit_mm"],
                norm["stage"],
                norm["decision"],
                norm["confidence"],
                user.user_id if takes_new_day(norm, columns) else AUTO_CREATED_BY,
                user.user_id if report else None,
                list(columns),
                AUTO_CREATED_BY,
                user.user_id,
            )
            await _refuse_less_than_booked(conn, user, field_id, norm, columns)
            chain = await carry_entry(
                conn, field_id=field_id, entry=norm, columns=columns, before=before
            )
    except HTTPException:
        raise  # 404 (حقل خارج المستأجِر) و409 (أقلّ من المقيس، أو ثقةٌ أو عجزٌ بلا رصيد) يصعدان كما هما
    except Exception as e:  # noqa: BLE001 — خطأ DB ⇒ 503 موثَّق (لا ادّعاء حفظ)
        raise _db_unavailable("حفظ قيد الدفتر", e) from e
    return {
        "field_id": field_id,
        "ledger_date": norm["ledger_date"].isoformat(),
        "persisted": True,
        **chain,
    }


@router.get("/api/v1/fields/{field_id}/water-ledger")
async def list_water_ledger(
    field_id: str = Path(..., description="معرّف الحقل لجلب دفتره اليوميّ"),
    date_from: str | None = Query(None, alias="from", description="من تاريخ (YYYY-MM-DD)"),
    date_to: str | None = Query(None, alias="to", description="إلى تاريخ (YYYY-MM-DD)"),
    user: UserSchema = Depends(require_permission(Permission.FIELD_VIEW)),
    view: Literal["ledger", "sources", "measurement_sources"] = "ledger",
):
    """دفتر مياه الحقل اليوميّ (مرتَّب بالتاريخ تصاعديّاً) — معزول بالمستأجِر (RLS).

    يتحقّق أوّلاً أنّ الحقل يخصّ المستأجِر (404 وإلّا)، ثمّ يُرجِع ``{field_id, entries,
    total}``. مدى التاريخ اختياريّ (``from``/``to``، YYYY-MM-DD). صدق: القاعدة غير
    مفعّلة (``DATABASE_URL``) ⇒ قائمة فارغة + سبب (لا قيود مخترَعة)؛ تعذّر القاعدة
    أثناء التنفيذ ⇒ 503 موثَّق؛ تاريخ غير صالح ⇒ 422.
    """
    # Current source bindings are not historical entries; do not mix the two views.
    if view == "measurement_sources":
        if not has_permission(user, Permission.IRRIGATION_MANAGE):
            raise HTTPException(403, "water_source_management_required")
        if date_from is not None or date_to is not None:
            raise HTTPException(422, "water_sources_current_only")
        try:
            async with tenant_connection(user, read_only=True) as conn:
                await _assert_field_in_tenant(conn, field_id)
                return await list_measurement_sources(conn, user, field_id)
        except HTTPException:
            raise
        except Exception as exc:  # noqa: BLE001
            raise _db_unavailable("قراءة مصادر مياه الحقل", exc) from exc
    if view == "sources":
        if date_from is not None or date_to is not None:
            raise HTTPException(422, "invalid_water_ledger_view")
        try:
            async with tenant_connection(user) as conn:
                return await field_source_view(conn, user, field_id)
        except HTTPException:
            raise
        except Exception as exc:
            raise _db_unavailable("قراءة مصادر ماء الحقل", exc) from exc
    try:
        d_from = parse_ledger_date(date_from) if date_from else None
        d_to = parse_ledger_date(date_to) if date_to else None
    except ValueError as e:
        raise HTTPException(status_code=422, detail=f"مدى تاريخ غير صالح: {e}") from e
    if platform_runtime._DB_POOL is None:
        return {
            "field_id": field_id,
            "entries": [],
            "total": 0,
            "note_ar": "القاعدة غير مفعّلة (DATABASE_URL) — لا دفتر مُخزَّن",
        }
    # بناء WHERE بارامتريّ تدريجيّاً (لا حقن): field_id إلزاميّ + مدى اختياريّ.
    clauses = ["field_id = $1"]
    args: list = [field_id]
    if d_from is not None:
        args.append(d_from)
        clauses.append(f"ledger_date >= ${len(args)}")
    if d_to is not None:
        args.append(d_to)
        clauses.append(f"ledger_date <= ${len(args)}")
    where_sql = " AND ".join(clauses)
    try:
        async with tenant_connection(user) as conn:
            await _assert_field_in_tenant(conn, field_id)
            rows = await conn.fetch(
                f"SELECT {LEDGER_SELECT_COLS} FROM water_ledger "
                f"WHERE {where_sql} ORDER BY ledger_date ASC",
                *args,
            )
    except HTTPException:
        raise  # 404 (حقل خارج المستأجِر) يصعد كما هو
    except Exception as e:  # noqa: BLE001 — خطأ DB ⇒ 503 موثَّق (لا اختراع قيود)
        raise _db_unavailable("جلب الدفتر", e) from e
    entries = [row_to_ledger_entry(r) for r in rows]
    return {"field_id": field_id, "entries": entries, "total": len(entries)}


@router.get("/api/v1/fields/{field_id}/water-efficiency")
async def field_water_efficiency(
    field_id: str = Path(..., description="معرّف الحقل لحساب كفاءة مياهه على فترة"),
    date_from: str | None = Query(None, alias="from", description="من تاريخ (YYYY-MM-DD)"),
    date_to: str | None = Query(None, alias="to", description="إلى تاريخ (YYYY-MM-DD)"),
    user: UserSchema = Depends(require_permission(Permission.FIELD_VIEW)),
):
    """كفاءة استخدام المياه للحقل على فترة (Outcome KPI) — تجميع من دفتر المياه (RLS).

    يُجمّع ETc (الطلب) مقابل الماء المُورَّد (ريّ + مطر فعّال) من قيود الدفتر فيُخرِج
    `water_use_efficiency`/`demand_met_pct`/`over_application_mm` — يخدم «خفض المياه».
    صدق: الـWUE القائم على الغلّة خارج النطاق (لا حلقة غلّة)؛ لا طلب/لا ريّ مُسجَّل ⇒
    `status=needs_data`/`needs_irrigation_data` (لا رقم مُضلِّل). القاعدة غير مفعّلة ⇒
    كتلة `needs_data` (نظير قائمة الدفتر الفارغة)؛ تعذّر القاعدة ⇒ 503؛ تاريخ فاسد ⇒ 422.
    """
    try:
        d_from = parse_ledger_date(date_from) if date_from else None
        d_to = parse_ledger_date(date_to) if date_to else None
    except ValueError as e:
        raise HTTPException(status_code=422, detail=f"مدى تاريخ غير صالح: {e}") from e
    if d_from is not None and d_to is not None and d_from > d_to:
        raise HTTPException(status_code=422, detail="مدى تاريخ غير صالح: from بعد to")
    if platform_runtime._DB_POOL is None:
        return {
            "field_id": field_id,
            "period": {"from": date_from, "to": date_to},
            "efficiency": compute_water_efficiency([]),  # كتلة needs_data صادقة
            "note_ar": "القاعدة غير مفعّلة (DATABASE_URL) — لا دفتر لحساب الكفاءة",
        }
    clauses = ["field_id = $1"]
    args: list = [field_id]
    if d_from is not None:
        args.append(d_from)
        clauses.append(f"ledger_date >= ${len(args)}")
    if d_to is not None:
        args.append(d_to)
        clauses.append(f"ledger_date <= ${len(args)}")
    where_sql = " AND ".join(clauses)
    try:
        async with tenant_connection(user) as conn:
            await _assert_field_in_tenant(conn, field_id)
            rows = await conn.fetch(
                f"SELECT {LEDGER_SELECT_COLS}, rain_source FROM water_ledger "
                f"WHERE {where_sql} ORDER BY ledger_date ASC",
                *args,
            )
    except HTTPException:
        raise  # 404 (حقل خارج المستأجِر) يصعد كما هو
    except Exception as e:  # noqa: BLE001 — خطأ DB ⇒ 503 موثَّق (لا اختراع كفاءة)
        raise _db_unavailable("حساب كفاءة المياه", e) from e
    # Consume the stored provenance directly; the public ledger projection omits rain_source.
    entries = [dict(r) for r in rows]
    return {
        "field_id": field_id,
        "period": {"from": date_from, "to": date_to},
        "efficiency": compute_water_efficiency(entries, date_from=d_from, date_to=d_to),
    }
