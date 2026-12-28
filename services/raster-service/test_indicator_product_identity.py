from indicator_product_identity import (
    DECLARED_INPUTS,
    ProductIdentity,
    pixel_inputs_digest,
    plan_multi_indicator_batch,
)


def test_identity_is_stable_and_version_sensitive():
    a = ProductIdentity("t", "g", "s", "NDVI", "1", "m").key()
    b = ProductIdentity("t", "g", "s", "ndvi", "1", "m").key()
    assert a == b
    assert a != ProductIdentity("t", "g", "s", "ndvi", "2", "m").key()


def test_batch_deduplicates_preserving_order():
    plan = plan_multi_indicator_batch(
        tenant_id="t",
        field_geometry_hash="g",
        scene_id="s",
        indicators=["NDVI", "ndmi", "ndvi", ""],
        algorithm_version="1",
        qa_mask_version="m",
    )
    assert [p.indicator for p in plan] == ["ndvi", "ndmi"]
    assert len({p.key() for p in plan}) == 2


def test_two_declarations_of_the_same_pixels_are_two_products():
    """The claim keeps them apart; one key for both let the second overwrite the first's row."""
    from types import SimpleNamespace

    base = {"reflectance_scale": 0.0001, "reflectance_offset": 0}
    said = [
        {},
        base,
        base | {"reflectance_offset": -0.1},
        base | {"reflectance_scale": 0.0002},
        base | {"pixel_values": "raw_dn"},
        base | {"sun_azimuth_deg": 0},
        base | {"sun_azimuth_deg": 120},
        base | {"sun_altitude_deg": 120},
    ]
    digests = [pixel_inputs_digest(SimpleNamespace(**each)) for each in said]
    assert digests[0] is None and len(set(digests)) == len(said)
    again = SimpleNamespace(reflectance_offset=0.0, reflectance_scale=0.0001)
    assert pixel_inputs_digest(again) == digests[1], "0 and 0.0 are one declaration"
    nothing = SimpleNamespace(**dict.fromkeys(DECLARED_INPUTS))
    assert pixel_inputs_digest(nothing) is None


def _applied(roles, *pairs):
    """``meta["optical_calibration"]``: the bands are numbered as the file has them."""
    return {
        "roles": roles,
        "bands": {
            str(n): {"dtype": "uint16", "scale": scale, "offset": offset}
            for n, (scale, offset) in enumerate(pairs, 1)
        },
    }


def test_the_calibration_really_applied_is_the_product_whoever_said_it():
    from types import SimpleNamespace

    silent = SimpleNamespace()
    loud = SimpleNamespace(reflectance_scale=0.0001, reflectance_offset=0.0)
    ndvi = {"red": 1, "nir": 2}
    dn, moved = (0.0001, 0.0), (0.0001, -0.1)

    tagged = pixel_inputs_digest(silent, _applied(ndvi, dn, dn))
    assert tagged == pixel_inputs_digest(loud, _applied(ndvi, dn, dn))
    # The same calibration of the same roles, in a file that orders its bands otherwise.
    assert tagged == pixel_inputs_digest(silent, _applied({"red": 2, "nir": 1}, dn, dn))
    # A band read beside them, calibrated as they are, does not make another product.
    assert tagged == pixel_inputs_digest(silent, _applied(ndvi | {"swir1": 3}, dn, dn, dn))
    others = [
        pixel_inputs_digest(silent, _applied(ndvi, moved, moved)),
        pixel_inputs_digest(silent, _applied(ndvi, dn, moved)),
        pixel_inputs_digest(silent, _applied(ndvi, moved, dn)),
        pixel_inputs_digest(SimpleNamespace(pixel_values="raw_dn"), _applied(ndvi, dn, dn)),
        pixel_inputs_digest(SimpleNamespace(sun_azimuth_deg=120), _applied(ndvi, dn, dn)),
    ]
    assert len({tagged, *others}) == 6 and None not in others
    # Pixels taken as they are: said or not, one product, and not the key of a release that did not
    # know its calibration (that row may be the wrong product which this one corrects).
    as_is = _applied(ndvi, (1.0, 0.0), (1.0, 0.0))
    said = SimpleNamespace(reflectance_scale=1, reflectance_offset=0)
    assert pixel_inputs_digest(silent, as_is) == pixel_inputs_digest(said, as_is)
    assert pixel_inputs_digest(silent, as_is) not in {None, tagged, *others}
