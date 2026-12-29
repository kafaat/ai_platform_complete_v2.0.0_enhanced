"""Synthetic Farmland owner-product -> platform policy -> sealed decision candidate.

Uses the real P3 builders and MockTransport, not a live service or database.
"""

import asyncio
import copy
import sys
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest

ROOT = Path(__file__).resolve().parents[1]
for entry in (str(ROOT), str(ROOT / "services" / "sahool-platform")):
    if entry not in sys.path:
        sys.path.insert(0, entry)

from api import soil_hydraulic_client as client  # noqa: E402
from api.irrigation_recommendation_policy import (  # noqa: E402
    irrigation_candidate_record,
    irrigation_decision_provenance,
    recommend_irrigation,
    seal_irrigation_candidate,
)

from shared.contracts.soil.p3 import (  # noqa: E402
    DrainageAssessmentRequest,
    ReclamationAssessmentRequest,
)

pytestmark = pytest.mark.unit
FARM = {"area_ha": 180, "pivot-north": 50, "pivot-south": 50, "not_evaluated_ha": 80}


@pytest.fixture
def owner_builders(monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / "services" / "soil-service"))
    from p3_products import build_drainage_assessment, build_reclamation_assessment

    return build_drainage_assessment, build_reclamation_assessment


def _product(build, tenant, field):
    high = field == "pivot-north"
    return build(
        DrainageAssessmentRequest(
            tenant_id=tenant,
            field_id=field,
            geometry_hash=f"synthetic:{field}",
            natural_outlet_score=0.2 if high else 0.9,
            water_table_depth_m=0.5 if high else None,
            impermeable_layer_depth_m=0.6 if high else None,
            depression_fraction=0.4 if high else 0.01,
            mean_drainage_gradient_pct=0.1 if high else 1,
            ksat_mm_h=1 if high else None,
            flood_risk=0.7 if high else 0.01,
            wadi_risk=0.6 if high else 0.01,
            salinity_persistence=0.8 if high else 0.01,
            surveyed_elevations=False,
        )
    )


@pytest.mark.parametrize("season,et0", [("winter", 4), ("summer", 8)])
@pytest.mark.parametrize(
    "requested_field,returned_field,returned_tenant,expected",
    [
        ("pivot-north", "pivot-north", "tenant-a", "hold"),
        ("pivot-south", "pivot-south", "tenant-a", "no_hold"),
        ("pivot-south", "pivot-north", "tenant-a", "unknown"),
        ("pivot-north", "pivot-north", "tenant-b", "unknown"),
    ],
)
def test_owner_product_reaches_decision_candidate(
    monkeypatch,
    owner_builders,
    season,
    et0,
    requested_field,
    returned_field,
    returned_tenant,
    expected,
):
    assert FARM["pivot-north"] + FARM["pivot-south"] + FARM["not_evaluated_ha"] == FARM["area_ha"]
    owner = _product(owner_builders[0], returned_tenant, returned_field)
    assert owner.provenance["engineering_design"] is False
    assert owner.provenance["requires_field_verification"] is True
    if returned_field == "pivot-south":
        assert {"water_table_depth_unknown", "ksat_unknown"} <= set(owner.limitations)
        assert owner.drainage_need != "none"

    def reply(request):
        assert request.url.path == f"/v1/fields/{requested_field}/soil/drainage-assessment"
        assert request.headers["X-Tenant-Id"] == "tenant-a"
        return httpx.Response(200, json=owner.model_dump(mode="json"))

    original = httpx.AsyncClient
    monkeypatch.setattr(client, "_soil_token", lambda: "synthetic-token")
    monkeypatch.setattr(
        client.httpx,
        "AsyncClient",
        lambda **kw: original(transport=httpx.MockTransport(reply), **kw),
    )
    result = asyncio.run(client.get_field_waterlogging("tenant-a", requested_field))
    rec = recommend_irrigation(
        et0_mm=et0,
        crop="wheat",
        stage="mid",
        rain_recent_mm=0,
        forecast_rain_mm=0,
        depletion_mm=60,
        taw_mm=100,
        raw_fraction=0.5,
        policy="water_saving",
        waterlogging=result,
        force_net_only=False,
        now=datetime(2026, 12, 9, tzinfo=UTC),
    )
    if expected == "unknown":
        assert result is None
        assert "drainage_unknown" in rec["limitations"]
        assert not rec["waterlogging_hold"]
        assert "drainage_assessment" not in rec
        return
    assert result["assessment_id"] == owner.product_id
    assert rec["waterlogging_hold"] is (expected == "hold")
    assert "drainage_unknown" not in rec["limitations"]
    assessment = rec["drainage_assessment"]
    assert assessment["assessment_id"] == owner.product_id
    assert assessment["assessment_version"] == owner.assessment_version
    assert assessment["limitations"] == owner.limitations
    assert assessment["tenant_id"] == "tenant-a"
    assert assessment["field_id"] == requested_field
    assert {f"soil_drainage:{item}" for item in owner.limitations} <= set(rec["limitations"])
    # The high-risk hold must not be submitted. Only the low-risk branch can form a candidate.
    if expected == "hold":
        assert rec["should_irrigate"] is False
        return
    assert rec["should_irrigate"] is True
    candidate = irrigation_candidate_record(
        rec,
        field_id=requested_field,
        season_id=season,
        confidence=0.5,
        evidence_ids=["synthetic-weather"],
        et0_snapshot_id="synthetic-weather",
        et0_product={},
        weather_valid_time=None,
        taw_source=None,
        applied_status=None,
    )
    assert candidate["approval_required"] is True
    assert candidate["status"] == "pending_approval"
    ref = f"soil-service:drainage-assessment:{owner.product_id}"
    assert candidate["evidence_ids"].count(ref) == 1
    assert candidate["provenance"]["drainage_assessment"] == assessment
    for refs in (["synthetic-weather"], ["synthetic-weather", ref]):
        provenance = irrigation_decision_provenance(rec, evidence_refs=refs)
        assert provenance["evidence_refs"].count(ref) == 1
    changed = copy.deepcopy(candidate)
    changed["provenance"]["drainage_assessment"]["assessment_version"] += "-changed"
    assert seal_irrigation_candidate(
        candidate, tenant_key="tenant-a", field_id=requested_field
    ) != seal_irrigation_candidate(changed, tenant_key="tenant-a", field_id=requested_field)


