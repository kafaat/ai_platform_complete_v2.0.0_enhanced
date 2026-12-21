"""P5 validation, calibration, certification and learning governance."""

from __future__ import annotations

import hashlib
import json
import math
from collections import defaultdict
from collections.abc import Iterable

from spatial_validation import MODEL, approved_run, input_digest, spatial_predictions, verify_folds

from shared.contracts.soil.p5 import (
    AcceptanceThreshold,
    CalibrationMetric,
    CalibrationPromotionDecision,
    FieldValidationRecord,
    LearningDatasetManifest,
    ProductionCertificationRecord,
    RegionalCalibrationArtifact,
)

DEFAULT_THRESHOLDS = {
    ("texture_probability", "clay_pct"): AcceptanceThreshold(
        product_type="texture_probability",
        property_name="clay_pct",
        min_samples=30,
        max_mae=8,
        max_rmse=11,
        max_abs_bias=4,
        min_r2=0.55,
    ),
    ("salinity", "ec_ds_m"): AcceptanceThreshold(
        product_type="salinity",
        property_name="ec_ds_m",
        min_samples=25,
        max_mae=1.5,
        max_rmse=2.0,
        max_abs_bias=0.75,
        min_r2=0.60,
    ),
    ("mobile_visual", "surface_salinity_probability"): AcceptanceThreshold(
        product_type="mobile_visual",
        property_name="surface_salinity_probability",
        min_samples=40,
        max_mae=0.15,
        max_rmse=0.20,
        max_abs_bias=0.08,
        min_r2=0.50,
    ),
}


def _r2(y, p):
    if len(y) < 2:
        return None
    mean = sum(y) / len(y)
    ss = sum((v - mean) ** 2 for v in y)
    if ss == 0:
        return None
    return 1 - sum((a - b) ** 2 for a, b in zip(y, p, strict=False)) / ss


# Diagnostic for field representation in the observed prediction errors.
DIVERSITY_MIN_FIELDS = 3
DIVERSITY_MAX_FIELD_SHARE = 0.5


def _field_diversity_ok(field_by_observation: dict[tuple[str, str], str]) -> bool:
    n = len(field_by_observation)
    if n == 0:
        return False
    per_field: dict[str, int] = defaultdict(int)
    for field_id in field_by_observation.values():
        per_field[field_id] += 1
    if len(per_field) < DIVERSITY_MIN_FIELDS:
        return False
    return max(per_field.values()) / n <= DIVERSITY_MAX_FIELD_SHARE


