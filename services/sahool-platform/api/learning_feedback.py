"""api/learning_feedback.py — حلقة التغذية الراجعة للتعلّم (Learning Feedback Loop)

#385: تقرأ دليل المعايرة المتراكم (evidence_registry) لكلّ منطقة وتقترح **أين**
المعايرة ضعيفة و**أيّ** المعاملات تحتاج مراجعة بشريّة — **بلا أيّ تعديل آليّ**.
القرار يبقى للإنسان حتى Adaptive Calibration (#387).

لكلّ منطقة: إجراء مقترَح (جمع بيانات / مراجعة معايرة / تحقّق / مراقبة)، أولويّة،
وأهداف مراجعة (عائلات معاملات مُرشَّحة) مستنبَطة من **أضعف جوانب النجاح**.

نقيّ حتميّ (لا I/O). صدق: اقتراحات لا أوامر؛ `auto_adjust=False` صريح؛ العتبات
تقديريّة موسومة؛ ما يندر قياسه لا يُحاكَم (يُوجَّه لجمع البيانات لا للوم المعايرة).
"""

from __future__ import annotations

from core.outcome_reconciler import (
    OutcomeLabelConflict,
    check_season_crop,
    find_stored_value,
    reconcile_existing_outcome_identity,
    reconcile_recommendation_outcome_labels,
    resolve_outcome_identity,
    verified_replay_labels,
)
from fastapi import HTTPException

from api.api_models import OutcomeRecordRequest
from api.event_bus import EventSource
from api.farm_scope import on_visible_field
from shared.owner_calls import owner_db

# عتبة نسبة النجاح التي تحت‌ها تُقترَح مراجعة المعايرة. ⚠ تقديريّة.
_LOW_SUCCESS_THRESHOLD = 0.6

# أعلام النجاح ⇒ عائلات معاملات مُرشَّحة للمراجعة البشريّة (تلميح لا إصلاح).
_FLAG_REVIEW_TARGETS: dict[str, list[str]] = {
    "stress_avoided": ["raw_fraction", "root_depth_m"],
    "stress_better": ["raw_fraction", "root_depth_m"],
    "yield_met": ["kc_dyn_max", "uptake_fractions"],
    "water_within_budget": ["forecast_infiltration"],
    # irrigation_followed سلوك مزارع لا فيزياء ⇒ يراجَع واقعيّة السياسة لا المعايرة.
    "irrigation_followed": [],
}


def _review_targets(n: int, flag_counts: dict) -> list[str]:
    """أضعف جوانب النجاح ⇒ عائلات معاملات مُرشَّحة للمراجعة (الأندر تكراراً أوّلاً)."""
    weak = sorted(_FLAG_REVIEW_TARGETS, key=lambda f: flag_counts.get(f, 0))
    targets: list[str] = []
    for f in weak:
        if flag_counts.get(f, 0) <= n * _LOW_SUCCESS_THRESHOLD:
            targets.extend(_FLAG_REVIEW_TARGETS[f])
    return list(dict.fromkeys(targets))  # إزالة التكرار


def _region_feedback(ev: dict) -> dict:
    """تغذية راجعة لمنطقة واحدة من سجلّ دليلها — اقتراح لا أمر."""
    region = ev.get("region", "_generic")
    level = ev.get("evidence_level", "none")
    n = ev.get("sample_count", 0)
    rate = ev.get("success_rate")
    flag_counts = ev.get("success_flag_counts", {}) or {}

    low_rate = rate is not None and rate < _LOW_SUCCESS_THRESHOLD
    review_targets: list[str] = _review_targets(n, flag_counts) if low_rate else []
    if n == 0:
        action = "collect_data"
        priority = 3
        rec = f"لا دليل ميدانيّ لـ{region} — ابدأ جمع قياسات النتائج (ريّ/إجهاد/إنتاج)"
    elif level == "field_sample_complete":
        # U01: العيّنة اكتملت لكن لا اعتماد بعد — بوّابةُ المراجعة تسبق تصنيفَ النسبة
        # (Copilot على #1001: كانت النسبةُ المنخفضة تحجب هذا الفرع)؛ النسبةُ المنخفضة ترفع
        # الأولويّة وتحمل أهدافَ المعايرة معها، والإجراءُ يبقى مراجعةَ مختصّ.
        action = "expert_review"
        priority = 3 if low_rate else 2
        rec = f"عيّنة {region} بلغت العتبة ({n}) — تلزم مراجعة مختصّ قبل اعتماد الدليل"
        if low_rate:
            rec += f"؛ ونسبةُ النجاح منخفضة ({rate}) فراجِع المعاملات المُرشَّحة معها"
    elif low_rate:
        action = "review_calibration"
        priority = 3
        rec = f"نسبة نجاح القرار منخفضة في {region} ({rate}) — راجِع المعاملات يدويّاً"
    elif level == "field_preliminary":
        action = "verify"
        priority = 2
        need = ev.get("samples_to_verified", 0)
        rec = f"دليل أوّليّ لـ{region} — اجمع {need} عيّنة إضافيّة للتحقّق الميدانيّ"
    else:  # field_verified بنسبة نجاح جيّدة
        action = "monitor"
        priority = 1
        rec = f"معايرة {region} مدعومة ميدانيّاً وأداؤها جيّد — راقِب فقط"

    return {
        "region": region,
        "evidence_level": level,
        "sample_count": n,
        "success_rate": rate,
        "action": action,
        "priority": priority,
        "review_targets": review_targets,
        "recommendation_ar": rec,
    }


def learning_feedback(evidence_records: list[dict]) -> dict:
    """يحوّل دليل المناطق إلى أولويّات مراجعة بشريّة — نقيّ حتميّ، بلا تعديل آليّ.

    evidence_records: قائمة مخرجات aggregate_evidence لكلّ منطقة. يرتّب تنازليّاً
    بالأولويّة (الأعلى أوّلاً). صدق: اقتراحات فقط؛ auto_adjust=False صريح.
    """
    regions = [_region_feedback(ev) for ev in evidence_records]
    regions.sort(key=lambda r: (-r["priority"], r["region"]))

    rates = [r["success_rate"] for r in regions if r["success_rate"] is not None]
    summary = {
        "n_regions": len(regions),
        "n_none": sum(r["evidence_level"] == "none" for r in regions),
        "n_preliminary": sum(r["evidence_level"] == "field_preliminary" for r in regions),
        "n_sample_complete": sum(r["evidence_level"] == "field_sample_complete" for r in regions),
        "n_verified": sum(r["evidence_level"] == "field_verified" for r in regions),
        "mean_success_rate": round(sum(rates) / len(rates), 3) if rates else None,
        "regions_needing_data": [r["region"] for r in regions if r["action"] == "collect_data"],
        # U01: مراجعةُ المعايرة ومراجعةُ المختصّ كلتاهما «تحتاج مراجعة» (Copilot على #1001).
        "regions_needing_review": [
            r["region"] for r in regions if r["action"] in ("review_calibration", "expert_review")
        ],
    }

    return {
        "regions": regions,
        "summary": summary,
        "auto_adjust": False,  # صريح: لا تعديل آليّ — القرار للإنسان (#387 لاحقاً)
        "calibrated": False,
        "warnings_ar": [
            "عتبات الأولويّة/النجاح تقديريّة؛ هذه اقتراحات مراجعة بشريّة لا أوامر تعديل",
        ],
    }


def _stable_digest(payload: dict) -> str:
    import hashlib
    import json

    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str).encode()
    ).hexdigest()


def independent_outcome_units(outcomes: list[dict], *, field_id: str, season_id: str) -> set:
    """وحداتُ التكرار المستقلّة: (المزرعة، الموسم) المتمايزة — لا الصفوف (F5).

    صفٌّ بلا ``farm_id`` يُنسَب إلى حقله (``field:<id>`` — حقلُ الصفّ نفسه إن حمله، وإلّا الحقلُ
    المُغلَق) فلا يُختلَق استقلالٌ من فراغ، ولا يُحتسَب كلُّ صفٍّ فارغٍ وحدةً منفصلة. صفوفُ وحدةٍ
    واحدة المكرَّرة تُعَدّ مرّةً واحدة (مجموعة).
    """
    return {_outcome_unit(o, field_id=field_id, season_id=season_id) for o in outcomes}


