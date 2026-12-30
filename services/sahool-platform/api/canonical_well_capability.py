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

from fastapi import HTTPException
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, StrictBool

from api.farm_scope import water_source_accessible, water_source_scopes
from api.idempotency import request_digest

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
# also stops use of the source until a specialist's decision-grade EC result, taken at the same
# time or later, is written after it.
WATER_QUALITY_UNVALIDATED_HAZARD = "WATER_QUALITY_UNVALIDATED_HAZARD"
# An approved result above the limit, other than the latest salinity evidence, blocks until a
# decision-grade EC result written after it reconciles it. One whose correction was rejected
# counts again from that rejection.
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

    DECISION-02, as wq_source_state_sql decides them: ``pending_hazard_present`` when a certified
    result above the limit awaits its second approval (WATER_QUALITY_HAZARD_PENDING_APPROVAL);
    ``unvalidated_hazard_present`` when no specialist has validated an estimated/measured reading
    above it (WATER_QUALITY_UNVALIDATED_HAZARD); ``late_hazard_present`` when an approved result
    above it, other than the latest evidence, is not reconciled
    (WATER_QUALITY_LATE_RESULT_UNRECONCILED). Each blocks whatever the selected sample says.
    ``stop_review_recorders`` only passes through to the verdict.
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
# second approval lifts blocks, it never delays one. What two people approve clears only what
# was written before the first of them certified it.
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


def water_quality_id(value: Any) -> str:
    """One spelling per id, for the lock key and for comparing people: a UUID in its canonical
    form (upper case, braces, ``urn:uuid:`` and no dashes are the same id), else the text."""
    text = str(value or "").strip()
    try:
        return str(UUID(text))
    except ValueError:
        return text


def water_quality_sample_problem(req: WaterQualitySampleRequest, now: datetime) -> str | None:
    """The reason the sample cannot be recorded, or None."""
    if any("\x00" in (text or "") for text in (req.laboratory, req.report_ref, req.reason)):
        return "water_quality_text_has_nul"  # PostgreSQL text and jsonb cannot store it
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
    if req.quality in WQ_DECISION_GRADE_QUALITIES and not (
        (req.laboratory or "").strip() and (req.report_ref or "").strip()
    ):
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
    earlier = {water_quality_id(first), water_quality_id(pending_evidence.get("recorded_by"))}
    if water_quality_id(approver_id) in earlier:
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
WQ_SOURCE_LIMIT_SQL = (
    "SELECT maximum_allowed_ec_ds_m FROM irrigation_water_sources WHERE id = $1::uuid"
)


# SQL shared by the binding reader (irrigation_source_binding.ACTIVE_BINDINGS_SQL) and the
# writer, so the writer's classification and the gate read one state from one definition.
# Every statement binds $2 to the evaluation instant and $3 to WQ_DECISION_GRADE_QUALITY_LIST.
# ``tenant``, ``source`` and ``maximum_ec`` are SQL expressions of the enclosing statement,
# never input. The samples of a source are read once and every rule is a set or window
# operation over them, with no join, so the cost is one sort and does not depend on the
# planner's row estimates (review of #2003 at 9a111992, N2).


def wq_recorded_sql(alias: str) -> str:
    """When a row was written, in write order. The writer stamps ``recorded_at`` with
    clock_timestamp() at insert, which orders writes as they happened; ``created_at`` is the
    transaction start (v170 DEFAULT NOW()), which a transaction that started earlier but wrote
    later would get wrong (re-review of #2003, N2). Rows from before this stamp fall back to
    created_at. Decision-grade, approval and rejection rows are stamped under the per-source
    lock; a stop takes no lock (record_water_quality)."""
    return f"COALESCE(({alias}.evidence->>'recorded_at')::timestamptz, {alias}.created_at)"


def wq_stamp_sql(tenant: str, source: str) -> str:
    """The stamp wq_recorded_sql compares, taken at insert: the clock, or just after the source's
    last write when the clock was set back since, so that evidence stamped by a clock running
    ahead never looks newer than a hazard written after it."""
    return f"""jsonb_build_object('recorded_at', GREATEST(clock_timestamp(), (
        SELECT max({wq_recorded_sql("w")}) + interval '1 microsecond'
        FROM irrigation_water_quality_samples w
        WHERE w.tenant_id = {tenant} AND w.water_source_id = {source}
    )))"""