def build_calibration(
    *,
    tenant_id: str,
    governorate: str,
    crop: str | None,
    product_type: str,
    dataset_version: str,
    model_version: str,
    records: Iterable[FieldValidationRecord],
    minimum_samples: int = 20,
    training_field_ids: Iterable[str] | None = None,
    training_ids_trusted: bool = True,
) -> RegionalCalibrationArtifact:
    """يبني مُعايرة إقليميّة من سجلّات تحقّق ميدانيّ مقبولة.

    * ``n`` لكلّ خاصّيّة = عدد الملاحظات المميّزة ``(validation_id, property)`` — تكرار السجلّ
      نفسه لا يضخّم العيّنة. صفوف الخطأ تُزال ازدواجيّتها على ``(validation_id, property,
      depth_cm)``.
    * ``leakage_checks_passed`` يُحسَب على **المدخل قبل إزالة الازدواج**: أيّ ``validation_id``
      مكرَّر ⇒ False؛ وإن مُرِّرت ``training_field_ids`` فأيّ حقل تحقّق موجود في التدريب ⇒ False.
    * ``field_diversity_passed``: ≥3 حقول مميّزة ولا يتجاوز نصيب حقل واحد نصف الملاحظات المميّزة.
    """
    all_records = list(records)
    baseline_evidence = None
    if model_version == MODEL:
        if training_field_ids:
            raise ValueError("spatial baseline fits its own training fields")
        all_records, baseline_evidence = spatial_predictions(
            all_records,
            tenant_id=tenant_id,
            governorate=governorate,
            crop=crop,
            product_type=product_type,
            dataset_version=dataset_version,
        )
    id_counts: dict[str, int] = defaultdict(int)
    for r in all_records:
        id_counts[r.validation_id] += 1
    duplicated_ids = any(c > 1 for c in id_counts.values())

    accepted = []
    seen_ids: set[str] = set()
    for r in all_records:
        if not (
            r.tenant_id == tenant_id
            and r.accepted
            and r.governorate == governorate
            and (crop is None or r.crop == crop)
        ):
            continue
        if r.validation_id in seen_ids:
            continue  # first occurrence only; the duplication itself fails leakage below
        seen_ids.add(r.validation_id)
        accepted.append(r)

    grouped: dict[str, list] = defaultdict(list)
    observation_field: dict[str, dict[tuple[str, str], str]] = defaultdict(dict)
    seen_rows: set[tuple[str, str, int | None]] = set()
    for r in accepted:
        for m in r.measurements:
            if m.predicted_value is None:
                continue
            row_key = (r.validation_id, m.property_name, m.depth_cm)
            if row_key in seen_rows:
                continue
            seen_rows.add(row_key)
            grouped[m.property_name].append((m.measured_value, m.predicted_value))
            observation_field[m.property_name][(r.validation_id, m.property_name)] = r.field_id
    metrics = []
    for prop, rows in sorted(grouped.items()):
        y = [x[0] for x in rows]
        p = [x[1] for x in rows]
        errs = [b - a for a, b in zip(y, p, strict=False)]
        metrics.append(
            CalibrationMetric(
                property_name=prop,
                n=len(observation_field[prop]),
                mae=sum(abs(e) for e in errs) / len(errs),
                rmse=math.sqrt(sum(e * e for e in errs) / len(errs)),
                bias=sum(errs) / len(errs),
                r2=_r2(y, p),
                field_diversity_passed=_field_diversity_ok(observation_field[prop]),
            )
        )
    ids = sorted({r.validation_id for r in accepted})
    h = hashlib.sha256(json.dumps(ids, sort_keys=True).encode()).hexdigest()
    enough = bool(metrics) and all(m.n >= minimum_samples for m in metrics)
    fields = {r.field_id for r in accepted}
    training = list(training_field_ids or ())
    valid_training = bool(training) and all(isinstance(f, str) and f.strip() for f in training)
    overlap = any(isinstance(f, str) and f.strip() in fields for f in training)
    digest = input_digest(
        accepted,
        tenant_id=tenant_id,
        governorate=governorate,
        crop=crop,
        product_type=product_type,
        dataset_version=dataset_version,
        model_version=model_version,
    )
    evidence = approved_run(digest) if baseline_evidence is None else None
    status = "not_evaluated"
    run_hash = None
    if duplicated_ids or overlap or any(not f.strip() or f != f.strip() for f in fields):
        status = "failed"
    elif baseline_evidence:
        status = "passed"
    elif evidence:
        run, run_hash = evidence
        status = "passed" if verify_folds(run, fields) else "failed"
    elif training_ids_trusted and valid_training and fields:
        # Internal callers may compare known training IDs. This cannot prove spatial CV.
        status = "passed"
    return RegionalCalibrationArtifact(
        tenant_id=tenant_id,
        governorate=governorate,
        crop=crop,
        product_type=product_type,
        dataset_version=dataset_version,
        source_validation_ids=ids,
        metrics=metrics,
        minimum_samples=minimum_samples,
        status="candidate" if enough else "insufficient_data",
        model_version=model_version,
        training_data_hash=baseline_evidence["source_sha256"] if baseline_evidence else h,
        spatial_evidence=baseline_evidence,
        leakage_status=status,
        leakage_checks_passed=status == "passed",
        spatial_input_sha256=digest if baseline_evidence is None else None,
        spatial_run_sha256=run_hash,
    )


def _verified_spatial_run(artifact, source_records):
    """Only trusted owner records can establish CV; never trust a persisted flag."""
    if artifact.model_version != MODEL or not artifact.spatial_evidence or source_records is None:
        return False
    try:
        replay = build_calibration(
            tenant_id=artifact.tenant_id,
            governorate=artifact.governorate,
            crop=artifact.crop,
            product_type=artifact.product_type,
            dataset_version=artifact.dataset_version,
            model_version=artifact.model_version,
            records=source_records,
            minimum_samples=artifact.minimum_samples,
        )
    except (TypeError, ValueError):
        return False
    return (
        replay.model_copy(
            update={
                "calibration_id": artifact.calibration_id,
                "created_at": artifact.created_at,
            }
        )
        == artifact
    )


def evaluate_promotion(
    artifact: RegionalCalibrationArtifact,
    thresholds: list[AcceptanceThreshold] | None = None,
    *,
    owner_records: list[FieldValidationRecord] | None = None,
    source_records: Iterable[FieldValidationRecord] | None = None,
) -> CalibrationPromotionDecision:
    verified = _verified_spatial_run(artifact, source_records)
    reasons = []
    checked = []
    thresholds = thresholds or [
        v for (pt, _), v in DEFAULT_THRESHOLDS.items() if pt == artifact.product_type
    ]
    if not thresholds:
        reasons.append("acceptance_thresholds_missing")
    by = {m.property_name: m for m in artifact.metrics}
    if artifact.status != "candidate":
        reasons.append("calibration_not_candidate")
    # Rebuild from owner rows on every spatial decision, including after a run is revoked.
    if (
        artifact.model_version != MODEL
        and owner_records is not None
        and artifact.spatial_run_sha256
        and artifact.leakage_checks_passed
    ):
        replay = build_calibration(
            tenant_id=artifact.tenant_id,
            governorate=artifact.governorate,
            crop=artifact.crop,
            product_type=artifact.product_type,
            dataset_version=artifact.dataset_version,
            model_version=artifact.model_version,
            minimum_samples=artifact.minimum_samples,
            records=owner_records,
        )
        ignored = {"created_at", "calibration_id"}
        verified = replay.leakage_checks_passed and replay.model_dump(
            exclude=ignored
        ) == artifact.model_dump(exclude=ignored)
    if artifact.leakage_status == "not_evaluated":
        reasons.append("leakage_not_evaluated")
    elif not artifact.leakage_checks_passed:
        reasons.append("leakage_checks_failed")
    for t in thresholds:
        m = by.get(t.property_name)
        item = {"property_name": t.property_name, "passed": False}
        if not m:
            reasons.append(f"metric_missing:{t.property_name}")
            checked.append(item)
            continue
        failures = []
        if m.n < t.min_samples:
            failures.append("sample_count")
        if (t.require_spatial_cv or artifact.model_version == MODEL) and not (
            verified and m.field_diversity_passed and m.n == len(artifact.source_validation_ids)
        ):
            failures.append("spatial_cv")
        if t.max_mae is not None and (m.mae is None or m.mae > t.max_mae):
            failures.append("mae")
        if t.max_rmse is not None and (m.rmse is None or m.rmse > t.max_rmse):
            failures.append("rmse")
        if t.max_abs_bias is not None and (m.bias is None or abs(m.bias) > t.max_abs_bias):
            failures.append("bias")
        if t.min_r2 is not None and (m.r2 is None or m.r2 < t.min_r2):
            failures.append("r2")
        item["spatial_run_verified"] = verified
        item.update(
            {
                "passed": not failures,
                "failures": failures,
                "metric": {**m.model_dump(mode="json"), "spatial_cv": verified},
            }
        )
        checked.append(item)
        reasons.extend(f"{t.property_name}:{f}" for f in failures)
    return CalibrationPromotionDecision(
        calibration_id=artifact.calibration_id,
        promotable=not reasons,
        reasons=reasons,
        evaluated_metrics=checked,
    )