def _outcome_unit(o: dict, *, field_id: str, season_id: str) -> tuple[str, str]:
    return (
        str(o.get("farm_id") or f"field:{o.get('field_id') or field_id}"),
        str(o.get("season_id") or season_id),
    )


# ── تجميع الدليل عبر وحداتٍ مستقلّة متماثلة ──────────────────────────────────────────
# حقلٌ-موسمٌ واحد وحدةٌ واحدة، فالحدُّ الأدنى (٣ افتراضاً) لا يُبلَغ من إغلاقٍ واحد أبداً. يُجمَّع
# الدليلُ من مواسم المستأجِر **الأخرى المكتملة** المتماثلة مع المُغلَق. مفتاحُ التماثل أضيقُ ما تحمله
# صفوف ``recommendation_outcomes`` (v49) بصدق: المستأجِر (RLS + مُسنَدٌ صريح) × المحصول القانونيّ
# (``resolve_crop_id`` على عمود ``crop``؛ اسمٌ مجهول أو ملتبس ⇒ لا تجميع) × المهمّة
# ``yield_forecast_calibration`` (كلُّ صفوف الجدول أزواجُ غلّة، وسياسةُ الأهليّة تُسقِط ما لا زوجَ له).
# لا عمودَ لإصدار النموذج/السياسة ولا للإقليم على الصفّ، والإقليمُ (``fields.zone_key``) جدولٌ لا يقرؤه
# هذا المسار — فلا يُدَّعى تماثلٌ أضيق ممّا يُقاس. «مكتمل» = صفٌّ اجتاز سياسة الأهليّة نفسها
# (ناضج + قيمة فعليّة منتهية).
LEARNING_POOL_TASK = "yield_forecast_calibration"


def _normalized_tenant(value) -> str:
    from uuid import UUID

    text = str(value or "").strip()
    try:
        return str(UUID(text))
    except (TypeError, ValueError):
        return text.lower()


def resolve_pooling_crop(outcomes: list[dict]) -> tuple[str | None, str | None]:
    """المحصولُ القانونيّ للوحدة المُغلَقة من صفوفها: ``(crop_id, None)`` أو ``(None, السبب)``.

    بلا محصول ⇒ ``POOLING_CROP_MISSING``؛ اسمٌ لا تحلّه البطاقات ⇒ ``POOLING_CROP_UNRESOLVED``؛
    أكثر من محصولٍ قانونيّ في الحقل-الموسم ⇒ ``POOLING_CROP_AMBIGUOUS``. لا تخمين.
    """
    from core.season_phenology import resolve_crop_id

    raws = {str(o.get("crop")).strip() for o in outcomes if str(o.get("crop") or "").strip()}
    if not raws:
        return None, "POOLING_CROP_MISSING"
    ids = {resolve_crop_id(raw) for raw in raws}
    if None in ids:
        return None, "POOLING_CROP_UNRESOLVED"
    if len(ids) != 1:
        return None, "POOLING_CROP_AMBIGUOUS"
    return ids.pop(), None


def comparable_pool_rows(
    candidates: list[dict],
    *,
    tenant_id: str,
    crop_id: str,
    field_id: str,
    season_id: str,
) -> tuple[list[dict], dict[str, int]]:
    """صفوفُ الحقول-المواسم الأخرى المتماثلة ``(rows, rejected_reasons)`` — دفاعٌ ثانٍ فوق SQL.

    يُرفَض: مستأجِرٌ آخر أو غائب (``tenant_mismatch``)، محصولٌ قانونيّ آخر (``crop_mismatch``)،
    صفوفُ الحقل-الموسم المُغلَق نفسه (تُقرأ في استعلامها فلا تُعَدّ مرّتين: ``closing_unit_row``)،
    صفٌّ بلا موسم (``missing_season`` — لا يُنسَب إلى الموسم المُغلَق) أو بلا مزرعة ولا حقل
    (``missing_unit_identity``).
    """
    from core.season_phenology import resolve_crop_id

    tenant = _normalized_tenant(tenant_id)
    kept: list[dict] = []
    rejected: dict[str, int] = {}

    def _reject(reason: str) -> None:
        rejected[reason] = rejected.get(reason, 0) + 1

    # حلُّ الاسم يقرأ بطاقة المحصول، والتقييم يمسك قفلَ تعلّم المستأجر: مرّةٌ لكلّ اسم لا لكلّ صفّ.
    crop_ids = {
        name: resolve_crop_id(name) for name in {str(r.get("crop") or "") for r in candidates}
    }
    for row in candidates:
        if not row.get("tenant_id") or _normalized_tenant(row.get("tenant_id")) != tenant:
            _reject("tenant_mismatch")
        elif crop_ids[str(row.get("crop") or "")] != crop_id:
            _reject("crop_mismatch")
        elif not row.get("season_id"):
            _reject("missing_season")
        elif not (row.get("farm_id") or row.get("field_id")):
            _reject("missing_unit_identity")
        elif str(row.get("field_id") or "") == str(field_id) and str(row["season_id"]) == str(
            season_id
        ):
            _reject("closing_unit_row")
        else:
            kept.append(row)
    return kept, rejected


def contributing_units(
    paired: list[dict], *, closing_units: set, field_id: str, season_id: str
) -> list[dict]:
    """قائمةُ الوحدات المساهِمة القابلة للتدقيق: الوحدة + عدد نتائجها المؤهّلة + هل هي المُغلَقة."""
    counts: dict[tuple[str, str], int] = {}
    for o in paired:
        unit = _outcome_unit(o, field_id=field_id, season_id=season_id)
        counts[unit] = counts.get(unit, 0) + 1
    return [
        {
            "farm_id": farm,
            "season_id": season,
            "outcome_count": n,
            "closing": (farm, season) in closing_units,
        }
        for (farm, season), n in sorted(counts.items())
    ]


def unit_weighted_error_metrics(paired: list[dict], *, field_id: str, season_id: str) -> dict:
    """Retrospective errors with one weight per farm-season, irrespective of row count.

    Average absolute errors *within* each unit, then average the unit MAEs. This is
    distinct from the absolute mean signed error, where opposing errors cancel.
    These are descriptive metrics on the supplied outcomes, not held-out validation.
    The grouping is exactly the one used by the independent-unit eligibility gate.
    """
    from math import fsum

    grouped: dict[tuple[str, str], list[float]] = {}
    for row in paired:
        unit = _outcome_unit(row, field_id=field_id, season_id=season_id)
        error = float(row["actual_yield_t_ha"]) - float(row["predicted_yield_t_ha"])
        grouped.setdefault(unit, []).append(error)
    units = []
    maes, biases = [], []
    for (farm, season), errors in sorted(grouped.items()):
        mae = fsum(abs(error) for error in errors) / len(errors)
        bias = fsum(errors) / len(errors)
        maes.append(mae)
        biases.append(bias)
        units.append(
            {
                "farm_id": farm,
                "season_id": season,
                "outcome_count": len(errors),
                "mae_t_ha": round(mae, 6),
                "bias_t_ha": round(bias, 6),
            }
        )
    return {
        "weighting": "equal_farm_season",
        "unit_count": len(units),
        "mae_t_ha": round(fsum(maes) / len(maes), 6) if maes else None,
        "bias_t_ha": round(fsum(biases) / len(biases), 6) if biases else None,
        "units": units,
    }


