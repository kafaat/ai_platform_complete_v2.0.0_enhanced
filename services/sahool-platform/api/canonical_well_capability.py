"""M2.3 canonical water-source and well capability.

Builds an immutable, tenant-bound capability snapshot from commissioned source
limits, a certified pumping test, recent well measurements, water quality, and
water-allocation consumption. Missing or contradictory evidence fails closed.
"""

from __future__ import annotations

import hashlib
import json
import math
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any, Literal
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

SCHEMA_VERSION = "canonical_well_capability.v1"
PRODUCT_VERSION = "well-capability/1.0.0"
MAX_MEASUREMENT_AGE_HOURS = 24.0
MAX_PUMPING_TEST_AGE_DAYS = 1095.0
MAX_WATER_QUALITY_AGE_DAYS = 365.0

# Canonical fail-closed water-salinity blocking-reason vocabulary. Single source,
# reused by build_canonical_well_capability and the served MPC recommendation path.
WATER_SALINITY_LIMIT_EXCEEDED = "WATER_SALINITY_LIMIT_EXCEEDED"
WATER_QUALITY_REQUIRED = "WATER_QUALITY_REQUIRED"
WATER_QUALITY_STALE = "WATER_QUALITY_STALE"
WATER_QUALITY_EC_REQUIRED = "WATER_QUALITY_EC_REQUIRED"
WATER_QUALITY_TIMESTAMP_INVALID = "WATER_QUALITY_TIMESTAMP_INVALID"
WATER_QUALITY_NOT_DECISION_GRADE = "WATER_QUALITY_NOT_DECISION_GRADE"
# DECISION-02 preventive stop: a result above the source's limit, approved by one specialist and
# awaiting the second, blocks at once. The second approval is needed to lift a block, never to
# impose one.
WATER_QUALITY_HAZARD_PENDING_APPROVAL = "WATER_QUALITY_HAZARD_PENDING_APPROVAL"
# DECISION-02 (owner, 2026-12-23): an unvalidated (estimated/measured) reading above the limit
# also stops use of the source until a specialist validates it with a newer decision-grade sample.
WATER_QUALITY_UNVALIDATED_HAZARD = "WATER_QUALITY_UNVALIDATED_HAZARD"
# An approved result above the limit that arrived after the latest salinity evidence, although
# sampled before it, blocks until a decision-grade EC result recorded after it reconciles it.
WATER_QUALITY_LATE_RESULT_UNRECONCILED = "WATER_QUALITY_LATE_RESULT_UNRECONCILED"

# H5.1 decision-grade sample-quality tiers for SENSITIVE gates. The canonical trust model has
# three tiers — estimated / field_validated / laboratory_verified — where a sensitive decision
# gate REJECTS `estimated` and ACCEPTS `field_validated` + `laboratory_verified`. The persisted
# irrigation_water_quality_samples.quality CHECK uses estimated/measured/field_validated/certified.
# The honest, conservative mapping (an explicit, correctable policy decision — NOT a silent guess):
#   estimated       → estimated tier          → REJECTED (not decision-grade)
#   measured        → bare instrument reading  → REJECTED (unvalidated; below field_validated)
#   field_validated → field_validated tier     → ACCEPTED
#   certified       → laboratory_verified tier → ACCEPTED
# Both the DB `certified` label and the canonical `laboratory_verified` label are treated as
# decision-grade, so the set is forward- and backward-compatible if the enum is later renamed.
DECISION_GRADE_SAMPLE_QUALITIES = frozenset({"field_validated", "certified", "laboratory_verified"})


def is_decision_grade_sample_quality(quality: Any) -> bool:
    """True iff a sample-quality label is decision-grade for a sensitive salinity gate."""
    return isinstance(quality, str) and quality in DECISION_GRADE_SAMPLE_QUALITIES


AQUIFER_SAFE_YIELD_EVIDENCE_KEY = "aquifer_safe_yield"
AQUIFER_SAFE_YIELD_EVIDENCE_REQUIRED = "AQUIFER_SAFE_YIELD_EVIDENCE_REQUIRED"
AQUIFER_SAFE_YIELD_EVIDENCE_INVALID = "AQUIFER_SAFE_YIELD_EVIDENCE_INVALID"
AQUIFER_ALLOCATION_UNVERIFIED = "AQUIFER_ALLOCATION_UNVERIFIED"
AQUIFER_EVIDENCE_ACCEPTED_STATUSES = frozenset({"certified", "approved"})


def evaluate_aquifer_safe_yield_evidence(
    *,
    tenant_id: str,
    water_source_id: str,
    water_source: dict[str, Any],
    now: datetime,
) -> dict[str, Any]:
    """Read a source's reported aquifer ceiling for provenance.

    The source row has no independent writer or shared allocation contract. Even a
    well-formed report therefore grants no individual well an operational flow.
    """
    evidence = water_source.get("evidence")
    if (
        evidence is None
        or isinstance(evidence, dict)
        and AQUIFER_SAFE_YIELD_EVIDENCE_KEY not in evidence
    ):
        return {"limit_lps": None, "blockers": [AQUIFER_SAFE_YIELD_EVIDENCE_REQUIRED], "ref": {}}
    if not isinstance(evidence, dict):
        return {"limit_lps": None, "blockers": [AQUIFER_SAFE_YIELD_EVIDENCE_INVALID], "ref": {}}
    raw = evidence[AQUIFER_SAFE_YIELD_EVIDENCE_KEY]
    ev = raw if isinstance(raw, dict) else {}
    limit = _number(ev.get("sustainable_abstraction_lps"))
    valid_until = _timestamp(ev.get("valid_until"))
    assessed_at = _timestamp(ev.get("assessed_at"))
    ok = (
        bool(ev)
        and all(
            isinstance(ev.get(k), str) and ev[k].strip()
            for k in ("evidence_id", "aquifer_id", "issuer")
        )
        and str(ev.get("status") or "") in AQUIFER_EVIDENCE_ACCEPTED_STATUSES
        and str(ev.get("tenant_id") or "") == str(tenant_id)
        and str(ev.get("water_source_id") or "") == water_source_id
        and limit is not None
        and limit > 0
        and valid_until is not None
        and valid_until > now
        and assessed_at is not None
        and assessed_at <= now
    )
    if not ok:
        return {"limit_lps": None, "blockers": [AQUIFER_SAFE_YIELD_EVIDENCE_INVALID], "ref": {}}
    return {
        "limit_lps": None,
        "blockers": [AQUIFER_ALLOCATION_UNVERIFIED],
        "ref": {
            "aquifer_safe_yield_evidence_id": str(ev["evidence_id"]),
            "aquifer_id": str(ev["aquifer_id"]),
            "reported_aquifer_ceiling_lps": limit,
            "aquifer_safe_yield_issuer": str(ev["issuer"]),
            "aquifer_safe_yield_valid_until": valid_until.isoformat(),  # type: ignore[union-attr]
        },
    }


def _digest(payload: Any) -> str:
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str).encode()
    return hashlib.sha256(raw).hexdigest()


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        result = float(value)
    except OverflowError:
        return None
    return result if math.isfinite(result) else None


