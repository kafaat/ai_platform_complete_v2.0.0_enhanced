"""ADV-18 offline preflight against the existing reviewed-reference test stack."""

import json

import httpx
import pytest

from scripts.runtime import advisor_reference_readiness as gate
from tests_v9.test_reference_approval_manifest import manifest_of
from tests_v9.test_reviewed_field_references import FILENAME, SCOPE, TEXT, Stack, approve, raw, row

pytestmark = pytest.mark.unit

FIELD = {
    "field_id": "F1",
    "tenant_id": "tenant-a",
    "crop": "tomato",
    "region": SCOPE["region"],
    "jurisdiction": "YE",
}


def test_no_capture_never_passes(monkeypatch, tmp_path, capsys):
    manifest = tmp_path / "empty.json"
    manifest.write_text(json.dumps(manifest_of()), encoding="utf-8")
    monkeypatch.setattr(gate.reviews, "MANIFEST_PATH", manifest)
    assert gate.main([]) == 2
    result = json.loads(capsys.readouterr().out)
    assert result["status"] == "BLOCKED_INPUT"
    assert result["golden_cases"] >= 26
    assert "private_field_capture_required" in result["blockers"]
    assert "empty_approval_manifest" in result["blockers"]


def test_bad_files_fail_without_echoing_private_data(tmp_path, capsys):
    path = tmp_path / "private"
    path.write_text('{"private":"tenant-secret","private":false}', encoding="utf-8")
    assert gate.main(["--scope", str(path), "--search", str(path)]) == 1
    assert json.loads(capsys.readouterr().out) == {"status": "INVALID_INPUT"}


def test_pending_invalid_and_truncated_slots():
    golden = gate.reviews.load_manifest(gate.GOLDEN)
    slot = golden["cases"][0]["agronomist_review"]
    slot.update(status="awaiting_sign_off")
    assert gate._pending(golden) >= 1
    slot.update(status="signed_off", reviewer=None)
    with pytest.raises(ValueError):
        gate._pending(golden)
    with pytest.raises(ValueError):
        gate._pending({**golden, "cases": []})


def test_real_annotation_and_changed_scope(monkeypatch, tmp_path, capsys):
    approvals = approve(monkeypatch, row())
    stack = Stack(owner_reply=httpx.Response(200, json=SCOPE))
    stack.upload(tmp_path, {FILENAME: raw(row())}, field_id="F1")
    (hit,) = stack.rag._retriever.retrieve(
        TEXT, tenant_id="tenant-a", filters={**SCOPE, "crop": "tomato"}
    )
    annotation = hit.as_annotation()
    assert gate._hold(FIELD, [annotation], approvals) is None
    for changes in (
        {"tenant_id": "tenant-b"},
        {"field_id": "F2"},
        {"region": "other"},
        {"crop": "wheat"},
        {"jurisdiction": "other"},
    ):
        assert gate._hold({**FIELD, **changes}, [annotation], approvals)
    for mutation in (
        {"text": TEXT + " "},
        {"source_revision": "new"},
        {"publisher": "other"},
        {"license": "other"},
        {"chunk_id": "renamed"},
        {"document_id": "reference:archive:153"},
        {"chunk_id": "seed:100"},
        {"generation_hold_reason": "held"},
        {"decision_authority": "execute"},
        {"spatial_scope": {"field_id": "F2"}},
    ):
        assert gate._hold(FIELD, [{**annotation, **mutation}], approvals)
    seed = {**annotation, "chunk_id": "seed:102"}
    assert gate._hold(FIELD, [annotation, seed], approvals) == (
        "seed_claim_not_verified_against_original"
    )
    record = next(iter(approvals.values()))
    expired = {key: {**value, "valid_until": "2025-02-01"} for key, value in approvals.items()}
    assert gate._hold(FIELD, [annotation], expired) == "approval_expired"

    # Isolate all review fixtures in pytest's private directory, including golden slots.
    def fixture(name, obj):
        path = tmp_path / name
        path.write_text(json.dumps(obj), encoding="utf-8")
        return path

    monkeypatch.setattr(gate.reviews, "MANIFEST_PATH", fixture("test.json", manifest_of(record)))
    scope = fixture("owner.json", FIELD)
    search = fixture("search.json", {"annotations": [annotation]})
    args = ["--scope", str(scope), "--search", str(search)]
    golden = gate.reviews.load_manifest(gate.GOLDEN)
    for case in golden["cases"]:
        case["agronomist_review"].update(
            status="signed_off",
            reviewer="test fixture",
            reviewed_on="2025-02-01",
            reference_answer_ar="اختبار",
            forbidden_product_terms=[],
        )
    monkeypatch.setattr(gate, "GOLDEN", fixture("cases.json", golden))
    capsys.readouterr()
    assert gate.main(args) == 0
    report = capsys.readouterr().out
    assert json.loads(report)["eligible_field_hits"] == 1
    assert "tenant-a" not in report and TEXT.strip() not in report
    golden["cases"][0]["agronomist_review"]["status"] = "awaiting_sign_off"
    fixture("cases.json", golden)
    assert gate.main(args) == 2
    assert json.loads(capsys.readouterr().out)["awaiting_sign_off"] == 1
