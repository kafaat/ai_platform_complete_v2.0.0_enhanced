"""اختبار وحدويّ: مسار النصيحة العامّة في المشرف يمرّ بمالك سياسة الأدلّة (RAG-01).

المشرف لا يسترجع ولا يولّد ولا يحكم على الأدلّة: يسأل المستشار الزراعيّ
``POST {AI_AGRONOMIST_URL}/v1/chat`` (استرجاع rag-retrieval الهجين + مظروف السياسة + كفاية
الأدلّة المؤرَّخة + مدقّق الادعاءات)، وينشر ``answer_ar`` كما أعاده فقط حين يُعلن المستشار
التحقّق لمستأجر المتّصل المُتحقَّق وللحقل المطلوب. وإلّا فالقالب الصادق حاملاً سبب المستشار.

يثبت هنا:
- شكل الطلب: العنوان والترويسات (المستأجر المُتحقَّق، bearer المتّصل، المستخدم) والجسم
  (السؤال والحقل والمحصول، بلا ``current_field_state``).
- النشر كما هو: النصّ وحالة التوليد والأدلّة تساوي ما أعاده المستشار، بلا إعادة تفسير.
- الارتداد لكلّ بوّابة فاشلة (صدى مستأجر/حقل خاطئ، حالة غير مُتحقَّقة، غير معروض، نصّ
  فارغ، استرجاع غير متاح، HTTP 5xx/4xx، JSON معطوب، مهلة) مع حمل السبب.
- عزل المستأجر: ``X-Tenant-Id`` هو مستأجر المتّصل لا ما في السياق أو الجسم.
- لا يستدعي أيّ ملفّ في حزمة المشرف ``local-ai-rag`` أو ``/v1/query``.
- مسارات pest_id/disease_id لا تسمّي منتجاً (scout-12) وبلا تغيير.

نواة نقيّة بلا خدمات؛ النقل ``httpx.MockTransport``.
"""

from __future__ import annotations

import ast
import importlib.util
import json
import os
import re
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

ROOT = os.path.join(os.path.dirname(__file__), "..")
SUPERVISOR = os.path.join(ROOT, "services/supervisor-agent")
SKILL_PATH = os.path.join(SUPERVISOR, "skills/advisory_skill.py")

ADVISOR = "http://sahool-ai-agronomist:8000"
TENANT = "00000000-0000-0000-0000-000000000141"
OTHER_TENANT = "00000000-0000-0000-0000-000000000999"
FIELD = "field-rag01"
BEARER = "verified-caller-token"
USER = "user-42"
ANSWER = "القيمة المعلنة من مالك البيانات /weather/rain_mm: 4"


@pytest.fixture()
def adv_mod(monkeypatch):
    """يحمّل advisory_skill.py باسم فريد عبر importlib مع AI_AGRONOMIST_URL غائب.

    httpx/fastapi مطلوبان للاستيراد (لكن لا استدعاء حيّ هنا)؛ بيئة الوحدة الخفيفة في CI
    لا تثبّت fastapi ⇒ نتخطّى بدل الفشل (يُغطّيه job المنصّة الأثقل)."""
    pytest.importorskip("httpx")
    pytest.importorskip("fastapi")
    monkeypatch.delenv("AI_AGRONOMIST_URL", raising=False)
    added = SUPERVISOR not in sys.path
    if added:
        sys.path.insert(0, SUPERVISOR)
    try:
        spec = importlib.util.spec_from_file_location("sahool_advisory_skill_test", SKILL_PATH)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        yield mod
    finally:
        if added and SUPERVISOR in sys.path:
            sys.path.remove(SUPERVISOR)


class _StubMCP:
    token = "stub-token"


def _skill(adv_mod):
    return adv_mod.AdvisorySkill(_StubMCP())


