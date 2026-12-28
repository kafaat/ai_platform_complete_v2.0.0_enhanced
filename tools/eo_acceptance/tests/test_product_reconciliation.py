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
    # Two processings of one capture, and an answer that does not say which of them it is.
    report = stac.reconcile(catalogue(item(NAME), item(SPLIT)), catalogue(cog()))
    assert {(r["status"], r["reason"]) for r in report["products"]} == {
        ("AMBIGUOUS", "SEVERAL_CANDIDATES")
    }
    assert report["all_matched"] is False
    # The unnamed one is not enough when its own counterpart answers by name.
    report = stac.reconcile(catalogue(item(NAME), cog()), catalogue(item(NAME)))
    assert {r["status"] for r in report["products"]} == {"AMBIGUOUS"}


def test_unnamed_items_of_neighbouring_orbits_are_different_products():
    assert only(cog(), cog())[0] == "MATCHED"
    assert only(cog(), cog(**{"sat:relative_orbit": 106})) == ("ABSENT", "NO_SUCH_PRODUCT")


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


def test_a_catalogue_with_one_product_more_or_none_at_all_does_not_pass():
    one, two = catalogue(item(NAME)), catalogue(item(NAME), item(NEXT_TILE))
    more, fewer = stac.compare(one, two), stac.compare(two, one)
    assert more["products"]["all_matched"] and len(more["new_only"]) == 1
    assert len(fewer["old_only"]) == 1
    empty = stac.compare({}, {})
    assert empty["products"]["all_matched"] is False
    assert not any(report["correctness_pass"] for report in (more, fewer, empty))


@pytest.mark.parametrize("status", ["UNRESOLVED", "ABSENT", "AMBIGUOUS"])
def test_a_product_without_its_match_never_passes(monkeypatch, status):
    """The same keys and the same metadata on both sides, and still not known to be the same."""
    one = catalogue(item(NAME))
    if status == "UNRESOLVED":
        one[("c", "nameless")] = {**item("nameless"), "id": "nameless", "properties": {}}
        assert stac.reconcile(one, one)["counts"] == {"MATCHED": 1, "UNRESOLVED": 1}
    else:
        verdict = {"products": [], "counts": {status: 1}, "all_matched": False}
        monkeypatch.setattr(stac, "reconcile", lambda old, new: verdict)
    assert not stac.compare(one, copy.deepcopy(one))["correctness_pass"]


FOLDER = "/eodata/Sentinel-2/MSI/L2A/2026/10/08/" + NAME + ".SAFE"
UUID = "ac7fcc79-02d6-4ee5-9375-8ab3c5c403b4"


def cdse(swap=("", ""), **properties):
    """An item as the Copernicus catalogue writes it; ``swap`` alters its file addresses."""
    granule = "GRANULE/L2A_T38PMA_A058991_20261008T074434/IMG_DATA/R10m/T38PMA_20261008T074431_B04_10m.jp2"
    nodes = "".join(f"/Nodes({part})" for part in (NAME + ".SAFE", *granule.split("/")))
    https = f"https://download.dataspace.copernicus.eu/odata/v1/Products({UUID}){nodes}/$value"
    given = {
        "platform": "sentinel-2a",
        "product:type": "S2MSI2A",
        "processing:version": "05.13",
        "processing:datetime": "2026-10-08T10:59:06.000000Z",
        "sat:relative_orbit": 49,
        "sat:absolute_orbit": 58991,
        "grid:code": "MGRS-38PMA",
    }
    found = item(NAME, **(given | properties))
    asset = {
        "href": f"s3:/{FOLDER}/{granule}".replace(*swap),
        "alternate": {"https": {"href": https.replace(*swap)}},
    }
    return {**found, "assets": {"B04_10m": asset}}


def odata(**changed):
    return {
        "Id": UUID,
        "Name": NAME + ".SAFE",
        "S3Path": FOLDER,
        "ContentDate": {"Start": "2026-10-08T07:44:31.024000Z"},
        **changed,
    }


def test_an_asset_that_is_not_named_after_a_band_says_nothing_about_its_file():
    renamed = cdse()
    renamed["assets"] = {"red": renamed["assets"]["B04_10m"]}
    assert only(renamed, item(NAME)) == ("MATCHED", "SAME_PRODUCT_NAME")


def test_an_item_whose_files_and_properties_agree_with_its_name_is_matched():
    assert only(cdse(), item(NAME))[0] == only(item(NAME), cdse())[0] == "MATCHED"
    assert only(cdse(), cdse()) == ("MATCHED", "SAME_PRODUCT_NAME")