def wq_judged_samples_ctes(tenant: str, source: str) -> str:
    """The CTE ``judged``: every sample of one source with what decides whether it counts.

    The only definition of these, for the reader and the writer:

    * ``rejected``: two specialists rejected it. It is no evidence and no hazard, and it
      corrects nothing.
    * ``corrected``: a live correction replaces it, that is a decision-grade sample that names
      it and is not rejected itself. When a correction is rejected, the sample it corrected
      counts again (review of #2003 at 9a111992, B1), and ``reinstated`` is the time of that
      rejection. A correction without EC does not replace a sample with EC: a missing
      measurement is not the absence of a hazard. The writer refuses one; for a row that is
      there already, ``ec_withdrawn`` marks its target, whose EC then only blocks
      (wq_source_state_sql).
    * ``approved``: a second specialist approved it (pending samples only).
    * ``evidence``: decision-grade salinity evidence, a sample that carries EC. One without EC
      (pH only, say) stays decision-grade for its own parameters but neither lifts a salinity
      block nor validates a reading (review of #2003).
    * ``awaiting``: a certified result awaiting its second approval.
    * ``two_person`` and ``clears_from``: a result approved by two clears only what was written
      before both acts, so its time as evidence is that of the first certification, never the
      approval's (review of #2003 at 402994ad, F1).

    A correction has its target's sampled_at (the writer enforces it), so these do not depend
    on the evaluation instant.
    """
    rejected, approved = "(SELECT rejected FROM marks)", "(SELECT approved FROM marks)"
    live, bare = "(SELECT live FROM corrections)", "(SELECT bare FROM corrections)"
    return f"""samples AS MATERIALIZED (
        SELECT q.id, q.id::text AS key, q.sampled_at, q.quality, q.ec_ds_m,
               q.quality = ANY($3::text[]) AS decision_grade,
               q.evidence->>'pending_second_approval' IS NOT DISTINCT FROM 'true' AS pending,
               q.evidence->>'recorded_by' AS recorder,
               q.evidence->>'corrects_sample_id' AS corrects,
               q.evidence->>'approves_sample_id' AS approves,
               CASE WHEN q.evidence->>'second_rejecter' IS NOT NULL
                    THEN q.evidence->>'rejects_sample_id' END AS rejects,
               {wq_recorded_sql("q")} AS recorded
        FROM irrigation_water_quality_samples q
        WHERE q.tenant_id = {tenant} AND q.water_source_id = {source}
    ),
    marks AS MATERIALIZED (
        SELECT COALESCE(jsonb_object_agg(rejects, recorded ORDER BY recorded)
                        FILTER (WHERE rejects IS NOT NULL), '{{}}') AS rejected,
               COALESCE(jsonb_object_agg(approves, true)
                        FILTER (WHERE approves IS NOT NULL), '{{}}') AS approved,
               COALESCE(jsonb_object_agg(key, recorded)
                        FILTER (WHERE pending), '{{}}') AS certified
        FROM samples
    ),
    corrections AS MATERIALIZED (
        SELECT COALESCE(jsonb_object_agg(c.corrects, true)
                        FILTER (WHERE c.ec_ds_m IS NOT NULL AND NOT {rejected} ? c.key),
                        '{{}}') AS live,
               COALESCE(jsonb_object_agg(c.corrects, true)
                        FILTER (WHERE c.ec_ds_m IS NULL AND NOT {rejected} ? c.key),
                        '{{}}') AS bare,
               COALESCE(jsonb_object_agg(c.corrects, {rejected}->c.key
                                         ORDER BY ({rejected}->>c.key)::timestamptz)
                        FILTER (WHERE {rejected} ? c.key), '{{}}') AS dropped
        FROM samples c
        WHERE c.decision_grade AND c.corrects IS NOT NULL
    ),
    judged AS MATERIALIZED (
        SELECT s.id, s.sampled_at, s.quality, s.ec_ds_m, s.decision_grade, s.pending,
               s.recorder, s.recorded,
               s.approves IS NOT NULL AS two_person,
               LEAST(s.recorded, CASE WHEN s.approves IS NOT NULL THEN
                   ((SELECT certified FROM marks)->>s.approves)::timestamptz END) AS clears_from,
               {rejected} ? s.key AS rejected,
               {live} ? s.key OR (s.ec_ds_m IS NULL AND {bare} ? s.key) AS corrected,
               s.ec_ds_m IS NOT NULL AND {bare} ? s.key AS ec_withdrawn,
               ((SELECT dropped FROM corrections)->>s.key)::timestamptz AS reinstated,
               s.decision_grade AND s.ec_ds_m IS NOT NULL
                   AND NOT {rejected} ? s.key AND NOT {live} ? s.key AS evidence,
               s.pending AND NOT {rejected} ? s.key AND NOT {approved} ? s.key AS awaiting
        FROM samples s
    )"""


