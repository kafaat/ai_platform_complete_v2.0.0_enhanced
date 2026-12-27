"""Versioned bilingual field-insight snapshots; no generated claims or delivery."""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from anomaly_engine import detect_signals
from baseline_engine import GrowthStageConflict, build_baselines, comparable_history

from shared.contracts.remote_sensing.admission import admission_reasons

#: The detector's own limit for the last pair. The period's change is told beside it, never alerted:
#: what a slow fall is worth is an agronomist's to say.
MATERIAL_CHANGE_PERCENT = Decimal("7")


def _period_change(entries: list[dict], *, since: datetime, until: datetime) -> dict | None:
    """The indicator from the week's first comparable image to its last.

    The signal compares the last two images only: five images of a fall of 26 % showed five
    changes of 5 %, and the week read as quiet."""
    current, history = comparable_history(
        indicator="ndvi", entries=entries, max_history=len(entries), max_gap_days=7, as_of=until
    )

    def taken(item: dict) -> datetime:
        return datetime.fromisoformat(str(item["acquired_at"]).replace("Z", "+00:00"))

    history = [item for item in history if taken(item) >= since]
    if current is None or not history:
        return None
    first, last = (Decimal(str(item["summary"]["mean"])) for item in (history[0], current))
    return {
        "first_observation_ref": str(history[0]["observation_ref"]),
        "last_observation_ref": str(current["observation_ref"]),
        "first_acquired_at": taken(history[0]).isoformat(),
        "last_acquired_at": taken(current).isoformat(),
        "deviation": str(last - first),
        "deviation_percent": str((last - first) / abs(first) * 100) if first else None,
        "observations": len(history) + 1,
    }


def build_weekly_insights(*, tenant_id: str, week_end: datetime, fields: list[dict]) -> dict:
    if week_end.tzinfo is None:
        raise ValueError("week_end_requires_timezone")
    week_end = week_end.astimezone(UTC)
    period_start = week_end - timedelta(days=7)
    history_start = week_end - timedelta(days=14)
    rows = []
    for field in sorted(fields, key=lambda x: (x["field_id"], x["season_id"])):
        entries = []
        reasons = list(field.get("reason_codes") or [])
        invalid_timestamp = False
        for entry in field.get("entries", []):
            try:
                acquired = datetime.fromisoformat(
                    str(entry.get("acquired_at") or "").replace("Z", "+00:00")
                )
                if acquired.tzinfo is None:
                    raise ValueError("naive observation timestamp")
            except (ValueError, TypeError, AttributeError):
                invalid_timestamp = True
                continue
            if history_start <= acquired <= week_end:
                entries.append(entry)
                quality = entry.get("observation_quality") or {}
                reasons.extend(admission_reasons(quality))
        if invalid_timestamp:
            # Do not resurrect an older signal when the newest date is unknowable.
            reasons.append("invalid_observation_timestamp")
            entries = []
        try:
            comparisons = build_baselines(
                field_id=field["field_id"],
                indicator="ndvi",
                entries=entries,
                current_stage=field.get("current_stage"),
                stage_by_observation=field.get("stage_by_observation"),
                as_of=week_end,
                max_gap_days=7,
            )
        except GrowthStageConflict as exc:  # this field's own; the others still get their week
            reasons.append(str(exc))
            comparisons = []
        period = (
            _period_change(entries, since=period_start, until=week_end) if comparisons else None
        )
        signals = detect_signals(
            field_id=field["field_id"],
            indicator="ndvi",
            comparisons=[item.to_dict() for item in comparisons],
            min_deviation_percent=MATERIAL_CHANGE_PERCENT,
            now=week_end,
        )
        status = (
            "review_requested"
            if signals
            else "no_material_change"
            if comparisons
            else "not_assessable"
        )
        summaries = {
            "review_requested": {
                "ar": "تغير في المؤشر يستحق الكشف الميداني؛ السبب الزراعي غير مثبت.",
                "en": "An indicator change merits scouting; its agronomic cause is unverified.",
            },
            "no_material_change": {
                "ar": "لم يتجاوز التغير عتبة السياسة ضمن الرصد المتاح؛ لا يعني خلو الحقل من المشكلات.",
                "en": "No change exceeds the policy threshold in available observations; this does not establish field health.",
            },
            "not_assessable": {
                "ar": "لا توجد مقارنة مؤهلة كافية؛ راجع جودة الصور وتواريخها وسياق الموسم.",
                "en": "Insufficient qualified comparison; review image quality, dates and season context.",
            },
        }
        summary = summaries[status]
        if (
            status == "no_material_change"
            and period
            and abs(Decimal(period["deviation_percent"] or 0)) >= MATERIAL_CHANGE_PERCENT
        ):
            reasons.append("period_change_above_policy_threshold")
            summary = {
                "ar": "بلغ التغيّر عبر الأسبوع عتبة السياسة، ولم يُطلَق إنذارٌ عند آخر رصد؛ فراجعه.",
                "en": "The change over the week reaches the policy threshold, and the latest observation raised no alert; review it.",
            }
        elif (
            status == "no_material_change"
            and period
            and period["deviation_percent"] is None
            and Decimal(period["deviation"])
        ):
            reasons.append("period_change_percent_undefined")
            summary = {
                "ar": "أوّل قراءة في الأسبوع صفر، فلا تُحسب للتغيّر نسبة ولا يُقاس بعتبة السياسة؛ راجع الفرق نفسه.",
                "en": "The week's first reading is zero, so its change has no percentage to hold against the policy threshold; review the difference itself.",
            }
        rows.append(
            {
                "field_id": field["field_id"],
                "season_id": field["season_id"],
                "status": status,
                "summary": summary,
                "period_change": period,
                "reason_codes": sorted(
                    set(reasons + ([] if comparisons else ["insufficient_qualified_history"]))
                ),
                "comparisons": [c.to_dict() for c in comparisons],
                "signals": [signal.to_dict() for signal in signals],
            }
        )
    rank = {"critical": 0, "high": 1, "medium": 2, "low": 3, "info": 4}
    rows.sort(
        key=lambda row: (
            rank.get(row["signals"][0]["severity"], 5) if row["signals"] else 5,
            row["field_id"],
            row["season_id"],
        )
    )
    snapshot = {
        "schema": "sahool.weekly-field-insights.v1",
        "tenant_id": tenant_id,
        "policy": "qualified-previous-or-stage-v2",
        "window_start": period_start.isoformat(),
        "window_end": week_end.isoformat(),
        "history_start": history_start.isoformat(),
        "fields": rows,
        # A field mean cannot say that the weak half moved, and no growth stage was given.
        "limits": ["field_mean_only"]
        + ([] if all(f.get("current_stage") for f in fields) else ["growth_stage_not_used"]),
        "confidence_is_probability": False,
        "delivery_status": "not_requested",
        "persistence": "response_snapshot_only",
    }
    content = json.dumps(snapshot, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return {**snapshot, "snapshot_sha256": hashlib.sha256(content.encode()).hexdigest()}
