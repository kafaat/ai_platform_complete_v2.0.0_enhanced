"""local-ai-rag: a refusal cites nothing, global chunks cite their real source, temp files go.

- ``query_rag`` returned every retrieved chunk as ``sources`` even when the model answered
  with the grounded refusal, and cited ``__global__`` reference chunks (which carry
  ``source_uri``/``publisher``, not ``source_file``) as ``"unknown"`` page 0.
- ``/v1/ingest`` removed its temp files only on success: an unsupported or oversized later
  file, or a failed ingest, left the earlier ones on disk.

The real functions are compiled out of ``main.py`` with injected doubles — no LangChain,
Qdrant or Ollama.
"""

from __future__ import annotations

import ast
import asyncio
import datetime as dt
import logging
import sys
import tempfile
import types
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[1]
MAIN = ROOT / "services" / "local-ai-rag" / "main.py"
REFUSAL = "لا تتوفّر معلومات كافية في قاعدة المعرفة للإجابة على هذا السؤال."


class _HTTPError(Exception):
    def __init__(self, status_code, detail=""):
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail


def _functions(names: set[str], namespace: dict) -> dict:
    tree = ast.parse(MAIN.read_text(encoding="utf-8"))
    nodes = [
        n
        for n in tree.body
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name in names
    ]
    assert {n.name for n in nodes} == names
    for node in nodes:
        node.decorator_list = []
    exec(compile(ast.Module(body=nodes, type_ignores=[]), str(MAIN), "exec"), namespace)
    return namespace


# ── sources ─────────────────────────────────────────────────────────────────


def _query(monkeypatch, metas, answer, *, trace=None, **scope):
    class _Doc:
        def __init__(self, meta):
            self.page_content = meta.get("source_file", "سياق")
            self.metadata = meta

    class _VS:
        def as_retriever(self, *, search_kwargs):
            if trace is not None:
                trace["searches"].append(search_kwargs)
            return types.SimpleNamespace(
                invoke=lambda _q: [_Doc(m) for m in metas[: search_kwargs["k"]]]
            )

    class _LLM:
        # ADV-06: generation is the model's async call under the service deadline.
        async def ainvoke(self, _prompt):
            if trace is not None:
                trace["prompts"].append(_prompt)
            return types.SimpleNamespace(content=answer)

    async def _shadow(*_a, **_k):
        return None

    models = types.ModuleType("qdrant_client.http.models")
    models.FieldCondition = models.Filter = models.MatchAny = lambda **kw: kw
    http = types.ModuleType("qdrant_client.http")
    http.models = models
    root = types.ModuleType("qdrant_client")
    root.http = http
    monkeypatch.setitem(sys.modules, "qdrant_client", root)
    monkeypatch.setitem(sys.modules, "qdrant_client.http", http)
    monkeypatch.setitem(sys.modules, "qdrant_client.http.models", models)
    namespace = {
        "asyncio": asyncio,
        "init_vectorstore": _VS,
        "init_llm": _LLM,
        "init_retry": types.SimpleNamespace(
            assert_legacy_encoder_hits=lambda *_a: None, InitNotReady=RuntimeError
        ),
        "HTTPException": _HTTPError,
        "_shadow_canonical_retrieval": _shadow,
        "_GLOBAL_REFERENCE_TENANT": "__global__",
        "_NO_KNOWLEDGE_AR": REFUSAL,
        "_GROUNDED_PROMPT": "{context}\n{question}",
        "LLM_MODEL": "m",
        "GENERATION_TIMEOUT_S": 5.0,
        "COLLECTION_NAME": "sahool_agri_kb",
        "datetime": dt.datetime,
        "UTC": dt.UTC,
        "logger": logging.getLogger("test-local-ai-rag-sources"),
        "Document": object,
    }
    query_rag = _functions(
        {"query_rag", "_is_refusal_answer", "_source_citation", "_generate_with_deadline"},
        namespace,
    )["query_rag"]
    return asyncio.run(query_rag("كيف أسمّد القمح؟", "t1", **scope))


_FILE = {"tenant_id": "t1", "source_file": "wheat.pdf", "page": 3}
_GLOBAL = {
    "tenant_id": "__global__",
    "source_uri": "https://www.fao.org/wheat-guide",
    "publisher": "FAO",
}


