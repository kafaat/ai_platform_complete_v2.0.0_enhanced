"""CPU fixtures, not Yemen benchmark results."""

import importlib
from dataclasses import replace

import pytest

pytestmark = pytest.mark.unit

np = pytest.importorskip("numpy")
Image = pytest.importorskip("PIL.Image")
ev = importlib.import_module("tools.vis_qualification.field_eval")
TRAIN = ev.Site("farm", "scene", (0, 0, 10, 10))
TEST = ev.Site("farm2", "scene2", (13, 14, 23, 24))


class Predictor:
    model = "fixture"
    digest = "fixture"

    def __init__(self):
        self.calls = []

    def predict(self, image, prompt):
        self.calls.append((image.size, prompt))
        mask = np.zeros((image.height, image.width), dtype=bool)
        if image.size == (5, 5):
            # Unanimous edge false positive. Minority picks two interior pixels.
            mask[0, 0] = True
            if prompt == ev.TARGETS["terrace"][1][0]:
                mask[2, 2:4] = True
                mask[1, 1] = True
        else:
            mask[:] = True
        return {"masks": [mask]}


def example():
    field = np.ones((5, 5), dtype=bool)
    truth = np.zeros_like(field)
    truth[2, 2:4] = True
    valid = field.copy()
    valid[3, 3] = False
    return ev.Example(TEST, "إب", "بن", Image.new("RGB", (5, 5)), field, valid, truth)


@pytest.mark.parametrize(
    "site",
    [
        replace(TEST, field_id="farm "),
        replace(TEST, scene_id="scene"),
        replace(TEST, bbox_m=(8, 9, 15, 25)),
        replace(TEST, bbox_m=(10, 10, 15, 25)),
        replace(TEST, bbox_m=(0, 0, float("inf"), 2)),
        TEST,
    ],
)
def test_no_inference_before_split_check(site):
    predictor = Predictor()
    with pytest.raises(ValueError):
        ev.evaluate(
            [TRAIN],
            [example(), replace(example(), site=site)],
            predictor,
            "solar",
            buffer_m=5,
        )
    assert not predictor.calls


def test_unsigned_footprints_cannot_wrap_and_hide_overlap():
    site = replace(TEST, bbox_m=tuple(np.array([8, 9, 15, 25], dtype=np.uint32)))
    predictor = Predictor()
    with np.errstate(over="ignore"), pytest.raises(ValueError, match="spatial"):
        ev.evaluate([TRAIN], [replace(example(), site=site)], predictor, "solar", buffer_m=0)
    assert not predictor.calls


@pytest.mark.parametrize("buffer_m", [True, "5", None])
def test_invalid_holdout_buffer(buffer_m):
    with pytest.raises(ValueError):
        ev.check_holdout([TRAIN], [TEST], buffer_m)


def test_budgeted_recheck_and_paired_edges():
    predictor = Predictor()
    sample = example()
    vote, refined, boxes = ev.inspect_field(predictor, sample.image, "terrace", budget=1)
    assert boxes == [(2, 2, 5, 5)]
    assert vote.sum() == 1 and refined.sum() == 3
    assert refined[0, 0] and not refined[1, 1] and not refined[4, 4]
    assert len(predictor.calls) == 4
    second = replace(sample, region="ذمار", crop="قمح", field=np.eye(5, dtype=bool))
    report = ev.evaluate([TRAIN], [sample, second], predictor, "terrace", buffer_m=4, budget=1)
    first, thin = report["groups"]
    assert first["region"] == "إب" and first["crop"] == "بن"
    assert first["all_pixels"] == 24 and first["interior_pixels"] == 8
    assert first["all_vote_iou"] == 0 and first["all_refined_iou"] == pytest.approx(2 / 3)
    assert first["interior_refined_iou"] == 1 and first["edge_refined_iou"] == 0
    assert thin["interior_pixels"] == 0 and thin["interior_refined_iou"] is None


@pytest.mark.parametrize("layer", ["valid", "field"])
def test_ineligible_disagreements_do_not_consume_budget(layer):
    sample = example()
    getattr(sample, layer)[2, 2:4] = False
    p = Predictor()
    row = ev.evaluate([TRAIN], [sample], p, "terrace", buffer_m=0, budget=1)["groups"][0]
    assert len(p.calls) == 4 and p.calls[-1][0] == (2, 2)
    assert row["rechecks"] == 1 and row["all_refined_union"] == 2
    assert row["interior_refined_union"] == (1 if layer == "valid" else 0)