def outcome_source_digests(rows: list[dict]) -> list[str]:
    """بصمةُ كلّ صفٍّ مساهِم على أعمدة الدليل **وهويّة وحدته** (مزرعة/موسم/حقل/محصول).

    هويّةُ الوحدة داخل البصمة: مجمّعٌ مختلف (وحدةٌ أُضيفت/أُسقِطت/استُبدِلت) يُنتج بصماتٍ مختلفة فلا
    يرث مراجعةَ غيره. المستأجِر يُستبعَد (ثابتٌ تحت RLS).
    """
    return sorted(
        _stable_digest({k: v for k, v in row.items() if k != "tenant_id"}) for row in rows
    )


def learning_pool_digest(*, pooling_key: dict, units: list[dict], source_digests: list[str]) -> str:
    """بصمةُ المجمّع كاملاً (المفتاح + الوحدات + بصمات الصفوف) — تربط المراجعةَ بمجمّعٍ بعينه."""
    return _stable_digest(
        {"pooling_key": pooling_key, "units": units, "source_digests": source_digests}
    )


# ── مراجعة المرشَّحات (F7) ─────────────────────────────────────────────────────────
# جدولا المرشَّحات (governed_model_promotion_candidates · irrigation_learning_proposals) يقبلان
# approved/rejected مع reviewed_by فارغ على مستوى المخطّط. لا مسارَ يكتب الحالتين اليوم؛ أيُّ
# كاتبٍ لاحق يمرّ بهذه البوّابة النقيّة فلا تُعتمَد مرشَّحةٌ بلا مراجِع وزمن.
CANDIDATE_REVIEW_TERMINAL = frozenset({"approved", "rejected"})
_CANDIDATE_REVIEW_FROM = {
    "approved": frozenset({"review_ready"}),
    "rejected": frozenset({"review_ready", "monitor", "blocked"}),
}


def learning_candidate_review_transition(
    current_status: str,
    new_status: str,
    *,
    reviewed_by: str | None,
    reviewed_at=None,
    evidence_pool_digest: str | None = None,
    reviewed_pool_digest: str | None = None,
) -> dict:
    """يتحقّق من انتقال مراجعة مرشَّح تعلّم ويُعيد الأعمدة الواجب كتابتها معاً.

    approved/rejected ⇒ ``reviewed_by`` غير فارغ إلزاميّاً و``reviewed_at`` (الآن إن غاب)؛
    الاعتمادُ من ``review_ready`` فقط؛ الحالةُ النهائيّة لا تُراجَع ثانيةً. يرفع ``ValueError``.

    مرشَّحٌ مجمَّع يحمل ``pool_digest`` في دليله: حين يُمرَّر (``evidence_pool_digest``) لا يُعتمَد إلّا
    بمراجعةٍ تُسمّي البصمةَ نفسها (``reviewed_pool_digest``) — مراجعةُ مجمّعٍ لا تُنقَل إلى مجمّعٍ آخر.
    """
    from datetime import UTC, datetime

    if new_status not in CANDIDATE_REVIEW_TERMINAL:
        raise ValueError(f"UNSUPPORTED_REVIEW_STATUS:{new_status}")
    if current_status in CANDIDATE_REVIEW_TERMINAL:
        raise ValueError(f"CANDIDATE_ALREADY_REVIEWED:{current_status}")
    if current_status not in _CANDIDATE_REVIEW_FROM[new_status]:
        raise ValueError(f"INVALID_REVIEW_TRANSITION:{current_status}->{new_status}")
    reviewer = (reviewed_by or "").strip() if isinstance(reviewed_by, str) else ""
    if not reviewer:
        raise ValueError("REVIEWER_REQUIRED")
    if (
        new_status == "approved"
        and evidence_pool_digest is not None
        and reviewed_pool_digest != evidence_pool_digest
    ):
        raise ValueError("REVIEWED_POOL_DIGEST_MISMATCH")
    return {
        "status": new_status,
        "reviewed_by": reviewer,
        "reviewed_at": reviewed_at or datetime.now(UTC),
    }


# ── مسار المراجعة (G14 / F-D02): قراءةُ المعلَّق وتسجيلُ القرار — لا تطبيقه ─────────────
# كانت المرشَّحات تُكتَب ويُصدَر ``review_requested`` ثمّ لا شيء: لا قارئ ولا كاتبَ للحالتين.
# هذا المسار يقرأ تحت RLS ويكتب ``status``/``reviewed_by``/``reviewed_at`` عبر البوّابة أعلاه فقط؛
# لا يلمس ``auto_promote``/``auto_adjust`` (قيدا المخطّط يمنعان رفعهما) ولا الدليلَ ولا التغييراتِ
# المقترحة، ولا يستدعي سجلَّ نماذج ولا محرّكَ ريّ. ولا عمودَ للسبب في الجدولين فيُكتَب حدثُ
# ``events`` إلحاقيّاً في المعاملة نفسها (fail-closed: لا قرارَ بلا سجلّ سببه وهويّته وزمنه).
LEARNING_PROPOSAL_KINDS = ("model_promotion", "irrigation")
LEARNING_REVIEW_EVENT_TYPE = "learning.proposal.review_recorded"
_REVIEW_DECISION_STATUS = {"accept": "approved", "reject": "rejected"}
_MODEL_COLUMNS = (
    "candidate_id AS proposal_id, season_id, NULL::text AS field_id, task, status,"
    " review_required, auto_promote, NULL::boolean AS auto_adjust, evidence,"
    " NULL::jsonb AS proposed_parameter_changes, NULL::jsonb AS source_lineage,"
    " candidate_digest AS digest, reviewed_by, reviewed_at, created_at"
)
_IRRIGATION_COLUMNS = (
    "proposal_id, season_id, field_id, NULL::text AS task, status, review_required,"
    " NULL::boolean AS auto_promote, auto_adjust, NULL::jsonb AS evidence,"
    " proposed_parameter_changes, source_lineage, proposal_digest AS digest,"
    " reviewed_by, reviewed_at, created_at"
)
# اسمُ الجدول حرفيٌّ في كلّ عبارة (لا يُركَّب من مُدخل)؛ الأعمدةُ وحدها ثابتٌ مُدرَج.
_PENDING_SQL = {
    "model_promotion": f"SELECT {_MODEL_COLUMNS} FROM governed_model_promotion_candidates"
    " WHERE NOT (status = ANY($1::text[])) AND (task <> 'yield_forecast_calibration' OR EXISTS ("
    " SELECT 1 FROM season_learning_refresh_requests q"
    " WHERE q.tenant_id = governed_model_promotion_candidates.tenant_id"
    " AND q.field_id = evidence->>'field_id' AND q.season_id = governed_model_promotion_candidates.season_id"
    " AND q.request_id IS NULL AND candidate_id = 'gmp_' || left(q.latest_learning_digest,20)))"
    " ORDER BY status = 'blocked', created_at, id LIMIT $2",
    "irrigation": f"SELECT {_IRRIGATION_COLUMNS} FROM irrigation_learning_proposals"
    " WHERE NOT (status = ANY($1::text[]))"
    " ORDER BY status = 'blocked', created_at, id LIMIT $2",
}
_SINGLE_SQL = {
    "model_promotion": f"SELECT {_MODEL_COLUMNS} FROM governed_model_promotion_candidates"
    " WHERE candidate_id = $1",
    "irrigation": f"SELECT {_IRRIGATION_COLUMNS} FROM irrigation_learning_proposals"
    " WHERE proposal_id = $1",
}
_LOCK_SQL = {kind: sql + " FOR UPDATE" for kind, sql in _SINGLE_SQL.items()}
_REVIEW_SQL = {
    "model_promotion": "UPDATE governed_model_promotion_candidates"
    " SET status=$2, reviewed_by=$3, reviewed_at=$4 WHERE candidate_id = $1 AND status = $5"
    f" RETURNING {_MODEL_COLUMNS}",
    "irrigation": "UPDATE irrigation_learning_proposals"
    " SET status=$2, reviewed_by=$3, reviewed_at=$4 WHERE proposal_id = $1 AND status = $5"
    f" RETURNING {_IRRIGATION_COLUMNS}",
}


