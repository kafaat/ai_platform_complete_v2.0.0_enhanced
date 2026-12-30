"""Synthetic approval and rating fixtures exercise arithmetic, never sign off a source."""

import json
from copy import deepcopy

import pytest

from scripts.runtime import advisor_retrieval_quality as quality
from shared.ai import reference_approvals as reviews
from shared.ai.seed_claims import partition_generation_references
from tests_v9.test_reference_approval_manifest import approval_record, manifest_of

pytestmark = pytest.mark.unit
SCOPE = {
    "tenant_id": "unit-tenant",
    "field_id": "unit-field",
    "crop": "unit-crop",
    "region": "unit-region",
    "jurisdiction": "unit-jurisdiction",
}
QUERY = reviews.content_digest("سؤال تجريبي")
ANSWER = "جواب اختبار خاص"


@pytest.fixture
def sample():
    record = approval_record(valid_until="2099-12-31")
    source = record["source"]
    source.update(
        source_uri="https://example.invalid/review", locator="paragraph 2", license="unit"
    )
    approvals = reviews.index_approvals(manifest_of(record))
    hit = {
        "type": "rag_annotation",
        "tenant_id": SCOPE["tenant_id"],
        "field_id": SCOPE["field_id"],
        "document_id": "unit-doc",
        "chunk_id": "unit-hit",
        "text": "placeholder excerpt used only by this test",
        "source_revision": record["source_revision"],
        "content_digest": record["content_digest"],
        "source_uri": source["source_uri"],
        "license": source["license"],
        "publisher": source["publisher"],
        "section": source["locator"],
        "role": "hit",
    }
    label = {
        key: hit[key] for key in ("tenant_id", "chunk_id", "content_digest", "source_revision")
    }
    label.update(relevance=3, supports_answer=True)
    judgments = {
        "scope": dict(SCOPE),
        "k": 2,
        "judgment_provenance": "unit only",
        "queries": [
            {
                "query_sha256": QUERY,
                "answer_sha256": reviews.content_digest(ANSWER),
                "labels": [
                    label,
                    {**label, "chunk_id": "missed", "content_digest": "f" * 64, "relevance": 1},
                ],
            }
        ],
    }
    capture = {
        "query_sha256": QUERY,
        "search": {"annotations": [hit]},
        "advisor": {
            "tenant_id": SCOPE["tenant_id"],
            "field_id": SCOPE["field_id"],
            "retrieval_crop": SCOPE["crop"],
            "rag_available": True,
            "answer_ar": ANSWER,
            "annotations": {"rag": [deepcopy(hit)]},
            "evidence_ids": [hit["chunk_id"]],
        },
    }
    return judgments, {"scope": dict(SCOPE), "queries": [capture]}, approvals


def test_transport_does_not_replace_expert_judgments(sample):
    result = quality.measure(*sample)
    assert result["ranking_macro"]["precision_at_k"] == 0.5
    assert result["ranking_macro"]["recall_at_k"] == 0.5
    assert result["ranking_macro"]["mrr_at_k"] == 1
    assert 0 < result["ranking_macro"]["ndcg_at_k"] < 1
    assert result["citation_precision"] == 1
    assert result["status"] == "MEASURED" and not result["transport_matched"]
    sample[0]["queries"][0]["labels"][0]["supports_answer"] = False
    result = quality.measure(*sample)
    assert result["citation_precision"] == 0 and result["linked_approved_citations"] == 1
    assert result["status"] == "HOLD"


def test_retrieval_ranks_remain_independent_of_publication(sample):
    judgments, captures, _ = sample
    result = quality.measure(judgments, captures, {})
    assert result["ranking_macro"]["mrr_at_k"] == 1
    assert result["citation_precision"] == 0 and result["held_hits"] == {"no_approval_record": 1}
    captures["queries"][0]["search"]["annotations"] = []
    captures["queries"][0]["advisor"]["annotations"]["rag"] = []
    result = quality.measure(*sample)
    assert result["citation_precision"] is None
    assert set(result["ranking_macro"].values()) == {0}
    assert result["status"] == "HOLD"


def test_visible_global_reference_is_not_a_caller(sample):
    judgments, captures, _ = sample
    row = captures["queries"][0]
    for hit in [row["search"]["annotations"][0], row["advisor"]["annotations"]["rag"][0]]:
        hit.update(tenant_id="__global__", field_id=None)
    judgments["queries"][0]["labels"][0]["tenant_id"] = "__global__"
    assert quality.measure(*sample)["citation_precision"] == 1
    for target in (judgments, captures):
        target["scope"]["tenant_id"] = "__global__"
    with pytest.raises(quality.InvalidCapture, match="reserved_tenant"):
        quality.measure(*sample)


@pytest.mark.parametrize(
    "change",
    [
        {"source_uri": "https://other.invalid"},
        {"license": "other"},
        {"publisher": None},
        {"section": None, "type": None},
        {"jurisdiction": "other"},
        {"tenant_id": "__seed_quarantine__"},
        {"source_type": "legacy_seed_quarantine"},
        {"provenance_status": "legacy_unverified_quarantine"},
        {"chunk_id": "seed:100"},
        {"chunk_id": "seed:153"},
    ],
)
def test_review_does_not_follow_relabelled_or_quarantined_excerpts(sample, change):
    _, captures, approvals = sample
    hit = captures["queries"][0]["search"]["annotations"][0]
    usable, held = partition_generation_references(
        [hit, {**hit, **change}],
        approvals=approvals,
        crop=SCOPE["crop"],
        region=SCOPE["region"],
        jurisdiction=SCOPE["jurisdiction"],
    )
    assert usable == [hit] and len(held) == 1
    assert "text" not in held[0]


