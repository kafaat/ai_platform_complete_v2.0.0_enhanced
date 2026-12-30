"""api/calibration_ingest.py — مسار التحقّق/الإدخال لقيم المعايرة الإقليميّة (#382).

عند توفّر قياسات ميدانيّة حقيقيّة لمنطقة يمنيّة، تمرّ هنا أوّلاً: نتحقّق من كلّ حقل
يقدّمه المستخدِم ضدّ حدود زراعيّة آمنة، نقبل ما هو ضمن المدى ونرفض ما خرج عنه بسبب
عربيّ صريح. لا نُلفّق أيّ قيمة ولا نَكتب إلى `_REGION_OVERRIDES` وقت التشغيل — نُرجِع
كتلة تجاوز نظيفة مُتحقَّقة (`override_block`) لينسخها فريق التشغيل بعد المراجعة.

`validate_region_calibration` نقيّ حتميّ (لا I/O). الأقسام التالية له تقرأ وتكتب عبر
اتّصال يمرّره المستدعي، وكانت وحدات مستقلّة قبل دمجها هنا (قرار المالك: لا وحدات جديدة):

  • مراجعة دليل الإجهاد: البصمة والحفظ والحلّ والاستهلاك (كانت `api/calibration_evidence_review.py`).
    قراءة الدفعة نفسها في `api/routers/calibration.py` وتُمرَّر هنا معاملاً، لأنّ استعلامها جدولَ
    نتائج القرار يبقى في ملفّ يقرؤه أصلاً (تجميد S5-EXEC-01 لمواقع الوصول).
  • تفعيل RAW الخبير — كسر RAW محفوظ لحقل وموسم ومرحلة واحدة
    (كانت `api/irrigation_calibration.py`).
  • تقييم معايرة توقّع الغلّة — مقابل عيّنة حجز لاحقة منفصلة المزارع
    (كانت `api/prediction_calibration_evaluation.py`). استعلام صفوفه `SCOPED_YIELD_ROWS_SQL` في
    `api/routers/learning.py`، الذي يقرأ جدول نتائج التوصيات أصلاً.
"""

from __future__ import annotations

import hashlib
import json
import math
from datetime import UTC, date, datetime
from statistics import mean
from typing import Literal
from uuid import UUID

from core.learning.prediction_calibration import (
    MIN_FARMS,
    MIN_PAIRS_FOR_SIGNAL,
    PredictionPair,
    analyze_systematic_bias,
    apply_calibration,
)
from core.outcome_reconciler import find_stored_value, recommendation_outcome_eligibility
from core.season_phenology import resolve_crop_id
from fastapi import HTTPException
from pydantic import BaseModel, Field, model_validator

from api.calibration import normalize_region
from api.field_context import _season_stage
from shared.agronomy.numeric_validation import (
    NumericInputError,
    finite_number,
    json_safe_numeric_evidence,
)
from shared.owner_calls import owner_db

# الحقل → (الحدّ الأدنى، الحدّ الأعلى، هل الأدنى مفتوح، هل الأعلى مفتوح).
# مفتوح = استبعاد الحدّ (strict)؛ مغلق = شموله.
_BOUNDS: dict[str, tuple[float, float, bool, bool]] = {
    "raw_fraction": (0.30, 0.70, False, False),
    "root_depth_m": (0.0, 3.0, True, False),  # (0, 3.0]
    "kc_dyn_min": (0.10, 0.50, False, False),
    "kc_dyn_max": (0.80, 1.50, False, False),
    "forecast_infiltration": (0.0, 1.0, False, False),
    "yield_uncertainty": (0.0, 1.0, False, False),
    "price_uncertainty": (0.0, 1.0, False, False),
}

_UPTAKE_KEYS = {"initial", "development", "mid", "late"}


def _check_bounds(field: str, value: float) -> str | None:
    """يُرجع سبب رفض عربيّاً إن خرجت القيمة عن المدى، وإلّا None."""
    try:
        value = finite_number(value, field)
    except NumericInputError:
        return "القيمة يجب أن تكون رقماً منتهياً"
    lo, hi, lo_open, hi_open = _BOUNDS[field]
    lo_bad = value <= lo if lo_open else value < lo
    hi_bad = value >= hi if hi_open else value > hi
    if lo_bad or hi_bad:
        lo_br = "(" if lo_open else "["
        hi_br = ")" if hi_open else "]"
        return f"القيمة خارج المدى المسموح {lo_br}{lo}، {hi}{hi_br}"
    return None


