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
    return {
        "status": "blocked" if blockers else "clear",
        "blocking_reasons": sorted(set(blockers)),
        "limitations": limitations,
        "water_ec_ds_m": water_ec,
        "maximum_allowed_ec_ds_m": maximum_ec,
        "water_quality_age_days": quality_age_days,
        "water_quality_tier": quality_tier,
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
# * Append-only: a correction is a new sample. The reader takes the latest eligible sample.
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

    sampled_at: AwareDatetime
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


def sar_from_ions(sodium: Decimal, calcium: Decimal, magnesium: Decimal) -> Decimal | None:
    """Sodium adsorption ratio from meq/L concentrations; None when Ca + Mg is zero."""
    divalent = calcium + magnesium
    if divalent <= 0:
        return None
    return sodium / (divalent / 2).sqrt()


def water_quality_sample_problem(req: WaterQualitySampleRequest, now: datetime) -> str | None:
    """The reason the sample cannot be recorded, or None."""
    if all(getattr(req, name) is None for name in WQ_OBSERVATIONS):
        return "water_quality_no_observation"
    if req.sampled_at > now + WQ_SAMPLED_AT_SKEW:
        return "water_quality_sampled_in_future"
    if req.sampled_at < WQ_EARLIEST_SAMPLED_AT:
        return "water_quality_sampled_at_implausible"
    if req.quality in WQ_DECISION_GRADE_QUALITIES and not (req.laboratory and req.report_ref):
        return "water_quality_decision_grade_needs_laboratory_report"
    ions = [getattr(req, name) for name in WQ_IONS]
    if req.sar is not None and all(v is not None for v in ions):
        computed = sar_from_ions(*ions)
        if computed is None:
            return "water_quality_sar_undefined_for_ions"
        tolerance = max(WQ_SAR_ABSOLUTE_TOLERANCE, WQ_SAR_RELATIVE_TOLERANCE * computed)
        if abs(req.sar - computed) > tolerance:
            return "water_quality_sar_contradicts_ions"
    return None


WQ_SOURCE_VISIBLE_SQL = "SELECT 1 FROM irrigation_water_sources WHERE id = $1::uuid"


def water_quality_insert_sql(columns: list[str]) -> str:
    """The INSERT for the observed columns only, so a missing ion column (v312 not yet
    applied) refuses only a sample that carries ions."""
    names = ["tenant_id", "water_source_id", "sampled_at", "quality", "laboratory", "evidence"]
    names += columns
    params = ", ".join(
        ["$1::uuid", "$2::uuid", "$3", "$4", "$5", "$6::jsonb"]
        + [f"${i}" for i in range(7, 7 + len(columns))]
    )
    returning = "id, water_source_id, sampled_at, quality, laboratory, created_at"
    return (
        f"INSERT INTO irrigation_water_quality_samples ({', '.join(names)}) "
        f"VALUES ({params}) RETURNING {returning}"
    )


def water_quality_evidence(req: WaterQualitySampleRequest, actor_id: str) -> dict[str, Any]:
    record: dict[str, Any] = {"writer": "wat11_water_quality_samples", "recorded_by": actor_id}
    if req.report_ref:
        record["report_ref"] = req.report_ref
    if req.quality in WQ_DECISION_GRADE_QUALITIES:
        # The caller held DECISION_APPROVE: the route checks it before writing.
        record["decision_grade_approved_by"] = actor_id
    return record


def water_quality_observed_columns(req: WaterQualitySampleRequest) -> list[str]:
    return [name for name in WQ_OBSERVATIONS if getattr(req, name) is not None]