@pytest.mark.parametrize("field", ["pivot-north", "pivot-south"])
def test_reference_profile_no_local_approval(owner_builders, field):
    owner = _product(owner_builders[0], "tenant-a", field)
    result = owner_builders[1](
        ReclamationAssessmentRequest(
            tenant_id="tenant-a",
            field_id=field,
            geometry_hash=f"synthetic:{field}",
            salinity_probability=0.7,
            sodicity_probability=0.7,
            gypsum_probability=0.5,
            stoniness_fraction=0.1,
            compaction_risk=0.4,
            leveling_need=0.5,
            drainage_need=owner.drainage_need,
            crop_suitability_score=0.5,
            standards_profile_id="YE-default",
        )
    )
    profile = result.provenance["standards_profile"]
    report = profile["report"]
    assert report["profile_id"] == "YE-default"
    assert report["legally_binding"] is False
    assert profile["execution_authorized"] is False
    assert profile["local_compliance_evaluated"] is False
    assert all(value["adoption"] == "reference_only" for value in report["standards"].values())
    assert report["verdict"] == "incomplete"
    assert "reclamation_execution" in result.blocked_actions


def _reclamation(builders, *, complete=True, lab=True):
    from shared.knowledge.georag_evidence import geometry_digest

    product = builders[1](
        ReclamationAssessmentRequest(
            tenant_id="tenant-a",
            field_id="pivot-north",
            geometry_hash=geometry_digest(_BOUNDARY),
            salinity_probability=0.6,
            sodicity_probability=0.8,
            gypsum_probability=0.2,
            stoniness_fraction=0.1,
            compaction_risk=0.2,
            leveling_need=0.2,
            drainage_need="none",
            crop_suitability_score=0.6,
            lab_verified=lab,
            esp_pct=24 if lab else None,
            ec_lab_ds_m=3,
            gypsum_scenario=dict(
                input_basis="synthetic",
                source_ref="private-lab-ref",
                cec_cmolc_kg=30,
                esp_target_pct=10,
                depth_m=0.3,
                bulk_density_t_m3=1.3,
                purity=0.9,
                exchange_efficiency_factor=1,
            ),
            land_capability_scenario=dict(
                input_basis="synthetic",
                source_ref="survey-ref",
                slope_pct=2,
                effective_depth_cm=100,
                ece_ds_m=2,
                ec_method="saturation_extract_25c",
                esp_pct=10 if complete else None,
                drainage_class="moderately_well",
            ),
        )
    ).model_dump(mode="json")
    product["provenance"]["drainage_need_source"] = "caller_asserted"
    # As its owner reads it back: no drainage assessment is stored for the field.
    product["provenance"]["owner_source_readback"] = {"drainage_assessment_source": "missing"}
    return product