# The latest salinity evidence: newest sampled_at, and at equal times the highest EC, so
# conflicting results taken together resolve toward the block (review of #2003, M4).
WQ_EVIDENCE_ORDER_SQL = "j.sampled_at DESC, j.ec_ds_m DESC, j.id ASC"

# DECISION-02 (owner, 2026-12-23): the preventive stop is never prevented or delayed; its abuse
# is monitored. A recorder with at least this many unvalidated above-limit readings on one
# source, written within the window and since cleared by a specialist's in-limit result, is
# listed for review by a specialist and the owner. The window is over the write time, so a
# backdated reading counts. The list never changes a verdict.
WQ_STOP_REVIEW_MIN_COUNT = 3
WQ_STOP_REVIEW_WINDOW_HOURS = 24


def wq_source_state_sql(tenant: str, source: str, maximum_ec: str) -> str:
    """One row: what the samples of a source say at $2, for the reader and the writer.

    A sample above the limit counts from the moment it is written, whatever time it is dated
    and whatever the caller's clock says: a stop waits for nothing (review of #2003 at 402994ad,
    F2). Every other sample counts from its sampled_at, so in-limit evidence dated ahead clears
    nothing before its time. Evidence clears a hazard only if it was written after it, so a
    sample cannot be placed ahead of a hazard to hide it (re-review of #2003, N1); what two
    people approved was written when the first of them certified it (``clears_from``).

    * ``pending_hazard``: a certified result above the limit awaits its second approval and no
      two-person evidence sampled after it was written after it. One person's evidence never
      clears it: such a result is written without the source lock, so a classification running
      at that moment may not have seen it.
    * ``unvalidated_hazard``: an estimated/measured reading above the limit and no evidence
      taken at the same time or later was written after it.
    * ``late_hazard``: approved evidence above the limit that ``latest_id`` does not show: it is
      the latest evidence but dated after $2 (or hidden by a sample without EC), or it is not
      the latest and no evidence was written after it. For one that counts again because its
      correction was rejected, "after it" means after that rejection: what was written in
      between was judged against the correction, so it does not clear the original (B1).
    * ``newest_hazard``: when the last written of the hazards blocking now was written.

    As time passes from $2 on, only samples that make no hazard are added, so a source that is
    not blocked at $2 is not blocked at any later instant by what is written now.
    """
    order = "ORDER BY e.sampled_at DESC GROUPS BETWEEN UNBOUNDED PRECEDING AND"
    return f"""WITH {wq_judged_samples_ctes(tenant, source)},
    visible AS MATERIALIZED (
        SELECT e.*,
               max(e.clears_from) FILTER (WHERE e.evidence AND e.two_person)
                   OVER ({order} 1 PRECEDING) AS evidence_after,
               max(e.clears_from) FILTER (WHERE e.evidence)
                   OVER ({order} CURRENT ROW) AS evidence_from,
               max(e.clears_from) FILTER (WHERE e.evidence AND e.ec_ds_m <= {maximum_ec})
                   OVER ({order} CURRENT ROW) AS in_limit_from,
               max(e.clears_from) FILTER (WHERE e.evidence) OVER () AS last_evidence
        FROM (
            SELECT j.id, j.sampled_at, j.ec_ds_m, j.decision_grade, j.pending, j.recorder,
                   j.recorded, j.two_person, j.clears_from, j.rejected, j.corrected, j.awaiting,
                   GREATEST(j.recorded, j.reinstated) AS since,
                   j.evidence AND (NOT j.ec_withdrawn OR j.ec_ds_m > {maximum_ec}) AS evidence
            FROM judged j
            WHERE j.sampled_at <= $2 OR j.ec_ds_m > {maximum_ec}
        ) e
    ),
    latest AS MATERIALIZED (
        SELECT j.id, j.sampled_at FROM visible j
        WHERE j.sampled_at <= $2 AND j.decision_grade AND NOT j.rejected AND NOT j.corrected
        ORDER BY j.sampled_at DESC, j.ec_ds_m DESC NULLS FIRST, j.id ASC
        LIMIT 1
    ),
    latest_ec AS MATERIALIZED (
        SELECT j.id, j.sampled_at FROM visible j
        WHERE j.evidence
        ORDER BY {WQ_EVIDENCE_ORDER_SQL}
        LIMIT 1
    ),
    hazards AS MATERIALIZED (
        SELECT v.id, v.since,
               v.awaiting AND COALESCE(v.evidence_after <= v.recorded, true) AS pending,
               NOT v.decision_grade AND NOT v.pending
                   AND COALESCE(v.evidence_from <= v.recorded, true) AS unvalidated,
               v.evidence AND v.id = (SELECT id FROM latest_ec) AS latest,
               v.evidence AND v.id <> (SELECT id FROM latest_ec)
                   AND v.last_evidence <= v.since AS late
        FROM visible v
        WHERE v.ec_ds_m > {maximum_ec}
    )
    SELECT (SELECT id FROM latest) AS latest_id,
           EXISTS (
               SELECT 1 FROM visible v JOIN latest l ON v.sampled_at = l.sampled_at
               WHERE v.id <> l.id AND v.decision_grade AND NOT v.rejected AND NOT v.corrected
           ) AS latest_time_tie,
           (SELECT id FROM latest_ec) AS latest_ec_id,
           (SELECT sampled_at FROM latest_ec) AS latest_ec_sampled_at,
           EXISTS (SELECT 1 FROM hazards h WHERE h.latest) AS latest_above,
           EXISTS (SELECT 1 FROM visible) AS any_sample,
           EXISTS (SELECT 1 FROM hazards h WHERE h.pending) AS pending_hazard,
           EXISTS (SELECT 1 FROM hazards h WHERE h.unvalidated) AS unvalidated_hazard,
           EXISTS (
               SELECT 1 FROM hazards h
               WHERE h.late OR (h.latest AND h.id IS DISTINCT FROM (SELECT id FROM latest))
           ) AS late_hazard,
           (
               SELECT max(h.since) FROM hazards h
               WHERE h.pending OR h.unvalidated OR h.latest OR h.late
           ) AS newest_hazard,
           ARRAY(
               SELECT v.recorder FROM visible v
               WHERE NOT v.decision_grade AND NOT v.pending AND v.ec_ds_m > {maximum_ec}
                 AND v.recorded > $2 - make_interval(hours => {int(WQ_STOP_REVIEW_WINDOW_HOURS)})
                 AND v.in_limit_from > v.recorded
                 AND btrim(v.recorder) <> ''
               GROUP BY v.recorder
               HAVING count(*) >= {int(WQ_STOP_REVIEW_MIN_COUNT)}
               ORDER BY v.recorder
           ) AS stop_review_recorders"""