def _validated_reply(**overrides):
    """The advisor's /v1/chat reply when it published owner-validated structured facts."""
    reply = {
        "status": "ok",
        "mode": "validated_field_facts",
        "generation_status": "validated_structured_facts",
        "generation_surfaced": True,
        "answer_ar": ANSWER,
        "tenant_id": TENANT,
        "field_id": FIELD,
        "evidence_ids": ["rag:doc-7", "kg:wheat-rust", "field-memory:field-rag01:rain"],
        "evidence_sources": [{"id": "rag:doc-7"}],
        "rag_available": True,
        "rag_unavailable_reason": None,
        "guardrail_result": {"status": "published"},
        "advisory": {"decision": "advisory_only"},
    }
    reply.update(overrides)
    return reply


def _route_advisor(adv_mod, monkeypatch, respond):
    """Point the skill at a MockTransport advisor; ``respond(request)`` builds the reply."""
    import httpx

    monkeypatch.setattr(adv_mod, "AI_AGRONOMIST_URL", ADVISOR)
    seen = []

    def handler(request):
        seen.append(request)
        return respond(request)

    real_client = httpx.AsyncClient
    monkeypatch.setattr(
        adv_mod.httpx,
        "AsyncClient",
        lambda **kw: real_client(transport=httpx.MockTransport(handler), **kw),
    )
    return seen


def _ask(adv_mod, *, context=None, field_id=FIELD, tenant_id=TENANT, query="كم المطر؟"):
    ctx = {"_platform_bearer": BEARER, "crop": "wheat"} if context is None else context
    return _skill(adv_mod).execute(
        intent="general_advice",
        query=query,
        field_id=field_id,
        user_id=USER,
        tenant_id=tenant_id,
        context=ctx,
    )


def _json(reply, status=200):
    import httpx

    return lambda request: httpx.Response(status, json=reply)


# ── الدالّة النقيّة advisory_source ──────────────────────────────────────────────
def test_source_names_the_advisor_only_when_configured_and_published(adv_mod):
    assert adv_mod.advisory_source(ADVISOR, True) == "ai-agronomist"
    assert adv_mod.advisory_source(ADVISOR, False) == "template"
    assert adv_mod.advisory_source(None, True) == "template"
    assert adv_mod.advisory_source("", True) == "template"


# ── لا وصل ⇒ قوالب ───────────────────────────────────────────────────────────────
async def test_general_advice_falls_back_to_template_without_an_advisor(adv_mod):
    out = await _skill(adv_mod).execute(intent="general_advice", query="ري ذكي")
    assert out["source"] == "template"
    assert out["calibrated"] is False
    assert out["generation_status"] == "not_attempted"
    assert "الري الذكي" in out["response"]


@pytest.mark.parametrize("missing", ["bearer", "field", "tenant"])
async def test_no_bearer_field_or_tenant_means_no_advisor_call(adv_mod, monkeypatch, missing):
    seen = _route_advisor(adv_mod, monkeypatch, _json(_validated_reply()))
    out = await _ask(
        adv_mod,
        context={"crop": "wheat"} if missing == "bearer" else None,
        field_id=None if missing == "field" else FIELD,
        tenant_id="" if missing == "tenant" else TENANT,
    )
    assert seen == [], "the advisor must not be asked without a verified caller and a field"
    assert out["source"] == "template" and out["generation_status"] == "not_attempted", out
    assert ANSWER not in out["response"]


# ── شكل الطلب ─────────────────────────────────────────────────────────────────────
async def test_request_url_headers_and_body(adv_mod, monkeypatch):
    seen = _route_advisor(adv_mod, monkeypatch, _json(_validated_reply()))
    await _ask(adv_mod)
    assert len(seen) == 1
    request = seen[0]
    assert request.method == "POST"
    assert str(request.url) == f"{ADVISOR}/v1/chat"
    assert request.headers["X-Tenant-Id"] == TENANT
    assert request.headers["Authorization"] == f"Bearer {BEARER}"
    assert request.headers["X-User-Id"] == USER
    assert "X-Agent-Token" not in request.headers, "no service-token privilege is claimed"
    body = json.loads(request.content)
    assert body == {"question": "كم المطر؟", "field_id": FIELD, "crop": "wheat"}
    assert "current_field_state" not in body and "tenant_id" not in body