def _validate_uptake(value: object) -> tuple[dict[str, float] | None, str | None]:
    """يتحقّق من نِسَب الامتصاص ككتلة واحدة. يُرجع (مقبول، سبب الرفض)."""
    if not isinstance(value, dict):
        return None, "يجب أن تكون نِسَب الامتصاص قاموساً"
    if set(value.keys()) != _UPTAKE_KEYS:
        return None, "مفاتيح نِسَب الامتصاص يجب أن تكون بالضبط {initial, development, mid, late}"
    for k, v in value.items():
        if not isinstance(v, (int, float)) or isinstance(v, bool):
            return None, f"قيمة نِسبة الامتصاص لـ{k} يجب أن تكون رقماً"
        try:
            finite_number(v, f"uptake_fractions.{k}")
        except NumericInputError:
            return None, f"قيمة نِسبة الامتصاص لـ{k} يجب أن تكون رقماً منتهياً"
        if not 0.0 <= v <= 1.0:
            return None, f"نِسبة الامتصاص لـ{k} خارج المدى [0، 1]"
    total = sum(float(v) for v in value.values())
    if abs(total - 1.0) > 0.01:
        return None, f"مجموع نِسَب الامتصاص يجب أن يساوي 1.0 ± 0.01 (الحاليّ {total})"
    return {k: float(v) for k, v in value.items()}, None


def validate_region_calibration(region: str, values: dict, source_ar: str | None = None) -> dict:
    """يتحقّق من قيم معايرة منطقة مقترَحة ضدّ حدود زراعيّة آمنة — نقيّ حتميّ.

    يفحص فقط الحقول التي يقدّمها المستدعي (كلّها اختياريّة). صدق: لا يُلفّق قيمة ولا
    يكتب إلى الحالة العامّة — يُرجِع `override_block` نظيفة لينسخها التشغيل يدويّاً.
    """
    key, _known = normalize_region(region)
    accepted: dict = {}
    rejected: list[dict] = []

    for field, value in values.items():
        if field == "uptake_fractions":
            ok, reason = _validate_uptake(value)
            if ok is not None:
                accepted[field] = ok
            else:
                rejected.append({"field": field, "value": None, "reason_ar": reason})
            continue
        if field not in _BOUNDS:
            rejected.append({"field": field, "value": value, "reason_ar": "حقل غير قابل للمعايرة"})
            continue
        # math.isfinite would raise OverflowError on a huge int; finite_number rejects it.
        try:
            if not isinstance(value, (int, float)) or isinstance(value, bool):
                raise NumericInputError(field)
            finite_number(value, field)
        except NumericInputError:
            rejected.append(
                {"field": field, "value": None, "reason_ar": "القيمة يجب أن تكون رقماً منتهياً"}
            )
            continue
        reason = _check_bounds(field, value)
        if reason is None:
            accepted[field] = float(value)
        else:
            rejected.append({"field": field, "value": value, "reason_ar": reason})

    # اتّساق Kc: إن قُبِل الحدّان معاً، يجب أن يكون الأدنى < الأعلى.
    if "kc_dyn_min" in accepted and "kc_dyn_max" in accepted:
        if not accepted["kc_dyn_min"] < accepted["kc_dyn_max"]:
            bad_min = accepted.pop("kc_dyn_min")
            bad_max = accepted.pop("kc_dyn_max")
            reason = "يجب أن يكون kc_dyn_min أصغر من kc_dyn_max"
            rejected.append({"field": "kc_dyn_min", "value": bad_min, "reason_ar": reason})
            rejected.append({"field": "kc_dyn_max", "value": bad_max, "reason_ar": reason})

    has_accepted = bool(accepted)
    validated = has_accepted and bool(source_ar and source_ar.strip())
    ready_to_persist = has_accepted and not rejected

    warnings_ar = [
        "لا يكتب القيم تلقائيّاً — انسخ override_block إلى _REGION_OVERRIDES بعد المراجعة",
    ]
    if not validated:
        if not has_accepted:
            warnings_ar.append("غير مُتحقَّق: لا حقول مقبولة (لا قيم ضمن المدى)")
        elif not (source_ar and source_ar.strip()):
            warnings_ar.append("غير مُتحقَّق: مصدر القياس (source_ar) مطلوب للتحقّق")
    if rejected and has_accepted:
        warnings_ar.append("بعض الحقول رُفِضت — راجِع rejected قبل الاعتماد")

    return {
        "region": key,
        "accepted": accepted,
        "rejected": json_safe_numeric_evidence(rejected),
        "override_block": dict(accepted),
        "validated": validated,
        "source_ar": source_ar or None,
        "ready_to_persist": ready_to_persist,
        "calibrated": False,
        "warnings_ar": warnings_ar,
    }


