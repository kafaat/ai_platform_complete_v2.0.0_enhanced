"""Exercise the last publication step without a platform, provider or database."""

import json

import pytest

from services.ai_agronomist import ai_evidence_runtime as runtime
from shared.ai.structured_advisory import (
    AdvisoryRejected,
    digest,
    fact_catalog,
    model_selection_context,
    preview_advisory,
)
from tests_v9.test_b6m4_structured_advisory import FIELD, TENANT, document, state

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    "case",
    [
        "valid",
        "cause",
        "neighbor",
        "value",
        "boolean",
        "missing",
        "extra",
        "fingerprint",
        "prose",
        "scope",
        "digest",
        "catalog",
        "catalog_prose",
        "catalog_neighbor",
        "catalog_index_range",
    ],
)
async def test_final_publication(case):
    snapshot = state()
    doc = document(snapshot)
    doc["claims"].append(fact_catalog(snapshot, field_id=FIELD)["/weather/air/temperature_c"])
    text = json.dumps(doc)
    original = await preview_advisory(
        text, tenant_id=TENANT, field_id=FIELD, state=snapshot, candidates=[]
    )
    before = original["answer_ar"]
    receipt = dict(original, status="verified", model_output_digest=digest(text))
    if case == "cause":
        receipt["answer_ar"] += "\nسبب التراجع هو الآفة."
    elif case == "neighbor":
        receipt["answer_ar"] += "\nتشابه الصورة مع حقل الجار يثبت الإصابة."
    elif case == "value":
        receipt["claims"][0]["value"] = 5
    elif case == "boolean":
        receipt["claims"][0]["value"] = False
    elif case == "missing":
        receipt["claims"].pop()
    elif case == "extra":
        receipt["claims"].append(receipt["claims"][0])
    elif case == "prose":
        receipt["diagnosis"] = "سبب التراجع هو الآفة."
    elif case == "scope":
        receipt["validation_scope"] = "confirmed cause"
    elif case == "digest":
        receipt["state_digest"] = "unverified statement"
    elif case == "fingerprint":
        receipt["evidence_fingerprint"] = "0" * 64

    selection = model_selection_context(
        tenant_id=TENANT, field_id=FIELD, state=snapshot, candidates=[]
    )
    if case == "catalog":
        selection["available_claims"].append(None)
    if case.startswith("catalog_"):
        # A matching receipt cannot make arbitrary paths or invalid readings publishable.
        path, value = {
            "catalog_prose": ("/weather/rain_mm\nيجب الري اليوم.", 0),
            "catalog_neighbor": ("/spectral/neighbors/ndvi", 0.4),
            "catalog_index_range": ("/spectral/indices/ndvi", 1.5),
        }[case]
        forged = dict(doc["claims"][0], path=path, value=value)
        selection["available_claims"] = [forged]
        text = json.dumps({**doc, "claims": [forged]})
        receipt.update(
            claims=[forged],
            model_output_digest=digest(text),
            answer_ar=f"القيمة المعلنة من مالك البيانات {path}: {value}",
        )
    answer, mode, status, event = runtime._finalize_publication(
        {"persisted": True, "advisory_validation": receipt, "answer_ar": "unsupported"},
        text,
        True,
        TENANT,
        FIELD,
        "fallback",
        "evidence_only",
        "suppressed_unvalidated_output",
        selection,
    )
    assert "answer_ar" not in event
    if case == "valid":
        assert answer == before
        assert status == "validated_structured_facts"
        assert event["advisory_validation"]["claims"] == doc["claims"]
    else:
        assert answer == "fallback" and mode == "evidence_only"
        assert status == "suppressed_unvalidated_output"
        assert event["advisory_validation"]["status"] == "blocked"
        assert "claims" not in event["advisory_validation"]
        assert "answer_ar" not in event["advisory_validation"]


