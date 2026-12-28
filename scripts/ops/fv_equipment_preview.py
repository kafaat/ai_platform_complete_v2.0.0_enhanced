"""Read one JSON document on stdin, return an offline preview, no device access.

From the repo root: PYTHONPATH=.:services/sahool-platform python scripts/ops/fv_equipment_preview.py passes < input.json
Use 'schema' for the projected metric pass input, or 'vri' for canonical M4 inputs.
"""

import argparse
import json
import sys

if __package__:
    from .fv_equipment import Request, analyse_equipment, preview_vri
else:
    from fv_equipment import Request, analyse_equipment, preview_vri


def _unique(items):
    result = {}
    for key, value in items:
        if key in result:
            raise ValueError("duplicate key")
        result[key] = value
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("schema", "passes", "vri"))
    mode = parser.parse_args().mode
    try:
        if mode == "schema":
            output = Request.model_json_schema()
        else:
            body = json.load(sys.stdin, object_pairs_hook=_unique)
            json.dumps(body, allow_nan=False)
            output = (analyse_equipment if mode == "passes" else preview_vri)(body)
        print(json.dumps(output, allow_nan=False, ensure_ascii=False))
    except (ValueError, TypeError, KeyError, AttributeError, ArithmeticError):
        parser.error("invalid equipment records, timestamps, boundaries, units or scope")


if __name__ == "__main__":
    main()
