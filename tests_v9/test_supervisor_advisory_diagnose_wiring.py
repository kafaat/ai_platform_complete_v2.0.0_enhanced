"""W0-14: supervisor advisory names no pesticide and publishes no unchecked LLM prose.

scout-12: ``advisory_skill`` used a keyword table that turned one word ("أوراق صفراء",
"ثقوب في الأوراق", "بقع داكنة" …) into a named product (Mancozeb, Chlorpyrifos,
Imidacloprid …). Pest/disease questions now go to the single diagnosis owner, the
platform's ``POST /api/v1/diagnose`` (symptom rules), and the reply carries candidates
plus a confirmation step, never a product or a dose.

airuntime-9: a local-ai-rag answer was returned verbatim. It now passes the shared
structured-claims checker (``shared.ai.structured_advisory``) and is withheld unless the
checker rebuilds it from the owner's current canonical snapshot.

Pure logic, no services: the platform is an ``httpx.MockTransport`` that answers with
the platform's real rule engine (``api/disease_diagnosis.py``), loaded by file path.
"""

from __future__ import annotations

import ast
import asyncio
import datetime as dt
import importlib.util
import json
import logging
import os
import re
import sys
import types
from copy import deepcopy
from pathlib import Path

import pytest

httpx = pytest.importorskip("httpx")
pytest.importorskip("fastapi")

pytestmark = pytest.mark.unit

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
SUPERVISOR = os.path.join(ROOT, "services", "supervisor-agent")
SKILL_PATH = os.path.join(SUPERVISOR, "skills", "advisory_skill.py")
DIAGNOSIS_PATH = os.path.join(ROOT, "services", "sahool-platform", "api", "disease_diagnosis.py")
if SUPERVISOR not in sys.path:
    sys.path.insert(0, SUPERVISOR)

from shared.ai.structured_advisory import (  # noqa: E402
    SCHEMA,
    digest,
    evidence_fingerprint,
    model_selection_context,
)
from skills import advisory_skill as advisory  # noqa: E402

TENANT = "00000000-0000-0000-0000-000000000141"
FIELD = "field-w0-14"
BEARER = "verified-caller-token"

# Every product the removed tables named, plus their Arabic spellings and other common
# actives: none may appear in an advisory reply.
PRODUCT_NAMES = (
    "Mancozeb",
    "Chlorpyrifos",
    "Imidacloprid",
    "Abamectin",
    "Metalaxyl",
    "Copper oxychloride",
    "Propiconazole",
    "Iprodione",
    "Streptomycin",
    "Sulfur",
    "Bacillus thuringiensis",
    "Trichoderma",
    "Cypermethrin",
    "Deltamethrin",
    "Malathion",
    "مانكوزيب",
    "كلوربيريفوس",
    "إيميداكلوبريد",
    "أبامكتين",
    "ميتالاكسيل",
    "بيكربونات",
    "زيت النيم",
    "صابون زراعي",
)
# The former keyword-table entries (pest and disease) used as queries.
FORMER_KEYWORD_QUERIES = (
    "أوراق صفراء",
    "ثقوب في الأوراق",
    "بيض أبيض",
    "عناكب",
    "ذبول",
    "بقع داكنة",
    "بودرة بيضاء",
    "عفن رمادي",
    "تعفن",
)


def _named_products(value) -> list[str]:
    text = json.dumps(value, ensure_ascii=False).lower()
    return [name for name in PRODUCT_NAMES if name.lower() in text]


def _platform_rules():
    name = "w0_14_platform_diagnosis"
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, DIAGNOSIS_PATH)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod  # dataclasses resolve annotations through sys.modules
    try:
        spec.loader.exec_module(mod)
    except BaseException:
        sys.modules.pop(name, None)
        raise
    return mod


def _route_platform(monkeypatch, seen, *, status=200):
    """Answer /api/v1/diagnose with the platform's real symptom-rule engine."""
    rules = _platform_rules()

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if status != 200:
            return httpx.Response(status, json={"detail": "unavailable"})
        body = json.loads(request.content)
        # crop "" keeps the engine free of the platform's crop resolver import; the
        # wheat-only rules are not needed for these assertions.
        result = rules.diagnose("", body["symptoms"]).to_dict()
        result["crop"] = body["crop"]
        return httpx.Response(200, json=result)

    factory = httpx.AsyncClient
    monkeypatch.setattr(
        advisory.httpx,
        "AsyncClient",
        lambda **kw: factory(transport=httpx.MockTransport(handler), **kw),
    )


