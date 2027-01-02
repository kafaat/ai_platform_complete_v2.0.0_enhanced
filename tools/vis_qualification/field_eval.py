"""Offline paired field evaluation. The caller supplies georeferenced, aligned labels.

All footprints must be in a common projected metre CRS (e.g. one UTM zone).
Do not treat the research prompts, synthetic tests or reported scores as certification.
"""

from __future__ import annotations

from collections import defaultdict, deque
from dataclasses import dataclass
from math import hypot, isfinite
from numbers import Real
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
    buffer_m = _metres(buffer_m)
    if not train or not test or buffer_m < 0:
        raise ValueError("both splits and a nonnegative finite buffer required")

    def normalized(site: Site) -> Site:
        # Unsigned raster coordinates can wrap on subtraction and hide overlap.
        x, y, right, top = map(_metres, site.bbox_m)
        if not all(
            isinstance(s, str) and s.strip() and s.isprintable()
            for s in (site.field_id, site.scene_id)
        ):
            raise ValueError("invalid site")
        if x >= right or y >= top:
            raise ValueError("invalid site")
        return Site(site.field_id.strip(), site.scene_id.strip(), (x, y, right, top))

    train = [normalized(site) for site in train]
    test = [normalized(site) for site in test]
    for a in train:
        x, y, right, top = a.bbox_m
        for b in test:
            left, bottom, u, v = b.bbox_m
            gap = hypot(max(0, left - right, x - u), max(0, bottom - top, y - v))
            if a.field_id == b.field_id or a.scene_id == b.scene_id or gap <= buffer_m:
                raise ValueError("spatial leakage")


def _target(term: str) -> str:
    """Exact bilingual aliases only. Never infer a class from a partial match."""
    for name, (arabic, prompts) in TARGETS.items():
        if term in (name, arabic, *prompts):
            return name
    raise ValueError("unknown target")


class RGBBaseline:
    """CPU colour/shape control, not a trained model or operational classifier.

    Designed for resolved, separated crowns, elongated green strips and dark
    rectangular blue arrays. Shadows, roofs and merged crowns confound it.
    All prompt synonyms share a rule; agreement is not independent evidence.
    """

    model = "rgb-components-v1"
    digest = None

    def predict(self, image: Image.Image, prompt: str):
        from scipy import ndimage

        target = _target(prompt)
        if image.mode != "RGB":
            raise ValueError("explicit RGB imagery required")
        red, green, blue = np.moveaxis(np.asarray(image, dtype=np.int16), -1, 0)
        candidate = green - np.maximum(red, blue) >= 30
        if target == "solar":
            candidate = (blue - np.maximum(red, green) >= 30) & (blue <= 165)
        labels, _ = ndimage.label(candidate, structure=np.ones((3, 3)))
        keep = np.zeros_like(candidate)
        for i, box in enumerate(ndimage.find_objects(labels), 1):
            component = labels[box] == i
            area = int(component.sum())
            if area < 9:
                continue
            aspect = max(component.shape) / min(component.shape)
            if (
                (target == "terrace" and aspect >= 3)
                or (target == "tree" and aspect <= 2)
                or (target == "solar" and area >= 0.8 * component.size)
            ):
                keep[box] |= component
        return {"masks": [keep]}


def _mask(predictor, image, prompt):
    result = predictor.predict(image, prompt)
    union = np.zeros((image.height, image.width), dtype=bool)
    for mask in result["masks"]:
        # _binary converts to ndarray, exposing the data behind masked pixels.
        if np.ma.is_masked(mask):
            raise ValueError("masked predictions cannot be scored")
        union |= _binary(mask, union.shape)
    return union


def inspect_field(
    predictor: Segmenter | RGBBaseline, image: Image.Image, target: str, *, budget=2, eligible=None
):
    """Rank quadrants by eligible disagreements; budget counts crop calls per image."""
    if type(budget) is not int or not 0 <= budget <= 4:
        raise ValueError("expected 0..4 crop calls")
    target = _target(target)
    if eligible is not None:
        _label(eligible, (image.height, image.width))
        if isinstance(predictor, RGBBaseline) and image.mode == "RGB":
            # Invalid neighbours must not change component area or aspect ratio.
            image = Image.composite(image, Image.new("RGB", image.size), Image.fromarray(eligible))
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
    # Masked reductions silently omit pixels still counted in the eligible area.
    if np.ma.is_masked(array):
        raise ValueError("masked labels: express missing observations in valid")
    return array


