from __future__ import annotations

import json
import math
from collections.abc import Sequence
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from hashlib import sha256
from typing import Any


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _stable_id(value: Any, prefix: str) -> str:
    raw = json.dumps(value, sort_keys=True, default=str, ensure_ascii=False).encode("utf-8")
    return f"{prefix}_{sha256(raw).hexdigest()[:14]}"


@dataclass(frozen=True)
class ModelVersion:
    model_id: str
    model_name: str
    version: str
    task: str
    framework: str
    artifact_uri: str
    artifact_hash: str
    dataset_version_id: str | None
    feature_set_id: str | None
    metrics: dict[str, float]
    status: str
    created_at: str = field(default_factory=_now)


def _artifact_hash(artifacts: dict[str, Any]) -> str:
    return sha256(
        json.dumps(artifacts, sort_keys=True, default=str, ensure_ascii=False).encode("utf-8")
    ).hexdigest()


def _finite_metric(value: Any) -> float | None:
    """A missing, Boolean or non-finite metric is never promotion evidence."""
    if isinstance(value, bool):
        return None
    try:
        metric = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return metric if math.isfinite(metric) else None


def register_model_version(
    *,
    model_name: str,
    version: str,
    task: str,
    framework: str = "python",
    artifacts: dict[str, Any] | None = None,
    metrics: dict[str, float] | None = None,
    dataset_version_id: str | None = None,
    feature_set_id: str | None = None,
    status: str = "registered",
) -> dict[str, Any]:
    """Create a reproducible model-version manifest.

    Persistence adapters should store this in model_versions/model_artifacts.
    """
    artifacts = artifacts or {}
    ahash = _artifact_hash(artifacts)
    artifact_uri = str(
        artifacts.get("uri")
        or artifacts.get("artifact_uri")
        or f"minio://sahool-models/{model_name}/{version}/{ahash[:12]}"
    )
    validated_metrics = {}
    for key, value in (metrics or {}).items():
        metric = _finite_metric(value)
        if not isinstance(key, str) or not key or metric is None:
            raise ValueError("model_metrics_must_be_finite_numeric_values")
        validated_metrics[key] = metric
    version_payload = ModelVersion(
        model_id=_stable_id(
            {"name": model_name, "version": version, "task": task, "artifact_hash": ahash}, "model"
        ),
        model_name=model_name,
        version=version,
        task=task,
        framework=framework,
        artifact_uri=artifact_uri,
        artifact_hash=ahash,
        dataset_version_id=dataset_version_id,
        feature_set_id=feature_set_id,
        metrics=validated_metrics,
        status=status,
    )
    return asdict(version_payload)