def certify(record: ProductionCertificationRecord) -> ProductionCertificationRecord:
    """Evaluate gates and distinct identities attested by the trusted service.

    This record does not authenticate reviewers: the calling service remains
    responsible for binding these identifiers to its approval evidence. Strip
    boundary whitespace for comparison, preserving submitted values for audit.
    """
    blockers = list(record.blockers)
    checks = {
        "rls": record.rls_passed,
        "concurrency": record.concurrency_passed,
        "e2e": record.e2e_passed,
        "lineage": record.lineage_passed,
        "performance": record.performance_passed,
        "calibration": record.calibration_passed,
    }
    blockers.extend(f"{k}_not_passed" for k, v in checks.items() if not v)
    reviewers = [
        value.strip() for value in record.certified_by if isinstance(value, str) and value.strip()
    ]
    if len(reviewers) != len(record.certified_by):
        blockers.append("invalid_certifier_identity")
    distinct_reviewers = set(reviewers)
    if len(distinct_reviewers) != len(reviewers):
        blockers.append("duplicate_certifier_identity")
    if len(distinct_reviewers) < 2:
        blockers.append("dual_certification_required")
    blockers = list(dict.fromkeys(blockers))
    record.blockers = blockers
    record.certified = not blockers
    return record


def build_learning_manifest(
    *,
    tenant_id: str,
    name: str,
    version: str,
    learning_rows: list[dict],
    feature_schema_version: str,
    target_schema_version: str,
) -> LearningDatasetManifest:
    # The router replays owner evidence before invoking this builder. Persist only
    # reason codes for excluded records. A contradictory duplicate cannot restore an ID.
    excluded = {}
    for row in learning_rows:
        if row.get("eligible_for_training") is not True or row.get("exclusion_reasons"):
            excluded[str(row["learning_id"])] = row.get("exclusion_reasons") or [
                "training_not_approved"
            ]
    eligible = [row for row in learning_rows if str(row["learning_id"]) not in excluded]
    exclusions = []
    if len(eligible) < 30:
        exclusions.append("minimum_training_rows_not_met")
    fields = {r.get("field_id") for r in eligible}
    if len(fields) < 5:
        exclusions.append("field_diversity_insufficient")
    if not all(r.get("source_profile_hash") and r.get("outcome_id") for r in eligible):
        exclusions.append("lineage_incomplete")
    ids = sorted(str(r.get("learning_id")) for r in eligible)
    executions = [r["execution_id"] for r in eligible if r.get("execution_id")]
    leakage_checks_passed = len(ids) == len(set(ids)) and len(executions) == len(set(executions))
    if not leakage_checks_passed:
        # صفّ تعلّم مكرَّر يتسرّب بين train/validation/test — لا تدريب عليه.
        exclusions.append("leakage_checks_failed")
    digest = hashlib.sha256(json.dumps(ids, sort_keys=True).encode()).hexdigest()
    n = len(eligible)
    train = int(n * 0.7)
    val = int(n * 0.15)
    test = n - train - val
    return LearningDatasetManifest(
        tenant_id=tenant_id,
        name=name,
        version=version,
        source_learning_ids=ids,
        excluded_learning_rows=excluded,
        feature_schema_version=feature_schema_version,
        target_schema_version=target_schema_version,
        train_count=train,
        validation_count=val,
        test_count=test,
        leakage_checks_passed=leakage_checks_passed,
        lineage_complete="lineage_incomplete" not in exclusions,
        dataset_hash=digest,
        eligible_for_training=not exclusions,
        exclusion_reasons=exclusions,
    )
