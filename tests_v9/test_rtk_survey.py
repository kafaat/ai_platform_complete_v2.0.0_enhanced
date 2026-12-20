"""اختبار إدخال نقاط مسح RTK المحفوظة لتسوية الأراضي (Farmland wave 3) — نقيّ، بلا شبكة/قاعدة.

يثبت: كلّ سبب رفض مُسمّى · رفض الوحدات غير المتريّة بلا تحويل صريح · وسم القيم الشاذّة
دون إسقاطها · IDW يعيد مستوىً تحليليّاً داخل الغلاف ويترك الخلايا خارج نصف القطر None
(لا 0) · استقلال البصمة عن الترتيب · الإدخال الفارغ/غير الكافي.
"""

from __future__ import annotations

import json
import random

import pytest
from api.earthworks import (
    EarthworksInputError,
    FieldBoundary,
    TargetPlane,
    compute_earthworks_from_rtk,
)

from shared.precision_agriculture.rtk_survey import (
    DEFAULT_MAX_HORIZONTAL_ACCURACY_M,
    DEFAULT_MAX_VERTICAL_ACCURACY_M,
    US_SURVEY_FOOT_M,
    FileError,
    Reason,
    SurveyValidationConfig,
    classify_crs,
    digest_points,
    grid_idw,
    import_survey_file,
    normalize_crs,
    parse_csv,
    validate_survey,
)

pytestmark = pytest.mark.unit

HEADER = (
    "point_id,x,y,z,crs,fix_type,horizontal_accuracy_m,vertical_accuracy_m,"
    "observed_at,antenna_height_m,base_station_id,vertical_datum"
)
TS = "2026-11-20T08:00:00+03:00"


def _row(
    pid="P1",
    x=500000.0,
    y=1700000.0,
    z=1500.0,
    crs="EPSG:32638",
    fix="rtk_fixed",
    h=0.01,
    v=0.015,
    ts=TS,
    ant="1.8",
    base="BASE-A",
    datum="EGM2008",
) -> str:
    return f"{pid},{x},{y},{z},{crs},{fix},{h},{v},{ts},{ant},{base},{datum}"


def _plane(x: float, y: float) -> float:
    return 1500.0 + 0.004 * (x - 500000.0) - 0.002 * (y - 1700000.0)


def _lattice_rows(n: int = 6, step: float = 5.0, **over) -> list[str]:
    rows = []
    for i in range(n):
        for j in range(n):
            x, y = 500000.0 + i * step, 1700000.0 + j * step
            rows.append(_row(pid=f"L{i}_{j}", x=x, y=y, z=_plane(x, y), **over))
    return rows


def _csv(rows: list[str], header: str = HEADER, meta: str = "") -> str:
    return meta + header + "\n" + "\n".join(rows) + "\n"


def _import(text: str, config: SurveyValidationConfig | None = None, **kw):
    return import_survey_file(text, "csv", config=config, **kw)


def _codes_for(result, pid: str) -> set:
    return {c for r in result.rejected if r.point_id == pid for c in r.codes}


# ─── happy path ──────────────────────────────────────────────────────────────


def test_clean_lattice_is_fully_accepted_and_frozen():
    res = _import(_csv(_lattice_rows()))
    assert res.ok, res.file_issues
    assert res.summary.accepted_count == 36 and res.rejected == ()
    assert res.crs == "EPSG:32638" and res.vertical_datum == "EGM2008"
    assert res.base_station_ids == ("BASE-A",)
    assert res.outliers == () and res.summary.outlier_check == "done"
    p = res.accepted[0]
    assert p.observed_at == "2026-11-20T05:00:00+00:00"  # normalised to UTC, still aware
    assert p.antenna_height_m == 1.8
    with pytest.raises(AttributeError):
        p.z = 0.0  # type: ignore[misc]
    with pytest.raises(AttributeError):
        res.digest = "x"  # type: ignore[misc]
    json.dumps(res.to_dict())  # plain data


def test_defaults_are_the_documented_conservative_values():
    cfg = SurveyValidationConfig()
    assert DEFAULT_MAX_HORIZONTAL_ACCURACY_M == cfg.max_horizontal_accuracy_m == 0.02
    assert DEFAULT_MAX_VERTICAL_ACCURACY_M == cfg.max_vertical_accuracy_m == 0.03
    assert cfg.allowed_fix_types == frozenset({"rtk_fixed"})


# ─── per-point rejection reasons ─────────────────────────────────────────────


def _one_bad(bad_row: str, config: SurveyValidationConfig | None = None):
    return _import(_csv([*_lattice_rows(), bad_row]), config)