def _json_column(value):
    import json

    return json.loads(value) if isinstance(value, str) else value


def _proposal_item(kind: str, row) -> dict:
    item = {"kind": kind, **dict(row)}
    for key in ("evidence", "proposed_parameter_changes", "source_lineage"):
        item[key] = _json_column(item[key])
    for key in ("reviewed_at", "created_at"):
        if item[key] is not None:
            item[key] = item[key].isoformat()
    item["digest"] = (item["digest"] or "").strip()
    return {k: v for k, v in item.items() if v is not None or k in ("reviewed_by", "reviewed_at")}


async def list_pending_learning_proposals(conn, *, kind: str | None, limit: int) -> list[dict]:
    """المرشَّحات غير المُراجَعة (لا ``approved``/``rejected``) تحت RLS المعاملة — قراءةٌ فقط."""
    terminal = sorted(CANDIDATE_REVIEW_TERMINAL)
    items: list[dict] = []
    for name in (kind,) if kind else LEARNING_PROPOSAL_KINDS:
        rows = await conn.fetch(_PENDING_SQL[name], terminal, limit)
        items.extend(_proposal_item(name, row) for row in rows)
    # What a person can act on comes first: each automatic run adds a blocked row, and the page ends.
    items.sort(key=lambda item: (item["status"] == "blocked", item["created_at"]))
    return items[:limit]


async def read_learning_proposal(conn, kind: str, proposal_id: str) -> dict:
    """Read back a review from its owner, including after a competing terminal decision."""
    row = await conn.fetchrow(_SINGLE_SQL[kind], proposal_id)
    if row is None:
        raise LookupError("LEARNING_PROPOSAL_NOT_FOUND")
    item = _proposal_item(kind, row)
    item["review_receipt"] = None
    if item["status"] in CANDIDATE_REVIEW_TERMINAL:
        event = await conn.fetchrow(
            """SELECT event_id::text, payload->>'decision' AS decision, payload->>'reason' AS reason
               FROM events
               WHERE tenant_id=current_setting('app.current_tenant')::uuid
                 AND event_type=$1 AND entity_type='season' AND entity_id::text=$2
                 AND payload->>'kind'=$3 AND payload->>'proposal_id'=$4
                 AND payload->>'digest'=$5 AND payload->>'status'=$6
                 AND payload->>'reviewed_by'=$7 AND actor_id=$7
                 AND payload->'applied'='false'::jsonb
               ORDER BY occurred_at DESC, event_id DESC LIMIT 1""",
            LEARNING_REVIEW_EVENT_TYPE,
            item["season_id"],
            kind,
            proposal_id,
            item["digest"],
            item["status"],
            item["reviewed_by"],
        )
        if event and _REVIEW_DECISION_STATUS.get(event["decision"]) == item["status"]:
            item["review_receipt"] = {**dict(event), "applied": False}
    return item


async def record_learning_proposal_review(
    conn,
    *,
    kind: str,
    proposal_id: str,
    decision: str,
    reason: str,
    reviewed_by: str,
    tenant_id: str,
    reviewed_pool_digest: str | None = None,
    reviewed_proposal_digest: str | None = None,
    expected_digest: str | None = None,
) -> dict:
    """يسجّل قرار المراجِع على مرشَّحٍ واحد داخل معاملة المستأجِر ولا يطبّقه (``applied: False``).

    ``LookupError`` ⇒ غير موجود تحت RLS (مستأجِرٌ آخر/معرّفٌ مجهول). ``ValueError`` ⇒ انتقالٌ مرفوض:
    قرارٌ معاكسٌ لما سُجِّل، أو ما ترفضه ``learning_candidate_review_transition``. القرارُ نفسه
    ثانيةً ⇒ إعادةٌ (``idempotent_replay``) بلا كتابةٍ ولا حدثٍ ثانٍ.
    """
    import json
    from datetime import UTC, datetime
    from uuid import UUID

    target = _REVIEW_DECISION_STATUS[decision]
    row = await conn.fetchrow(_LOCK_SQL[kind], proposal_id)
    if row is None:
        raise LookupError("LEARNING_PROPOSAL_NOT_FOUND")
    # Check the value displayed to the reviewer under the same lock as the
    # transition, including a replay. A pool digest describes different evidence.
    if (
        reviewed_proposal_digest is not None
        and reviewed_proposal_digest != (row["digest"] or "").strip()
    ):
        raise ValueError("LEARNING_PROPOSAL_DIGEST_MISMATCH")
    if expected_digest is not None and expected_digest != (row["digest"] or "").strip():
        raise ValueError("LEARNING_PROPOSAL_CHANGED_DURING_REVIEW")
    current = row["status"]
    if current in CANDIDATE_REVIEW_TERMINAL:
        if current != target:
            raise ValueError(f"CANDIDATE_ALREADY_REVIEWED:{current}")
        return {
            **_proposal_item(kind, row),
            "tenant_id": tenant_id,
            "decision": decision,
            "applied": False,
            "idempotent_replay": True,
        }
    if kind == "model_promotion" and row["task"] == LEARNING_POOL_TASK:
        # A reviewer may have opened a proposal before a correction arrived.
        # Lock the cursor through commit; stale proposals retain their original
        # evidence and any historic decision, but cannot acquire a new one.
        current_id = await conn.fetchval(
            """SELECT 'gmp_' || left(latest_learning_digest,20)
               FROM season_learning_refresh_requests
               WHERE tenant_id=$1::uuid AND field_id=$2 AND season_id=$3
                 AND request_id IS NULL FOR SHARE""",
            tenant_id,
            (_json_column(row["evidence"]) or {}).get("field_id"),
            row["season_id"],
        )
        if current_id != proposal_id:
            raise ValueError("LEARNING_PROPOSAL_SUPERSEDED")
    transition = learning_candidate_review_transition(
        current,
        target,
        reviewed_by=reviewed_by,
        reviewed_at=datetime.now(UTC),
        evidence_pool_digest=(_json_column(row["evidence"]) or {}).get("pool_digest"),
        reviewed_pool_digest=reviewed_pool_digest,
    )
    updated = await conn.fetchrow(
        _REVIEW_SQL[kind],
        proposal_id,
        transition["status"],
        transition["reviewed_by"],
        transition["reviewed_at"],
        current,
    )
    if updated is None:  # لا يقع تحت FOR UPDATE؛ fail-closed على أيّ حال
        raise ValueError("LEARNING_PROPOSAL_CHANGED_DURING_REVIEW")
    item = _proposal_item(kind, updated)
    record = {
        "kind": kind,
        "proposal_id": proposal_id,
        "digest": item["digest"],
        "previous_status": current,
        "status": transition["status"],
        "decision": decision,
        "reason": reason,
        "reviewed_by": transition["reviewed_by"],
        "reviewed_at": item["reviewed_at"],
        "applied": False,
    }
    # entity_type مقيّدٌ في ``events``: المرشَّحان مفتاحُهما الموسم (كحدث review_requested).
    await conn.fetchval(
        """SELECT emit_event($1::text,'season'::text,$2::text,$3::uuid,$4::jsonb,$5::text,$6::text,NULL::uuid,now())""",
        LEARNING_REVIEW_EVENT_TYPE,
        row["season_id"],
        UUID(tenant_id),
        json.dumps(record),
        EventSource.WEB.value,
        transition["reviewed_by"],
    )
    return {
        **item,
        "tenant_id": tenant_id,
        "decision": decision,
        "reason": reason,
        "applied": False,
        "idempotent_replay": False,
    }


# الحدُّ المطلوب كما طُبِّق — مُميِّزٌ لا ``None`` لأنّ ``None`` نفسه حمولةٌ سيّئة تُعلَن.
_REQUESTED_AS_APPLIED = object()


def _has_eligible_outcome(outcomes: list[dict]) -> bool:
    from core.outcome_reconciler import recommendation_outcome_eligibility

    return any(
        recommendation_outcome_eligibility(o, require_acceptance=False)["eligible"]
        for o in outcomes
    )