# The source's limit, whether a specialist's result (decision-grade or pending) blocks it from $2
# on ($1 = source id), and when the newest hazard blocking it was written. Lifting such a block
# needs two people; an unvalidated reading is cleared by one specialist's newer in-limit result
# (owner decision), so it is not part of hazard_blocked.
WQ_SOURCE_STATE_SQL = f"""
SELECT s.maximum_allowed_ec_ds_m,
       state.latest_above OR state.pending_hazard OR state.late_hazard AS hazard_blocked,
       state.newest_hazard
FROM irrigation_water_sources s
CROSS JOIN LATERAL (
    {wq_source_state_sql("s.tenant_id", "s.id", "s.maximum_allowed_ec_ds_m")}
) state
WHERE s.id = $1::uuid
"""

# One sample of the source with what the corrections of it say.
# ($1 target, $2 source, $3 qualities, $4 tenant.)
WQ_CORRECTION_TARGET_SQL = f"""
WITH {wq_judged_samples_ctes("$4::uuid", "$2::uuid")}
SELECT sampled_at, quality, ec_ds_m, corrected, reinstated FROM judged WHERE id = $1::uuid
"""

WQ_PENDING_SAMPLE_SQL = f"""
SELECT q.water_source_id, q.sampled_at, q.ec_ds_m, q.evidence,
       {wq_recorded_sql("q")} AS recorded, to_jsonb(q) AS sample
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
       state.latest_ec_id AS latest_id, state.latest_ec_sampled_at AS latest_sampled_at,
       EXISTS (
           SELECT 1 FROM irrigation_water_quality_samples ap
           WHERE ap.tenant_id = t.tenant_id AND ap.water_source_id = t.water_source_id
             AND ap.evidence->>'approves_sample_id' = t.id::text
       ) AS approved
FROM irrigation_water_quality_samples t
JOIN irrigation_water_sources s ON s.id = t.water_source_id AND s.tenant_id = t.tenant_id
CROSS JOIN LATERAL (
    {wq_source_state_sql("t.tenant_id", "t.water_source_id", "s.maximum_allowed_ec_ds_m")}
) state
WHERE t.id = $1::uuid
"""