def _timestamp(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return parsed.astimezone(UTC)
    except (TypeError, ValueError):
        return None


def _age_hours(value: Any, now: datetime) -> float | None:
    parsed = _timestamp(value)
    if parsed is None:
        return None
    return max(0.0, (now - parsed).total_seconds() / 3600.0)


@dataclass(frozen=True)
class CanonicalWellCapability:
    schema_version: str
    product_version: str
    tenant_id: str
    project_id: str
    water_source_id: str
    well_id: str
    generated_at: str
    effective_at: str
    status: str
    operational_eligible: bool
    maximum_flow_lps: float
    maximum_daily_volume_m3: float
    remaining_daily_volume_m3: float
    remaining_seasonal_volume_m3: float | None
    static_level_m: float
    dynamic_level_m: float
    drawdown_m: float
    specific_capacity_lps_per_m: float
    recovery_rate_m_h: float | None
    sustainable_flow_lps: float  # well-hydraulic limit only; NOT an aquifer safe yield
    well_hydraulic_flow_lps: float
    aquifer_safe_yield_lps: float | None
    water_ec_ds_m: float | None
    maximum_allowed_ec_ds_m: float | None
    minimum_rest_hours: float
    measurement_age_hours: float
    pumping_test_age_days: float
    water_quality_age_days: float | None
    evidence: dict[str, Any]
    limitations: list[str]
    blocking_reasons: list[str]
    capability_digest: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def evaluate_water_salinity_gate(
    *,
    maximum_allowed_ec_ds_m: Any,
    water_quality: dict[str, Any] | None,
    now: datetime | None = None,
    max_sample_age_days: float = MAX_WATER_QUALITY_AGE_DAYS,
    require_decision_grade: bool = False,
    non_decision_grade_sample_present: bool = False,
    pending_hazard_present: bool = False,
    unvalidated_hazard_present: bool = False,
    late_hazard_present: bool = False,
    stop_review_recorders: list[str] | None = None,
) -> dict[str, Any]:
    """Fail-closed water-salinity verdict bound to a water source.

    The single source of the H5 EC rule: reused by build_canonical_well_capability
    and by the served MPC recommendation path once ECw is bound to a
    water_source_id. Returns ``status`` clear|blocked with the canonical
    blocking-reason vocabulary. A configured limit requires a finite, nonnegative
    EC measurement and a valid sample time at or before the assessment. A stale
    sample or a measurement above the limit blocks the decision.

    H5.1 — sensitive gates set ``require_decision_grade=True``: only a
    decision-grade sample (field_validated / laboratory_verified — see
    DECISION_GRADE_SAMPLE_QUALITIES) may satisfy a configured limit. A sample
    carrying a non-decision-grade tier (estimated / measured) fails closed
    (WATER_QUALITY_NOT_DECISION_GRADE) rather than silently being trusted. When
    the caller has already filtered the sample query to decision-grade rows, it
    passes ``non_decision_grade_sample_present=True`` if a (rejected)
    lower-grade sample exists, so the verdict distinguishes "no sample at all"
    (WATER_QUALITY_REQUIRED) from "only unvalidated samples"
    (WATER_QUALITY_NOT_DECISION_GRADE). Defaults keep the legacy behaviour for
    the well-capability path unchanged.

    DECISION-02: ``pending_hazard_present`` is True when a result above the limit, newer than
    the decision-grade sample, awaits its second approval. It blocks
    (WATER_QUALITY_HAZARD_PENDING_APPROVAL) whatever the older sample says.
    ``unvalidated_hazard_present`` is True when an estimated/measured reading above the limit
    is newer than the decision-grade sample; it blocks (WATER_QUALITY_UNVALIDATED_HAZARD) until a
    specialist records a newer decision-grade result. ``late_hazard_present`` is True when an
    approved result above the limit was recorded after the latest salinity evidence although
    sampled before it, and no decision-grade EC result was recorded after it
    (WATER_QUALITY_LATE_RESULT_UNRECONCILED).
    """
    now = now or datetime.now(UTC)
    maximum_ec = _number(maximum_allowed_ec_ds_m)
    water_ec: float | None = None
    quality_age_days: float | None = None
    quality_tier: str | None = None
    blockers: list[str] = []
    limitations: list[str] = []
    if water_quality:
        water_ec = _number(water_quality.get("ec_ds_m"))
        quality_tier = water_quality.get("quality")
        sampled_at = _timestamp(water_quality.get("sampled_at"))
        if sampled_at is None or sampled_at > now:
            limitations.append("water quality timestamp invalid")
            if maximum_ec is not None:
                blockers.append(WATER_QUALITY_TIMESTAMP_INVALID)
        else:
            quality_age_days = (now - sampled_at) / timedelta(days=1)
            if quality_age_days > max_sample_age_days:
                blockers.append(WATER_QUALITY_STALE)
        # H5.1 defense-in-depth: a sample presented to a sensitive gate must be
        # decision-grade (the resolver already filters, but the rule lives here).
        if require_decision_grade and not is_decision_grade_sample_quality(quality_tier):
            blockers.append(WATER_QUALITY_NOT_DECISION_GRADE)
        if maximum_ec is not None:
            if water_ec is None or water_ec < 0:
                blockers.append(WATER_QUALITY_EC_REQUIRED)
            elif water_ec > maximum_ec:
                blockers.append(WATER_SALINITY_LIMIT_EXCEEDED)
    else:
        limitations.append("water quality sample missing")
        if maximum_ec is not None:
            if require_decision_grade and non_decision_grade_sample_present:
                # Samples exist but none is decision-grade — an honest, distinct signal.
                blockers.append(WATER_QUALITY_NOT_DECISION_GRADE)
            else:
                blockers.append(WATER_QUALITY_REQUIRED)
    if pending_hazard_present:
        blockers.append(WATER_QUALITY_HAZARD_PENDING_APPROVAL)
    if unvalidated_hazard_present:
        blockers.append(WATER_QUALITY_UNVALIDATED_HAZARD)
    if late_hazard_present:
        blockers.append(WATER_QUALITY_LATE_RESULT_UNRECONCILED)
    return {
        "status": "blocked" if blockers else "clear",
        "blocking_reasons": sorted(set(blockers)),
        "limitations": limitations,
        "water_ec_ds_m": water_ec,
        "maximum_allowed_ec_ds_m": maximum_ec,
        "water_quality_age_days": quality_age_days,
        "water_quality_tier": quality_tier,
        # Review only (DECISION-02 abuse monitoring): never a blocking reason.
        "stop_review_recorders": sorted(stop_review_recorders or []),
    }


def build_canonical_well_capability(
    *,
    tenant_id: str,
    project_id: str,
    water_source: dict[str, Any],
    well: dict[str, Any],
    pumping_test: dict[str, Any],
    latest_measurement: dict[str, Any],
    allocation: dict[str, Any],
    water_quality: dict[str, Any] | None = None,
    now: datetime | None = None,
) -> CanonicalWellCapability | dict[str, Any]:
    """Build a capability snapshot, returning a blocked payload on invalid truth."""
    now = now or datetime.now(UTC)
    source_id = str(water_source.get("water_source_id") or water_source.get("id") or "")
    well_id = str(well.get("well_id") or well.get("id") or "")
    if not source_id or not well_id:
        return {"status": "blocked", "reason": "water_source_or_well_identity_missing"}
    if str(well.get("water_source_id") or source_id) != source_id:
        return {"status": "blocked", "reason": "well_water_source_mismatch"}

    test_status = str(pumping_test.get("status") or "")
    if test_status != "certified":
        return {"status": "blocked", "reason": "certified_pumping_test_required"}

    static_level = _number(latest_measurement.get("static_level_m"))
    dynamic_level = _number(latest_measurement.get("dynamic_level_m"))
    if (
        static_level is None
        or dynamic_level is None
        or static_level < 0
        or dynamic_level <= static_level
    ):
        return {"status": "blocked", "reason": "invalid_static_or_dynamic_water_level"}
    drawdown = dynamic_level - static_level

    tested_flow = _number(pumping_test.get("tested_flow_lps"))
    recommended_flow = _number(pumping_test.get("recommended_sustainable_flow_lps"))
    well_sustainable_flow = _number(well.get("sustainable_flow_lps"))
    source_flow = _number(
        water_source.get("commissioned_max_flow_lps")
        if water_source.get("commissioned_max_flow_lps") is not None
        else water_source.get("design_max_flow_lps")
    )
    if tested_flow is None or tested_flow <= 0:
        return {"status": "blocked", "reason": "positive_tested_flow_required"}
    if recommended_flow is None or recommended_flow <= 0:
        return {"status": "blocked", "reason": "certified_sustainable_flow_required"}

    candidates = [recommended_flow, tested_flow]
    if well_sustainable_flow is not None and well_sustainable_flow > 0:
        candidates.append(well_sustainable_flow)
    if source_flow is not None and source_flow > 0:
        candidates.append(source_flow)
    sustainable_flow = min(candidates)

    measured_at = latest_measurement.get("measured_at")
    measurement_age_h = _age_hours(measured_at, now)
    if measurement_age_h is None:
        return {"status": "blocked", "reason": "well_measurement_timestamp_required"}
    tested_at = pumping_test.get("tested_at")
    pumping_test_age_h = _age_hours(tested_at, now)
    if pumping_test_age_h is None:
        return {"status": "blocked", "reason": "pumping_test_timestamp_required"}
    pumping_test_age_days = pumping_test_age_h / 24.0

    daily_allocation = _number(allocation.get("daily_allocation_m3"))
    daily_used = _number(allocation.get("daily_used_m3")) or 0.0
    seasonal_allocation = _number(allocation.get("seasonal_allocation_m3"))
    seasonal_used = _number(allocation.get("seasonal_used_m3")) or 0.0
    if daily_allocation is None or daily_allocation < 0 or daily_used < 0:
        return {"status": "blocked", "reason": "valid_daily_water_allocation_required"}
    remaining_daily = max(0.0, daily_allocation - daily_used)
    remaining_seasonal = None
    if seasonal_allocation is not None:
        if seasonal_allocation < 0 or seasonal_used < 0:
            return {"status": "blocked", "reason": "invalid_seasonal_water_allocation"}
        remaining_seasonal = max(0.0, seasonal_allocation - seasonal_used)

    # Convert the remaining legal daily volume into an average 24-hour flow cap.
    allocation_flow_cap = remaining_daily / 86.4
    aquifer = evaluate_aquifer_safe_yield_evidence(
        tenant_id=tenant_id, water_source_id=source_id, water_source=water_source, now=now
    )
    aquifer_limit = aquifer["limit_lps"]
    maximum_flow = min(sustainable_flow, allocation_flow_cap, aquifer_limit or 0.0)

    min_rest_hours = _number(well.get("minimum_rest_hours")) or 0.0
    recovery_rate = _number(pumping_test.get("recovery_rate_m_h"))
    max_drawdown = _number(well.get("maximum_drawdown_m"))
    limitations: list[str] = []
    blockers: list[str] = list(aquifer["blockers"])
    if measurement_age_h > MAX_MEASUREMENT_AGE_HOURS:
        blockers.append("WELL_MEASUREMENT_STALE")
    if pumping_test_age_days > MAX_PUMPING_TEST_AGE_DAYS:
        blockers.append("PUMPING_TEST_STALE")
    if max_drawdown is not None and drawdown > max_drawdown:
        blockers.append("DRAWDOWN_LIMIT_EXCEEDED")
    if remaining_daily <= 0:
        blockers.append("DAILY_WATER_ALLOCATION_EXHAUSTED")
    if remaining_seasonal is not None and remaining_seasonal <= 0:
        blockers.append("SEASONAL_WATER_ALLOCATION_EXHAUSTED")

    salinity_gate = evaluate_water_salinity_gate(
        maximum_allowed_ec_ds_m=water_source.get("maximum_allowed_ec_ds_m"),
        water_quality=water_quality,
        now=now,
    )
    water_ec = salinity_gate["water_ec_ds_m"]
    maximum_ec = salinity_gate["maximum_allowed_ec_ds_m"]
    quality_age_days = salinity_gate["water_quality_age_days"]
    blockers.extend(salinity_gate["blocking_reasons"])
    limitations.extend(salinity_gate["limitations"])

    if recovery_rate is None or recovery_rate <= 0:
        limitations.append("recovery rate not certified")
    if maximum_flow <= 0:
        blockers.append("NO_LEGAL_SUSTAINABLE_FLOW_AVAILABLE")

    evidence = {
        "water_source_evidence": water_source.get("evidence") or {},
        "well_evidence": well.get("evidence") or {},
        **aquifer["ref"],
        "pumping_test_id": str(pumping_test.get("pumping_test_id") or pumping_test.get("id") or ""),
        "measurement_id": str(
            latest_measurement.get("measurement_id") or latest_measurement.get("id") or ""
        ),
        "allocation_id": str(allocation.get("allocation_id") or allocation.get("id") or ""),
        "water_quality_sample_id": str(
            (water_quality or {}).get("sample_id") or (water_quality or {}).get("id") or ""
        ),
    }
    effective_at = str(measured_at)
    base = {
        "schema_version": SCHEMA_VERSION,
        "product_version": PRODUCT_VERSION,
        "tenant_id": tenant_id,
        "project_id": project_id,
        "water_source_id": source_id,
        "well_id": well_id,
        "generated_at": now.isoformat(),
        "effective_at": effective_at,
        "status": "verified" if not blockers else "blocked",
        "operational_eligible": not blockers,
        "maximum_flow_lps": round(maximum_flow, 6),
        "maximum_daily_volume_m3": round(daily_allocation, 4),
        "remaining_daily_volume_m3": round(remaining_daily, 4),
        "remaining_seasonal_volume_m3": None
        if remaining_seasonal is None
        else round(remaining_seasonal, 4),
        "static_level_m": round(static_level, 4),
        "dynamic_level_m": round(dynamic_level, 4),
        "drawdown_m": round(drawdown, 4),
        "specific_capacity_lps_per_m": round(tested_flow / drawdown, 6),
        "recovery_rate_m_h": None if recovery_rate is None else round(recovery_rate, 4),
        "sustainable_flow_lps": round(sustainable_flow, 6),
        "well_hydraulic_flow_lps": round(sustainable_flow, 6),
        "aquifer_safe_yield_lps": aquifer_limit,
        "water_ec_ds_m": water_ec,
        "maximum_allowed_ec_ds_m": maximum_ec,
        "minimum_rest_hours": round(min_rest_hours, 4),
        "measurement_age_hours": round(measurement_age_h, 4),
        "pumping_test_age_days": round(pumping_test_age_days, 4),
        "water_quality_age_days": None if quality_age_days is None else round(quality_age_days, 4),
        "evidence": evidence,
        "limitations": limitations,
        "blocking_reasons": sorted(set(blockers)),
    }
    return CanonicalWellCapability(**base, capability_digest=_digest(base))


def well_capability_to_mpc_constraints(
    capability: CanonicalWellCapability | dict[str, Any],
) -> dict[str, Any]:
    """Translate the governed capability into fail-closed MPC constraints."""
    data = capability.to_dict() if isinstance(capability, CanonicalWellCapability) else capability
    if data.get("status") != "verified" or not data.get("operational_eligible"):
        return {
            "status": "blocked",
            "reason": "canonical_well_capability_not_operational",
            "blocking_reasons": list(
                data.get("blocking_reasons") or [data.get("reason") or "unknown"]
            ),
        }
    # The v1 snapshot could mark a source-local ceiling as a verified well entitlement.
    return {
        "status": "blocked",
        "reason": "canonical_well_capability_not_operational",
        "blocking_reasons": [AQUIFER_ALLOCATION_UNVERIFIED],
    }


# ── WAT-11: the authorized writer of observed water quality samples ─────────────────────
# WAT-11: the authorized writer of observed irrigation water quality.
#
# Until this module, no production path wrote ``irrigation_water_quality_samples``: the source
# binding reader (``irrigation_source_binding.ACTIVE_BINDINGS_SQL``) and the salinity gate read
# samples that only fixtures created, and v312's sodium, calcium and magnesium columns had no
# writer at all (#1918: "the canonical measurement-to-source writer remains unproven").
#
# What this writer guarantees:
#
# * The sample is tied to a water source of the caller's tenant, by its canonical id. A source
#   the tenant cannot see is 404 (RLS), never a guessed bridge.
# * Observed values only. A value the request does not carry stays NULL (unknown); nothing is
#   derived from EC or SAR, and an observed zero stays zero.
# * A decision-grade sample (``field_validated`` or ``certified``, the labels the salinity gate
#   accepts, ``canonical_well_capability.DECISION_GRADE_SAMPLE_QUALITIES``) changes irrigation
#   decisions, so it needs a named laboratory and a report reference, and the caller must also
#   hold ``DECISION_APPROVE``. ``estimated`` and ``measured`` samples are recorded but never
#   reach a decision.
# * A reported SAR that contradicts the reported ions is refused, since one of them is wrong:
#   SAR = Na / sqrt((Ca + Mg) / 2), all in meq/L.
# * Append-only: a correction is a new sample. The reader takes the latest eligible sample,
#   and a decision-grade correction replaces the sample it names.
#
# DECISION-02 (owner, 2026-12-23; docs/adr/ADR-0045): approval by risk. One specialist
# certifies a periodic result within the source's limit, as before. A decision-grade result
# that is outside the limit, that would lift a salinity block, or that corrects an approved
# result is stored as ``measured`` with ``pending_second_approval`` evidence; it becomes
# decision-grade only when a second specialist, a different user, approves it through the same
# route (``approves_sample_id``). A pending result above the limit blocks the gate at once: the
# second approval lifts blocks, it never delays one.
WQ_DECISION_GRADE_QUALITIES = frozenset({"field_validated", "certified"})
WQ_SAMPLED_AT_SKEW = timedelta(minutes=5)
#: A laboratory sample older than this is a typing error, not an observation.
WQ_EARLIEST_SAMPLED_AT = datetime(1950, 1, 1, tzinfo=UTC)
#: SAR from a laboratory is rounded; a difference above both bounds is a contradiction.
WQ_SAR_ABSOLUTE_TOLERANCE = Decimal("0.1")
WQ_SAR_RELATIVE_TOLERANCE = Decimal("0.05")

WQ_OBSERVATIONS = (
    "ec_ds_m",
    "ph",
    "sar",
    "chloride_mg_l",
    "boron_mg_l",
    "sodium_meq_l",
    "calcium_meq_l",
    "magnesium_meq_l",
)
WQ_IONS = ("sodium_meq_l", "calcium_meq_l", "magnesium_meq_l")


def _wq_value() -> Any:
    return Field(None, ge=0, allow_inf_nan=False, max_digits=12, decimal_places=6)


class WaterQualitySampleRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    #: Required for a sample; absent for an approval, which copies the pending sample.
    sampled_at: AwareDatetime | None = None
    quality: Literal["estimated", "measured", "field_validated", "certified"] = "measured"
    ec_ds_m: Decimal | None = _wq_value()
    ph: Decimal | None = Field(None, ge=0, le=14, allow_inf_nan=False)
    sar: Decimal | None = _wq_value()
    chloride_mg_l: Decimal | None = _wq_value()
    boron_mg_l: Decimal | None = _wq_value()
    sodium_meq_l: Decimal | None = _wq_value()
    calcium_meq_l: Decimal | None = _wq_value()
    magnesium_meq_l: Decimal | None = _wq_value()
    laboratory: str | None = Field(None, min_length=1, max_length=200)
    report_ref: str | None = Field(None, min_length=1, max_length=200)
    #: DECISION-02: a decision-grade correction of an approved sample of this source.
    corrects_sample_id: UUID | None = None
    #: DECISION-02: the second approval of a pending sample of this source; nothing else is sent.
    approves_sample_id: UUID | None = None
    #: DECISION-02 (owner, 2026-12-23): reject a late above-limit result; with ``reason`` only.
    rejects_sample_id: UUID | None = None
    reason: str | None = Field(None, min_length=1, max_length=500)


def sar_from_ions(sodium: Decimal, calcium: Decimal, magnesium: Decimal) -> Decimal | None:
    """Sodium adsorption ratio from meq/L concentrations; None when Ca + Mg is zero."""
    divalent = calcium + magnesium
    if divalent <= 0:
        return None
    return sodium / (divalent / 2).sqrt()


def water_quality_sample_problem(req: WaterQualitySampleRequest, now: datetime) -> str | None:
    """The reason the sample cannot be recorded, or None."""
    if req.approves_sample_id is not None:
        # The second specialist approves what the first certified, as stored; values sent with
        # an approval could silently differ from what the first approver saw.
        if req.model_fields_set - {"approves_sample_id"}:
            return "water_quality_approval_carries_no_values"
        return None
    if req.rejects_sample_id is not None:
        if req.model_fields_set - {"rejects_sample_id", "reason"}:
            return "water_quality_rejection_carries_no_values"
        if not (req.reason and req.reason.strip()):
            return "water_quality_rejection_needs_reason"
        return None
    if req.reason is not None:
        return "water_quality_reason_only_for_rejection"
    if req.sampled_at is None:
        return "water_quality_sampled_at_required"
    if all(getattr(req, name) is None for name in WQ_OBSERVATIONS):
        return "water_quality_no_observation"
    if req.sampled_at > now + WQ_SAMPLED_AT_SKEW:
        return "water_quality_sampled_in_future"
    if req.sampled_at < WQ_EARLIEST_SAMPLED_AT:
        return "water_quality_sampled_at_implausible"
    if req.quality in WQ_DECISION_GRADE_QUALITIES and not (req.laboratory and req.report_ref):
        return "water_quality_decision_grade_needs_laboratory_report"
    if req.corrects_sample_id is not None and req.quality not in WQ_DECISION_GRADE_QUALITIES:
        return "water_quality_correction_must_be_decision_grade"
    ions = [getattr(req, name) for name in WQ_IONS]
    if req.sar is not None and all(v is not None for v in ions):
        computed = sar_from_ions(*ions)
        if computed is None:
            return "water_quality_sar_undefined_for_ions"
        tolerance = max(WQ_SAR_ABSOLUTE_TOLERANCE, WQ_SAR_RELATIVE_TOLERANCE * computed)
        if abs(req.sar - computed) > tolerance:
            return "water_quality_sar_contradicts_ions"
    return None


# DECISION-02 risk reasons: any one of them needs a second, independent specialist.
WQ_RISK_OUTSIDE_LIMITS = "result_outside_approved_limits"
WQ_RISK_LIFTS_BLOCK = "lifts_salinity_block"
WQ_RISK_CORRECTION = "corrects_approved_result"


def water_quality_risk_reasons(
    req: WaterQualitySampleRequest,
    *,
    maximum_ec_ds_m: Decimal | None,
    source_hazard_blocked: bool,
) -> list[str]:
    """Why a decision-grade request needs a second approval; empty means one specialist.

    The only approved limit the schema holds is the source's ``maximum_allowed_ec_ds_m``, and
    the gate blocks above it, so "outside the limits" is EC above it. A source the gate blocks
    for salinity (its decision-grade EC, or a pending result, above the limit) is lifted only by
    an in-limit result, so that result is the lifting of a ban. A source with no limit has no
    approved limits for a result to leave, and the gate does not use its EC.
    """
    if req.quality not in WQ_DECISION_GRADE_QUALITIES:
        return []
    reasons = []
    if req.corrects_sample_id is not None:
        reasons.append(WQ_RISK_CORRECTION)
    if maximum_ec_ds_m is not None and req.ec_ds_m is not None:
        if req.ec_ds_m > maximum_ec_ds_m:
            reasons.append(WQ_RISK_OUTSIDE_LIMITS)
        elif source_hazard_blocked:
            reasons.append(WQ_RISK_LIFTS_BLOCK)
    return reasons


def water_quality_stored_quality(req: WaterQualitySampleRequest, risk_reasons: list[str]) -> str:
    """A high-risk result waits as ``measured``: never decision-grade on one approval."""
    if risk_reasons and req.quality in WQ_DECISION_GRADE_QUALITIES:
        return "measured"
    return req.quality


def water_quality_evidence(
    req: WaterQualitySampleRequest, actor_id: str, risk_reasons: list[str] | None = None
) -> dict[str, Any]:
    record: dict[str, Any] = {"writer": "wat11_water_quality_samples", "recorded_by": actor_id}
    if req.report_ref:
        record["report_ref"] = req.report_ref
    if req.corrects_sample_id is not None:
        record["corrects_sample_id"] = str(req.corrects_sample_id)
    if req.quality in WQ_DECISION_GRADE_QUALITIES:
        # The caller held DECISION_APPROVE: the route checks it before writing.
        if risk_reasons:
            record["pending_second_approval"] = True
            record["proposed_quality"] = req.quality
            record["first_approver"] = actor_id
            record["risk_reasons"] = list(risk_reasons)
        else:
            record["decision_grade_approved_by"] = actor_id
    return record


def water_quality_approval_problem(
    pending_evidence: dict[str, Any], approver_id: str
) -> tuple[int, str] | None:
    """Why ``approver_id`` cannot give the second approval, or None.

    Independence is by user id: the same user under another role is the same id and is refused.
    Two accounts of one person cannot be told apart here (no identity link in the schema).
    """
    if pending_evidence.get("pending_second_approval") is not True:
        return 409, "water_quality_sample_not_pending"
    first = pending_evidence.get("first_approver")
    if not first or pending_evidence.get("proposed_quality") not in WQ_DECISION_GRADE_QUALITIES:
        return 409, "water_quality_sample_not_pending"
    if approver_id in {first, pending_evidence.get("recorded_by")}:
        return 403, "water_quality_second_approver_must_differ"
    return None


def water_quality_approval_evidence(
    pending_id: str, pending_evidence: dict[str, Any], approver_id: str
) -> dict[str, Any]:
    record: dict[str, Any] = {
        "writer": "wat11_water_quality_samples",
        "recorded_by": approver_id,
        "approves_sample_id": pending_id,
        "first_approver": pending_evidence["first_approver"],
        "second_approver": approver_id,
        "risk_reasons": list(pending_evidence.get("risk_reasons") or []),
    }
    for key in ("report_ref", "corrects_sample_id"):
        if pending_evidence.get(key):
            record[key] = pending_evidence[key]
    return record


def water_quality_observed_columns(req: WaterQualitySampleRequest) -> list[str]:
    return [name for name in WQ_OBSERVATIONS if getattr(req, name) is not None]


WQ_DECISION_GRADE_QUALITY_LIST = sorted(DECISION_GRADE_SAMPLE_QUALITIES)
WQ_SOURCE_VISIBLE_SQL = "SELECT 1 FROM irrigation_water_sources WHERE id = $1::uuid"


# SQL shared with the binding reader (irrigation_source_binding.ACTIVE_BINDINGS_SQL), so the
# writer's risk classification and the gate read the same state. Both statements bind $2 to the
# evaluation instant and $3 to WQ_DECISION_GRADE_QUALITY_LIST.
#
def wq_not_rejected_sql(alias: str) -> str:
    """NOT EXISTS: a confirmed rejection (two specialists) of the row ``alias``. A rejected
    result is no evidence and no hazard; the row itself stays as it was recorded."""
    return f"""NOT EXISTS (
          SELECT 1 FROM irrigation_water_quality_samples rj
          WHERE rj.tenant_id = {alias}.tenant_id AND rj.water_source_id = {alias}.water_source_id
            AND rj.evidence->>'rejects_sample_id' = {alias}.id::text
            AND (rj.evidence->>'second_rejecter') IS NOT NULL
      )"""


# A decision-grade sample ``q`` counts until a decision-grade correction or a confirmed
# rejection of it exists.
WQ_ELIGIBLE_SAMPLE_SQL = f"""q.sampled_at <= $2
      AND q.quality = ANY($3::text[])
      AND NOT EXISTS (
          SELECT 1 FROM irrigation_water_quality_samples c
          WHERE c.tenant_id = q.tenant_id AND c.water_source_id = q.water_source_id
            AND c.quality = ANY($3::text[]) AND c.sampled_at <= $2
            AND c.evidence->>'corrects_sample_id' = q.id::text
      )
      AND {wq_not_rejected_sql("q")}"""


def wq_recorded_sql(alias: str) -> str:
    """When a row was written, in write order. The writer stamps ``recorded_at`` with
    clock_timestamp() under the per-source lock, so it orders writes as they happened;
    ``created_at`` is the transaction start (v170 DEFAULT NOW()), which a transaction that
    started earlier but wrote later would get wrong (re-review of #2003, N2). Rows from before
    this stamp fall back to created_at."""
    return f"COALESCE(({alias}.evidence->>'recorded_at')::timestamptz, {alias}.created_at)"


def _wq_reconciled_sql(target: str, sampled: str) -> str:
    """EXISTS r: decision-grade salinity evidence (EC present, not corrected away, taken by the
    evaluation instant $2) written after ``target`` and satisfying ``sampled`` (a condition on
    r.sampled_at versus the target's). Evidence written before a hazard never clears it, so a
    sample cannot be placed ahead of a hazard to hide it (re-review of #2003, N1)."""
    return f"""EXISTS (
          SELECT 1 FROM irrigation_water_quality_samples r
          WHERE r.tenant_id = {target}.tenant_id AND r.water_source_id = {target}.water_source_id
            AND r.quality = ANY($3::text[]) AND r.sampled_at <= $2
            AND r.ec_ds_m IS NOT NULL
            AND {sampled}
            AND {wq_recorded_sql("r")} > {wq_recorded_sql(target)}
            AND {wq_not_rejected_sql("r")}
            AND NOT EXISTS (
                SELECT 1 FROM irrigation_water_quality_samples rc
                WHERE rc.tenant_id = r.tenant_id AND rc.water_source_id = r.water_source_id
                  AND rc.quality = ANY($3::text[]) AND rc.sampled_at <= $2
                  AND rc.evidence->>'corrects_sample_id' = r.id::text
            )
      )"""


def wq_pending_hazard_sql(tenant: str, source: str, maximum_ec: str) -> str:
    """EXISTS: a certified result above the limit awaits its second approval and no salinity
    evidence sampled after it was written after it. Arguments are SQL expressions of the
    enclosing statement, never input."""
    return f"""EXISTS (
    SELECT 1 FROM irrigation_water_quality_samples p
    WHERE p.tenant_id = {tenant} AND p.water_source_id = {source}
      AND p.sampled_at <= $2
      AND p.evidence->>'pending_second_approval' = 'true'
      AND p.ec_ds_m > {maximum_ec}
      AND {wq_not_rejected_sql("p")}
      AND NOT EXISTS (
          SELECT 1 FROM irrigation_water_quality_samples ap
          WHERE ap.tenant_id = p.tenant_id AND ap.water_source_id = p.water_source_id
            AND ap.evidence->>'approves_sample_id' = p.id::text
      )
      AND NOT {_wq_reconciled_sql("p", "r.sampled_at > p.sampled_at")}
)"""


def wq_salinity_evidence_set_sql(tenant: str, source: str) -> str:
    """The salinity evidence of a source as of $2 (decision-grade, EC present, not corrected
    or rejected away): its times and write stamps, for matching many readings in one pass."""
    return f"""SELECT r.sampled_at, {wq_recorded_sql("r")} AS recorded
        FROM irrigation_water_quality_samples r
        WHERE r.tenant_id = {tenant} AND r.water_source_id = {source}
          AND r.quality = ANY($3::text[]) AND r.sampled_at <= $2
          AND r.ec_ds_m IS NOT NULL
          AND {wq_not_rejected_sql("r")}
          AND NOT EXISTS (
              SELECT 1 FROM irrigation_water_quality_samples rc
              WHERE rc.tenant_id = r.tenant_id AND rc.water_source_id = r.water_source_id
                AND rc.quality = ANY($3::text[]) AND rc.sampled_at <= $2
                AND rc.evidence->>'corrects_sample_id' = r.id::text
          )"""


def wq_unvalidated_hazard_sql(tenant: str, source: str, maximum_ec: str) -> str:
    """EXISTS: an estimated/measured reading above the limit (not a pending certified result)
    that no specialist has validated: no salinity evidence taken at the same time or later was
    written after it. The evidence is gathered once, so a flood of readings costs one pass.
    Arguments are SQL expressions of the enclosing statement."""
    return f"""EXISTS (
    WITH evidence AS MATERIALIZED (
        {wq_salinity_evidence_set_sql(tenant, source)}
    )
    SELECT 1 FROM irrigation_water_quality_samples u
    WHERE u.tenant_id = {tenant} AND u.water_source_id = {source}
      AND u.sampled_at <= $2
      AND NOT (u.quality = ANY($3::text[]))
      AND u.evidence->>'pending_second_approval' IS DISTINCT FROM 'true'
      AND u.ec_ds_m > {maximum_ec}
      AND NOT EXISTS (
          SELECT 1 FROM evidence
          WHERE evidence.sampled_at >= u.sampled_at
            AND evidence.recorded > {wq_recorded_sql("u")}
      )
)"""


# Only a decision-grade sample that carries EC is salinity evidence: one without EC (pH only,
# say) stays decision-grade for its own parameters but neither lifts a salinity block nor
# validates an unvalidated reading (review of #2003). Both statements bound hazards by it.
WQ_SALINITY_EVIDENCE_SQL = "q.ec_ds_m IS NOT NULL"
# The latest salinity evidence: newest sampled_at, and at equal times the highest EC, so
# conflicting results taken together resolve toward the block (review of #2003, M4).
WQ_EVIDENCE_ORDER_SQL = "q.sampled_at DESC, q.ec_ds_m DESC, q.id ASC"


# DECISION-02 (owner, 2026-12-23): the preventive stop is never prevented or delayed; its abuse
# is monitored. A recorder whose unvalidated above-limit readings on one source, dated within
# the window, were cleared by a specialist's in-limit result at least this many times is
# flagged for review by a specialist and the owner. The flag never changes a verdict.
WQ_STOP_REVIEW_MIN_COUNT = 3
WQ_STOP_REVIEW_WINDOW_HOURS = 24


def wq_stop_review_sql(tenant: str, source: str, maximum_ec: str) -> str:
    """The recorders to review (text[], sorted; empty when none). The in-limit specialist
    results that can clear a reading are gathered once (they are few) and every reading in the
    window is matched against them, so a flood of readings costs one pass, not one scan each.
    Arguments are SQL expressions of the enclosing statement, never input."""
    window = f"$2 - make_interval(hours => {int(WQ_STOP_REVIEW_WINDOW_HOURS)})"
    return f"""COALESCE((
    WITH cleared_by AS MATERIALIZED (
        SELECT r.sampled_at, {wq_recorded_sql("r")} AS recorded
        FROM irrigation_water_quality_samples r
        WHERE r.tenant_id = {tenant} AND r.water_source_id = {source}
          AND r.quality = ANY($3::text[]) AND r.sampled_at <= $2 AND r.sampled_at > {window}
          AND r.ec_ds_m IS NOT NULL AND r.ec_ds_m <= {maximum_ec}
          AND {wq_not_rejected_sql("r")}
          AND NOT EXISTS (
              SELECT 1 FROM irrigation_water_quality_samples rc
              WHERE rc.tenant_id = r.tenant_id AND rc.water_source_id = r.water_source_id
                AND rc.quality = ANY($3::text[]) AND rc.sampled_at <= $2
                AND rc.evidence->>'corrects_sample_id' = r.id::text
          )
    )
    SELECT array_agg(f.recorder ORDER BY f.recorder) FROM (
        SELECT u.evidence->>'recorded_by' AS recorder
        FROM irrigation_water_quality_samples u
        WHERE u.tenant_id = {tenant} AND u.water_source_id = {source}
          AND u.sampled_at <= $2 AND u.sampled_at > {window}
          AND NOT (u.quality = ANY($3::text[]))
          AND u.evidence->>'pending_second_approval' IS DISTINCT FROM 'true'
          AND u.ec_ds_m > {maximum_ec}
          AND EXISTS (
              SELECT 1 FROM cleared_by
              WHERE cleared_by.sampled_at >= u.sampled_at
                AND cleared_by.recorded > {wq_recorded_sql("u")}
          )
        GROUP BY 1
        HAVING count(*) >= {int(WQ_STOP_REVIEW_MIN_COUNT)}
    ) f
), ARRAY[]::text[])"""


def wq_late_hazard_sql(tenant: str, source: str, maximum_ec: str, latest_id: str) -> str:
    """EXISTS: an approved (decision-grade) result above the limit, other than the latest
    salinity evidence (``latest_id``), not corrected away, that no salinity evidence written
    after it has reconciled. Every such later result was classified while this block stood,
    so it needed two specialists. Arguments are SQL expressions of the enclosing statement."""
    return f"""EXISTS (
    SELECT 1 FROM irrigation_water_quality_samples h
    WHERE h.tenant_id = {tenant} AND h.water_source_id = {source}
      AND h.sampled_at <= $2
      AND h.quality = ANY($3::text[])
      AND {wq_not_rejected_sql("h")}
      AND h.ec_ds_m > {maximum_ec}
      AND ({latest_id} IS NULL OR h.id <> {latest_id})
      AND NOT EXISTS (
          SELECT 1 FROM irrigation_water_quality_samples hc
          WHERE hc.tenant_id = h.tenant_id AND hc.water_source_id = h.water_source_id
            AND hc.quality = ANY($3::text[]) AND hc.sampled_at <= $2
            AND hc.evidence->>'corrects_sample_id' = h.id::text
      )
      AND NOT {_wq_reconciled_sql("h", "true")}
)"""


# Every instant in (now, horizon] at which a sample of the source is dated: the writer checks
# the block state at each of them and at both ends ($1 source, $2 now, $3 horizon; RLS scopes).
# Only rows that can change the writer's block state mark an instant: decision-grade rows
# (evidence, approved results, approvals, corrections) and pending certified results. Readings
# that are not decision-grade do not enter the writer's state, so a flood of them adds no work
# (re-review of #2003, N-b). No upper bound: every such row dated after the start counts, so a
# stale or late start cannot leave one out (N-a). ($1 source, $2 start, $3 qualities.)
WQ_STATE_INSTANTS_SQL = """
SELECT DISTINCT sampled_at FROM irrigation_water_quality_samples
WHERE water_source_id = $1::uuid AND sampled_at > $2
  AND (quality = ANY($3::text[]) OR evidence->>'pending_second_approval' = 'true')
"""

# The source's limit and whether the gate blocks it for salinity at $2 ($1 = source id). Only a
# specialist's result (decision-grade or pending) makes a block whose lifting needs two people;
# an unvalidated reading is cleared by one specialist's newer in-limit result (owner decision).
WQ_SOURCE_STATE_SQL = f"""
SELECT s.maximum_allowed_ec_ds_m,
       COALESCE(latest.ec_ds_m > s.maximum_allowed_ec_ds_m, false)
       OR {wq_pending_hazard_sql("s.tenant_id", "s.id", "s.maximum_allowed_ec_ds_m")}
       OR {wq_late_hazard_sql("s.tenant_id", "s.id", "s.maximum_allowed_ec_ds_m", "latest.id")}
       AS hazard_blocked
FROM irrigation_water_sources s
LEFT JOIN LATERAL (
    SELECT q.id, q.ec_ds_m, q.sampled_at
    FROM irrigation_water_quality_samples q
    WHERE q.tenant_id = s.tenant_id AND q.water_source_id = s.id
      AND {WQ_ELIGIBLE_SAMPLE_SQL}
      AND {WQ_SALINITY_EVIDENCE_SQL}
    ORDER BY {WQ_EVIDENCE_ORDER_SQL}
    LIMIT 1
) latest ON true
WHERE s.id = $1::uuid
"""

WQ_CORRECTION_TARGET_SQL = """
SELECT q.water_source_id, q.sampled_at, q.quality,
       EXISTS (
           SELECT 1 FROM irrigation_water_quality_samples c
           WHERE c.tenant_id = q.tenant_id AND c.water_source_id = q.water_source_id
             AND c.quality = ANY($2::text[])
             AND c.evidence->>'corrects_sample_id' = q.id::text
       ) AS corrected
FROM irrigation_water_quality_samples q
WHERE q.id = $1::uuid
"""

WQ_PENDING_SAMPLE_SQL = """
SELECT q.water_source_id, q.evidence, to_jsonb(q) AS sample
FROM irrigation_water_quality_samples q
WHERE q.id = $1::uuid
"""

WQ_RETURNING = "id, water_source_id, sampled_at, quality, laboratory, evidence, created_at"

# DECISION-02 rejection of a late above-limit result. The target ``t`` with what decides
# whether it is late: the source's limit, the latest salinity evidence at $2 and whether it was
# approved. ($1 target, $2 the database clock, $3 qualities.)
WQ_REJECTION_TARGET_SQL = f"""
SELECT t.id, t.water_source_id, t.quality, t.ec_ds_m, t.sampled_at, t.evidence,
       s.maximum_allowed_ec_ds_m,
       latest.id AS latest_id, latest.sampled_at AS latest_sampled_at,
       EXISTS (
           SELECT 1 FROM irrigation_water_quality_samples ap
           WHERE ap.tenant_id = t.tenant_id AND ap.water_source_id = t.water_source_id
             AND ap.evidence->>'approves_sample_id' = t.id::text
       ) AS approved
FROM irrigation_water_quality_samples t
JOIN irrigation_water_sources s ON s.id = t.water_source_id AND s.tenant_id = t.tenant_id
LEFT JOIN LATERAL (
    SELECT q.id, q.sampled_at
    FROM irrigation_water_quality_samples q
    WHERE q.tenant_id = t.tenant_id AND q.water_source_id = t.water_source_id
      AND {WQ_ELIGIBLE_SAMPLE_SQL}
      AND q.ec_ds_m IS NOT NULL
    ORDER BY q.sampled_at DESC, q.ec_ds_m DESC, q.id ASC
    LIMIT 1
) latest ON true
WHERE t.id = $1::uuid
"""

WQ_REJECTIONS_OF_SQL = f"""
SELECT {WQ_RETURNING}
FROM irrigation_water_quality_samples
WHERE water_source_id = $1::uuid AND evidence->>'rejects_sample_id' = $2
ORDER BY (evidence->>'second_rejecter') IS NULL, created_at, id
"""

WQ_APPROVAL_OF_SQL = f"""
SELECT {WQ_RETURNING}, to_jsonb(irrigation_water_quality_samples) AS sample
FROM irrigation_water_quality_samples
WHERE water_source_id = $1::uuid AND evidence->>'approves_sample_id' = $2
ORDER BY created_at, id
LIMIT 1
"""


# Stamped at insert, under the per-source lock: the write order wq_recorded_sql compares.
WQ_RECORDED_AT_SQL = "jsonb_build_object('recorded_at', clock_timestamp())"


def water_quality_insert_sql(columns: list[str]) -> str:
    """The INSERT for the observed columns only, so a missing ion column (v312 not yet
    applied) refuses only a sample that carries ions."""
    names = ["tenant_id", "water_source_id", "sampled_at", "quality", "laboratory", "evidence"]
    names += columns
    params = ", ".join(
        ["$1::uuid", "$2::uuid", "$3", "$4", "$5", f"$6::jsonb || {WQ_RECORDED_AT_SQL}"]
        + [f"${i}" for i in range(7, 7 + len(columns))]
    )
    return (
        f"INSERT INTO irrigation_water_quality_samples ({', '.join(names)}) "
        f"VALUES ({params}) RETURNING {WQ_RETURNING}"
    )


def water_quality_approval_insert_sql(columns: list[str]) -> str:
    """Copy the pending sample's own values, in SQL, into its decision-grade row: no value is
    re-sent or re-parsed. ``columns`` must come from WQ_OBSERVATIONS."""
    unknown = set(columns) - set(WQ_OBSERVATIONS)
    if unknown:
        raise ValueError(f"not an observation column: {sorted(unknown)}")
    names = ["tenant_id", "water_source_id", "sampled_at", "quality", "laboratory", "evidence"]
    copied = [
        "tenant_id",
        "water_source_id",
        "sampled_at",
        "$2",
        "laboratory",
        f"$3::jsonb || {WQ_RECORDED_AT_SQL}",
    ]
    return (
        f"INSERT INTO irrigation_water_quality_samples ({', '.join(names + columns)}) "
        f"SELECT {', '.join(copied + columns)} FROM irrigation_water_quality_samples "
        f"WHERE id = $1::uuid RETURNING {WQ_RETURNING}"
    )


# A rejection record: a new row with no observation (never evidence, never a hazard) at the
# target's time; the rejected row is not modified.
WQ_REJECTION_INSERT_SQL = f"""
INSERT INTO irrigation_water_quality_samples
    (tenant_id, water_source_id, sampled_at, quality, evidence)
VALUES ($1::uuid, $2::uuid, $3, 'estimated', $4::jsonb || {WQ_RECORDED_AT_SQL})
RETURNING {WQ_RETURNING}
"""


def water_quality_rejection_problem(target: Any, *, source_id: str) -> tuple[int, str] | None:
    """Why the target cannot be rejected, or None. Only a late above-limit specialist result:
    an approved one that is not the latest salinity evidence, or a pending certified one
    sampled before it. A validated block that is the latest evidence is not late."""
    if target is None or str(target["water_source_id"]) != source_id:
        return 404, "water_quality_sample_not_found"
    limit, ec = target["maximum_allowed_ec_ds_m"], target["ec_ds_m"]
    if limit is None or ec is None or ec <= limit or target["latest_id"] is None:
        return 409, "water_quality_rejection_target_not_late"
    evidence = _jsonb(target["evidence"])
    if target["quality"] in WQ_DECISION_GRADE_QUALITIES:
        if target["latest_id"] == target["id"]:
            return 409, "water_quality_rejection_target_not_late"
        if target["sampled_at"] > target["latest_sampled_at"]:
            return 409, "water_quality_rejection_target_not_late"
        return None
    pending = evidence.get("pending_second_approval") is True and not target["approved"]
    if pending and target["sampled_at"] < target["latest_sampled_at"]:
        return None
    return 409, "water_quality_rejection_target_not_late"


def water_quality_lock_key(tenant_id: str, source_id: str) -> int:
    """Per-source advisory lock: classification, recording and approval of one source run one
    at a time, so two approvals cannot both write and a lift cannot race a hazard."""
    digest = hashlib.sha256(f"wat11-water-quality:{tenant_id}:{source_id}".encode()).digest()
    return int.from_bytes(digest[:8], "big", signed=True)


class WaterQualityRefused(Exception):
    def __init__(self, status: int, error: str):
        super().__init__(error)
        self.status = status
        self.error = error


def _jsonb(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return value
    return json.loads(value) if value else {}


def _wq_response(row: Any, observed: list[str]) -> dict[str, Any]:
    evidence = _jsonb(row["evidence"])
    out = {
        "sample_id": str(row["id"]),
        "water_source_id": str(row["water_source_id"]),
        "sampled_at": row["sampled_at"].isoformat(),
        "quality": row["quality"],
        "laboratory": row["laboratory"],
        "decision_grade": row["quality"] in WQ_DECISION_GRADE_QUALITIES,
        "observed": observed,
        "created_at": row["created_at"].isoformat(),
        "pending_second_approval": evidence.get("pending_second_approval") is True,
        "risk_reasons": list(evidence.get("risk_reasons") or []),
    }
    if "approves_sample_id" in evidence:
        out["approves_sample_id"] = evidence["approves_sample_id"]
        out["first_approver"] = evidence.get("first_approver")
        out["second_approver"] = evidence.get("second_approver")
    return out


async def record_water_quality(
    conn: Any,
    req: WaterQualitySampleRequest,
    *,
    tenant_id: str,
    source_id: str,
    actor_id: str,
    now: datetime,
) -> dict[str, Any]:
    """Record a sample, or the second approval of a pending one, under the source lock.

    ``conn`` is tenant-scoped (RLS) and inside a transaction. Raises WaterQualityRefused.
    """
    if await conn.fetchval(WQ_SOURCE_VISIBLE_SQL, source_id) is None:
        raise WaterQualityRefused(404, "water source not found")
    await conn.execute(
        "SELECT pg_advisory_xact_lock($1)", water_quality_lock_key(tenant_id, source_id)
    )
    # Read under the lock, so the classification sees every earlier write to this source.
    # Classify over every instant the new sample could matter at, so the writer is never looser
    # than the reader at any instant (re-review of #2003, F1/N1/N-a). The start is the earlier
    # of the caller's clock and the database clock read now, under the lock: a caller's `now`
    # taken before the pool wait and the lock, or a clock running ahead, cannot skip a row.
    # The state changes only where a decision-grade or pending certified row is dated, so it is
    # checked at the start and at each such instant after it, with no upper bound; that covers
    # every sampled_at the writer accepts (up to the clock skew ahead) and any row beyond it.
    db_now = await conn.fetchval("SELECT clock_timestamp()")
    start = min(now, db_now)
    instants = {start}
    instants.update(
        row["sampled_at"]
        for row in await conn.fetch(
            WQ_STATE_INSTANTS_SQL, source_id, start, WQ_DECISION_GRADE_QUALITY_LIST
        )
    )
    states = [
        await conn.fetchrow(WQ_SOURCE_STATE_SQL, source_id, at, WQ_DECISION_GRADE_QUALITY_LIST)
        for at in sorted(instants)
    ]
    state = {
        "maximum_allowed_ec_ds_m": states[0]["maximum_allowed_ec_ds_m"],
        "hazard_blocked": any(bool(st["hazard_blocked"]) for st in states),
    }
    if req.approves_sample_id is not None:
        return await _approve(conn, str(req.approves_sample_id), source_id, actor_id)
    if req.rejects_sample_id is not None:
        return await _reject(
            conn, req, tenant_id=tenant_id, source_id=source_id, actor_id=actor_id, now=db_now
        )

    if req.corrects_sample_id is not None:
        target = await conn.fetchrow(
            WQ_CORRECTION_TARGET_SQL, str(req.corrects_sample_id), WQ_DECISION_GRADE_QUALITY_LIST
        )
        if target is None or str(target["water_source_id"]) != source_id:
            raise WaterQualityRefused(404, "water_quality_correction_target_not_found")
        if target["quality"] not in WQ_DECISION_GRADE_QUALITIES:
            raise WaterQualityRefused(409, "water_quality_correction_target_not_approved")
        if target["corrected"]:
            raise WaterQualityRefused(409, "water_quality_sample_already_corrected")
        if target["sampled_at"] != req.sampled_at:
            raise WaterQualityRefused(422, "water_quality_correction_sampled_at_mismatch")

    risk = water_quality_risk_reasons(
        req,
        maximum_ec_ds_m=state["maximum_allowed_ec_ds_m"],
        source_hazard_blocked=bool(state["hazard_blocked"]),
    )
    columns = water_quality_observed_columns(req)
    row = await conn.fetchrow(
        water_quality_insert_sql(columns),
        tenant_id,
        source_id,
        req.sampled_at,
        water_quality_stored_quality(req, risk),
        req.laboratory,
        json.dumps(water_quality_evidence(req, actor_id, risk)),
        *[getattr(req, name) for name in columns],
    )
    return _wq_response(row, columns)


def _observed_in(sample: Any) -> list[str]:
    values = _jsonb(sample)
    return [name for name in WQ_OBSERVATIONS if values.get(name) is not None]


async def _approve(conn: Any, pending_id: str, source_id: str, approver_id: str) -> dict[str, Any]:
    pending = await conn.fetchrow(WQ_PENDING_SAMPLE_SQL, pending_id)
    # Another tenant's sample is invisible (RLS); another source's is refused the same way.
    if pending is None or str(pending["water_source_id"]) != source_id:
        raise WaterQualityRefused(404, "water_quality_sample_not_found")
    evidence = _jsonb(pending["evidence"])
    rejected = await conn.fetch(WQ_REJECTIONS_OF_SQL, source_id, pending_id)
    if any(_jsonb(r["evidence"]).get("second_rejecter") for r in rejected):
        raise WaterQualityRefused(409, "water_quality_sample_rejected")
    problem = water_quality_approval_problem(evidence, approver_id)
    if problem is not None:
        raise WaterQualityRefused(*problem)
    existing = await conn.fetchrow(WQ_APPROVAL_OF_SQL, source_id, pending_id)
    if existing is not None:
        # Approved already: the same decision-grade row, never a second one.
        return {
            **_wq_response(existing, _observed_in(existing["sample"])),
            "already_approved": True,
        }
    columns = _observed_in(pending["sample"])
    row = await conn.fetchrow(
        water_quality_approval_insert_sql(columns),
        pending_id,
        evidence["proposed_quality"],
        json.dumps(water_quality_approval_evidence(pending_id, evidence, approver_id)),
    )
    return {**_wq_response(row, columns), "already_approved": False}


def _rejection_response(row: Any, *, already: bool) -> dict[str, Any]:
    evidence = _jsonb(row["evidence"])
    return {
        **_wq_response(row, []),
        "rejects_sample_id": evidence.get("rejects_sample_id"),
        "rejection_confirmed": evidence.get("second_rejecter") is not None,
        "first_rejecter": evidence.get("first_rejecter"),
        "second_rejecter": evidence.get("second_rejecter"),
        "reason": evidence.get("reason"),
        "already_rejected": already,
    }


async def _reject(
    conn: Any,
    req: WaterQualitySampleRequest,
    *,
    tenant_id: str,
    source_id: str,
    actor_id: str,
    now: datetime,
) -> dict[str, Any]:
    """DECISION-02 (owner, 2026-12-23): two independent specialists reject a late above-limit
    result. The first request is pending and the block stays; a second, different user confirms
    it and only that result stops counting (wq_not_rejected_sql). Nothing else is lifted, and
    the rejected row is never modified. Runs under the per-source lock (record_water_quality).
    """
    target_id = str(req.rejects_sample_id)
    target = await conn.fetchrow(
        WQ_REJECTION_TARGET_SQL, target_id, now, WQ_DECISION_GRADE_QUALITY_LIST
    )
    rejections = await conn.fetch(WQ_REJECTIONS_OF_SQL, source_id, target_id)
    confirmed = [r for r in rejections if _jsonb(r["evidence"]).get("second_rejecter")]
    if target is not None and str(target["water_source_id"]) == source_id and confirmed:
        return _rejection_response(confirmed[0], already=True)
    problem = water_quality_rejection_problem(target, source_id=source_id)
    if problem is not None:
        raise WaterQualityRefused(*problem)
    record: dict[str, Any] = {
        "writer": "wat11_water_quality_samples",
        "recorded_by": actor_id,
        "rejects_sample_id": target_id,
        "reason": req.reason.strip(),
    }
    if rejections:
        first = _jsonb(rejections[0]["evidence"])
        if actor_id == first.get("first_rejecter"):
            # The same user under another role is the same id: independence is refused.
            raise WaterQualityRefused(403, "water_quality_second_rejecter_must_differ")
        record.update(
            first_rejecter=first.get("first_rejecter"),
            second_rejecter=actor_id,
            confirms_rejection_id=str(rejections[0]["id"]),
            first_reason=first.get("reason"),
        )
    else:
        record.update(first_rejecter=actor_id, pending_second_rejection=True)
    row = await conn.fetchrow(
        WQ_REJECTION_INSERT_SQL, tenant_id, source_id, target["sampled_at"], json.dumps(record)
    )
    return _rejection_response(row, already=False)
