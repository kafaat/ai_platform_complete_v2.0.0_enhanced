"""Reproduce the measurement gate from scoped, non-superseded owner observations."""

from __future__ import annotations

import json
import math
from datetime import datetime, timedelta
from decimal import Decimal

from shared.contracts.soil.moisture_policy import (
    SOIL_MOISTURE_SENSOR_TTL_S,
    UNIT_AVAILABLE_PCT,
    UNIT_VWC_PCT,
)

# Narrow, reviewable training subset, not a prescription or a causal-effect claim.
_METRICS = {
    "gypsum_rate": {"ec"},
    "leaching_requirement": {"ec"},
    "reclamation_execution": {"ec"},
    "fertilizer_rate": {"nitrogen", "phosphorus", "potassium"},
    "irrigation_guidance": {"soil_moisture"},
    "automatic_irrigation_execution": {"soil_moisture"},
}


async def load_measurements(conn, tenant_id, field_id, verification_dict) -> list[dict]:
    """Use the caller's existing tenant transaction and a single bounded owner query."""
    if isinstance(verification_dict, str):
        verification_dict = json.loads(verification_dict)
    if not isinstance(verification_dict, dict):
        return []
    ids = verification_dict.get("evidence_ids")
    if not isinstance(ids, list) or not 2 <= len(ids) <= 6 or not all(_named(i) for i in ids):
        return []
    rows = await conn.fetch(
        """
        SELECT o.observation_id, o.tenant_id::text AS tenant_id, o.field_id, o.zone_id,
               o.property, o.value_json::text AS value_json, o.unit, o.depth_from_cm,
               o.depth_to_cm, o.observed_at, o.received_at, o.source_type, o.source_id,
               o.procedure_id, o.calibration_id, o.quality_status,
               o.quality_flags::text AS quality_flags, o.provenance::text AS provenance
          FROM soil_observations o
         WHERE o.tenant_id=$1::uuid AND o.field_id=$2 AND o.observation_id=ANY($3::text[])
           AND NOT EXISTS (
               SELECT 1 FROM soil_observation_supersessions s
                WHERE s.tenant_id=o.tenant_id AND s.superseded_observation_id=o.observation_id
           )
        """,
        tenant_id,
        field_id,
        ids,
    )
    result = []
    for record in rows:
        row = dict(record)
        row["value"] = json.loads(row.pop("value_json"))
        for key in ("quality_flags", "provenance"):
            if isinstance(row[key], str):
                row[key] = json.loads(row[key])
        result.append(row)
    return result


def _named(value):
    return isinstance(value, str) and bool(value.strip())


def _instant(value):
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value)
        except ValueError:
            return None
    return value if isinstance(value, datetime) and value.utcoffset() is not None else None


def _number(value):
    return type(value) is int or (type(value) is float and math.isfinite(value))


def _depth(value):
    # v155 stores depth as NUMERIC(8, 2), decoded as Decimal by asyncpg.
    return _number(value) or (isinstance(value, Decimal) and value.is_finite())


def _comparable(metric, a, b):
    for key in ("zone_id", "depth_from_cm", "depth_to_cm", "unit", "procedure_id"):
        if key not in a or key not in b or a[key] != b[key]:
            return False
    if not (
        _depth(a["depth_from_cm"])
        and _depth(a["depth_to_cm"])
        and 0 <= a["depth_from_cm"] < a["depth_to_cm"]
    ):
        return False
    if metric == "soil_moisture":
        return (
            a["unit"] in (UNIT_VWC_PCT, UNIT_AVAILABLE_PCT)
            and a["source_id"] == b["source_id"]
            and _named(a.get("calibration_id"))
            and a["calibration_id"] == b.get("calibration_id")
            and all(r.get("source_type") == "sensor" and r["value"] <= 100 for r in (a, b))
        )
    if any(
        r.get("source_type") != "laboratory" or not isinstance(r.get("provenance"), dict)
        for r in (a, b)
    ):
        return False
    method = a["provenance"].get("method_code")
    return (
        _named(a["procedure_id"])
        and _named(method)
        and method == b["provenance"].get("method_code")
        and (method == "saturated_paste" if metric == "ec" else method != "unspecified")
        and a["unit"] == ("dS/m" if metric == "ec" else "mg/kg")
    )


def measurement_exclusions(verification, execution, outcome, observations) -> list[str]:
    """No clock read: replay uses the original execution and outcome timestamps."""
    from p4_governance import POLICIES

    action = execution.action_type
    allowed = _METRICS.get(action)
    policy = POLICIES.get(action)
    if not allowed or not policy or not policy.max_evidence_age_days:
        return ["measurement_action_unsupported"]
    v = verification
    keys = set(v.before)
    if not keys or keys != set(v.after) or not keys <= allowed:
        return ["measurement_metric_mismatch"]
    ids = v.evidence_ids
    if (
        not observations
        or len(ids) != 2 * len(keys)
        or len(observations) != len(ids)
        or len(set(ids)) != len(ids)
        or set(ids) != {r.get("observation_id") for r in observations}
    ):
        return ["measurement_source_missing"]
    start, end, checked, decision = map(
        _instant, (execution.started_at, execution.completed_at, v.observed_at, outcome.created_at)
    )
    if not all((start, end, checked, decision)) or not start <= end <= checked <= decision:
        return ["measurement_timeline_invalid"]
    for row in observations:
        if (
            row.get("tenant_id") != v.tenant_id
            or row.get("field_id") != v.field_id
            or row.get("quality_status") != "accepted"
            or row.get("quality_flags") != []
            or not isinstance(row.get("provenance"), dict)
            or row["provenance"].get("synthetic", False) is not False
            or not _named(row.get("source_id"))
            or not _number(row.get("value"))
            or row["value"] < 0
        ):
            return ["measurement_source_invalid"]
        observed, received = _instant(row.get("observed_at")), _instant(row.get("received_at"))
        if not observed or not received or not observed <= received <= checked:
            return ["measurement_time_invalid"]
    for metric in sorted(keys):
        pair = [r for r in observations if r.get("property") == metric]
        if len(pair) != 2:
            return ["measurement_pair_missing"]
        a, b = sorted(pair, key=lambda row: _instant(row["observed_at"]))
        if not _comparable(metric, a, b):
            return ["measurement_incompatible"]
        if not all(
            _number(expected) and row["value"] == expected
            for expected, row in ((v.before[metric], a), (v.after[metric], b))
        ):
            return ["measurement_value_mismatch"]
        pre, post = _instant(a["observed_at"]), _instant(b["observed_at"])
        ttl = (
            timedelta(seconds=SOIL_MOISTURE_SENSOR_TTL_S)
            if metric == "soil_moisture"
            else timedelta(days=policy.max_evidence_age_days)
        )
        if not pre <= start <= end <= post <= checked or pre == post:
            return ["measurement_time_invalid"]
        if start - pre > ttl or decision - post > ttl or post - end > ttl:
            return ["measurement_stale"]
    return []