async def test_tenant_header_is_the_verified_tenant_never_the_context(adv_mod, monkeypatch):
    """Context or body keys cannot steer the tenant, the bearer or the field state sent."""
    seen = _route_advisor(adv_mod, monkeypatch, _json(_validated_reply()))
    context = {
        "_platform_bearer": BEARER,
        "tenant_id": OTHER_TENANT,
        "X-Tenant-Id": OTHER_TENANT,
        "field_state": {"canonical_field_state": {"forged": True}},
        "crop": {"not": "a string"},
    }
    out = await _ask(adv_mod, context=context)
    request = seen[0]
    assert request.headers["X-Tenant-Id"] == TENANT
    assert request.headers.get_list("X-Tenant-Id") == [TENANT]
    assert OTHER_TENANT not in request.content.decode()
    assert json.loads(request.content) == {"question": "كم المطر؟", "field_id": FIELD}
    assert out["source"] == "ai-agronomist", out


async def test_no_user_header_without_a_user(adv_mod, monkeypatch):
    seen = _route_advisor(adv_mod, monkeypatch, _json(_validated_reply()))
    await _skill(adv_mod).execute(
        intent="general_advice",
        query="كم المطر؟",
        field_id=FIELD,
        tenant_id=TENANT,
        context={"_platform_bearer": BEARER},
    )
    assert "X-User-Id" not in seen[0].headers


# ── النشر كما هو ───────────────────────────────────────────────────────────────────
async def test_a_fully_validated_reply_is_published_as_the_advisor_returned_it(
    adv_mod, monkeypatch
):
    reply = _validated_reply()
    _route_advisor(adv_mod, monkeypatch, _json(reply))
    out = await _ask(adv_mod)
    assert out == {
        "type": "general_advice",
        "response": reply["answer_ar"],
        "source": "ai-agronomist",
        "calibrated": False,
        "ai_generated": True,
        "generation_status": reply["generation_status"],
        "mode": reply["mode"],
        "sources": reply["evidence_ids"],
        "rag_available": True,
    }


async def test_published_sources_are_the_advisor_evidence_ids_strings_only(adv_mod, monkeypatch):
    reply = _validated_reply(evidence_ids=["rag:doc-7", {"id": "x"}, 3, None, "kg:e-1"])
    _route_advisor(adv_mod, monkeypatch, _json(reply))
    out = await _ask(adv_mod)
    assert out["sources"] == ["rag:doc-7", "kg:e-1"], out


# ── الارتداد لكلّ بوّابة فاشلة ──────────────────────────────────────────────────────
@pytest.mark.parametrize(
    ("change", "expected_status"),
    [
        ({"tenant_id": OTHER_TENANT}, "advisor_rejected"),
        ({"tenant_id": None}, "advisor_rejected"),
        ({"field_id": "another-field"}, "advisor_rejected"),
        ({"status": "error"}, "advisor_rejected"),
        (
            {"generation_status": "suppressed_unvalidated_output", "generation_surfaced": False},
            "suppressed_unvalidated_output",
        ),
        ({"generation_status": "succeeded"}, "succeeded"),
        ({"generation_surfaced": False}, "advisor_rejected"),
        ({"generation_surfaced": "true"}, "advisor_rejected"),
        ({"answer_ar": ""}, "advisor_rejected"),
        ({"answer_ar": "   "}, "advisor_rejected"),
        ({"answer_ar": None}, "advisor_rejected"),
    ],
)
async def test_each_failed_gate_falls_back_to_templates(
    adv_mod, monkeypatch, change, expected_status
):
    reply = _validated_reply(**change)
    _route_advisor(adv_mod, monkeypatch, _json(reply))
    out = await _ask(adv_mod, query="ري ذكي")
    assert out["source"] == "template", out
    assert out.get("ai_generated") is not True, out
    assert out["sources"] == [], out
    assert ANSWER not in json.dumps(out, ensure_ascii=False), "unpublishable text surfaced"
    assert out["generation_status"] == expected_status, out
    assert "الري الذكي" in out["response"]


