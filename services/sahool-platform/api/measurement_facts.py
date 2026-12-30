"""Select a scoped measurement once for the workspace and every evidence consumer."""

from datetime import UTC, datetime, timedelta

from core.canonical_field_state import DecisionScopeMismatch, _digest
from core.measurement_catalog import (
    DERIVED_CODES,
    MEASUREMENT_CODES,
    derive_c7,
    derive_m3,
    load_matrix,
)

from api.measurement_connectors import verified_sample
from api.measurement_sources import (
    AUTOMATIC_CODES,
    automatic_readings,
    checked,
    effective_mode,
)


def _approved(scope, code, row, now):
    if not row:
        return {"status": "missing"}
    scope.check(row)
    if any(
        row.get(key) != getattr(scope, key)
        for key in ("tenant_id", "field_id", "season_id", "farm_id")
    ):
        raise DecisionScopeMismatch("decision_scope_mismatch")
    if (
        not scope.season_id
        or row.get("status") != "approved"
        or not row.get("id")
        or not row.get("submitted_by")
        or not row.get("reviewed_by")
        or str(row["submitted_by"]).strip().casefold() == str(row["reviewed_by"]).strip().casefold()
    ):
        return {"status": "invalid"}
    fact = checked(
        code, row.get("values"), row.get("observed_at"), now, row.get("evidence_ref"), "manual"
    )
    if fact["status"] == "available":
        # The evidence reference is entered by a person. Only the event ID leaves the reader.
        fact["source_ref"] = "measurement:" + str(row["id"])
    return fact


def _derived(scope, code, facts, stored, now):
    parent = facts["C1" if code == "C7" else "M1"]
    if parent["status"] != "available":
        return {"status": "missing" if parent["status"] == "disabled" else parent["status"]}
    at = datetime.fromisoformat(parent["observed_at"])
    refs = [parent["source_ref"]]
    if code == "C7":
        values = derive_c7(parent["values"])
    else:
        # Project only prices comparable with the latest approved offer. Do not
        # combine currencies, mass bases, multiple quotes from a day or seasons.
        prices = {at.date(): parent}
        for row in stored.get("M1", {}).get("approved_history", ()):
            price = _approved(scope, "M1", row, now)
            if price["status"] != "available" or any(
                price["values"][key] != parent["values"][key] for key in ("currency", "basis")
            ):
                continue
            day = datetime.fromisoformat(price["observed_at"]).date()
            if day not in prices or prices[day]["observed_at"] < price["observed_at"]:
                prices[day] = price
        if len(prices) < 2:
            return {"status": "missing"}
        ordered = [prices[d] for d in sorted(prices)]
        refs = [p["source_ref"] for p in ordered]
        try:
            values = derive_m3([p["values"] for p in ordered])
        except (ValueError, ArithmeticError):
            return {"status": "invalid"}
    return checked(code, values, at, now, code + ":" + _digest(refs), "derived")


def _status(mode, supported, automatic, selected):
    return {
        "source": None,
        "values": None,
        "source_ref": None,
        "observed_at": None,
        "mode": mode,
        "automatic_supported": supported,
        "automatic_status": ("disabled" if mode != "auto" else automatic["status"])
        if supported
        else "unsupported",
        **selected,
    }


def select_measurements(scope, stored, automatic, now):
    facts = {}
    for code in sorted(MEASUREMENT_CODES - DERIVED_CODES):
        entry = stored.get(code, {})
        binding = entry.get("binding")
        linked = bool(binding and binding["status"] == "approved")
        mode = effective_mode(code, entry.get("mode"), linked)
        instrument = automatic.get(code, {"status": "missing"})
        if mode == "disabled":
            selected = {"status": "disabled"}
        elif mode == "auto" and instrument["status"] == "available":
            selected = instrument
        elif mode in ("auto", "manual"):
            selected = _approved(scope, code, entry.get("approved"), now)
            if mode == "auto" and selected["status"] == "missing":
                selected = instrument
        else:
            selected = {"status": "invalid"}
        facts[code] = _status(mode, linked or code in AUTOMATIC_CODES, instrument, selected)
        if binding:
            facts[code]["bound"] = True
            if selected.get("source") == "auto":
                facts[code]["bound_device_id"] = binding["profile"]["device_id"]
                facts[code]["bound_certificate"] = binding["profile"]["certificate"]
            facts[code]["binding_id"] = binding["id"]
    for code in sorted(DERIVED_CODES):
        mode = stored.get(code, {}).get("mode", "auto")
        computed = (
            _derived(scope, code, facts, stored, now) if mode == "auto" else {"status": "disabled"}
        )
        facts[code] = _status(mode, True, computed, computed)
    return facts


