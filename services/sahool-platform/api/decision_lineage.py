"""api/decision_lineage.py — نَسَب القرار (Decision Lineage) — المرحلة ١

العمود الفقري للسلسلة القابلة للتدقيق: Decision → Outcome → Evidence → Adaptation.
يُسَكّ `decision_id` موحَّد عند القرار، ويُمرَّر ويُعاد في كلّ خطوة لاحقة — فيُربَط
القياس بالقرار، والدليل بالقياس، والتكيّف بالدليل، بمعرّف واحد قابل للتتبّع.

المرحلة ١ (نَسَب): المعرّف يُمرَّر ويُعاد في الاستجابات (ربط منطقيّ كامل end-to-end).
المرحلة ٢ (تخزين): تُضاف الكتابة الدائمة + أحداث outbox (تتطلّب async session) — مؤجَّلة.

نقيّ حتميّ عدا `new_decision_id` (UUID). `lineage_stage` حتميّة بالكامل (قابلة للاختبار).
"""

from __future__ import annotations

import json as _json
import math
import uuid

from core.authorization import Permission, farm_restriction, has_permission
from fastapi import HTTPException

from api import farm_scope
from api.farm_scope import allowed_on_server_farm, require_server_farm_scope
from api.platform_runtime import tenant_connection
from shared.ai import engine_proposal_review as review
from shared.security.specialty_authority import holds_specialty, same_actor

# ترتيب مراحل السلسلة — المصدر الموحّد للنَّسَب.
LINEAGE_STAGES: tuple[str, ...] = ("decision", "outcome", "evidence", "adaptation")


def new_decision_id() -> str:
    """يَسُكّ معرّف قرار جديداً (بادئة dec_ + 16 خانة hex)."""
    return "dec_" + uuid.uuid4().hex[:16]


def ensure_decision_id(decision_id: str | None) -> str:
    """يُعيد المعرّف الممرَّر إن وُجد (إعادة استخدام للسلسلة)، وإلّا يَسُكّ جديداً."""
    did = (decision_id or "").strip()
    return did or new_decision_id()


def _parent_of(stage: str) -> str | None:
    """المرحلة الأمّ في السلسلة (None للأولى)."""
    if stage in LINEAGE_STAGES:
        i = LINEAGE_STAGES.index(stage)
        return LINEAGE_STAGES[i - 1] if i > 0 else None
    return None


def lineage_stage(
    decision_id: str,
    stage: str,
    *,
    field_id: str | None = None,
    region: str | None = None,
) -> dict:
    """يُنتج كتلة نَسَب متّسقة لمرحلة في السلسلة — نقيّ حتميّ.

    تربط المرحلة بالقرار (decision_id) وبمرحلتها الأمّ، مع موقعها في السلسلة. صدق:
    مرحلة غير معروفة تُعلَن صراحةً (known=False) لا تُرفَض — لا يُختلق ترتيب.
    """
    known = stage in LINEAGE_STAGES
    out = {
        "decision_id": decision_id,
        "stage": stage,
        "stage_known": known,
        "parent_stage": _parent_of(stage),
        "position": (LINEAGE_STAGES.index(stage) + 1) if known else None,
        "total_stages": len(LINEAGE_STAGES),
        "chain": list(LINEAGE_STAGES),
    }
    if field_id is not None:
        out["field_id"] = field_id
    if region is not None:
        out["region"] = region
    return out


# حالات الحَوكمة التي تُقِرّ التوزيع (مطابِقة لـcoordinator/decision_dispatch). أيّ حالة
# أخرى (not_evaluated/error/مجهولة) ⇒ القرار استشاريّ فقط (fail-closed، لا موافقة مُختلقة).
_GOVERNANCE_APPROVED_STATES = frozenset({"approved", "passed", "cleared", "ok"})


def decision_is_executable(decision_value: dict, executable: bool | None) -> bool:
    """هل القرار قابل للتنفيذ؟ (executable = actionable AND governance_permits_dispatch).

    يُؤخذ من المُمرَّر صراحةً (executable) إن وُجد، وإلّا يُستنبَط من decision_value
    (مفتاح executable الصريح، أو actionable مع governance.status موافِقة). fail-closed:
    أيّ غموض ⇒ يُعامَل القرار كاستشاريّ في تحديد الإلزاميّة، لكنّ كلّ ما هو executable
    يقيناً يُحجَز للإدامة الإلزاميّة (لا يُتصرَّف به بلا سجلّ دائم)."""
    if executable is not None:
        return bool(executable)
    if not isinstance(decision_value, dict):
        return False
    if isinstance(decision_value.get("executable"), bool):
        return decision_value["executable"]
    gov = decision_value.get("governance")
    status = ""
    if isinstance(gov, dict):
        status = str(gov.get("status", "")).strip().lower()
    actionable = bool(decision_value.get("actionable"))
    return actionable and status in _GOVERNANCE_APPROVED_STATES


