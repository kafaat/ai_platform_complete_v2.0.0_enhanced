from __future__ import annotations

import json
import os
import uuid
from datetime import UTC, datetime

import main
import p4_store
import sensor_calibration
from fastapi import APIRouter, Header, HTTPException, Request
from p5_certification import build_calibration, build_learning_manifest, certify, evaluate_promotion
from pydantic import ValidationError

from shared.contracts.soil.p4 import SoilLearningAttribution
from shared.contracts.soil.p5 import (
    FieldValidationRecord,
    ProductionCertificationRecord,
    RegionalCalibrationArtifact,
)
from shared.security.gateway_deps import signed_identity, verified_approver
from shared.security.specialty_authority import (
    AuthorityRefused,
    require_specialty,
    same_actor,
    specialty_enforcement_requested,
)

router = APIRouter()


def _tenant():
    t = main._REQ_TENANT.get()
    if not t:
        raise HTTPException(400, "X-Tenant-Id required")
    return t


async def _ctx(field_id, token):
    main._require_service_token(token)
    t = _tenant()
    if not main._pool:
        raise HTTPException(503, "database unavailable")
    if await main._require_field_tenant(field_id) != t:
        raise HTTPException(403, "field ownership unverified")
    return t


@router.post("/v1/fields/{field_id}/soil/validations", status_code=201)
async def create_validation(
    field_id: str, payload: FieldValidationRecord, x_agent_token: str = Header(None)
):
    t = await _ctx(field_id, x_agent_token)
    if payload.tenant_id != t or payload.field_id != field_id:
        raise HTTPException(403, "scope mismatch")
    try:
        return await p4_store.insert_field_validation(
            main._pool, payload=payload.model_dump(mode="json")
        )
    except p4_store.ValidationWriteConflict as exc:
        raise HTTPException(409, "validation identity unavailable for this evidence") from exc


@router.post("/v1/soil/calibrations/build", status_code=201)
async def create_calibration(payload: dict, x_agent_token: str = Header(None)):
    main._require_service_token(x_agent_token)
    t = _tenant()
    if not main._pool:
        raise HTTPException(503, "database unavailable")
    # References select persistent records and cannot alter the accepted values.
    # Bound a spatial run before parsing individual measurements.
    submitted = _validation_references(payload)
    if any(r.tenant_id != t for r in submitted):
        raise HTTPException(403, "scope mismatch")

    # The request selects owner records; it cannot supply new field measurements
    # or change the acceptance of an existing validation at calibration time.
    rows = []
    for reference in submitted:
        try:
            stored = await p4_store.get_field_validation(
                main._pool, validation_id=reference.validation_id, tenant_id=t
            )
        except p4_store.ValidationSourceMismatch as exc:
            raise HTTPException(503, "stored validation invalid") from exc
        if stored is None:
            raise HTTPException(404, "validation not found")
        try:
            record = FieldValidationRecord.model_validate(stored)
        except ValidationError as exc:
            raise HTTPException(503, "stored validation invalid") from exc
        if record.tenant_id != t or record.validation_id != reference.validation_id:
            raise HTTPException(404, "validation not found")
        if await main._require_field_tenant(record.field_id) != t:
            raise HTTPException(403, "field ownership unverified")
        if record != reference:
            raise HTTPException(409, "validation changed; read the owner record again")
        rows.append(record)

    try:
        item = build_calibration(
            tenant_id=t,
            governorate=payload["governorate"],
            crop=payload.get("crop"),
            product_type=payload["product_type"],
            dataset_version=payload["dataset_version"],
            model_version=payload["model_version"],
            records=rows,
            minimum_samples=int(payload.get("minimum_samples", 20)),
            # optional: fields used to train the model — overlap with validation fails leakage
            training_field_ids=(
                payload["training_field_ids"]
                if isinstance(payload.get("training_field_ids"), list)
                else None
            ),
            training_ids_trusted=False,
        )
    except (KeyError, TypeError, ValueError, AttributeError) as exc:
        raise HTTPException(422, "invalid calibration inputs or spatial evidence") from exc
    return await p4_store.save(
        main._pool,
        table="soil_regional_calibrations",
        id_column="calibration_id",
        record_id=item.calibration_id,
        tenant_id=t,
        field_id="regional",
        extra={
            "governorate": item.governorate,
            "crop": item.crop,
            "product_type": item.product_type,
            "status": item.status,
        },
        payload=item.model_dump(mode="json"),
    )


