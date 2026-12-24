"""The contract of a sealed automatic irrigation run (ADR-0060): names and limits, no arithmetic.

The platform seals ``automatic_execution_source`` into an irrigation decision; decision-service
checks it before the decision is stored and before a plan is accepted. Both read these names and
limits. Each keeps its OWN arithmetic (``automatic_run_numbers`` on the platform,
``_automatic_run_expected`` in decision-service), so one mistake cannot approve itself.

Each value says whether the owner decided it (2026-12-24) or it is proposed, owner to confirm.
This file is their only home.
"""

from __future__ import annotations

import os

from shared.actuation_duration import MAX_OPEN_DURATION_SEC  # the device's own ceiling, 1800 s

#: One flag for both services, off by default. Off: no source is sealed, stored or planned.
FLAG = "AUTOMATIC_IRRIGATION_RUN_ENABLED"

SOURCE_KEY = "automatic_execution_source"
SCHEMA_VERSION = "automatic-irrigation-source/v1"
OPERATION = "automatic_irrigation"

#: Owner decision: the window is at most 24 hours. Proposed: it also never outlives the evidence
#: (the water evidence's own validity, and the flow evidence's below).
MAX_WINDOW_SEC = 24 * 3600
#: Owner decision: a flow is proven by a commissioning test or a recent metered irrigation of that
#: valve, never by the design figure. Nothing else is evidence. Proposed, owner to confirm: how
#: many days each kind proves the flow, counted to the end of the window.
FLOW_EVIDENCE_MAX_AGE_DAYS = {"metered_run": 30, "commissioning_test": 180}
#: Proposed, owner to confirm: a valve's flow test outside these limits is a mistake, not a flow.
#: Migration v321 holds the same numbers in a CHECK (tests_v9 compares them).
FLOW_TEST_SEC = (60, 24 * 3600)
FLOW_TEST_M3_H = (0.1, 1000)
#: The longest soak that can be recorded: a longer one fits no window. Owner decision: the
#: agronomist sets the soak per field (v321's field_soak records) and there is no default.
MAX_SOAK_SEC = 24 * 3600
# Proposed, owner to confirm: a single opening needs no soak; and the rounding rule, whole seconds
# cut down (see automatic_run_numbers).

EFFICIENCY_SOURCE = "fields.irrigation_efficiency_pct"
AREA_SOURCE = "fields.area_ha"
FLOW_VOLUME_QUALITY = "measured_meter"

RUN_DOES_NOT_FIT_WINDOW = "RUN_DOES_NOT_FIT_WINDOW"
RUN_TOO_SHORT = "automatic_run_too_short"
SOAK_MISSING = "automatic_soak_missing"
FLOW_EVIDENCE_STALE = "automatic_valve_flow_evidence_stale"
WINDOW_TOO_LONG = "automatic_window_too_long"
DISABLED = "automatic_irrigation_run_disabled"

__all__ = [
    "AREA_SOURCE",
    "DISABLED",
    "EFFICIENCY_SOURCE",
    "FLAG",
    "FLOW_EVIDENCE_MAX_AGE_DAYS",
    "FLOW_EVIDENCE_STALE",
    "FLOW_TEST_M3_H",
    "FLOW_TEST_SEC",
    "FLOW_VOLUME_QUALITY",
    "MAX_OPEN_DURATION_SEC",
    "MAX_SOAK_SEC",
    "MAX_WINDOW_SEC",
    "OPERATION",
    "RUN_DOES_NOT_FIT_WINDOW",
    "RUN_TOO_SHORT",
    "SCHEMA_VERSION",
    "SOAK_MISSING",
    "SOURCE_KEY",
    "WINDOW_TOO_LONG",
    "automatic_runs_enabled",
]


def automatic_runs_enabled() -> bool:
    """Read per call; anything but an explicit yes is off."""
    return os.getenv(FLAG, "").strip().lower() in {"1", "true", "yes", "on"}
