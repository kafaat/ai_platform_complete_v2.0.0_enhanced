"""Full inventory admission; live candidate writes have a separate native witness."""

import copy
import importlib
import json
import runpy
import sys
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

pytestmark = pytest.mark.unit
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "services/sahool-platform"))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "services/rag-retrieval"))
pq = importlib.import_module("core.rag.production_qdrant")
reindex = importlib.import_module("reindex_manifest")


def spec():
    return reindex.ReindexSpec("source", "sahool_rag_reindex_v1", "v1", "a" * 64, "b" * 64)


def row(cid, tenant):
    c = pq.KnowledgeChunk(
        chunk_id=cid,
        tenant_id=tenant,
        text="ري القمح",
        source_type="uploaded_document",
        document_id=cid,
        chunk_index=0,
        total_chunks=1,
        metadata={
            "evidence_level": "document",
            "source_uri": "fixture://reindex",
            "source_revision": "v1",
        },
    )
    return (pq.canonical_storage_point_id(cid, tenant_id=tenant), c.payload)


def test_complete_inventory_includes_uploads_tenants_and_quarantine():
    rows = [row("upload-a", "a"), row("upload-b", "b"), row("seed:1", "__seed_quarantine__")]
    before = copy.deepcopy(rows)
    result = reindex.inventory(rows, spec())
    assert result["point_count"] == 3
    assert result["readable_point_count"] == 2
    assert result["quarantined_point_count"] == 1
    assert result["tenants"] == {"a": 1, "b": 1, "__seed_quarantine__": 1}
    assert reindex.inventory(list(reversed(rows)), spec()) == result
    assert rows == before


def test_logical_collision_within_a_tenant_is_not_silently_overwritten():
    with pytest.raises(ValueError, match="collision"):
        reindex.inventory([row("same", "a"), row("same", "a")], spec())


def test_same_chunk_id_in_two_tenants_is_two_identities_not_an_overwrite():
    """R-H14: ``chunk_id`` نفسه لمستأجِرَين نقطتان مختلفتان — لا تصادم ولا كتابةَ فوق."""
    a, b, seeded = row("same", "a"), row("same", "b"), row("same", "__seed_quarantine__")
    assert len({a[0], b[0], seeded[0]}) == 3
    result = reindex.inventory([a, b, seeded], spec())
    assert result["tenants"] == {"__seed_quarantine__": 1, "a": 1, "b": 1}


def test_tenant_row_stored_at_the_public_formula_id_is_noncanonical():
    _, payload = row("seed:1", "a")
    public_id = pq.canonical_storage_point_id("seed:1", tenant_id="__global__")
    with pytest.raises(ValueError, match="noncanonical"):
        reindex.inventory([(public_id, payload)], spec())


def test_noncanonical_point_identity_requires_existing_migration_plan():
    _, payload = row("document", "a")
    with pytest.raises(ValueError, match="noncanonical"):
        reindex.inventory([("legacy-point", payload)], spec())


def test_empty_and_partial_inventory_never_qualify():
    with pytest.raises(ValueError, match="empty"):
        reindex.inventory([], spec())
    with pytest.raises(ValueError, match="truncated"):
        reindex.inventory([row("a", "a"), row("b", "b")], replace(spec(), max_points=1))


def test_payload_drift_changes_reviewed_inventory_digest():
    old = [row("upload", "a")]
    changed = copy.deepcopy(old)
    changed[0][1]["metadata"]["source_revision"] = "v2"
    assert (
        reindex.inventory(old, spec())["payload_digest"]
        != reindex.inventory(changed, spec())["payload_digest"]
    )


@pytest.mark.parametrize(
    "field,value",
    [
        ("target_collection", "sahool_agri_kb"),
        ("revision", ""),
        ("model_digest", "latest"),
        ("expected_source_payload_digest", "unknown"),
        ("document_prefix", "arbitrary:"),
        ("max_points", 0),
    ],
)
def test_unpinned_or_unsafe_spec_is_rejected(field, value):
    with pytest.raises(ValueError):
        replace(spec(), **{field: value})


def test_parseable_flat_tenant_payload_is_not_admitted_for_reindex():
    point, payload = row("flat", "a")
    payload["tenant_id"] = payload["metadata"].pop("tenant_id")
    assert pq.KnowledgeChunk.from_payload(payload).tenant_id == "a"
    with pytest.raises(ValueError, match="noncanonical payload"):
        reindex.inventory([(point, payload)], spec())