@pytest.mark.parametrize(
    ("kwargs", "reason"),
    [
        ({"fix": "rtk_float"}, Reason.FIX_TYPE_NOT_ALLOWED),
        ({"fix": "dgps", "base": ""}, Reason.FIX_TYPE_NOT_ALLOWED),
        ({"fix": "autonomous", "base": ""}, Reason.FIX_TYPE_NOT_ALLOWED),
        ({"fix": "ppp_magic"}, Reason.UNKNOWN_FIX_TYPE),
        ({"h": 0.05}, Reason.HORIZONTAL_ACCURACY_EXCEEDED),
        ({"v": 0.04}, Reason.VERTICAL_ACCURACY_EXCEEDED),
        ({"h": -0.01}, Reason.INVALID_VALUE),
        ({"ts": "2026-11-20T08:00:00"}, Reason.NAIVE_TIMESTAMP),
        ({"ts": "yesterday"}, Reason.INVALID_TIMESTAMP),
        ({"ts": ""}, Reason.MISSING_FIELD),
        ({"crs": "EPSG:4326"}, Reason.CRS_NOT_PROJECTED_METRIC),
        ({"crs": "EPSG:3857"}, Reason.CRS_NOT_PROJECTED_METRIC),
        ({"crs": "EPSG:99999"}, Reason.CRS_UNKNOWN),
        ({"crs": "EPSG:32637"}, Reason.CRS_MISMATCH),
        ({"datum": ""}, Reason.VERTICAL_DATUM_MISSING),
        ({"datum": "YEMEN_LOCAL"}, Reason.VERTICAL_DATUM_MISMATCH),
        ({"base": ""}, Reason.BASE_STATION_MISSING),
        ({"base": "BASE-B"}, Reason.BASE_STATION_MISMATCH),
        ({"z": "abc"}, Reason.INVALID_NUMBER),
        ({"z": "nan"}, Reason.INVALID_NUMBER),
        ({"z": ""}, Reason.MISSING_FIELD),
        ({"pid": ""}, Reason.MISSING_FIELD),
    ],
)
def test_each_named_rejection_reason(kwargs, reason):
    """The bad row is rejected with the named reason; the 36 good rows survive.

    CRS/datum/base mismatches are judged against an explicit expected value so the
    majority is never used as a silent tie-breaker.
    """
    cfg = SurveyValidationConfig(
        expected_crs="EPSG:32638",
        expected_vertical_datum="EGM2008",
        expected_base_station_id="BASE-A",
    )
    bad = _row(pid=kwargs.pop("pid", "BAD"), x=500100.0, y=1700100.0, **kwargs)
    res = _one_bad(bad, cfg)
    assert res.summary.accepted_count == 36
    assert len(res.rejected) == 1
    assert reason in res.rejected[0].codes, res.rejected[0].reasons
    assert res.summary.reason_counts and res.ok


def test_rejection_carries_every_reason_not_just_the_first():
    res = _one_bad(_row(pid="BAD", x=500100.0, fix="rtk_float", h=0.5, v=0.5, ts="x"))
    assert {
        Reason.FIX_TYPE_NOT_ALLOWED,
        Reason.HORIZONTAL_ACCURACY_EXCEEDED,
        Reason.VERTICAL_ACCURACY_EXCEEDED,
        Reason.INVALID_TIMESTAMP,
    } <= _codes_for(res, "BAD")


def test_fix_type_allow_list_and_thresholds_are_configurable():
    bad = _row(pid="FLOAT", x=500100.0, fix="RTK Float", h=0.04, v=0.05)
    assert Reason.FIX_TYPE_NOT_ALLOWED in _codes_for(_one_bad(bad), "FLOAT")
    cfg = SurveyValidationConfig(
        allowed_fix_types=frozenset({"rtk_fixed", "rtk_float"}),
        max_horizontal_accuracy_m=0.05,
        max_vertical_accuracy_m=0.06,
    )
    res = _one_bad(bad, cfg)
    assert res.rejected == () and res.summary.fix_type_counts == (
        ("rtk_fixed", 36),
        ("rtk_float", 1),
    )
    with pytest.raises(ValueError):
        SurveyValidationConfig(allowed_fix_types=frozenset({"fixed"}))


def test_dgps_without_base_station_is_not_a_base_station_failure():
    cfg = SurveyValidationConfig(allowed_fix_types=frozenset({"rtk_fixed", "dgps"}))
    res = _one_bad(_row(pid="DG", x=500100.0, fix="dgps", base=""), cfg)
    assert res.rejected == ()


def test_duplicate_ids_reject_every_twin():
    rows = _lattice_rows()
    rows.append(_row(pid="L0_0", x=500100.0, y=1700100.0))
    res = _import(_csv(rows))
    dups = [r for r in res.rejected if Reason.DUPLICATE_POINT_ID in r.codes]
    assert len(dups) == 2 and {r.point_id for r in dups} == {"L0_0"}
    assert "L0_0" not in {p.point_id for p in res.accepted}


def test_duplicate_id_with_a_rejected_twin_still_rejects_the_valid_one():
    rows = _lattice_rows()
    rows.append(_row(pid="L0_0", x=500100.0, y=1700100.0, h=9.0))
    res = _import(_csv(rows))
    assert "L0_0" not in {p.point_id for p in res.accepted}


def test_coincident_points_are_rejected_all_members():
    rows = _lattice_rows()
    rows.append(_row(pid="TWIN", x=500000.004, y=1700000.003, z=_plane(500000, 1700000)))
    res = _import(_csv(rows))
    assert Reason.COINCIDENT_POINT in _codes_for(res, "TWIN")
    assert Reason.COINCIDENT_POINT in _codes_for(res, "L0_0")
    assert res.summary.accepted_count == 35


def test_mixed_crs_without_reference_rejects_the_set_explicitly():
    rows = _lattice_rows()
    rows.append(_row(pid="OTHER", x=500100.0, crs="EPSG:32639"))
    res = _import(_csv(rows))
    assert not res.ok and res.accepted == ()
    assert FileError.CRS_INCONSISTENT in {i.code for i in res.file_issues}
    assert all(Reason.CRS_MISMATCH in r.codes for r in res.rejected)