WQ_REJECTIONS_OF_SQL = f"""
SELECT {WQ_RETURNING}, {wq_recorded_sql("irrigation_water_quality_samples")} AS recorded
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


def water_quality_insert_sql(columns: list[str]) -> str:
    """The INSERT for the observed columns only, so a missing ion column (v312 not yet
    applied) refuses only a sample that carries ions."""
    names = ["tenant_id", "water_source_id", "sampled_at", "quality", "laboratory", "evidence"]
    names += columns
    params = ", ".join(
        ["$1::uuid", "$2::uuid", "$3", "$4", "$5"]
        + [f"$6::jsonb || {wq_stamp_sql('$1::uuid', '$2::uuid')}"]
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
        f"$3::jsonb || {wq_stamp_sql('p.tenant_id', 'p.water_source_id')}",
    ]
    return (
        f"INSERT INTO irrigation_water_quality_samples ({', '.join(names + columns)}) "
        f"SELECT {', '.join(copied + columns)} FROM irrigation_water_quality_samples p "
        f"WHERE id = $1::uuid RETURNING {WQ_RETURNING}"
    )


# A rejection record: a new row with no observation (never evidence, never a hazard) at the
# target's time; the rejected row is not modified.
WQ_REJECTION_INSERT_SQL = f"""
INSERT INTO irrigation_water_quality_samples
    (tenant_id, water_source_id, sampled_at, quality, evidence)
VALUES ($1::uuid, $2::uuid, $3, 'estimated',
        $4::jsonb || {wq_stamp_sql("$1::uuid", "$2::uuid")})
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
        # Above-limit evidence counts whatever its date, so none is dated after the latest.
        if target["latest_id"] == target["id"]:
            return 409, "water_quality_rejection_target_not_late"
        return None
    pending = evidence.get("pending_second_approval") is True and not target["approved"]
    if pending and target["sampled_at"] < target["latest_sampled_at"]:
        return None
    return 409, "water_quality_rejection_target_not_late"


def water_quality_correction_problem(
    target: Any, *, sampled_at: datetime, carries_ec: bool, certified_at: datetime | None = None
) -> tuple[int, str] | None:
    """Why the target cannot be corrected, or None. Checked when the correction is certified and
    again when it is approved: ``certified_at`` is then the time of the first certification."""
    if target is None:
        # Another tenant's or another source's sample is not among this source's samples.
        return 404, "water_quality_correction_target_not_found"
    if target["quality"] not in WQ_DECISION_GRADE_QUALITIES:
        return 409, "water_quality_correction_target_not_approved"
    if target["corrected"]:
        return 409, "water_quality_sample_already_corrected"
    if target["sampled_at"] != sampled_at:
        return 422, "water_quality_correction_sampled_at_mismatch"
    if target["ec_ds_m"] is not None and not carries_ec:
        # Leaving the EC out would remove a hazard nobody measured away.
        return 422, "water_quality_correction_needs_ec"
    if certified_at and target["reinstated"] and target["reinstated"] >= certified_at:
        # Two specialists rejected a correction of this sample since: it stands again.
        return 409, WQ_CERTIFICATION_OUTDATED
    return None


#: The approval of a result certified before a hazard that still blocks: certify again.
WQ_CERTIFICATION_OUTDATED = "water_quality_certified_before_newer_hazard"