# ── بصمة الدليل المشتركة (تستعملها مراجعة الإجهاد في api/routers/calibration.py وتفعيل RAW وتقييم الغلّة) ──


def evidence_digest(value) -> str:
    encoded = json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(encoded.encode()).hexdigest()


def _json_value(value):
    return json.loads(value) if isinstance(value, str) else value


# مراجعة دليل الإجهاد: read_cohort يقرأ الدفعة (api.routers.calibration.read_stress_cohort).
async def save_stress_review(conn, tenant, region, actor, req, baseline, read_cohort):
    refs = {key: ref.strip() for key, ref in req.observation_refs.items()}
    if (
        not req.independent_observations_confirmed
        or len(set(refs.values())) != len(refs)
        or req.valid_until.utcoffset() is None
        or req.valid_until <= datetime.now(UTC)
    ):
        raise HTTPException(422, detail="review_requires_independent_references_and_expiry")
    ev, delta, digest = await read_cohort(conn, tenant, region, refs)
    review = {
        "observation_refs": refs,
        "cohort_digest": digest,
        "baseline_digest": evidence_digest(baseline),
        "valid_until": req.valid_until.isoformat(),
    }
    review_id = await conn.fetchval(
        """INSERT INTO calibration_audit (tenant_id, region, action, new_values, actor)
           VALUES ($1::uuid,$2,'stress_cohort_reviewed',$3::jsonb,$4)
           RETURNING audit_id""",
        tenant,
        region,
        json.dumps(review),
        actor,
    )
    return {
        "review_id": str(review_id),
        "cohort_digest": digest,
        "mean_stress_delta": delta,
        "evidence": ev,
    }


async def resolve_stress_review(conn, tenant, region, review_id: UUID, baseline, read_cohort):
    await conn.execute(
        "SELECT pg_advisory_xact_lock(hashtextextended($1, 0))",
        f"calibration-stress-review:{tenant}:{region}",
    )
    row = await conn.fetchrow(
        """SELECT new_values, actor FROM calibration_audit
           WHERE tenant_id=$1::uuid AND region=$2 AND audit_id=$3
             AND action='stress_cohort_reviewed'""",
        tenant,
        region,
        review_id,
    )
    if row is None:
        raise HTTPException(404, detail="stress_cohort_review_not_found")
    review = _json_value(row["new_values"])
    if datetime.fromisoformat(review["valid_until"]) <= datetime.now(UTC):
        raise HTTPException(409, detail="stress_cohort_review_expired")
    if review["baseline_digest"] != evidence_digest(baseline):
        raise HTTPException(409, detail="stress_cohort_baseline_changed")
    consumed = await conn.fetchval(
        """SELECT EXISTS (SELECT 1 FROM calibration_audit
           WHERE tenant_id=$1::uuid AND region=$2 AND action='stress_cohort_consumed'
           AND (new_values->>'review_id'=$3 OR (new_values->'outcome_ids') ?| $4::text[]))""",
        tenant,
        region,
        str(review_id),
        sorted(review["observation_refs"]),
    )
    if consumed:
        raise HTTPException(409, detail="stress_cohort_review_consumed")
    ev, delta, digest = await read_cohort(conn, tenant, region, review["observation_refs"])
    if digest != review["cohort_digest"]:
        raise HTTPException(409, detail="stress_cohort_changed")
    return (
        ev,
        delta,
        {
            "reviewed": True,
            "review_id": str(review_id),
            "cohort_digest": digest,
            "reviewed_by": row["actor"],
            "valid_until": review["valid_until"],
            "outcome_ids": sorted(review["observation_refs"]),
        },
    )


