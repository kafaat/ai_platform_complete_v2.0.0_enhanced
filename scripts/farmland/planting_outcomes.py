#!/usr/bin/env python3
"""Offline review of a trusted, owner-approved JSON export. No database or model writes.

python scripts/farmland/planting_outcomes.py INPUT.json --tenant ID --crop CROP \
    --zone ZONE --cutoff YYYY-MM-DD [--blind]

Each array element is one verified field-season. Supply the four scope fields
tenant_id, country_code (YE), crop, zone_id plus field_id, season_id, variety_id,
source (verified_harvest), harvest_digest, approved (true), approval_ref,
issued_on, predicted_harvest_date, harvest_date (ISO dates), predicted_yield_t_ha
and actual_yield_t_ha. The exporter must authenticate approvals and link frozen
forecasts to measured outcomes. This script checks those declarations locally.
For a masked three-variety comparison a custodian assigns blind_code A/B/C
before opening the outcomes. Only aggregate errors and codes are printed.

Training harvests precede the cutoff. Check forecasts must be issued on or
after it for fields never seen in training. Each eligible field-season counts
once. These descriptive comparisons do not establish local validity.
"""

from __future__ import annotations

import argparse
import json
from collections import defaultdict
from datetime import date
from pathlib import Path
from statistics import fmean, median


def _unique_keys(pairs):
    record = dict(pairs)
    if len(record) != len(pairs):
        raise ValueError("duplicate key in export")
    return record


def _identifier(value):
    if not isinstance(value, str) or not value or value.strip() != value or not value.isprintable():
        raise ValueError("invalid or missing identifier")
    return value


def _date(value):
    parsed = date.fromisoformat(_identifier(value))
    if parsed.isoformat() != value:
        raise ValueError("expected YYYY-MM-DD")
    return parsed


def _yield(value):
    # Same numeric ceiling as harvest_models.harvest_payload. Include crop failures.
    if type(value) not in (int, float) or not 0 <= value <= 99999.999:
        raise ValueError("invalid yield")
    return value


def _error(record):
    issued = _date(record.get("issued_on"))
    actual = _date(record.get("harvest_date"))
    predicted = _date(record.get("predicted_harvest_date"))
    if issued >= min(actual, predicted):
        raise ValueError("prediction must precede harvest")
    residual = _yield(record.get("actual_yield_t_ha")) - _yield(record.get("predicted_yield_t_ha"))
    return issued, actual, (residual, (actual - predicted).days)


def _metrics(errors, yield_offset=0, days_offset=0):
    return dict(
        yield_mae_t_ha=fmean(abs(y - yield_offset) for y, _ in errors),
        harvest_mae_days=fmean(abs(d - days_offset) for _, d in errors),
    )


def evaluate(
    records, *, tenant: str, crop: str, zone: str, cutoff: str, blind: bool = False
) -> dict:
    """Compare frozen forecasts with train-only additive median residual corrections."""
    scope = dict(
        tenant_id=_identifier(tenant),
        country_code="YE",
        crop=_identifier(crop),
        zone_id=_identifier(zone),
    )
    if not isinstance(records, list):
        raise ValueError("expected JSON array")
    split = _date(cutoff)
    seen, digests, train_fields = set(), set(), set()
    train, check = defaultdict(list), defaultdict(list)
    labels = {}
    pending = []
    excluded = dict(crossing_cutoff=0, seen_field=0)
    for r in records:
        if not isinstance(r, dict) or any(r.get(k) != v for k, v in scope.items()):
            raise ValueError("scope mismatch")
        if r.get("approved") is not True or r.get("source") != "verified_harvest":
            raise ValueError("unapproved harvest")
        _identifier(r.get("approval_ref"))
        field = _identifier(r.get("field_id"))
        key = field, _identifier(r.get("season_id"))
        digest = _identifier(r.get("harvest_digest"))
        if key in seen or digest in digests:
            raise ValueError("duplicate field-season or harvest")
        seen.add(key)
        digests.add(digest)
        variety = _identifier(r.get("variety_id"))
        label = _identifier(r.get("blind_code")) if blind else variety
        if blind and (
            label not in ("A", "B", "C")
            or (label in labels and labels[label] != variety)
            or (label not in labels and variety in labels.values())
        ):
            raise ValueError("invalid blind assignment")
        labels[label] = variety
        issued, harvest, error = _error(r)
        if harvest < split:
            train[label].append(error)
            train_fields.add(field)
        elif issued >= split:
            pending.append((field, label, error))
        else:
            excluded["crossing_cutoff"] += 1

    for field, label, error in pending:
        if field in train_fields:
            excluded["seen_field"] += 1
        else:
            check[label].append(error)

    result = dict(
        scope=scope,
        cutoff=cutoff,
        approved=False,
        applied=False,
        excluded=excluded,
        status="INSUFFICIENT_DATA",
        comparison=[],
    )
    eligible = train.keys() & check.keys()
    result["unpaired_varieties"] = sorted(labels.keys() - eligible)
    if blind and len(eligible) != 3:
        return result
    for label in sorted(eligible):
        y, d = (median(values) for values in zip(*train[label], strict=True))
        result["comparison"].append(
            {
                "blind_code" if blind else "variety_id": label,
                "train_n": len(train[label]),
                "check_n": len(check[label]),
                "offset": dict(yield_t_ha=y, harvest_days=d),
                "baseline": _metrics(check[label]),
                "candidate": _metrics(check[label], y, d),
            }
        )
    if result["comparison"]:
        result["status"] = "REVIEW_ONLY"
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("input", type=Path)
    for name in ("tenant", "crop", "zone", "cutoff"):
        parser.add_argument("--" + name, required=True)
    parser.add_argument("--blind", action="store_true")
    args = vars(parser.parse_args(argv))
    try:
        records = json.loads(
            args.pop("input").read_text(encoding="utf-8"), object_pairs_hook=_unique_keys
        )
        report = evaluate(records, **args)
    except (ValueError, OSError) as exc:
        parser.error(str(exc))
    print(json.dumps(report, ensure_ascii=False, allow_nan=False, sort_keys=True))
    return 0 if report["comparison"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
