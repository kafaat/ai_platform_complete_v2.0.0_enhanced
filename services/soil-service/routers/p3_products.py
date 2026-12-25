"""P3 governed soil imaging, analog, drainage and reclamation APIs."""

from __future__ import annotations

import hashlib
import json

import main
import p3_store
from fastapi import APIRouter, Header, HTTPException
from p3_products import (
    AnalogCohortConflict,
    DrainageNeedConflict,
    bind_reclamation_drainage,
    bind_reclamation_gypsum,
    build_analog_field_product,
    build_drainage_assessment,
    build_mobile_visual_observation,
    build_reclamation_assessment,
    build_reclamation_economics,
    reconcile_reclamation_drainage_need,
)

from shared.contracts.soil.p3 import (
    AnalogFieldRequest,
    DrainageAssessmentProduct,
    DrainageAssessmentRequest,
    MobileSoilImageRequest,
    ReclamationAssessmentRequest,
    ReclamationEconomicsRequest,
)

router = APIRouter()


def _tenant():
    t = main._REQ_TENANT.get()
    if not t:
        raise HTTPException(400, "X-Tenant-Id required")
    return t


def _auth(token):
    main._require_service_token(token)


async def _scope(field_id, payload, token):
    _auth(token)
    t = _tenant()
    if payload.tenant_id != t or payload.field_id != field_id:
        raise HTTPException(403, "scope mismatch")
    if not main._pool:
        raise HTTPException(503, "database unavailable")
    if await main._require_field_tenant(field_id) != t:
        raise HTTPException(403, "field ownership unproven")
    return t


def _identity(payload):
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str).encode()
    return hashlib.sha256(raw).hexdigest()


def _drainage_snapshot_digest(assessment):
    # The owner may refresh generated_at on replay without changing the assessed evidence.
    return _identity({key: value for key, value in assessment.items() if key != "generated_at"})


@router.post("/v1/fields/{field_id}/soil/mobile-images/analyze", status_code=201)
async def mobile(field_id: str, payload: MobileSoilImageRequest, x_agent_token: str = Header(None)):
    t = await _scope(field_id, payload, x_agent_token)
    p = build_mobile_visual_observation(payload)
    return await p3_store.save(
        main._pool,
        table="soil_visual_observations",
        id_column="visual_observation_id",
        product_id=p.visual_observation_id,
        tenant_id=t,
        field_id=field_id,
        product_type="mobile_soil_visual_observation",
        version=payload.model_version,
        identity_hash=_identity({"image_id": payload.image_id, "model": payload.model_version}),
        payload=p.model_dump(mode="json"),
    )


@router.post("/v1/fields/{field_id}/soil/analog-estimate", status_code=201)
async def analog(field_id: str, payload: AnalogFieldRequest, x_agent_token: str = Header(None)):
    t = await _scope(field_id, payload, x_agent_token)
    try:
        p = build_analog_field_product(payload)
    except AnalogCohortConflict as exc:
        raise HTTPException(422, str(exc)) from exc
    # Candidate IDs and tenant_group are caller-supplied, not proof of ownership.
    # No registered sharing policy is consulted here; require same-tenant ownership.
    for candidate in payload.candidates:
        if await main._require_field_tenant(candidate.field_id) != t:
            raise HTTPException(403, "analog cohort ownership unproven")
    return await p3_store.save(
        main._pool,
        table="soil_analog_products",
        id_column="analog_product_id",
        product_id=p.product_id,
        tenant_id=t,
        field_id=field_id,
        product_type="analog_field_estimate",
        version=p.model_version,
        identity_hash=_identity(payload.model_dump(mode="json")),
        payload=p.model_dump(mode="json"),
    )


@router.post("/v1/fields/{field_id}/soil/drainage-assessment", status_code=201)
async def drainage(
    field_id: str, payload: DrainageAssessmentRequest, x_agent_token: str = Header(None)
):
    t = await _scope(field_id, payload, x_agent_token)
    p = build_drainage_assessment(payload)
    return await p3_store.save(
        main._pool,
        table="soil_drainage_assessments",
        id_column="drainage_assessment_id",
        product_id=p.product_id,
        tenant_id=t,
        field_id=field_id,
        product_type="drainage_assessment",
        version=p.assessment_version,
        identity_hash=_identity(payload.model_dump(mode="json")),
        payload=p.model_dump(mode="json"),
    )


