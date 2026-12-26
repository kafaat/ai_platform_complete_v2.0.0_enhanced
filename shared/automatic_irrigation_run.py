"""The contract of a sealed automatic irrigation run (ADR-0060): names and limits, no arithmetic.

The platform seals ``automatic_execution_source`` into an irrigation decision; decision-service
checks it before the decision is stored and before a plan is accepted. Both read these names and
limits. Each keeps its OWN arithmetic (``automatic_run_numbers`` on the platform,
``_automatic_run_expected`` in decision-service), so one mistake cannot approve itself.

The owner accepted every value here on 2026-12-24 (ADR-0060), the runner's on 2026-12-25; those are to
be reviewed after the first run on a real valve. This file is their only home.
"""

from __future__ import annotations

import os

from shared.actuation_duration import MAX_OPEN_DURATION_SEC  # the device's own ceiling, 1800 s

#: One flag for both services, off by default. Off: no source is sealed, stored or planned.
FLAG = "AUTOMATIC_IRRIGATION_RUN_ENABLED"

#: Whether a sealed run may open its valve, off by default. Separate from ``FLAG``: runs can be
#: sealed, approved and planned long before anything may execute one.
RUNNER_FLAG = "AUTOMATIC_IRRIGATION_RUNNER_ENABLED"

SOURCE_KEY = "automatic_execution_source"
SCHEMA_VERSION = "automatic-irrigation-source/v1"
OPERATION = "automatic_irrigation"

#: Owner decision: the window is at most 24 hours, and it never outlives the evidence
#: (the water evidence's own validity, and the flow evidence's below).
MAX_WINDOW_SEC = 24 * 3600
#: Owner decision: a flow is proven by a commissioning test or a recent metered irrigation of that
#: valve, never by the design figure. Nothing else is evidence. How many
#: days each kind proves the flow, counted to the end of the window.
FLOW_EVIDENCE_MAX_AGE_DAYS = {"metered_run": 30, "commissioning_test": 180}
#: The shortest metered run, in minutes and m3, that says anything about
#: a flow. Below them the opening and closing of the valve and the meter's last digit decide.
FLOW_RUN_MIN_MINUTES = 10
FLOW_RUN_MIN_M3 = 1
#: A valve's flow test outside these limits is a mistake, not a flow.
#: Migration v321 holds the same numbers in a CHECK (tests_v9 compares them).
FLOW_TEST_SEC = (60, 24 * 3600)
FLOW_TEST_M3_H = (0.1, 1000)
#: The longest soak that can be recorded: a longer one fits no window. Owner decision: the
#: agronomist sets the soak per field (v321's field_soak records) and there is no default.
MAX_SOAK_SEC = MAX_WINDOW_SEC
# A single opening needs no soak. Times are cut down to whole seconds (see automatic_run_numbers).

EFFICIENCY_SOURCE = "fields.irrigation_efficiency_pct"
AREA_SOURCE = "fields.area_ha"
FLOW_VOLUME_QUALITY = "measured_meter"

RUN_DOES_NOT_FIT_WINDOW = "RUN_DOES_NOT_FIT_WINDOW"
RUN_TOO_SHORT = "automatic_run_too_short"
SOAK_MISSING = "automatic_soak_missing"
FLOW_EVIDENCE_STALE = "automatic_valve_flow_evidence_stale"
WINDOW_TOO_LONG = "automatic_window_too_long"
DISABLED = "automatic_irrigation_run_disabled"
NO_RUNNER = "automatic_run_has_no_runner"

#: What an opening's command says in its payload: which opening of the run it is, from 1.
OPENING_KEY = "run_opening"
#: What of the signed source the platform compares with its records again before every opening.
RECHECKED_KEYS = (
    "irrigated_area_ha",
    "application_efficiency",
    "valve_id",
    "actuator_device_id",
    "flow_evidence_digest",
    "soak_evidence_digest",
)
#: The two final refusals of that check, as the platform names them and the actuator knows them.
EVIDENCE_CHANGED = "automatic_run_evidence_changed"
NOT_IN_FORCE = "automatic_run_not_in_force"
#: The one ending of a run that did all it was approved for. Any other name is a stop, and a
#: stopped run is never resumed.
RUN_COMPLETED = "completed"
#: Owner decision of 2026-12-25: rain that counts, a person's own irrigation or a newer decision for
#: the field stops the openings that are left. These two names are the rain's and the decision's.
NEWER_DECISION = "newer_decision_for_field"
RAINED_SINCE = "field_rained_since"

