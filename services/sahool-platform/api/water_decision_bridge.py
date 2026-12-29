"""Governed bridge from canonical water-ledger deficit to decision/execution lifecycle.

Default-off and fail-closed. A balance creates one deterministic candidate; one that moved on the
same day creates another, and only the newest of a field's day may lead to water, once. Optional
policy auto-approval can continue through review and an execution plan, but only when explicitly
enabled and a concrete target device/task is configured.

W2-04 (owner decision 2026-11-16): the bridge stops at an approved plan. It never authorises
dispatch and never requests execution: it returns ``awaiting_human_authorization`` with the
decision, review and plan ids, and a human authoriser (an identity other than the policy actor
that reviewed) authorises through decision-service's existing
``POST /v1/execution-plans/{id}/authorize-dispatch`` and then requests execution through
``POST /v1/dispatch-authorizations/{id}/execute``. One actor reviewing and authorising is what
decision-service refuses under separation of duties
(``DECISION_REQUIRE_SEPARATION_OF_DUTIES``, on by default in production).

A proposal keeps the version of the ledger row it was read from (``shared/water_ledger_version``).
``checked_ledger_version`` compares it with the row before the depth is requested, and
``ledger_opening_blocker`` again before the valve opens. Only that decision is refused, by name: the
owner refused a hold on all of them (W2-04).
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import re
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo

from shared import water_ledger_version as ledger_versions
from shared.security.decision_service_auth import (
    DecisionServiceAuthUnavailable,
    decision_service_auth_headers,
)

logger = logging.getLogger(__name__)


def _bool(name: str, default: bool = False) -> bool:
    return os.getenv(name, str(default)).strip().lower() in {"1", "true", "yes", "on"}


def _stable(prefix: str, *parts: object, size: int = 24) -> str:
    raw = "|".join(str(p) for p in parts)
    return prefix + hashlib.sha256(raw.encode()).hexdigest()[:size]


def bridge_enabled() -> bool:
    return _bool("WATER_DEFICIT_DECISION_BRIDGE_ENABLED", False)


def water_ledger_identity_startup_error() -> str | None:
    """CT-03 (تدقيق الحاويات V21): هويّة الخدمة إلزاميّة للعامل في الإنتاج متى فُعّل الجسر.

    متى فُعّل ``WATER_DEFICIT_DECISION_BRIDGE_ENABLED`` يدفع عامل دفتر المياه مرشّحات
    قرار إلى decision-service مُصادَقاً عليها بـ``Bearer``/``DECISION_SERVICE_TOKEN``.
    بلا التوكن يرفض decision-service (401) ويظلّ العامل يطرق الباب بلا هويّة. في الإنتاج
    (``SAHOOL_ENV=production``) نرفض الإقلاع رفضاً صارماً كي لا يحاول عاملٌ مجهول الهويّة
    دفع مرشّحات قرار محكومة أصلاً. التطوير (أو الجسر مُعطَّل) يبقى قابلاً للتشغيل. علَمٌ
    صريح ``WATER_LEDGER_REQUIRE_IDENTITY`` يُسلّح الفحص خارج الإنتاج. يعيد رسالة الرفض
    أو ``None`` عند الرضا — ولا يطبع قيمة التوكن أبداً، بل غيابه فقط.
    """
    require = os.getenv("WATER_LEDGER_REQUIRE_IDENTITY", "").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }
    if not bridge_enabled():
        return None
    try:
        decision_service_auth_headers(required=require)
    except DecisionServiceAuthUnavailable:
        pass
    else:
        return None
    return (
        "DECISION_SERVICE_TOKEN is required when the water-deficit decision bridge is enabled in "
        "production (or when WATER_LEDGER_REQUIRE_IDENTITY / DECISION_REQUIRE_AUTH_TOKEN is set) "
        "but is unavailable — refusing to "
        "start an unidentified water-ledger worker that would push governed decision candidates "
        "to decision-service. Configure the decision-service bearer before deployment."
    )


def auto_execution_enabled() -> bool:
    """``WATER_DEFICIT_AUTO_EXECUTION_ENABLED`` (name kept, env contract unchanged).

    W2-04: since the owner decision of 2026-11-16 the flag means *auto-plan only*: policy
    approval of the candidate plus an execution plan, then a stop at
    ``awaiting_human_authorization``. It never makes the bridge authorise or request execution.
    """
    return _bool("WATER_DEFICIT_AUTO_EXECUTION_ENABLED", False)


#: W2-04: the state the bridge ends in once the plan exists. Authorisation and the execution
#: request belong to a human through decision-service's existing routes.
AWAITING_HUMAN_AUTHORIZATION = "awaiting_human_authorization"


def deficit_threshold_mm() -> float:
    try:
        return max(0.0, float(os.getenv("WATER_DEFICIT_DECISION_THRESHOLD_MM", "10")))
    except ValueError:
        return 10.0


def entry_applied_water_status(entry: dict[str, Any]) -> str | None:
    """حالةُ الماء المضاف كما يُعلِنها القيد — ``None`` حين لا يُعلِنها (لا تُفترَض).

    ``UNRECORDED-IRRIGATION-READ-AS-ZERO-APPLIED-WATER-01``: القيدُ يقول صراحةً إن كان
    حدُّ الريّ في الميزان مقيساً. قيدٌ أقدم بلا المفتاح تُشتقّ حالتُه من ``notes`` إن
    حملها؛ وقيدٌ بلا هذا ولا ذاك **لا يُقرأ «مُسجَّلاً»** — الغيابُ لا يصير قياساً.
    """
    status = entry.get("applied_water_status")
    if isinstance(status, str) and status:
        return status
    notes = entry.get("notes")
    if isinstance(notes, (list, tuple)):
        from api.water_ledger_auto import applied_water_status

        return applied_water_status(notes)
    return None


def applied_water_is_recorded(entry: dict[str, Any]) -> bool:
    from api.water_ledger_auto import APPLIED_WATER_RECORDED

    return entry_applied_water_status(entry) == APPLIED_WATER_RECORDED


def build_candidate(
    *,
    tenant_id: str,
    field_id: str,
    season_id: str | None,
    ledger_date: date,
    entry: dict[str, Any],
    policy_version: str,
    after: str | None = None,
    pumping_profile: dict[str, Any] | None = None,
) -> tuple[str, str, dict[str, Any]]:
    """The candidate of this row. Its ids are of the row's version: a balance that moved is another
    proposal. ``after``: the decision it follows, when one was already made for the day."""
    day = ledger_date.isoformat()
    status = entry_applied_water_status(entry) or "undeclared"
    version = ledger_versions.ledger_version(
        tenant_id=tenant_id,
        field_id=field_id,
        ledger_date=day,
        applied_water_status=status,
        row=entry,
    )
    recommended = ledger_versions.safe_ledger_depth(version)
    identity = (tenant_id, field_id, day, policy_version, version["digest"], after or "")
    proposal = None
    if pumping_profile is not None:
        proposal = pumping_proposal(version, season_id, pumping_profile)
        snapshot = json.dumps(proposal, sort_keys=True, separators=(",", ":"), allow_nan=False)
        identity = (*identity, season_id or "", snapshot)
    lineage = _stable(ledger_versions.LINEAGE_PREFIX, *identity)
    decision_id = _stable(ledger_versions.DECISION_ID_PREFIX, *identity)
    payload = {
        "decision_id": decision_id,
        "field_id": field_id,
        "season_id": season_id,
        "decision_type": ledger_versions.DECISION_TYPE,
        "stage": "candidate",
        "confidence": entry.get("confidence"),
        "created_by": "water-ledger-governed-bridge",
        "decision_value": {
            "candidate_lineage_id": lineage,
            "policy_version": policy_version,
            "source_type": ledger_versions.SOURCE_TYPE,
            "source_id": f"{field_id}:{day}",
            "ledger_date": day,
            ledger_versions.KEY: version,
            "deficit_mm": entry.get("deficit_mm"),
            "depletion_mm": entry.get("depletion_mm"),
            "taw_mm": entry.get("taw_mm"),
            "raw_mm": entry.get("raw_mm"),
            "recommended_irrigation_mm": recommended,
            # عجزٌ بُنِي على ريٍّ مجهول (لا صفَّ، أو حجمٌ غائب) هو **حدٌّ أعلى** للحاجة لا
            # قياسُها: يُسمّى للمراجِع ولا يُعتمَد آليّاً. ``undeclared`` = القيد لم يُعلِن.
            "applied_water_status": status,
            "data_quality_flags": list(entry.get("notes") or []),
            "requires_human_review": (
                recommended is None
                or not auto_execution_enabled()
                or not applied_water_is_recorded(entry)
            ),
        },
    }
    if proposal is not None:
        payload["decision_value"]["pumping_proposal"] = proposal
        payload["decision_value"]["requires_human_review"] = True
    return decision_id, lineage, payload


def _ledger_features(field_id: str, ledger_date: date, entry: dict[str, Any]) -> list[dict]:
    """The ledger's own values for the composed context: a derived daily balance, never a
    measurement (``accepted_with_warning``); an absent value is simply not stated."""
    ref = {
        "source_snapshot_id": f"water_ledger:{field_id}:{ledger_date.isoformat()}",
        "formula_version": "water_ledger.daily_balance",
        "temporal_scope": f"ledger_date:{ledger_date.isoformat()}",
        "unit": "mm",
    }
    return [
        {
            "group": "irrigation",
            "name": "root_zone_depletion_mm",
            "value": entry.get("depletion_mm"),
            **ref,
        },
        {"group": "irrigation", "name": "deficit_mm", "value": entry.get("deficit_mm"), **ref},
        {"group": "soil", "name": "total_available_water_mm", "value": entry.get("taw_mm"), **ref},
        {
            "group": "soil",
            "name": "readily_available_water_mm",
            "value": entry.get("raw_mm"),
            **ref,
        },
    ]


# ── the day's earlier proposal ──────────────────────────────────────────────────────────────
_LAST_PROPOSAL_SQL = """
SELECT payload ->> 'decision_id' AS decision_id, payload ->> 'policy_version' AS policy_version,
       payload -> 'ledger_version' AS version, occurred_at
  FROM events
 WHERE tenant_id = $1::uuid AND entity_type = 'field' AND entity_id = $2
   AND event_type = 'decision.water_deficit'
   AND payload ->> 'ledger_date' = $3 AND payload ? 'ledger_version'
 ORDER BY occurred_at DESC LIMIT 1