@router.post("/v1/fields/{field_id}/soil/reclamation-assessment", status_code=201)
async def reclamation(
    field_id: str, payload: ReclamationAssessmentRequest, x_agent_token: str = Header(None)
):
    t = await _scope(field_id, payload, x_agent_token)
    stored = await p3_store.latest(
        main._pool, table="soil_drainage_assessments", tenant_id=t, field_id=field_id
    )
    owner = None
    if stored is not None:
        try:
            if not isinstance(stored, dict) or not {
                "product_id",
                "generated_at",
                "limitations",
            }.issubset(stored):
                raise ValueError("missing drainage evidence")
            owner = DrainageAssessmentProduct.model_validate(stored)
            if (
                owner.tenant_id != t
                or owner.field_id != field_id
                or owner.geometry_hash != payload.geometry_hash
                or not owner.product_id.strip()
                or not owner.assessment_version.strip()
                or owner.provenance.get("method") != "governed_multi_evidence_screening"
                or owner.provenance.get("engineering_design") is not False
                or owner.provenance.get("requires_field_verification") is not True
            ):
                raise ValueError("invalid drainage evidence")
        except (TypeError, ValueError) as exc:
            raise HTTPException(
                409, "stored drainage assessment unverified; re-run drainage assessment"
            ) from exc
    try:
        drainage_provenance = reconcile_reclamation_drainage_need(payload.drainage_need, stored)
    except DrainageNeedConflict as exc:
        raise HTTPException(409, str(exc)) from exc
    if stored is not None:
        drainage_provenance["drainage_assessment_snapshot_digest"] = _drainage_snapshot_digest(
            stored
        )
    effective = payload
    if owner is not None:
        # Screening is not an engineering approval, even when the caller says it is.
        effective = payload.model_copy(update={"drainage_engineering_verified": False})
        drainage_provenance["drainage_owner_evidence"] = {
            "product_id": owner.product_id,
            "assessment_version": owner.assessment_version,
            "drainage_need": owner.drainage_need,
            "limitations": owner.limitations,
            "prerequisites": owner.prerequisites,
            "blocked_actions": owner.blocked_actions,
            "engineering_design": False,
            "requires_field_verification": True,
            "execution_authorized": False,
        }
        drainage_provenance["limitations"] = owner.limitations
    p = build_reclamation_assessment(effective)
    if owner is not None:
        # The source snapshot's restrictions must survive the existing decision engine.
        p.assessment_version += "+drainage-owner-screening.v1"
        p.blocked_actions = sorted(
            set(p.blocked_actions)
            | set(owner.blocked_actions)
            | {"reclamation_execution", "leaching_requirement"}
        )
        p.allowed_actions = sorted(set(p.allowed_actions) - set(p.blocked_actions))
    p.provenance.update(drainage_provenance)
    identity_payload = payload.model_dump(mode="json")
    if payload.lab_sample is None:
        identity_payload.pop("lab_sample", None)
    elif payload.lab_sample.exchangeable_sodium is None:
        identity_payload["lab_sample"].pop("exchangeable_sodium", None)
    if payload.gypsum_scenario is None:
        # Normalize omitted scenarios and explicit nulls alike.
        identity_payload.pop("gypsum_scenario", None)
    if payload.land_capability_scenario is None:
        identity_payload.pop("land_capability_scenario", None)
    return await p3_store.save(
        main._pool,
        table="soil_reclamation_assessments",
        id_column="reclamation_assessment_id",
        product_id=p.product_id,
        tenant_id=t,
        field_id=field_id,
        product_type="reclamation_assessment",
        version=p.assessment_version,
        identity_hash=_identity({"request": identity_payload, "drainage": drainage_provenance}),
        payload=p.model_dump(mode="json"),
    )


