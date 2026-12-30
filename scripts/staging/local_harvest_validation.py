"""Read-only local crop/district audit of weighed harvests and pre-harvest forecasts.

A previous harvest is a walk-forward comparator only. It cannot be relabelled
as a model forecast. No zone factors, tenant IDs or source records are emitted.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import io
import json
import math
import re
import sys
from collections import defaultdict
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path
from statistics import fmean

import yaml

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT), str(ROOT / "services/sahool-platform")]
from core.crop_cards.loader import kc_calendar_days, load_crop_card  # noqa:E402


@dataclass(frozen=True)
class Harvest:
    farm: str
    zone: str
    season: int
    planted: date
    harvested: date
    actual: float
    forecast: float | None


class Hold(ValueError):
    """Safe to report. Contains no farm identifier or measured value."""


def require(condition, reason):
    if not condition:
        raise Hold(reason)


def name(value):
    require(isinstance(value, str) and value.strip() and value == value.strip(), "missing_identity")
    return value


def quantity(value):
    require(type(value) in (float, int, str), "invalid_value")
    n = float(value)
    require(math.isfinite(n) and n >= 0, "invalid_value")
    return n


def csv_rows(data, required):
    records = csv.DictReader(io.StringIO(data.decode("utf-8-sig"), newline=""), strict=True)
    h = records.fieldnames or []
    require(required <= set(h) and len(h) == len(set(h)), "invalid_csv_headers")
    for row in records:
        require(None not in row, "invalid_csv_record")
        yield row


def metrics(errors):
    if not errors:
        return None
    return {
        "pairs": len(errors),
        "bias_t_ha": round(fmean(errors), 6),
        "mae_t_ha": round(fmean(map(abs, errors)), 6),
        "rmse_t_ha": round(math.hypot(*errors) / math.sqrt(len(errors)), 6),
    }


def score(rows):
    by_zone = defaultdict(list)
    for r in rows:
        by_zone[(r.farm, r.zone)].append(r)
    baseline, paired_reference, paired_model, forecasts = [], [], [], []
    for harvests in by_zone.values():
        previous = None
        for record in sorted(harvests, key=lambda r: r.harvested):
            # The outcome for this season never participates in its own prediction.
            if previous:
                require(
                    previous.harvested < record.planted and previous.season < record.season,
                    "overlapping_seasons",
                )
                baseline.append(previous.actual - record.actual)
            if record.forecast is not None:
                forecasts.append(record.forecast - record.actual)
                if previous:
                    paired_model.append(forecasts[-1])
                    paired_reference.append(baseline[-1])
            previous = record
    ref = metrics(paired_reference)
    model = metrics(paired_model)
    return {
        "previous_harvest_baseline": metrics(baseline),
        "issued_forecasts": metrics(forecasts),
        "identical_holdout": {"baseline": ref, "forecast": model},
    }


def cycle_coverage(card, rows):
    """Coverage of the Kc calendar only. Never stretch a curve or infer field Kc."""
    days = (card.get("phenology") or {}).get("total_cycle_days")
    if not rows or type(days) is not int or kc_calendar_days(card) != days:
        return None
    durations = [(r.harvested - r.planted).days for r in rows]
    return {
        "kc_calendar_days": days,
        "records": len(rows),
        "min_planting_to_harvest_days": min(durations),
        "max_planting_to_harvest_days": max(durations),
        "beyond_calendar": sum(d > days for d in durations),
        "max_days_beyond_calendar": max(0, max(durations) - days),
        "extended_coefficients": False,
    }


def evaluate(root, district, crop, model, as_of):
    require(re.fullmatch(r"[a-zA-Z0-9_-]+", district), "invalid_district")
    card = load_crop_card(crop)
    require(card and card["crop_id"] == crop, "unresolved_crop")
    if model is not None:
        name(model)
    evidence = []

    def pin(path):
        data = path.read_bytes()
        evidence.append(hashlib.sha256(data).hexdigest())
        return data

    climate = root / "districts" / district / "climate.yaml"
    cfg = yaml.safe_load(pin(climate))
    require(cfg["district_id"] == district, "district_mismatch")
    required = cfg["calibration"]["farms_required"]
    require(type(required) is int and required > 0, "invalid_farm_threshold")
    farms = set()
    rows = []
    seen = set()
    excluded = 0
    ignored_forecasts = 0
    for path in sorted(root.glob("tenants_*/farm_map.yaml")):
        metadata = yaml.safe_load(pin(path))
        if metadata["district_id"] != district:
            continue
        # With no independent farm ID, a tenant directory contributes at most one farm.
        farm = name(metadata.get("farm_id", metadata["tenant_id"]))
        require(farm not in farms, "duplicate_farm_identity")
        farms.add(farm)
        zones = metadata["zones"]
        history = path.with_name("yield_history.csv")
        if not history.exists():
            continue
        predictions = {}
        source = path.with_name("yield_forecasts.csv")
        if source.exists() and model:
            for r in csv_rows(
                pin(source),
                {"zone_id", "season_year", "crop", "model_version", "issued_on", "forecast_t_ha"},
            ):
                if r["crop"] != crop or r["model_version"] != model:
                    continue
                key = (name(r["zone_id"]), int(r["season_year"]))
                require(key not in predictions, "duplicate_forecast")
                predictions[key] = (
                    date.fromisoformat(r["issued_on"]),
                    quantity(r["forecast_t_ha"]),
                )
        for r in csv_rows(
            pin(history),
            {
                "zone_id",
                "season_year",
                "crop",
                "area_ha",
                "planting_date",
                "harvest_date",
                "yield_t_ha",
                "verified",
                "source",
            },
        ):
            if r["crop"] != crop:
                continue
            if r["verified"] != "true" or r["source"] != "weighed_harvest":
                excluded += 1
                continue
            zone, year = name(r["zone_id"]), int(r["season_year"])
            require(
                zone in zones and 0 < quantity(r["area_ha"]) <= quantity(zones[zone]["area_ha"]),
                "invalid_harvest_area_or_zone",
            )
            planted, harvested = map(date.fromisoformat, (r["planting_date"], r["harvest_date"]))
            require(year == planted.year and planted < harvested <= as_of, "invalid_harvest_dates")
            key = (farm, zone, year)
            require(key not in seen, "duplicate_harvest")
            seen.add(key)
            pair = predictions.pop((zone, year), None)
            if pair:
                require(planted <= pair[0] < harvested, "forecast_not_pre_harvest")
            rows.append(
                Harvest(
                    farm,
                    zone,
                    year,
                    planted,
                    harvested,
                    quantity(r["yield_t_ha"]),
                    pair[1] if pair else None,
                )
            )
        ignored_forecasts += len(predictions)
    independent = {r.farm for r in rows}
    paired = {r.farm for r in rows if r.forecast is not None}
    metrics_report = score(rows)
    coverage = cycle_coverage(card, rows)
    reasons = []
    if not rows:
        reasons.append("no_verified_harvest")
    if len(independent) < required:
        reasons.append("district_farm_threshold_not_met")
    if not paired:
        reasons.append("pre_harvest_forecasts_missing")
    elif len(paired) < required:
        reasons.append("paired_farm_threshold_not_met")
    if any(r.forecast is None for r in rows):
        reasons.append("incomplete_forecast_coverage")
    if not metrics_report["identical_holdout"]["forecast"]:
        reasons.append("no_matched_temporal_holdout")
    return {
        "status": "HOLD" if reasons else "MEASURED",
        "blockers": reasons,
        "model_version": model,
        "district": district,
        "crop": crop,
        "as_of": as_of.isoformat(),
        "independent_farms": len(independent),
        "farms_required": required,
        "farms_with_predictions": len(paired),
        "card_sha256": hashlib.sha256(
            json.dumps(card, sort_keys=True, default=str).encode()
        ).hexdigest(),
        "calendar_coverage": coverage,
        "verified_harvests": len(rows),
        "excluded_harvests": excluded,
        "unmatched_forecasts": ignored_forecasts,
        "harvest_seasons": len({r.season for r in rows}),
        "input_set_sha256": hashlib.sha256("".join(sorted(evidence)).encode()).hexdigest(),
        "zone_factor": None,
        "authority": "none",
        "review_required": True,
        **metrics_report,
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument("--district", action="append", required=True)
    parser.add_argument("--crop", action="append", required=True)
    parser.add_argument("--model-version")
    args = parser.parse_args(argv)
    reports = []
    today = datetime.now(UTC).date()
    for district in dict.fromkeys(args.district):
        for crop in dict.fromkeys(args.crop):
            try:
                report = evaluate(args.root, district, crop, args.model_version, today)
            except (
                OSError,
                ValueError,
                TypeError,
                KeyError,
                AttributeError,
                OverflowError,
                RecursionError,
                yaml.YAMLError,
                csv.Error,
            ) as exc:
                report = {
                    "status": "HOLD",
                    "blockers": [str(exc) if isinstance(exc, Hold) else "invalid_or_missing_input"],
                    "district": district,
                    "crop": crop,
                    "authority": "none",
                }
            reports.append(report)
    print(
        json.dumps(
            {"groups": reports, "authority": "none", "review_required": True},
            sort_keys=True,
            allow_nan=False,
        )
    )
    return 0 if all(r["status"] == "MEASURED" for r in reports) else 3


if __name__ == "__main__":
    raise SystemExit(main())