async def consume_stress_review(conn, tenant, region, actor, gate, decision_id, accepted):
    await conn.execute(
        """INSERT INTO calibration_audit (tenant_id, region, action, new_values, actor)
           VALUES ($1::uuid,$2,'stress_cohort_consumed',$3::jsonb,$4)""",
        tenant,
        region,
        json.dumps(
            {**gate, "decision_id": decision_id, "override_digest": evidence_digest(accepted)}
        ),
        actor,
    )


# ── تفعيل RAW الخبير لحقل وموسم ومرحلة (كانت api/irrigation_calibration.py) ──


class IrrigationCalibrationRequest(BaseModel):
    # Older integrations have no preview. The workbench binds its confirmation
    # to both the scope displayed and the activation current at that time.
    expected_scope: dict[str, str | None] | None = None
    expected_version: str | None = None
    raw_fraction: float | None = Field(default=None, ge=0.30, le=0.70, allow_inf_nan=False)
    valid_until: datetime | None = None
    review_id: UUID | None = None
    evidence_ref: str | None = Field(default=None, min_length=1, max_length=512)
    evidence_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    action: Literal["activate", "revoke"]


class IrrigationCalibrationChange(IrrigationCalibrationRequest, extra="forbid"):
    """Strict nested change for guarded clients. Legacy requests retain their schema."""


class GuardedIrrigationCalibrationRequest(BaseModel, extra="forbid"):
    # Distinct outer actions ensure that even a legacy server cannot apply a preview.
    action: Literal["preview", "confirm"]
    change: IrrigationCalibrationChange
    expected_season_id: str = Field(min_length=1)
    expected_scope_digest: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")

    @model_validator(mode="after")
    def validate_action(self):
        if (self.action == "confirm") != (self.expected_scope_digest is not None):
            raise ValueError("calibration_scope_digest_required_only_on_confirmation")
        if self.change.action == "revoke" and (
            self.change.valid_until is not None or self.change.raw_fraction is not None
        ):
            raise ValueError("calibration_revoke_requires_evidence_only")
        return self


async def irrigation_calibration_scope(conn, tenant_id, field_id, season, crop, stage):
    if not season or not crop or not stage:
        return None
    row = await conn.fetchrow(
        """SELECT f.gov, s.crops, s.sowing_date, s.cultivar
           FROM fields f
           JOIN seasons s ON s.field_id=f.field_id AND s.tenant_id=f.tenant_id AND s.status='active'
           WHERE f.tenant_id=$1::uuid AND f.field_id=$2 AND s.season_id=$3""",
        tenant_id,
        field_id,
        str(season["season_id"]),
    )
    region, known = normalize_region(row["gov"] if row else None)
    if not known:
        return None
    crops = row["crops"]
    if isinstance(crops, str):
        crops = json.loads(crops)
    crop_id = resolve_crop_id(crop)
    sowing = row["sowing_date"]
    if (
        not crop_id
        or not isinstance(crops, list)
        or len(crops) != 1
        or resolve_crop_id(crops[0]) != crop_id
        or sowing is None
        or _season_stage(crop, (date.today() - sowing).days) != stage
    ):
        return None
    return {
        "field_id": field_id,
        "season_id": str(season["season_id"]),
        "crop": crop_id,
        "cultivar": row["cultivar"],
        "stage": stage,
        "region": region,
    }


_LATEST_SQL = """
SELECT audit_id, action, new_values, actor
FROM calibration_audit
WHERE tenant_id=$1::uuid AND region=$2
  AND action IN ('irrigation_raw_activated', 'irrigation_raw_revoked')
  AND new_values->>'field_id'=$3 AND new_values @> $4::jsonb
ORDER BY created_at DESC, audit_id DESC LIMIT 1
"""


def _override_revision(row) -> str:
    """One saved override state: its row id and the time it was last written.

    Every save sets ``updated_at`` and a revert deletes the row, so re-saving an identical
    fraction yields a new revision."""
    updated = row["updated_at"]
    stamp = updated.isoformat() if hasattr(updated, "isoformat") else str(updated)
    return f"{row['id']}@{stamp}"