def replayed_decision_matches(
    stored, *, decision_value: dict, field_id: str | None, decision_type: str, stage: str
) -> bool:
    """إعادةٌ على `decision_id` قائم صادقةٌ فقط إن كانت **السجلَّ نفسَه** (نقيّ).

    كان `ON CONFLICT DO NOTHING` يُسقِط المحتوى الجديد بصمت ثمّ يُعلن الإدامة؛ الآن يُقارَن
    المحفوظ (مرئيّاً للمستأجِر عبر RLS) بالمُرسَل، وأيُّ اختلاف ⇒ 409 لا نجاح."""
    if stored is None:  # غير مرئيّ لهذا المستأجِر ⇒ ليس سجلَّه
        return False
    value = stored["decision_value"]
    if isinstance(value, str):
        value = _json.loads(value)
    return (
        value == _json.loads(_json.dumps(decision_value))
        and (stored["field_id"] or None) == (field_id or None)
        and stored["decision_type"] == decision_type
        and stored["stage"] == stage
    )


# ────────────────────────────────────────────────────────────────────────────
# Two independent model projections: own releases and owner-only pending reviews.
# ────────────────────────────────────────────────────────────────────────────

_COMMON = (
    "evaluation_run_id",
    "model_id",
    "candidate_artifact_digest",
    "evaluator_version",
    "dataset_fingerprint",
)
_REVIEW = ("activation_request_id", "promotion_decision_id", "target_environment", "policy_version")


def _metrics(item: dict, *, review: bool) -> list[dict]:
    baseline, candidate = item.get("baseline_metrics"), item.get("candidate_metrics")
    deltas = item.get("metric_deltas") if review else baseline
    if not all(isinstance(v, dict) for v in (baseline, candidate, deltas)):
        return []
    # Never promote on a subset of the submitted evidence. Reviews show just
    # the policy's comparisons. Broken evidence blocks only its own action.
    if not review and baseline.keys() != candidate.keys():
        return []
    result = []
    for name, delta in deltas.items():
        values = {"baseline": baseline.get(name), "candidate": candidate.get(name)}
        if review:
            values["delta"] = delta
        try:
            if not all(type(v) in (float, int) and math.isfinite(v) for v in values.values()):
                return []
        except OverflowError:
            return []
        result.append({"metric": name, **values})
    return result


def _project(item: dict, actor: str, review: bool) -> dict:
    required = (*_COMMON, *_REVIEW, "requested_by") if review else _COMMON
    if not isinstance(item, dict) or not all(
        isinstance(item.get(k), str) and item[k].strip() for k in required
    ):
        raise HTTPException(503, "activation_request_unverified")
    summary = {
        **{k: item[k] for k in _COMMON},
        "feature_set_id": item.get("feature_set_id"),
        "dataset_count": item.get("dataset_count"),
        "metrics": _metrics(item, review=review),
    }
    if review:
        return {
            **summary,
            **{k: item[k] for k in _REVIEW},
            "primary_metric": item.get("primary_metric"),
            "independent": not same_actor(item["requested_by"], actor),
        }
    if item.get("evaluated_by") != actor:
        raise HTTPException(503, "evaluation_actor_unverified")
    return {
        **summary,
        "promotion_decision_id": item.get("promotion_decision_id"),
        "policy_version": item.get("policy_version"),
        "decision_state": item.get("decision_state"),
        "decision_reason": item.get("decision_reason"),
        "requested_environments": item.get("requested_environments"),
    }


async def read_activation_queue(user, limit: int, workflow: str) -> dict:
    from api.decision_service_client import list_review_queue

    review = workflow == "activation"
    permission = (
        Permission.DECISION_MODEL_ACTIVATION_APPROVE
        if review
        else Permission.DECISION_LEARNING_ATTRIBUTE
    )
    if not user.tenant_id or not user.user_id or not has_permission(user, permission):
        raise HTTPException(403, "activation_review_denied")
    tenant_id, actor = str(user.tenant_id), str(user.user_id)
    result = await list_review_queue(
        tenant_id=tenant_id,
        limit=limit,
        workflow=workflow,
        **({} if review else {"evaluated_by": actor}),
    )
    rows = result.get("items")
    if not (
        result.get("authoritative") is True
        and result.get("persisted") is True
        and result.get("workflow") == workflow
        and result.get("tenant_id") == tenant_id
        and isinstance(rows, list)
        and len(rows) <= limit
    ):
        raise HTTPException(503, "activation_queue_unverified")
    return {
        "tenant_id": tenant_id,
        "workflow": workflow,
        "authoritative": True,
        "read_only": True,
        "items": [_project(row, actor, review) for row in rows],
    }


