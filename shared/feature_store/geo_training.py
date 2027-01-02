"""Assemble an offline numeric training matrix with one forward seasonal holdout."""

from __future__ import annotations

import json
import math
import sys
from dataclasses import dataclass
from datetime import datetime
from hashlib import sha256
from typing import Any

from shared.feature_store.runtime import _parse_time, _timestamped_features
from shared.gis import WGS84
from shared.gis.spatial_buffer import distance_m, outside_buffer


@dataclass(frozen=True)
class TrainingSample:
    sample_id: str
    field_id: str
    season_id: str
    latitude: float
    longitude: float
    gps_accuracy_m: float
    prediction_at: str
    label: float
    label_observed_at: str
    label_available_at: str
    label_source_version: str
    feature_rows: tuple[dict[str, Any], ...]


def _digest(value: Any) -> str:
    encoded = json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return sha256(encoded.encode()).hexdigest()


def _identifier(value: Any) -> bool:
    return isinstance(value, str) and bool(value) and value == value.strip()


def _number(value: Any) -> bool:
    try:
        return type(value) in (int, float) and math.isfinite(value)
    except OverflowError:
        return False


def _assemble(sample: TrainingSample, tenant_id: str, as_of: datetime) -> dict[str, Any]:
    error = f"sample {sample.sample_id}"
    if not all(
        map(
            _identifier,
            (sample.sample_id, sample.field_id, sample.season_id, sample.label_source_version),
        )
    ):
        raise ValueError(f"{error}: missing sample or label identity")
    if not (
        _number(sample.latitude)
        and -90 <= sample.latitude <= 90
        and _number(sample.longitude)
        and -180 <= sample.longitude < 180
        and _number(sample.gps_accuracy_m)
        and sample.gps_accuracy_m >= 0
        and _number(sample.label)
    ):
        raise ValueError(f"{error}: invalid location, GPS accuracy or label")
    prediction = _parse_time(sample.prediction_at)
    observed = _parse_time(sample.label_observed_at)
    label_available = _parse_time(sample.label_available_at)
    if not (
        prediction
        and observed
        and label_available
        and prediction <= observed <= label_available <= as_of
    ):
        raise ValueError(f"{error}: invalid prediction or label chronology")
    features: dict[str, float] = {}
    lineage: dict[str, dict[str, str]] = {}
    for source in sample.feature_rows:
        if not isinstance(source, dict) or (
            source.get("tenant_id"),
            source.get("entity_type", "field"),
            source.get("entity_id"),
        ) != (tenant_id, "field", sample.field_id):
            raise ValueError(f"{error}: feature source outside tenant or field scope")
        if "prediction_at" in source and _parse_time(source["prediction_at"]) != prediction:
            raise ValueError(f"{error}: source prediction time mismatch")
        validated, reason = _timestamped_features(
            source | {"prediction_at": prediction}, as_of=as_of
        )
        if reason is not None or validated is None:
            raise ValueError(f"{error}: {reason}")
        for name, value in validated["features"].items():
            if name in features or not _identifier(name) or not _number(value):
                raise ValueError(f"{error}: duplicate or invalid numeric feature")
            features[name] = value
            lineage[name] = {
                "event_time": validated["event_time"].isoformat(),
                "available_at": validated["available_at"][name].isoformat(),
                "ingested_at": validated["ingested_at"].isoformat(),
                "source_version": validated["source_version"],
            }
    if not features:
        raise ValueError(f"{error}: missing feature sources")
    return {
        "sample_id": sample.sample_id,
        "field_id": sample.field_id,
        "season_id": sample.season_id,
        "location": [float(sample.latitude), float(sample.longitude)],
        "gps_accuracy_m": float(sample.gps_accuracy_m),
        "prediction_at": prediction.isoformat(),
        "label": sample.label,
        "label_observed_at": observed.isoformat(),
        "label_available_at": label_available.isoformat(),
        "label_source_version": sample.label_source_version,
        "features": features,
        "feature_provenance": lineage,
    }