def apply_model_promotion(
    *,
    alias: str,
    champion: dict[str, Any] | None,
    challenger: dict[str, Any],
    policy: dict[str, Any] | None = None,
    blocked_by: Sequence[str] = (),
) -> dict[str, Any]:
    """Deterministic *candidate-only* promotion calculation, not activation.

    ``blocked_by`` carries a block decided outside the metric policy (for example a
    dataset that failed its temporal-integrity check). Its reasons replace the policy
    reasons and the decision is "blocked", so the promotion id is derived from the
    final decision, never from a promote that a caller later overrides.

    This helper is not the authoritative Decision Service approval. A numeric
    score or a hash of artifact *metadata* is not proof of model licensing,
    agricultural generalisation, verified model bytes or human authorization.
    """
    policy = policy or {
        "primary_metric": "score",
        "min_improvement": 0.02,
        "require_artifact_hash": True,
    }
    reasons: list[str] = []
    primary = policy.get("primary_metric", "score")
    if not isinstance(primary, str) or not primary.strip():
        reasons.append("primary_metric_invalid")
        primary = "score"
    minimum = _finite_metric(policy.get("min_improvement", 0.0))
    if minimum is None or minimum < 0:
        reasons.append("min_improvement_invalid")
        minimum = None
    lower_is_better = policy.get("lower_is_better", False)
    if not isinstance(lower_is_better, bool):
        reasons.append("metric_direction_invalid")
        lower_is_better = False
    if policy.get("require_artifact_hash", True) and not challenger.get("artifact_hash"):
        reasons.append("missing_artifact_hash")
    challenger_metrics = challenger.get("metrics") or {}
    champion_metrics = (champion or {}).get("metrics") or {}
    challenger_score = _finite_metric(challenger_metrics.get(primary))
    champion_score = _finite_metric(champion_metrics.get(primary)) if champion else None
    if challenger_score is None:
        reasons.append("challenger_primary_metric_missing_or_nonfinite")
    if champion and champion_score is None:
        reasons.append("champion_primary_metric_missing_or_nonfinite")
    delta = None
    if challenger_score is not None and (not champion or champion_score is not None):
        if champion_score is not None:
            delta = challenger_score - champion_score
            if not math.isfinite(delta):
                reasons.append("metric_delta_nonfinite")
                delta = None
            elif minimum is not None:
                improvement = -delta if lower_is_better else delta
                if improvement < minimum:
                    reasons.append("insufficient_metric_improvement")
    if (
        champion
        and champion.get("task")
        and challenger.get("task")
        and champion["task"] != challenger["task"]
    ):
        reasons.append("model_task_mismatch")
    if challenger.get("status") in {"failed", "blocked", "rejected"}:
        reasons.append("challenger_status_not_promotable")
    if blocked_by:
        reasons = [str(reason) for reason in blocked_by]
    allowed = not reasons
    target = challenger if allowed else champion
    decision = "promote" if allowed else "blocked"
    identity = {
        "alias": alias,
        "champion": (champion or {}).get("model_id"),
        "challenger": challenger.get("model_id"),
        "policy": policy,
    }
    return {
        # The decision is part of the identity: a pair first recorded as "blocked" and later
        # promoted is two history events, not a resend (PHASE10-PROMOTION-IDENTITY-IGNORES-
        # DECISION-01). An exact resend still derives the same id.
        "promotion_id": _stable_id({**identity, "decision": decision}, "prom"),
        # The id this same promotion had before the decision joined the identity. The store
        # uses it to recognise a promote already recorded under that id, so the resend does
        # not move the alias a second time.
        "legacy_promotion_id": _stable_id(identity, "prom"),
        "alias": alias,
        "decision": decision,
        "target_model_id": (target or {}).get("model_id"),
        "previous_model_id": (champion or {}).get("model_id"),
        "challenger_model_id": challenger.get("model_id"),
        "metric_delta": {primary: round(delta, 6) if delta is not None else None},
        "reasons": reasons or ["policy_passed"],
        "rollback_target_model_id": (champion or {}).get("model_id"),
        "created_at": _now(),
    }


def rollback_serving_alias(
    *, alias: str, current_model_id: str, target_model_id: str, reason: str
) -> dict[str, Any]:
    return {
        "rollback_id": _stable_id(
            {
                "alias": alias,
                "current": current_model_id,
                "target": target_model_id,
                "reason": reason,
            },
            "rb",
        ),
        "alias": alias,
        "from_model_id": current_model_id,
        "to_model_id": target_model_id,
        "reason": reason,
        "status": "planned",
        "created_at": _now(),
    }


def resolve_serving_alias(
    *, alias: str, aliases: dict[str, str], default_model_id: str | None = None
) -> dict[str, Any]:
    model_id = aliases.get(alias) or default_model_id
    return {
        "alias": alias,
        "model_id": model_id,
        "resolved": model_id is not None,
        "created_at": _now(),
    }