@pytest.mark.parametrize("masked_call", [1, 4])
def test_hidden_predictions_cannot_drive_rechecks_or_scores(masked_call):
    class MaskedPredictor(Predictor):
        def predict(self, image, prompt):
            result = super().predict(image, prompt)
            if len(self.calls) == masked_call:
                mask = np.ma.array(result["masks"][0], mask=False)
                # The two hidden positives would win the sole crop or inflate its IoU.
                y, x = (2, 2) if masked_call == 1 else (0, 0)
                mask.mask[y, x : x + 2] = True
                result["masks"] = [mask]
            return result

    p = MaskedPredictor()
    with pytest.raises(ValueError, match="masked"):
        ev.evaluate([TRAIN], [example()], p, "terrace", buffer_m=0, budget=1)
    assert len(p.calls) == masked_call


def test_same_stratum_pools_pixels_and_respects_zero_budget():
    first = example()
    second = replace(example(), site=replace(TEST, field_id="other"), region=" إب ", crop="بن ")
    second.truth[:] = False
    second.truth[0, 0] = True
    p = Predictor()
    (row,) = ev.evaluate([TRAIN], [first, second], p, "terrace", buffer_m=0, budget=0)["groups"]
    assert len(p.calls) == 6 and row["rechecks"] == 0
    assert row["examples"] == 2 and row["all_pixels"] == 48
    assert row["all_vote_iou"] == row["all_refined_iou"] == 0.25


@pytest.mark.parametrize("budget", [-1, 5, True, 2.0])
def test_invalid_budget_before_inference(budget):
    p = Predictor()
    with pytest.raises(ValueError, match="crop calls"):
        ev.inspect_field(p, example().image, "terrace", budget=budget)
    assert not p.calls


@pytest.mark.parametrize(
    "changes",
    [{"crop": " "}, {"truth": None}, {"valid": np.zeros((5, 5), dtype=bool)}],
)
def test_validate_late_case_before_any_inference(changes):
    p = Predictor()
    with pytest.raises(ValueError):
        ev.evaluate([TRAIN], [example(), replace(example(), **changes)], p, "tree", buffer_m=0)
    assert not p.calls


@pytest.mark.parametrize("layer", ["truth", "field", "valid"])
def test_hidden_pixels_cannot_change_iou_denominators(layer):
    sample = example()
    sample.truth[0, 0] = True
    labels = np.ma.array(getattr(sample, layer), mask=False)
    # Hiding both missed positives in truth would turn 1/3 into 1 at 24 reported pixels.
    labels.mask[2, 2:4] = True
    bad = replace(sample, **{layer: labels})
    predictor = Predictor()
    with pytest.raises(ValueError, match="masked"):
        ev.evaluate([TRAIN], [sample, bad], predictor, "tree", buffer_m=0)
    assert not predictor.calls


def test_unanimous_solar_needs_no_recheck():
    p = Predictor()
    vote, refined, boxes = ev.inspect_field(p, example().image, "solar")
    assert len(p.calls) == 3 and not boxes
    assert vote[0, 0] and np.array_equal(vote, refined)


def test_context_loss_requires_full_success():
    history = ("crop=coffee",) + ("unrelated",) * 500 + ("crop?",)

    def answer(turns):
        return next((t[5:] for t in turns if t.startswith("crop=")), "unknown")

    assert ev.context_probe(answer, history, "coffee", keep=10)["lost"]
    assert not ev.context_probe(answer, history, "wheat", keep=10)["lost"]


def test_tree_counts_include_zero_and_opposite_errors():
    assert ev.count_errors([0, 5], [2, 3]) == {"n": 2, "mae": 2, "bias": 0}
    with pytest.raises(ValueError):
        ev.count_errors([1], [])


def test_tree_duplicate_and_miss_do_not_cancel():
    assert ev.evaluate_tree_centers([(0, 0), (10, 0)], [(0, 0), (0, 0)], tolerance_m=0) == {
        "reference_count": 2,
        "predicted_count": 2,
        "count_error": 0,
        "tp": 1,
        "fp": 1,
        "fn": 1,
        "precision": 0.5,
        "recall": 0.5,
        "f1": 0.5,
    }


def test_tree_matching_reassigns_ambiguous_detection_at_inclusive_radius():
    truth = [(0, 0), (4, 4)]
    detections = [(1, 0), (0, 0)]
    for points in (detections, detections[::-1]):
        assert ev.evaluate_tree_centers(truth, points, tolerance_m=5)["tp"] == 2
        assert ev.evaluate_tree_centers(truth, points, tolerance_m=4.99)["tp"] == 1


