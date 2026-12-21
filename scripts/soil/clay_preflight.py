"""Private offline screen only. Does not grant approval or persist any field data."""

import argparse
import csv
import datetime as dt
import json
import sys
from pathlib import Path

if __name__ == "__main__":
    root = Path(__file__).resolve().parents[2]
    sys.path[:0] = [str(root), str(root / "services" / "soil-service")]

from p5_certification import DEFAULT_THRESHOLDS, build_calibration, evaluate_promotion
from spatial_validation import MODEL

from shared.contracts.soil.p5 import FieldValidationRecord

COLUMNS = """tenant_id governorate crop season_id campaign_id field_id validation_id
evidence_id observed_at latitude longitude gps_accuracy_m depth_cm method clay_pct
reviewer_id accepted""".split()


def check(rows):
    records = []
    for i, row in enumerate(rows, 2):
        try:
            if set(row) != set(COLUMNS) or any(
                not isinstance(v, str) or not v or v.strip() != v for v in row.values()
            ):
                raise ValueError
            stamp = dt.datetime.fromisoformat(row["observed_at"])
            if stamp.tzinfo is None or row["accepted"] != "true" or int(row["depth_cm"]) <= 0:
                raise ValueError
            records.append(
                FieldValidationRecord(
                    **{k: row[k] for k in COLUMNS[:7]},
                    accepted=True,
                    reviewer_id=row["reviewer_id"],
                    gps_accuracy_m=row["gps_accuracy_m"],
                    sample_point=dict(latitude=row["latitude"], longitude=row["longitude"]),
                    measurements=[
                        dict(
                            property_name="clay_pct",
                            unit="%",
                            observed_at=stamp,
                            depth_cm=row["depth_cm"],
                            measured_value=row["clay_pct"],
                            method=row["method"],
                            evidence_id=row["evidence_id"],
                        )
                    ],
                )
            )
        except (ValueError, TypeError, KeyError):
            return {
                "ready_for_owner_replay": False,
                "reason": "incomplete_or_invalid",
                "line": i,
            }
    if not records:
        return {"ready_for_owner_replay": False, "reason": "empty"}
    n = len(records)
    minimum = DEFAULT_THRESHOLDS["texture_probability", "clay_pct"].min_samples
    result = {"n": n, "minimum": minimum, "ready_for_owner_replay": False}
    try:
        locations = {(r.sample_point.latitude, r.sample_point.longitude) for r in records}
        if len(locations) != n:
            return {**result, "reason": "duplicate_location_review"}
        artifact = build_calibration(
            records=records,
            model_version=MODEL,
            minimum_samples=minimum,
            tenant_id=records[0].tenant_id,
            governorate=records[0].governorate,
            crop=records[0].crop,
            product_type="texture_probability",
            dataset_version="offline-screen",
        )
        decision = evaluate_promotion(artifact, source_records=records)
        evidence = artifact.spatial_evidence
    except ValueError as exc:
        return {**result, "reason": str(exc)}
    return {
        **result,
        "metric_gate_passed": decision.promotable,
        "failed_gates": decision.reasons,
        "metrics": decision.evaluated_metrics,
        "production_accepted": False,
        "folds": len(evidence["folds"]),
        "ready_for_owner_replay": n >= minimum,
        "reason": "owner_verification_required" if n >= minimum else "sample_count",
    }


def run(path):
    with path.open(encoding="utf-8-sig", newline="") as stream:
        reader = csv.DictReader(stream)
        if reader.fieldnames != COLUMNS:
            return {"ready_for_owner_replay": False, "reason": "invalid_header"}
        return check(reader)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("csv_file", type=Path)
    result = run(parser.parse_args().csv_file)
    print(json.dumps(result, indent=2))
    sys.exit(0 if result["ready_for_owner_replay"] else 1)