@router.post("/v1/soil/calibrations/{calibration_id}/evaluate")
async def evaluate_calibration(
    calibration_id: str, payload: RegionalCalibrationArtifact, x_agent_token: str = Header(None)
):
    main._require_service_token(x_agent_token)
    t = _tenant()
    if payload.tenant_id != t or payload.calibration_id != calibration_id:
        raise HTTPException(403, "scope mismatch")
    if not main._pool:
        raise HTTPException(503, "database unavailable")
    try:
        stored = await p4_store.get_regional_calibration(
            main._pool, calibration_id=calibration_id, tenant_id=t
        )
    except p4_store.ValidationSourceMismatch as exc:
        raise HTTPException(503, "stored calibration invalid") from exc
    if stored is None:
        raise HTTPException(404, "calibration not found")
    try:
        artifact = RegionalCalibrationArtifact.model_validate(stored)
    except ValidationError as exc:
        raise HTTPException(503, "stored calibration invalid") from exc
    if artifact.tenant_id != t or artifact.calibration_id != calibration_id:
        raise HTTPException(404, "calibration not found")
    if artifact != payload:
        raise HTTPException(409, "calibration changed; read the owner record again")
    return await _evaluate_owner_calibration(artifact, t)


@router.post("/v1/soil/production-certifications", status_code=201)
async def create_certification(
    payload: ProductionCertificationRecord, x_agent_token: str = Header(None)
):
    main._require_service_token(x_agent_token)
    t = _tenant()
    if payload.tenant_id != t:
        raise HTTPException(403, "scope mismatch")
    item = certify(payload)
    return await p4_store.save(
        main._pool,
        table="soil_production_certifications",
        id_column="certification_id",
        record_id=item.certification_id,
        tenant_id=t,
        field_id="release",
        extra={
            "release_ref": item.release_ref,
            "environment": item.environment,
            "certified": item.certified,
        },
        payload=item.model_dump(mode="json"),
    )


@router.post("/v1/soil/learning-datasets", status_code=201)
async def create_learning_dataset(payload: dict, x_agent_token: str = Header(None)):
    main._require_service_token(x_agent_token)
    t = _tenant()
    if not main._pool:
        raise HTTPException(503, "database unavailable")
    if "revalidate_dataset_id" in payload:
        from fastapi.responses import JSONResponse
        from p5_history import DatasetUnavailable, load_training_dataset

        key = payload["revalidate_dataset_id"]
        if len(payload) != 1 or not isinstance(key, str) or not key.strip():
            raise HTTPException(422, "invalid revalidation request")
        try:
            checked = await load_training_dataset(
                main._pool, tenant_id=t, dataset_id=key, field_owner=main._require_field_tenant
            )
        except DatasetUnavailable as exc:
            raise HTTPException(409, "historical dataset cannot be reproduced") from exc
        if checked is None:
            raise HTTPException(404, "dataset not found")
        return JSONResponse(status_code=200, content=checked[0])
    references = payload.get("learning_rows", [])
    if not isinstance(references, list) or any(
        not isinstance(ref, dict)
        or not isinstance(ref.get("learning_id"), str)
        or not ref["learning_id"].strip()
        for ref in references
    ):
        raise HTTPException(422, "invalid learning references")
    if any("tenant_id" in ref and ref["tenant_id"] != t for ref in references):
        raise HTTPException(403, "scope mismatch")

    # P5 selects existing P4 owner records, not caller-supplied training labels.
    # Preserve duplicates so the existing leakage gate still detects them.
    rows = []
    for reference in references:
        try:
            stored = await p4_store.get_learning_attribution(
                main._pool, learning_id=reference["learning_id"], tenant_id=t
            )
        except p4_store.LearningSourceMismatch as exc:
            raise HTTPException(503, "stored learning lineage invalid") from exc
        if stored is None:
            raise HTTPException(404, "learning attribution not found")
        try:
            record = SoilLearningAttribution.model_validate(stored)
        except ValidationError as exc:
            raise HTTPException(503, "stored learning attribution invalid") from exc
        if record.tenant_id != t or record.learning_id != reference["learning_id"]:
            raise HTTPException(404, "learning attribution not found")
        if await main._require_field_tenant(record.field_id) != t:
            raise HTTPException(403, "field ownership unverified")
        if any(key not in stored or value != stored[key] for key, value in reference.items()):
            raise HTTPException(409, "learning attribution changed; read the owner record again")
        rows.append(record.model_dump(mode="json"))

    item = build_learning_manifest(
        tenant_id=t,
        name=payload["name"],
        version=payload["version"],
        learning_rows=rows,
        feature_schema_version=payload["feature_schema_version"],
        target_schema_version=payload["target_schema_version"],
    )
    return await p4_store.save(
        main._pool,
        table="soil_learning_datasets",
        id_column="dataset_id",
        record_id=item.dataset_id,
        tenant_id=t,
        field_id="dataset",
        extra={
            "name": item.name,
            "version": item.version,
            "eligible_for_training": item.eligible_for_training,
        },
        payload=item.model_dump(mode="json"),
    )