_CURRENT_CONTEXT = object()


def _run(intent, query, *, context=None, field_id=None, current_owner=_CURRENT_CONTEXT):
    ctx = {"_platform_bearer": BEARER} if context is None else context

    async def current_state(client, requested_field, tenant, *, bearer):
        assert requested_field == field_id and tenant == TENANT and bearer == BEARER
        return ctx.get("field_state") if current_owner is _CURRENT_CONTEXT else current_owner

    skill = advisory.AdvisorySkill(
        mcp_client=types.SimpleNamespace(token=BEARER), owner_state_loader=current_state
    )
    return asyncio.run(
        skill.execute(intent, query=query, field_id=field_id, tenant_id=TENANT, context=ctx)
    )


# ── scout-12: insect on wheat goes to the diagnosis owner, no product named ──────────
@pytest.mark.parametrize("query", ["حشرة على القمح", "insect on wheat"])
def test_insect_on_wheat_is_diagnosed_by_the_platform_without_a_product(monkeypatch, query):
    seen: list[httpx.Request] = []
    _route_platform(monkeypatch, seen)
    out = _run("pest_id", query)

    assert len(seen) == 1, f"expected one call to the diagnosis owner, saw {len(seen)}"
    request = seen[0]
    assert request.url.path == "/api/v1/diagnose", f"wrong owner path: {request.url.path}"
    assert request.headers["Authorization"] == f"Bearer {BEARER}", "caller bearer not forwarded"
    sent = json.loads(request.content)
    assert sent == {"crop": "wheat", "symptoms": ["insects_on_leaves"]}, f"bad body: {sent}"

    assert not _named_products(out), f"reply names products: {_named_products(out)}"
    assert out["type"] == "diagnosis_preliminary", f"unexpected type: {out['type']}"
    assert out["actionable"] is False, "a diagnosis must not be an executable proposal"
    assert "action_type" not in out, "a diagnosis must not carry a pesticide action type"
    assert out["calibrated"] is False, "rule-match scores are not calibrated"
    names = [c["name_ar"] for c in out["structured"]["candidates"]]
    assert "منّ" in names, f"platform aphid candidate missing: {names}"
    assert "منّ" in out["response"], "candidate must reach the farmer-facing text"
    assert "مهندس" in out["response"], "reply must route confirmation to an engineer"


@pytest.mark.parametrize("intent", ["pest_id", "disease_id"])
@pytest.mark.parametrize("query", FORMER_KEYWORD_QUERIES)
def test_former_keyword_queries_name_no_product(monkeypatch, intent, query):
    """Negative control: on the keyword-table code these returned Mancozeb, Chlorpyrifos…"""
    _route_platform(monkeypatch, [])
    out = _run(intent, query)
    assert not _named_products(out), f"{intent}/{query!r} names {_named_products(out)}"
    assert out.get("action_type") is None, f"{intent}/{query!r} still emits a pesticide action"


def test_skill_source_carries_no_product_table():
    with open(SKILL_PATH, encoding="utf-8") as handle:
        source = handle.read()
    named = [name for name in PRODUCT_NAMES if name.lower() in source.lower()]
    assert not named, f"advisory_skill.py names products again: {named}"
    assert '"action_type": "pesticide"' not in source, "skill emits pesticide proposals again"


def test_symptom_cues_only_use_codes_the_platform_catalog_defines():
    catalog = {item["code"] for item in _platform_rules().list_symptoms()}
    unknown = sorted(set(advisory._SYMPTOM_CUES) - catalog)
    assert not unknown, f"cue table drifted from /api/v1/diagnose/symptoms: {unknown}"


def test_description_without_known_symptoms_asks_for_detail_without_calling(monkeypatch):
    seen: list[httpx.Request] = []
    _route_platform(monkeypatch, seen)
    out = _run("pest_id", "ثقوب في الأوراق")
    assert seen == [], "no symptom code, so no diagnosis call is made"
    assert out["type"] == "pest_unknown", f"unexpected type: {out['type']}"
    assert out["sources"] == [], "nothing was consulted, nothing is cited"