"""


async def last_proposal(
    conn: Any, *, tenant_id: str, field_id: str, ledger_date: date
) -> dict[str, Any] | None:
    """The day's newest proposal, and whether a person stated the field's water since.

    Such a statement stops the proposal for good (``field_water_stated_since``), even when it left
    the balance as it was, so the same balance has to be proposed again after it.
    """
    from api.irrigation_automatic_reservation import field_water_changed_since

    row = await conn.fetchrow(_LAST_PROPOSAL_SQL, tenant_id, field_id, ledger_date.isoformat())
    version = ledger_versions.readable_version(_json_object(row["version"])) if row else None
    if version is None:
        return None
    since = await field_water_changed_since(
        conn, tenant_id=tenant_id, field_id=field_id, since=row["occurred_at"]
    )
    return {
        "decision_id": row["decision_id"],
        "policy_version": row["policy_version"],
        "ledger_version": version,
        "stated_since": since == "field_water_stated_since",
    }


def _json_object(value: Any) -> Any:
    if not isinstance(value, str):
        return value
    try:
        return json.loads(value)
    except ValueError:
        return None


# ── is the row still the one the depth was read from? ───────────────────────────────────────
VERSION_MISSING = "water_ledger_version_missing"
ROW_NOT_FOUND = "water_ledger_row_not_found"
ROW_CHANGED = "water_ledger_row_changed"
DAY_HELD = "water_ledger_day_held"
LATER_BALANCE = "water_ledger_later_balance"
LATER_DAY_OPEN = "water_ledger_later_day_open"
AHEAD_BALANCE = "water_ledger_balance_ahead"
AHEAD_WATER = "water_ledger_water_ahead"
ROW_UNREADABLE = "water_ledger_row_unreadable"

# An earlier attempt that got no answer may hold water: its request may exist, so nothing gives that
# water back before the plan's window has closed.
_THIS_ATTEMPT_AR = (
    "هذه المحاولة لم تحجز ماءً ولم ترسل أمراً."
    " وإن حجزت محاولةٌ سابقة ماءً فإنّه يبقى محجوزاً حتى يثبت أنّها لم ترسل شيئاً."
)
#: The same after water was held: decision-service refused what the check had just let through.
_AFTER_HOLDING_AR = (
    "هذه المحاولة لم ترسل أمراً. وما حجزته من ماءٍ يُعاد الآن،"
    " أو بعد نافذة الخطّة إن تعذّرت إعادته، ما لم تعتمد عليه محاولةٌ أخرى."
)
_NEXT_PROPOSAL_AR = "انتظِر الاقتراح التالي وراجِعه من جديد."
_REFUSED_AR = {
    VERSION_MISSING: "هذا القرار لا يحمل نسخة قيد دفتر الماء الذي بُني عليه، فلا يمكن التحقّق منه.",
    ROW_NOT_FOUND: "قيد دفتر الماء الذي بُني عليه هذا القرار لم يعُد موجوداً لهذا الحقل.",
    ROW_CHANGED: "تغيّر رصيد الماء في الدفتر بعد هذا الاقتراح، فلم تعُد كمّيّته صحيحة.",
    DAY_HELD: "رصيد الماء في الدفتر موقوف لأنّه قد لا يكون كاملاً، فلا يُنفَّذ قرارٌ مبنيّ عليه.",
    LATER_BALANCE: "في الدفتر رصيدٌ ليومٍ لاحق لا يؤكِّد أنّ الحقل يحتاج هذه الكمّيّة.",
    LATER_DAY_OPEN: ("في الدفتر يومٌ أحدث بلا رصيد، فلا يُعرف هل ما زال الحقل يحتاج هذه الكمّيّة."),
    AHEAD_BALANCE: (
        "في الدفتر رصيدٌ مكتوب بتاريخٍ لم يأتِ بعد، ولا يؤكِّد أنّ الحقل يحتاج هذه الكمّيّة."
        " إن كان تاريخه خطأً فامسح ذلك القيد، فهو يوقف كلّ اقتراحٍ لهذا الحقل."
    ),
    AHEAD_WATER: (
        "سجَّل شخصٌ في الدفتر ريّاً أو مطراً لليوم التالي بلا رصيد، فلا يُعرف هل ما زال الحقل يحتاج"
        " هذه الكمّيّة. أدخِل رصيد ذلك اليوم، أو اجعل الرقم صفراً إن كان خطأً."
    ),
    ROW_UNREADABLE: "في قيد دفتر الماء الذي بُني عليه هذا القرار قيمةٌ ليست رقماً. صحِّح القيد.",
    ledger_versions.PLAN_DEPTH_UNPROVEN: (
        "خطّة الريّ لا تحمل حداً رقمياً صحيحاً، أو أنّ أرقام دفتر الماء ناقصة أو غير متّسقة."
    ),
    ledger_versions.PLAN_DEPTH_EXCEEDS_DEFICIT: (
        "حدّ الريّ في الخطّة أكبر من العجز الذي أثبته دفتر الماء."
    ),
    ledger_versions.SUPERSEDED: (
        "صدر اقتراحٌ أحدث لهذا الحقل في اليوم نفسه، فلا يُنفَّذ هذا. راجِع الأحدث."
        " وإن كان مرفوضاً فهذا يبقى موقوفاً، وقد لا يصدر اقتراحٌ آخر لهذا اليوم."
    ),
    ledger_versions.STOP_SAYS_MORE: (
        "مهمّة الإيقاف تحمل أمرَ فتحٍ أو نصّاً أو كمّيّة، ولا يُعرف أنّها إيقافٌ فقط."
        " أعِد إرسالها بأمر الإيقاف وحده فتمضي فوراً."
    ),
    ledger_versions.DAY_REQUESTED: "نُفِّذ أو طُلب تنفيذ اقتراحٍ آخر لهذا الحقل في اليوم نفسه.",
    "field_irrigated_by_hand_since": "رُوي الحقل يدويّاً أو بدأ ريّه بعد هذا الاقتراح.",
    "field_valve_opened_by_another_command": "فُتح صمّام الحقل بأمرٍ آخر بعد هذا الاقتراح.",
    "field_water_stated_since": "أدخل شخصٌ رصيد الحقل أو ماءه بعد هذا الاقتراح أو قبله بلحظات.",
    "field_rained_since": "نزل على الحقل مطرٌ مؤثّر بعد هذا الاقتراح.",
}
_COULD_NOT_LOOK_AR = (
    "تعذّر الآن التحقّق من قيد دفتر الماء الذي بُني عليه هذا القرار. هذا لا يعني أنّه لم يتغيّر."
    f" {_THIS_ATTEMPT_AR} أعِد المحاولة بعد قليل."
)
#: Said of the day's other proposals. None promises another one: a balance that stands still is not
#: proposed again, whatever a person made of the newest proposal.
_OF_THE_DAY = {ledger_versions.SUPERSEDED, ledger_versions.DAY_REQUESTED}
#: The next proposal would meet the same refusal, so waiting for it is no advice either.
_NOT_FOR_THE_NEXT = _OF_THE_DAY | {AHEAD_BALANCE, AHEAD_WATER, ledger_versions.STOP_SAYS_MORE}


def _refusal(code: str, *, attempt: str = _THIS_ATTEMPT_AR, **facts: Any) -> Exception:
    from api.irrigation_automatic_reservation import AutomaticReservationRefused

    if code == ledger_versions.CHECK_UNAVAILABLE:
        return AutomaticReservationRefused(code, 503, to_do={"message_ar": _COULD_NOT_LOOK_AR})
    words = [_REFUSED_AR.get(code, "تغيّر ماء الحقل بعد هذا الاقتراح."), attempt]
    if code not in _NOT_FOR_THE_NEXT:
        words.append(_NEXT_PROPOSAL_AR)
    return AutomaticReservationRefused(code, to_do={"message_ar": " ".join(words), **facts})


def refused_meanwhile(answer: Any) -> Any:
    """decision-service's refusal of what changed in the day after the check, with its words for a
    person; any other answer as it is."""
    from fastapi import HTTPException

    from api.irrigation_automatic_reservation import refusal_reason

    code = refusal_reason(answer.detail)
    if answer.status_code != 409 or code not in _OF_THE_DAY:
        return answer
    return HTTPException(409, _refusal(code, attempt=_AFTER_HOLDING_AR).detail)


async def _require_current_row(
    conn: Any,
    *,
    tenant_id: str,
    authorization_id: str,
    plan: dict[str, Any],
    device_id: str,
    now: datetime,
) -> str:
    """The digest of the plan's ledger version, when the ledger still says it.

    Raises ``AutomaticReservationRefused`` with the name of what is no longer so. The field's ledger
    is locked: a correction being written is waited for. What a person stated, irrigated or opened
    since the decision is asked of the rule every sealed run already obeys (ADR-0060).
    """
    from api.irrigation_automatic_reservation import (
        AutomaticReservationRefused,
        FieldWaterAlreadyHeld,
        automatic_reservation_enabled,
        refuse_changed_field_water,
    )
    from api.water_ledger_auto import (
        LEDGER_CHAIN_WINDOW,
        applied_water_hold,
        ledger_chain_applied_water_status,
    )
    from api.water_ledger_compute import ledger_timezone, lock_field_ledger
    from api.water_ledger_inputs import SAME_BALANCE_MM

    field_id = plan["field_id"]
    version = ledger_versions.readable_version(plan[ledger_versions.KEY])
    figures = version["figures"] if version else {}
    if (figures.get("tenant_id"), figures.get("field_id")) != (tenant_id, field_id):
        raise _refusal(VERSION_MISSING, field_id=field_id)
    day = date.fromisoformat(figures["ledger_date"])
    facts = {"field_id": field_id, "ledger_date": figures["ledger_date"]}
    if depth_refusal := ledger_versions.plan_depth_refusal(version, plan.get("constraints")):
        raise _refusal(depth_refusal, **facts)
    await lock_field_ledger(conn, field_id)
    rows = await conn.fetch(
        "SELECT ledger_date, depletion_mm, deficit_mm, taw_mm, raw_mm, confidence, decision"
        " FROM water_ledger WHERE tenant_id = $1::uuid AND field_id = $2 AND ledger_date <= $3"
        " ORDER BY ledger_date DESC LIMIT $4",
        tenant_id,
        field_id,
        day,
        LEDGER_CHAIN_WINDOW,
    )
    if not rows or rows[0]["ledger_date"] != day:
        raise _refusal(ROW_NOT_FOUND, **facts)
    try:
        current = ledger_versions.ledger_version(
            tenant_id=tenant_id,
            field_id=field_id,
            ledger_date=figures["ledger_date"],
            applied_water_status=ledger_chain_applied_water_status(rows) or "undeclared",
            row=rows[0],
        )
    except ValueError as exc:
        raise _refusal(ROW_UNREADABLE, **facts) from exc
    # Water missing from the balance also changes its status; the hold says which water it is.
    hold = await applied_water_hold(conn, field_id, None)
    if hold is not None and ledger_versions.same_depths(
        version, current, tolerance_mm=SAME_BALANCE_MM
    ):
        raise _refusal(DAY_HELD, **facts, applied_water_hold=hold)
    if not ledger_versions.same_balance(version, current, tolerance_mm=SAME_BALANCE_MM):
        raise _refusal(ROW_CHANGED, **facts)
    # The newest day that has begun says what the field needs now: without a balance (cleared, or not
    # yet computed) the need is unknown. A balance written for a day still ahead can only refuse; it
    # never stands in for the day that has begun. So does water stated for tomorrow, the latest day
    # an entry may have: no balance holds it yet.
    today = now.astimezone(ZoneInfo(ledger_timezone())).date()
    newer = await conn.fetch(
        "SELECT ledger_date, depletion_mm, deficit_mm, raw_mm FROM water_ledger"
        " WHERE tenant_id = $1::uuid AND field_id = $2 AND ledger_date > $3"
        " AND ((ledger_date > $4 AND depletion_mm IS NOT NULL)"
        "  OR (ledger_date = $4::date + 1 AND (irrigation_mm > 0 OR rain_mm > 0))"
        "  OR ledger_date = (SELECT max(ledger_date) FROM water_ledger"
        "   WHERE tenant_id = $1::uuid AND field_id = $2 AND ledger_date BETWEEN $3 AND $4))"
        " ORDER BY ledger_date",
        tenant_id,
        field_id,
        day,
        today,
    )
    for later in newer:
        said = {**facts, "later_date": later["ledger_date"].isoformat()}
        ahead = later["ledger_date"] > today
        if later["depletion_mm"] is None:
            raise _refusal(AHEAD_WATER if ahead else LATER_DAY_OPEN, **said)
        # Both what the day says it lacks and what its balance shows: an entry can state a deficit
        # that its own depletion does not have.
        raw = figures["raw_mm"] if later["raw_mm"] is None else later["raw_mm"]
        lacks = (later["deficit_mm"], None if raw is None else later["depletion_mm"] - raw)
        wanted = (figures["deficit_mm"] or 0) - SAME_BALANCE_MM
        # NaN confirms nothing either.
        if not all(mm is not None and mm >= wanted for mm in lacks):
            raise _refusal(AHEAD_BALANCE if ahead else LATER_BALANCE, **said)
    # decision-service asks this once more when it writes the request, with the field locked.
    if of_the_day := ledger_versions.day_refusal(plan[ledger_versions.DAY_KEY]):
        raise _refusal(of_the_day, **facts)
    try:
        await refuse_changed_field_water(
            conn,
            tenant_id=tenant_id,
            dispatch_authorization_id=authorization_id,
            plan=plan,
            device_id=device_id,
            now=now,
        )
    except FieldWaterAlreadyHeld:
        # The reservation asks the same next, and first returns water that was never sent.
        if not automatic_reservation_enabled():
            raise
    except AutomaticReservationRefused as exc:
        if isinstance(exc.detail, dict) or exc.status_code != 409:
            raise
        raise _refusal(str(exc), **facts) from exc
    return version["digest"]


async def _ledger_plan(
    execution_plan_id: str, *, tenant_id: str, opened_under: str | None = None
) -> dict[str, Any] | None:
    """The plan of a ledger proposal, as decision-service holds it; ``None`` for any other plan.

    ``opened_under``: the authorization an opening names. A plan that is not its plan says nothing
    about whose opening that is."""
    from api.decision_service_client import get_execution_plan_state

    plan = await get_execution_plan_state(execution_plan_id, tenant_id=tenant_id)
    decision_id = str(plan.get("decision_id") or "")
    if decision_id.startswith(ledger_versions.DECISION_ID_PREFIX) or plan.get(
        ledger_versions.DAY_KEY
    ):
        needed = {ledger_versions.KEY, ledger_versions.DAY_KEY, "field_id", "decided_at"}
        if not needed <= set(plan) or plan[ledger_versions.DAY_KEY] is None:
            raise _refusal(ledger_versions.CHECK_UNAVAILABLE)  # an older decision-service
        return plan
    if not decision_id or opened_under not in (None, plan.get("dispatch_authorization_id")):
        raise _refusal(ledger_versions.CHECK_UNAVAILABLE)
    return None


async def checked_ledger_version(
    dispatch_authorization_id: str, request: dict[str, Any], *, user: Any
) -> str | None:
    """What the platform may vouch for when it asks for this execution; ``None`` for a request that
    needs no such word: another decision's, one that only closes, a person sent to stop under a plan
    to stop, or one that exists already.

    Asked before any water is held. A refusal is an ``HTTPException`` with its name and its words;
    "could not look" is one of its own (503), never "unchanged".
    """
    if not str(request.get("decision_id") or "").startswith(ledger_versions.DECISION_ID_PREFIX):
        return None
    import asyncpg
    from fastapi import HTTPException

    from api.decision_service_client import can_sign_ledger_version
    from api.irrigation_automatic_reservation import AutomaticReservationRefused, may_open_water
    from api.platform_runtime import tenant_connection
    from shared.actuation_killswitch import (
        command_layers,
        is_safe_direction,
        sends_a_person_to_stop,
    )

    # A task is read by a person, whole: a command named close says nothing of the rest of it.
    if request.get("target_type") == "equipment" and not may_open_water(
        request.get("command_payload")
    ):
        return None
    tenant_id = str(user.tenant_id)
    unavailable = _refusal(ledger_versions.CHECK_UNAVAILABLE)
    try:
        plan = await _ledger_plan(request["execution_plan_id"], tenant_id=tenant_id)
        if (
            plan is None
            or (plan["dispatch_authorization_id"], plan["decision_id"])
            != (dispatch_authorization_id, request["decision_id"])
            or plan["execution_request"]
        ):
            return None  # not this plan's, or it exists: the owner refuses or replays
        if sends_a_person_to_stop(
            plan.get("operation_type"),
            plan.get("target_zone_ids"),
            request.get("target_type"),
            command_layers(request.get("command_payload")),
        ):
            return None
        if request.get("target_type") == "task" and is_safe_direction(plan.get("operation_type")):
            raise _refusal(ledger_versions.STOP_SAYS_MORE)
        if not can_sign_ledger_version():
            raise unavailable
        async with tenant_connection(user) as conn:
            return await _require_current_row(
                conn,
                tenant_id=tenant_id,
                authorization_id=dispatch_authorization_id,
                plan=plan,
                device_id=str(request["target_id"]),
                now=datetime.now(UTC),
            )
    except AutomaticReservationRefused as exc:
        raise HTTPException(exc.status_code, exc.detail) from exc
    except (asyncpg.PostgresError, asyncpg.InterfaceError, OSError, TimeoutError) as exc:
        logger.exception("the ledger row of a proposal could not be read")
        raise HTTPException(unavailable.status_code, unavailable.detail) from exc
    except HTTPException as exc:
        if exc.status_code == 404:  # as every other caller who may not see the plan is told
            raise HTTPException(404, {"detail": "dispatch authorization not found"}) from exc
        raise HTTPException(unavailable.status_code, unavailable.detail) from exc


async def ledger_opening_blocker(
    *,
    actor: Any,
    field_id: str,
    device_id: str,
    dispatch_authorization_id: str | None,
    execution_plan_id: str | None,
) -> str | None:
    """Before the valve opens: the same question once more, for the time since the request.

    Whose opening it is, only decision-service's records say: the plan the actuator claimed, its
    authorization and its decision. ``None``: it may open, or the plan is of another decision.
    ``HTTPException`` (503) when nobody can tell; the actuator then asks again and the request waits.
    """
    from fastapi import HTTPException

    from api.irrigation_automatic_reservation import AutomaticReservationRefused
    from api.platform_runtime import tenant_connection

    tenant_id = str(actor.tenant_id)
    try:
        if not (dispatch_authorization_id and execution_plan_id):
            raise _refusal(ledger_versions.CHECK_UNAVAILABLE)
        plan = await _ledger_plan(
            execution_plan_id, tenant_id=tenant_id, opened_under=dispatch_authorization_id
        )
        if plan is None:
            return None
        if (plan["field_id"], plan["dispatch_authorization_id"]) != (
            field_id,
            dispatch_authorization_id,
        ):
            return ledger_versions.NOT_CURRENT
        async with tenant_connection(actor, read_only=True) as conn:
            await _require_current_row(
                conn,
                tenant_id=tenant_id,
                authorization_id=dispatch_authorization_id,
                plan=plan,
                device_id=device_id,
                now=datetime.now(UTC),
            )
    except HTTPException as exc:
        raise HTTPException(503, "water_preopen_unavailable") from exc
    except AutomaticReservationRefused as exc:
        if exc.status_code != 409:
            raise HTTPException(503, "water_preopen_unavailable") from exc
        logger.warning("opening of a ledger proposal refused: field=%s why=%s", field_id, exc)
        return ledger_versions.NOT_CURRENT
    return None


async def process_water_deficit(
    *,
    tenant_id: str,
    field_id: str,
    season_id: str | None,
    ledger_date: date,
    entry: dict[str, Any],
    crop: str | None = None,
    cultivar_id: str | None = None,
    previous: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """``previous``: the day's newest proposal (:func:`last_proposal`). The same balance is not
    proposed twice, unless a person stated the field's water after it; one that moved is."""
    if not bridge_enabled():
        return {"status": "disabled"}
    deficit = entry.get("deficit_mm")
    if deficit is None:
        return {"status": "below_threshold"}
    if isinstance(deficit, (int, float)) and not isinstance(deficit, bool):
        if 0 <= deficit < deficit_threshold_mm():
            return {"status": "below_threshold"}

    from api.decision_service_client import (
        create_execution_plan,
        governed_candidate_lineage,
        review_decision,
        submit_governed_candidate,
    )

    policy = os.getenv("WATER_DEFICIT_POLICY_VERSION", "water-deficit.v1")
    try:
        decision_id, lineage, candidate = build_candidate(
            tenant_id=tenant_id,
            field_id=field_id,
            season_id=season_id,
            ledger_date=ledger_date,
            entry=entry,
            policy_version=policy,
            after=previous["decision_id"] if previous else None,
        )
    except ValueError:  # a figure that is no number: this field waits, the others go on
        logger.exception("the ledger row could not be proposed from: field=%s", field_id)
        return {"status": f"blocked:{ROW_UNREADABLE}"}
    version = candidate["decision_value"][ledger_versions.KEY]
    recommended = candidate["decision_value"]["recommended_irrigation_mm"]
    if recommended is not None and recommended < deficit_threshold_mm():
        return {"status": "below_threshold"}
    if previous and previous["policy_version"] == policy and not previous["stated_since"]:
        from api.water_ledger_inputs import SAME_BALANCE_MM

        if ledger_versions.same_balance(
            previous["ledger_version"], version, tolerance_mm=SAME_BALANCE_MM
        ):
            return {"status": "already_proposed", "decision_id": previous["decision_id"]}
    # W2-02 (decision-2): the candidate carries its AC-1 lineage, or the bridge names the gap
    # (blocked:lineage_missing) instead of meeting decision-service's 422.
    binding = await governed_candidate_lineage(
        tenant_id=tenant_id,
        field_id=field_id,
        season_id=season_id,
        crop=crop,
        cultivar_id=cultivar_id,
        producer="water-ledger-governed-bridge",
        features=_ledger_features(field_id, ledger_date, entry),
    )
    submitted = await submit_governed_candidate(candidate, binding, tenant_id=tenant_id)
    if submitted["status"] != "recorded":
        return {**submitted, "decision_id": decision_id, "candidate_lineage_id": lineage}
    recorded = submitted["record"]
    if not recorded.get("persisted") or not recorded.get("authoritative"):
        return {"status": "candidate_not_authoritative", "decision_id": decision_id}

    result: dict[str, Any] = {
        "status": "candidate_created",
        "decision_id": decision_id,
        "candidate_lineage_id": lineage,
        "applied_water_status": candidate["decision_value"]["applied_water_status"],
        "policy_version": policy,
        ledger_versions.KEY: version,
        "recommended_irrigation_mm": recommended,
    }
    if not auto_execution_enabled():
        return result
    if not applied_water_is_recorded(entry):
        # UNRECORDED-IRRIGATION-READ-AS-ZERO-APPLIED-WATER-01: الاعتمادُ الآليّ يصرف ماءً
        # بمقدار ``deficit_mm`` — وهو هنا مبنيٌّ على ريٍّ **قُرِئ صفراً لأنّه مجهول**
        # (مزرعةٌ تروي من بئرٍ ولا تسجّل). فالمرشّحُ يبقى للمراجِع البشريّ ولا يُنفَّذ آليّاً.
        # القرارُ المحافظ إلى أن يُعلَن مصدرُ الماء لكلّ حقلٍ وموسم (شرطُ إغلاق الفجوة).
        return {**result, "status": "held_for_review_applied_water_unknown"}
    if recommended is None:
        return {**result, "status": "held_for_review_ledger_depth_unproven"}

    target_id = os.getenv("WATER_DEFICIT_EXECUTION_TARGET_ID", "").strip()
    target_type = os.getenv("WATER_DEFICIT_EXECUTION_TARGET_TYPE", "equipment").strip()
    if not target_id or target_type not in {"equipment", "task"}:
        return {**result, "status": "awaiting_target_configuration"}

    actor = os.getenv("WATER_DEFICIT_POLICY_ACTOR", "water-deficit-policy")
    review = await review_decision(
        decision_id,
        {
            "action": "approve",
            "reason": "approved by explicit water-deficit automation policy",
            "expected_state": "pending_approval",
            "candidate_lineage_id": lineage,
            # The automation approves the version decision-service stored and reported — not a
            # digest computed here (035, IRRIGATION-APPROVAL-NOT-BOUND-TO-DECISION-VERSION-01).
            "decision_value_digest": recorded.get("decision_value_digest"),
            "idempotency_key": _stable("wtrrev_", decision_id),
            "policy_version": policy,
        },
        tenant_id=tenant_id,
        reviewed_by=actor,
    )
    review_id = review.get("review_id")
    if not review_id:
        return {**result, "status": "review_failed"}

    now = datetime.now(UTC)
    plan = await create_execution_plan(
        decision_id,
        {
            "review_id": review_id,
            "candidate_lineage_id": lineage,
            "operation_type": "irrigation",
            "planned_start": now.isoformat(),
            "planned_end": (now + timedelta(hours=2)).isoformat(),
            "target_zone_ids": [],
            "required_resources": [{"target_id": target_id}],
            "constraints": {"max_irrigation_mm": recommended},
            "safety_conditions": {"killswitch_required": True, "stale_telemetry_forbidden": True},
            "idempotency_key": _stable("wtrplan_", decision_id),
        },
        tenant_id=tenant_id,
        created_by=actor,
    )
    plan_id = plan.get("execution_plan_id")
    if not plan_id:
        return {**result, "status": "plan_failed", "review_id": review_id}

    # W2-04 (owner decision 2026-11-16): stop here. The policy actor reviewed, so it may not
    # authorise (decision-service refuses reviewer == authoriser under separation of duties);
    # authorisation and the execution request are a human's, through decision-service's
    # existing authorize-dispatch and execute routes. No authorisation or execution call is
    # made from this bridge.
    return {
        **result,
        "status": AWAITING_HUMAN_AUTHORIZATION,
        "review_id": review_id,
        "execution_plan_id": plan_id,
        "reviewed_by": actor,
        "execution_target": {"target_type": target_type, "target_id": target_id},
        "recommended_irrigation_mm": recommended,
    }


