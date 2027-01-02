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
    if branch == "conflicts":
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