_BOUNDARY = {"type": "Polygon", "coordinates": [[[44, 15], [45, 15], [45, 16], [44, 15]]]}
_REDRAWN = {"type": "Polygon", "coordinates": [[[44, 15], [45, 15], [45, 17], [44, 15]]]}


@pytest.mark.parametrize("complete,lab", [(True, True), (False, True), (True, False)])
def test_reclamation_annotation_is_scoped_and_never_changes_a_decision(
    owner_builders, complete, lab
):
    from api.unified_decision import unified_decision

    from shared.contracts.soil.reclamation_evidence import project_reclamation

    p = _reclamation(owner_builders, complete=complete, lab=lab)
    context = dict(tenant_id="tenant-a", field_id="pivot-north", field_geometry=_BOUNDARY)
    block = project_reclamation(p, **context)
    assert block and block["execution_authorized"] is False
    assert block["local_compliance_evaluated"] is False
    assert "private-lab-ref" not in repr(block)
    assert block["gypsum"]["gypsum_t_per_ha"] == (
        p["provenance"]["gypsum_scenario"]["estimate"]["gypsum_t_per_ha"] if lab else None
    )
    land = block["land_capability"]
    assert bool(land["capability_class"]) is complete
    assert land["missing_factors"] == ([] if complete else ["esp_pct"])
    assert land["standard"] == "USDA-AH210-INDICATIVE@v1"
    if complete:
        assert land["limiting_factors"]
    base = unified_decision({}, {}, {}, **context)
    decision = unified_decision({}, {}, {}, reclamation_evidence=block, **context)
    assert decision.pop("reclamation_evidence") == block
    assert decision == base
    for change in (
        {"tenant_id": "tenant-b"},
        {"field_id": "pivot-south"},
        {"field_geometry": None},
        {"field_geometry": _REDRAWN},  # evidence made for the boundary the field had before
        {"zone_id": "unrelated"},
        {"field_state": {"field_id": "other"}},
        {"field_state": {"tenant_id": "other"}},
        {"field_state": {"zone_id": "other"}},
        {"field_state": {"geometry_hash": "0" * 64}},
    ):
        out = unified_decision({}, {}, {}, reclamation_evidence=block, **(context | change))
        assert "reclamation_evidence" not in out
    block["gypsum"]["gypsum_t_per_ha"] = 100
    assert "reclamation_evidence" not in unified_decision(
        {}, {}, {}, reclamation_evidence=block, **context
    )


@pytest.mark.parametrize(
    "failure",
    [
        "other_tenant",
        "other_field",
        "geometry",
        "future",
        "unscoped",
        "withdrawn",
        "drainage",
        "drainage_stored_since",
        "drainage_unproven",
        "drainage_not_read_back",
        "rate_true",
        "negative",
        "lab_not_verified",
        "missing_factor",
        "invalid_class",
        "execution",
        "foreign_source",
        "contradiction",
        "bool_factor",
        "negative_factor",
        "unmatched_input",
        "wrong_method",
        "source_injection",
    ],
)
def test_unfit_reclamation_never_reaches_a_caller(owner_builders, failure):
    from shared.contracts.soil.reclamation_evidence import project_reclamation

    p = _reclamation(owner_builders)
    prov = p["provenance"]
    land = prov["land_capability_scenario"]["result"]
    if failure == "other_tenant":
        p["tenant_id"] = "other"
    elif failure == "other_field":
        p["field_id"] = "other"
    elif failure == "geometry":
        p["geometry_hash"] = "b" * 64
    elif failure == "future":
        p["generated_at"] = "2999-01-01T00:00:00Z"
    elif failure == "unscoped":
        p.pop("product_id")
    elif failure == "withdrawn":
        p["blocked_actions"] = []
    elif failure == "drainage":
        prov.update(
            drainage_need_source="stored_drainage_assessment",
            drainage_assessment_product_id="da1",
            drainage_assessment_snapshot_digest="f" * 64,
            owner_source_readback={"drainage_assessment_source": "changed"},
        )
    elif failure == "drainage_stored_since":
        prov["owner_source_readback"]["drainage_assessment_source"] = "changed"
    elif failure == "drainage_unproven":
        prov["owner_source_readback"]["drainage_assessment_source"] = "unproven"
    elif failure == "drainage_not_read_back":
        del prov["owner_source_readback"]
    elif failure in ("rate_true", "negative"):
        prov["gypsum_scenario"]["estimate"]["gypsum_t_per_ha"] = (
            True if failure == "rate_true" else -1
        )
    elif failure == "lab_not_verified":
        prov["lab_verified"] = False
    elif failure == "missing_factor":
        land["factors"].pop()
    elif failure == "contradiction":
        p["allowed_actions"] = ["reclamation_execution"]
    elif failure == "bool_factor":
        land["factors"][0]["value"] = True
    elif failure == "negative_factor":
        land["factors"][0]["value"] = -9
    elif failure == "unmatched_input":
        land["factors"][0]["value"] = 6.5
    elif failure == "wrong_method":
        prov["land_capability_scenario"]["inputs"]["ec_method"] = None
    elif failure == "source_injection":
        land["factors"][0]["source"] = "operator text"
    elif failure == "invalid_class":
        land["capability_class"] = "VIII"
    elif failure == "execution":
        prov["gypsum_scenario"]["execution_authorized"] = True
    else:
        prov["land_capability_scenario"]["inputs"]["source_ref"] = " "
    assert (
        project_reclamation(
            p, tenant_id="tenant-a", field_id="pivot-north", field_geometry=_BOUNDARY
        )
        is None
    )


