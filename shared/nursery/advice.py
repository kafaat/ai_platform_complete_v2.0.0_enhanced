"""Read-only nursery evidence. No model, free-text claims, commands or field-soil facts.

The caller supplies the authorized batch from the owner transaction and decides
whether to pass financial metrics. Digests bind evidence, not access rights.
"""

from datetime import UTC, date, datetime

from shared.ai.structured_advisory import digest
from shared.nursery import economics, measurements
from shared.nursery.lifecycle import local_day

_REQUIRED = ("ec", "ph", "lux")
_GAP_CODES = {
    "active_tray_required",
    "tray_capacity_insufficient",
    "substrate_sample_mismatch",
    "measurement_location_mismatch",
    "germination_record_required",
    "nonuniform_disposition_required",
    "seed_certificate_expired",
    "seed_certificate_withdrawn",
    "batch_on_hold",
    "inspection_required",
    "farm_damage",
    "planting_evidence_changed",
    "shade_review_required",
    "irrigation_review_required",
    *(
        f"{name}_{cause}"
        for name in _REQUIRED
        for cause in ("missing", "stale", "certificate_invalid")
    ),
    *(
        f"{task}_{cause}"
        for task in measurements.REQUIRED_CHECKS
        for cause in ("unchecked", "overdue", "damaged")
    ),
}


def _reading(state, key, scope, row=None):
    if row is None:
        row = state["measurements"][key]
    certificate = state["calibrations"][row["certificate_id"]]
    if (
        certificate["parameter"] != key
        or row["parameter"] != key
        or row["device_id"] != certificate["device_id"]
        or row.get("channel_id") != certificate.get("channel_id")
        or not certificate["evidence_ref"]
        or not certificate["approved_by"]
        or certificate["approved_by"].strip().casefold()
        == certificate["created_by"].strip().casefold()
    ):
        raise ValueError("unverified_instrument")
    # Render only fixed names, typed numbers, canonical instants and scoped pointers.
    # A raw EC measurement and a derived blank-corrected value must still agree.
    sample = measurements.Measure.model_validate(
        {name: row[name] for name in measurements.Measure.model_fields if name in row}
    )
    computed = measurements._validated_values(sample, key)
    if sample.matrix == "irrigation_water" or any(row.get(k) != v for k, v in computed.items()):
        raise ValueError("invalid_nursery_matrix")
    return {
        "matrix": sample.matrix,
        "unit": sample.unit,
        "value": computed.get("corrected_ec", sample.value),
        "observed_at": sample.observed_at.isoformat(),
        "source_digest": digest([scope, key, row, certificate]),
        **({"method": computed["method"]} if "method" in computed else {}),
        **(
            {
                "height_cm": sample.height_cm,
                "shade": sample.shade,
                "position_digest": digest([scope, sample.location]),
            }
            if key == "lux"
            else {}
        ),
    }


def advice(state: dict, at: datetime, gaps: list[str], metrics: dict | None = None) -> dict:
    """Summarize the current batch, withholding conclusions on insufficient evidence."""
    if at.utcoffset() is None:
        raise ValueError("timezone_required")
    at = at.astimezone(UTC)
    scope = [state.get(field) for field in ("tenant_id", "farm_id", "batch_id")]
    reasons = {code if code in _GAP_CODES else "owner_review_required" for code in gaps}
    if not all(scope):
        reasons.add("batch_scope_missing")
    if state.get("seed_certificate_withdrawal") is not None:
        reasons.add("seed_certificate_withdrawn")
    if state.get("hold"):
        reasons.add("batch_on_hold")
    if not state.get("germinated_at"):
        reasons.add("germination_record_required")
    if state.get("nonuniform"):
        reasons.add("nonuniform_disposition_required")
    facts = {}
    try:
        if date.fromisoformat(state["certificate_expiry"]) < local_day(state, at):
            reasons.add("seed_certificate_expired")
        # A previously empty gap list cannot authorize stale or revoked observations.
        reasons.update(
            c if c in _GAP_CODES else "owner_review_required"
            for c in measurements.release_gaps(state, at)
        )
        if not reasons:
            facts = {key: _reading(state, key, scope) for key in _REQUIRED}
            # Expose comparable-time positions without echoing user-controlled
            # labels or conflating them with the substrate's own reference point.
            primary = state["measurements"]["lux"]
            others = []
            for location, row in sorted(state.get("lux_by_location", {}).items()):
                if location == primary["location"] or row["observed_at"] != primary["observed_at"]:
                    continue
                certificate = state["calibrations"].get(row["certificate_id"])
                observed = datetime.fromisoformat(row["observed_at"])
                if (
                    row["location"] == location
                    and measurements._valid(certificate, observed)
                    and measurements._valid(certificate, at)
                ):
                    others.append(_reading(state, "lux", scope, row))
            if others:
                facts["lux"]["other_positions"] = others
            if metrics is not None and metrics.get("closed") is True:
                verified = economics.metrics(state)
                if metrics != verified:
                    raise ValueError("financial_snapshot_changed")
                facts["economics"] = {
                    k: verified[k]
                    for k in (
                        "currency",
                        "cost_per_accepted",
                        "cost_per_sold",
                        "cost_per_established",
                    )
                }
    except (AttributeError, KeyError, TypeError, ValueError, ArithmeticError):
        facts = {}
        reasons.add("owner_evidence_invalid")
    return {
        "status": "abstain" if reasons else "evidence_only",
        "requires_human_review": True,
        "actionable": False,
        "recommendations": [],
        "as_of": at.isoformat(),
        "scope_digest": digest(scope),
        "evidence_digest": digest([scope, facts, sorted(reasons)]),
        "facts": facts,
        "gaps": sorted(reasons),
        "answer_ar": (
            "أمتنع عن تقييم الدفعة لوجود نقص أو تعارض في أدلتها. يلزم فحص السجل مع المسؤول."
            if reasons
            else "هذه قياسات دفعة الشتلات فقط. تخص الملوحة والحموضة وسط التشتيل، والإضاءة مستوى الشتلات."
            " يتطلب قرار التسليم مراجعة بشرية مستقلة."
        ),
    }