@pytest.mark.parametrize(
    ("profile", "size", "can_create"),
    [
        (reindex.NOMIC_PROFILE, 8, False),
        (reindex.NOMIC_PROFILE, 768, True),
        (reindex.LEGACY_PROFILE, 8, True),
    ],
)
def test_shadow_index_checks_profile_dimension_before_creating_collection(
    profile, size, can_create
):
    rows = [row("reviewed-document", "tenant-a")]
    preparation = spec()
    if profile == reindex.NOMIC_PROFILE:
        preparation = replace(
            preparation,
            retrieval_profile=profile,
            model_digest=reindex.NOMIC_DIGEST,
            document_prefix="search_document: ",
        )
    preparation = replace(
        preparation,
        expected_source_payload_digest=reindex.inventory(rows, preparation)["payload_digest"],
    )
    source = SimpleNamespace(
        collection=preparation.source_collection,
        base_url="http://fixture",
        api_key=None,
        timeout_s=1.0,
        scroll_payloads=Mock(return_value=rows),
        collection_point_count=Mock(return_value=len(rows)),
        _request=Mock(return_value={"status": "ok", "result": {"aliases": []}}),
    )
    target = SimpleNamespace(
        probe_collection=Mock(return_value=pq.CollectionProbeStatus.NOT_FOUND),
        _request=Mock(side_effect=RuntimeError("fixture stopped at collection creation")),
        ensure_tenant_payload_index=Mock(),
    )
    embedder = SimpleNamespace(embed=Mock(return_value=[0.2] * size))

    if can_create:
        expected_error, message = RuntimeError, "fixture stopped at collection creation"
    else:
        expected_error, message = ValueError, "Nomic embedding dimension mismatch"
    with pytest.raises(expected_error, match=message):
        reindex.prepare_shadow_reindex(
            source, embedder, preparation, client_factory=Mock(return_value=target)
        )

    if can_create:
        target._request.assert_called_once_with(
            "PUT",
            f"/collections/{preparation.target_collection}",
            {"vectors": {"size": size, "distance": "Cosine"}},
        )
    else:
        target._request.assert_not_called()
    target.ensure_tenant_payload_index.assert_not_called()
    source._request.assert_called_once_with("GET", "/aliases")
    embedder.embed.assert_called_once_with(preparation.document_prefix + "ري القمح")


def _run_cli(monkeypatch, tmp_path, mode, spec_data, rows):
    command = Path(__file__).resolve().parents[1] / "services/qdrant-seed/reindex.py"
    spec_path = tmp_path / "spec.json"
    output = tmp_path / "inventory.json"
    spec_path.write_text(json.dumps(spec_data), encoding="utf-8-sig")
    monkeypatch.setenv("RAG_REINDEX_QDRANT_URL", "http://fixture")
    monkeypatch.delenv("RAG_REINDEX_OLLAMA_URL", raising=False)
    client = Mock()
    client.scroll_payloads.return_value = rows
    client.collection_point_count.return_value = len(rows)
    monkeypatch.setattr("runtime_transport.ReindexQdrantClient", Mock(return_value=client))
    monkeypatch.setattr(
        sys, "argv", [str(command), mode, "--spec", str(spec_path), "--output", str(output)]
    )
    # The CLI adjusts the import path on startup. Avoid leaking that to other tests.
    monkeypatch.setattr(sys, "path", sys.path.copy())
    runpy.run_path(str(command), run_name="__main__")
    assert [call[0] for call in client.method_calls] == [
        "scroll_payloads",
        "collection_point_count",
    ]
    return json.loads(output.read_text(encoding="utf-8"))


def test_inspect_before_digest_is_known_reports_quarantine_without_authorizing_it(
    monkeypatch, tmp_path
):
    rows = [row(f"seed:{i}", pq.SEED_QUARANTINE_TENANT) for i in range(64)]
    result = _run_cli(monkeypatch, tmp_path, "--inspect", {"source_collection": "source"}, rows)
    assert result["read_only"] is True
    assert result["source_collection"] == "source"
    assert result["point_count"] == result["quarantined_point_count"] == 64
    assert result["readable_point_count"] == 0
    assert result["payload_digest"] == reindex.inventory(rows, spec())["payload_digest"]


def test_prepare_cli_still_requires_reviewed_digest(monkeypatch, tmp_path):
    full_spec = {**vars(spec()), "model": "nomic-embed-text"}
    del full_spec["expected_source_payload_digest"]
    with pytest.raises(TypeError, match="expected_source_payload_digest"):
        _run_cli(monkeypatch, tmp_path, "--prepare-shadow", full_spec, [])
    assert not (tmp_path / "inventory.json").exists()


@pytest.mark.parametrize("include_blank", [True, False])
def test_quarantine_and_blank_chunks_never_start_shadow_writes(include_blank):
    rows = [row("seed:1", pq.SEED_QUARANTINE_TENANT)]
    if include_blank:
        point, payload = row("blank", "tenant")
        payload["page_content"] = " "
        del payload["metadata"]["content_digest"]
        rows.append((point, pq.KnowledgeChunk.from_payload(payload).payload))
    before = copy.deepcopy(rows)
    reviewed = replace(
        spec(), expected_source_payload_digest=reindex.inventory(rows, spec())["payload_digest"]
    )
    source = Mock(collection=reviewed.source_collection)
    source._request.return_value = {"status": "ok", "result": {"aliases": []}}
    source.scroll_payloads.return_value = rows
    source.collection_point_count.return_value = len(rows)
    embedder, factory = Mock(), Mock()
    with pytest.raises(ValueError, match="no active readable content"):
        reindex.prepare_shadow_reindex(source, embedder, reviewed, client_factory=factory)
    embedder.embed.assert_not_called()
    factory.assert_not_called()
    source._request.assert_called_once_with("GET", "/aliases")
    assert rows == before


@pytest.mark.parametrize(
    "marker,value",
    [
        ("source_type", "legacy_seed_quarantine"),
        ("provenance_status", "legacy_unverified_quarantine"),
        ("source_uri", "sahool://seed-quarantine/1"),
    ],
)
def test_relabelled_legacy_seed_cannot_enter_shadow_as_tenant_document(marker, value):
    point, payload = row("seed:1", "tenant")
    payload["metadata"][marker] = value
    with pytest.raises(ValueError, match="quarantine"):
        reindex.inventory([(point, payload)], spec())
