"""Review a scoped harvest without changing data. Run from the repository root:

PYTHONPATH=services/sahool-platform python scripts/ops/fv_yield_preview.py --schema
PYTHONPATH=services/sahool-platform python scripts/ops/fv_yield_preview.py snapshot.json --scope authorised.json --fingerprint
PYTHONPATH=services/sahool-platform python scripts/ops/fv_yield_preview.py snapshot.json --scope authorised.json

Start with empty tickets and supply a separately authorised Scope JSON.
Match the returned source_digest to each scale ticket only after checking
the entire load manifest. Re-run with tickets and optionally --previous
<report_digest>. Reconcile any changed source before reusing scale tickets.
"control" is the reserved comparison treatment. Each pass must be a single
homogeneous allocation of non-overlapping equal-area samples in EPSG:4326,
CSV columns longitude,latitude,yield_kg_ha,moisture_pct or PA-003 GeoJSON.
Use null for unmeasured water or cost. No writes or authentication.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from core.fv_yield import Scope, Snapshot, preview, source_digest


def _unique(items):
    result = {}
    for key, value in items:
        if key in result:
            raise ValueError("duplicate key")
        result[key] = value
    return result


def _read(path):
    if path.stat().st_size > 32 * 1024 * 1024:
        raise ValueError("file too large")
    return json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=_unique)


def main(argv=None):
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("snapshot", type=Path, nargs="?")
    parser.add_argument("--scope", type=Path)
    parser.add_argument("--previous", help="prior report digest")
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--fingerprint", action="store_true")
    modes.add_argument("--schema", action="store_true")
    args = parser.parse_args(argv)
    if args.schema:
        print(json.dumps(Snapshot.model_json_schema(), indent=2))
        return
    if not args.snapshot or not args.scope:
        parser.error("provide snapshot and --scope")
    try:
        scope = Scope.model_validate(_read(args.scope))
        snapshot = Snapshot.model_validate(_read(args.snapshot))
        if scope != snapshot.scope:
            raise ValueError("scope mismatch")
        if args.fingerprint:
            body = {"source_digest": source_digest(snapshot)}
        else:
            body = preview(snapshot, expected_scope=scope, previous_report_digest=args.previous)
        print(json.dumps(body, ensure_ascii=False, allow_nan=False, indent=2))
    except (OSError, ValueError, TypeError, ArithmeticError, RecursionError) as exc:
        # Never echo caller-owned data in a validation error.
        parser.error(
            f"harvest review refused ({type(exc).__name__}): check scope, records, tickets and source revision"
        )


if __name__ == "__main__":
    main()
