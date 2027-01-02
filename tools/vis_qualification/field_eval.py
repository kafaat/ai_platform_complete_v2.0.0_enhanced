"""Offline paired field evaluation. The caller supplies georeferenced, aligned labels.

All footprints must be in a common projected metre CRS (e.g. one UTM zone).
Do not treat the research prompts, synthetic tests or reported scores as certification.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from math import hypot, isfinite
from statistics import mean

import numpy as np
from PIL import Image

from .models import Segmenter, _binary

# Draft annotation prompts, not an approved local taxonomy.
TARGETS = {
    "terrace": (
        "مدرج زراعي",
        ("agricultural terrace", "terraced field", "crop terrace"),
    ),
    "tree": ("تاج شجرة", ("tree crown", "individual tree canopy", "tree")),
    "solar": ("لوح شمسي", ("solar panel", "photovoltaic module", "solar array")),
}


@dataclass(frozen=True)
class Site:
    field_id: str
    scene_id: str
    bbox_m: tuple[float, float, float, float]


def check_holdout(train: list[Site], test: list[Site], buffer_m: float) -> None:
    """Reject shared fields, source scenes, touching footprints or too small a gap."""
    if not train or not test or not isfinite(buffer_m) or buffer_m < 0:
        raise ValueError("both splits and a nonnegative finite buffer required")
    for site in [*train, *test]:
        x, y, right, top = site.bbox_m
        if not (
            site.field_id.strip()
            and site.scene_id.strip()
            and all(map(isfinite, site.bbox_m))
            and x < right
            and y < top
        ):
            raise ValueError("invalid site")
    for a in train:
        x, y, right, top = a.bbox_m
        for b in test:
            left, bottom, u, v = b.bbox_m
            gap = hypot(max(0, left - right, x - u), max(0, bottom - top, y - v))
            if (
                a.field_id.strip() == b.field_id.strip()
                or a.scene_id.strip() == b.scene_id.strip()
                or gap <= buffer_m
            ):
                raise ValueError("spatial leakage")


def _mask(predictor, image, prompt):
    result = predictor.predict(image, prompt)
    union = np.zeros((image.height, image.width), dtype=bool)
    for mask in result["masks"]:
        union |= _binary(mask, union.shape)
    return union


def inspect_field(
    predictor: Segmenter, image: Image.Image, target: str, *, budget=2, eligible=None
):
    """Rank quadrants by eligible disagreements; budget counts crop calls per image."""
    if type(budget) is not int or not 0 <= budget <= 4:
        raise ValueError("expected 0..4 crop calls")
    if target not in TARGETS:
        raise ValueError("unknown target")
    if eligible is not None:
        _label(eligible, (image.height, image.width))
    _, prompts = TARGETS[target]
    votes = sum(_mask(predictor, image, prompt) for prompt in prompts)
    baseline = votes >= 2
    refined = baseline.copy()
    disputed = (votes > 0) & (votes < len(prompts))
    if eligible is not None:
        disputed &= eligible
    boxes = []
    w, h = image.size
    for y, bottom in ((0, h // 2), (h // 2, h)):
        for x, right in ((0, w // 2), (w // 2, w)):
            n = int(disputed[y:bottom, x:right].sum())
            if n:
                boxes.append((-n, (x, y, right, bottom)))
    selected = []
    for _, box in sorted(boxes)[:budget]:
        x, y, right, bottom = box
        crop = _mask(predictor, image.crop(box), prompts[0])
        region = np.s_[y:bottom, x:right]
        np.copyto(refined[region], crop, where=disputed[region])
        selected.append(box)
    return baseline, refined, selected


@dataclass(frozen=True)
class Example:
    site: Site
    region: str
    crop: str
    image: Image.Image
    field: np.ndarray
    valid: np.ndarray
    truth: np.ndarray


def _label(array, shape):
    if not isinstance(array, np.ndarray) or array.shape != shape or array.dtype != np.bool_:
        raise ValueError("aligned boolean labels required")
    return array


def evaluate(
    train: list[Site],
    test: list[Example],
    predictor: Segmenter,
    target: str,
    *,
    buffer_m: float,
    budget=2,
):
    """Micro IoU on the same eligible pixels per region/crop. Null = no union."""
    check_holdout(train, [e.site for e in test], buffer_m)
    # Validate the entire batch before spending any inference calls.
    for e in test:
        if not all(isinstance(s, str) and s.strip() for s in (e.region, e.crop)):
            raise ValueError("missing stratum")
        shape = (e.image.height, e.image.width)
        for label in (e.field, e.valid, e.truth):
            _label(label, shape)
        if not (e.field & e.valid).any():
            raise ValueError("no valid field pixels")
    groups = defaultdict(lambda: defaultdict(int))
    for e in test:
        field, valid, truth = e.field, e.valid, e.truth
        eligible = field & valid
        # Erode geometry only: invalid observations are not artificial field edges.
        interior = np.lib.stride_tricks.sliding_window_view(np.pad(field, 1), (3, 3)).all(
            axis=(-2, -1)
        )
        vote, refined, selected = inspect_field(
            predictor, e.image, target, budget=budget, eligible=eligible
        )
        totals = groups[e.region.strip(), e.crop.strip()]
        totals["examples"] += 1
        totals["rechecks"] += len(selected)
        for area, mask in (
            ("all", eligible),
            ("interior", interior & valid),
            ("edge", eligible & ~interior),
        ):
            totals[area + "_pixels"] += int(mask.sum())
            for method, prediction in (("vote", vote), ("refined", refined)):
                prefix = area + "_" + method
                totals[prefix + "_intersection"] += int((mask & prediction & truth).sum())
                totals[prefix + "_union"] += int((mask & (prediction | truth)).sum())
    rows = []
    for (region, crop), totals in sorted(groups.items()):
        for key, union in list(totals.items()):
            if key.endswith("_union"):
                prefix = key.removesuffix("_union")
                totals[prefix + "_iou"] = (
                    totals[prefix + "_intersection"] / union if union else None
                )
        rows.append({"region": region, "crop": crop, **totals})
    return {
        "target": target,
        "buffer_m": buffer_m,
        "budget": budget,
        "model": predictor.model,
        "checkpoint_sha256": predictor.digest,
        "groups": rows,
    }


def context_probe(answer, history: tuple[str, ...], expected: str, *, keep: int):
    """Use a fresh stateless answer function. Last turn is the question."""
    if not (type(keep) is int and 0 < keep < len(history)) or not expected.strip():
        raise ValueError("need a shorter context and reference answer")
    full = answer(history)
    short = answer(history[-keep:])
    return {
        "full_correct": full == expected,
        "short_correct": short == expected,
        "lost": full == expected and short != expected,
        "removed": len(history) - keep,
    }


def count_errors(reference: list[int], predicted: list[int]):
    """Independent annotated counts per image, never a raw segmentation mask tally."""
    if (
        not reference
        or len(reference) != len(predicted)
        or any(type(n) is not int or n < 0 for n in [*reference, *predicted])
    ):
        raise ValueError("paired nonnegative counts required")
    errors = [p - r for p, r in zip(predicted, reference, strict=True)]
    return {"n": len(errors), "mae": mean(map(abs, errors)), "bias": mean(errors)}


@dataclass(frozen=True)
class Encoding:
    """Same example encoded by two externally frozen, training-only encoders."""

    site: Site
    label: str
    sae: tuple[float, ...]
    kmeans: tuple[float, ...]  # distances to the training centroids


def compare_encodings(train: list[Encoding], test: list[Encoding], *, buffer_m: float):
    """Paired 1-NN probe using squared Euclidean distance (ties: first training row).

    This compares supplied representations, not the provenance or fitting of encoders.
    """
    check_holdout([e.site for e in train], [e.site for e in test], buffer_m)
    rows = train + test
    if any(not e.label.strip() for e in rows):
        raise ValueError("missing class")
    scores = {}
    for name in ("sae", "kmeans"):
        vectors = np.asarray([getattr(e, name) for e in rows], dtype=float)
        if vectors.ndim != 2 or not vectors.shape[1] or not np.isfinite(vectors).all():
            raise ValueError("expected nonempty finite vectors")
        correct = []
        for row, vector in zip(test, vectors[len(train) :], strict=True):
            with np.errstate(over="raise"):
                d2 = np.square(vectors[: len(train)] - vector).sum(axis=1)
            correct.append(train[int(d2.argmin())].label == row.label)
        scores[name] = mean(correct)
    return {"n": len(test), **scores, "delta": scores["sae"] - scores["kmeans"]}
