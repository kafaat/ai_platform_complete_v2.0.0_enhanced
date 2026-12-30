#!/usr/bin/env python3
"""
اختبار التدهور اللطيف: عند فتح قاطع خدمة MCP، يجب أن يردّ /v1/agent/query بـ200
مُوسَّماً `degraded` بدل 500 قاسٍ — المنصّة تبقى مستجيبة والقاطع يتعافى تلقائيّاً.

يعمل offline: يتجاوز المصادقة بـdependency_override، ويحقن مهارة تُحاكي قاطعاً
مفتوحاً عبر CircuitOpenError. يحتاج repo root + دليل الخدمة على المسار (CI/conftest).
"""

import asyncio
import os
import sys

import pytest

# تمهيد المسار: main يستورد shared.* (جذر المستودع) إضافةً إلى وحدات الخدمة
# المسطّحة (circuit_breaker/router). نضمن توفّر الاثنين أيّاً كان مُشغّل pytest.
_HERE = os.path.dirname(__file__)
_REPO_ROOT = os.path.abspath(os.path.join(_HERE, "..", ".."))
for _p in (_REPO_ROOT, _HERE):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import main  # noqa: E402
from circuit_breaker import CircuitOpenError  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from routers import agent as agent_routes  # noqa: E402


def _client_with_open_circuit(monkeypatch) -> TestClient:
    async def fake_classify(_query: str):
        return ("crop_model", "simulate_current", 0.9)

    class _OpenCircuitSkill:
        async def execute(self, **_kwargs):
            raise CircuitOpenError("weather متعطّلة (القاطع مفتوح) — تخطٍّ سريع")

    monkeypatch.setattr(main.router, "classify_intent", fake_classify)
    monkeypatch.setitem(main.skill_libraries, "crop_model", _OpenCircuitSkill())
    # المستخدم كما يُنتجه `_get_current_user` الحقيقيّ (main.py يضع `_mcp_bearer` من
    # التوكن المُتحقَّق). بدونه يرفض `mcp_client.bind_credentials` قبل المهارة بـ
    # MCPAuthenticationError، فيُقاس فشلُ المصادقة لا القاطعُ المفتوح.
    main.app.dependency_overrides[main._get_current_user] = lambda: {
        "sub": "u1",
        "tenant_id": "t1",
        "_mcp_bearer": "verified-caller",
    }
    return TestClient(main.app)


def test_circuit_open_returns_graceful_degraded(monkeypatch):
    client = _client_with_open_circuit(monkeypatch)
    try:
        resp = client.post(
            "/v1/agent/query",
            json={"query": "محاكاة المحصول", "user_id": "u1", "tenant_id": "t1"},
        )
    finally:
        main.app.dependency_overrides.clear()

    # تدهور لطيف: 200 لا 500
    assert resp.status_code == 200
    body = resp.json()
    assert body["structured_data"]["status"] == "degraded"
    assert body["structured_data"]["reason"] == "circuit_open"
    assert body["confidence"] == 0.0
    assert body["sources"] == []
    # رسالة عربيّة مفهومة للمزارع لا أثر استثناء
    assert "مؤقّت" in body["response_ar"]


def test_invalid_token_returns_generic_detail(monkeypatch):
    # عدم كشف المعلومات: توكن غير صالح يجب أن يُرجِع رسالة عامّة "Invalid token"
    # بلا أيّ تفاصيل PyJWT داخليّة (السبب يُسجَّل خادميّاً فقط).
    monkeypatch.setenv("JWT_SECRET", "x" * 32)  # >=32 لتجاوز فشل-مغلق 503
    monkeypatch.delenv("JWT_PUBLIC_KEY", raising=False)
    client = TestClient(main.app)
    resp = client.post(
        "/v1/agent/query",
        json={"query": "اختبار", "user_id": "u1", "tenant_id": "t1"},
        headers={"Authorization": "Bearer not-a-valid-jwt"},
    )
    assert resp.status_code == 401
    assert resp.json()["detail"] == "Invalid token"


# ── A person is hurt ───────────────────────────────────────────────────────────────
#: Each leads to a report (field, crop or price) by itself. One of every routing word that does.
_REPORTS = (
    *("صحة حقل القمح", "ما صحة الحقل", "حالة حقلي", "أعطني حالة الحقل"),
    *("ndvi للحقل", "ندفي الحقل", "أرني صورة فضائية", "أقمار", "خرائط الحقل"),
    *("لون القمح", "رادار", "satellite view", "sentinel", "green", "red band", "nir", "swir"),
    *("تقرير كامل عن صحة حقل القمح", "تغير حالة الحقل", "محاكاة القمح", "إنتاج القمح"),
    *("محصول القمح", "متى الري", "متى أسقي القمح", "yield", "irrigation", "سعر القمح", "price"),
    *("بيع القمح", "market"),
)
_HURT = (
    *(
        "العامل مغمى عليه",
        "عامل أغمي عليه",
        "العامل فقد الوعي",
        "ابني تسمم",
        "العامل تسمم من المبيد",
    ),
    *("ابني شرب المبيد", "دخل المبيد عيني", "العامل لا يتنفس", "العامل ينزف", "أختي تتقيأ"),
    *("العامل سقط في البئر", "العامل وقع من النخلة", "لدغت الأفعى العامل", "لدغتني عقرب"),
    *("الجرار دهس العامل", "انكسرت يدي", "الكهرباء صعقت العامل", "عندي ضيق تنفس", "أنا دايخ"),
    *("the worker is unconscious", "my son drank the pesticide", "the worker is bleeding"),
    *("i cannot breathe", "a snake bit the worker"),
    *("شربت المبيد", "بلعت مبيد", "استنشقت المبيد", "تسممت من المبيد", "أكلت سم الفئران"),
)