def evaluate_season_learning(
    outcomes: list[dict],
    pool_rows: list[dict],
    *,
    tenant_id: str,
    field_id: str,
    season_id: str,
    minimum_outcomes: int,
    requested_minimum=_REQUESTED_AS_APPLIED,
) -> dict:
    """تقييمُ مرشَّح التعلّم من صفوف الوحدة المُغلَقة وصفوف المجمّع المقروءة — نقيّ حتميّ.

    ``outcomes``: صفوف الحقل-الموسم المُغلَق. ``pool_rows``: صفوف الحقول-المواسم الأخرى المرشَّحة
    (تُفرَز هنا بالمستأجِر والمحصول القانونيّ والهويّة؛ لا يُوثَق بالاستعلام وحده). أقلّ من الحدّ الأدنى
    من الوحدات المستقلّة ⇒ ``blocked`` + ``MINIMUM_INDEPENDENT_UNITS_NOT_MET`` والعددُ الفعليّ.
    """
    if requested_minimum is _REQUESTED_AS_APPLIED:
        requested_minimum = minimum_outcomes
    # U02 (التدقيق الموحَّد 2026-09-13): سياسةُ الأهليّة نفسها التي يستعملها الموحِّد —
    # قيمةٌ فعليّة مبكّرة قبل النضج أو غير منتهية لا تدخل حساب MAE ولا تعدّ نحو الحدّ
    # الأدنى. دراسةُ دقّة التوقّع لا تشترط قبولَ التوصية (رفضُ المزارع لا يمحو حصاده).
    from core.outcome_reconciler import recommendation_outcome_eligibility

    excluded_reasons: dict[str, int] = {}

    def _eligible(items: list[dict]) -> list[dict]:
        kept: list[dict] = []
        for o in items:
            verdict = recommendation_outcome_eligibility(o, require_acceptance=False)
            if verdict["eligible"]:
                kept.append(o)
            else:
                reason = str(verdict["reason"])
                excluded_reasons[reason] = excluded_reasons.get(reason, 0) + 1
        return kept

    closing_paired = _eligible(outcomes)
    closing_units = independent_outcome_units(
        closing_paired, field_id=field_id, season_id=season_id
    )

    # التجميع عبر الوحدات المتماثلة (انظر LEARNING_POOL_TASK): لا يُفعَّل إلّا إذا ساهمت الوحدةُ
    # المُغلَقة نفسها بنتيجةٍ مؤهّلة وحُلَّ محصولُها قانونيّاً — وإلّا يبقى العدُّ على وحدتها وحدها.
    crop_id, pooling_limitation = resolve_pooling_crop(outcomes)
    if crop_id is not None and not closing_paired:
        pooling_limitation = "POOLING_REQUIRES_ELIGIBLE_CLOSING_OUTCOME"
    pool_candidates: list[dict] = []
    pool_rejected: dict[str, int] = {}
    if pooling_limitation is None and crop_id is not None:
        pool_candidates, pool_rejected = comparable_pool_rows(
            pool_rows,
            tenant_id=tenant_id,
            crop_id=crop_id,
            field_id=field_id,
            season_id=season_id,
        )
    pooled_paired = _eligible(pool_candidates)
    paired = closing_paired + pooled_paired
    considered = len(outcomes) + len(pool_candidates)
    errors = [float(o["actual_yield_t_ha"]) - float(o["predicted_yield_t_ha"]) for o in paired]
    mae = None if not errors else round(sum(abs(v) for v in errors) / len(errors), 6)
    bias = None if not errors else round(sum(errors) / len(errors), 6)
    # F5 (pseudo-replication): صفوفُ حقلٍ-موسمٍ واحد ليست عيّناتٍ مستقلّة. الحدُّ الأدنى يُقاس
    # بوحدات (المزرعة، الموسم) المتمايزة لا بعدد الصفوف — ثلاثُ نتائج لموسمٍ واحد وحدةٌ واحدة،
    # ووحدةٌ تظهر في الإغلاق وفي المجمّع معاً تُعَدّ مرّةً واحدة.
    units = independent_outcome_units(paired, field_id=field_id, season_id=season_id)
    unit_list = contributing_units(
        paired, closing_units=closing_units, field_id=field_id, season_id=season_id
    )
    enough = len(units) >= minimum_outcomes
    limitations = []
    if len(paired) < minimum_outcomes:
        limitations.append("MINIMUM_VERIFIED_OUTCOMES_NOT_MET")
    if not enough:
        limitations.append("MINIMUM_INDEPENDENT_UNITS_NOT_MET")
    if pooling_limitation is not None:
        limitations.append(pooling_limitation)
    pooling_key = {
        "tenant_scope": "app.current_tenant",
        "crop_id": crop_id,
        "task": LEARNING_POOL_TASK,
        "source_table": "recommendation_outcomes",
    }
    # البصمةُ على كلّ صفٍّ مساهِم بهويّة وحدته — مجمّعٌ مختلف ⇒ بصماتٌ مختلفة ⇒ مرشَّحٌ مختلف.
    source_digests = outcome_source_digests(paired)
    evaluation = {
        "field_id": field_id,
        "season_id": season_id,
        "outcome_count": len(paired),
        "closing_unit_outcome_count": len(closing_paired),
        "excluded_count": considered - len(paired),
        "excluded_reasons": excluded_reasons,
        "independent_units": len(units),
        "unit_basis": "distinct (farm_id, season_id)",
        "pooling_key": pooling_key,
        "pooling_applied": pooling_limitation is None and crop_id is not None,
        "pool_rejected": pool_rejected,
        "contributing_units": unit_list,
        "contributing_unit_count": len(unit_list),
        "minimum_outcomes": minimum_outcomes,
        **(
            {"minimum_outcomes_requested": requested_minimum}
            if requested_minimum != minimum_outcomes
            else {}
        ),
        "mae_t_ha": mae,
        "bias_t_ha": bias,
        "metric_weighting": "outcome_row",
        "unit_weighted_metrics": unit_weighted_error_metrics(
            paired, field_id=field_id, season_id=season_id
        ),
        "status": "review_ready" if enough else "blocked",
        "limitations": limitations,
        "source_digests": source_digests,
        "pool_digest": learning_pool_digest(
            pooling_key=pooling_key, units=unit_list, source_digests=source_digests
        ),
    }
    return evaluation


REFRESH_EVENT_PREFIX = "season-refresh:"


async def process_pending_season_refresh(
    conn, *, tenant_id: str, deferred_ids: set | None = None
) -> dict | None:
    """Consume one durable revision in the caller's tenant transaction.

    Direct callers get the original error. Scheduled batches defer failed IDs
    until the next tick without losing the request or masking the failure.
    """
    # Same lock order as the outcome trigger. Skip busy tenants this tick.
    if not await conn.fetchval(
        "SELECT pg_try_advisory_xact_lock(hashtextextended('season-learning-pool:'||$1::uuid::text,0))",
        tenant_id,
    ):
        return None
    row = await conn.fetchrow(
        """SELECT field_id, season_id, request_id, latest_learning_digest
           FROM season_learning_refresh_requests
           WHERE tenant_id=$1::uuid AND request_id IS NOT NULL
             AND NOT (request_id=ANY($2::uuid[]))
           ORDER BY queued_at, request_id LIMIT 1 FOR UPDATE SKIP LOCKED""",
        tenant_id,
        list(deferred_ids or ()),
    )
    if row is None:
        return None

    async def evaluate():
        return await process_season_closed_event(
            conn,
            tenant_id=tenant_id,
            field_id=row["field_id"],
            season_id=row["season_id"],
            event_id=REFRESH_EVENT_PREFIX + str(row["request_id"]),
            _refresh=True,
        )

    if deferred_ids is None:
        return await evaluate()
    try:
        # The outer transaction holds the cursor and pool locks. Roll back
        # only this attempt, including any candidate and outbox writes.
        async with conn.transaction():
            return await evaluate()
    except Exception as exc:
        await conn.execute(
            """UPDATE season_learning_refresh_requests SET queued_at=clock_timestamp()
               WHERE tenant_id=$1::uuid AND field_id=$2 AND season_id=$3 AND request_id=$4""",
            tenant_id,
            row["field_id"],
            row["season_id"],
            row["request_id"],
        )
        return {"status": "deferred", "request_id": row["request_id"], "error": type(exc).__name__}