def water_quality_lock_key(tenant_id: str, source_id: str) -> int:
    """Per-source advisory lock: classification, recording and approval of one source run one
    at a time, so two approvals cannot both write and a lift cannot race a hazard. The key is
    over the canonical ids: another spelling of the same UUID takes the same lock."""
    ids = f"{water_quality_id(tenant_id)}:{water_quality_id(source_id)}"
    digest = hashlib.sha256(f"wat11-water-quality:{ids}".encode()).digest()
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
    """Record a sample, an approval or a rejection.

    ``conn`` is tenant-scoped (RLS) and inside a transaction. Raises WaterQualityRefused.
    """
    source_id = water_quality_id(source_id)
    source = await conn.fetchrow(WQ_SOURCE_LIMIT_SQL, source_id)
    if source is None:
        raise WaterQualityRefused(404, "water source not found")
    limit = source["maximum_allowed_ec_ds_m"]
    decides = (
        req.quality in WQ_DECISION_GRADE_QUALITIES
        or req.approves_sample_id is not None
        or req.rejects_sample_id is not None
        or req.corrects_sample_id is not None
    )
    if not decides:
        # An estimated/measured reading decides nothing, so nothing is classified; above the
        # limit it is a preventive stop, which waits for nobody (owner): no lock either. Its
        # write stamp needs none: evidence stamped before it never clears it.
        return await _insert_sample(conn, req, tenant_id, source_id, actor_id, [])
    if limit is not None and req.ec_ds_m is not None and req.ec_ds_m > limit:
        return await _record_certified_stop(
            conn, req, tenant_id=tenant_id, source_id=source_id, actor_id=actor_id, limit=limit
        )
    if not water_quality_id(actor_id) and (
        req.approves_sample_id is not None or req.rejects_sample_id is not None
    ):
        raise WaterQualityRefused(403, "water_quality_specialist_identity_required")
    await conn.execute(
        "SELECT pg_advisory_xact_lock($1)", water_quality_lock_key(tenant_id, source_id)
    )
    # Read under the lock, so every earlier decision on this source is seen (re-review of #2003,
    # N-a). The state starts at the earlier of the caller's clock and the database clock read
    # now, so evidence that a caller's `now` taken before the pool wait and the lock, or a clock
    # running ahead, would count already does not hide a block; hazards count whatever their
    # date. A source not blocked at that start stays so, so the writer is never looser than the
    # reader at any instant.
    db_now = await conn.fetchval("SELECT clock_timestamp()")
    if req.approves_sample_id is not None:
        return await _approve(
            conn,
            str(req.approves_sample_id),
            tenant_id=tenant_id,
            source_id=source_id,
            approver_id=actor_id,
            now=db_now,
        )
    if req.rejects_sample_id is not None:
        return await _reject(
            conn, req, tenant_id=tenant_id, source_id=source_id, actor_id=actor_id, now=db_now
        )

    if req.corrects_sample_id is not None:
        problem = water_quality_correction_problem(
            await _correction_target(conn, req.corrects_sample_id, tenant_id, source_id),
            sampled_at=req.sampled_at,
            carries_ec=req.ec_ds_m is not None,
        )
        if problem is not None:
            raise WaterQualityRefused(*problem)

    state = await conn.fetchrow(
        WQ_SOURCE_STATE_SQL, source_id, min(now, db_now), WQ_DECISION_GRADE_QUALITY_LIST
    )
    risk = water_quality_risk_reasons(
        req,
        maximum_ec_ds_m=state["maximum_allowed_ec_ds_m"],
        source_hazard_blocked=bool(state["hazard_blocked"]),
    )
    if not risk and not water_quality_id(actor_id):
        # It would be decision-grade at once, approved by nobody.
        raise WaterQualityRefused(403, "water_quality_specialist_identity_required")
    return await _insert_sample(conn, req, tenant_id, source_id, actor_id, risk)


async def _correction_target(conn: Any, sample_id: Any, tenant_id: str, source_id: str) -> Any:
    return await conn.fetchrow(
        WQ_CORRECTION_TARGET_SQL,
        str(sample_id),
        source_id,
        WQ_DECISION_GRADE_QUALITY_LIST,
        tenant_id,
    )