@pytest.mark.parametrize(
    ("status", "reason"),
    [
        ("insufficient_dated_evidence", None),
        ("blocked_by_policy", None),
        ("suppressed_unvalidated_output", None),
        ("not_attempted", "rag_retrieval_unavailable"),
    ],
)
async def test_advisor_refusal_carries_its_reason_and_publishes_no_generation(
    adv_mod, monkeypatch, status, reason
):
    """The advisor held back: its status and reason travel on, its text does not."""
    evidence_only = "عرض أدلّة فقط من المستشار"
    reply = _validated_reply(
        generation_status=status,
        generation_surfaced=False,
        mode="evidence_only",
        answer_ar=evidence_only,
        rag_available=reason is None,
        rag_unavailable_reason=reason,
    )
    _route_advisor(adv_mod, monkeypatch, _json(reply))
    out = await _ask(adv_mod)
    assert out["source"] == "template"
    assert out.get("ai_generated") is not True
    assert evidence_only not in out["response"]
    assert out["generation_status"] == status
    assert out["rag_available"] is (reason is None)
    if reason:
        assert out["rag_unavailable_reason"] == reason
    else:
        assert "rag_unavailable_reason" not in out


async def test_a_foreign_tenant_reply_carries_none_of_its_fields(adv_mod, monkeypatch):
    reply = _validated_reply(
        tenant_id=OTHER_TENANT,
        generation_status="insufficient_dated_evidence",
        rag_available=False,
        rag_unavailable_reason="other-tenant-detail",
    )
    _route_advisor(adv_mod, monkeypatch, _json(reply))
    out = await _ask(adv_mod)
    assert out["generation_status"] == "advisor_rejected"
    assert "other-tenant-detail" not in json.dumps(out, ensure_ascii=False)
    assert "rag_available" not in out


@pytest.mark.parametrize(
    ("status", "expected"),
    [(500, "advisor_unavailable"), (503, "advisor_unavailable"), (403, "advisor_rejected")],
)
async def test_http_errors_fall_back(adv_mod, monkeypatch, status, expected):
    _route_advisor(adv_mod, monkeypatch, _json(_validated_reply(), status=status))
    out = await _ask(adv_mod)
    assert out["source"] == "template" and out["generation_status"] == expected, out
    assert ANSWER not in out["response"]


@pytest.mark.parametrize("content", [b"not json", b"[1, 2]", b'"ok"', b""])
async def test_malformed_json_falls_back(adv_mod, monkeypatch, content):
    import httpx

    _route_advisor(
        adv_mod,
        monkeypatch,
        lambda request: httpx.Response(
            200, content=content, headers={"Content-Type": "application/json"}
        ),
    )
    out = await _ask(adv_mod)
    assert out["source"] == "template" and out["generation_status"] == "advisor_rejected", out


@pytest.mark.parametrize("error", ["timeout", "connect"])
async def test_transport_failures_fall_back(adv_mod, monkeypatch, error):
    import httpx

    def fail(request):
        if error == "timeout":
            raise httpx.ReadTimeout("slow advisor", request=request)
        raise httpx.ConnectError("advisor down", request=request)

    _route_advisor(adv_mod, monkeypatch, fail)
    out = await _ask(adv_mod)
    assert out["source"] == "template" and out["generation_status"] == "advisor_unavailable", out


# ── لا مسار مباشر إلى local-ai-rag في حزمة المشرف ───────────────────────────────────
_LOCAL_RAG = re.compile(r"/v1/query|local-ai-rag|local_ai_rag|LOCAL_AI_RAG", re.IGNORECASE)


