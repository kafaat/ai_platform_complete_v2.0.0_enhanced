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