async def _record_certified_stop(
    conn: Any,
    req: WaterQualitySampleRequest,
    *,
    tenant_id: str,
    source_id: str,
    actor_id: str,
    limit: Decimal,
) -> dict[str, Any]:
    """A certified result above the limit: it waits for its second approval and blocks at once.

    Its risk is known without the source's state, so it takes no lock and is neither delayed nor
    refused, not even for a missing identity. A correction that cannot be applied is not a
    reason to lose the hazard: the result is stored on its own, the answer says so in
    ``correction_not_applied``, and the sample it named keeps counting. The approval checks the
    correction again, under the lock.
    """
    problem = None
    if req.corrects_sample_id is not None:
        problem = water_quality_correction_problem(
            await _correction_target(conn, req.corrects_sample_id, tenant_id, source_id),
            sampled_at=req.sampled_at,
            carries_ec=True,
        )
    if problem is None:
        note = {}
    else:
        note = {"correction_not_applied": problem[1]}
        req = req.model_copy(update={"corrects_sample_id": None})
    risk = water_quality_risk_reasons(req, maximum_ec_ds_m=limit, source_hazard_blocked=False)
    out = await _insert_sample(conn, req, tenant_id, source_id, actor_id, risk, note)
    return {**out, **note}


async def _insert_sample(
    conn: Any,
    req: WaterQualitySampleRequest,
    tenant_id: str,
    source_id: str,
    actor_id: str,
    risk: list[str],
    note: dict[str, Any] | None = None,
) -> dict[str, Any]:
    columns = water_quality_observed_columns(req)
    row = await conn.fetchrow(
        water_quality_insert_sql(columns),
        tenant_id,
        source_id,
        req.sampled_at,
        water_quality_stored_quality(req, risk),
        req.laboratory,
        json.dumps({**water_quality_evidence(req, actor_id, risk), **(note or {})}),
        *[getattr(req, name) for name in columns],
    )
    return _wq_response(row, columns)


def _observed_in(sample: Any) -> list[str]:
    values = _jsonb(sample)
    return [name for name in WQ_OBSERVATIONS if values.get(name) is not None]


async def _confirmed_rejection(conn: Any, source_id: str, sample_id: str) -> Any | None:
    rows = await conn.fetch(WQ_REJECTIONS_OF_SQL, source_id, sample_id)
    return next((r for r in rows if _jsonb(r["evidence"]).get("second_rejecter")), None)


async def _approve(
    conn: Any,
    pending_id: str,
    *,
    tenant_id: str,
    source_id: str,
    approver_id: str,
    now: datetime,
) -> dict[str, Any]:
    """The second approval, under the source lock. A result that could lift a block is refused
    when a hazard that still blocks was written after its first certification: the first
    specialist did not know it, so the approval would not clear it (clears_from) and must not
    look as if it did. A result above the limit is a hazard itself and is never refused for
    that; if it can no longer correct what it names, it is approved on its own.
    """
    pending = await conn.fetchrow(WQ_PENDING_SAMPLE_SQL, pending_id)
    # Another tenant's sample is invisible (RLS); another source's is refused the same way.
    if pending is None or str(pending["water_source_id"]) != source_id:
        raise WaterQualityRefused(404, "water_quality_sample_not_found")
    evidence = _jsonb(pending["evidence"])
    if await _confirmed_rejection(conn, source_id, pending_id) is not None:
        raise WaterQualityRefused(409, "water_quality_sample_rejected")
    problem = water_quality_approval_problem(evidence, approver_id)
    if problem is not None:
        raise WaterQualityRefused(*problem)
    existing = await conn.fetchrow(WQ_APPROVAL_OF_SQL, source_id, pending_id)
    if existing is not None:
        if await _confirmed_rejection(conn, source_id, str(existing["id"])) is not None:
            # Two specialists rejected the approved result: approving again revives nothing.
            raise WaterQualityRefused(409, "water_quality_sample_rejected")
        # Approved already: the same decision-grade row, never a second one.
        return {
            **_wq_response(existing, _observed_in(existing["sample"])),
            "already_approved": True,
        }
    state = await conn.fetchrow(WQ_SOURCE_STATE_SQL, source_id, now, WQ_DECISION_GRADE_QUALITY_LIST)
    limit, ec = state["maximum_allowed_ec_ds_m"], pending["ec_ds_m"]
    above = limit is not None and ec is not None and ec > limit
    note: dict[str, Any] = {}
    if evidence.get("corrects_sample_id"):
        problem = water_quality_correction_problem(
            await _correction_target(conn, evidence["corrects_sample_id"], tenant_id, source_id),
            sampled_at=pending["sampled_at"],
            carries_ec=ec is not None,
            certified_at=pending["recorded"],
        )
        if problem is not None and not above:
            raise WaterQualityRefused(*problem)
        if problem is not None:
            note = {"correction_not_applied": problem[1]}
            evidence = {k: v for k, v in evidence.items() if k != "corrects_sample_id"}
    newest = state["newest_hazard"]
    if not above and newest is not None and newest >= pending["recorded"]:
        raise WaterQualityRefused(409, WQ_CERTIFICATION_OUTDATED)
    columns = _observed_in(pending["sample"])
    row = await conn.fetchrow(
        water_quality_approval_insert_sql(columns),
        pending_id,
        evidence["proposed_quality"],
        json.dumps({**water_quality_approval_evidence(pending_id, evidence, approver_id), **note}),
    )
    return {**_wq_response(row, columns), "already_approved": False, **note}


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
    it and only that result stops counting (wq_judged_samples_ctes): when it was a correction,
    the sample it corrected counts again. Nothing else is lifted, and the rejected row is never
    modified. Runs under the per-source lock (record_water_quality).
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
    if rejections:
        # Two specialists who rejected a correction of this result since put it back in force:
        # a first rejection from before that is not one of the two needed now.
        judged = await _correction_target(conn, target_id, tenant_id, source_id)
        if judged["reinstated"] is not None:
            rejections = [r for r in rejections if r["recorded"] > judged["reinstated"]]
    record: dict[str, Any] = {
        "writer": "wat11_water_quality_samples",
        "recorded_by": actor_id,
        "rejects_sample_id": target_id,
        "reason": req.reason.strip(),
    }
    if rejections:
        first = _jsonb(rejections[0]["evidence"])
        if water_quality_id(actor_id) == water_quality_id(first.get("first_rejecter")):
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