@pytest.mark.parametrize(
    "branch",
    [
        "index_provenance",
        "scene_details",
        "acquisition",
        "water_stress",
        "neighbors",
        "similarity",
        "retrieval",
        "classification",
        "explanation",
        "conflicts",
    ],
)
def test_image_context_cannot_supply_field_measurements(branch):
    from tests_v9.test_b6m4_structured_advisory import rehash

    snapshot = state()
    snapshot["spectral"] = {
        "quality_status": "verified",
        "operational_eligible": True,
        "limitations": [],
        "indices": {"ndvi": 0.25},
        branch: {"ndvi": 0.9, "score": 0.99},
    }
    snapshot["availability"]["spectral"] = True
    catalog = fact_catalog(rehash(snapshot), field_id=FIELD)
    assert not any(path.startswith(f"/spectral/{branch}/") for path in catalog)
    if branch in {"conflicts", "index_provenance"}:
        assert "/spectral/indices/ndvi" not in catalog
    else:
        assert catalog["/spectral/indices/ndvi"]["value"] == 0.25
    assert catalog["/weather/rain_mm"]["value"] == 0


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("ndvi", 1.001),
        ("ndmi", -1.001),
        ("ndre", 2),
        ("msi", -0.01),
        ("pixel_count", 100),
        ("confidence_score", 0.99),
        ("ndvi", {"score": 0.75}),
    ],
)
async def test_unpublishable_index_even_with_matching_owner_digest(name, value):
    from tests_v9.test_b6m4_structured_advisory import rehash

    snapshot = state()
    indices = {"ndvi": -1, "ndmi": 1, "ndre": 0, "msi": 2.5}
    indices[name] = value
    snapshot["spectral"] = {
        "quality_status": "verified",
        "operational_eligible": True,
        "limitations": [],
        "indices": indices,
    }
    snapshot["availability"]["spectral"] = True
    rehash(snapshot)
    selection = model_selection_context(
        tenant_id=TENANT, field_id=FIELD, state=snapshot, candidates=[]
    )
    assert {
        fact["path"]: fact["value"]
        for fact in selection["available_claims"]
        if fact["path"].startswith("/spectral/")
    } == {f"/spectral/indices/{ix}": v for ix, v in indices.items() if ix != name}
    claim = {
        "path": f"/spectral/indices/{name}" + ("/score" if isinstance(value, dict) else ""),
        "value": value["score"] if isinstance(value, dict) else value,
        "product_digest": digest(snapshot["spectral"]),
    }
    text = json.dumps({**document(snapshot), "claims": [claim]})
    with pytest.raises(AdvisoryRejected, match="unsupported_claim"):
        await preview_advisory(
            text, tenant_id=TENANT, field_id=FIELD, state=snapshot, candidates=[]
        )


@pytest.mark.parametrize("case", ["unavailable", "invalid_eligibility"])
def test_owner_status_withholds_weather(case):
    from tests_v9.test_b6m4_structured_advisory import rehash

    snapshot = state()
    if case == "unavailable":
        snapshot["availability"]["weather"] = False
    else:
        snapshot["weather"]["operational_eligible"] = 0
    assert not fact_catalog(rehash(snapshot), field_id=FIELD)


@pytest.mark.parametrize("ndvi", [-1.0, -0.3, 0, 0.125, 1.0])
@pytest.mark.parametrize("rain", [0, 0.01, 1, 23.5])
@pytest.mark.parametrize("layout", ["weather", "spectral", "both", "reverse"])
async def test_paired_fact_preservation(ndvi, rain, layout):
    """Pair an exact owner response with a plausible but unsupported addition."""
    from tests_v9.test_b6m4_structured_advisory import rehash

    snapshot = state()
    snapshot["weather"]["rain_mm"] = rain
    snapshot["spectral"] = {
        "quality_status": "verified",
        "operational_eligible": True,
        "limitations": [],
        "indices": {"ndvi": ndvi},
    }
    snapshot["availability"]["spectral"] = True
    rehash(snapshot)
    selection = model_selection_context(
        tenant_id=TENANT, field_id=FIELD, state=snapshot, candidates=[]
    )
    catalog = fact_catalog(snapshot, field_id=FIELD)
    facts = [catalog["/weather/rain_mm"], catalog["/spectral/indices/ndvi"]]
    claims = {"weather": facts[:1], "spectral": facts[1:], "both": facts, "reverse": facts[::-1]}[
        layout
    ]
    text = json.dumps({**document(snapshot), "claims": claims})
    original = await preview_advisory(
        text, tenant_id=TENANT, field_id=FIELD, state=snapshot, candidates=[]
    )
    for suffix in ("", "\nيجب الري اليوم."):
        receipt = dict(
            original,
            status="verified",
            model_output_digest=digest(text),
            answer_ar=original["answer_ar"] + suffix,
        )
        answer, _, status, event = runtime._finalize_publication(
            {"persisted": True, "advisory_validation": receipt},
            text,
            True,
            TENANT,
            FIELD,
            "fallback",
            "evidence_only",
            "suppressed_unvalidated_output",
            selection,
        )
        if suffix:
            assert answer == "fallback" and event["advisory_validation"]["status"] == "blocked"
        else:
            assert status == "validated_structured_facts" and answer == original["answer_ar"]
            assert event["advisory_validation"]["claims"] == claims