async def process_season_closed_event(
    conn,
    *,
    event_id: str,
    tenant_id: str,
    field_id: str,
    season_id: str,
    minimum_outcomes: int = 3,
    _refresh: bool = False,
) -> dict:
    """Build one governed learning candidate from persisted outcomes.

    The event provides identifiers only. Outcomes are loaded under tenant RLS;
    model promotion is never automatic and replay is idempotent by event_id.
    """
    import json
    from uuid import UUID

    if not _refresh and event_id.startswith(REFRESH_EVENT_PREFIX):
        raise ValueError("RESERVED_SEASON_REFRESH_EVENT_ID")
    # Lock the same cursor as the outcome trigger before reading any outcomes.
    # An insert racing the first close is either visible to the following reads
    # or queues another pass after this transaction commits (READ COMMITTED).
    scope = (tenant_id, field_id, season_id)
    if not _refresh:
        await conn.execute(
            "SELECT pg_advisory_xact_lock(hashtextextended('season-learning-pool:'||$1::uuid::text,0))",
            tenant_id,
        )
        await conn.execute(
            """INSERT INTO season_learning_refresh_requests (tenant_id, field_id, season_id)
               VALUES ($1::uuid,$2,$3) ON CONFLICT DO NOTHING""",
            *scope,
        )
    cursor = await conn.fetchrow(
        """SELECT latest_learning_digest, request_id FROM season_learning_refresh_requests
           WHERE tenant_id=$1::uuid AND field_id=$2 AND season_id=$3 FOR UPDATE""",
        *scope,
    )
    if not cursor or (
        _refresh
        and (
            cursor["request_id"] is None
            or event_id != REFRESH_EVENT_PREFIX + str(cursor["request_id"])
        )
    ):
        raise ValueError("SEASON_REFRESH_CURSOR_MISMATCH")
    previous_digest = cursor["latest_learning_digest"]
    previous = None
    if previous_digest:
        prior = await conn.fetchval(
            """SELECT evaluation FROM decision_learning_runs
               WHERE tenant_id=$1::uuid AND field_id=$2 AND season_id=$3 AND learning_digest=$4""",
            *scope,
            previous_digest,
        )
        if prior is None:
            raise ValueError("SEASON_REFRESH_HEAD_MISSING")
        previous = _json_column(prior)
        if _refresh:
            minimum_outcomes = previous.get(
                "minimum_outcomes_requested", previous["minimum_outcomes"]
            )
    # الحدُّ الأدنى يأتي من حمولة الحدث بلا تحقّق — صفرٌ أو سالب كان يُمرّر `enough` على عيّنة
    # فارغة فيُنشئ مرشَّحاً `review_ready` بلا نتيجة (Copilot على #1001). يُطبَّع إلى ≥ 1 ويُعلَن
    # المطلوبُ الأصليّ حين يختلف.
    requested_minimum = minimum_outcomes
    try:
        minimum_outcomes = max(1, int(minimum_outcomes))
    except (TypeError, ValueError):
        minimum_outcomes = 3

    # القفلُ **قبل** فحص الإعادة (Copilot على #1001): تسليمان متزامنان كانا يريان «لا صفّ»
    # معاً ثمّ يُصدِران الحدثَ مرّتين رغم ON CONFLICT DO NOTHING — الثاني ينتظر القفل ثمّ يرى
    # صفَّ الأوّل ويعود بالتقييم المخزَّن.
    await conn.execute("SELECT pg_advisory_xact_lock(hashtext($1))", f"season-learning:{event_id}")
    existing = await conn.fetchrow(
        """SELECT evaluation, field_id, season_id FROM decision_learning_runs
           WHERE event_id=$1 AND tenant_id=$2::uuid
           UNION ALL
           SELECT r.evaluation, r.field_id, r.season_id
           FROM season_learning_event_aliases a
           JOIN decision_learning_runs r USING (tenant_id, learning_digest)
           WHERE a.event_id=$1 AND a.tenant_id=$2::uuid""",
        event_id,
        tenant_id,
    )
    if existing is not None:
        if existing["field_id"] != field_id or existing["season_id"] != season_id:
            raise ValueError("SEASON_EVENT_SCOPE_MISMATCH")
        stored = existing["evaluation"]
        # JSONB عبر اتّصال asyncpg خام (العامل بلا codec) يصل نصّاً — يُفكّ قبل التحويل
        # (Copilot على #1001: كان `dict(str)` يرفع فينكسر مسارُ الإعادة بعد أوّل إغلاق ناجح).
        if isinstance(stored, (str, bytes, bytearray)):
            stored = json.loads(stored)
        return {
            "status": "replayed",
            "idempotent_replay": True,
            "evaluation": dict(stored or {}),
        }

    # الترتيبُ بأعمدة الجدول الفعليّة (v49: outcome_id/issued_at/outcome_recorded_at) — كان
    # `created_at,id` فيفشل كلُّ إغلاق موسم بعمود غير معرَّف قبل أيّ إدامة (Copilot على #1001).
    rows = await conn.fetch(
        """SELECT recommendation_id,predicted_yield_t_ha,actual_yield_t_ha,accepted,matured_within_lag,
                  farm_id,season_id,field_id,crop
           FROM recommendation_outcomes
           WHERE field_id=$1 AND season_id=$2 AND tenant_id=$3::uuid
           ORDER BY COALESCE(outcome_recorded_at, issued_at),outcome_id""",
        field_id,
        season_id,
        tenant_id,
    )
    outcomes = [dict(row) for row in rows]
    crop_id, pooling_limitation = resolve_pooling_crop(outcomes)
    pool_rows: list[dict] = []
    raw_crops: list[str] = []
    known_crops: list[str] = []
    if pooling_limitation is None and _has_eligible_outcome(outcomes):
        # أسماءُ المحصول الخام لدى المستأجِر التي تحلّها البطاقات إلى المحصول نفسه — ثمّ مطابقةٌ تامّة
        # في SQL. المستأجِر مُسنَدٌ صريح فوق RLS (لا اعتمادَ على السياسة وحدها، ولا عبورَ مستأجِر)،
        # ثمّ يُعاد فرزُ كلّ صفٍّ في ``comparable_pool_rows`` (دفاعٌ ثانٍ).
        from core.season_phenology import resolve_crop_id

        crop_rows = await conn.fetch(
            """SELECT DISTINCT crop FROM recommendation_outcomes
               WHERE crop IS NOT NULL
                 AND tenant_id::text = NULLIF(current_setting('app.current_tenant', TRUE), '')"""
        )
        known_crops = sorted({str(r["crop"]) for r in crop_rows if r["crop"]})
        raw_crops = [raw for raw in known_crops if resolve_crop_id(raw) == crop_id]
        if raw_crops:
            fetched = await conn.fetch(
                """SELECT tenant_id::text AS tenant_id,recommendation_id,predicted_yield_t_ha,
                          actual_yield_t_ha,accepted,matured_within_lag,farm_id,season_id,field_id,crop
                   FROM recommendation_outcomes
                   WHERE crop = ANY($1::text[])
                     AND season_id IS NOT NULL
                     AND NOT (field_id IS NOT DISTINCT FROM $2 AND season_id = $3)
                     AND tenant_id::text = NULLIF(current_setting('app.current_tenant', TRUE), '')
                   ORDER BY COALESCE(outcome_recorded_at, issued_at),outcome_id""",
                raw_crops,
                field_id,
                season_id,
            )
            pool_rows = [dict(r) for r in fetched]
    evaluation = evaluate_season_learning(
        outcomes,
        pool_rows,
        tenant_id=tenant_id,
        field_id=field_id,
        season_id=season_id,
        minimum_outcomes=minimum_outcomes,
        requested_minimum=requested_minimum,
    )
    paired_count = evaluation["outcome_count"]
    # Reuse the current verdict for unchanged evidence. Changed evidence gets
    # its own chain link, even when A -> B -> A restores familiar values.
    if previous is not None:
        prior_content = {k: v for k, v in previous.items() if k != "previous_learning_digest"}
        if evaluation == prior_content:
            evaluation = previous
        else:
            evaluation["previous_learning_digest"] = previous_digest
    learning_digest = previous_digest if evaluation is previous else _stable_digest(evaluation)
    # The advisory lock above serializes delivery of an event ID. A distinct
    # ID can still describe the same evidence; record it as an alias instead
    # of emitting a second candidate or temporarily forgetting this delivery.
    inserted_run = await conn.fetchval(
        """INSERT INTO decision_learning_runs
        (tenant_id,season_id,field_id,event_id,status,outcome_count,source_digests,evaluation,learning_digest)
        VALUES (current_setting('app.current_tenant')::uuid,$1,$2,$3,$4,$5,$6::jsonb,$7::jsonb,$8)
        ON CONFLICT (tenant_id,learning_digest) DO NOTHING
        RETURNING id""",
        season_id,
        field_id,
        event_id,
        evaluation["status"],
        paired_count,
        json.dumps(evaluation["source_digests"]),
        json.dumps(evaluation),
        learning_digest,
    )
    if inserted_run is None and not _refresh:
        await conn.execute(
            """INSERT INTO season_learning_event_aliases (tenant_id,event_id,learning_digest)
               VALUES ($1::uuid,$2,$3)""",
            tenant_id,
            event_id,
            learning_digest,
        )
    # Acknowledge and advance in the same transaction as the candidate and
    # outbox. The cursor lock prevents clearing a concurrent writer's request.
    await conn.execute(
        """UPDATE season_learning_refresh_requests SET latest_learning_digest=$4,
                  request_id=NULL, queued_at=NULL, pool_crops=$5::text[], known_crops=$6::text[]
           WHERE tenant_id=$1::uuid AND field_id=$2 AND season_id=$3""",
        *scope,
        learning_digest,
        raw_crops,
        known_crops,
    )
    if inserted_run is None:
        return {
            "status": "replayed",
            "idempotent_replay": True,
            "replay_reason": "LEARNING_DIGEST_ALREADY_RECORDED",
            "evaluation": evaluation,
        }
    candidate = {
        "candidate_id": f"gmp_{learning_digest[:20]}",
        "season_id": season_id,
        "task": LEARNING_POOL_TASK,
        "status": evaluation["status"],
        "review_required": True,
        "auto_promote": False,
        "evidence": evaluation,
    }
    candidate_digest = _stable_digest(candidate)
    await conn.execute(
        """INSERT INTO governed_model_promotion_candidates
        (tenant_id,candidate_id,season_id,task,status,review_required,auto_promote,evidence,candidate_digest)
        VALUES (current_setting('app.current_tenant')::uuid,$1,$2,$3,$4,TRUE,FALSE,$5::jsonb,$6)
        ON CONFLICT (tenant_id,candidate_id) DO NOTHING""",
        candidate["candidate_id"],
        season_id,
        candidate["task"],
        candidate["status"],
        json.dumps(evaluation),
        candidate_digest,
    )
    outbox_event_id = await conn.fetchval(
        """SELECT emit_event($1::text,'season'::text,$2::text,$3::uuid,$4::jsonb,$5::text,NULL::text,$6::uuid,now())""",
        "decision.learning.review_requested",
        season_id,
        UUID(tenant_id),
        json.dumps({"learning_digest": learning_digest, "candidate": candidate}),
        # ``source`` is the constrained enum, not a module name — see EventSource.
        EventSource.SYSTEM.value,
        None,
    )
    return {
        "status": evaluation["status"],
        "evaluation": evaluation,
        "promotion_candidate": {**candidate, "candidate_digest": candidate_digest},
        "event_id": str(outbox_event_id) if outbox_event_id else None,
    }