def _validation_references(payload):
    from spatial_validation import MAX_SAMPLES, MODEL

    references = payload.get("validations", [])
    if not isinstance(references, list):
        raise HTTPException(422, "invalid validation references")
    if payload.get("model_version") == MODEL and len(references) > MAX_SAMPLES:
        raise HTTPException(422, "too many spatial samples")
    try:
        return [FieldValidationRecord.model_validate(x) for x in references]
    except (ValidationError, TypeError) as exc:
        raise HTTPException(422, "invalid validation references") from exc


async def _evaluate_owner_calibration(artifact, t):
    from spatial_validation import MAX_SAMPLES, MODEL

    if artifact.model_version != MODEL and not artifact.spatial_run_sha256:
        return evaluate_promotion(artifact).model_dump(mode="json")

    if len(artifact.source_validation_ids) > MAX_SAMPLES:
        raise HTTPException(503, "stored spatial evidence invalid")
    rows = []
    for validation_id in artifact.source_validation_ids:
        try:
            raw = await p4_store.get_field_validation(
                main._pool, validation_id=validation_id, tenant_id=t
            )
            row = FieldValidationRecord.model_validate(raw)
        except (ValidationError, p4_store.ValidationSourceMismatch) as exc:
            raise HTTPException(503, "stored spatial evidence unavailable") from exc
        if row.tenant_id != t or row.validation_id != validation_id:
            raise HTTPException(503, "stored spatial evidence mismatch")
        if await main._require_field_tenant(row.field_id) != t:
            raise HTTPException(403, "field ownership unverified")
        rows.append(row)
    return evaluate_promotion(artifact, source_records=rows, owner_records=rows).model_dump(
        mode="json"
    )


# ─── SM-03: field calibration of a soil-moisture probe (candidate, then approved) ───────────────
# Stored in soil_regional_calibrations (v165) under product_type soil_moisture_sensor_linear, one
# row per version: approving writes a new approved row and leaves the candidate as it was. The
# platform's water balance applies only an approved version (api/water_ledger_inputs.py).


def _signed_person_required() -> bool:
    """Always in production, and wherever ``SOIL_REQUIRE_SIGNED_APPROVER`` is on (compose, Helm)."""
    flag = os.getenv("SOIL_REQUIRE_SIGNED_APPROVER", "").strip().lower()
    return os.getenv("SAHOOL_ENV", os.getenv("ENVIRONMENT", "")).strip().lower() in {
        "prod",
        "production",
    } or flag in {"1", "true", "yes", "on"}


def _calibration_person(request: Request, tenant: str, declared) -> tuple[str | None, str]:
    """Who builds or approves a calibration, and how that is known (ADR-0053).

    The person's access token, verified here and bound to ``tenant``, decides; a name in the body
    that contradicts it is refused. Where a signed person is required a request without one is
    401; elsewhere the declared name is kept and recorded as unverified.
    """
    if signed_identity(request) is None:
        if _signed_person_required():
            raise HTTPException(401, "verified_approver_required")
        return declared, sensor_calibration.DECLARED_IDENTITY
    person = verified_approver(request, tenant=tenant)
    if declared is not None and not same_actor(declared, person.user_id):
        raise HTTPException(403, "approver_identity_mismatch")
    return person.user_id, sensor_calibration.SIGNED_IDENTITY