@pytest.mark.parametrize(
    "change",
    [
        {"source_uri": "https://other.invalid"},
        {"license": "none"},
        {"text": "edited"},
        {"source_revision": "r2"},
        {"document_id": "reference:fake:100"},
        {"chunk_id": "unseen"},
    ],
)
def test_untraceable_citations_count_against_precision(sample, change):
    citation = sample[1]["queries"][0]["advisor"]["annotations"]["rag"][0]
    citation.update(change)
    result = quality.measure(*sample)
    assert result["status"] == "HOLD"
    assert result["citations"] == 1 and result["citation_precision"] == 0


@pytest.mark.parametrize(
    "change,reason",
    [
        ({"tenant_id": "__seed_quarantine__"}, "outside_tenant_scope"),
        ({"tenant_id": "other"}, "outside_tenant_scope"),
        ({"field_id": "other"}, "outside_field_scope"),
        ({"text": "stale"}, "judged_excerpt_changed"),
        ({"source_revision": "other"}, "judged_excerpt_changed"),
        ({"chunk_id": "unrated"}, "duplicate_or_unjudged_hit"),
    ],
)
def test_no_grading_of_wrong_or_unjudged_search_hits(sample, change, reason):
    sample[1]["queries"][0]["search"]["annotations"][0].update(change)
    with pytest.raises(quality.InvalidCapture, match=reason):
        quality.measure(*sample)


def test_no_cross_answer_replay_or_missing_evidence(sample):
    advisor = sample[1]["queries"][0]["advisor"]
    advisor["evidence_ids"] = []
    assert quality.measure(*sample)["citation_precision"] == 0
    advisor["answer_ar"] += "!"
    with pytest.raises(quality.InvalidCapture, match="answer_changed"):
        quality.measure(*sample)


def test_v27_transport_binding(sample):
    rows = sample[1]["queries"][0]["search"]["annotations"]
    result = {
        "query_sha256": QUERY,
        "status": "PASS",
        "read_only": True,
        "evidence_scope": "runtime_transport",
        **SCOPE,
        "checks": [
            {
                "name": "rag_hybrid_query",
                "status": "PASS",
                "evidence": {
                    "hit_count": 1,
                    "annotations_sha256": quality.advisory_digest(rows),
                    "hybrid_chunk_ids": ["unit-hit"],
                    "ranking_trace": [{"chunk_id": "unit-hit"}],
                },
            }
        ],
    }
    transport = {"status": "PASS_TRANSPORT", "read_only": True, "transport": [result]}
    assert quality.measure(*sample, transport)["transport_matched"]
    rows[0]["score"] = 0.1
    with pytest.raises(quality.InvalidCapture, match="transport_hits_mismatch"):
        quality.measure(*sample, transport)
    del rows[0]["score"]
    result["checks"][0]["evidence"]["hybrid_chunk_ids"] = ["other"]
    with pytest.raises(quality.InvalidCapture, match="transport_hits_mismatch"):
        quality.measure(*sample, transport)
    result["query_sha256"] = "0" * 64
    with pytest.raises(quality.InvalidCapture, match="transport_query_mismatch"):
        quality.measure(*sample, transport)


def test_cli_never_prints_captured_text_or_identifiers(sample, monkeypatch, tmp_path, capsys):
    judgments, captures, approvals = sample
    args = []
    for name, value in (("judgments", judgments), ("observations", captures)):
        path = tmp_path / name
        path.write_text(json.dumps(value), encoding="utf-8")
        args.extend(["--" + name, str(path)])
    path = tmp_path / "manifest"
    monkeypatch.setattr(reviews, "MANIFEST_PATH", path)
    path.write_text(json.dumps(manifest_of(*approvals.values())), encoding="utf-8")
    assert quality.main(args) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["answers_certified"] is False and report["evidence_scope"] == "offline_capture"
    assert not any(
        token in json.dumps(report, ensure_ascii=False)
        for token in (ANSWER, SCOPE["tenant_id"], "placeholder", "unit-hit", "example.invalid")
    )
    path.write_text('{"approvals": [], "approvals": []}', encoding="utf-8")
    with pytest.raises(reviews.ApprovalManifestError, match="duplicate"):
        reviews.load_manifest(path)
    assert quality.main(args) == 3 and json.loads(capsys.readouterr().out)["status"] == "HOLD"


@pytest.mark.parametrize(
    "spatial",
    [
        "invalid",
        {"field_id": "other"},
        {"tenant_id": "other"},
        {"crop": "other"},
        {"region": "other"},
        {"jurisdiction": "other"},
    ],
)
def test_conflicting_nested_scope_blocks_approved_citation(sample, spatial):
    hit = sample[1]["queries"][0]["advisor"]["annotations"]["rag"][0]
    hit["spatial_scope"] = spatial
    assert quality.measure(*sample)["status"] == "HOLD"
    hit["spatial_scope"] = dict(SCOPE)
    assert quality.measure(*sample)["status"] == "MEASURED"


def test_returned_only_judgments_do_not_verify_corpus_coverage(sample):
    judgments, captures, approvals = sample
    # Reviewing only the returned excerpt omits the independently known miss.
    judgments["queries"][0]["labels"] = judgments["queries"][0]["labels"][:1]
    result = quality.measure(judgments, captures, approvals)
    assert result["ranking_macro"]["recall_at_k"] == 1
    assert result["ranking_evidence_scope"] == "supplied_judgments_only"
    assert result["ranking_corpus_coverage_verified"] is False