def test_mixed_vertical_datum_and_base_station_are_file_level_inconsistencies():
    res = _import(_csv([*_lattice_rows(), _row(pid="D", x=500100.0, datum="EGM96")]))
    assert FileError.VERTICAL_DATUM_INCONSISTENT in {i.code for i in res.file_issues}
    res = _import(_csv([*_lattice_rows(), _row(pid="B", x=500100.0, base="BASE-Z")]))
    assert FileError.BASE_STATION_INCONSISTENT in {i.code for i in res.file_issues}
    multi = SurveyValidationConfig(allow_multiple_base_stations=True)
    res = _import(_csv([*_lattice_rows(), _row(pid="B", x=500100.0, base="BASE-Z")]), multi)
    assert res.ok and res.base_station_ids == ("BASE-A", "BASE-Z")


def test_file_level_declarations_supply_and_police_per_row_values():
    header = (
        "point_id,x,y,z,fix_type,horizontal_accuracy_m,vertical_accuracy_m,observed_at,"
        "base_station_id"
    )
    meta = "# crs: urn:ogc:def:crs:EPSG::32638\n# vertical_datum: EGM2008\n"
    rows = [
        f"P{i},{500000 + 5 * i},{1700000 + 3 * (i % 3)},{1500 + 0.01 * i},rtk_fixed,0.01,0.02,"
        f"{TS},BASE-A"
        for i in range(8)
    ]
    res = _import(_csv(rows, header=header, meta=meta))
    assert res.ok and res.crs == "EPSG:32638" and res.vertical_datum == "EGM2008"
    # a crs column that contradicts the file declaration is a mismatch, not an override
    header2 = header + ",crs"
    rows2 = [r + ",EPSG:32638" for r in rows] + [
        f"Q,500100,1700100,1500,rtk_fixed,0.01,0.02,{TS},BASE-A,EPSG:32639"
    ]
    res2 = _import(_csv(rows2, header=header2, meta=meta))
    assert Reason.CRS_MISMATCH in _codes_for(res2, "Q")


def test_missing_required_columns_is_a_file_error():
    header = "point_id,x,y,z,crs,fix_type,observed_at,base_station_id,vertical_datum"
    res = _import(_csv(["P1,1,2,3,EPSG:32638,rtk_fixed," + TS + ",B,EGM2008"], header=header))
    assert not res.ok
    issue = next(i for i in res.file_issues if i.code is FileError.MISSING_REQUIRED_COLUMNS)
    assert "horizontal_accuracy_m" in issue.detail and "vertical_accuracy_m" in issue.detail


def test_antenna_phase_centre_mode_subtracts_height_and_requires_it():
    cfg = SurveyValidationConfig(z_is_antenna_phase_center=True)
    res = _one_bad(_row(pid="NOANT", x=500100.0, ant=""), cfg)
    assert Reason.ANTENNA_HEIGHT_MISSING in _codes_for(res, "NOANT")
    p = next(p for p in res.accepted if p.point_id == "L0_0")
    assert p.z == pytest.approx(1500.0 - 1.8)


# ─── units ───────────────────────────────────────────────────────────────────


def test_non_metre_vertical_units_refused_without_explicit_conversion():
    header = HEADER.replace(",z,", ",z [ft],")
    res = _import(_csv(_lattice_rows(), header=header))
    assert not res.ok and res.accepted == ()
    assert FileError.UNSUPPORTED_UNITS in {i.code for i in res.file_issues}


def test_explicit_conversion_is_applied_only_when_given():
    header = HEADER.replace(",z,", ",z (us_ft),")
    rows = [_row(pid=f"P{i}", x=500000 + 5 * i, z=4921.26) for i in range(5)]
    res = _import(_csv(rows, header=header), unit_conversions={"us_ft": US_SURVEY_FOOT_M})
    assert res.ok
    assert res.accepted[0].z == pytest.approx(4921.26 * 1200 / 3937)


def test_file_level_units_declaration_is_refused_and_horizontal_never_converted():
    res = _import(_csv(_lattice_rows(), meta="# units: ft\n"), unit_conversions={"ft": 0.3048})
    codes = {i.code for i in res.file_issues}
    # x/y cannot be converted (CRS metres), *_m columns conflict with the declaration
    assert FileError.UNSUPPORTED_UNITS in codes and FileError.UNIT_CONFLICT in codes
    assert not res.ok


def test_metre_annotation_is_accepted():
    header = HEADER.replace(",z,", ",z [m],")
    assert _import(_csv(_lattice_rows(), header=header)).ok


def test_unit_conflict_on_metre_named_column():
    header = HEADER.replace("vertical_accuracy_m", "vertical_accuracy_m [cm]")
    res = _import(_csv(_lattice_rows(), header=header), unit_conversions={"cm": 0.01})
    assert FileError.UNIT_CONFLICT in {i.code for i in res.file_issues}


# Review finding: only the exact key ``units`` was read, so ``unit: ft`` or
# ``z_units: ft`` let feet through as metres (3.28× elevation error). Every key that
# names a unit is now a declaration, and one that is not understood fails closed.
@pytest.mark.parametrize(
    "meta",
    [
        "# unit: ft\n",
        "# Units: feet\n",
        "# linear_units: US survey foot\n",
        "# length-unit: ft\n",
        "# z_units: ft\n",
        "# Vertical Unit: ft\n",
        "# zunits: ft\n",
        "# elevation_uom: ft\n",
    ],
)
def test_any_unit_declaring_metadata_key_is_routed_through_the_unit_check(meta):
    res = _import(_csv(_lattice_rows(), meta=meta))
    assert not res.ok and res.accepted == ()
    assert FileError.UNSUPPORTED_UNITS in {i.code for i in res.file_issues}