@router.post("/v1/fields/{field_id}/soil/reclamation-economics", status_code=201)
async def economics(
    field_id: str, payload: ReclamationEconomicsRequest, x_agent_token: str = Header(None)
):
    t = await _scope(field_id, payload, x_agent_token)
    effective = payload
    identity = payload.model_dump(mode="json")
    version = "reclamation-economics-v1"
    evidence = None
    if payload.expected_reclamation_assessment_id is not None:
        stored = await p3_store.latest(
            main._pool, table="soil_reclamation_assessments", tenant_id=t, field_id=field_id
        )
        try:
            effective, evidence = bind_reclamation_gypsum(payload, stored)
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
        evidence["assessment_content_digest"] = _drainage_snapshot_digest(stored)
        evidence["assessment_content_digest_scheme"] = "assessment-snapshot-v1"
        identity = {
            "request": identity,
            "assessment_content_digest": evidence["assessment_content_digest"],
        }
        version = "reclamation-economics-owner-gypsum-v1"
    drainage_evidence = None
    if evidence is not None and effective.expected_drainage_assessment_id is None:
        # Owner gypsum evidence can depend on a stored drainage decision. Follow
        # that exact source rather than silently pricing drainage as zero.
        reclamation_provenance = stored["provenance"]
        if reclamation_provenance.get("drainage_need_source") == "stored_drainage_assessment":
            drainage_id = reclamation_provenance.get("drainage_assessment_product_id")
            if not isinstance(drainage_id, str) or not drainage_id.strip():
                raise HTTPException(
                    409, "re-run reclamation assessment against the drainage assessment"
                )
            effective = effective.model_copy(
                update={"expected_drainage_assessment_id": drainage_id}
            )
    if effective.expected_drainage_assessment_id is not None:
        stored_drainage = await p3_store.latest(
            main._pool, table="soil_drainage_assessments", tenant_id=t, field_id=field_id
        )
        try:
            effective, drainage_evidence = bind_reclamation_drainage(effective, stored_drainage)
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
        snapshot_digest = _drainage_snapshot_digest(stored_drainage)
        if evidence is not None:
            if evidence["geometry_hash"] != drainage_evidence["geometry_hash"]:
                raise HTTPException(409, "reclamation and drainage assessment geometry mismatch")
            # Both products may be latest for this field but belong to different assessment chains.
            reclamation_provenance = stored.get("provenance")
            if (
                not isinstance(reclamation_provenance, dict)
                or reclamation_provenance.get("drainage_need_source")
                != "stored_drainage_assessment"
                or reclamation_provenance.get("drainage_assessment_product_id")
                != drainage_evidence["product_id"]
                or reclamation_provenance.get("drainage_assessment_snapshot_digest")
                != snapshot_digest
            ):
                raise HTTPException(
                    409, "re-run reclamation assessment against the selected drainage assessment"
                )
            evidence["drainage_assessment_product_id"] = drainage_evidence["product_id"]
            evidence["drainage_assessment_snapshot_digest"] = snapshot_digest
        drainage_evidence["assessment_content_digest"] = snapshot_digest
        drainage_evidence["assessment_content_digest_scheme"] = "assessment-snapshot-v1"
        identity = {
            "request_with_gypsum_source": identity,
            "drainage_assessment_content_digest": drainage_evidence["assessment_content_digest"],
        }
        version = (
            "reclamation-economics-owner-gypsum-drainage-v1"
            if evidence is not None
            else "reclamation-economics-owner-drainage-v1"
        )
    if evidence is not None and drainage_evidence is None:
        # The caller's word on drainage ends once the field has a stored assessment: the reclamation
        # assessment priced here would be made on that one (get_reclamation reads "changed").
        if (
            await p3_store.latest(
                main._pool, table="soil_drainage_assessments", tenant_id=t, field_id=field_id
            )
            is not None
        ):
            raise HTTPException(
                409, "re-run reclamation assessment against the stored drainage assessment"
            )
        # An owner gypsum estimate does not establish that drainage is unnecessary.
        # Preserve manual planning only when the caller explicitly supplies the assumption.
        if "drainage_required" not in payload.model_fields_set:
            raise HTTPException(409, "drainage assessment or explicit planning assumption required")
    p = build_reclamation_economics(effective)
    if evidence is not None and drainage_evidence is None:
        p.provenance["drainage_cost_basis"] = {
            "source": "caller_asserted",
            "drainage_required": effective.drainage_required,
            "input_quality": "caller_supplied_unverified",
            "execution_authorized": False,
            "local_compliance_evaluated": False,
        }
    if evidence is not None:
        p.provenance["gypsum_quantity_source"] = evidence
    if drainage_evidence is not None:
        p.provenance["drainage_quantity_source"] = drainage_evidence
    return await p3_store.save(
        main._pool,
        table="soil_reclamation_economics",
        id_column="economics_product_id",
        product_id=p.product_id,
        tenant_id=t,
        field_id=field_id,
        product_type="reclamation_economics",
        version=version,
        identity_hash=_identity(identity),
        payload=p.model_dump(mode="json"),
    )


async def _current(field_id, token, table, msg):
    _auth(token)
    t = _tenant()
    if not main._pool:
        raise HTTPException(503, "database unavailable")
    if await main._require_field_tenant(field_id) != t:
        raise HTTPException(403, "field ownership unproven")
    out = await p3_store.latest(main._pool, table=table, tenant_id=t, field_id=field_id)
    if not out:
        raise HTTPException(404, msg)
    return out


@router.get("/v1/fields/{field_id}/soil/mobile-images/latest")
async def get_mobile(field_id: str, x_agent_token: str = Header(None)):
    return await _current(
        field_id, x_agent_token, "soil_visual_observations", "visual observation not found"
    )


@router.get("/v1/fields/{field_id}/soil/analog-estimate")
async def get_analog(field_id: str, x_agent_token: str = Header(None)):
    return await _current(
        field_id, x_agent_token, "soil_analog_products", "analog estimate not found"
    )