async def resolve_irrigation_calibration(conn, tenant_id, scope, *, now):
    if scope is None:
        return None
    row = await conn.fetchrow(
        _LATEST_SQL, tenant_id, scope["region"], scope["field_id"], json.dumps(scope)
    )
    if not row or row["action"] != "irrigation_raw_activated":
        return None
    values = row["new_values"]
    if isinstance(values, str):
        values = json.loads(values)
    if datetime.fromisoformat(values["valid_until"]) <= now:
        return None
    # An activation stands only while the region's validated override is the very revision the
    # expert approved: a revert, a new value, or a revert followed by saving the same fraction
    # again must not revive it before valid_until (audit pr1766-02, Devin #1766).
    saved = await conn.fetchrow(
        """SELECT id, updated_at, override_values FROM calibration_override
           WHERE tenant_id=$1::uuid AND region=$2 AND validated""",
        tenant_id,
        scope["region"],
    )
    current = saved["override_values"] if saved else {}
    if isinstance(current, str):
        current = json.loads(current)
    if (
        saved is None
        or values.get("override_revision") != _override_revision(saved)
        or (current or {}).get("raw_fraction") != values.get("raw_fraction")
    ):
        return None
    return {**values, "version": str(row["audit_id"]), "approved_by": row["actor"]}


async def active_raw_activation(
    conn, *, tenant_id: str, field_id: str, season_id, crop_id=None, now=None
):
    """The expert's RAW fraction in force for this field, season and growth stage, or ``None``.

    The daily water ledger reads it for the day it computes, so the threshold changes from the
    next computed day on and no stored day is rewritten. ``crop_id`` is the crop the caller
    computes with: a fraction approved for another crop is not that crop's.
    """
    from api.field_context import _field_season_context, field_irrigation_type

    if not season_id or not await conn.fetchval(
        "SELECT 1 FROM calibration_audit WHERE tenant_id=$1::uuid"
        " AND action='irrigation_raw_activated' AND new_values->>'field_id'=$2 LIMIT 1",
        tenant_id,
        field_id,
    ):
        return None
    season = await conn.fetchrow(
        "SELECT season_id, irrigation_type FROM seasons WHERE field_id=$1 AND season_id=$2",
        field_id,
        str(season_id),
    )
    if season is None or await field_irrigation_type(conn, field_id, season) == "rainfed":
        return None
    _, _, crop, stage, _ = await _field_season_context(conn, field_id)
    scope = await irrigation_calibration_scope(conn, tenant_id, field_id, season, crop, stage)
    if scope is not None and crop_id is not None and scope["crop"] != crop_id:
        return None
    return await resolve_irrigation_calibration(
        conn, tenant_id, scope, now=now or datetime.now(UTC)
    )


async def _lock_irrigation_calibration(conn, tenant_id, field_id):
    await conn.execute(
        "SELECT pg_advisory_xact_lock(hashtextextended($1, 0))",
        f"irrigation-calibration:{tenant_id}:{field_id}",
    )


async def _require_irrigation_calibration_access(conn, user, farm):
    from core.authorization import Permission

    from api.farm_scope import allowed_on_server_farm, require_server_farm_scope

    await require_server_farm_scope(conn, user, refresh=True)
    if not user.farm_access_all and (
        not farm or not allowed_on_server_farm(user, Permission.CALIBRATION_RUN, farm)
    ):
        raise HTTPException(403, detail="farm_access_denied")