def build_geo_training_dataset(
    samples: list[TrainingSample],
    *,
    tenant_id: str,
    feature_set_id: str,
    target: str,
    holdout_season: str,
    as_of: str,
    data_kind: str,
    buffer_m: float = 500,
) -> dict[str, Any]:
    """Export train/test rows and a reproducible manifest for a single tenant and target.

    The caller supplies owner-scoped WGS84 points, source observations and explicit
    timestamps. This checks chronology and separation for those inputs. The season
    is chosen before evaluation. No model fitting or promotion is performed.
    """
    cutoff = _parse_time(as_of)
    if cutoff is None or not all(
        map(_identifier, (tenant_id, feature_set_id, target, holdout_season))
    ):
        raise ValueError("explicit dataset identity, holdout season and aware as_of required")
    if data_kind not in ("real", "synthetic") or not _number(buffer_m) or buffer_m <= 0:
        raise ValueError("explicit real or synthetic dataset and positive buffer required")
    rows = sorted(
        (_assemble(sample, tenant_id, cutoff) for sample in samples), key=lambda r: r["sample_id"]
    )
    if len({r["sample_id"] for r in rows}) != len(rows):
        raise ValueError("duplicate sample identity")
    test = [r for r in rows if r["season_id"] == holdout_season]
    if not test:
        raise ValueError("holdout season has no test samples")
    columns = sorted(test[0]["features"])
    if any(sorted(row["features"]) != columns for row in rows):
        raise ValueError("inconsistent feature columns")
    first_test = min(_parse_time(r["prediction_at"]) for r in test)
    held_fields = {r["field_id"] for r in test}
    train: list[dict[str, Any]] = []
    excluded = {}
    for row in rows:
        if row["season_id"] == holdout_season:
            continue
        if row["field_id"] in held_fields:
            reason = "held_out_field"
        elif _parse_time(row["label_available_at"]) >= first_test:
            reason = "label_not_known_before_holdout"
        elif any(
            not outside_buffer(
                distance_m(row["location"], t["location"]),
                buffer_m,
                row["gps_accuracy_m"],
                t["gps_accuracy_m"],
            )
            for t in test
        ):
            reason = "spatial_buffer"
        else:
            train.append(row)
            continue
        excluded[row["sample_id"]] = reason
    if not train:
        raise ValueError("no training samples after holdout exclusions")
    split = {
        "policy": "seasonal_field_buffer.v1",
        "holdout_season": holdout_season,
        "first_test_prediction_at": first_test.isoformat(),
        "buffer_m": float(buffer_m),
        "train": [r["sample_id"] for r in train],
        "test": [r["sample_id"] for r in test],
        "excluded": excluded,
        "sample_scope_sha256": _digest(
            [
                [
                    r["sample_id"],
                    r["field_id"],
                    r["season_id"],
                    r["location"],
                    r["gps_accuracy_m"],
                    r["prediction_at"],
                    r["label_available_at"],
                ]
                for r in rows
            ]
        ),
    }
    manifest = {
        "schema_version": "geo_training.v1",
        "tenant_id": tenant_id,
        "feature_set_id": feature_set_id,
        "target": target,
        "columns": columns,
        "crs": WGS84,
        "as_of": cutoff.isoformat(),
        "data_kind": data_kind,
        "split": split,
        "split_sha256": _digest(split),
        "rows_sha256": _digest({"train": train, "test": test}),
        "production_accepted": False,
    }
    return {
        "manifest": manifest | {"dataset_sha256": _digest(manifest)},
        "train": train,
        "test": test,
    }


def build_image_training_index(
    samples: list[TrainingSample], *, image_digests: dict[str, str], current_grant, **options
) -> dict[str, Any]:
    """Build a reference-only offline index using the owner's current consent lookup.

    Rebuild before use. A previous index cannot authorize access to image bytes.
    """
    dataset = build_geo_training_dataset(samples, **options)
    manifest = dataset["manifest"]
    rows = dataset["train"] + dataset["test"]
    if (
        not callable(current_grant)
        or not isinstance(image_digests, dict)
        or set(image_digests) != {row["sample_id"] for row in rows}
    ):
        raise ValueError("image scope mismatch")
    images = {}
    used = set()
    for row in rows:
        key = row["sample_id"]
        digest = image_digests[key]
        if (
            not isinstance(digest, str)
            or len(digest) != 64
            or any(c not in "0123456789abcdef" for c in digest)
            or digest in used
        ):
            raise ValueError("invalid or duplicate image digest")
        used.add(digest)
        scope = dict(
            tenant_id=manifest["tenant_id"],
            field_id=row["field_id"],
            season_id=row["season_id"],
            sample_id=key,
            photo_sha256=digest,
            purpose="image_training",
        )
        grant = current_grant(**scope)
        if (
            not isinstance(grant, dict)
            or grant.get("action") != "grant"
            or not _identifier(grant.get("event_id"))
            or any(grant.get(k) != v for k, v in scope.items())
        ):
            raise ValueError("current image training consent required")
        images[key] = {"sha256": digest, "consent_event_id": grant["event_id"]}
    del manifest["dataset_sha256"]
    manifest.update(schema_version="geo_training.image_index.v1", images=images)
    manifest["dataset_sha256"] = _digest(manifest)
    return dataset


def main() -> None:
    """Read an offline dataset request from stdin and write canonical JSON to stdout."""
    try:
        payload = json.load(sys.stdin)
        samples = [TrainingSample(**record) for record in payload.pop("samples")]
        dataset = build_geo_training_dataset(samples, **payload)
    except (AttributeError, KeyError, TypeError, ValueError) as exc:
        raise SystemExit(f"Geo-ML training dataset refused: {exc}") from exc
    print(json.dumps(dataset, sort_keys=True, ensure_ascii=False, allow_nan=False))


if __name__ == "__main__":
    main()