@router.get("/v1/fields/{field_id}/soil/drainage-assessment")
async def get_drainage(field_id: str, x_agent_token: str = Header(None)):
    return await _current(
        field_id, x_agent_token, "soil_drainage_assessments", "drainage assessment not found"
    )


@router.get("/v1/fields/{field_id}/soil/reclamation-assessment")
async def get_reclamation(field_id: str, x_agent_token: str = Header(None)):
    out = await _current(
        field_id, x_agent_token, "soil_reclamation_assessments", "reclamation assessment not found"
    )
    provenance = out.get("provenance")
    if not isinstance(provenance, dict) or provenance.get("drainage_need_source") not in (
        "stored_drainage_assessment",
        "caller_asserted",
    ):
        return out
    tenant = _tenant()
    # The caller's own statement is taken only while the field has no stored assessment: once one
    # exists, it is what a new assessment would be made on.
    asserted = provenance["drainage_need_source"] == "caller_asserted"
    source_id = provenance.get("drainage_assessment_product_id")
    expected_digest = provenance.get("drainage_assessment_snapshot_digest")
    status = "unproven"
    if (
        (
            asserted
            or isinstance(source_id, str)
            and source_id.strip()
            and isinstance(expected_digest, str)
            and len(expected_digest) == 64
            and all(c in "0123456789abcdef" for c in expected_digest)
        )
        and out.get("tenant_id") == tenant
        and out.get("field_id") == field_id
    ):
        current = await p3_store.latest(
            main._pool, table="soil_drainage_assessments", tenant_id=tenant, field_id=field_id
        )
        if current is None:
            status = "missing"
        elif (
            isinstance(current, dict)
            and current.get("tenant_id") == tenant
            and current.get("field_id") == field_id
        ):
            if (
                asserted
                or current.get("product_id") != source_id
                or _drainage_snapshot_digest(current) != expected_digest
            ):
                status = "changed"
            elif (
                isinstance(out.get("geometry_hash"), str)
                and out["geometry_hash"].strip()
                and current.get("geometry_hash") == out["geometry_hash"]
            ):
                status = "matched_at_read"
    # Preserve the historical assessment and its restrictions. This is a separate
    # owner read, not a new assessment, engineering approval, or atomic snapshot.
    return {
        **out,
        "provenance": {
            **provenance,
            "owner_source_readback": {"drainage_assessment_source": status},
        },
    }


@router.get("/v1/fields/{field_id}/soil/reclamation-economics")
async def get_economics(field_id: str, x_agent_token: str = Header(None)):
    out = await _current(
        field_id, x_agent_token, "soil_reclamation_economics", "reclamation economics not found"
    )
    provenance = out.get("provenance")
    if not isinstance(provenance, dict):
        return out
    tenant = _tenant()
    readback = {}
    for key, table in (
        ("gypsum_quantity_source", "soil_reclamation_assessments"),
        ("drainage_quantity_source", "soil_drainage_assessments"),
    ):
        if key not in provenance:
            continue
        source = provenance[key]
        if (
            not isinstance(source, dict)
            or not source.get("product_id")
            or not source.get("assessment_content_digest")
        ):
            readback[key] = "unproven"
            continue
        scheme = source.get("assessment_content_digest_scheme", "full-payload-v1")
        if scheme not in ("full-payload-v1", "assessment-snapshot-v1"):
            readback[key] = "unproven"
            continue
        digest = _drainage_snapshot_digest if scheme == "assessment-snapshot-v1" else _identity
        current = await p3_store.latest(
            main._pool, table=table, tenant_id=tenant, field_id=field_id
        )
        if current is None:
            readback[key] = "missing"
        elif current.get("tenant_id") != tenant or current.get("field_id") != field_id:
            readback[key] = "unproven"
        elif (
            current.get("product_id") != source["product_id"]
            or digest(current) != source["assessment_content_digest"]
        ):
            readback[key] = "changed"
        else:
            readback[key] = "matched_at_read"
    if (
        readback.get("gypsum_quantity_source") == "matched_at_read"
        and "drainage_quantity_source" not in provenance
        and await p3_store.latest(
            main._pool, table="soil_drainage_assessments", tenant_id=tenant, field_id=field_id
        )
        is not None
    ):
        # Priced on the caller's word about drainage. The field has a stored assessment since, so
        # the reclamation assessment behind this price is superseded, as get_reclamation says.
        readback["gypsum_quantity_source"] = "changed"
    if not readback:
        return out
    # Historical result remains intact; these are separate, non-atomic owner reads.
    return {**out, "provenance": {**provenance, "owner_source_readback": readback}}