# The runner's five values (ADR-0060, "The runner").
#: An opening is what was signed when its measured water is within this share of it, either way.
OPENING_VOLUME_TOLERANCE = 0.15
#: How long after it was handed out an opening may stay without the device's confirmation, and how
#: long after its signed length a CLOSE may.
OPENING_ANSWER_GRACE_SEC = 120
CLOSE_CONFIRMATION_GRACE_SEC = 120
#: How often the runner looks at the live runs.
RUNNER_PERIOD_SEC = 30
#: Rain counts above this share of the day's ET0; less than that evaporates the same day (FAO-56,
#: chapter 8). While no ET0 is known for the day, any rain counts.
EFFECTIVE_RAIN_ET0_SHARE = 0.2

#: Everything the evidence bodies may say. decision-service refuses any other key, so nothing
#: unchecked travels with a signed run; below these levels a body is a copy for the reader, and no
#: number is ever taken from it.
FLOW_EVIDENCE_KEYS = {
    "metered_run": frozenset(
        "kind run_id valve_id field_id actuator_device_id volume_quality volume_m3 runtime_minutes"
        " measured_at as_applied_digest".split()
    ),
    "commissioning_test": frozenset(
        "kind test_id valve_id field_id actuator_device_id instrument volume_m3 duration_sec"
        " measured_at recorded_by approved_by test_digest".split()
    ),
}
SOAK_EVIDENCE_KEYS = frozenset(
    "field_id soak_sec record_id set_by set_at reason record_digest".split()
)
WATER_TRUTH_KEYS = {
    "canonical": frozenset(
        "schema_version tenant_id field_id season_id crop growth_stage depletion_mm"
        " depletion_confidence ledger_date ledger_age_hours taw_mm raw_fraction raw_mm root_depth_m"
        " soil_texture forecast evidence quality_status operational_eligible limitations"
        " water_state_digest weather_snapshot_digest soil_profile_digest season_state_digest"
        " forecast_window_end_utc valid_until".split()
    ),
    "weather": frozenset(
        "t_min_c t_max_c wind_2m_ms solar_rad_mj_m2 rh_mean_pct rain_recent_mm rain_recent_source"
        " forecast_rain_mm day_of_year valid_time source".split()
    ),
    "et0": frozenset(
        "product unit et0_mm method quality_status formula_version input_completeness"
        " missing_inputs invalid_inputs limitations valid_time weather_snapshot_id"
        " snapshot_source".split()
    ),
}

__all__ = [
    "AREA_SOURCE",
    "CLOSE_CONFIRMATION_GRACE_SEC",
    "DISABLED",
    "EFFECTIVE_RAIN_ET0_SHARE",
    "EFFICIENCY_SOURCE",
    "EVIDENCE_CHANGED",
    "FLAG",
    "FLOW_EVIDENCE_KEYS",
    "FLOW_EVIDENCE_MAX_AGE_DAYS",
    "FLOW_EVIDENCE_STALE",
    "FLOW_RUN_MIN_M3",
    "FLOW_RUN_MIN_MINUTES",
    "FLOW_TEST_M3_H",
    "FLOW_TEST_SEC",
    "FLOW_VOLUME_QUALITY",
    "MAX_OPEN_DURATION_SEC",
    "MAX_SOAK_SEC",
    "MAX_WINDOW_SEC",
    "NEWER_DECISION",
    "NOT_IN_FORCE",
    "NO_RUNNER",
    "OPENING_ANSWER_GRACE_SEC",
    "OPENING_KEY",
    "OPENING_VOLUME_TOLERANCE",
    "OPERATION",
    "RAINED_SINCE",
    "RECHECKED_KEYS",
    "RUNNER_FLAG",
    "RUNNER_PERIOD_SEC",
    "RUN_COMPLETED",
    "RUN_DOES_NOT_FIT_WINDOW",
    "RUN_TOO_SHORT",
    "SCHEMA_VERSION",
    "SOAK_EVIDENCE_KEYS",
    "SOAK_MISSING",
    "SOURCE_KEY",
    "WATER_TRUTH_KEYS",
    "WINDOW_TOO_LONG",
    "automatic_runner_enabled",
    "automatic_runs_enabled",
]


def automatic_runs_enabled() -> bool:
    """Read per call; anything but an explicit yes is off."""
    return os.getenv(FLAG, "").strip().lower() in {"1", "true", "yes", "on"}


def automatic_runner_enabled() -> bool:
    """Whether a sealed run may open. Needs ``FLAG`` too: a switched-off run is never executed."""
    return automatic_runs_enabled() and os.getenv(RUNNER_FLAG, "").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def whole_field_target(field_id: object, zones: object, layers: list[dict]) -> bool:
    """ADR-0058: only the decision's whole field can be settled for a single opening.

    Resolving a zone label to its parent field does not prove its area. Match the exact
    identities settlement will read, even when the approved list is empty or the device
    names a zone only inside the wire payload. Callers handle safe stops separately.
    """
    if not isinstance(field_id, str) or not field_id:
        return False
    if zones is not None and (
        not isinstance(zones, list) or any(zone != field_id for zone in zones)
    ):
        return False
    return all(layer.get("zone_id") in (None, "", field_id) for layer in layers)
