from indicator_product_identity import (
    DECLARED_INPUTS,
    ProductIdentity,
    declared_inputs_digest,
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
    digests = [declared_inputs_digest(SimpleNamespace(**each)) for each in said]
    assert digests[0] is None and len(set(digests)) == len(said)
    again = SimpleNamespace(reflectance_offset=0.0, reflectance_scale=0.0001)
    assert declared_inputs_digest(again) == digests[1], "0 and 0.0 are one declaration"
    nothing = SimpleNamespace(**dict.fromkeys(DECLARED_INPUTS))
    assert declared_inputs_digest(nothing) is None