def test_z_units_declaration_converts_only_z_with_an_explicit_factor():
    rows = [_row(pid=f"P{i}", x=500000 + 5 * i, z=4921.26) for i in range(5)]
    res = _import(
        _csv(rows, meta="# z_units: us_ft\n"), unit_conversions={"us_ft": US_SURVEY_FOOT_M}
    )
    assert res.ok, res.file_issues
    assert res.accepted[0].z == pytest.approx(4921.26 * 1200 / 3937)
    assert res.accepted[0].x == 500000.0  # horizontal untouched


def test_unit_declarations_specific_beats_general_and_equal_rank_conflicts():
    # field-specific z_units beats the general declaration (fails here: z in ft)
    res = _import(_csv(_lattice_rows(), meta="# units: m\n# z_units: ft\n"))
    assert FileError.UNSUPPORTED_UNITS in {i.code for i in res.file_issues}
    assert _import(_csv(_lattice_rows(), meta="# units: ft\n# units_z: m\n")).ok is False
    # two general declarations that disagree are a conflict, not a silent pick
    res = _import(_csv(_lattice_rows(), meta="# unit: m\n# units: ft\n"))
    assert FileError.UNIT_CONFLICT in {i.code for i in res.file_issues}
    # metres stated any way is fine
    assert _import(_csv(_lattice_rows(), meta="# unit: metres\n# z_units: m\n")).ok


def test_unrecognised_unit_key_fails_closed_unless_it_says_metres():
    res = _import(_csv(_lattice_rows(), meta="# survey_bar_units: ft\n"))
    assert FileError.UNSUPPORTED_UNITS in {i.code for i in res.file_issues}
    assert _import(_csv(_lattice_rows(), meta="# survey_bar_units: m\n")).ok
    assert _import(_csv(_lattice_rows(), meta="# community: Bani Hushaish\n")).ok


def test_unit_suffixed_column_and_per_row_unit_column():
    header = HEADER.replace(",z,", ",z_ft,")
    res = _import(_csv(_lattice_rows(), header=header))
    assert FileError.UNSUPPORTED_UNITS in {i.code for i in res.file_issues}
    assert _import(_csv(_lattice_rows(), header=HEADER.replace(",z,", ",elevation_m,"))).ok
    rows = [r + ",ft" for r in _lattice_rows()]
    res = _import(_csv(rows, header=HEADER + ",units"))
    assert FileError.UNSUPPORTED_UNITS in {i.code for i in res.file_issues}
    assert _import(_csv([r + ",m" for r in _lattice_rows()], header=HEADER + ",units")).ok


def test_source_row_is_the_one_based_physical_csv_line():
    # review finding: it was the 0-based line index, and a quoted multi-line cell
    # shifted every later row. Lines: 1-3 metadata, 4 header, 5.. records.
    meta = "# crs: EPSG:32638\n# vertical_datum: EGM2008\n# base_station_id: BASE-A\n"
    rows = [_row(pid=f"P{i}", x=500000 + 5 * i, y=1700000 + 3 * (i % 2)) for i in range(4)]
    rows[1] = rows[1].replace("BASE-A", '"BASE-A\nsecond line"')  # 2 physical lines
    text = _csv([*rows, "BAD,1,2"], meta=meta)
    res = _import(text)
    lines = text.splitlines()
    by_id = {p.point_id: p.source_row for p in res.accepted}
    by_id.update({r.point_id: r.source_row for r in res.rejected})
    assert by_id == {"P0": 5, "P1": 6, "P2": 8, "P3": 9, "BAD": 10}
    assert lines[by_id["P3"] - 1].startswith("P3,") and lines[9].startswith("BAD,")


def test_geojson_source_row_is_the_feature_index():
    feats = [_feature(f"G{i}", 500000 + 5 * i, 1700000 + 4 * (i % 2), 1500) for i in range(4)]
    res = import_survey_file(_fc(feats), "geojson")
    assert {p.point_id: p.source_row for p in res.accepted} == {f"G{i}": i for i in range(4)}


# ─── GeoJSON ─────────────────────────────────────────────────────────────────


def _feature(pid, x, y, z, **props):
    base = {
        "point_id": pid,
        "fix_type": "rtk_fixed",
        "horizontal_accuracy_m": 0.01,
        "vertical_accuracy_m": 0.02,
        "observed_at": "2026-11-20T05:00:00Z",
        "base_station_id": "BASE-A",
    }
    base.update(props)
    return {
        "type": "Feature",
        "geometry": {"type": "Point", "coordinates": [x, y, z]},
        "properties": base,
    }


def _fc(features, crs="EPSG:32638", **members):
    fc = {"type": "FeatureCollection", "features": features, "vertical_datum": "EGM2008"}
    if crs is not None:
        fc["crs"] = {"type": "name", "properties": {"name": crs}}
    fc.update(members)
    return fc


def test_geojson_point_collection_parses_and_validates():
    feats = [
        _feature(f"G{i}", 500000 + 5 * i, 1700000 + 4 * (i % 2), 1500 + 0.01 * i) for i in range(6)
    ]
    feats.append(
        {"type": "Feature", "geometry": {"type": "LineString", "coordinates": []}, "properties": {}}
    )
    res = import_survey_file(json.dumps(_fc(feats)), "geojson")
    assert res.summary.accepted_count == 6
    assert Reason.GEOMETRY_NOT_POINT in res.rejected[0].codes
    assert res.accepted[0].observed_at == "2026-11-20T05:00:00+00:00"