# ────────────────────────────────────────────────────────────────────────────
# Field-bound review of preliminary source measurements. Never grants irrigation.
# ────────────────────────────────────────────────────────────────────────────


class ReviewedWaterMeasurement(BaseModel):
    """An older server rejects the whole envelope instead of storing an unchecked sample."""

    model_config = ConfigDict(extra="forbid")
    field_id: str = Field(min_length=1, max_length=256)
    expected_scope_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    ec_unit: Literal["dS/m"]
    above_limit: StrictBool
    sample: WaterQualitySampleRequest


def _target(user, field_id, source_id, rows):
    first = rows[0]
    limit = first["maximum_allowed_ec_ds_m"]
    if limit is not None and (not limit.is_finite() or limit < 0):
        return None
    if not water_source_accessible(user, rows) or any(not r["field_name"] for r in rows):
        return None
    target = {
        "water_source_id": source_id,
        "name": first["name"],
        "source_type": first["source_type"],
        "maximum_allowed_ec_ds_m": str(limit) if limit is not None else None,
        "project_farm_id": first["project_farm"],
        "affected_fields": [
            {"field_id": r["field_id"], "name": r["field_name"], "farm_id": r["field_farm"]}
            for r in rows
        ],
    }
    target["scope_digest"] = request_digest(
        {
            "tenant": str(user.tenant_id),
            "actor": str(user.user_id),
            "field": field_id,
            "project": str(first["project_id"]),
            "target": target,
        }
    )
    return target


async def list_measurement_sources(conn, user, field_id):
    """Even with the rollout switch off, never offer an ungranted shared source."""
    groups = await water_source_scopes(conn, user, source_id=None, field_id=field_id)
    return {
        "field_id": field_id,
        "actor_id": str(user.user_id),
        "tenant_id": str(user.tenant_id),
        "sources": [
            target
            for source_id, rows in groups.items()
            if (target := _target(user, field_id, source_id, rows)) is not None
        ],
    }


async def require_reviewed_source(conn, user, source_id, review: ReviewedWaterMeasurement):
    groups = await water_source_scopes(conn, user, source_id=source_id, field_id=review.field_id)
    rows = groups.get(source_id)
    if rows and not water_source_accessible(user, rows):
        raise HTTPException(403, "water_source_farm_access_denied")
    target = _target(user, review.field_id, source_id, rows) if rows else None
    if not target or target["scope_digest"] != review.expected_scope_digest:
        raise HTTPException(409, "water_source_scope_changed")
    limit = rows[0]["maximum_allowed_ec_ds_m"]
    ec = review.sample.ec_ds_m
    if review.above_limit != (limit is not None and ec is not None and ec > limit):
        raise HTTPException(409, "water_source_risk_changed")