async def guarded_irrigation_calibration(conn, user, field_id, guard):
    """Re-read the target and grants under the same transaction used by the writer."""
    from api.field_context import _field_season_context, field_irrigation_type
    from api.idempotency import short_lock_waits

    tenant_id = str(user.tenant_id)
    async with short_lock_waits(conn):
        await _lock_irrigation_calibration(conn, tenant_id, field_id)
        field = await owner_db(conn).fetchrow(
            "SELECT farm_id FROM fields WHERE tenant_id=$1::uuid AND field_id=$2 FOR SHARE",
            tenant_id,
            field_id,
        )
        if not field:
            raise HTTPException(404, detail="field_not_found")
        farm = field["farm_id"]
        await _require_irrigation_calibration_access(conn, user, farm)
        seasons = await conn.fetch(
            """SELECT season_id, irrigation_type FROM seasons
               WHERE tenant_id=$1::uuid AND field_id=$2 AND status='active' FOR SHARE""",
            tenant_id,
            field_id,
        )
        if len(seasons) != 1 or str(seasons[0]["season_id"]) != guard.expected_season_id:
            raise HTTPException(409, detail="irrigation_calibration_scope_changed")
        season = seasons[0]
        _, _, crop, stage, sowing = await _field_season_context(conn, field_id)
        scope = await irrigation_calibration_scope(conn, tenant_id, field_id, season, crop, stage)
        if not scope:
            raise HTTPException(409, detail="irrigation_calibration_scope_unavailable")
        context = {
            "farm_id": farm,
            "sowing_date": sowing.isoformat(),
            "irrigation_type": await field_irrigation_type(conn, field_id, season),
            "effect": (
                await irrigation_calibration_effect(conn, field_id, season, crop)
                if guard.change.action == "activate"
                else {"takes_effect": False, "reason": "revoked"}
            ),
        }
        result = await record_irrigation_calibration(
            conn,
            tenant_id,
            str(user.user_id),
            scope,
            guard.change,
            guard=guard,
            context=context,
            user=user,
        )
        # Under READ COMMITTED this final statement sees withdrawals committed while
        # the write waited. A rejection rolls back the audit insert. The role has
        # SELECT only on grants, so this is a final read, not a lock through commit.
        await _require_irrigation_calibration_access(conn, user, farm)
        return result


async def record_irrigation_calibration(
    conn, tenant_id, actor, scope, req, *, now=None, guard=None, context=None, user=None
):
    if scope is None:
        raise HTTPException(409, detail="irrigation_calibration_scope_unavailable")
    now = now or datetime.now(UTC)
    reference = (req.evidence_ref or "").strip()
    if req.review_id is None:
        if not reference or not req.evidence_sha256:
            raise HTTPException(422, detail="calibration_evidence_reference_required")
    elif (
        req.action != "activate" or reference or req.evidence_sha256 or req.raw_fraction is not None
    ):
        raise HTTPException(422, detail="calibration_review_activation_requires_review_only")
    values = {**scope, "evidence_ref": reference, "evidence_sha256": req.evidence_sha256}
    if guard is None:  # Guarded requests already hold this lock, before reading the field.
        await _lock_irrigation_calibration(conn, tenant_id, scope["field_id"])
    if req.action == "activate" and (
        req.valid_until is None or req.valid_until.utcoffset() is None or req.valid_until <= now
    ):
        raise HTTPException(422, detail="calibration_validity_required")
    if req.expected_scope is not None:
        if req.expected_scope != scope:
            raise HTTPException(409, detail="calibration_scope_changed")
        active = await resolve_irrigation_calibration(conn, tenant_id, scope, now=now)
        if req.expected_version != (active or {}).get("version"):
            raise HTTPException(409, detail="calibration_activation_changed")
        if req.action == "revoke" and active is None:
            raise HTTPException(409, detail="calibration_activation_changed")
    if req.action == "activate" or guard is not None:
        saved = await conn.fetchrow(
            """SELECT id, updated_at, override_values, source_ar FROM calibration_override
               WHERE tenant_id=$1::uuid AND region=$2 AND validated FOR SHARE""",
            tenant_id,
            scope["region"],
        )
    if req.action == "activate":
        draft = saved["override_values"] if saved else {}
        if isinstance(draft, str):
            draft = json.loads(draft)
        fraction = req.raw_fraction
        if req.review_id is not None:
            receipt = await conn.fetchval(
                """SELECT new_values FROM calibration_audit
                   WHERE tenant_id=$1::uuid AND region=$2 AND action='stress_cohort_consumed'
                     AND new_values->>'review_id'=$3""",
                tenant_id,
                scope["region"],
                str(req.review_id),
            )
            if isinstance(receipt, str):
                receipt = json.loads(receipt)
            if not receipt or receipt.get("override_digest") != evidence_digest(draft):
                raise HTTPException(409, detail="calibration_review_draft_mismatch")
            review_until = datetime.fromisoformat(receipt["valid_until"])
            if req.valid_until > review_until:
                raise HTTPException(409, detail="calibration_activation_exceeds_review_validity")
            fraction = draft.get("raw_fraction")
            values.update(
                review_id=str(req.review_id),
                evidence_ref=str(req.review_id),
                evidence_sha256=receipt["cohort_digest"],
                adaptation_decision_id=receipt["decision_id"],
            )
        verdict = validate_region_calibration(
            scope["region"],
            {"raw_fraction": draft.get("raw_fraction")},
            source_ar=saved["source_ar"] if saved else None,
        )
        if not verdict["validated"] or verdict["accepted"].get("raw_fraction") != fraction:
            raise HTTPException(409, detail="calibration_saved_value_changed")
        values.update(
            raw_fraction=fraction,
            valid_until=req.valid_until.isoformat(),
            override_revision=_override_revision(saved),
        )
        action = "irrigation_raw_activated"
    else:
        action = "irrigation_raw_revoked"
    latest = await conn.fetchrow(
        _LATEST_SQL, tenant_id, scope["region"], scope["field_id"], json.dumps(scope)
    )
    unchanged = bool(
        latest and latest["action"] == action and _json_value(latest["new_values"]) == values
    )
    if guard is not None:
        current = await resolve_irrigation_calibration(conn, tenant_id, scope, now=now)
        if req.action == "revoke" and not current:
            raise HTTPException(409, detail="irrigation_calibration_not_active")
        target = {
            **scope,
            **context,
            "tenant_id": tenant_id,
            "actor_id": actor,
            "action": req.action,
            "current_fraction": current["raw_fraction"] if current else None,
            "current_until": current["valid_until"] if current else None,
            "raw_fraction": values.get("raw_fraction"),
            "valid_until": values.get("valid_until"),
            "unchanged": unchanged,
        }
        digest = evidence_digest(
            {
                "target": target,
                "values": values,
                "previous": str(latest["audit_id"]) if latest else None,
                "request": req.model_dump(mode="json"),
            }
        )
        if guard.action == "preview":
            return {**target, "scope_digest": digest, "mode": "preview"}
        if digest != guard.expected_scope_digest:
            raise HTTPException(409, detail="irrigation_calibration_scope_changed")
        result = {**target, "scope_digest": digest, "mode": "confirmed"}
    else:
        result = {"action": req.action, **values}
    if unchanged:
        return {"version": str(latest["audit_id"]), **result}
    if guard is not None:
        # The application may only read grants. Refresh again after any override lock wait.
        await _require_irrigation_calibration_access(conn, user, context["farm_id"])
    version = await conn.fetchval(
        """INSERT INTO calibration_audit
           (tenant_id, region, action, new_values, source_ar, actor, created_at)
           VALUES ($1::uuid,$2,$3,$4::jsonb,$5,$6,clock_timestamp()) RETURNING audit_id""",
        tenant_id,
        scope["region"],
        action,
        json.dumps(values),
        values["evidence_ref"],
        actor,
    )
    return {"version": str(version), **result}