@pytest.mark.parametrize("land", ["synthetic", "operator_supplied", None])
@pytest.mark.parametrize("gypsum", ["synthetic", "operator_supplied", None])
def test_the_farmers_line_says_assumed_when_either_input_was(owner_builders, gypsum, land):
    from services.ai_agronomist.ai_evidence_runtime import _reclamation_line
    from shared.contracts.soil.reclamation_evidence import project_reclamation

    if gypsum is land is None:
        return  # nothing to say: such a product never becomes evidence
    p = _reclamation(owner_builders)
    prov = p["provenance"]
    if gypsum:
        prov["gypsum_scenario"]["input_basis"] = gypsum
    else:
        del prov["gypsum_scenario"]
    if land:
        prov["land_capability_scenario"]["inputs"]["input_basis"] = land
    else:
        del prov["land_capability_scenario"]
    block = project_reclamation(
        p, tenant_id="tenant-a", field_id="pivot-north", field_geometry=_BOUNDARY
    )
    line = _reclamation_line(block)
    assumed = "synthetic" in (gypsum, land)
    assert ("افتراضية" in line, "مدخلة يدويًا" in line) == (assumed, not assumed), line


def test_a_pack_the_evidence_would_overfill_goes_without_it():
    """The projection is kept whole or left out; it must not cost the farmer the whole answer."""
    from api.field_context import _CONTEXT_MAX_BYTES, apply_final_context_budget

    def pack(note):
        evidence = {"x": "y" * 1500}
        return {"provenance": {"note": "z" * note}, "reclamation_evidence": evidence}

    kept, _, _ = apply_final_context_budget(pack(1000))
    assert kept["reclamation_evidence"] == {"x": "y" * 1500}
    for note in (_CONTEXT_MAX_BYTES - less for less in (2000, 1500, 1000)):
        assert len(str(pack(note))) > _CONTEXT_MAX_BYTES - 500
        full, _, _ = apply_final_context_budget(pack(note))
        assert "reclamation_evidence" not in full
        assert full["provenance"]["note"] == "z" * note