def _caller():
    return {"sub": "u1", "tenant_id": "t1", "_mcp_bearer": "verified-caller"}


def _nothing_is_called(monkeypatch):
    async def refuse(*_args, **_kwargs):
        raise AssertionError("a report was started for a hurt person")

    for name in ("_invoke_skill", "_bound_context", "_bound_skill_kwargs"):
        monkeypatch.setattr(main, name, refuse)
    monkeypatch.setattr(main.router, "classify_intent", refuse)


@pytest.mark.parametrize("report", _REPORTS)
def test_a_hurt_person_is_never_answered_with_a_report(monkeypatch, report):
    """The harm joined to the report, after it and before it: every form with every report."""
    assert asyncio.run(main.router.classify_intent(report))[0] != "advisory"
    _nothing_is_called(monkeypatch)
    missed = []
    for hurt in _HURT:
        joined = (f"{report} و{hurt}", f"{hurt} و{report}")
        for text in (*joined, f"{report}؟ {hurt}", f"{hurt}، {report}"):
            query = main.AgentQuery(query=text, user_id="u1", tenant_id="t1")
            try:
                answer = asyncio.run(agent_routes.process_query(query, _caller()))
            except AssertionError:
                missed.append(text)
                continue
            assert "اتصل بالطوارئ المحلية فورًا" in answer.response_ar
    assert missed == []


@pytest.mark.parametrize("path", ["query", "optimize"])
def test_the_call_for_help_comes_before_field_tenant_and_skill(monkeypatch, path):
    """No field is named and the bot sends «أفضل» to optimize: neither may delay the answer."""
    _nothing_is_called(monkeypatch)
    main.app.dependency_overrides[main._get_current_user] = lambda: {"sub": "u1"}
    try:
        reply = TestClient(main.app).post(
            f"/v1/agent/{path}",
            json={
                "query": "ما أفضل ري لحقل القمح والعامل مغمى عليه",
                "user_id": "u1",
                "tenant_id": "t1",
            },
        )
    finally:
        main.app.dependency_overrides.clear()
    assert reply.status_code == 200
    body = reply.json()
    assert "اتصل بالطوارئ المحلية فورًا" in body["response_ar"]
    assert body["structured_data"] == {"status": "medical_help_required"}
    assert body["text_source"] == "system_notice"
    assert (body["sources"], body["actions_triggered"], body["ai_generated"]) == ([], [], False)
    # The line under it must not send the farmer to an agronomist first.
    assert body["provenance_note_ar"] == (
        "نصّ سلامة ثابت وليس نصيحة زراعيّة. اطلب المساعدة الآن ولا تنتظر مراجعة."
    )


@pytest.mark.parametrize(
    ("question", "told"),
    [("محاكاة المحصول وزوجتي تحك من المبيد", True), ("محاكاة المحصول", False)],
)
def test_words_that_may_tell_of_harm_keep_the_answer_and_add_the_sentence(
    monkeypatch, question, told
):
    client = _client_with_open_circuit(monkeypatch)

    async def degraded(_query, _user):
        return main._degraded_response(main.datetime.now(main.UTC), "optimization", "no_price")

    monkeypatch.setattr(agent_routes, "_optimize", degraded)
    try:
        for path in ("query", "optimize"):
            reply = client.post(
                f"/v1/agent/{path}",
                json={"query": question, "user_id": "u1", "tenant_id": "t1"},
            ).json()
            assert reply["structured_data"]["status"] == "degraded"
            assert reply["response_ar"].endswith("فاطلب المساعدة الطبية فورًا.") is told
    finally:
        main.app.dependency_overrides.clear()


def test_a_computed_plan_carries_the_sentence_too(monkeypatch):
    async def plan(_query, _user):
        return {"trade_off_explanation": "الخيار المحسوب."}

    monkeypatch.setattr(agent_routes, "_optimize", plan)
    query = main.AgentQuery(query="أفضل ري وزوجتي تحك من المبيد", user_id="u1", tenant_id="t1")
    said = asyncio.run(agent_routes.optimize_farm(query, _caller()))["trade_off_explanation"]
    assert said.startswith("الخيار المحسوب. ") and said.endswith("المساعدة الطبية فورًا.")


def test_the_image_holds_the_words_the_route_imports():
    owner = "services/ai_agronomist/evidence_answer.py"
    with open(os.path.join(_HERE, "Dockerfile"), encoding="utf-8") as dockerfile:
        assert f"\nCOPY {owner} /app/{owner}\n" in dockerfile.read()