def _pumping_number(value: Any) -> float | None:
    if type(value) not in (int, float, Decimal):
        return None
    try:
        value = float(value)
    except (ValueError, OverflowError):
        return None
    return value if math.isfinite(value) and value >= 0 else None


def _pumping_label(value: Any) -> str | None:
    return value if isinstance(value, str) and value.strip() == value and value else None


def _pumping_energy(result: dict, profile: dict) -> None:
    from core.engines.water_cost import KWH_PER_M3_PER_M

    head = _pumping_number(profile.get("total_dynamic_head_m"))
    efficiency = _pumping_number(profile.get("wire_to_water_efficiency"))
    volume = result["gross_volume_m3"]
    if not head or not efficiency or efficiency > 1:
        return
    intensity = KWH_PER_M3_PER_M * head / efficiency
    energy = _pumping_number(volume * intensity)
    if not energy:
        return
    result.update(total_dynamic_head_m=head, wire_to_water_efficiency=efficiency, energy_kwh=energy)
    currency = _pumping_label(profile.get("currency"))
    tariff = _pumping_number(profile.get("tariff_per_kwh"))
    prior = _pumping_number(profile.get("season_pumped_m3"))
    if not currency or not currency.isascii() or not currency.isalpha() or len(currency) != 3:
        return
    if tariff is None or prior is None:
        return
    result.update(
        currency=currency.upper(),
        tariff_per_kwh=tariff,
        season_pumped_m3=prior,
        season_cost_after=_pumping_number((prior + volume) * intensity * tariff),
    )


