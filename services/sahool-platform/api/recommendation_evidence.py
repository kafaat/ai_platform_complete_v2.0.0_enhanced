"""One evidence reader for both recommendation POSTs, always on the caller's RLS lease."""

from dataclasses import asdict
from datetime import UTC, datetime

import validate_observations
from core.canonical_field_state import DecisionScopeMismatch, _digest
from core.engines.pesticide import evaluate_harvest_phi
from core.observation_quality import CONTEXT_ONLY, FieldObservations, field_observations
from core.season_phenology import resolve_crop_id
from fastapi import HTTPException

from api.agronomic_state_consumers import (
    consume_nutrient_ledger,
    consume_phenology_state,
    consume_salinity_state,
)
from api.field_context import recorded_sprays
from api.irrigation_runtime_orchestrator import _current_salinity_proof
from api.lab_store import approved_soil_percentages, latest_approved_soil_analyte
from api.measurement_facts import comparison_indicators, field_facts, read_measurements
from api.measurement_science import scientific_assessment
from api.optional_evidence import read_optional


def crop_key(value):
    return resolve_crop_id(value) or value.strip().casefold()


async def read_evidence(conn, inputs, stored, crop, now: datetime, *, indicators, district_id):
    try:
        return await _read_evidence(
            conn, inputs, stored, crop, now, indicators=indicators, district_id=district_id
        )
    except DecisionScopeMismatch as exc:
        raise HTTPException(409, "field_context_changed") from exc


def evidence_status(context, validation):
    """Common public projection. Keep owner record identifiers in provenance."""
    return {
        "unavailable": context["limitations"],
        "missing": validation.get("missing_supported", []),
        "unsupported": context["unsupported_observables"],
        "blocking": validation.get("blocking_observables", []),
        "stage_source": context["stage_source"],
        "field_facts": context["field_facts"],
        "scientific_assessment": context["scientific_assessment"],
    }


async def _read_evidence(conn, inputs, stored, crop, now, *, indicators, district_id):
    scope = inputs.scope
    if stored["season_id"] != scope.season_id:
        raise HTTPException(409, "field_context_changed")
    if scope.season_id and inputs.crop and crop_key(crop) != crop_key(inputs.crop):
        raise HTTPException(422, "crop_mismatch")
    limitations = list(stored.get("limitations", ()))
    candidates = []
    for key, consume in (
        ("phenology", consume_phenology_state),
        ("salinity", consume_salinity_state),
        ("nutrients", consume_nutrient_ledger),
    ):
        state = stored.get(key)
        if state is None:
            continue
        scope.check(
            {name: getattr(state, name, None) for name in ("field_id", "season_id", "tenant_id")}
        )
        options = {"now": now, "crop_id": crop} if key == "nutrients" else {}
        candidates.append(asdict(consume(state, **options)))

    soil = {}
    for analyte in ("ec_dsm", "ph"):
        soil[analyte] = await read_optional(
            conn,
            analyte,
            limitations,
            latest_approved_soil_analyte,
            field_id=scope.field_id,
            tenant_id=scope.tenant_id,
            analyte=analyte,
            include_legacy=False,
        )
    percentages = await read_optional(
        conn,
        "soil_percentages",
        limitations,
        approved_soil_percentages,
        field_id=scope.field_id,
        tenant_id=scope.tenant_id,
        now=now,
    )
    soil.update(percentages or {})
    water = await read_optional(
        conn,
        "water_quality",
        limitations,
        _current_salinity_proof,
        field_id=scope.field_id,
        now=now,
        raise_on_read_error=True,
        include_lab_ph=True,
    )
    today = now.astimezone(UTC).date()
    sprays = (
        await read_optional(conn, "sprays", limitations, recorded_sprays, scope.field_id, today)
        or []
    )
    phi = evaluate_harvest_phi(today, sprays)
    phi_refs = ()
    if (
        phi.allowed
        and not phi.limitations
        and all(s.phi_days is not None and s.activity_id for s in sprays)
    ):
        phi_refs = tuple(str(s.activity_id) for s in sprays)
    stage = stored.get("phenology")
    stage_ref = stored.get("agronomist_stage_ref")
    if not (
        stage
        and stage.status == "observed"
        and stage.canonical_stage
        and stage.canonical_stage == stage.observed_stage
        and stage.sowing_date == inputs.sowing_date
        and stage_ref in stage.observation_ids
        and stage.as_of <= now
    ):
        stage_ref = None
    observed = field_observations(
        scope,
        as_of=today,
        cultivar=inputs.cultivar,
        sowing_date=inputs.sowing_date,
        area_ha=inputs.area_ha,
        soil=soil,
        water=water,
        phi_refs=phi_refs,
        agronomist_stage_ref=stage_ref,
    )
    readings = await read_measurements(conn, inputs, now, limitations)
    refs = dict(observed.evidence)
    refs.update({k: v["source_ref"] for k, v in readings.items() if v["status"] == "available"})
    contextual = tuple(sorted(CONTEXT_ONLY.intersection(refs)))
    for code in contextual:
        del refs[code]
    observed = FieldObservations(scope, tuple(sorted(refs.items())), contextual)
    validation = validate_observations.validate(observed)
    facts = field_facts(
        inputs, observed, readings, soil=soil, water=water, sprays=sprays, stage=stage
    )
    facts.update(
        missing=validation["missing_supported"], blocking=validation["blocking_observables"]
    )
    # No manual observation grants execution authority or replaces a lab or PHI gate.
    validation["facts_id"] = facts["facts_id"]
    validation["field_id"] = scope.field_id
    # Only the dedicated approved lab readers can supply laboratory evidence.
    if {"S3", "S4"} <= refs.keys():
        validation["lab_state"] = {"soil_ec": soil["ec_dsm"]["value"], "ph": soil["ph"]["value"]}
    compared = comparison_indicators(indicators, facts)
    context = {
        "limitations": limitations,
        "unsupported_observables": validation.get("unsupported_observables", []),
        "season_id": scope.season_id,
        "stage_source": stage.status if stage else None,
        "candidates": candidates,
        "source_state_digests": sorted(item["source_state_digest"] for item in candidates),
        "observations": dict(observed.evidence),
        "field_facts": facts,
        "scientific_assessment": await scientific_assessment(
            conn, inputs, facts, readings, now, limitations
        ),
        "field_material": scope.material_digest,
        "engine_policy": scope.policy_digest,
        "humidity_mode": "bound" if readings["C2"].get("bound") else readings["C2"].get("mode"),
        "comparison_indicators": {
            key: float(value) if value is not None else None for key, value in compared.items()
        },
    }
    # Equivalent POSTs can compare their eligibility evidence without dispatching
    # another recommendation. Keep the exact reading time on the distinct receipt.
    # This identifier is neither an idempotency key nor authority to act.
    context["eligibility_id"] = _digest(
        {
            "schema": "recommendation_eligibility.v1",
            "scope": asdict(scope),
            "day": today,
            "crop": crop,
            "district_id": district_id,
            "context": context,
            "validation": validation,
        }
    )
    context["snapshot_id"] = scope.snapshot_id(
        as_of_time=now.isoformat(),
        evidence_digests={"context": _digest(context)},
    )
    return validation, context