def test_geojson_without_crs_member_is_wgs84_and_rejected():
    feats = [_feature(f"G{i}", 44.2 + i * 1e-4, 15.3, 2200.0) for i in range(4)]
    res = import_survey_file(_fc(feats, crs=None), "geojson")
    assert res.accepted == ()
    assert all(Reason.CRS_NOT_PROJECTED_METRIC in r.codes for r in res.rejected)


def test_geojson_units_member_refused_without_conversion():
    feats = [_feature(f"G{i}", 500000 + 5 * i, 1700000, 1500) for i in range(4)]
    res = import_survey_file(_fc(feats, units="ft"), "geojson")
    assert FileError.UNSUPPORTED_UNITS in {i.code for i in res.file_issues}


@pytest.mark.parametrize(
    "members",
    [{"unit": "ft"}, {"z_units": "ft"}, {"linear_units": "US survey foot"}, {"units": 3}],
)
def test_geojson_any_unit_member_is_a_declaration(members):
    feats = [_feature(f"G{i}", 500000 + 5 * i, 1700000 + 4 * (i % 2), 1500) for i in range(6)]
    res = import_survey_file(_fc(feats, **members), "geojson")
    assert not res.ok and res.accepted == ()
    assert FileError.UNSUPPORTED_UNITS in {i.code for i in res.file_issues}


@pytest.mark.parametrize("props", [{"elevation_ft": 4921.26}, {"units": "ft"}, {"z_unit": "ft"}])
def test_geojson_feature_level_unit_statements_are_refused(props):
    feats = [
        _feature(f"G{i}", 500000 + 5 * i, 1700000 + 4 * (i % 2), 1500, **props) for i in range(6)
    ]
    res = import_survey_file(_fc(feats), "geojson")
    assert not res.ok and res.accepted == ()
    assert FileError.UNSUPPORTED_UNITS in {i.code for i in res.file_issues}


def test_geojson_metre_unit_statements_are_accepted():
    feats = [
        _feature(f"G{i}", 500000 + 5 * i, 1700000 + 4 * (i % 2), 1500, units="m", elevation_m=1500)
        for i in range(6)
    ]
    assert import_survey_file(_fc(feats, z_units="metres"), "geojson").ok


# ─── CRS helpers ─────────────────────────────────────────────────────────────


def test_crs_normalisation_and_classification():
    assert normalize_crs("epsg:32638") == "EPSG:32638"
    assert normalize_crs("http://www.opengis.net/def/crs/EPSG/0/2089") == "EPSG:2089"
    assert normalize_crs(32638) == "EPSG:32638"
    assert classify_crs("EPSG:32638") is None
    assert classify_crs("EPSG:2090") is None
    assert classify_crs("EPSG:4326").code is Reason.CRS_NOT_PROJECTED_METRIC
    assert classify_crs("LOCAL:FARM1").code is Reason.CRS_UNKNOWN
    assert classify_crs("EPSG:20438", extra_projected_metric=["EPSG:20438"]) is None
    # review finding: spacing after EPSG and CRS84 written as URN/URL
    assert normalize_crs("EPSG: 32638") == "EPSG:32638"
    assert normalize_crs("epsg : 32638") == "EPSG:32638"
    for crs84 in (
        "urn:ogc:def:crs:OGC:1.3:CRS84",
        "urn:ogc:def:crs:OGC::CRS84",
        "http://www.opengis.net/def/crs/OGC/1.3/CRS84",
        "OGC:CRS84",
    ):
        assert normalize_crs(crs84) == "OGC:CRS84", crs84
        assert classify_crs(normalize_crs(crs84)).code is Reason.CRS_NOT_PROJECTED_METRIC


def test_geojson_crs84_urn_member_is_rejected_as_geographic():
    feats = [_feature(f"G{i}", 44.2 + i * 1e-4, 15.3, 2200.0) for i in range(4)]
    res = import_survey_file(_fc(feats, crs="urn:ogc:def:crs:OGC:1.3:CRS84"), "geojson")
    assert res.accepted == ()
    assert all(Reason.CRS_NOT_PROJECTED_METRIC in r.codes for r in res.rejected)


# ─── outlier flagging ────────────────────────────────────────────────────────


def test_spike_is_flagged_never_dropped_and_neighbours_are_not():
    rows = []
    for i in range(7):
        for j in range(7):
            x, y = 500000.0 + i * 5, 1700000.0 + j * 5
            z = _plane(x, y) + (0.35 if (i, j) == (3, 3) else 0.0)
            rows.append(_row(pid=f"L{i}_{j}", x=x, y=y, z=z))
    res = _import(_csv(rows))
    assert res.ok
    assert [f.point_id for f in res.outliers] == ["L3_3"]
    flag = res.outliers[0]
    assert flag.residual_m == pytest.approx(0.35, abs=1e-6)
    assert flag.method == "local_plane"
    assert "L3_3" in {p.point_id for p in res.accepted}  # flagged, still accepted
    assert res.summary.flagged_outlier_count == 1


def test_sloped_noisy_survey_has_no_false_flags():
    rng = random.Random(7)
    rows = []
    for i in range(8):
        for j in range(8):
            x = 500000.0 + i * 5 + rng.uniform(-1, 1)
            y = 1700000.0 + j * 5 + rng.uniform(-1, 1)
            rows.append(_row(pid=f"N{i}_{j}", x=x, y=y, z=_plane(x, y) + rng.gauss(0, 0.005)))
    res = _import(_csv(rows))
    assert res.outliers == ()


def test_outlier_check_skipped_is_reported_for_tiny_sets():
    rows = [_row(pid=f"P{i}", x=500000 + 5 * i, y=1700000 + 3 * (i % 2)) for i in range(4)]
    res = _import(_csv(rows))
    assert res.ok and res.summary.outlier_check.startswith("skipped")