def pumping_proposal(version: dict, season_id: str | None, profile: dict) -> dict:
    """Only the locked field reader supplies this profile outside isolated tests."""
    from shared.agronomy.numeric_validation import MIN_APPLICATION_EFFICIENCY
    from shared.agronomy.scheduled_depth import application_block

    net = ledger_versions.safe_ledger_depth(version)
    figures = version["figures"]
    blockers = []
    field_version = _pumping_label(profile.get("field_version"))
    calibration = _pumping_label(profile.get("calibration_id"))
    result = {
        "strategy": "stress_recovery",
        "review_only": True,
        "source": "fields.irrigation_efficiency_pct",
        "field_version": field_version,
        "calibration_id": calibration,
        "net_irrigation_mm": net,
        "gross_irrigation_mm": None,
        "gross_volume_m3": None,
        "reservation_m3": None,
        "energy_kwh": None,
        "season_cost_after": None,
        "blockers": blockers,
    }
    if not net or figures["applied_water_status"] != "recorded":
        blockers.append("ledger_need_unproven")
    if (
        not season_id
        or profile.get("season_id") != season_id
        or any(profile.get(key) != figures[key] for key in ("tenant_id", "field_id"))
    ):
        blockers.append("profile_scope_mismatch")
    if (
        not calibration
        or not field_version
        or profile.get("approved_field_version") != field_version
    ):
        blockers.append("calibration_not_current")
    if profile.get("maintenance_since_calibration") is not False:
        blockers.append("maintenance_clearance_missing")
    pct = _pumping_number(profile.get("efficiency_pct"))
    area = _pumping_number(profile.get("area_ha"))
    if not pct or not MIN_APPLICATION_EFFICIENCY * 100 <= pct <= 100:
        blockers.append("invalid_field_efficiency")
    if not area:
        blockers.append("invalid_area")
    if blockers:
        return result

    application = application_block(net, pct / 100, volumes_are_net=False)
    gross = application["gross_irrigation_mm"]
    # The schedule rounds gross depth to six places. Compare both caps to the
    # unrounded demand (10 m³ per mm·ha, efficiency expressed as a percentage).
    volume = _pumping_number(Decimal(str(net)) * Decimal(str(area)) * 1000 / Decimal(str(pct)))
    if not volume or not math.isfinite(gross):
        blockers.append("invalid_volume")
        return result
    result.update(application, area_ha=area, gross_volume_m3=volume)
    for cap in ("allocation_remaining_m3", "source_remaining_m3"):
        available = _pumping_number(profile.get(cap))
        result[cap] = available
        if available is None or available < volume:
            blockers.append(cap)
    if not blockers:
        result["reservation_m3"] = volume
    _pumping_energy(result, profile)
    return result