@pytest.mark.parametrize("flag", [None, 0, 1, "true", [], {}])
def test_explicit_product_availability_required(flag):
    from tests_v9.test_b6m4_structured_advisory import rehash

    snapshot = state()
    snapshot["availability"]["weather"] = flag
    assert not fact_catalog(rehash(snapshot), field_id=FIELD)
    snapshot["availability"].pop("weather")
    assert not fact_catalog(rehash(snapshot), field_id=FIELD)


@pytest.mark.parametrize(
    "bad",
    [
        {"stale": True},
        {"conflict": True},
        {"real_data": False},
        {"estimated": True},
        {"estimated": 0},
        {"stale": None},
        {"conflict": []},
        {"quality_status": "invalid"},
        {"operational_eligible": False},
    ],
)
def test_unfit_branch_does_not_suppress_an_independent_measurement(bad):
    from tests_v9.test_b6m4_structured_advisory import rehash

    snapshot = state()
    snapshot["weather"]["air"].update(bad)
    assert set(fact_catalog(rehash(snapshot), field_id=FIELD)) == {"/weather/rain_mm"}
    snapshot["weather"].update(bad)
    assert not fact_catalog(rehash(snapshot), field_id=FIELD)


@pytest.mark.parametrize(
    "record",
    [
        {"value": 0.41},
        {"value": True},
        {"stale": True},
        {"conflict": True},
        {"real_data": False},
        {"estimated": True},
        {"quality_status": "invalid"},
        {"index": "ndmi"},
        {"field_id": "elsewhere"},
        None,
        [],
        {"value": 0.4},
    ],
)
def test_measurement_respects_per_index_provenance(record):
    from tests_v9.test_b6m4_structured_advisory import rehash

    snapshot = state()
    snapshot["spectral"] = {
        "quality_status": "verified",
        "indices": {"ndvi": 0.4, "ndmi": 0.2},
        "index_provenance": {"ndvi": record, "ndmi": {"value": 0.2, "quality_status": "validated"}},
    }
    snapshot["availability"]["spectral"] = True
    catalog = fact_catalog(rehash(snapshot), field_id=FIELD)
    assert "/spectral/indices/ndmi" in catalog
    assert ("/spectral/indices/ndvi" in catalog) == (record == {"value": 0.4})


def test_ledger_age_and_confidence_are_not_water_measurements():
    from tests_v9.test_b6m4_structured_advisory import rehash

    snapshot = state()
    snapshot["water"] = {
        "quality_status": "verified",
        "ledger_age_hours": 6,
        "depletion_confidence": 0.9,
        "depletion_mm": 11,
    }
    snapshot["availability"]["water"] = True
    catalog = fact_catalog(rehash(snapshot), field_id=FIELD)
    assert [p for p in catalog if p.startswith("/water/")] == ["/water/depletion_mm"]


def test_soil_history_is_not_a_model_claim_or_a_digest_bypass():
    from shared.ai.structured_advisory import verified_soil_layers
    from tests_v9.test_b6m4_structured_advisory import rehash

    snapshot = state()
    snapshot["soil"] = {
        "schema_version": "soil-profile.v1",
        "layers": [{"depth_from_cm": 0}],
        "conflicts": [{"property": "ec"}],
        "quality_status": "verified",
        "model_inputs": {"field_capacity": 0.4},
    }
    snapshot["availability"]["soil"] = True
    facts = fact_catalog(rehash(snapshot), field_id=FIELD)
    assert not any(path.startswith("/soil/") for path in facts)
    assert verified_soil_layers(snapshot, field_id=FIELD)
    snapshot["soil"]["layers"][0]["depth_from_cm"] = 20
    assert not verified_soil_layers(snapshot, field_id=FIELD)


