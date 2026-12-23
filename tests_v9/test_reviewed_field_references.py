"""Reviewed excerpt transport, with the real canonical handler and a memory store."""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
from types import SimpleNamespace

import httpx
import pytest
from fastapi import HTTPException

from scripts.staging import ingest_approved_references as cli
from shared.ai import reviewed_references as reviewed
from shared.ai.reference_approvals import content_digest, index_approvals
from shared.ai.seed_claims import partition_generation_references
from tests_v9.service_module import received_request
from tests_v9.test_local_ai_rag_upload_field_scope import Stack, _compile
from tests_v9.test_reference_approval_manifest import approval_record, manifest_of

pytestmark = pytest.mark.unit
FILENAME = "reviewed.sahool-ref.json"
SCOPE = {"field_id": "F1", "crop": "طماطم", "region": "صنعاء", "country": "YE"}
TEXT = "  نص اختباري فقط للري irrigation example.\n"


def row(text=TEXT, revision="unit-v1"):
    return {
        "page_content": text,
        "metadata": {
            "tenant_id": "tenant-a",
            "field_id": "F1",
            "crop": SCOPE["crop"],
            "region": SCOPE["region"],
            "source_revision": revision,
            "source_uri": "https://example.invalid/fixture",
            "jurisdiction": "YE",
            "content_digest": content_digest(text),
            "license": "unit test only",
        },
    }


def approve(monkeypatch, *rows, until="2099-12-31", locator="unit-test"):
    records = []
    for entry in rows:
        meta = entry["metadata"]
        record = approval_record(
            entry["page_content"],
            meta["source_revision"],
            reviewed_on="2025-01-16",
            valid_until=until,
            applicability={"crops": ["tomato"], "regions": ["صنعاء"], "jurisdiction": "YE"},
        )
        record["source"].update(
            source_uri=meta["source_uri"], license=meta["license"], locator=locator
        )
        records.append(record)
    approvals = index_approvals(manifest_of(*records))
    monkeypatch.setattr(reviewed, "shipped_approvals", lambda: approvals)
    return approvals


def raw(*rows):
    return json.dumps(rows, ensure_ascii=False).encode()


def test_exact_excerpt_survives_sparse_rebuild_and_scope(monkeypatch, tmp_path):
    approvals = approve(monkeypatch, row())
    stack = Stack(owner_reply=httpx.Response(200, json=SCOPE))
    bundle = {FILENAME: raw(row())}
    result = stack.upload(tmp_path, bundle, field_id="F1")
    assert result["reviewed_receipts"][0]["revision"] == "unit-v1"
    assert stack.upload(tmp_path, bundle, field_id="F1")["chunks"] == 1
    assert len(stack.stored()) == 1
    retriever = stack.rag._retriever
    assert retriever.rebuild_sparse_index()["loaded_chunks"] == 1
    assert not stack.search(TEXT, field_id="F2")
    assert not stack.search(TEXT, field_id="F1", tenant="tenant-b")
    assert not stack.search(TEXT, field_id="F1", crop="wheat")
    assert stack.stored()[0]["metadata"]["prescriptive_eligible"] is False
    for query in ("للري", "irrigation"):
        (hit,) = retriever.retrieve(
            query, tenant_id="tenant-a", filters={**SCOPE, "crop": "tomato"}
        )
        annotation = hit.as_annotation()
        assert annotation["decision_authority"] == "none"
        assert annotation["retrieval"]["dense_rank"] == 1
        assert annotation["retrieval"]["bm25_rank"] == 1
        assert annotation["text"] == TEXT and annotation["section"] == "unit-test"
        for key in ("publisher", "section", "source_uri", "source_revision", "license"):
            assert annotation[key]
        good, held = partition_generation_references(
            [annotation], approvals=approvals, crop="tomato", region="صنعاء", jurisdiction="YE"
        )
        assert good == [annotation] and held == []