@pytest.mark.parametrize(
    "answer",
    [
        REFUSAL,
        f"«{REFUSAL}»",
        # the model dropped the shadda — still the refusal
        "لا تتوفر معلومات كافية في قاعدة المعرفة للإجابة على هذا السؤال",
    ],
)
def test_a_refusal_cites_no_sources(monkeypatch, answer):
    out = _query(monkeypatch, [_FILE, _GLOBAL], answer)
    assert out["answer"] == answer
    assert out["sources"] == []


def test_a_grounded_answer_still_cites_its_chunks(monkeypatch):
    out = _query(monkeypatch, [_FILE], "يُسمَّد القمح على دفعتين.")
    assert [(s["source"], s["page"]) for s in out["sources"]] == [("wheat.pdf", 3)]


def test_a_global_chunk_is_cited_by_its_uri_and_publisher(monkeypatch):
    out = _query(monkeypatch, [_GLOBAL], "يُسمَّد القمح على دفعتين.")
    (citation,) = out["sources"]
    assert citation["source"] == "https://www.fao.org/wheat-guide"
    assert citation["publisher"] == "FAO"
    assert citation["page"] is None, "no page is known; page 0 is a fabricated locator"


# ── expired references and other fields/crops are neither context nor citation ──────────
# query_rag filtered by tenant + __global__ only and cited every retrieved chunk: an expired
# reference or another field's upload was listed as the source of the answer.


def test_expired_references_are_not_cited(monkeypatch):
    expired = {**_GLOBAL, "source_uri": "https://old.example/guide", "effective_to": "2015-01-01"}
    lapsed = {**_FILE, "source_file": "old.pdf", "valid_until": "2020-06-30T00:00:00+00:00"}
    unreadable = {**_FILE, "source_file": "bad.pdf", "valid_until": "soon"}
    current = {**_FILE, "valid_until": "2999-12-31"}
    out = _query(monkeypatch, [expired, lapsed, unreadable, current], "يُسمَّد القمح على دفعتين.")
    assert [s["source"] for s in out["sources"]] == ["wheat.pdf"]


def test_only_expired_references_give_the_refusal(monkeypatch):
    out = _query(monkeypatch, [{**_FILE, "effective_to": "2001-01-01"}], "أيّ نصّ")
    assert out["answer"] == REFUSAL and out["sources"] == []


def test_field_and_crop_scope_drop_other_fields_documents(monkeypatch):
    other_field = {**_FILE, "source_file": "f2-log.pdf", "field_id": "F2"}
    other_crop = {**_FILE, "source_file": "coffee.pdf", "crop": "coffee"}
    mine = {**_FILE, "source_file": "f1.pdf", "field_id": "F1", "crop": "wheat"}
    tenant_wide = {**_FILE, "source_file": "tenant.pdf"}
    docs = [other_field, other_crop, mine, tenant_wide, _GLOBAL]
    out = _query(monkeypatch, docs, "يُسمَّد القمح على دفعتين.", field_id="F1", crop="Wheat")
    assert [s["source"] for s in out["sources"]] == [
        "f1.pdf",
        "tenant.pdf",
        "https://www.fao.org/wheat-guide",
    ]
    # without a scope the tenant's documents are all eligible (previous behaviour)
    unscoped = _query(monkeypatch, docs, "يُسمَّد القمح على دفعتين.")
    assert len(unscoped["sources"]) == 5


# ── upload temp files ─────────────────────────────────────────────────────────


class _Upload:
    def __init__(self, filename: str, data: bytes):
        self.filename = filename
        self._data = data

    async def read(self, n: int) -> bytes:
        chunk, self._data = self._data[:n], self._data[n:]
        return chunk


def _ingest_endpoint(monkeypatch, tmp_path, ingest_documents, max_mb=1):
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    stub = lambda *_a, **_k: None  # noqa: E731
    namespace = {
        "tempfile": tempfile,
        "Path": Path,
        "HTTPException": _HTTPError,
        "MAX_UPLOAD_MB": max_mb,
        "ingest_documents": ingest_documents,
        "_require_service_token": stub,
        "_require_ready": stub,
        "_validate_tenant_id": lambda t: t,
        "File": stub,
        "Form": stub,
        "Header": stub,
        "UploadFile": object,
    }
    return _functions({"ingest_endpoint"}, namespace)["ingest_endpoint"]