def test_weather_station_location_is_not_a_reading():
    from tests_v9.test_b6m4_structured_advisory import rehash

    snapshot = state()
    snapshot["weather"].update(location={"lat": 15.5}, requested_location={"lon": 44.2})
    assert set(fact_catalog(rehash(snapshot), field_id=FIELD)) == {
        "/weather/rain_mm",
        "/weather/air/temperature_c",
    }


@pytest.mark.parametrize("scope", ["layer", "reading", "alternative"])
@pytest.mark.parametrize(
    "veto",
    [
        {"field_id": "another-field"},
        {"quality_status": "invalid"},
        {"estimated": True},
        {"stale": True},
        {"operational_eligible": False},
        {"accepted": False},
        {"verification_required": True},
    ],
)
def test_soil_inventory_honors_nested_owner_vetoes(scope, veto):
    from datetime import UTC, datetime

    from services.ai_agronomist.field_measurements import measurements_ar
    from tests_v9.test_b6m4_structured_advisory import rehash

    sample = {
        "unit": "dS/m",
        "confidence": 0.9,
        "observed_at": "2026-09-15T12:00:00Z",
        "value": 3.25,
        "selected_source": "laboratory",
        "verification_required": False,
        "evidence_class": "measured",
    }
    alternative = {**sample, "source_type": "laboratory", "accepted": True, "value": 9.75}
    reading = {**sample, "alternatives": [alternative]}
    layer = {"depth_from_cm": 0, "depth_to_cm": 30, "properties": {"ec": reading}}
    other = {"depth_from_cm": 30, "depth_to_cm": 60, "properties": {"ec": {**sample, "value": 5.5}}}
    snapshot = state()
    snapshot["soil"] = {
        "schema_version": "soil-profile.v1",
        "quality_status": "verified",
        "layers": [layer, other],
    }
    snapshot["availability"]["soil"] = True

    def inventory():
        return measurements_ar(
            rehash(snapshot),
            field_id=FIELD,
            permitted={"soil"},
            now=datetime(2026, 9, 16, tzinfo=UTC),
        )

    assert "9.75 dS/m" in inventory()
    {"layer": layer, "reading": reading, "alternative": alternative}[scope].update(veto)
    answer = inventory()
    assert "9.75 dS/m" not in answer
    assert ("3.25 dS/m" in answer) == (scope == "alternative")
    assert "5.5 dS/m" in answer


@pytest.mark.parametrize("scope", ["layer", "reading", "wrong_schema"])
def test_directed_soil_answer_requires_a_verified_profile_and_reading(scope):
    from datetime import UTC, datetime

    from services.ai_agronomist.field_answer import field_answer
    from tests_v9.test_b6m4_structured_advisory import rehash

    reading = {
        "unit": "degC",
        "observed_at": "2026-09-15T23:30:00Z",
        "value": 21.75,
        "selected_source": "sensor",
        "verification_required": False,
        "evidence_class": "measured",
    }
    layer = {"depth_from_cm": 0, "depth_to_cm": 30, "properties": {"soil_temperature": reading}}
    snapshot = state()
    snapshot["ai_context_pack"] = {"field_id": FIELD, "tenant_id": TENANT}
    snapshot["soil"] = {
        "schema_version": "soil-profile.v1",
        "quality_status": "verified",
        "layers": [layer],
        "model_inputs": {"field_capacity": 0.4},
    }
    snapshot["availability"]["soil"] = True

    def answer():
        return field_answer(
            "كم حرارة التربة؟",
            "soil_temperature_verification_required",
            state=rehash(snapshot),
            field_id=FIELD,
            tenant_id=TENANT,
            day=None,
            scene_indices=(),
            evidence_ids=(),
            harvest=None,
            now=datetime(2026, 9, 16, tzinfo=UTC),
        )

    assert "21.75" in answer().text
    if scope == "wrong_schema":
        snapshot["soil"]["schema_version"] = "unknown"
    else:
        (layer if scope == "layer" else reading)["accepted"] = False
    held = answer()
    assert "21.75" not in held.text and not held.sources