# An exactly axis-aligned transect has zero bbox area. The outlier index used to size
# its buckets from that area alone (≈1 mm), so knn walked ~10⁴ full square rings per
# point and validation never returned (review blocker). Run in a child process with
# a hard timeout so a regression fails the test instead of hanging the suite.
_TRANSECT_CHILD = """
import json, sys
from shared.precision_agriculture.rtk_survey import import_survey_file
axis, n = sys.argv[1], int(sys.argv[2])
lines = ["# crs: EPSG:32638", "# vertical_datum: EGM2008", "# base_station_id: B1",
         "point_id,x,y,z,fix_type,horizontal_accuracy_m,vertical_accuracy_m,observed_at"]
for i in range(n):
    x, y = (500000.0 + i, 1700000.0) if axis == "x" else (500000.0, 1700000.0 + i)
    z = 100.0 + 0.002 * i + (0.35 if i == n // 2 else 0.0)
    lines.append(f"T{i:03d},{x},{y},{z},rtk_fixed,0.01,0.02,2026-11-20T08:00:00+03:00")
res = import_survey_file("\\n".join(lines), "csv")
print(json.dumps({"ok": res.ok, "accepted": len(res.accepted),
                  "check": res.summary.outlier_check,
                  "flags": [[f.point_id, f.method] for f in res.outliers]}))
"""


@pytest.mark.parametrize("axis", ["x", "y"])
@pytest.mark.parametrize("n", [7, 12, 200])
def test_axis_aligned_transect_validates_in_bounded_time(axis, n):
    import os
    import pathlib
    import subprocess
    import sys
    import time

    repo = pathlib.Path(__file__).resolve().parents[1]
    started = time.monotonic()
    try:
        proc = subprocess.run(
            [sys.executable, "-c", _TRANSECT_CHILD, axis, str(n)],
            cwd=repo,
            env={**os.environ, "PYTHONPATH": str(repo)},
            capture_output=True,
            encoding="utf-8",
            timeout=30,
            check=False,
        )
    except subprocess.TimeoutExpired:
        pytest.fail(f"{n}-point transect along {axis} did not validate within 30 s")
    elapsed = time.monotonic() - started
    assert proc.returncode == 0, proc.stderr
    out = json.loads(proc.stdout)
    assert out["ok"] and out["accepted"] == n and out["check"] == "done"
    # The collinear neighbourhood cannot fit a plane → local-median fallback, and the
    # spike in the middle is still flagged (never dropped).
    assert out["flags"] == [[f"T{n // 2:03d}", "local_median"]]
    assert elapsed < 20, f"transect took {elapsed:.1f} s"


# ─── digest ──────────────────────────────────────────────────────────────────


def test_digest_is_order_independent_and_content_sensitive():
    rows = _lattice_rows()
    shuffled = rows[:]
    random.Random(3).shuffle(shuffled)
    a, b = _import(_csv(rows)), _import(_csv(shuffled))
    assert a.digest == b.digest and len(a.digest) == 64
    assert a.accepted == b.accepted
    changed = rows[:]
    changed[0] = changed[0].replace(",1500.0,", ",1500.001,")
    assert _import(_csv(changed)).digest != a.digest


def test_digest_points_is_order_independent_on_its_own():
    pts = list(_import(_csv(_lattice_rows())).accepted)
    assert digest_points(reversed(pts)) == digest_points(pts)
    assert digest_points(pts[1:]) != digest_points(pts)


# ─── empty / insufficient ────────────────────────────────────────────────────


@pytest.mark.parametrize("text", ["", "   \n", "# crs: EPSG:32638\n"])
def test_empty_csv_is_a_file_error(text):
    res = _import(text)
    assert not res.ok and res.accepted == () and res.summary.accepted_count == 0
    assert FileError.EMPTY_FILE in {i.code for i in res.file_issues}


def test_header_only_csv_reports_no_points():
    res = _import(HEADER + "\n")
    assert FileError.NO_POINTS in {i.code for i in res.file_issues}


@pytest.mark.parametrize(
    "payload",
    ["", "{not json", {"type": "Feature"}, {"type": "FeatureCollection", "features": []}],
)
def test_empty_or_malformed_geojson(payload):
    res = import_survey_file(payload, "geojson")
    assert not res.ok and res.accepted == ()


def test_insufficient_points_blocks_gridding():
    res = _import(_csv([_row(pid="P1"), _row(pid="P2", x=500010.0)]))
    assert FileError.INSUFFICIENT_POINTS in {i.code for i in res.file_issues}
    assert res.summary.accepted_count == 2
    with pytest.raises(ValueError):
        grid_idw(res, cell_size_m=1.0, search_radius_m=5.0)


def test_unknown_format_is_refused():
    with pytest.raises(ValueError):
        import_survey_file("x", "shp")


def test_parse_csv_semicolon_delimiter():
    text = _csv([r.replace(",", ";") for r in _lattice_rows()], header=HEADER.replace(",", ";"))
    assert len(parse_csv(text).rows) == 36


# ─── IDW gridding ────────────────────────────────────────────────────────────


def _lattice_result(n=11, step=1.0, extra=()):
    rows = []
    for i in range(n):
        for j in range(n):
            x, y = 500000.0 + i * step, 1700000.0 + j * step
            rows.append(_row(pid=f"L{i}_{j}", x=x, y=y, z=_plane(x, y)))
    rows.extend(extra)
    res = _import(_csv(rows))
    assert res.ok, res.file_issues
    return res


