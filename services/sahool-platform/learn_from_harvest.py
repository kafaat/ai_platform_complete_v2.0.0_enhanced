"""Offline experiment using verified SQLite yields and a constant baseline.

Usage: python learn_from_harvest.py [district_id] [crop] [--db PATH]
       [--districts-dir DIR] [--output-dir DIR]
The CLI prints a JSON report. With --output-dir it also writes separate YAML
review artifacts. District climate configuration is an input.
"""

from __future__ import annotations

import argparse
import json
from collections import defaultdict
from pathlib import Path

import yaml
from core.learning.calibration_loop import write_offline_calibration_artifact
from core.learning.model_selector import select_model
from storage.lite_store import DEFAULT_DB, yield_sample_units, yields_for_district

PLATFORM = Path(__file__).parent
PREDICTION_BASIS = "constant_placeholder_5_t_ha"


def base_model_predict(record: dict) -> float:
    """Return the constant 5 t/ha baseline for this offline experiment."""
    return 5.0


def learn(
    district_id: str,
    crop: str | None = None,
    *,
    db_path: Path | None = None,
    districts_dir: Path | None = None,
    output_dir: Path | None = None,
) -> dict:
    if not district_id or Path(district_id).name != district_id or district_id in {".", ".."}:
        raise ValueError("invalid district id")
    # تحقّق من وجود المديرية أوّلاً — قبل أي استعلام DB (إصلاح: تجنّب الانهيار
    # على مديرية غير موجودة، وإرجاع خطأ نظيف بدل خطأ مخطّط قاعدة البيانات).
    climate_path = (districts_dir or PLATFORM / "districts") / district_id / "climate.yaml"
    if not climate_path.exists():
        return {"error": f"region {district_id} not found"}

    crop = crop or None
    if crop is not None and (Path(crop).name != crop or crop in {".", ".."}):
        raise ValueError("invalid crop")
    crop_scope = Path("all-crops") if crop is None else Path("crops") / crop
    district_scope = Path("districts") / district_id / crop_scope
    rows = yields_for_district(district_id, crop, db_path=db_path or DEFAULT_DB, read_only=True)
    units = yield_sample_units(rows)

    # load districts threshold (team-adjustable)
    climate = yaml.safe_load(climate_path.read_text(encoding="utf-8"))
    farms_required = climate.get("calibration", {}).get("farms_required", 5)

    # model ladder policy check (tiny counts -> rules only); not a quality claim
    model = select_model(units["records"], units["farms"], units["seasons"])

    evidence = {
        "crop": crop,
        "prediction_basis": PREDICTION_BASIS,
        "basis": units,
        "review_required": True,
    }
    if units["farms"] < farms_required:
        # below threshold -> per-tenant indicative factor, NOT districts
        result = {
            "district_id": district_id,
            "status": "pending_districts",
            "farms": units["farms"],
            "farms_required": farms_required,
            "model_allowed": model.allowed_model.value,
            "scope": "tenant_only (indicative)",
            "zone_factor": None,
            **evidence,
            "note_ar": (
                f"قيد المعايرة المديريةية — {units['farms']}/{farms_required} مزارع. "
                f"معامل استرشادي للمزرعة فقط. النموذج: {model.allowed_model.value}"
            ),
        }
        by_tenant = defaultdict(list)
        for row in rows:
            tenant_id = row["tenant_id"]
            if not tenant_id or Path(tenant_id).name != tenant_id or tenant_id in {".", ".."}:
                raise ValueError("invalid tenant id in verified harvest")
            by_tenant[tenant_id].append(row)
        for tenant_id, tenant_rows in by_tenant.items():
            ratios = []
            for row in tenant_rows:
                predicted = base_model_predict(row)
                if predicted > 0:
                    ratios.append(row["yield_t_ha"] / predicted)
            if ratios:
                factor = round(sum(ratios) / len(ratios), 3)
                if output_dir is not None:
                    _write_tenant_indicative(
                        output_dir,
                        Path("tenants") / tenant_id / district_scope,
                        tenant_id,
                        district_id,
                        crop,
                        factor,
                        yield_sample_units(tenant_rows),
                    )
                if len(by_tenant) == 1:
                    result["indicative_zone_factor"] = factor
                    result["confidence"] = "low (single/few farms)"
        return result

    actual = [r["yield_t_ha"] for r in rows]
    pred = [base_model_predict(r) for r in rows]
    ratios = [a / p for a, p in zip(actual, pred, strict=True) if p > 0]
    zf = round(sum(ratios) / len(ratios), 3)

    result = {
        "district_id": district_id,
        "status": "offline_candidate",
        "zone_factor": zf,
        "farms": units["farms"],
        "seasons": units["seasons"],
        "model_allowed": model.allowed_model.value,
        "method": "zone_factor = mean(actual/predicted)",
        "note_ar": f"نتيجة تجربة محليّة للمراجعة: zone_factor={zf} من {units['farms']} مزارع",
        **evidence,
    }
    if output_dir is not None:
        write_offline_calibration_artifact(
            output_dir, district_scope / "calibration_candidate.yaml", result
        )
    return result


def _write_tenant_indicative(output_dir, scope, tenant_id, district_id, crop, zf, units) -> None:
    """Write one tenant's indicative result in the offline output directory."""
    data = {
        "tenant_id": tenant_id,
        "crop": crop,
        "district_id": district_id,
        "indicative_zone_factor": zf,
        "prediction_basis": PREDICTION_BASIS,
        "scope": "tenant_only",
        "confidence": "low",
        "basis": units,
        "note": "استرشادي — لا يُعمّم على المديرية حتى يكتمل حد المزارع",
    }
    write_offline_calibration_artifact(output_dir, scope / "zone_factors.yaml", data)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description="Report an offline harvest calibration experiment."
    )
    parser.add_argument("district_id", nargs="?", default="al_jawf")
    parser.add_argument("crop", nargs="?")
    parser.add_argument("--db", type=Path, default=DEFAULT_DB)
    parser.add_argument("--districts-dir", type=Path)
    parser.add_argument("--output-dir", type=Path)
    args = parser.parse_args()
    if not args.db.is_file():
        parser.error("--db must point to an existing SQLite harvest database")
    print(
        json.dumps(
            learn(
                args.district_id,
                args.crop,
                db_path=args.db,
                districts_dir=args.districts_dir,
                output_dir=args.output_dir,
            ),
            ensure_ascii=False,
            indent=2,
        )
    )