async def _sensor_calibration(calibration_id: str, tenant_id: str):
    async with main._pool.acquire() as conn, conn.transaction():
        await conn.execute("SELECT set_config('app.current_tenant',$1,true)", tenant_id)
        row = await conn.fetchrow(
            "SELECT field_id, status, payload FROM soil_regional_calibrations"
            " WHERE calibration_id=$1 AND tenant_id=$2 AND product_type=$3",
            calibration_id,
            tenant_id,
            sensor_calibration.PRODUCT_TYPE,
        )
    if row is None:
        return None
    payload = row["payload"]
    return json.loads(payload) if isinstance(payload, str) else payload


async def _save_sensor_calibration(
    t: str, record: dict, governorate: str, *, insert_only: bool = False
):
    return await p4_store.save(
        main._pool,
        table="soil_regional_calibrations",
        id_column="calibration_id",
        record_id=record["calibration_id"],
        tenant_id=t,
        field_id=record["field_id"],
        extra={
            "governorate": governorate,
            "crop": None,
            "product_type": sensor_calibration.PRODUCT_TYPE,
            "status": record["status"],
        },
        payload={**record, "governorate": governorate},
        insert_only=insert_only,
    )


@router.post("/v1/soil/fields/{field_id}/sensor-calibrations", status_code=201)
async def build_sensor_calibration(
    request: Request, field_id: str, payload: dict, x_agent_token: str = Header(None)
):
    """Fit a candidate from oven-dry reference samples taken beside the probe."""
    t = await _ctx(field_id, x_agent_token)
    built_by, identity = _calibration_person(request, t, payload.get("built_by"))
    try:
        record = sensor_calibration.candidate(
            calibration_id="smc_" + uuid.uuid4().hex[:20],
            field_id=field_id,
            request={**payload, "built_by": built_by},
            now=datetime.now(UTC),
            identity=identity,
        )
    except sensor_calibration.CalibrationRefused as exc:
        raise HTTPException(422, exc.code) from exc
    return await _save_sensor_calibration(t, record, str(payload.get("governorate") or "field"))


@router.post(
    "/v1/soil/fields/{field_id}/sensor-calibrations/{calibration_id}/approve", status_code=201
)
async def approve_sensor_calibration(
    request: Request,
    field_id: str,
    calibration_id: str,
    payload: dict,
    x_agent_token: str = Header(None),
):
    """A specialist approves a candidate for a validity window; a new approved row is written."""
    t = await _ctx(field_id, x_agent_token)
    approved_by, identity = _calibration_person(request, t, payload.get("approved_by"))
    if specialty_enforcement_requested():
        # ADR-0052: specialties are read by the platform only, so this service cannot prove one;
        # while they are enforced the approval is refused, never assumed.
        try:
            require_specialty(None, "soil")
        except AuthorityRefused as exc:
            raise HTTPException(403, exc.detail()) from exc
    stored = await _sensor_calibration(calibration_id, t)
    if stored is None or stored.get("field_id") != field_id:
        raise HTTPException(404, "calibration not found")
    if stored.get("status") == "candidate" and (
        await _sensor_calibration(sensor_calibration.approved_id(calibration_id), t)
    ):
        # Already approved: say so before judging the new request's window (the insert below
        # is what decides a concurrent pair).
        raise HTTPException(409, "candidate_already_approved")
    try:
        record = sensor_calibration.approved(
            stored,
            approved_by=approved_by,
            valid_from=payload.get("valid_from"),
            valid_until=payload.get("valid_until"),
            now=datetime.now(UTC),
            identity=identity,
        )
    except sensor_calibration.CalibrationRefused as exc:
        raise HTTPException(422, exc.code) from exc
    record["calibration_id"] = sensor_calibration.approved_id(calibration_id)
    # Approved once. The row's id derives from the candidate's and the INSERT does nothing on
    # conflict, so the database decides: of two approvals, sequential or concurrent, only the
    # first writes; the other is refused. (A read-then-write check let both through, #2006 N1.)
    saved = await _save_sensor_calibration(
        t, record, str(stored.get("governorate") or "field"), insert_only=True
    )
    if saved is None:
        raise HTTPException(409, "candidate_already_approved")
    return saved