def test_idw_reproduces_analytic_plane_inside_hull():
    res = _lattice_result()
    # cell centres sit at lattice-cell centres → 4 symmetric samples within 1.0 m
    grid = grid_idw(res, cell_size_m=1.0, search_radius_m=1.0)
    assert grid["origin_x"] == 500000.0 and grid["origin_y"] == 1700000.0
    assert (grid["rows"], grid["cols"]) == (11, 11)
    for r in range(10):
        for c in range(10):
            cx, cy = 500000.5 + c, 1700000.5 + r
            assert grid["z"][r][c] == pytest.approx(_plane(cx, cy), abs=1e-6)
    assert grid["crs"] == "EPSG:32638" and grid["vertical_datum"] == "EGM2008"
    assert grid["points_digest"] == res.digest and len(grid["digest"]) == 64
    json.dumps(grid)


def test_idw_irregular_samples_stay_within_slope_bound():
    rng = random.Random(11)
    rows = []
    for i in range(15):
        for j in range(15):
            x = 500000.0 + i * 2 + rng.uniform(-0.6, 0.6)
            y = 1700000.0 + j * 2 + rng.uniform(-0.6, 0.6)
            rows.append(_row(pid=f"J{i}_{j}", x=x, y=y, z=_plane(x, y)))
    res = _import(_csv(rows))
    grid = grid_idw(res, cell_size_m=2.0, search_radius_m=3.0)
    # IDW is a convex combination within the radius ⇒ |error| ≤ |∇z| · radius
    bound = (0.004**2 + 0.002**2) ** 0.5 * 3.0
    checked = 0
    for r in range(2, grid["rows"] - 2):
        for c in range(2, grid["cols"] - 2):
            cx = grid["origin_x"] + (c + 0.5) * 2.0
            cy = grid["origin_y"] + (r + 0.5) * 2.0
            assert abs(grid["z"][r][c] - _plane(cx, cy)) <= bound
            checked += 1
    assert checked > 50


def test_cells_beyond_search_radius_are_none_not_zero():
    far = [
        _row(pid=f"F{i}", x=500060.0 + i, y=1700000.0 + (i % 2), z=_plane(500060 + i, 1700000))
        for i in range(4)
    ]
    res = _lattice_result(n=4, extra=far)
    grid = grid_idw(res, cell_size_m=1.0, search_radius_m=1.5)
    gap_row = grid["z"][0]
    assert gap_row[30] is None  # 30 m from both clusters
    assert all(v is None for v in gap_row[6:58])
    assert gap_row[0] is not None and gap_row[0] != 0
    assert grid["nodata_cells"] > 0
    assert 0 not in [v for row in grid["z"] for v in row]
    assert grid["nodata_cells"] + grid["filled_cells"] == grid["rows"] * grid["cols"]


def test_grid_is_order_independent():
    rows = [
        _row(pid=f"R{i}", x=500000 + 3.3 * i, y=1700000 + 2.1 * (i % 4), z=1500 + 0.01 * i)
        for i in range(12)
    ]
    shuffled = rows[:]
    random.Random(5).shuffle(shuffled)
    g1 = grid_idw(_import(_csv(rows)), cell_size_m=1.5, search_radius_m=6.0)
    g2 = grid_idw(_import(_csv(shuffled)), cell_size_m=1.5, search_radius_m=6.0)
    assert g1["digest"] == g2["digest"] and g1["z"] == g2["z"]


def test_flagged_outliers_are_only_excluded_when_asked_and_listed():
    rows = []
    for i in range(7):
        for j in range(7):
            x, y = 500000.0 + i * 5, 1700000.0 + j * 5
            rows.append(
                _row(pid=f"L{i}_{j}", x=x, y=y, z=_plane(x, y) + (0.35 if i == j == 3 else 0))
            )
    res = _import(_csv(rows))
    kept = grid_idw(res, cell_size_m=5.0, search_radius_m=6.0)
    dropped = grid_idw(res, cell_size_m=5.0, search_radius_m=6.0, exclude_flagged_outliers=True)
    assert kept["excluded_outlier_ids"] == [] and kept["points_used"] == 49
    assert dropped["excluded_outlier_ids"] == ["L3_3"] and dropped["points_used"] == 48
    assert kept["digest"] != dropped["digest"]


@pytest.mark.parametrize(
    "kwargs",
    [
        {"cell_size_m": 0, "search_radius_m": 1},
        {"cell_size_m": 1, "search_radius_m": -1},
        {"cell_size_m": 1, "search_radius_m": 1, "power": float("nan")},
        {"cell_size_m": 0.0001, "search_radius_m": 1, "max_cells": 1000},
    ],
)
def test_grid_parameter_validation(kwargs):
    with pytest.raises(ValueError):
        grid_idw(_lattice_result(n=4), **kwargs)


def test_validate_survey_accepts_parsed_file_directly():
    parsed = parse_csv(_csv(_lattice_rows(n=3)))
    res = validate_survey(parsed)
    assert res.ok and res.source_format == "csv" and res.summary.total_rows == 9


def _rtk_earthworks_design(*, datum="EGM2008", span=10.0):
    boundary = FieldBoundary(
        [
            (500000.0, 1700000.0),
            (500000.0 + span, 1700000.0),
            (500000.0 + span, 1700000.0 + span),
            (500000.0, 1700000.0 + span),
        ],
        "EPSG:32638",
    )
    plane = TargetPlane(
        reference_x=500000.0,
        reference_y=1700000.0,
        reference_elevation_m=1500.0,
        main_slope_pct=-0.2,
        cross_slope_pct=0.4,
        main_axis_azimuth_deg=0.0,
        crs="EPSG:32638",
        vertical_datum=datum,
    )
    return boundary, plane