async def preview_pumping_candidate(
    conn: Any,
    *,
    tenant_id: str,
    field_id: str,
    season_id: str,
    ledger_date: date,
    entry: dict[str, Any],
    policy_version: str,
    approval: dict[str, Any],
) -> dict[str, Any]:
    """Isolated review on the ledger worker's tenant connection, with no submission.

    The caller supplies its approved calibration reference, limits and price scenario.
    Read the field again at every review. A field edit invalidates its PostgreSQL
    snapshot. Maintenance logged on calibration day also needs a fresh check
    because the operations ledger cannot establish the order within that day.
    Never accept efficiency, area or maintenance clearance from the scenario.
    """
    day = approval.get("calibrated_on")
    if type(day) is not date or day > ledger_date:
        raise ValueError("calibration date missing or after ledger day")
    row = await conn.fetchrow(
        """
        SELECT f.xmin::text AS field_version, f.area_ha, f.irrigation_efficiency_pct,
               EXISTS (
                   SELECT 1 FROM farm_operation_ledger o
                   WHERE o.tenant_id = f.tenant_id
                     AND (o.field_id = f.field_id OR
                          (o.field_id IS NULL AND o.farm_id = f.farm_id))
                     AND o.operation_type = 'maintenance' AND o.status = 'completed'
                     AND o.operation_date >= $3::date
               ) AS maintenance_since_calibration
        FROM fields f WHERE f.tenant_id = $1::uuid AND f.field_id = $2
        """,
        tenant_id,
        field_id,
        day,
    )
    if row is None:
        raise ValueError("field unavailable for pumping review")
    profile = {
        **approval,
        "field_version": row["field_version"],
        "area_ha": row["area_ha"],
        "efficiency_pct": row["irrigation_efficiency_pct"],
        "maintenance_since_calibration": row["maintenance_since_calibration"],
    }
    return build_candidate(
        tenant_id=tenant_id,
        field_id=field_id,
        season_id=season_id,
        ledger_date=ledger_date,
        entry=entry,
        policy_version=policy_version,
        pumping_profile=profile,
    )[2]