@pytest.mark.parametrize("scope", ["index", "indices", "product", "quality"])
@pytest.mark.parametrize(
    "veto",
    [
        {"synthetic": True},
        {"degraded": True},
        {"quality_gate_passed": False},
        {"quality_gate_passed": 1},
        {"input_basis": "synthetic"},
        {"evidence_class": "classification"},
        {"evidence_class": "explanation"},
        {"conflicts": False},
        {"limitations": {}},
        {"valid_pixel_ratio": 0.0},
        {"coverage_ratio": True},
        {"coverage_ratio": 1.01},
        {"limitations": ["ndmi_msi_temporal_compatibility_not_verified"]},
    ],
)
async def test_mixed_claims_cannot_reintroduce_withheld_index(scope, veto):
    from tests_v9.test_b6m4_structured_advisory import rehash

    snapshot = state()
    record = {"value": 0.5}
    image = {
        "quality_status": "verified",
        "indices": {"ndvi": 0.5, "ndmi": 0.1},
        "index_provenance": {"ndvi": record},
    }
    snapshot["spectral"] = image
    snapshot["availability"]["spectral"] = True
    targets = {"index": record, "indices": image["indices"], "product": image, "quality": {}}
    if scope == "quality":
        record["quality"] = targets["quality"]
    targets[scope].update(veto)
    rehash(snapshot)
    selected = model_selection_context(
        tenant_id=TENANT, field_id=FIELD, state=snapshot, candidates=[]
    )
    paths = {f["path"] for f in selected["available_claims"]}
    assert "/weather/rain_mm" in paths
    assert ("/spectral/indices/ndmi" in paths) == (scope in {"index", "quality"})
    assert "/spectral/indices/ndvi" not in paths
    doc = document(snapshot)
    doc["claims"].append(
        {"path": "/spectral/indices/ndvi", "value": 0.5, "product_digest": digest(image)}
    )
    with pytest.raises(AdvisoryRejected, match="unsupported_claim"):
        await preview_advisory(
            json.dumps(doc), tenant_id=TENANT, field_id=FIELD, state=snapshot, candidates=[]
        )


async def test_one_product_cannot_mix_snapshot_digests_even_if_receipt_echoes_both():
    from shared.ai.structured_advisory import confirmed_fact_answer

    snapshot = state()
    selection = model_selection_context(
        tenant_id=TENANT, field_id=FIELD, state=snapshot, candidates=[]
    )
    doc = dict(document(snapshot), claims=selection["available_claims"])
    text = json.dumps(doc)
    receipt = await preview_advisory(
        text, tenant_id=TENANT, field_id=FIELD, state=snapshot, candidates=[]
    )
    receipt.update(status="verified", model_output_digest=digest(text))
    assert confirmed_fact_answer(text, selection, receipt) == receipt["answer_ar"]
    assert len(doc["claims"]) == 2
    doc["claims"][1]["product_digest"] = "0" * 64
    text = json.dumps(doc)
    receipt.update(claims=doc["claims"], model_output_digest=digest(text))
    assert confirmed_fact_answer(text, selection, receipt) is None


@pytest.mark.parametrize(
    "quality", ["failed", [{"accepted": False}], {"quality": {"accepted": False}}]
)
async def test_invalid_nested_quality(quality):
    await test_mixed_claims_cannot_reintroduce_withheld_index("index", {"quality": quality})


@pytest.mark.parametrize(
    "receipt_id",
    [
        "00000000-0000-0000-0000-000000000000",
        12345678123456781234567812345678,
        "0" * 30 + "_1",
        "+" + "1" * 31,
        "٠" * 31 + "١",
        "0000-0000000000000000000000000001",
        "7d0de7ed-6608-45fe-a954-d56705d4ca44",
    ],
)
def test_receipt_identity(receipt_id):
    event = {"status": "recorded", "persisted": True, "receipt_id": receipt_id}
    valid = receipt_id == "7d0de7ed-6608-45fe-a954-d56705d4ca44"
    assert (runtime._receipt_refusal(event, FIELD) is None) is valid
    assert ("receipt_id" in runtime._public_receipt(event, True)) is valid


@pytest.mark.parametrize("form", ["hex", "upper", "braced", "urn"])
def test_owner_receipt_normalizes_standard_forms(form):
    uid = "7d0de7ed-6608-45fe-a954-d56705d4ca44"
    values = {
        "hex": uid.replace("-", ""),
        "upper": uid.upper(),
        "braced": "{" + uid + "}",
        "urn": "urn:uuid:" + uid,
    }
    event = {"status": "recorded", "persisted": True, "receipt_id": values[form]}
    assert runtime._receipt_refusal(event, FIELD) is None
    assert runtime._public_receipt(event, True)["receipt_id"] == uid