def test_rtk_earthworks_preserves_asymmetric_plane_and_provenance():
    survey = _lattice_result()
    boundary, plane = _rtk_earthworks_design()
    grid = grid_idw(survey, cell_size_m=1.0, search_radius_m=1.0)
    result = compute_earthworks_from_rtk(
        survey,
        boundary,
        plane,
        cell_size_m=1.0,
        search_radius_m=1.0,
        on_grade_tolerance_m=1e-6,
    )
    # Non-zero asymmetric slopes catch a reflected or translated grid; the
    # exact same survey and design should yield no work, on all 100 cells.
    assert result["status"] == "complete"
    assert result["on_grade_area_m2"] == pytest.approx(100.0)
    assert result["cut"]["volume_m3"] == 0
    assert result["fill"]["volume_m3"] == 0
    assert result["surface_source"] == f"rtk:idw:{grid['digest']}"
    assert result["surface_accuracy_m"] is None
    provenance = result["rtk_grid_provenance"]
    assert provenance["grid_digest"] == grid["digest"]
    assert provenance["points_digest"] == survey.digest
    assert provenance["origin_corner"] == "north_west"
    assert provenance["row_axis"] == "south"
    assert provenance["grid_accuracy_verified"] is False


def test_rtk_earthworks_missing_surface_cells_withhold_quantities():
    survey = _lattice_result(n=4)
    boundary, plane = _rtk_earthworks_design()
    result = compute_earthworks_from_rtk(
        survey, boundary, plane, cell_size_m=1.0, search_radius_m=1.0
    )
    assert result["status"] == "partial_coverage"
    assert 0 < result["coverage"]["measured_fraction"] < 1
    assert result["coverage"]["unmeasured_area_m2"] > 0
    assert "quantities" not in result
    assert result["quantities_withheld"]["reason"] == "partial_coverage"


def test_rtk_earthworks_rejects_datum_mismatch_before_gridding():
    survey = _lattice_result()
    boundary, plane = _rtk_earthworks_design(datum="local BM-3")
    with pytest.raises(EarthworksInputError, match="vertical datum"):
        compute_earthworks_from_rtk(survey, boundary, plane, cell_size_m=1.0, search_radius_m=1.0)


def test_rtk_earthworks_rejects_intake_only_crs():
    # NAD83 UTM is accepted by RTK intake but not the earthworks allowlist.
    # Do not silently widen the latter on the strength of intake alone.
    survey = _import(_csv(_lattice_rows(crs="EPSG:26915")))
    assert survey.ok
    boundary, plane = _rtk_earthworks_design()
    with pytest.raises(EarthworksInputError, match="verified projected-metric"):
        compute_earthworks_from_rtk(survey, boundary, plane, cell_size_m=1.0, search_radius_m=1.0)


def _check_points(*, datum="EGM2008", first_id="C0", x0=0.5, residual=0.03):
    rows = []
    for i, (dx, dy, dz) in enumerate([(x0, 0.5, residual), (1.5, 1.5, -0.04), (8.5, 6.5, 0)]):
        x, y = 500000 + dx, 1700000 + dy
        rows.append(
            _row(pid=first_id if not i else f"C{i}", x=x, y=y, z=_plane(x, y) + dz, datum=datum)
        )
    return _import(_csv(rows))


def _with_checks(checks, n=11):
    boundary, plane = _rtk_earthworks_design()
    return compute_earthworks_from_rtk(
        _lattice_result(n=n),
        boundary,
        plane,
        cell_size_m=1.0,
        search_radius_m=1.0,
        check_survey=checks,
    )


def test_held_out_vertical_rmse_binds_the_actual_grid_without_conferring_approval():
    r = _with_checks(_check_points())
    evidence = r["vertical_check"]
    assert evidence["evaluated"] == 3
    assert evidence["rmse_m"] == pytest.approx((0.0025 / 3) ** 0.5)
    assert evidence["bias_grid_minus_check_m"] == pytest.approx(0.01 / 3)
    assert evidence["grid_digest"] == r["rtk_grid_provenance"]["grid_digest"]
    assert not r["rtk_grid_provenance"]["grid_accuracy_verified"]
    assert r["surface_accuracy_m"] is None
    changed = _with_checks(_check_points(residual=0.05))
    assert changed["source_digest"] == r["source_digest"]
    assert changed["vertical_check"]["digest"] != evidence["digest"]


def test_partial_vertical_check_reports_missing_cells_and_withholds_overall_rmse():
    r = _with_checks(_check_points(), n=4)
    assert r["vertical_check"]["evaluated"] == 2
    assert r["vertical_check"]["nodata"] == 1
    assert r["vertical_check"]["rmse_m"] is None
    assert "costing_quantity_items" not in r


@pytest.mark.parametrize("bad", [dict(first_id="L0_0"), dict(datum="local"), dict(x0=15)])
def test_vertical_check_refuses_overlap_wrong_datum_and_outside_points(bad):
    with pytest.raises(EarthworksInputError):
        _with_checks(_check_points(**bad))


def test_vertical_check_refuses_renamed_or_near_coincident_training_points():
    checks = _import(_csv([_row(pid=f"C{i}", x=500000 + i + 0.001, y=1700001) for i in range(3)]))
    with pytest.raises(EarthworksInputError):
        _with_checks(checks)