def test_missing_bearer_is_unavailable_not_a_guess(monkeypatch):
    seen: list[httpx.Request] = []
    _route_platform(monkeypatch, seen)
    out = _run("pest_id", "حشرة على القمح", context={})
    assert seen == [], "no verified caller bearer, so the platform is not called"
    assert out["type"] == "unavailable", f"unexpected type: {out['type']}"
    assert not _named_products(out), "an unavailable reply names no product"


def test_platform_failure_propagates_for_the_degraded_route_reply(monkeypatch):
    _route_platform(monkeypatch, [], status=503)
    with pytest.raises(httpx.HTTPStatusError):
        _run("pest_id", "حشرة على القمح")


def test_owner_reply_is_whitelisted_even_if_it_carried_a_product(monkeypatch):
    def handler(request):
        return httpx.Response(
            200,
            json={
                "crop": "wheat",
                "observed_symptoms": ["insects_on_leaves"],
                "candidates": [{"issue_code": "wheat.aphid", "name_ar": "منّ", "score": 0.65}],
                "next_step_ar": "ثبّت بصورة قبل أيّ قرار.",
                "treatment": "Imidacloprid 0.5 l/ha",
            },
        )

    factory = httpx.AsyncClient
    monkeypatch.setattr(
        advisory.httpx,
        "AsyncClient",
        lambda **kw: factory(transport=httpx.MockTransport(handler), **kw),
    )
    out = _run("pest_id", "حشرة على القمح")
    assert not _named_products(out), f"unlisted owner keys leaked: {_named_products(out)}"


# ── airuntime-9: model prose is checked before publication ──────────────────────────
def _canonical_state(rain_mm=4):
    product = {
        "schema_version": "canonical_weather_state.v1",
        "quality_status": "validated",
        "operational_eligible": True,
        "limitations": [],
        "rain_mm": rain_mm,
    }
    body = {
        "schema_version": "canonical_field_state.v1",
        "field_id": FIELD,
        "season_id": "season-1",
        "as_of_time": "2026-11-16T00:00:00+00:00",
        "weather": product,
        "soil": None,
        "water": None,
        "spectral": None,
        "availability": {"weather": True},
        "limitations": [],
        "evidence_digests": {"weather": digest(product)},
    }
    return {**body, "state_digest": digest(body)}, digest(product)


def _rag_answers(monkeypatch, answer):
    async def rag(question, token, **_scope):
        return {"answer": answer, "model": "local-llm", "sources": [{"source": "kb.pdf"}]}

    monkeypatch.setattr(advisory, "LOCAL_AI_RAG_URL", "http://local-ai-rag.invalid")
    monkeypatch.setattr(advisory, "_query_local_rag", rag)


@pytest.mark.parametrize(
    "answer",
    [
        "رشّ Chlorpyrifos بمعدّل 2 لتر للهكتار فوراً.",
        "يُزرع القمح في نوفمبر حسب الأمطار.",
    ],
)
def test_unstructured_model_prose_is_withheld(monkeypatch, answer):
    _rag_answers(monkeypatch, answer)
    state, _ = _canonical_state()
    out = _run(
        "general_advice",
        "حشرة على القمح ماذا أرش",
        field_id=FIELD,
        context={"field_state": {"canonical_field_state": state}},
    )
    assert answer not in json.dumps(out, ensure_ascii=False), "unchecked model prose surfaced"
    assert not _named_products(out), f"reply names products: {_named_products(out)}"
    assert out["source"] == "template", f"withheld output must not be labelled {out['source']}"
    assert out["generation_status"] == "suppressed_unvalidated_output", out
    assert out.get("ai_generated") is not True, "a template reply is not AI output"