# Rank before filtering eligibility. A later refusal must hide a previously good gate.
_CURRENT_TASK_EVIDENCE_SQL = """
WITH graph AS (
 SELECT *, count(*) OVER (PARTITION BY created_at) AS ties
 FROM canonical_irrigation_capability_graphs
 WHERE tenant_id=$1::uuid AND field_id=$2 AND season_id=$3
 ORDER BY created_at DESC LIMIT 1
), gate AS (
 SELECT *, count(*) OVER (PARTITION BY created_at) AS ties
 FROM irrigation_executability_gates
 WHERE tenant_id=$1::uuid AND field_id::text=$2 AND season_id::text=$3
 ORDER BY created_at DESC LIMIT 1
)
SELECT g.executability_digest, g.valid_until, w.weather_snapshot_id,
       w.ledger_id, w.updated_at, c.maximum_safe_depth_mm_event
FROM graph c JOIN gate g USING (tenant_id, project_id, machine_id)
JOIN irrigation_projects p ON p.id=c.project_id AND p.tenant_id=c.tenant_id
JOIN fields f ON f.tenant_id=c.tenant_id AND f.field_id=c.field_id AND f.farm_id=p.farm_id
JOIN water_ledger w ON w.tenant_id=c.tenant_id AND w.field_id=c.field_id
WHERE c.ties=1 AND g.ties=1 AND c.status='verified' AND c.operational_eligible
  AND c.capability_digest=g.irrigation_capability_digest
  AND g.execution_allowed AND g.blocking_reasons='[]'::jsonb AND g.valid_until>clock_timestamp()
  AND p.lifecycle_state IN ('certified','operational')
  AND (p.field_id IS NULL OR p.field_id=c.field_id)
  AND (p.season_id IS NULL OR p.season_id=c.season_id)
  AND w.ledger_date=$4 AND w.et0_quality='validated' AND w.et0_method='fao56_penman_monteith'
  AND w.et0_mm IS NOT NULL AND w.weather_snapshot_id IS NOT NULL
"""