def test_chat_reads_the_owners_reclamation_report_but_never_turns_it_into_a_dose(
    owner_builders, monkeypatch
):
    from services.ai_agronomist import advisory_contract
    from services.ai_agronomist import ai_evidence_runtime as runtime
    from shared.contracts.soil.reclamation_evidence import project_reclamation
    from tests_v9.test_advisor_shows_measurements import ask
    from tests_v9.test_b6m4_structured_advisory import FIELD, TENANT, rehash, state

    product = _reclamation(owner_builders)
    product.update(tenant_id=TENANT, field_id=FIELD)
    block = project_reclamation(product, tenant_id=TENANT, field_id=FIELD, field_geometry=_BOUNDARY)
    assert block and block["execution_authorized"] is False
    current = state()
    current["ai_context_pack"] = {
        "field_id": FIELD,
        "tenant_id": TENANT,
        "reclamation_evidence": block,
    }
    ref = f"soil-service:reclamation:{block['evidence_digest']}"
    report = "ما تقدير الجبس وتصنيف الأرض؟"
    for question in (report, "كم تقدير الجبس للحقل", "what is the estimated gypsum need"):
        with monkeypatch.context() as patched:
            body, audit = ask(patched, current, {"question": question})
        assert body["reclamation_evidence"] == block
        assert ref in body["evidence_ids"] and ref in audit.await_args.kwargs["evidence_ids"]
        assert "تقدير الجبس" in body["answer_ar"] and "صنف قدرة الأرض" in body["answer_ar"]
        assert "لا تجيز التنفيذ" in body["answer_ar"]
        assert "gap:question_needs_context" not in body["advisory"]["evidence_missing"]
        # The rate rests on unverified inputs: both apps ask for a person by this flag.
        assert body["advisory"]["requires_human_review"] is True
        assert "gap:measurement_value_unverified" in body["advisory"]["evidence_missing"]
        assert "المساعدة الطبية" not in body["answer_ar"]
        assert "private-lab-ref" not in repr(body)
        assert not body["tool_calls"] and not body["pending_approvals"]

    # Beside another question the figures are shown too, and so is the mark that a person must
    # look at them, though a product declares its confidence and nothing is missing.
    for question in ("ما قيمة NDVI", "كم حرارة الهواء"):
        for shown, field in ((True, current), (False, state())):
            with monkeypatch.context() as patched:
                patched.setattr(runtime, "_confidence_assessment", lambda _state: (0.95, []))
                patched.setattr(advisory_contract, "_evidence_missing", lambda *_: [])
                body, _ = ask(patched, field, {"question": question})
            assert body["confidence"] == 0.95
            assert ("تقدير الجبس" in body["answer_ar"]) is shown
            assert body["advisory"]["requires_human_review"] is shown

    # The estimate has no image date: with one chosen it is withheld, and not said to be missing.
    with monkeypatch.context() as patched:
        body, _ = ask(patched, current, {"question": report, "selected_imagery_date": "2026-12-10"})
    assert "ألغِ التاريخ" in body["answer_ar"] and "لم أتمكن من توثيق" not in body["answer_ar"]
    assert "reclamation_evidence" not in body and "طن/هكتار" not in body["answer_ar"]
    assert ref not in body["evidence_ids"]

    for question in (
        report + " كم طن أضيف؟",
        report + " هل أنثره؟",
        "كم جبس للهكتار؟",
        "تقدير الجبس وأنثره بعد تحليل التربة",
        "estimated gypsum per acre based on soil moisture",
        "تقدير  الجبس وأنثره بعد تحليل التربة",
        "estimated  gypsum per acre based on soil moisture",
        "gypsum-estimate per acre based on soil moisture",
    ):
        with monkeypatch.context() as patched:
            body, audit = ask(patched, current, {"question": question})
        assert "gap:application_requires_specialist" in body["advisory"]["evidence_missing"]
        assert "reclamation_evidence" not in body and "طن/هكتار" not in body["answer_ar"]
        assert ref not in body["evidence_ids"]
        assert ref not in audit.await_args.kwargs["evidence_ids"]

    wrong_field = rehash({**current, "field_id": "another-field"})
    with monkeypatch.context() as patched:
        body, audit = ask(patched, wrong_field, {"question": report})
    assert "gap:question_needs_context" in body["advisory"]["evidence_missing"]
    assert "لم أتمكن من توثيق تقدير للجبس" in body["answer_ar"]
    assert "reclamation_evidence" not in body and ref not in body["evidence_ids"]
    assert ref not in audit.await_args.kwargs["evidence_ids"]

    untested = _reclamation(owner_builders, lab=False)
    untested.update(tenant_id=TENANT, field_id=FIELD)
    missing = project_reclamation(
        untested, tenant_id=TENANT, field_id=FIELD, field_geometry=_BOUNDARY
    )
    assert missing and missing["gypsum"]["gypsum_t_per_ha"] is None
    current["ai_context_pack"]["reclamation_evidence"] = missing
    with monkeypatch.context() as patched:
        body, _ = ask(patched, current, {"question": report})
    assert "gap:question_needs_context" in body["advisory"]["evidence_missing"]
    assert body["advisory"]["requires_human_review"] is True
    assert "طن/هكتار" not in body["answer_ar"]