def detect_crowns(predictor: Segmenter | RGBBaseline, sample: Example):
    """Approximate separated crown centers in a north-up, projected image extent.

    One center per 8-connected valid component. Missing pixels can split a crown;
    touching crowns can merge. Compare with independent point annotations.
    """
    from scipy import ndimage

    w, h = sample.image.size
    eligible = _label(sample.field, (h, w)) & _label(sample.valid, (h, w))
    if not eligible.any():
        raise ValueError("no valid field pixels")
    left, bottom, right, top = map(_metres, sample.site.bbox_m)
    if left >= right or bottom >= top:
        raise ValueError("invalid extent")
    _, mask, _ = inspect_field(predictor, sample.image, "tree", eligible=eligible)
    labels, n = ndimage.label(mask & eligible, structure=np.ones((3, 3)))
    if not n:
        return []
    centers = ndimage.center_of_mass(mask & eligible, labels, range(1, n + 1))
    return [
        (left + (x + 0.5) * (right - left) / w, top - (y + 0.5) * (top - bottom) / h)
        for y, x in centers
    ]


def evaluate(
    train: list[Site],
    test: list[Example],
    predictor: Segmenter | RGBBaseline,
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
    target = _target(target)
    fields = defaultdict(set)
    scenes = defaultdict(set)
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
        key = e.region.strip(), e.crop.strip()
        fields[key].add(e.site.field_id.strip())
        scenes[key].add(e.site.scene_id.strip())
        totals = groups[key]
        totals["field_pixels"] += int(field.sum())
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
        totals["fields"] = len(fields[region, crop])
        totals["scenes"] = len(scenes[region, crop])
        totals["coverage"] = totals["all_pixels"] / totals["field_pixels"]
        rows.append({"region": region, "crop": crop, **totals})
    return {
        "target": target,
        "label_ar": TARGETS[target][0],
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


def _metres(value):
    if isinstance(value, Real) and not isinstance(value, bool):
        try:
            if isfinite(value):
                return float(value)
        except OverflowError:
            pass
    raise ValueError("expected finite numeric metres")


def _centers(points):
    if not isinstance(points, (list, tuple)):
        raise ValueError("missing tree centers: use [] for an observed empty image")
    result = []
    for point in points:
        if not isinstance(point, (list, tuple)) or len(point) != 2:
            raise ValueError("expected (x, y) tree centers")
        result.append((_metres(point[0]), _metres(point[1])))
    return result


def _match_count(neighbors):
    """Maximum one-to-one matches via alternating paths, without recursion."""
    owner = {}  # reference index -> detection index
    for start in range(len(neighbors)):
        queue = deque([start])
        parent = {start: None}
        while queue:
            detection = queue.popleft()
            for ref in neighbors[detection]:
                if ref not in owner:
                    # Shift earlier assignments back along the path to free a slot.
                    owner[ref] = detection
                    while parent[detection] is not None:
                        detection, ref = parent[detection]
                        owner[ref] = detection
                    break
                other = owner[ref]
                if other not in parent:
                    parent[other] = (detection, ref)
                    queue.append(other)
            else:
                continue
            break
    return len(owner)


def evaluate_tree_centers(reference, predicted, *, tolerance_m: float):
    """Score one image's annotated and detected (x, y) centers in a shared metre CRS.

    Match as many distinct pairs as possible within the inclusive radius. Repeated
    detections remain separate. Undefined ratios are None, not perfect scores.
    """
    radius = _metres(tolerance_m)
    if radius < 0:
        raise ValueError("negative tolerance")
    truth = _centers(reference)
    detections = _centers(predicted)
    if len(set(truth)) != len(truth):
        raise ValueError("duplicate annotated center")
    neighbors = [
        [i for i, (u, v) in enumerate(truth) if hypot(x - u, y - v) <= radius]
        for x, y in detections
    ]
    tp = _match_count(neighbors)
    n, m = len(truth), len(detections)
    return {
        "reference_count": n,
        "predicted_count": m,
        "count_error": m - n,
        "tp": tp,
        "fp": m - tp,
        "fn": n - tp,
        "precision": tp / m if m else None,
        "recall": tp / n if n else None,
        "f1": 2 * tp / (n + m) if n + m else None,
    }


@dataclass(frozen=True)
class Encoding:
    """Same example encoded by two externally frozen, training-only encoders."""

    site: Site
    label: str
    sae: tuple[float, ...]
    kmeans: tuple[float, ...]  # distances to the training centroids


def feature_matrix(values):
    """Check masks before ndarray conversion can expose hidden samples."""

    def masked(value):
        if isinstance(value, (tuple, list)):
            return any(masked(item) for item in value)
        return np.ma.is_masked(value)

    if masked(values):
        raise ValueError("masked features cannot be fitted or scored")
    return np.asarray(values, dtype=np.float64)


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
        vectors = feature_matrix([getattr(e, name) for e in rows])
        if vectors.ndim != 2 or not vectors.shape[1] or not np.isfinite(vectors).all():
            raise ValueError("expected nonempty finite vectors")
        correct = []
        for row, vector in zip(test, vectors[len(train) :], strict=True):
            with np.errstate(over="raise"):
                d2 = np.square(vectors[: len(train)] - vector).sum(axis=1)
            correct.append(train[int(d2.argmin())].label == row.label)
        scores[name] = mean(correct)
    return {"n": len(test), **scores, "delta": scores["sae"] - scores["kmeans"]}