async def irrigation_calibration_effect(conn, field_id: str, season, crop) -> dict:
    """Whether, and from when, a RAW activation steers the field's irrigation.

    - A depletion without a TAW/RAW of its own (a person's entry): the recommendation and the
      canonical water state read the activation now.
    - A threshold in the newest row: only the daily worker writes one, and it reads the
      activation when it next computes the field (``next_ledger_run``). It needs the
      field's location and elevation and computes with the field's own crop, so without them, or
      with another crop than the season's, it will not apply the fraction and the answer says so.
    - No row, or a row without a depletion: nothing to steer yet. ``takes_effect`` is ``None``:
      the fraction applies once the worker computes a balance, and this process cannot see
      whether the worker is switched on.

    (gap IRRIGATION-RAW-ACTIVATION-IGNORED-WHEN-LEDGER-HAS-THRESHOLD-01)
    """
    from api.field_context import field_irrigation_type
    from api.irrigation_state_guard import fetch_latest_ledger_row, ledger_trigger_basis
    from api.water_ledger_inputs import field_elevation_m

    if await field_irrigation_type(conn, field_id, season) == "rainfed":
        return {"takes_effect": False, "reason": "rainfed_field"}
    row = await fetch_latest_ledger_row(conn, field_id)
    ledger = dict(row) if row is not None else {}
    threshold = ledger_trigger_basis(ledger, None) is not None
    if ledger.get("depletion_mm") is not None and not threshold:
        return {"takes_effect": True, "reason": None}
    # From here on only the worker can apply it.
    field = await conn.fetchrow(
        "SELECT crop, elevation_m, lat, lon FROM fields WHERE field_id=$1", field_id
    )
    if field is None or field["lat"] is None or field["lon"] is None:
        return {"takes_effect": False, "reason": "field_location_missing"}
    if field_elevation_m(field["elevation_m"]) is None:
        return {"takes_effect": False, "reason": "field_elevation_missing"}
    if resolve_crop_id(field["crop"]) != resolve_crop_id(crop):
        return {"takes_effect": False, "reason": "field_crop_differs"}
    if row is None:
        return {"takes_effect": None, "reason": "no_water_ledger"}
    if ledger.get("depletion_mm") is None:
        return {"takes_effect": None, "reason": "ledger_depletion_unavailable"}
    return {"takes_effect": True, "reason": "next_ledger_run"}