def _docstring_nodes(tree):
    nodes = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            body = node.body
            if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant):
                nodes.add(id(body[0].value))
    return nodes


def test_the_supervisor_package_never_calls_local_ai_rag():
    """Code, not prose: any string or name naming local-ai-rag or its /v1/query fails."""
    offenders = []
    files = sorted(Path(SUPERVISOR).rglob("*.py"))
    assert any(path.name == "advisory_skill.py" for path in files)
    for path in files:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        docstrings = _docstring_nodes(tree)
        for node in ast.walk(tree):
            text = None
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                if id(node) in docstrings:
                    continue
                text = node.value
            elif isinstance(node, ast.Name):
                text = node.id
            elif isinstance(node, ast.Attribute):
                text = node.attr
            if text and _LOCAL_RAG.search(text):
                offenders.append(f"{path.relative_to(SUPERVISOR)}:{node.lineno}: {text!r}")
    assert not offenders, "supervisor must ask ai-agronomist, not local-ai-rag:\n" + "\n".join(
        offenders
    )


# ── الآفات/الأمراض: لا جدول محليّ ولا اسم منتج؛ التشخيص عند المنصّة (scout-12) ─────
async def test_pest_id_without_verified_bearer_is_unavailable_not_a_product(adv_mod):
    out = await _skill(adv_mod).execute(intent="pest_id", query="أوراق صفراء")
    assert out["type"] == "unavailable", f"no caller bearer, got {out['type']}"
    assert out["source"] == "template", "nothing was diagnosed"
    assert out["calibrated"] is False, "no calibrated claim without a diagnosis"
    assert "Mancozeb" not in str(out), "the removed keyword table named Mancozeb here"
    assert out.get("action_type") is None, "no pesticide proposal without a diagnosis"


async def test_disease_id_with_unknown_symptoms_asks_for_detail(adv_mod):
    out = await _skill(adv_mod).execute(intent="disease_id", query="بقع داكنة")
    assert out["type"] == "disease_unknown", f"unexpected type: {out['type']}"
    assert out["source"] == "template", "nothing was diagnosed"
    assert out["calibrated"] is False, "no calibrated claim without a diagnosis"
    assert "Copper" not in str(out), "the removed keyword table named copper here"


# ── Templates cite nothing ─────────────────────────────────────────────────────────
@pytest.mark.parametrize(
    ("intent", "query"),
    [
        ("pest_id", "أوراق صفراء"),
        ("disease_id", "بودرة بيضاء"),
        ("general_advice", "ري ذكي"),
    ],
)
async def test_keyword_templates_cite_no_source(adv_mod, intent, query):
    """A fixed keyword table is not a pest/disease database, a knowledge base or FAO guidance.

    The fallback used to cite "SAHOOL Pest Database", "Yemen Plant Protection",
    "SAHOOL Disease Database", "SAHOOL Agricultural Knowledge Base" and
    "FAO Yemen Guidelines". None of these exists behind the template, so a farmer
    would read an invented citation as evidence.
    """
    out = await _skill(adv_mod).execute(intent=intent, query=query)
    assert out["source"] == "template"
    assert out["sources"] == []


async def test_the_supervisor_applies_the_advisors_verdict_even_without_retrieval(
    adv_mod, monkeypatch
):
    """One evidence policy: when the advisor validates owner facts while retrieval is down,
    the supervisor publishes the same answer the advisor would show directly, and says that
    retrieval was unavailable. It neither upgrades nor downgrades the advisor's verdict."""
    reply = _validated_reply(
        rag_available=False, rag_unavailable_reason="rag_retrieval_unavailable"
    )
    _route_advisor(adv_mod, monkeypatch, _json(reply))
    out = await _ask(adv_mod)
    assert out["source"] == "ai-agronomist" and out["response"] == ANSWER
    assert out["generation_status"] == "validated_structured_facts"
    assert out["rag_available"] is False
    assert out["rag_unavailable_reason"] == "rag_retrieval_unavailable"
