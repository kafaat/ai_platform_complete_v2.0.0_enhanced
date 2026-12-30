"""Ranking, eligibility and answer support must all agree within each judged cutoff."""

import time
from copy import deepcopy

import pytest
from test_advisor_rag_release import pilot, transport  # noqa:F401

from scripts.runtime.advisor_retrieval_quality import measure
from scripts.staging import advisor_rag_release as release
from scripts.staging import advisor_rank_lab as lab
from shared.ai.structured_advisory import digest
from tests_v9.test_advisor_retrieval_quality import sample  # noqa:F401

pytestmark = pytest.mark.unit


def test_first_k_results_must_include_reviewed_support_for_each_answer(pilot):
    _, _, (j, o, t, a) = pilot
    j["k"] = 1
    original = o["queries"][0]["search"]["annotations"][0]
    decoy = {
        **original,
        "chunk_id": "decoy",
        "text": "No evidence support here.",
        "content_digest": release.reviews.content_digest("No evidence support here."),
    }
    j["queries"][0]["labels"].append(
        {
            **j["queries"][0]["labels"][0],
            "chunk_id": "decoy",
            "content_digest": decoy["content_digest"],
            "relevance": 0,
            "supports_answer": False,
        }
    )
    o["queries"][0]["search"]["annotations"].insert(0, decoy)
    t = transport(o)
    e = t["transport"][0]["checks"][0]["evidence"]
    e["hybrid_chunk_ids"].insert(0, "decoy")
    e["ranking_trace"].insert(0, {"chunk_id": "decoy"})
    result = measure(j, o, a, t)
    assert result["status"] == "HOLD" and result["citation_precision"] == 1
    assert result["queries_with_supported_citation_at_k"] == 0
    with pytest.raises(ValueError, match="field_measurement_missing"):
        release.prepare(j, o, t, a, 3600, time.time())
    j["k"] = 2
    assert measure(j, o, a, t)["queries_with_supported_citation_at_k"] == 1


def test_one_good_query_cannot_offset_an_unanswered_query(sample):
    j, o, a = sample
    for rows in (j, o):
        extra = deepcopy(rows["queries"][0])
        extra["query_sha256"] = digest(["another question"])
        rows["queries"].append(extra)
    o["queries"][1]["advisor"]["annotations"]["rag"] = []
    result = measure(j, o, a)
    assert result["queries_with_supported_citation_at_k"] == 1 and result["query_count"] == 2
    assert "query_without_supported_citation_at_k" in result["blockers"]


@pytest.mark.parametrize(
    "failure", ["other_tenant", "changed_text", "profile", "negative", "promotion"]
)
def test_rank_probe_rejects_cross_scope_mutation_or_approval(failure, monkeypatch):
    samples = [
        dict(chunk_id=str(i), text=t[0], tenant_id="t", field_id="f")
        for i, t in enumerate(lab.TOPICS)
    ]

    def lookup(scope):
        hit = samples[0].copy()
        if failure == "other_tenant":
            hit["tenant_id"] = "other"
        if failure == "changed_text":
            hit["text"] = "other"
        return {
            "annotations": [hit],
            "profile_sha256": "foreign" if failure == "profile" else "profile",
        }

    if failure == "promotion":
        monkeypatch.setattr(
            lab, "partition_generation_references", lambda items, **kwargs: (items, [])
        )
    with pytest.raises(ValueError):
        lab.evaluate(samples, "t", "f", lookup, "profile")
