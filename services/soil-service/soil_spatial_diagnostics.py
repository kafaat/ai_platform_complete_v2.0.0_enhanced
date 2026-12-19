"""Offline screening for one field, property, depth and campaign.

Run python soil_spatial_diagnostics.py < survey.json. Use --schema for JSON Schema.
Supply projected UTM metres and pre-screened accessible field targets. This tool
neither accesses field geometry nor authorizes treatment or model promotion.
"""

from __future__ import annotations

import argparse
import json
import math
import random
import sys
from statistics import fmean

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator


class Record(BaseModel):
    model_config = ConfigDict(
        extra="forbid", strict=True, allow_inf_nan=False, str_strip_whitespace=True
    )


class Site(Record):
    x_m: float = Field(ge=100_000, le=900_000)
    y_m: float = Field(ge=0, le=10_000_000)

    @property
    def xy(self):
        return self.x_m, self.y_m


class Sample(Site):
    value: float = Field(ge=-1e12, le=1e12)


class Survey(Record):
    field_id: str = Field(min_length=1)
    campaign_id: str = Field(min_length=1)
    property_name: str = Field(min_length=1)
    unit: str = Field(min_length=1)
    depth_cm: float = Field(ge=0, le=500)
    epsg: int
    radius_m: float = Field(gt=0, le=100_000)
    samples: list[Sample] = Field(min_length=3, max_length=250)
    targets: list[Site] = Field(min_length=1, max_length=1000)
    budget: int = Field(default=1, ge=0, le=30)
    seed: int = 0

    @model_validator(mode="after")
    def check_sites(self):
        if not (32601 <= self.epsg <= 32660 or 32701 <= self.epsg <= 32760):
            raise ValueError("WGS84 UTM EPSG required")
        for group in (self.samples, self.targets):
            if len({s.xy for s in group}) != len(group):
                raise ValueError("duplicate sites")
        return self


def _cross(a, b, p):
    return (b[0] - a[0]) * (p[1] - a[1]) - (b[1] - a[1]) * (p[0] - a[0])


def _enclosed(sites, point):
    """Monotone-chain hull with closed edges. Collinear sets lack areal support."""

    def half(seq):
        chain = []
        for p in seq:
            while len(chain) >= 2 and _cross(chain[-2], chain[-1], p) <= 0:
                chain.pop()
            chain.append(p)
        return chain[:-1]

    ordered = sorted(s.xy for s in sites)
    hull = half(ordered) + half(reversed(ordered))
    return len(hull) >= 3 and all(_cross(hull[i - 1], p, point) >= 0 for i, p in enumerate(hull))


def _idw(samples, target, radius):
    distances = [(math.dist(s.xy, target.xy), s) for s in samples]
    closest = min(d for d, _ in distances)
    local = [(d, s) for d, s in distances if d <= radius]
    result = {
        **target.model_dump(),
        "nearest_m": closest,
        "support_n": len(local),
        "value": None,
        "weighted_sd": None,
    }
    if closest == 0:
        return {**result, "status": "measured", "value": next(s.value for d, s in local if d == 0)}
    if not _enclosed([s for _, s in local], target.xy):
        return {**result, "status": "insufficient_spatial_support"}
    pairs = [((closest / d) ** 2, s.value) for d, s in local]
    total = math.fsum(w for w, _ in pairs)
    mean = math.fsum(w * v for w, v in pairs) / total
    spread = math.sqrt(math.fsum(w * (v - mean) ** 2 for w, v in pairs) / total)
    return {**result, "status": "estimated", "value": mean, "weighted_sd": spread}


def global_moran(sites, residuals, radius_m, seed):
    """Binary symmetric distance weights, no self links. Conditional permutation diagnostic."""
    n = len(sites)
    if n != len(residuals) or not all(math.isfinite(x) for x in residuals):
        raise ValueError("one finite residual per site required")
    meta = {"n": n, "radius_m": radius_m, "weights": "binary_symmetric_no_self", "seed": seed}

    def unavailable(reason):
        return {**meta, "status": "not_assessable", "reason": reason}

    if n < 4:
        return unavailable("too_few_residuals")
    edges = [
        (i, j)
        for i in range(n)
        for j in range(i)
        if math.dist(sites[i].xy, sites[j].xy) <= radius_m
    ]
    if len({v for pair in edges for v in pair}) != n:
        return unavailable("isolated_sites")
    if len(edges) == n * (n - 1) // 2:
        return unavailable("complete_graph")
    mean = fmean(residuals)
    z = [r - mean for r in residuals]
    scale = math.fsum(r * r for r in z)
    if scale == 0 or max(residuals) == min(residuals):
        return unavailable("constant_residuals")

    def statistic():
        # Each undirected edge contributes twice to both numerator and weight sum.
        return n * math.fsum(z[i] * z[j] for i, j in edges) / (len(edges) * scale)

    observed = statistic()
    expected = -1 / (n - 1)
    rng = random.Random(seed)
    extreme = 0
    permutations = 199
    for _ in range(permutations):
        rng.shuffle(z)
        extreme += abs(statistic() - expected) >= abs(observed - expected)
    return {
        **meta,
        "status": "exploratory",
        "i": observed,
        "expected": expected,
        "permutations": permutations,
        "p_two_sided": (1 + extreme) / (1 + permutations),
    }


def analyze(survey: Survey):
    """Restrict held-out estimates to locations enclosed by remaining local samples."""
    samples = sorted(survey.samples, key=lambda s: s.xy)
    residuals = []
    sites = []
    for i, sample in enumerate(samples):
        site = Site(x_m=sample.x_m, y_m=sample.y_m)
        estimate = _idw(samples[:i] + samples[i + 1 :], site, survey.radius_m)
        if estimate["value"] is not None:
            sites.append(site)
            residuals.append(sample.value - estimate["value"])
    predictions = [_idw(samples, t, survey.radius_m) for t in survey.targets]
    # Greedy maximin fills spatial gaps without pretending to have new measurements.
    distances = {
        t.xy: row["nearest_m"]
        for t, row in zip(survey.targets, predictions, strict=True)
        if row["nearest_m"] > 0
    }
    plan = []
    while distances and len(plan) < survey.budget:
        point = max(distances, key=lambda p: (distances[p], p))
        plan.append({"x_m": point[0], "y_m": point[1], "separation_m": distances.pop(point)})
        for p in distances:
            distances[p] = min(distances[p], math.dist(point, p))
    return {
        "scope": survey.model_dump(exclude={"samples", "targets"}),
        "method": "local_idw_power_2_v1",
        "uncertainty": "weighted_neighbor_dispersion_only",
        "predictions": predictions,
        "sampling_method": "greedy_maximin_supplied_targets",
        "sampling_plan": plan,
        "leave_one_site_out": {
            "eligible_n": len(sites),
            "total_n": len(samples),
            "mae": fmean(map(abs, residuals)) if residuals else None,
            "moran": global_moran(sites, residuals, survey.radius_m, survey.seed),
        },
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--schema", action="store_true")
    if parser.parse_args().schema:
        print(json.dumps(Survey.model_json_schema()))
        return
    try:
        survey = Survey.model_validate_json(sys.stdin.buffer.read())
    except ValidationError as exc:
        parser.error(str(exc.errors(include_input=False, include_url=False)))
    print(json.dumps(analyze(survey), allow_nan=False))


if __name__ == "__main__":
    main()