@pytest.mark.parametrize(
    "said",
    [
        {"processing:version": "05.14"},
        {"processing:datetime": "2026-11-20T03:15:00Z"},
        {"product:type": "S2MSI1C"},
        {"sat:absolute_orbit": 58992},
        {"swap": (NAME, NEXT_TILE)},
        {"swap": (NAME, REPROCESSED)},
        {"swap": ("L2A/2026/10/08", "L2A/2026/10/09")},
        {"swap": ("/MSI/L2A/", "/MSI/L1C/")},
        {"swap": ("L2A_T38PMA_A", "L2A_T38PKB_A")},
        {"swap": ("_A058991_", "_A000001_")},
        {"swap": ("T38PMA_20261008T074431_B04", "T38PMA_20261009T074431_B04")},
        {"swap": ("_B04_10m.jp2", "_B08_10m.jp2")},
        {"swap": ("_B04_10m.jp2", "_B04_20m.jp2")},
    ],
)
def test_files_or_properties_of_another_product_prove_nothing(said):
    assert only(cdse(**said), item(NAME)) == ("UNRESOLVED", "IDENTITY_CONTRADICTORY")
    assert only(item(NAME), cdse(**said)) == ("UNRESOLVED", "CANDIDATE_WITHOUT_IDENTITY")


def test_the_file_catalogue_and_the_item_catalogue_name_the_same_product():
    record = stac.odata_item(odata())
    assert only(record, cdse()) == ("MATCHED", "SAME_PRODUCT_NAME")
    shifted = {"Start": "2026-10-08T10:44:31.024000+03:00"}
    assert only(stac.odata_item(odata(ContentDate=shifted)), cdse())[0] == "MATCHED"


@pytest.mark.parametrize(
    ("changed", "reason"),
    [
        ({"Id": UUID.replace("ac7f", "ac7e")}, "IDENTITY_DISAGREES"),
        # Below the second: the same name, another start of the capture.
        ({"ContentDate": {"Start": "2026-10-08T07:44:31.999000Z"}}, "IDENTITY_DISAGREES"),
        ({"S3Path": FOLDER.replace(NAME, NEXT_TILE)}, "IDENTITY_CONTRADICTORY"),
        ({"S3Path": FOLDER.replace("10/08", "10/09")}, "IDENTITY_CONTRADICTORY"),
        ({"ContentDate": {"Start": "2026-10-09T07:44:31.024Z"}}, "IDENTITY_CONTRADICTORY"),
    ],
)
def test_a_file_record_that_disagrees_is_not_matched(changed, reason):
    assert only(stac.odata_item(odata(**changed)), cdse()) == ("UNRESOLVED", reason)


def test_the_same_name_on_another_revolution_is_not_matched():
    other = cdse(**{"swap": ("_A058991_", "_A000001_"), "sat:absolute_orbit": 1})
    assert only(other, item(NAME))[0] == "MATCHED"
    assert only(other, cdse()) == ("UNRESOLVED", "IDENTITY_DISAGREES")


def test_a_file_record_without_its_parts_is_unresolved_and_not_an_error():
    for odd in ({}, {"Name": None, "ContentDate": None, "S3Path": 5, "Id": 7}):
        assert only(stac.odata_item(odd), cdse())[0] == "UNRESOLVED"


def test_two_processings_without_a_name_are_not_the_same_product():
    """Every other part agrees; the stated processing time tells them apart."""
    first = cog(**{"processing:datetime": "2026-10-08T10:59:06Z"})
    assert only(first, item(NAME))[0] == "MATCHED"
    assert only(first, item(SPLIT)) == ("AMBIGUOUS", "ONLY_ANOTHER_PROCESSING")
    assert only(first, item(SPLIT), item(NAME))[0] == "MATCHED"


def test_two_products_that_change_places_between_two_keys_do_not_pass():
    """Each is found, and every key is there; but a key now answers with another product."""
    first, second = ("c", "x"), ("c", "y")
    one, other = item(NAME), item(SPLIT)
    kept = stac.compare({first: one, second: other}, {first: one, second: other})
    moved = stac.compare({first: one, second: other}, {first: other, second: one})
    assert kept["correctness_pass"] and moved["products"]["all_matched"]
    assert not moved["metadata_changed"] and not moved["correctness_pass"]


@pytest.mark.parametrize("part", ["raster:bands", "eo:bands", "file:checksum", "type"])
def test_every_part_of_an_asset_is_compared(part):
    def scene(value):
        return {("c", "x"): {**item(NAME), "assets": {"B04": {part: value}}}}

    assert stac.compare(scene("1"), scene("1"))["correctness_pass"]
    assert not stac.compare(scene("1"), scene("2"))["correctness_pass"]


@pytest.mark.parametrize(
    "invalid",
    [
        NAME.replace("20261008T074431", "20260230T074431"),
        NAME.replace("20261008T105906", "20261008T255906"),
    ],
)
def test_impossible_product_times_cannot_prove_a_match(invalid):
    assert only(item(invalid), item(invalid)) == ("UNRESOLVED", "IDENTITY_CONTRADICTORY")