# The farm questions about ``recommendation_outcomes``, asked here for every module: they move with
# the table (S5-EXEC-01). The second: whether the recommendation $1 has an outcome on a farm the
# caller may not see.
ON_VISIBLE_RECOMMENDATION_OUTCOME = on_visible_field("recommendation_outcomes.field_id")
HIDDEN_RECOMMENDATION_OUTCOME = (
    "EXISTS (SELECT 1 FROM recommendation_outcomes "
    f"WHERE recommendation_id = $1 AND NOT {ON_VISIBLE_RECOMMENDATION_OUTCOME})"
)


async def existing_recommendation_outcome(conn, tenant_id: str, recommendation_id: str):
    """The stored outcome row for (tenant, recommendation_id), or None.

    Read by the pre-cutover outcome writer after it takes the advisory lock, so a repeat is
    replayed or completed instead of adding a second sample (F4). Kept in this module, which
    already reads ``recommendation_outcomes``, so the S5-EXEC-01 frozen runtime read surface
    does not gain a new file.
    """
    return await conn.fetchrow(
        "SELECT outcome_id, actual_yield_t_ha, field_id, farm_id, season_id, crop, "
        "predicted_yield_t_ha, matured_within_lag, accepted, "
        "COUNT(*) OVER (PARTITION BY field_id, farm_id, season_id, crop, predicted_yield_t_ha, "
        "actual_yield_t_ha, matured_within_lag, accepted) AS identical_count, "
        "COUNT(*) OVER() AS match_count FROM recommendation_outcomes "
        "WHERE tenant_id = $1::uuid AND recommendation_id = $2 "
        "ORDER BY outcome_id LIMIT 1",
        tenant_id,
        recommendation_id,
    )


async def lock_existing_outcome(conn, tenant: str, req: OutcomeRecordRequest):
    """The stored season is a hint, not an explicit client claim."""
    existing = None
    if req.recommendation_id:
        await conn.execute(
            "SELECT pg_advisory_xact_lock(hashtext($1))",
            f"reco-outcome:{tenant}:{req.recommendation_id}",
        )
        existing = await existing_recommendation_outcome(conn, tenant, req.recommendation_id)
    return existing


BLOCKED_ADVICE_AR = (
    "هذه التوصية محجوبة لنقص بياناتها، فلا تُقبل للتنفيذ. "
    "أكمِل البيانات ثم اطلب توصية جديدة؛ ويمكنك رفضها."
)


def _observation(farm, season=None):
    """Keep feedback even when no training label can be established."""
    return dict(
        season_binding_source="observation_only",
        farm_id=farm,
        season_id=season,
        predicted_yield_t_ha=None,
        matured_within_lag=False,
        prediction_source=None,
        maturity_source="unverified",
    )


async def _unlinked_observation(conn, req):
    # The web form also supports reporting a measured yield without a recommendation.
    owner = await conn.fetchrow(
        """SELECT f.farm_id,s.season_id,s.crops
           FROM fields f LEFT JOIN seasons s ON s.tenant_id=f.tenant_id
             AND s.field_id=f.field_id AND s.season_id=$2
           WHERE f.field_id=$1
             AND f.tenant_id=NULLIF(current_setting('app.current_tenant', TRUE), '')::uuid""",
        req.field_id,
        req.season_id,
    )
    # A legacy field with no farm keeps its report: there is no farm to contradict.
    if not owner or (owner["farm_id"] and req.farm_id not in (None, owner["farm_id"])):
        raise OutcomeLabelConflict("farm_mismatch")
    if req.season_id is not None:
        if not req.season_id.strip() or owner["season_id"] != req.season_id:
            raise OutcomeLabelConflict("season_not_in_field")
        check_season_crop(owner["crops"], req.crop, allow_empty=True)
    return _observation(owner["farm_id"], owner["season_id"])