@pytest.mark.parametrize("label", ["ذرة صفراء", "الذرة الشامية", "corn", "maize"])
def test_registry_label_is_searchable_by_the_owner_crop_card(monkeypatch, tmp_path, label):
    from core.crop_intelligence.knowledge_layer import compose_advisor_crop_reference

    scope = {**SCOPE, "crop": label}
    entry = row()
    entry["metadata"]["crop"] = label
    approvals = approve(monkeypatch, entry)
    next(iter(approvals.values()))["applicability"]["crops"] = ["maize"]
    stack = Stack(owner_reply=httpx.Response(200, json=scope))
    card = compose_advisor_crop_reference(scope, {"crops": [label]})
    assert card["crop_id"] == "maize"
    stack.upload(tmp_path, {FILENAME: raw(entry)}, field_id="F1")
    assert stack.rag._retriever.rebuild_sparse_index()["loaded_chunks"] == 1
    assert stack.stored()[0]["metadata"]["crop"] == card["crop_id"]
    query = {"field_id": "F1", "crop": card["crop_id"]}
    assert len(stack.search("irrigation", **query)) == 1
    assert not stack.search("irrigation", tenant="tenant-b", **query)
    assert not stack.search("irrigation", field_id="F2", crop="maize")
    other_season = compose_advisor_crop_reference(scope, {"crops": ["قمح"]})
    assert other_season["crop_id"] == "wheat"
    assert not stack.search("irrigation", field_id="F1", crop=other_season["crop_id"])


@pytest.mark.parametrize(
    "label,approved",
    [("طماطم", "طماطم"), ("ذرة صفراء", "wheat"), ("unlisted crop", "unlisted crop")],
)
def test_missing_or_unapproved_canonical_crop_blocks_publication(
    monkeypatch, tmp_path, label, approved
):
    entry = row()
    entry["metadata"]["crop"] = label
    approvals = approve(monkeypatch, entry)
    next(iter(approvals.values()))["applicability"]["crops"] = [approved]
    stack = Stack(owner_reply=httpx.Response(200, json={**SCOPE, "crop": label}))
    with pytest.raises(HTTPException) as error:
        stack.upload(tmp_path, {FILENAME: raw(entry)}, field_id="F1")
    assert error.value.status_code == 422
    assert not stack.ingest_calls and not stack.stored()


def test_new_revision_replaces_only_its_locator(monkeypatch, tmp_path):
    stack = Stack(owner_reply=httpx.Response(200, json=SCOPE))
    new = row("second synthetic revision", "unit-v2")
    for record in (row(), new):
        approve(monkeypatch, record)
        stack.upload(tmp_path, {FILENAME: raw(record)}, field_id="F1")
    assert [p["page_content"] for p in stack.stored()] == [new["page_content"]]


@pytest.mark.parametrize(
    "bad",
    [
        {"tenant_id": "__seed_quarantine__"},
        {"tenant_id": "tenant-b"},
        {"field_id": "F2"},
        {"region": "elsewhere"},
        {"crop": "wheat"},
        {"license": "different"},
        {"source_uri": "https://example.org"},
        {"source_revision": "v2"},
        {"jurisdiction": "other"},
        {"content_digest": "0" * 64},
        {"prescriptive_eligible": True},
        {"chunk_id": "seed:100"},
        {"claim_verification": "not_verified_against_original"},
        {"source_type": "legacy_seed_quarantine"},
    ],
)
def test_any_bad_row_blocks_entire_bundle(monkeypatch, tmp_path, bad):
    approve(monkeypatch, row())
    stack = Stack(owner_reply=httpx.Response(200, json=SCOPE))
    other = row()
    other["metadata"].update(bad)
    with pytest.raises(HTTPException) as failure:
        stack.upload(tmp_path, {FILENAME: raw(row(), other)}, field_id="F1")
    assert failure.value.status_code == 422
    assert not stack.ingest_calls and not stack.stored()


def test_no_silent_downgrade_to_regular_upload(monkeypatch, tmp_path):
    stack = Stack(owner_reply=httpx.Response(200, json=SCOPE))
    approve(monkeypatch, row())
    for files, field in (
        ({FILENAME: raw(row())}, None),
        ({FILENAME: raw(row()), "a.txt": b"tenant upload"}, "F1"),
        ({FILENAME: raw(row(), row())}, "F1"),
        ({FILENAME: raw({**row(), "page_content": TEXT.strip()})}, "F1"),
    ):
        with pytest.raises(HTTPException):
            stack.upload(tmp_path, files, field_id=field)
    assert not stack.ingest_calls and not stack.stored()