def test_tree_observed_empty_images():
    empty = ev.evaluate_tree_centers([], [], tolerance_m=1)
    assert empty["precision"] is empty["recall"] is empty["f1"] is None
    missed = ev.evaluate_tree_centers([(1, 2)], [], tolerance_m=1)
    assert missed["count_error"] == -1 and missed["fn"] == 1
    assert missed["precision"] is None and missed["recall"] == missed["f1"] == 0
    extra = ev.evaluate_tree_centers([], [(1, 2)], tolerance_m=1)
    assert extra["count_error"] == extra["fp"] == 1
    assert extra["recall"] is None and extra["precision"] == extra["f1"] == 0


@pytest.mark.parametrize("radius", [-1, True, "1", float("inf"), float("nan")])
def test_tree_invalid_radius(radius):
    with pytest.raises(ValueError):
        ev.evaluate_tree_centers([], [], tolerance_m=radius)


@pytest.mark.parametrize(
    "points", [None, "", [(1,)], [(0, 1, 2)], [(True, 0)], [(0, np.nan)], [(np.inf, 0)]]
)
def test_tree_missing_or_invalid_coordinates(points):
    with pytest.raises(ValueError):
        ev.evaluate_tree_centers(points, [], tolerance_m=1)
    with pytest.raises(ValueError):
        ev.evaluate_tree_centers([], points, tolerance_m=1)


def test_tree_rejects_duplicate_annotation():
    with pytest.raises(ValueError, match="duplicate"):
        ev.evaluate_tree_centers([(0, 0)] * 2, [], tolerance_m=1)


def test_same_holdout_for_both_encodings():
    train = [
        ev.Encoding(TRAIN, "tree", (1, 0), (0, 1)),
        ev.Encoding(TRAIN, "solar", (0, 1), (1, 0)),
    ]
    case = ev.Encoding(TEST, "tree", (1, 0.1), (1, 0.1))
    assert ev.compare_encodings(train, [case], buffer_m=2) == {
        "n": 1,
        "sae": 1,
        "kmeans": 0,
        "delta": 1,
    }
    with pytest.raises(ValueError, match="spatial"):
        ev.compare_encodings(train, [case], buffer_m=6)
    with pytest.raises(ValueError, match="finite"):
        ev.compare_encodings(train, [replace(case, sae=(1, float("nan")))], buffer_m=2)


def test_encoding_fit_uses_training_sites_only():
    pytest.importorskip("sklearn")
    from tools.vis_qualification.encoding_probe import fit_and_score

    sites = [ev.Site(f"f{i}", f"s{i}", (20 * i, 0, 20 * i + 10, 10)) for i in range(16)]
    features = np.random.default_rng(12).normal(size=(16, 8))
    labels = [str(i % 2) for i in range(16)]

    def score():
        return fit_and_score(
            sites[:12], sites[12:], features, labels, buffer_m=5, width=4, k=2, seed=2
        )

    original = score()
    features[12:] *= -3
    labels[12:] = ["new"] * 4
    changed = score()
    assert original["fit_sha256"] == changed["fit_sha256"]
    assert changed["sae"] == changed["kmeans"] == 0
    assert changed["n"] == 4
    sites[-1] = sites[0]
    with pytest.raises(ValueError, match="leakage"):
        score()


@pytest.mark.parametrize("seed", [None, True, -1, 2**32, 3.5])
def test_fit_requires_a_reproducible_seed(seed):
    from tools.vis_qualification.encoding_probe import fit_and_score

    with pytest.raises(ValueError, match="seed"):
        fit_and_score(
            [TRAIN], [TEST], np.ones((2, 2)), ["a", "b"], buffer_m=1, width=2, k=1, seed=seed
        )


def _rgb_scene(target, region, crop, ident):
    # Analytic ground truth independent of the RGB detector; include confounders.
    y, x = np.indices((64, 96))
    truth = {
        "terrace": ((y >= 8) & (y < 12) & (x >= 4) & (x < 51))
        | ((y >= 14) & (y < 18) & (x >= 15) & (x < 54)),
        "tree": ((x - 15) ** 2 + (y - 38) ** 2 <= 16) | ((x - 46) ** 2 + (y - 45) ** 2 <= 9),
        "solar": (x >= 62) & (x < 82) & (y >= 8) & (y < 16),
    }
    rgb = np.full((64, 96, 3), (190, 154, 84), dtype=np.uint8)
    rgb[truth["terrace"] | truth["tree"]] = (37, 124, 39)
    rgb[truth["solar"]] = (25, 42, 110)
    rgb[40, 50] = (32, 145, 35)
    rgb[49:61, 75:87] = (30, 50, 126)  # masked blue roof
    rgb[10:20, 89:94] = (23, 65, 136)  # outside field
    site = ev.Site("field" + ident, "scene" + ident, (100, 200, 292, 264))
    return ev.Example(site, region, crop, Image.fromarray(rgb), x < 89, y < 49, truth[target])


