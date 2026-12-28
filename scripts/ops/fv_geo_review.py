"""Run with PYTHONPATH=services/sahool-platform. Offline review, no production writes.

Inputs: --scope is an authorised JSON object with tenant_id, original_field and
registry (list of scripts.ops.fv_geo.Boundary, one corresponding season per field).
--request is a PA-003 YieldMapIngestRequest. For reports, --region is a bare
GeoJSON geometry, or --pivot is a JSON api.pivot_geometry.PivotSpec object.
The track command instead takes an fv_equipment.Request and a trusted JSON
object with scope (fv_equipment.Scope) and registry (fv_geo_track.ProjectedField
list). Withdraw appends a local undo receipt for an exact prior review.
"""

import argparse
import json
import os
import sqlite3
from contextlib import closing
from pathlib import Path

if __package__:
    from .fv_geo import HarvestReview
else:
    from fv_geo import HarvestReview


def read(path):
    return Path(path).read_text(encoding="utf-8")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scope", required=True)
    parser.add_argument("--request", required=True)
    commands = parser.add_subparsers(dest="action", required=True)
    commands.add_parser("preview")
    commands.add_parser("track")
    for action in ("review", "withdraw"):
        review = commands.add_parser(action)
        review.add_argument(
            "--sha256", required=True, help="preview_sha256 confirmed by the operator"
        )
        review.add_argument("--reason", required=True)
        review.add_argument("--ledger", required=True, help="private local SQLite file")
    report = commands.add_parser("report")
    report.add_argument("--field", required=True)
    report.add_argument(
        "--scout-below", type=float, help="preview a Yemen scouting pin below kg/ha"
    )
    group = report.add_mutually_exclusive_group(required=True)
    group.add_argument("--region")
    group.add_argument("--pivot")
    args = parser.parse_args()
    try:
        inputs = dict(**json.loads(read(args.scope)), request=json.loads(read(args.request)))
        if args.action == "track":
            if __package__:
                from .fv_geo_track import preview_track
            else:
                from fv_geo_track import preview_track
            print(json.dumps(preview_track(**inputs), ensure_ascii=False, allow_nan=False))
            return
        job = HarvestReview(**inputs)
        if args.action == "preview":
            result = job.preview()
        elif args.action in ("review", "withdraw"):
            os.umask(0o077)
            with closing(sqlite3.connect(args.ledger)) as db:
                operation = job.review if args.action == "review" else job.withdraw
                result = operation(
                    db, expected=args.sha256, operator=f"uid:{os.getuid()}", reason=args.reason
                )
        else:
            result = job.report(
                args.field,
                scout_below=args.scout_below,
                region=json.loads(read(args.region)) if args.region else None,
                pivot=json.loads(read(args.pivot)) if args.pivot else None,
            )
    except (ValueError, KeyError, TypeError, OSError, sqlite3.Error) as exc:
        parser.error(str(exc))
    print(json.dumps(result, ensure_ascii=False, allow_nan=False))


if __name__ == "__main__":
    main()