async def prepare_guarded_assessment(conn, user, req, api_req, state, *, now):
    """After owner I/O re-authorize field and bind its current season to the preview."""
    from core.authorization import Permission
    from core.water_assessment import verified_water

    from api.irrigation_state_guard import water_ledger_row_freshness
    from api.persisted_canonical_repositories import load_agronomic_context
    from api.recommendation_context_loader import read_field_inputs

    assessment = verified_water(
        state, tenant_id=user.tenant_id, field_id=req.field_id, crop=req.crop, now=now
    )
    if (
        assessment is None
        or not water_ledger_row_freshness(state["water"].get("ledger_date"), now)["current"]
    ):
        return None
    inputs = await read_field_inputs(
        conn, user, req.field_id, permission=Permission.RECOMMENDATION_REQUEST
    )
    if (
        inputs.scope.season_id != assessment.season
        or (inputs.scope.farm_id and inputs.scope.farm_id != req.farm_id)
        or not inputs.crop
        or inputs.enabled_ids is not None
        and "irrigation" not in inputs.enabled_ids
    ):
        return None
    stored = await load_agronomic_context(conn, field_id=req.field_id)
    validation, context = await read_evidence(
        conn,
        inputs,
        stored,
        req.crop,
        now,
        indicators=api_req.payload["current_indicators"],
        district_id=req.district_id,
    )
    api_req.payload["validation"] = validation
    api_req.payload["growth_stage"] = confirmed_stage(context)
    api_req.payload["current_indicators"] = context["comparison_indicators"]
    return assessment


def confirmed_stage(context):
    return next(
        (
            c["payload"]["canonical_stage"]
            for c in context["candidates"]
            if c["source_domain"] == "phenology" and c["status"] == "ready"
        ),
        None,
    )


async def context_for_field(conn, inputs, *, now):
    """Read the exact same owner evidence for advisory and recommendation views."""
    from api.persisted_canonical_repositories import load_agronomic_context

    stored = await load_agronomic_context(conn, field_id=inputs.scope.field_id)
    _, context = await read_evidence(
        conn, inputs, stored, inputs.crop or "", now, indicators={}, district_id=None
    )
    return context


def apply_field_facts(ctx, context):
    """Only like-for-like units can replace an engine input. Do not treat VWC as PAW,
    a daily minimum as instantaneous temperature or one day's rain as three days.
    """
    facts = context["field_facts"]
    humidity = facts["observed"].get("C2")
    if humidity:
        ctx.humidity_pct = humidity["values"]["value"]
    elif context["humidity_mode"] != "auto":
        ctx.humidity_pct = None
    stage = confirmed_stage(context)
    if stage in {"initial", "development", "mid", "late"}:
        ctx.stage = stage
    return facts


async def advisor_field_facts(conn, user, field_id, active_season, warnings, weather, imagery):
    from api.recommendation_context_loader import read_field_inputs

    inputs = await read_field_inputs(conn, user, field_id)
    if inputs.scope.season_id != (active_season or {}).get("season_id"):
        warnings.append("تعذّر مطابقة موسم القياسات مع موسم المستشار.")
        return {}
    context = await context_for_field(conn, inputs, now=datetime.now(UTC))
    facts = context["field_facts"]
    if context["limitations"]:
        warnings.append("بعض مصادر القياسات غير متاحة، استُخدمت القراءات المؤهلة فقط.")
    # No raw field notes, user identifiers, coordinates, prices or receipts in model input.
    shown = {
        k: v
        for k, v in facts["observed"].items()
        if k not in {"O1", "FK1", "R8b", "M1", "M2", "M3"}
        and (weather or not k.startswith("C"))
        and (imagery or not k.startswith("R"))
    }
    return {**facts, "observed": shown}
