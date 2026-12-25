"""Which product of one catalogue is which of the other: proven by identity, never by time.

Product names are public Sentinel-2 names; the metadata around them is synthetic.
"""

import copy

import pytest

from tools.eo_acceptance import stac

NAME = "S2A_MSIL2A_20261008T074431_N0513_R049_T38PMA_20261008T105906"
REPROCESSED = "S2A_MSIL2A_20261008T074431_N0514_R049_T38PMA_20261120T031500"
SPLIT = "S2A_MSIL2A_20261008T074431_N0513_R049_T38PMA_20261008T131212"
NEXT_TILE = "S2A_MSIL2A_20261008T074431_N0513_R049_T38PKB_20261008T105906"


def item(name, collection="sentinel-2-l2a", **properties):
    return {
        "id": name,
        "collection": collection,
        "properties": {"datetime": "2026-10-08T07:44:31.024Z", **properties},
    }


def cog(name=None, **changed):
    """An item of a catalogue that names its items its own way (Earth Search does)."""
    described = {
        "platform": "sentinel-2a",
        "s2:product_type": "S2MSI2A",
        "s2:datatake_id": "GS2A_20261008T074431_058749_N05.13",
        "s2:processing_baseline": "05.13",
        "sat:relative_orbit": 49,
        "grid:code": "MGRS-38PMA",
        **({"s2:product_uri": name + ".SAFE"} if name else {}),
        **changed,
    }
    given = {k: v for k, v in described.items() if v is not None}
    return item("S2A_38PMA_20261008_0_L2A", **given)


def catalogue(*items):
    return {(i["collection"], f"{n}/{i['id']}"): i for n, i in enumerate(items)}


def only(old, *new):
    (row,) = stac.reconcile(catalogue(old), catalogue(*new))["products"]
    return row["status"], row["reason"]


def test_the_same_name_is_the_same_product_whatever_the_item_is_called():
    assert only(item(NAME), item(NAME)) == ("MATCHED", "SAME_PRODUCT_NAME")
    assert only(item(NAME), item(NAME + ".SAFE")) == ("MATCHED", "SAME_PRODUCT_NAME")
    assert only(item(NAME), cog(NAME)) == ("MATCHED", "SAME_PRODUCT_NAME")
    assert only(cog(NAME), item(NEXT_TILE), item(NAME))[0] == "MATCHED"


def test_without_a_name_every_part_of_the_identity_must_agree():
    assert only(item(NAME), cog()) == ("MATCHED", "SAME_ACQUISITION_AND_PROCESSING")
    # The datatake identifier states the satellite and the baseline too.
    stated_twice = ("platform", "s2:processing_baseline")
    for key in (
        *stated_twice,
        "s2:product_type",
        "s2:datatake_id",
        "sat:relative_orbit",
        "grid:code",
    ):
        # The capture time still agrees to the millisecond; it proves nothing by itself.
        status, reason = only(item(NAME), cog(**{key: None}))
        if key in stated_twice:
            assert status == "MATCHED"
        else:
            assert (status, reason) == ("UNRESOLVED", "CANDIDATE_WITHOUT_IDENTITY"), key
        status, reason = only(cog(**{key: None}), item(NAME))
        if key not in stated_twice:
            assert (status, reason) == ("UNRESOLVED", "IDENTITY_INCOMPLETE"), key


def test_a_catalogue_that_tells_only_the_time_matches_nothing():
    timed = item("scene-1")
    for answer in (only(timed, item("scene-2")), only(timed, item(NAME)), only(item(NAME), timed)):
        assert answer[0] == "UNRESOLVED"


@pytest.mark.parametrize("other", [REPROCESSED, SPLIT])
def test_another_processing_of_the_same_capture_is_ambiguous(other):
    assert only(item(NAME), item(other)) == ("AMBIGUOUS", "ONLY_ANOTHER_PROCESSING")
    # Beside the product itself it changes nothing.
    assert only(item(NAME), item(other), item(NAME))[0] == "MATCHED"
    # Without the name, which of the two processings is meant cannot be told apart.
    if other == SPLIT:
        assert only(cog(), item(NAME), item(SPLIT)) == ("AMBIGUOUS", "SEVERAL_CANDIDATES")


def test_several_results_for_one_product_are_ambiguous_on_either_side():
    assert only(item(NAME), item(NAME), cog(NAME)) == ("AMBIGUOUS", "SEVERAL_CANDIDATES")
    report = stac.reconcile(catalogue(item(NAME), cog(NAME)), catalogue(item(NAME)))
    assert {r["status"] for r in report["products"]} == {"AMBIGUOUS"}
    assert report["all_matched"] is False


def test_neighbours_in_space_time_orbit_or_satellite_are_not_candidates():
    for near in (
        NEXT_TILE,
        NAME.replace("S2A", "S2C"),
        NAME.replace("MSIL2A", "MSIL1C"),
        NAME.replace("R049", "R106"),
        NAME.replace("20261008T074431", "20261018T074431"),
    ):
        assert only(item(NAME), item(near))[0] in {"ABSENT", "UNRESOLVED"}, near
    assert only(item(NAME), item(NEXT_TILE)) == ("ABSENT", "NO_SUCH_PRODUCT")


@pytest.mark.parametrize(
    "said",
    [
        {"platform": "sentinel-2c"},
        {"grid:code": "MGRS-38PKB"},
        {"sat:relative_orbit": 106},
        {"s2:processing_baseline": "05.14"},
        {"s2:product_uri": NEXT_TILE + ".SAFE"},
        {"datetime": "2026-10-09T07:44:31Z"},
    ],
)
def test_an_item_that_contradicts_its_own_name_proves_nothing(said):
    assert only(item(NAME, **said), item(NAME)) == ("UNRESOLVED", "IDENTITY_CONTRADICTORY")
    assert only(item(NAME), item(NAME, **said)) == ("UNRESOLVED", "CANDIDATE_WITHOUT_IDENTITY")


def test_time_zones_and_text_forms_of_the_same_values_agree():
    said = {
        "datetime": "2026-10-08T10:44:31+03:00",
        "platform": "Sentinel-2A",
        "sat:relative_orbit": "049",
        "s2:processing_baseline": "05.13",
        "grid:code": "MGRS-38PMA",
    }
    assert only(item(NAME, **said), item(NAME))[0] == "MATCHED"
    # A time without a zone, or none, is neither used nor held against the name.
    for unknown in ("2026-10-08T10:44:31", None, 7, "yesterday"):
        assert only(item(NAME, datetime=unknown), item(NAME))[0] == "MATCHED"


def test_a_malformed_item_is_unresolved_and_not_an_error():
    for odd in ({}, {"id": None, "properties": None}, {"id": 5, "properties": {"platform": 2}}):
        report = stac.reconcile({("c", "a"): odd}, catalogue(item(NAME)))
        assert report["products"][0]["status"] == "UNRESOLVED"


def test_the_comparison_reports_products_and_refuses_an_ambiguous_one():
    one = catalogue(item(NAME))
    same = stac.compare(one, copy.deepcopy(one))
    assert same["correctness_pass"] and same["products"]["all_matched"]
    twice = catalogue(item(NAME), cog(NAME))
    report = stac.compare(twice, copy.deepcopy(twice))
    assert report["products"]["counts"] == {"AMBIGUOUS": 2}
    assert not report["correctness_pass"]