def task_source_revision(proof):
    """Stable assignment, sample and limits. Ignore ages that change with wall time."""
    from api.irrigation_runtime_orchestrator import _digest

    verdicts = sorted(proof.get("source_verdicts", []), key=lambda v: str(v["water_source_id"]))
    return _digest({"mode": proof["mode"], "sources": verdicts})


async def current_task_evidence(conn, tenant, field, season):
    """Revalidate the latest ledger, quality and gate evidence for a human task."""
    from api.water_ledger_compute import ledger_day_start, ledger_today

    target = os.getenv("IRRIGATION_TASK_TARGET_ID", "").strip()
    policy = os.getenv("IRRIGATION_TASK_POLICY_VERSION", "").strip()
    if not target or not policy or "unresolved" in policy or not season:
        return None
    # Recheck at bind, authorization and claim. The first recommendation's
    # source check cannot attest to a sample recorded after that read.
    from api.irrigation_runtime_orchestrator import _current_salinity_proof, _salinity_blocker

    now = max(datetime.now(UTC), await conn.fetchval("SELECT clock_timestamp()"))
    proof = await _current_salinity_proof(conn, field_id=field, now=now)
    if _salinity_blocker(proof) is not None:
        return None
    day = ledger_today()
    row = await conn.fetchrow(_CURRENT_TASK_EVIDENCE_SQL, tenant, field, season, day)
    if (
        not row
        or not row["weather_snapshot_id"].strip()
        or not re.fullmatch("[0-9a-f]{64}", row["executability_digest"])
    ):
        return None
    end = min(ledger_day_start(day + timedelta(days=1)), row["valid_until"])
    return {
        "dispatch_evidence": {
            "policy_version": policy,
            "weather_snapshot_id": row["weather_snapshot_id"],
            "resource_snapshot_id": row["executability_digest"],
            "valid_until": end.astimezone(UTC).isoformat(),
        },
        "task_source": {
            "water_source_revision": task_source_revision(proof),
            "target_id": target,
            "season_id": season,
            "ledger_id": str(row["ledger_id"]),
            "ledger_revision": row["updated_at"].astimezone(UTC).isoformat(),
            "maximum_safe_depth_mm_event": float(row["maximum_safe_depth_mm_event"]),
        },
    }