# ────────────────────────────────────────────────────────────────────────────
# Read-side guards for decision data. Never write grants or issue an action here.
# ────────────────────────────────────────────────────────────────────────────


def issuance_replay(conn, user, req, scope):
    """Check the original caller now and again after a competing command finishes."""
    from api.recommendations_hub import read_field_inputs

    def check_legacy_farm():
        if (
            not scope.farm_id
            and req.farm_id
            and not allowed_on_server_farm(user, Permission.RECOMMENDATION_REQUEST, req.farm_id)
        ):
            raise HTTPException(403, "farm_access_denied")

    async def checked_replay(cached):
        # The unique insert may have waited for another transaction.
        # Re-read authorization and the field after that wait, before disclosure.
        current = await read_field_inputs(
            conn, user, req.field_id, permission=Permission.RECOMMENDATION_REQUEST
        )
        if current.scope != scope:
            raise HTTPException(409, "field_context_changed")
        check_legacy_farm()
        return cached

    check_legacy_farm()
    return checked_replay


async def specialist_proposals(conn, actor, field_id, load):
    from api.routers.rbac import load_specialties

    tenant_id = actor.tenant_id
    if str(actor.user_id).startswith("service:"):
        raise HTTPException(401, "field_actor_required")
    await require_server_farm_scope(conn, actor, refresh=True)
    farm = await conn.fetchval(
        "SELECT farm_id FROM fields WHERE tenant_id=$1::uuid AND field_id=$2",
        str(tenant_id),
        field_id,
    )
    if not farm or not allowed_on_server_farm(actor, Permission.FIELD_VIEW, farm):
        raise HTTPException(404, "field_not_found")
    # ADR-0052: ownership alone grants no specialty. Never use a prior JWT claim.
    held = await load_specialties(conn, actor)
    if not holds_specialty(held, "irrigation"):
        return review.review_envelope(
            tenant_id=tenant_id,
            field_id=field_id,
            enabled=True,
            reason_codes=["irrigation_specialty_required"],
        )
    result = await load(conn, tenant_id=tenant_id, field_id=field_id)
    return {**result, "verified_specialty": "irrigation"}


async def calibration_response(user, result, *, model_id, feature_set_id, summary_only):
    """Project a verified service response after existing farm filters."""
    proven = (
        result.get("authoritative") is True
        and result.get("persisted") is True
        and result.get("read_only") is True
        and result.get("model_id") == model_id
        and result.get("feature_set_id") == feature_set_id
        and isinstance(result.get("items"), list)
    )
    if not proven:
        raise HTTPException(
            status_code=503,
            detail="decision-service did not prove an authoritative calibration dataset",
        )
    if summary_only:
        # Validate the owner response before projecting anything for a browser.
        items = result["items"]
        if (
            not user.tenant_id
            or result.get("tenant_id") != str(user.tenant_id)
            or type(result.get("count")) is not int
            or result["count"] != len(items)
            or not all(isinstance(row, dict) for row in items)
        ):
            raise HTTPException(503, "calibration_summary_unverified")
        count = len(items)
        if getattr(user.role, "value", user.role) != "owner" and items:
            # Even before RLS enforcement is enabled, limit summaries to current grants.
            fields = sorted(
                {row["field_id"] for row in items if isinstance(row.get("field_id"), str)}
            )
            async with tenant_connection(user) as conn:
                await farm_scope.require_server_farm_scope(conn, user, refresh=True)
                allowed = await conn.fetch(
                    """SELECT field_id FROM fields WHERE tenant_id=$1::uuid
                       AND field_id=ANY($2::text[]) AND farm_id=ANY($3::text[])""",
                    str(user.tenant_id),
                    fields,
                    sorted(farm_restriction(user) or ()),
                )
            seen = {row["field_id"] for row in allowed}
            count = sum(
                isinstance(item.get("field_id"), str) and item["field_id"] in seen for item in items
            )
        return {
            "tenant_id": str(user.tenant_id),
            "model_id": model_id,
            "feature_set_id": feature_set_id,
            "count": count,
            "authoritative": True,
            "persisted": True,
            "read_only": True,
            "summary_only": True,
            "scoped_only": count != len(items) or not result.get("dataset_fingerprint"),
        }
    return result