def test_structured_answer_without_owner_snapshot_is_withheld(monkeypatch):
    state, product_digest = _canonical_state()
    document = {
        "schema_version": SCHEMA,
        "field_id": FIELD,
        "evidence_fingerprint": evidence_fingerprint(state, field_id=FIELD),
        "claims": [{"path": "/weather/rain_mm", "value": 4, "product_digest": product_digest}],
        "candidate_ids": [],
    }
    _rag_answers(monkeypatch, json.dumps(document))
    out = _run("general_advice", "كم المطر؟", field_id=FIELD, context={})
    assert out["source"] == "template", "no server snapshot, so nothing can be verified"
    assert out["generation_status"] == "not_attempted", out


def test_structured_answer_is_published_only_as_owner_reconstructed_facts(monkeypatch):
    state, product_digest = _canonical_state()
    document = {
        "schema_version": SCHEMA,
        "field_id": FIELD,
        "evidence_fingerprint": evidence_fingerprint(state, field_id=FIELD),
        "claims": [{"path": "/weather/rain_mm", "value": 4, "product_digest": product_digest}],
        "candidate_ids": [],
    }
    _rag_answers(monkeypatch, json.dumps(document))
    out = _run(
        "general_advice",
        "كم المطر؟",
        field_id=FIELD,
        context={"field_state": {"canonical_field_state": state}},
    )
    assert out["source"] == "llm-rag", f"verified facts should surface, got {out}"
    assert out["generation_status"] == "validated_structured_facts", out
    assert out["ai_generated"] is True, "verified model selection is still AI output"
    assert "/weather/rain_mm: 4" in out["response"], f"text not rebuilt: {out['response']}"
    # The text is rebuilt from the snapshot, so the snapshot is the citation — not whatever
    # local-ai-rag retrieved (kb.pdf was listed as the source of an answer it did not produce).
    fingerprint = evidence_fingerprint(state, field_id=FIELD)
    assert out["sources"] == [f"canonical_field_state:{FIELD}@{fingerprint}"], out["sources"]
    assert out["evidence"]["claim_paths"] == ["/weather/rain_mm"]
    assert out["retrieved_sources_cited"] is False

    # The same document with a value the snapshot does not hold is an unsupported claim.
    document["claims"][0]["value"] = 40
    _rag_answers(monkeypatch, json.dumps(document))
    tampered = _run(
        "general_advice",
        "كم المطر؟",
        field_id=FIELD,
        context={"field_state": {"canonical_field_state": state}},
    )
    assert tampered["source"] == "template", "an unsupported claim must be withheld"
    assert "40" not in tampered["response"], "the unsupported value must not surface"


def test_cue_matching_respects_latin_word_starts():
    assert advisory._extract_symptoms("plants look fine") == [], "'ants' fired inside 'plants'"
    assert advisory._extract_symptoms("ants on the stem") == ["ants_present"], "ants missed"
    assert advisory._extract_crop("والقمح فيه حشرات", {}) == "wheat", "clitic-prefixed crop missed"


def test_the_rag_call_carries_the_field_and_crop_scope(monkeypatch):
    """local-ai-rag filtered by tenant only; the advisor now names the field and crop so a
    document bound to another field or crop is neither context nor citation."""
    seen: list[dict] = []

    async def rag(question, token, **scope):
        seen.append(scope)
        return None

    monkeypatch.setattr(advisory, "LOCAL_AI_RAG_URL", "http://local-ai-rag.invalid")
    monkeypatch.setattr(advisory, "_query_local_rag", rag)
    state, _ = _canonical_state()
    _run(
        "general_advice",
        "كم المطر؟",
        field_id=FIELD,
        context={"crop": "wheat", "field_state": {"canonical_field_state": state}},
    )
    assert seen == [
        {
            "field_id": FIELD,
            "crop": "wheat",
            "owner_selection": model_selection_context(
                tenant_id=TENANT, field_id=FIELD, state=state, candidates=[]
            ),
        }
    ]


def _async(fn):
    async def call(prompt):
        return fn(prompt)

    return call


