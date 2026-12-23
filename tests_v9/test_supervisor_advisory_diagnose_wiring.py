"""W0-14: supervisor advisory names no pesticide and publishes no unchecked LLM prose.

scout-12: ``advisory_skill`` used a keyword table that turned one word ("أوراق صفراء",
"ثقوب في الأوراق", "بقع داكنة" …) into a named product (Mancozeb, Chlorpyrifos,
Imidacloprid …). Pest/disease questions now go to the single diagnosis owner, the
platform's ``POST /api/v1/diagnose`` (symptom rules), and the reply carries candidates
plus a confirmation step, never a product or a dose.

airuntime-9: local-ai-rag's owner-selection endpoint keeps its own guards (readiness, empty
knowledge base, invalid selections), tested here against its source. The supervisor no
longer calls it (RAG-01): general advice goes through the ai-agronomist, tested in
``test_advisor_source_tagging.py``.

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
    digest,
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


def _run(intent, query, *, context=None, field_id=None):
    ctx = {"_platform_bearer": BEARER} if context is None else context
    skill = advisory.AdvisorySkill(mcp_client=types.SimpleNamespace(token=BEARER))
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


def test_cue_matching_respects_latin_word_starts():
    assert advisory._extract_symptoms("plants look fine") == [], "'ants' fired inside 'plants'"
    assert advisory._extract_symptoms("ants on the stem") == ["ants_present"], "ants missed"
    assert advisory._extract_crop("والقمح فيه حشرات", {}) == "wheat", "clitic-prefixed crop missed"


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