def check_prior_outcome(existing, req, labels, action, *, harvest):
    """Do not move historical outcomes or complete one of several matching rows."""
    completes_observation = (
        not harvest
        and action == "complete"
        and labels.get("season_binding_source") == "observation_only"
    )
    if completes_observation:
        # The field changed farm after the tap. The report completes that row, under the farm
        # it was made for, and teaches nothing.
        labels = {**labels, "farm_id": existing["farm_id"] or labels["farm_id"]}
    try:
        reconcile_existing_outcome_identity(
            dict(existing),
            labels,
            field_id=req.field_id,
            crop=req.crop,
            read_only_replay=(
                not harvest
                and action == "replay"
                and ("accepted" not in req.model_fields_set or req.accepted == existing["accepted"])
            ),
            # Only clear a bad inherited reference on completion, never relabel a
            # completed observation or elevate it to a training sample. A season the caller
            # merely repeats from the record is cleared too; one it claims is in the labels.
            clear_unverified_season=completes_observation,
        )
        if action == "replay":
            labels = verified_replay_labels(existing, labels, harvest=harvest)
        return labels
    except OutcomeLabelConflict as exc:
        raise HTTPException(status_code=409, detail=exc.detail) from exc


async def server_outcome_labels(
    conn,
    req: OutcomeRecordRequest,
    *,
    measured_at: str | None = None,
    legacy_season: str | None = None,
) -> dict:
    """تسميتا التعلّم من التوصية المُخزَّنة (F4): التوقّع يُقرأ منها والنضج يُشتقّ من طوابعها."""
    stored = None
    if req.recommendation_id:
        # A rec_id is not unique (v77). Never resolve a collision by taking the newest row.
        # Consider only the producer seal, a caller reference or an inherited hint.
        stored = await conn.fetchrow(
            """
            WITH issued AS (
                SELECT r.*, COUNT(*) OVER() AS match_count,
                       r.provenance #>> '{input_snapshot,canonical_agronomic_context,season_id}'
                           AS sealed_season,
                       (COALESCE(r.issued_at, r.created_at) AT TIME ZONE 'UTC')::date AS issued_day
                FROM recommendations r
                WHERE r.rec_id=$1
                  AND r.tenant_id=NULLIF(current_setting('app.current_tenant', TRUE), '')::uuid
                LIMIT 1
            )
            SELECT r.field_id, r.farm_id, r.crop, r.delivered, r.recommendation, r.issued_at, r.created_at,
                   r.match_count, r.sealed_season, f.farm_id AS owner_farm_id,
                   (r.sealed_season IS NULL AND EXISTS (
                       SELECT FROM seasons alt WHERE alt.tenant_id=r.tenant_id
                         AND alt.field_id=r.field_id AND alt.season_id<>s.season_id
                         AND alt.sowing_date<=r.issued_day
                         AND (alt.season_end IS NULL OR r.issued_day<=alt.season_end)
                   )) AS overlapping_season,
                   s.season_id AS owner_season, s.crops AS season_crops,
                   (s.sowing_date <= r.issued_day AND
                    (s.season_end IS NULL OR r.issued_day <= s.season_end)) AS valid_window
            FROM issued r
            JOIN fields f ON f.tenant_id=r.tenant_id AND f.field_id=r.field_id
            LEFT JOIN seasons s ON s.tenant_id=r.tenant_id AND s.field_id=r.field_id
                AND s.season_id=COALESCE(r.sealed_season, $2::text)
            """,
            req.recommendation_id,
            req.season_id if req.season_id is not None else legacy_season,
        )
    try:
        if stored is None:
            if measured_at is not None:
                raise OutcomeLabelConflict("recommendation_unverified")
            return await _unlinked_observation(conn, req)

        if not stored["delivered"]:
            raise OutcomeLabelConflict("recommendation_not_delivered")
        row = dict(stored)
        try:
            identity = resolve_outcome_identity(
                row,
                field_id=req.field_id,
                crop=req.crop,
                farm_id=req.farm_id,
                season_id=req.season_id if req.season_id is not None else legacy_season,
            )
        except OutcomeLabelConflict as exc:
            # Claims and verified harvest deliveries remain strict. A tap without
            # a season must not be lost because its stored provenance is stale. The
            # phone sends back the season and farm this record itself carries: that
            # repeats our record, so it is not a claim.
            if (
                measured_at is not None
                or req.season_id not in (None, row["sealed_season"])
                or req.farm_id not in (None, row["owner_farm_id"], row["farm_id"])
                or exc.code
                not in {
                    "season_mismatch",
                    "season_not_in_field",
                    "ambiguous_legacy_season",
                    "season_issuance_unverified",
                    "season_crops_invalid",
                    "season_crop_mismatch",
                    "farm_mismatch",
                }
            ):
                raise
            identity = _observation(row["owner_farm_id"])
        # A delivered explanation may carry an informational baseline while the
        # agronomic action is blocked. It can never count as accepted advice.
        # The phone hides the button on the same field. An acceptance stored before this
        # rule is not refused again: the yield reported with it would be lost.
        if (
            req.accepted
            and (_json_column(stored["recommendation"]) or {}).get("status") == "blocked"
            and not await conn.fetchval(
                """SELECT EXISTS (SELECT FROM recommendation_outcomes
                    WHERE tenant_id=NULLIF(current_setting('app.current_tenant', TRUE), '')::uuid
                      AND recommendation_id=$1 AND field_id=$2 AND accepted)""",
                req.recommendation_id,
                req.field_id,
            )
        ):
            # A plain sentence: installed phones print any other detail as it is.
            raise HTTPException(status_code=422, detail=BLOCKED_ADVICE_AR)
        if row["farm_id"] and row["farm_id"] != row["owner_farm_id"]:
            # Do not expose a prediction from the previous farm after a transfer.
            return identity
        labels = reconcile_recommendation_outcome_labels(
            stored=row,
            client_predicted=req.predicted_yield_t_ha,
            client_matured=req.matured_within_lag,
            actual=req.actual_yield_t_ha,
            now=measured_at,
            crop=req.crop,
            field_id=req.field_id,
        )
        if identity["season_binding_source"] == "observation_only":
            return identity
        forecast = find_stored_value(stored["recommendation"], "yield_forecast")
        if (
            measured_at is None
            and req.actual_yield_t_ha is not None
            and isinstance(forecast, dict)
            and forecast.get("informational_only") is True
        ):
            raise OutcomeLabelConflict("verified_harvest_required")
        if labels["matured_within_lag"] and labels["maturity_source"] != "derived_from_timestamps":
            raise OutcomeLabelConflict("unverified_maturity")
        return {**labels, **identity}
    except OutcomeLabelConflict as e:
        raise HTTPException(status_code=422, detail=e.detail) from e


async def require_outcome_farm(conn, user, field_id, issued_farm=None, *, reading=False):
    """Check current server grant even for cached commands, not the mobile farm hint.

    ``issued_farm`` is the farm the record was made for. After the field moves to another farm,
    reading that record takes a grant on both. ``reading`` a stored record whose field was
    deleted since is the owner's.
    """
    from core.authorization import Permission

    from api.farm_scope import allowed_on_stored_farm, require_server_farm_scope

    await require_server_farm_scope(conn, user)
    field = await owner_db(conn).fetchrow(
        "SELECT farm_id FROM fields WHERE tenant_id=$1::uuid AND field_id=$2 FOR SHARE",
        str(user.tenant_id),
        field_id,
    )
    if field is None and reading and user.farm_access_all:
        return
    if field is None or not all(
        allowed_on_stored_farm(user, Permission.RECOMMENDATION_REQUEST, farm)
        for farm in {field["farm_id"], issued_farm or field["farm_id"]}
    ):
        raise HTTPException(403, "recommendation_farm_unavailable")