async def measurement_status(conn, inputs, stored, *, now=None, limitations=None):
    now = now or datetime.now(UTC)
    wanted = {
        code for code in AUTOMATIC_CODES if stored.get(code, {}).get("mode", "auto") == "auto"
    }
    pins = {}
    bound = {}
    for code, entry in stored.items():
        binding = entry.get("binding")
        if not binding or entry.get("mode") != "auto":
            continue
        wanted.discard(code)
        if binding["status"] == "unavailable":
            bound[code] = {"status": "unavailable"}
            continue
        p = binding["profile"]
        if binding["status"] != "approved":
            bound[code] = {"status": "invalid"}
        elif (
            not datetime.fromisoformat(p["valid_from"])
            <= now
            < datetime.fromisoformat(p["valid_until"])
        ):
            bound[code] = {"status": "stale"}
        elif p["kind"] == "signed":
            bound[code] = verified_sample(inputs.scope, code, entry, now)
        else:
            pins[code] = p
            wanted.add(code)
    readings = await automatic_readings(
        conn, inputs, now, wanted, limitations if limitations is not None else [], pins
    )
    readings.update(bound)
    for code, item in readings.items():
        binding = stored.get(code, {}).get("binding")
        if not binding or item["status"] != "available":
            continue
        p = binding["profile"]
        at = datetime.fromisoformat(item["observed_at"])
        start = at - timedelta(days=1) if p["kind"] == "station" else at
        if (
            start < datetime.fromisoformat(p["valid_from"])
            or (now - at).total_seconds() > p["max_minutes"] * 60
        ):
            readings[code] = {"status": "stale"}
    return select_measurements(inputs.scope, stored, readings, now)


async def read_measurements(conn, inputs, now, limitations):
    from api.measurement_store import load_measurements

    stored = await load_measurements(conn, inputs.scope, limitations)
    if stored is None:
        # A timeout reading operator settings must never bypass a disabled channel.
        return {code: {"status": "unavailable"} for code in MEASUREMENT_CODES}
    return await measurement_status(conn, inputs, stored, now=now, limitations=limitations)


def field_facts(inputs, observed, readings, *, soil, water, sprays, stage):
    """Bounded projection. Only owner-validated facts contribute to the common fingerprint."""
    scope = inputs.scope
    metadata = {row["id"]: row for row in load_matrix()}
    facts = {}
    for code, _ref in observed.evidence:
        values = {}
        at = None
        source = "owner"
        if code in MEASUREMENT_CODES:
            item = readings[code]
            values, at, source = item["values"], item["observed_at"], item["source"]
        elif code in ("O1", "O2", "O5"):
            values = {
                "value": {
                    "O1": inputs.cultivar,
                    "O2": str(inputs.sowing_date),
                    "O5": inputs.area_ha,
                }[code]
            }
        elif code == "P1":
            values, at = {"stage": stage.observed_stage}, stage.as_of.isoformat()
        elif code in ("S3", "S4", "S7", "S8"):
            keys = {
                "S3": ["ec_dsm"],
                "S4": ["ph"],
                "S7": ["organic_matter_pct"],
                "S8": ["sand_pct", "silt_pct", "clay_pct"],
            }[code]
            values = {k: soil[k]["value"] for k in keys}
            at = str(soil[keys[0]]["sampled_on"])
        elif code in ("I3", "I4"):
            key = "water_ec_ds_m" if code == "I3" else "certified_lab_ph"
            values = {
                "sources": [
                    {"value": s[key], "sampled_at": s.get("sampled_at")}
                    for s in water["source_verdicts"]
                ]
            }
        elif code == "L3":
            values = {"phi_days": [s.phi_days for s in sprays]}
        facts[code] = {
            "source": source,
            "values": values,
            "observed_at": at,
            "unit": "stage" if code == "P1" else metadata[code]["unit"],
        }
    statuses = {code: r["status"] for code, r in readings.items() if r["status"] != "available"}
    digest = _digest(
        {
            "schema": "field_facts.v1",
            "tenant": scope.tenant_id,
            "field": scope.field_id,
            "season": scope.season_id,
            "material": scope.material_digest,
            "evidence": observed.evidence,
            "facts": facts,
            "statuses": statuses,
            "bindings": {k: v["binding_id"] for k, v in readings.items() if v.get("binding_id")},
            "modes": {k: v.get("mode") for k, v in readings.items()},
        }
    )
    return {
        "schema": "field_facts.v1",
        "facts_id": digest,
        "field_id": scope.field_id,
        "season_id": scope.season_id,
        "observed": facts,
        "context_only": list(observed.context_only),
        "withheld": {k: v for k, v in statuses.items() if v != "missing"},
    }


# Only unambiguous names with the same unit and time basis are interchangeable.
# For example, "soil_moisture" could mean plant-available water or volumetric content.
_INDICATOR_FIELDS = {
    "humidity_pct": ("C2", "value"),
    "wind_speed_ms": ("C3", "value"),
    "cloud_cover_pct": ("C6", "value"),
    "leaf_wetness_pct": ("C8", "value"),
    "soil_moisture_vwc_pct": ("S1", "value"),
    "soil_temperature_c": ("S2", "value"),
    "soil_ec_dsm": ("S3", "ec_dsm"),
    "soil_ph": ("S4", "ph"),
    "organic_matter_pct": ("S7", "organic_matter_pct"),
    "area_ha": ("O5", "value"),
}


def comparison_indicators(indicators, facts):
    """Keep comparison features numeric. Client values never replace registered facts."""
    observed = facts["observed"]
    known = {key.casefold(): key for key in (*observed, *facts["missing"], *facts["context_only"])}
    result = {}
    for name, supplied in indicators.items():
        folded = name.strip().casefold()
        code, key = _INDICATOR_FIELDS.get(folded, (known.get(folded), "value"))
        if code is None:
            result[name] = supplied
            continue
        value = observed.get(code, {}).get("values", {}).get(key)
        if type(value) in (int, float):
            result[name] = value
    return result