async def _ok_ingest(paths, tenant_id, *, source_names, scope):
    return {"chunks": len(paths)}


async def _failing_ingest(paths, tenant_id, *, source_names, scope):
    assert all(p.exists() for p in paths)
    raise RuntimeError("qdrant down")


@pytest.mark.parametrize(
    ("files", "ingest", "error"),
    [
        ([("a.txt", b"one"), ("b.exe", b"x")], _ok_ingest, _HTTPError),
        ([("a.txt", b"one"), ("b.txt", b"x" * (1024 * 1024 + 1))], _ok_ingest, _HTTPError),
        ([("a.txt", b"one"), ("b.md", b"two")], _failing_ingest, RuntimeError),
    ],
    ids=["unsupported-later-file", "oversized-later-file", "ingest-fails"],
)
def test_temp_files_are_removed_when_the_upload_fails(monkeypatch, tmp_path, files, ingest, error):
    endpoint = _ingest_endpoint(monkeypatch, tmp_path, ingest)
    uploads = [_Upload(name, data) for name, data in files]
    with pytest.raises(error):
        asyncio.run(endpoint(files=uploads, tenant_id="t1", x_agent_token="tok"))
    assert list(tmp_path.iterdir()) == []


def test_temp_files_are_removed_after_a_successful_upload(monkeypatch, tmp_path):
    endpoint = _ingest_endpoint(monkeypatch, tmp_path, _ok_ingest)
    out = asyncio.run(
        endpoint(files=[_Upload("a.txt", b"one")], tenant_id="t1", x_agent_token="tok")
    )
    assert out == {"status": "ingested", "chunks": 1}
    assert list(tmp_path.iterdir()) == []


def test_unreviewed_legacy_seed_does_not_ground_local_generation(monkeypatch):
    seed = {"document_id": "reference:DOC-IMPORT-2024:150", "chunk_id": "seed:150"}
    alone = _query(monkeypatch, [seed], "لا يجوز إرجاع هذا النص")
    assert alone["answer"] == REFUSAL and alone["sources"] == []
    mixed = _query(monkeypatch, [seed, _FILE], "جواب من الوثيقة")
    assert [s["source"] for s in mixed["sources"]] == ["wheat.pdf"]


@pytest.mark.parametrize("held_count", [2, 64])
def test_reviewed_excerpts_cannot_crowd_out_legacy_sources(monkeypatch, held_count):
    held = {
        **_FILE,
        "field_id": "F1",
        "source_class": "curated_reference",
        "source_file": "held.pdf",
    }
    rows = [held] * held_count + [
        {**_FILE, "source_file": "seed.pdf", "chunk_id": "seed:150"},
        {**_FILE, "source_file": "expired.pdf", "valid_until": "2021-01-01"},
        {**_FILE, "source_file": "other.pdf", "field_id": "F2"},
        _FILE,
        {**_FILE, "source_file": "weather.pdf"},
        {**_FILE, "source_file": "beyond.pdf"},
    ]
    trace = {"searches": [], "prompts": []}
    result = _query(monkeypatch, rows, "grounded", k=2, field_id="F1", trace=trace)
    assert [s["source"] for s in result["sources"]] == ["wheat.pdf", "weather.pdf"]
    assert len(trace["searches"]) >= 2
    assert all(
        s["filter"]
        == {"must": [{"key": "metadata.tenant_id", "match": {"any": ["t1", "__global__"]}}]}
        for s in trace["searches"]
    )
    (prompt,) = trace["prompts"]
    assert "wheat.pdf" in prompt and "weather.pdf" in prompt
    assert not any(
        name in prompt
        for name in ("held.pdf", "seed.pdf", "expired.pdf", "other.pdf", "beyond.pdf")
    )


def test_legacy_expansion_bounded_and_no_eligible_hits_never_generate(monkeypatch):
    trace = {"searches": [], "prompts": []}
    held = {**_FILE, "field_id": "F1", "source_class": "curated_reference"}
    answer = _query(monkeypatch, [held] * 2000, "unsafe", k=1, trace=trace)
    assert answer["answer"] == REFUSAL and answer["sources"] == []
    assert not trace["prompts"]
    sizes = [s["k"] for s in trace["searches"]]
    assert 1 < len(sizes) <= 6
    assert sizes == sorted(set(sizes)) and sizes[-1] <= 512