def test_approval_and_live_field_required(monkeypatch):
    bundle = raw(row())
    approve(monkeypatch)
    with pytest.raises(ValueError, match="reviewed_approvals_missing"):
        reviewed.reviewed_chunks(bundle, "tenant-a", SCOPE)
    approve(monkeypatch, row(), until="2025-02-01")
    with pytest.raises(ValueError, match="approval_expired"):
        reviewed.reviewed_chunks(bundle, "tenant-a", SCOPE)
    approve(monkeypatch, row())
    for changes in (
        {"crop": ""},
        {"region": "elsewhere"},
        {"crop": "wheat"},
        {"country": ""},
        {"country": "other"},
    ):
        with pytest.raises(ValueError):
            reviewed.reviewed_chunks(bundle, "tenant-a", {**SCOPE, **changes})


def test_reserved_quarantine_cannot_be_written(monkeypatch):
    module = _compile(
        {"_validate_tenant_id", "_GLOBAL_REFERENCE_TENANT", "_TENANT_RE"},
        {"re": re, "HTTPException": HTTPException},
    )
    tenant = "__seed_quarantine__"
    with pytest.raises(HTTPException) as failure:
        module["_validate_tenant_id"](tenant)
    assert failure.value.status_code == 403
    approve(monkeypatch, row())
    (chunk,) = reviewed.reviewed_chunks(raw(row()), "tenant-a", SCOPE)
    stack = Stack(owner_reply=httpx.Response(200, json=SCOPE))
    chunk["tenant_id"] = chunk["metadata"]["tenant_id"] = tenant
    with pytest.raises(HTTPException) as failure:
        asyncio.run(
            stack.rag.ingest(
                stack.rag.IngestRequest(chunks=[chunk]),
                received_request("/v1/ingest", {"X-Tenant-Id": tenant}),
                x_tenant_id=tenant,
                _token=None,
            )
        )
    assert failure.value.status_code == 403 and not stack.stored()


def test_cli_only_confirms_bound_receipts(monkeypatch, tmp_path, capsys):
    path = tmp_path / "bundle.json"
    path.write_bytes(raw(row()))
    args = [
        "--tenant-id",
        "tenant-a",
        "--field-id",
        "F1",
        "--crop",
        "طماطم",
        "--region",
        "صنعاء",
        "--jurisdiction",
        "YE",
        "--payloads",
        str(path),
    ]
    calls = []
    stack = Stack(owner_reply=httpx.Response(200, json=SCOPE))
    digest = hashlib.sha256(cli.MANIFEST_PATH.read_bytes()).hexdigest().encode()
    approve(monkeypatch, row())
    (receipt,) = stack.upload(tmp_path, {FILENAME: raw(row())}, field_id="F1")["reviewed_receipts"]
    answer = {"status": "ingested", "chunks": 1, "rejected": 0, "reviewed_receipts": [receipt]}

    monkeypatch.setattr(cli.runtime, "local_host", lambda: "--host=unix:///var/run/docker.sock")
    ids = {}
    directory = cli.ROOT

    def docker(*args):
        if "ps" in args:
            cid = hashlib.sha256(args[-1].encode()).hexdigest()
            ids[cid] = args[-1]
            return cid
        assert "inspect" in args
        return json.dumps(
            {
                "com.docker.compose.project": "v27",
                "com.docker.compose.service": ids[args[-1]],
                "com.docker.compose.oneoff": "False",
                "com.docker.compose.project.working_dir": str(directory),
            }
        )

    monkeypatch.setattr(cli.runtime, "docker", docker)

    def fake(command, **kwargs):
        calls.append(command)
        if kwargs["input"]:
            assert ids[command[4]] == "sahool-local-ai-rag" and kwargs["input"] == path.read_bytes()
            assert TEXT not in " ".join(command)
            return SimpleNamespace(returncode=0, stdout=json.dumps(answer).encode())
        return SimpleNamespace(returncode=0, stdout=digest)

    monkeypatch.setattr(cli.subprocess, "run", fake)
    assert cli.main(args) == 0 and calls == []
    assert cli.main([*args, "--apply"]) == 0 and len(calls) == 4
    receipt_output = json.loads(capsys.readouterr().out.splitlines()[-1])
    assert receipt_output["status"] == "PUBLICATION_CONFIRMED"
    assert receipt_output["crop_id"] == "tomato"
    for change in ({"revision": "v2"}, {"tenant_id": "other"}, {"superseded": True}):
        answer["reviewed_receipts"] = [{**receipt, **change}]
        assert cli.main([*args, "--apply"]) == 3
    directory = tmp_path
    attempts = len(calls)
    assert cli.main([*args, "--apply"]) == 3 and len(calls) == attempts
    assert "unexpected_project_directory_or_replica" in capsys.readouterr().out
    directory = cli.ROOT
    digest = b"different"
    assert cli.main([*args, "--apply"]) == 3
    assert "deployed_manifest_mismatch" in capsys.readouterr().out