# ── تقييم معايرة توقّع الغلّة على حجز منفصل المزارع (كانت api/prediction_calibration_evaluation.py) ──


def evaluate_prediction_candidate(rows, *, scope: dict, cutoff: datetime) -> dict:
    fit = []
    prospective = []
    used_units = set()
    for record in rows:
        row = dict(record)
        verdict = recommendation_outcome_eligibility(row, require_acceptance=False)
        issued, recorded = row["issued_at"], row["outcome_recorded_at"]
        if not verdict["eligible"] or not issued or not recorded or recorded <= issued:
            continue
        if not all(row.get(key) for key in ("farm_id", "field_id", "season_id")):
            continue
        unit = (row["field_id"], row["season_id"])
        if unit in used_units:
            continue
        predicted, actual = float(row["predicted_yield_t_ha"]), float(row["actual_yield_t_ha"])
        stored = find_stored_value(row["recommendation"], "predicted_yield_t_ha")
        # Compare against the sealed prediction at the outcome column's numeric(8,3) precision.
        if (
            type(stored) not in (int, float)
            or not math.isfinite(stored)
            or abs(predicted - stored) > 0.0005000001
            or predicted < 0
            or actual <= 0
        ):
            continue
        if recorded < cutoff:
            partition = fit
        elif issued >= cutoff:
            partition = prospective
        else:
            continue
        used_units.add(unit)
        pair = PredictionPair(predicted, actual, scope["crop_id"], row["farm_id"])
        partition.append((str(row["outcome_id"]), pair, issued.isoformat(), recorded.isoformat()))

    fit_farms = {pair.farm_id for _, pair, _, _ in fit}
    holdout = [entry for entry in prospective if entry[1].farm_id not in fit_farms]
    holdout_farms = {pair.farm_id for _, pair, _, _ in holdout}
    result = {
        "scope": scope,
        "cutoff": cutoff.isoformat(),
        "fit_pairs": len(fit),
        "fit_farms": len(fit_farms),
        "holdout_pairs": len(holdout),
        "holdout_farms": len(holdout_farms),
        "holdout_excluded_fit_farm": len(prospective) - len(holdout),
        "applied": False,
        "eligible_for_review": False,
        "status": "insufficient_independent_evidence",
    }
    if (
        len(fit) < MIN_PAIRS_FOR_SIGNAL
        or len(fit_farms) < MIN_FARMS
        or len(holdout) < MIN_PAIRS_FOR_SIGNAL
        or len(holdout_farms) < MIN_FARMS
    ):
        return result

    fitted = analyze_systematic_bias([pair for _, pair, _, _ in fit])
    if not fitted["can_calibrate"] or fitted["correction_factor"] == 1.0:
        return {**result, "status": "no_fit_signal"}

    before = mean(abs(pair.predicted - pair.actual) for _, pair, _, _ in holdout)
    after = mean(
        abs(apply_calibration(pair.predicted, fitted)["calibrated_prediction"] - pair.actual)
        for _, pair, _, _ in holdout
    )
    manifest = [
        [identity, pair.farm_id, pair.predicted, pair.actual, issued, recorded]
        for identity, pair, issued, recorded in (*fit, *holdout)
    ]
    improved = round(after, 6) < round(before, 6)
    return {
        **result,
        "eligible_for_review": improved,
        "status": "review_candidate" if improved else "holdout_not_improved",
        "candidate_correction_factor": fitted["correction_factor"],
        "holdout_mae_before_t_ha": round(before, 6),
        "holdout_mae_after_t_ha": round(after, 6),
        "evidence_sha256": evidence_digest(
            [scope, cutoff.isoformat(), fitted["correction_factor"], manifest]
        ),
    }
