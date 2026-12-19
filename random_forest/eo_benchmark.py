"""EO-05/06 offline, paired benchmark. Run python random_forest/eo_benchmark.py data.json.

One authorized tenant and task per file. See tests_v9/test_eo_benchmark.py for the
input shape. Use globally unique farm, field and season IDs. prediction_on is a
date (end of day UTC). available_on is the first day a frozen feature vector or
a verified label was accessible. Every vector must include its revision. Supply
only predictors available at that cutoff, with identical preprocessing across
farms. The baseline uses raw index values in AGBFeatures order. Embeddings are
exported upstream, never synthesized here. AlphaEarth year is the product year.

The later cohort must contain unseen farms and seasons. A fixture requires an
explicit flag and cannot be reported as field data. Reports do not authorize
deployment. Input attestations require separate source verification.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
from datetime import date
from pathlib import Path

BASELINE = (
    "ndvi",
    "evi",
    "gndvi",
    "savi",
    "vv_backscatter",
    "vh_backscatter",
    "chm_mean",
    "point_density",
    "canopy_cover",
)
EMBEDDINGS = ("presto", "alphaearth", "agrifm")


def _number(value):
    if type(value) not in (int, float) or not math.isfinite(value):
        raise ValueError("finite numeric value required")
    return value


def _identifier(value):
    if not isinstance(value, str) or not value.strip() or value != value.strip():
        raise ValueError("nonempty canonical ID required")
    return value


def _features(row, name, cutoff):
    item = row["features"][name]
    available = date.fromisoformat(item["available_on"])
    if available > cutoff:
        raise ValueError("future feature")
    if item["source"] != (
        "synthetic"
        if row["source"] == "synthetic"
        else "observed"
        if name == "baseline"
        else "derived"
    ):
        raise ValueError("invalid feature provenance")
    values = item["values"]
    if name == "baseline":
        if not isinstance(values, dict) or set(values) != set(BASELINE):
            raise ValueError("incomplete baseline")
        values = [values[key] for key in BASELINE]
    if not isinstance(values, list) or not values:
        raise ValueError("missing feature vector")
    if name == "alphaearth" and (
        len(values) != 64 or type(item["year"]) is not int or not 1 <= item["year"] < available.year
    ):
        raise ValueError("invalid or unfinished annual product")
    return [_number(v) for v in values], _identifier(item["revision"])


def _split(data, fixture):
    task = data["task"]
    if task not in ("crop", "agb_t_ha", "yield_t_ha"):
        raise ValueError("unsupported target")
    names = ("baseline", *EMBEDDINGS) if task == "crop" else ("baseline",)
    split = date.fromisoformat(data["holdout_from"])
    cohorts = [[], []]
    seen = set()
    evidence = set()
    signatures = {}
    tenant = _identifier(data["tenant_id"])
    for row in data["rows"]:
        if row["tenant_id"] != tenant or row["source"] != (
            "synthetic" if fixture else "field_verified"
        ):
            raise ValueError("tenant or label provenance mismatch")
        ids = tuple(_identifier(row[key]) for key in ("farm_id", "field_id", "season_id"))
        record = _identifier(row["evidence_id"])
        if record in evidence:
            raise ValueError("duplicate label evidence")
        evidence.add(record)
        if ids[1:] in seen:
            raise ValueError("duplicate field-season")
        seen.add(ids[1:])
        cutoff = date.fromisoformat(row["prediction_on"])
        observed = date.fromisoformat(row["measured_on"])
        available = date.fromisoformat(row["label_available_on"])
        if observed > available or (cutoff < split <= available):
            raise ValueError("inconsistent or late training label")
        if task == "crop":
            y = _identifier(row[task])
        else:
            y = _number(row[task])
            if y < 0 or observed < cutoff:
                raise ValueError("invalid measurement or post-outcome features")
        vectors = {}
        for name in names:
            vector, revision = _features(row, name, cutoff)
            signature = (revision, len(vector))
            if signatures.setdefault(name, signature) != signature:
                raise ValueError("mixed revisions or dimensions")
            vectors[name] = vector
        cohorts[int(cutoff >= split)].append((ids, vectors, y))
    train, test = cohorts
    if not train or not test:
        raise ValueError("both cohorts required")
    for i, key in enumerate(("farm", "field", "season")):
        if {r[0][i] for r in train} & {r[0][i] for r in test}:
            raise ValueError(f"{key} overlap")
    if task == "crop":
        classes = {r[2] for r in train}
        if len(classes) < 2 or classes != {r[2] for r in test}:
            raise ValueError("need matching multiclass support")
    return train, test, signatures


def evaluate(data, *, fixture=False):
    """Fit fresh forests on training rows only. No production model is changed."""
    import sklearn
    from sklearn.ensemble import RandomForestClassifier, RandomForestRegressor
    from sklearn.metrics import (
        f1_score,
        mean_absolute_error,
        mean_squared_error,
        recall_score,
    )

    train, test, signatures = _split(data, fixture)
    classification = data["task"] == "crop"
    forest = RandomForestClassifier if classification else RandomForestRegressor
    truth = [row[2] for row in test]
    scores = {}
    for name in signatures:
        model = forest(n_estimators=100, random_state=42, n_jobs=1)
        model.fit([row[1][name] for row in train], [row[2] for row in train])
        predictions = model.predict([row[1][name] for row in test])
        if classification:
            labels = sorted(set(truth))
            recalls = recall_score(truth, predictions, labels=labels, average=None)
            scores[name] = {
                "macro_f1": float(f1_score(truth, predictions, average="macro")),
                "recall": dict(zip(labels, recalls.tolist(), strict=True)),
            }
        else:
            scores[name] = {
                "mae": float(mean_absolute_error(truth, predictions)),
                "rmse": math.sqrt(mean_squared_error(truth, predictions)),
                "bias": float((predictions - truth).mean()),
            }
    digest = hashlib.sha256(json.dumps(data, sort_keys=True, allow_nan=False).encode()).hexdigest()
    return {
        "task": data["task"],
        "holdout_from": data["holdout_from"],
        "train_rows": len(train),
        "test_rows": len(test),
        "data_source": "synthetic_fixture" if fixture else "declared_field_verified",
        "production_accepted": False,
        "input_sha256": digest,
        "sklearn": sklearn.__version__,
        "signatures": signatures,
        "metrics": scores,
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("input", type=Path)
    parser.add_argument("--fixture", action="store_true", help="accept synthetic smoke data only")
    args = parser.parse_args()
    report = evaluate(json.loads(args.input.read_text(encoding="utf-8")), fixture=args.fixture)
    print(json.dumps(report, allow_nan=False, sort_keys=True))