def test_qualification_rejects_reserved_tenant_before_reading_payloads(tmp_path):
    from scripts.staging import advisor_lab_inputs

    args = SimpleNamespace(
        tenant_id="__seed_quarantine__",
        crop="c",
        region="r",
        jurisdiction="YE",
        approvals=cli.MANIFEST_PATH,
        payloads=tmp_path / "missing.json",
    )
    status, output = advisor_lab_inputs.check_inputs(args)
    assert status == 2 and "reserved_tenant" in output["blockers"]


def test_concurrent_active_approvals_require_distinct_locators(monkeypatch):
    first, second = row(), row("other reviewed paragraph in the same chapter")
    approve(monkeypatch, first, second)
    for item in (first, second):
        with pytest.raises(ValueError, match="ambiguous_reviewed_locator"):
            reviewed.reviewed_chunks(raw(item), "tenant-a", SCOPE)


@pytest.mark.parametrize(
    "change", [{"country": "other"}, {"region": "alternate"}, {"crop": "other"}]
)
def test_owner_must_confirm_requested_scope_even_when_both_approved(monkeypatch, tmp_path, change):
    approvals = approve(monkeypatch, row())
    scope = next(iter(approvals.values()))["applicability"]
    scope["crops"].append("other")
    scope["regions"].append("alternate")
    stack = Stack(owner_reply=httpx.Response(200, json={**SCOPE, **change}))
    with pytest.raises(HTTPException):
        stack.upload(tmp_path, {FILENAME: raw(row())}, field_id="F1")
    assert not stack.ingest_calls


def test_legacy_query_excludes_approved_rows_without_revalidation(monkeypatch):
    from tests_v9.test_local_ai_rag_sources_and_upload_cleanup import _query

    meta = {"field_id": "F1", "source_class": "curated_reference", "approval_id": "review"}
    assert _query(monkeypatch, [meta], "must not be used")["sources"] == []


def test_internal_routes_never_target_a_remote_or_versioned_collection():
    routes = {
        "FIELD_SERVICE_URL": "http://sahool-field-management:8000",
        "RAG_RETRIEVAL_URL": "http://sahool-rag-retrieval:8000",
        "COLLECTION_NAME": "sahool_agri_kb",
    }
    assert cli._local_routes("sahool-local-ai-rag", routes)
    for key in [*routes, "RAG_REINDEX_PROFILE_MANIFEST"]:
        assert not cli._local_routes("sahool-local-ai-rag", {**routes, key: "https://example.org"})


def test_crop_aliases_replace_the_same_reviewed_document(monkeypatch, tmp_path):
    first = row(revision="unit-v0")
    second = row(text=TEXT + " Updated reviewed guidance.", revision="unit-v1")
    first["metadata"]["crop"] = "corn"
    second["metadata"]["crop"] = "maize"
    # Only the latest revision is active at this locator after the replacement.
    first_approvals = approve(monkeypatch, first)
    next(iter(first_approvals.values()))["applicability"]["crops"] = ["maize"]
    stack = Stack(owner_reply=httpx.Response(200, json={**SCOPE, "crop": "corn"}))
    stack.upload(tmp_path, {FILENAME: raw(first)}, field_id="F1")
    first_id = stack.stored()[0]["metadata"]["document_id"]
    stack.owner_reply = httpx.Response(200, json={**SCOPE, "crop": "maize"})
    stack.upload(tmp_path, {FILENAME: raw(first)}, field_id="F1")
    assert len(stack.stored()) == 1
    assert stack.stored()[0]["metadata"]["document_id"] == first_id

    approvals = approve(monkeypatch, second)
    next(iter(approvals.values()))["applicability"]["crops"] = ["maize"]
    stack.upload(tmp_path, {FILENAME: raw(second)}, field_id="F1")
    assert len(stack.stored()) == 1
    assert stack.stored()[0]["metadata"]["document_id"] == first_id
    assert stack.stored()[0]["metadata"]["source_revision"] == "unit-v1"