async def bind_task_evidence(user, candidate, policy, ledger):
    """Only server-side references enter the candidate, before its content identity is sealed."""
    from api import platform_runtime
    from api.water_ledger_compute import ledger_today

    if (
        not os.getenv("IRRIGATION_TASK_TARGET_ID")
        or not ledger
        or ledger.get("ledger_date") != ledger_today()
    ):
        return
    revision = ledger.get("updated_at")
    if (
        ledger.get("ledger_id") is None
        or not isinstance(revision, datetime)
        or revision.tzinfo is None
    ):
        return
    rec, evidence = candidate["recommendation"], candidate["provenance"]
    if (
        rec["should_irrigate"] is not True
        or rec["forecast_hold"]
        or candidate["requires_expert_review"]
        or evidence["applied_water_status"] != "recorded"
    ):
        return
    async with platform_runtime.tenant_connection(user, read_only=True) as conn:
        snapshot = await current_task_evidence(
            conn, str(user.tenant_id), candidate["field_id"], candidate["season_id"]
        )
    attach_task_evidence(candidate, policy, ledger, snapshot)


def attach_task_evidence(candidate, policy, ledger, snapshot):
    """Reject evidence read from a different version of today's water ledger."""
    from api.water_ledger_compute import ledger_today

    if not snapshot:
        return
    rec, evidence = candidate["recommendation"], candidate["provenance"]
    revision = ledger["updated_at"]
    source = snapshot["task_source"]
    if (
        source["ledger_id"] != str(ledger["ledger_id"])
        or source["ledger_revision"] != revision.astimezone(UTC).isoformat()
        or ledger["ledger_date"] != ledger_today()
    ):
        return
    refs = snapshot["dispatch_evidence"]
    depth = rec.get("application", {}).get("gross_refill_mm")
    if (
        policy == refs["policy_version"]
        and evidence["et0"] == refs["weather_snapshot_id"]
        and type(depth) in (float, int)
        and 0 < depth <= snapshot["task_source"]["maximum_safe_depth_mm_event"]
    ):
        candidate.update(snapshot)