def build_model_card(
    *,
    model: dict[str, Any],
    feature_lineage: dict[str, Any] | None = None,
    risk_summary: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "model_card_id": _stable_id(
            {"model": model.get("model_id"), "lineage": (feature_lineage or {}).get("lineage_id")},
            "card",
        ),
        "model_id": model.get("model_id"),
        "model_name": model.get("model_name") or model.get("name"),
        "version": model.get("version"),
        "task": model.get("task"),
        "dataset_version_id": model.get("dataset_version_id"),
        "feature_set_id": model.get("feature_set_id"),
        "metrics": model.get("metrics", {}),
        "artifact_hash": model.get("artifact_hash"),
        "lineage_id": (feature_lineage or {}).get("lineage_id"),
        "risk_summary": risk_summary
        or {"fail_closed": True, "requires_human_approval_for_execution": True},
        "created_at": _now(),
    }


@dataclass(frozen=True)
class DatasetVersion:
    dataset_version_id: str
    dataset_name: str
    version: str
    source_uri: str
    source_revision: str
    content_digest: str
    license: str
    citation: str | None
    capture_country: str | None
    capture_region: str | None
    crop_scope: tuple[str, ...]
    sensor_modality: str | None
    annotation_format: str | None
    real_or_synthetic: str
    parent_dataset: str | None
    created_at: str = field(default_factory=_now)


def register_dataset_version(
    *,
    dataset_name: str,
    version: str,
    source_uri: str,
    source_revision: str,
    content_digest: str,
    license: str,
    citation: str | None = None,
    capture_country: str | None = None,
    capture_region: str | None = None,
    crop_scope: list[str] | tuple[str, ...] = (),
    sensor_modality: str | None = None,
    annotation_format: str | None = None,
    real_or_synthetic: str = "real",
    parent_dataset: str | None = None,
) -> dict[str, Any]:
    """Register dataset pedigree without creating a second model registry.

    The manifest borrows the useful pedigree concepts from agricultural ML
    catalogues while keeping SAHOOL's existing model promotion/rollback owner.
    ``content_digest`` is required; a URL/version label alone is not reproducible.
    """
    required = {
        "dataset_name": dataset_name,
        "version": version,
        "source_uri": source_uri,
        "source_revision": source_revision,
        "content_digest": content_digest,
        "license": license,
    }
    missing = [k for k, v in required.items() if not str(v or "").strip()]
    if missing:
        raise ValueError(f"dataset pedigree missing required fields: {missing}")
    mode = str(real_or_synthetic).strip().lower()
    if mode not in {"real", "synthetic", "mixed"}:
        raise ValueError("real_or_synthetic must be real, synthetic, or mixed")
    digest = str(content_digest).strip().lower()
    if len(digest) < 32 or any(ch not in "0123456789abcdef" for ch in digest):
        raise ValueError("content_digest must be a hexadecimal content hash")
    payload = DatasetVersion(
        dataset_version_id=_stable_id(
            {
                "name": dataset_name,
                "version": version,
                "source_revision": source_revision,
                "content_digest": digest,
            },
            "dataset",
        ),
        dataset_name=dataset_name,
        version=version,
        source_uri=source_uri,
        source_revision=source_revision,
        content_digest=digest,
        license=license,
        citation=citation,
        capture_country=capture_country,
        capture_region=capture_region,
        crop_scope=tuple(dict.fromkeys(str(v) for v in crop_scope if str(v))),
        sensor_modality=sensor_modality,
        annotation_format=annotation_format,
        real_or_synthetic=mode,
        parent_dataset=parent_dataset,
    )
    return asdict(payload)


def agricultural_evaluation_profile(
    *,
    dataset_version_ids: list[str],
    required_slices: list[str] | None = None,
) -> dict[str, Any]:
    """Describe the minimum cross-domain evaluation slices before promotion."""
    slices = required_slices or ["lab", "field", "regional", "low_label", "ood"]
    unique = list(dict.fromkeys(str(v) for v in dataset_version_ids if str(v)))
    if not unique:
        raise ValueError("at least one dataset_version_id is required")
    return {
        "profile_id": _stable_id({"datasets": unique, "slices": slices}, "evalprof"),
        "dataset_version_ids": unique,
        "required_slices": list(dict.fromkeys(slices)),
        "production_promotion_requires_all_slices": True,
        "created_at": _now(),
    }
