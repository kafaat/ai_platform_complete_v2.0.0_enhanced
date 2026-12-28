import hashlib
import json
from unittest.mock import Mock

import pytest

from scripts.runtime import v27_advisor_probe as probe

pytestmark = pytest.mark.unit
TENANT = "00000000-0000-0000-0000-000000000101"
ARGS = [
    "--verify",
    "--field-id",
    "fld_1",
    "--tenant-id",
    TENANT,
    "--crop",
    "wheat",
    "--query",
    "القمح",
    "--query",
    "wheat",
]
READY = {"rag_http": 200, "advisor_http": 200, "operational": True}
PASS = {
    "status": "PASS",
    "tenant_id": TENANT,
    "field_id": "fld_1",
    "read_only": True,
    "evidence_scope": "runtime_transport",
    "checks": [
        {
            "name": "rag_hybrid_query",
            "status": "PASS",
            "evidence": {"ranking_trace": [{"dense_rank": 1}]},
        }
    ],
}


@pytest.fixture
def calls(monkeypatch):
    monkeypatch.setattr(probe, "local_host", lambda: "local")
    monkeypatch.setattr(probe, "target", lambda _: "a" * 64)
    mock = Mock()
    monkeypatch.setattr(probe, "execute", mock)
    return mock


@pytest.mark.parametrize(
    "change", [{"rag_http": 503}, {"advisor_http": 503}, {"operational": False}, {"operational": 1}]
)
def test_no_certification_before_readiness(calls, change):
    calls.side_effect = [{**READY, **change}]
    assert probe.main(ARGS) == 2
    assert calls.call_count == 1


def test_read_only_default(calls, capsys):
    calls.side_effect = [READY]
    assert probe.main([]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "READINESS_ONLY"
    assert calls.call_count == 1


def test_pass_is_transport_only(calls, capsys):
    calls.side_effect = [READY, PASS, PASS]
    assert probe.main(ARGS) == 0
    receipt = json.loads(capsys.readouterr().out)
    assert receipt["status"] == "PASS_TRANSPORT" and not receipt["answers_certified"]
    assert len(receipt["transport"]) == 2
    assert [r["query_sha256"] for r in receipt["transport"]] == [
        hashlib.sha256(q.encode()).hexdigest() for q in ("القمح", "wheat")
    ]
    assert all(r["crop"] == "wheat" for r in receipt["transport"])
    for call in calls.call_args_list[1:]:
        assert "--require-generation" not in call.args
        assert "--field-id=fld_1" in call.args


@pytest.mark.parametrize(
    "overrides", [{"read_only": False}, {"status": "FAIL"}, {"field_id": "other"}, {"checks": []}]
)
def test_wrong_scope_or_insufficient_transport_stops(calls, overrides):
    calls.side_effect = [READY, {**PASS, **overrides}]
    assert probe.main(ARGS) == 2
    assert calls.call_count == 2


def test_no_implicit_field(calls):
    assert probe.main(["--verify"]) == 2
    assert not calls.called


def test_remote_directory_refused(monkeypatch):
    monkeypatch.setattr(
        probe,
        "docker",
        Mock(
            side_effect=[
                "a" * 64,
                json.dumps({"com.docker.compose.project.working_dir": "relative"}),
            ]
        ),
    )
    with pytest.raises(probe.Blocked):
        probe.target("local")


@pytest.mark.parametrize(
    "case", ["matching", "wrong_revision", "stale", "missing_observation", "expired", "non_finite"]
)
def test_observe_requires_same_current_profile(case, monkeypatch, capsys):
    import io
    import urllib.request

    identity = {
        "basis": "profile_bound",
        "retrieval_profile": "nomic-ar-seed-v1",
        "embedding_model_digest": "a" * 64,
        "reindex_revision": "r7",
    }
    rag = {
        "service": "rag-retrieval",
        "status": "ready",
        "embedding_contract_parity": True,
        "collection_vector_schema_parity": True,
        "sparse_index_hydrated": True,
        "sparse_index_count": 8,
        "embedding_space_identity": identity,
        "profile_index_revalidation": {"age_seconds": 0.2, "refresh_interval_seconds": 10},
    }
    observed = {"embedding_space_identity": dict(identity), "status": "ready", "reason": None}
    ai = {
        "service": "ai-agronomist",
        "status": "ready",
        "dependencies": {"rag": True, "knowledge_graph": True, "guardrails": True},
        "details": {"rag": observed},
    }
    if case == "wrong_revision":
        observed["embedding_space_identity"]["reindex_revision"] = "old"
    if case == "stale":
        observed["reason"] = "profile_revalidation_stale"
    if case == "missing_observation":
        ai.pop("details")
    if case == "expired":
        rag["profile_index_revalidation"]["age_seconds"] = 10
    if case == "non_finite":
        rag["profile_index_revalidation"]["refresh_interval_seconds"] = float("inf")

    def body(doc):
        stream = io.BytesIO(json.dumps(doc).encode())
        stream.status = 200
        return stream

    client = Mock()
    client.open.side_effect = [body(rag), body(ai)]
    monkeypatch.setattr(urllib.request, "build_opener", lambda *a: client)
    probe._observe()
    assert json.loads(capsys.readouterr().out)["operational"] is (case == "matching")


def test_unavailable_rag_does_not_report_measured_embedding_mismatch(monkeypatch, capsys):
    import urllib.error
    import urllib.request

    client = Mock()
    client.open.side_effect = urllib.error.HTTPError("local", 503, "unavailable", {}, None)
    monkeypatch.setattr(urllib.request, "build_opener", lambda *a: client)
    probe._observe()
    receipt = json.loads(capsys.readouterr().out)
    assert receipt["operational"] is False
    assert receipt["embedding_parity"] is None
    assert receipt["sparse_count"] is None