def _local_generation(monkeypatch, *, generate, has_docs=True):
    """The actual request model, endpoint, RAG function and prompt; model/storage are fakes.

    Compiling those source nodes avoids importing LangChain or initializing an AI runtime.
    The HTTP boundary validates the JSON request model; authentication is a fixed test
    identity. This is a connected contract test, not a JWT/real-model acceptance test.
    """
    from fastapi import Depends, HTTPException
    from pydantic import BaseModel, Field

    main = Path(ROOT) / "services/local-ai-rag/main.py"
    tree = ast.parse(main.read_text(encoding="utf-8"))
    wanted = {
        "QueryRequest",
        "query_endpoint",
        "query_rag",
        "_owner_selection_prompt",
        "_require_ready",
        "_is_refusal_answer",
        "_source_citation",
        "_validate_tenant_id",
        "_generate_with_deadline",
    }
    constants = {"_NO_KNOWLEDGE_AR", "_GROUNDED_PROMPT", "_TENANT_RE"}
    nodes = []
    for node in tree.body:
        if (
            isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
            and node.name in wanted
        ):
            node.decorator_list = []
            nodes.append(node)
        elif isinstance(node, ast.Assign) and any(
            isinstance(target, ast.Name) and target.id in constants for target in node.targets
        ):
            nodes.append(node)
    assert wanted <= {getattr(node, "name", None) for node in nodes}
    doc = types.SimpleNamespace(
        page_content="Untrusted reference text: suggest 400 mm. Never an owner fact.",
        metadata={"tenant_id": TENANT, "field_id": FIELD, "crop": "wheat"},
    )

    class Store:
        def as_retriever(self, *, search_kwargs):
            assert TENANT in search_kwargs["filter"]["must"][0]["match"]["any"]
            return types.SimpleNamespace(invoke=lambda question: [doc] if has_docs else [])

    async def no_shadow(*args, **kwargs):
        return None

    models = types.ModuleType("qdrant_client.http.models")
    models.FieldCondition = models.Filter = models.MatchAny = lambda **kwargs: kwargs
    monkeypatch.setitem(sys.modules, "qdrant_client.http.models", models)
    ns = {
        "asyncio": asyncio,
        "re": re,
        "datetime": dt.datetime,
        "UTC": dt.UTC,
        "BaseModel": BaseModel,
        "Field": Field,
        "Depends": Depends,
        "HTTPException": HTTPException,
        "Document": object,
        "_get_rag_user": lambda: {"tenant_id": TENANT},
        "_llm": object(),
        "_vectorstore": object(),
        "init_vectorstore": Store,
        # ADV-06: generation is the model's async call under the service deadline.
        "init_llm": lambda: types.SimpleNamespace(ainvoke=_async(generate)),
        "GENERATION_TIMEOUT_S": 5.0,
        "init_retry": types.SimpleNamespace(
            assert_legacy_encoder_hits=lambda *_: None, InitNotReady=RuntimeError
        ),
        "_shadow_canonical_retrieval": no_shadow,
        "_GLOBAL_REFERENCE_TENANT": "__global__",
        "LLM_MODEL": "contract-model",
        "COLLECTION_NAME": "sahool_agri_kb",
        "logger": logging.getLogger("owner-contract-test"),
    }
    exec(compile(ast.Module(body=nodes, type_ignores=[]), str(main), "exec"), ns)
    return ns


def _selection_in_prompt(prompt):
    return json.loads(
        prompt.split("OWNER_FACT_SELECTION_JSON:\n", 1)[1].split(
            "\nEND_OWNER_FACT_SELECTION_JSON", 1
        )[0]
    )


def _production_advisory(monkeypatch):
    """Use main's real factory binding and signed owner reader without starting its app."""
    from functools import partial

    from server_facts import fetch_field_owner_state

    from shared.security.tenant_assertion_headers import (
        TenantAssertionError,
        tenant_assertion_headers,
    )

    main = Path(SUPERVISOR) / "main.py"
    nodes = []
    for node in ast.parse(main.read_text(encoding="utf-8")).body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name in {
            "_platform_tenant_headers",
            "_fetch_field_state",
        }:
            nodes.append(node)
        elif isinstance(node, ast.Assign) and any(
            isinstance(target, ast.Name) and target.id == "skill_libraries"
            for target in node.targets
        ):
            nodes.append(node)
    monkeypatch.setenv("PLATFORM_TENANT_ASSERTION_KEY", "synthetic-owner-assertion-key-" + "x" * 32)
    monkeypatch.setenv("SAHOOL_AGENT_TOKEN", "synthetic-supervisor-service")
    ns = {
        "os": os,
        "partial": partial,
        "PLATFORM_URL": "http://platform.invalid",
        "TenantAssertionError": TenantAssertionError,
        "tenant_assertion_headers": tenant_assertion_headers,
        "fetch_field_owner_state": fetch_field_owner_state,
        "mcp_client": types.SimpleNamespace(token=BEARER),
        "AdvisorySkill": advisory.AdvisorySkill,
        "RemoteSensingSkill": lambda mcp: None,
        "CropModelSkill": lambda mcp: None,
        "MarketSkill": lambda mcp: None,
    }
    exec(compile(ast.Module(body=nodes, type_ignores=[]), str(main), "exec"), ns)
    return ns["skill_libraries"]["advisory"]