@pytest.mark.parametrize(
    ("target", "label"), [("terrace", "مدرج زراعي"), ("solar", "لوح شمسي"), ("tree", "تاج شجرة")]
)
def test_rgb_baseline_by_stratum(target, label):
    pytest.importorskip("scipy.ndimage")
    rows = [
        _rgb_scene(target, region, crop, str(i))
        for i, (region, crop) in enumerate([("إب", "بن"), ("إب", "بن"), ("تهامة", "مانجو")])
    ]
    rows[1].truth[22, 4] = True  # known omission, pooled only in first stratum
    result = ev.evaluate([TRAIN], rows, ev.RGBBaseline(), label, buffer_m=10)
    assert result["target"] == target and result["label_ar"] == label
    assert result["checkpoint_sha256"] is None
    a, b = result["groups"]
    assert a["examples"] == a["fields"] == a["scenes"] == 2
    assert a["field_pixels"] == 2 * 64 * 89 and a["all_pixels"] == 2 * 49 * 89
    assert a["coverage"] == 49 / 64
    pixels = int(rows[0].truth.sum())
    assert a["all_refined_iou"] == pytest.approx(2 * pixels / (2 * pixels + 1))
    assert b["all_refined_iou"] == 1 and b["examples"] == 1


def test_rgb_crowns_map_pixel_centers_north_up_and_exclude_missing():
    pytest.importorskip("scipy.ndimage")
    row = _rgb_scene("tree", "تهامة", "مانجو", "7")
    centers = ev.detect_crowns(ev.RGBBaseline(), row)
    # North-up scene, 2m east and 1m south per pixel, coordinates at centers.
    truth = [(131, 225.5), (193, 218.5)]
    assert ev.evaluate_tree_centers(truth, centers, tolerance_m=0)["f1"] == 1
    row.valid[:, 30:] = False
    assert ev.detect_crowns(ev.RGBBaseline(), row) == truth[:1]
    row.valid[:] = False
    with pytest.raises(ValueError, match="no valid"):
        ev.detect_crowns(ev.RGBBaseline(), row)


def test_rgb_baseline_never_guesses_unrecognized_labels():
    with pytest.raises(ValueError, match="unknown target"):
        ev.inspect_field(ev.RGBBaseline(), example().image, "جسم مجهول")


def test_rgb_shape_cannot_depend_on_ineligible_pixels():
    pytest.importorskip("scipy.ndimage")
    rgb = np.zeros((20, 20, 3), dtype=np.uint8)
    valid = np.zeros((20, 20), dtype=bool)
    valid[6:9, :3] = True
    rgb[valid, 1] = 180
    row = ev.Example(
        ev.Site("f", "s", (0, 0, 20, 20)),
        "إب",
        "بن",
        Image.fromarray(rgb),
        np.ones_like(valid),
        valid,
        valid,
    )
    baseline = ev.RGBBaseline()
    assert ev.detect_crowns(baseline, row) == [(1.5, 12.5)]
    rgb[6:9, :, 1] = 180
    assert ev.detect_crowns(baseline, replace(row, image=Image.fromarray(rgb))) == [(1.5, 12.5)]


@pytest.mark.parametrize("attr", ["field_id", "scene_id"])
def test_invisible_site(attr):
    with pytest.raises(ValueError):
        ev.check_holdout([TRAIN], [replace(TEST, **{attr: getattr(TRAIN, attr) + "\u200b"})], 0)


@pytest.mark.parametrize("location", ["matrix", "row", "sae", "kmeans"])
def test_hidden_feature(location):
    from tools.vis_qualification.encoding_probe import fit_and_score

    other = ev.Site("third", "third", (50, 50, 60, 60))
    x = np.ma.array([[1.0, 0.0], [0.0, 1.0], [1.0, 1.0]], mask=False)
    x.mask[2, 0] = True
    if location in ("matrix", "row"):
        with pytest.raises(ValueError, match="masked"):
            fit_and_score(
                [TRAIN, other],
                [TEST],
                x if location == "matrix" else list(x),
                ["a", "b", "a"],
                buffer_m=0,
                width=2,
                k=1,
                seed=0,
            )
    else:
        a = ev.Encoding(TRAIN, "a", (0.0, 0.0), (0.0, 0.0))
        with pytest.raises(ValueError, match="masked"):
            ev.compare_encodings([a], [replace(a, site=TEST, **{location: x[2]})], buffer_m=0)
