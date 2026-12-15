"""R4/R5 consumer wiring contracts, without a Flutter SDK.

These source-level checks complement (and do NOT execute or replace) the native tests in
mobile/sahool_app/test/features/{lab_sampling,satellite,scouting}. They connect the current
producer keys to the actual adapter and rendered consumer, not a second fake implementation.
The TypeScript adapter/card also have native Vitest behaviour tests.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit
ROOT = Path(__file__).resolve().parents[1]
MOBILE = ROOT / "mobile/sahool_app/lib/features"


def _read(path: str) -> str:
    return (ROOT / path).read_text(encoding="utf-8")


def _mobile(path: str) -> str:
    return (MOBILE / path).read_text(encoding="utf-8")


def _function(path: str, name: str) -> ast.FunctionDef | ast.AsyncFunctionDef:
    return next(
        n
        for n in ast.parse(_read(path)).body
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == name
    )


def test_farmer_card_receives_observation_metadata_from_the_actual_map_hub_adapter():
    hub = _read("frontend/src/sections/MapHub.tsx")
    adapter = hub.split("const farmerMetricsInput = useMemo(() => {", 1)[1].split("}, [", 1)[0]
    assert "ndviSignalFromCurrentResponse(ndviQ.data)" in adapter
    returned = adapter.split("return {", 1)[1].split("};", 1)[0]
    assert "ndviObservation" in returned
    assert "<FarmerMetricsCard {...farmerMetricsInput}" in hub
    card = _read("frontend/src/components/fieldview/FarmerMetricsCard.tsx")
    assert "observation={props.ndviObservation}" in card
    for field in ("source", "qualityScore", "validPixelPct", "acquisitionDate", "sceneId"):
        assert re.search(rf"observation\?\.{field}\b", card), field


def test_lab_results_use_the_existing_owner_review_contract_with_field_and_sample_scope():
    owner = _function("services/sahool-platform/api/routers/soil_sampling.py", "list_lab_samples")
    assert {"field_id", "sample_id", "include_review"} <= {a.arg for a in owner.args.args}
    owner_body = ast.unparse(owner)
    assert (
        "lab_store.review_results" in owner_body and "lab_store.water_review_results" in owner_body
    )
    api = _mobile("lab_sampling/data/lab_sampling_api.dart")
    read = api.split("Future<LabSampleResults> getSampleResults", 1)[1].split(
        "Future<List<LabSampleResults>>", 1
    )[0]
    assert "samplesPath," in read
    for pair in ("'field_id': fieldId", "'sample_id': sampleId", "'include_review': true"):
        assert pair in read
    assert "result.sample.sampleId != sampleId" in read
    assert "result.sample.fieldId != fieldId" in read
    screen = _mobile("lab_sampling/presentation/lab_results_screen.dart")
    assert "await _api.listSampleResults(widget.fieldId)" in screen
    assert "for (final sample in samples) _SampleResultsCard(sample)" in screen
    assert "archiveErr" in screen, "an archive failure must not discard the canonical results"


def test_lab_values_units_methods_and_review_status_match_the_owner_read_columns():
    owner = _function("services/sahool-platform/api/lab_store.py", "review_results")
    sql = next(
        n.value
        for n in ast.walk(owner)
        if isinstance(n, ast.Constant) and isinstance(n.value, str) and "SELECT" in n.value
    )
    columns = {s.strip() for s in sql.split("SELECT", 1)[1].split("FROM", 1)[0].split(",")}
    model = _mobile("lab_sampling/data/lab_models.dart")
    parser = model.split("factory LabResultReading.fromJson", 1)[1].split(
        "class LabSampleResults", 1
    )[0]
    consumed = set(re.findall(r"j\['([^']+)'\]", parser))
    assert consumed == columns
    assert "review['results']" in model and "results is! List" in model
    screen = _mobile("lab_sampling/presentation/lab_results_screen.dart")
    for field in ("value", "unit", "methodCode", "observedAt", "resultId", "qualityLabelAr"):
        assert f"result.{field}" in screen, field


def test_declared_actual_indicator_and_formula_reach_the_mobile_grid():
    tree = ast.parse(_read("services/vegetation-analysis-service/vegetation_runtime.py"))
    published = next(
        n
        for n in tree.body
        if isinstance(n, ast.Assign)
        and any(isinstance(t, ast.Name) and t.id == "_PUBLISHED_AS" for t in n.targets)
    )
    assert ast.literal_eval(published.value)["savi"] == {
        "actual_indicator": "msavi",
        "formula_ref": "raster_quality.INDICATOR_FORMULAS.msavi",
    }
    model = _mobile("satellite/data/satellite_models.dart")
    assert "actualIndicator: _text(v['actual_indicator'])" in model
    assert "formulaRef: _text(v['formula_ref'])" in model
    assert "String get valueIndicatorId => actualIndicator ?? id;" in model
    panel = _mobile("satellite/presentation/field_indicators_panel.dart")
    assert "indicatorLabel(r.valueIndicatorId, options)" in panel
    assert "caption: r.captionAr" in panel


def test_mobile_abstention_does_not_depend_on_optional_note_ar():
    model = _mobile("satellite/data/satellite_models.dart")
    note = model.split("String get displayNoteAr", 1)[1].split("class IndicatorSnapshot", 1)[0]
    assert "abstentionReason == 'crop_stage_and_season_context_unavailable'" in note
    assert "isGreennessOnly" in note
    panel = _mobile("satellite/presentation/field_indicators_panel.dart")
    assert "snap.health?.displayNoteAr ?? kGreennessOnlyNoteAr" in panel
    assert "if (snap.health?.noteAr != null)" not in panel


def test_mobile_rejection_details_are_parsed_displayed_and_not_automatically_retried():
    model = _mobile("scouting/data/scouting_models.dart")
    assert "EdgeSyncRejection.fromJson(j['sync_rejection'] as Map)" in model
    assert "j['http_status']" in model and "j['disposition']" in model
    assert "syncRejection?.disposition == 'dead_letter'" in model
    for status in ("queued", "not_synced_identity", "not_synced_no_tenant"):
        assert f"'{status}' =>" in model
    screen = _mobile("scouting/presentation/pest_detect_screen.dart")
    assert "result.syncLabelAr" in screen and "result.syncDetailAr" in screen
    cubit = _mobile("scouting/presentation/pest_detect_cubit.dart")
    retry = cubit.split("Future<void> retry()", 1)[1].split("Future<void> _send", 1)[0]
    guard = retry.index("state is PestDetectDone")
    assert guard < retry.index("await _send(p)")
