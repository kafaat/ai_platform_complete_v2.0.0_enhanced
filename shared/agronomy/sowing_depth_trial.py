"""Plan-vs-measured seed placement for controlled trials.

This is an ingest-side value contract, not device authentication, persistence,
or authority to adjust a seeder. The caller must independently verify custody,
calibration, tenant ownership and evidence references before accepting records.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from statistics import median

from shared.agronomy.numeric_validation import finite_number

SURFACE_REFERENCE = "finished_mineral_soil_surface"
MEASUREMENT_METHOD = "independent_excavation"


def _identity(value: object, label: str) -> str:
    if (
        not isinstance(value, str)
        or not value.strip()
        or value != value.strip()
        or len(value) > 200
    ):
        raise ValueError(f"{label} must be a nonempty identifier")
    return value


def _utc(value: datetime) -> datetime:
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("timezone-aware timestamp required")
    return value.astimezone(UTC)


def _depth(value: object, label: str) -> float:
    v = finite_number(value, label)
    if not 0 <= v <= 300:
        raise ValueError(f"{label} outside trial intake bounds (0–300 mm)")
    return float(v)


@dataclass(frozen=True)
class TrialPlot:
    tenant_id: str
    field_id: str
    season_id: str
    plot_id: str
    crop_id: str
    planned_depth_mm: float
    planned_at: datetime
    protocol_ref: str

    def __post_init__(self):
        for k in ("tenant_id", "field_id", "season_id", "plot_id", "crop_id", "protocol_ref"):
            _identity(getattr(self, k), k)
        object.__setattr__(
            self, "planned_depth_mm", _depth(self.planned_depth_mm, "planned_depth_mm")
        )
        object.__setattr__(self, "planned_at", _utc(self.planned_at))

    @property
    def scope(self):
        return self.tenant_id, self.field_id, self.season_id, self.plot_id


@dataclass(frozen=True)
class SeedPlacement:
    tenant_id: str
    field_id: str
    season_id: str
    plot_id: str
    sample_id: str
    actual_depth_mm: float
    measured_at: datetime
    method: str
    surface_reference: str
    observer_id: str
    calibration_ref: str
    evidence_ref: str

    def __post_init__(self):
        for k in (
            "tenant_id",
            "field_id",
            "season_id",
            "plot_id",
            "sample_id",
            "observer_id",
            "calibration_ref",
            "evidence_ref",
        ):
            _identity(getattr(self, k), k)
        if self.method != MEASUREMENT_METHOD or self.surface_reference != SURFACE_REFERENCE:
            raise ValueError(
                "actual depth requires independent excavation and declared finished surface"
            )
        object.__setattr__(self, "actual_depth_mm", _depth(self.actual_depth_mm, "actual_depth_mm"))
        object.__setattr__(self, "measured_at", _utc(self.measured_at))

    @property
    def scope(self):
        return self.tenant_id, self.field_id, self.season_id, self.plot_id


def summarize_trial(plot: TrialPlot, samples: list[SeedPlacement], *, as_of: datetime) -> dict:
    """Descriptive results only; missing observations never equal 0 or the plan."""
    as_of = _utc(as_of)
    if plot.planned_at > as_of:
        raise ValueError("future plan")
    ids: set[str] = set()
    evidence_refs: set[str] = set()
    actual: list[float] = []
    for sample in samples:
        if sample.scope != plot.scope:
            raise ValueError("sample outside exact trial scope")
        if not plot.planned_at <= sample.measured_at <= as_of:
            raise ValueError("measurement outside trial chronology")
        if sample.sample_id in ids or sample.evidence_ref in evidence_refs:
            raise ValueError("duplicate sample/evidence")
        ids.add(sample.sample_id)
        evidence_refs.add(sample.evidence_ref)
        actual.append(sample.actual_depth_mm)
    plan = plot.planned_depth_mm
    return {
        "planned_depth_mm": plan,
        "sample_count": len(actual),
        "actual_median_mm": median(actual) if actual else None,
        "actual_min_mm": min(actual) if actual else None,
        "actual_max_mm": max(actual) if actual else None,
        "mean_absolute_error_mm": sum(abs(x - plan) for x in actual) / len(actual)
        if actual
        else None,
        "evidence_status": "unverified_records" if actual else "not_measured",
        "operational_eligible": False,
    }