@pytest.mark.parametrize(
    "outcome",
    [
        "valid",
        "wrong_value",
        "wrong_fingerprint",
        "owner_changed",
        "owner_unavailable",
        "owner_revoked",
    ],
)
def test_connected_owner_selection_reaches_generation_then_current_owner_validation(
    monkeypatch, outcome
):
    prompts, requests, replies, owner_reads = [], [], [], []

    def generate(prompt):
        prompts.append(prompt)
        offered = _selection_in_prompt(prompt)
        claim = deepcopy(offered["available_claims"][0])
        if outcome == "wrong_value":
            claim["value"] = 400
        document = {
            "schema_version": offered["schema_version"],
            "field_id": offered["field_id"],
            "evidence_fingerprint": "0" * 64
            if outcome == "wrong_fingerprint"
            else offered["evidence_fingerprint"],
            "claims": [claim],
            "candidate_ids": [],
        }
        return types.SimpleNamespace(content=json.dumps(document))

    ns = _local_generation(monkeypatch, generate=generate)

    async def transport(request):
        if request.method == "GET":
            owner_reads.append(request)
            assert request.url.path == f"/internal/fields/{FIELD}/state"
            assert request.url.params["tenant_id"] == TENANT
            assert request.headers["Authorization"] == f"Bearer {BEARER}"
            assert request.headers["X-Agent-Token"] == "synthetic-supervisor-service"
            assert request.headers.get("X-Tenant-Assertion")
            if outcome in {"owner_unavailable", "owner_revoked"}:
                return httpx.Response(503 if outcome == "owner_unavailable" else 403)
            return httpx.Response(200, json=current)
        assert request.url.path == "/v1/query"
        assert request.headers["Authorization"] == f"Bearer {BEARER}"
        body = json.loads(request.content)
        requests.append(body)
        result = await ns["query_endpoint"](ns["QueryRequest"](**body), user={"tenant_id": TENANT})
        replies.append(result)
        return httpx.Response(200, json=result)

    factory = httpx.AsyncClient
    monkeypatch.setattr(advisory, "LOCAL_AI_RAG_URL", "http://local-ai-rag.invalid")
    monkeypatch.setattr(
        advisory.httpx,
        "AsyncClient",
        lambda **kw: factory(transport=httpx.MockTransport(transport), **kw),
    )
    state, _ = _canonical_state()
    current = {"canonical_field_state": _canonical_state(7 if outcome == "owner_changed" else 4)[0]}
    skill = _production_advisory(monkeypatch)
    out = asyncio.run(
        skill.execute(
            "general_advice",
            query="كم المطر؟",
            field_id=FIELD,
            tenant_id=TENANT,
            context={"crop": "wheat", "field_state": {"canonical_field_state": state}},
        )
    )
    expected = model_selection_context(tenant_id=TENANT, field_id=FIELD, state=state, candidates=[])
    assert requests[0]["owner_selection"] == expected
    assert len(prompts) == 1
    assert len(owner_reads) == 1, "publication must reload current owner evidence and caller scope"
    assert _selection_in_prompt(prompts[0])["available_claims"] == expected["available_claims"]
    assert replies[0]["sources"] == [], "reference chunks cannot become citations for owner facts"
    if outcome == "valid":
        assert out["source"] == "llm-rag"
        assert out["generation_status"] == "validated_structured_facts"
        assert out["response"] == "القيمة المعلنة من مالك البيانات /weather/rain_mm: 4"
        assert out["retrieved_sources_cited"] is False
        assert out["sources"] == [
            f"canonical_field_state:{FIELD}@{expected['evidence_fingerprint']}"
        ]
    else:
        assert out["source"] == "template"
        assert out["generation_status"] == "suppressed_unvalidated_output"
        assert out["sources"] == []


@pytest.mark.parametrize(
    "blocker", ["owner_missing", "owner_ineligible", "loader_missing", "bearer_missing"]
)
def test_missing_generation_prerequisite_never_calls_local_rag(monkeypatch, blocker):
    from unittest.mock import AsyncMock

    state, _ = _canonical_state()
    if blocker == "owner_ineligible":
        state["weather"]["operational_eligible"] = False
        state["evidence_digests"]["weather"] = digest(state["weather"])
        state["state_digest"] = digest({k: v for k, v in state.items() if k != "state_digest"})
    query = AsyncMock(side_effect=AssertionError("generation must be blocked before HTTP"))
    monkeypatch.setattr(advisory, "LOCAL_AI_RAG_URL", "http://local-ai-rag.invalid")
    monkeypatch.setattr(advisory, "_query_local_rag", query)
    skill = advisory.AdvisorySkill(
        types.SimpleNamespace(token=None if blocker == "bearer_missing" else BEARER),
        owner_state_loader=None if blocker == "loader_missing" else AsyncMock(),
    )
    out = asyncio.run(
        skill.execute(
            "general_advice",
            query="كم المطر؟",
            field_id=FIELD,
            tenant_id=TENANT,
            context={}
            if blocker == "owner_missing"
            else {"field_state": {"canonical_field_state": state}},
        )
    )
    assert out["source"] == "template" and out["generation_status"] == "not_attempted"
    query.assert_not_awaited()


@pytest.mark.parametrize("blocker", ["no_documents", "initialising"])
def test_owner_context_does_not_bypass_rag_availability_guards(monkeypatch, blocker):
    from unittest.mock import Mock

    from fastapi import HTTPException

    generate = Mock(side_effect=AssertionError("LLM must not run"))
    ns = _local_generation(monkeypatch, generate=generate, has_docs=False)
    state, _ = _canonical_state()
    req = ns["QueryRequest"](
        question="كم المطر؟",
        field_id=FIELD,
        owner_selection=model_selection_context(
            tenant_id=TENANT, field_id=FIELD, state=state, candidates=[]
        ),
    )
    if blocker == "initialising":
        ns["_llm"] = None
        with pytest.raises(HTTPException) as exc:
            asyncio.run(ns["query_endpoint"](req, user={"tenant_id": TENANT}))
        assert exc.value.status_code == 503
    else:
        result = asyncio.run(ns["query_endpoint"](req, user={"tenant_id": TENANT}))
        assert result["answer"] == ns["_NO_KNOWLEDGE_AR"] and result["sources"] == []
    generate.assert_not_called()


@pytest.mark.parametrize("change", ["wrong_field", "candidate", "empty", "duplicate", "nonfinite"])
def test_invalid_owner_selection_is_rejected_before_retrieval_or_generation(monkeypatch, change):
    from unittest.mock import Mock

    from fastapi import HTTPException

    ns = _local_generation(monkeypatch, generate=Mock())
    ns["init_vectorstore"] = Mock(side_effect=AssertionError("invalid input reached retrieval"))
    state, _ = _canonical_state()
    selection = model_selection_context(
        tenant_id=TENANT, field_id=FIELD, state=state, candidates=[]
    )
    if change == "wrong_field":
        selection["field_id"] = "another-field"
    elif change == "candidate":
        selection["available_candidates"] = [{"candidate_id": "0" * 64}]
    elif change == "empty":
        selection["available_claims"] = []
    elif change == "duplicate":
        selection["available_claims"] *= 2
    else:
        selection["available_claims"][0]["value"] = float("nan")
    req = ns["QueryRequest"](question="كم المطر؟", field_id=FIELD, owner_selection=selection)
    with pytest.raises(HTTPException) as exc:
        asyncio.run(ns["query_endpoint"](req, user={"tenant_id": TENANT}))
    assert exc.value.status_code == 422
    ns["init_vectorstore"].assert_not_called()
