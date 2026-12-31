"""routers/agent.py — مسارات الوكيل (استعلام/تحسين/أدوات/سجلّ/تدقيق)
======================================================================
شريحة من تفكيك ``main.py`` إلى وحدات ``APIRouter`` (سلوك محفوظ).

نُقلت المُعالِجات حرفيّاً مع تغيير ``@app`` إلى ``@router``؛ المخرجات
والمصادقة مطابقة. التبعيّات المشتركة (الحالة/المساعِدات/النماذج/السجلّ) تبقى في
``main`` وتُشار إليها عبر ``main.X``. ``register_routers(app)`` يضمّ الراوتر بلا prefix.

إصدار المسارات (API-VERSIONING-GUARD-IS-A-MIRROR-01، شريحة 2026-07-30): المسارات
الخمسة كانت غير مُصدَّرة حرفيّاً (بلا prefix على الراوتر) — /agent/query·
/agent/optimize·/agent/tools·/agent/journal/{invocation_id}·/agent/actuator-audit
صارت /v1/agent/query·/v1/agent/optimize·/v1/agent/tools·
/v1/agent/journal/{invocation_id}·/v1/agent/actuator-audit. البوّابة الخارجيّة
(/api/agent/* عبر nginx) بقيت كما هي — فقط هدف proxy_pass الداخليّ تغيّر.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime

import httpx
import main
from answer_provenance import MEDICAL_HELP, answer_provenance
from circuit_breaker import CircuitOpenError
from fastapi import APIRouter, Depends, HTTPException
from mcp_client import MCPError, classify_mcp_error
from tool_contracts import SideEffectClass

from services.ai_agronomist.evidence_answer import person_safety

router = APIRouter()


def _medical_help(text: str) -> main.AgentResponse:
    """A person is hurt: the fixed answer. No skill, tool, field or forecast is asked first."""
    return main.AgentResponse(
        response_ar=text,
        structured_data={"status": MEDICAL_HELP},
        processing_time_ms=0,
        **answer_provenance({"type": MEDICAL_HELP, "generation_status": "not_attempted"}),
    )


@router.post("/v1/agent/query", response_model=main.AgentResponse)
async def process_query(
    query: main.AgentQuery, user: dict = Depends(main._get_current_user)
) -> main.AgentResponse:
    emergency, sentence = person_safety(query.query)
    if emergency:
        return _medical_help(emergency)
    answer = await _answer_query(query, user)
    answer.response_ar += sentence
    return answer


async def _answer_query(query: main.AgentQuery, user: dict) -> main.AgentResponse:
    start_time = datetime.now(UTC)
    domain, sub_intent, confidence = await main.router.classify_intent(query.query)
    if domain not in main.skill_libraries:
        elapsed = int((datetime.now(UTC) - start_time).total_seconds() * 1000)
        return main.AgentResponse(
            response_ar="عذراً، لا أستطيع معالجة هذا الطلب حالياً. يرجى التواصل مع الدعم الفني.",
            sources=[],
            processing_time_ms=elapsed,
            **answer_provenance({"type": "unavailable"}, confidence),
        )
    # الهويّة من التوكن المُتحقَّق لا من جسم الطلب (منع انتحال المستأجر)
    trusted_user_id = user.get("sub") or user.get("user_id")
    trusted_tenant_id = user.get("tenant_id")
    # Bind only server-fetched field state; client context cannot forge canonical state.
    if not trusted_user_id or not trusted_tenant_id:
        raise HTTPException(401, "Token missing user or tenant identity")
    # W2-17: with a field_id, crop/cultivar/seeding come from the active season and weather
    # from weather-service; the body's values for those keys are ignored and named.
    agro_context = await main._bound_context(query, user, trusted_tenant_id, domain)
    facts_provenance = agro_context.get("_facts_provenance")
    trace: list[str] = []
    try:
        with main.mcp_client.bind_credentials(user.get("_mcp_bearer", ""), trusted_tenant_id):
            result = await main._invoke_skill(
                domain,
                sub_intent,
                user,
                trace,
                query=query.query,
                field_id=query.field_id,
                context=agro_context,
                objectives=query.preferred_objectives,
            )
    except (CircuitOpenError, MCPError, httpx.HTTPError, TimeoutError) as exc:
        reason = classify_mcp_error(exc)
        main.logger.warning("agent.degraded domain=%s reason=%s", domain, reason)
        return main._degraded_response(
            start_time,
            domain,
            reason,
            facts_provenance,
            intent_confidence=confidence,
            invocation_ids=trace,
        )
    # حَوكمة موحّدة: إن أنتجت المهارة إجراءات قابلة للتنفيذ، تمرّ عبر البوّابة
    # (سدّ الباب الخلفي: لا مسار توصية→أمر يتجاوز /validate).
    actions = result.get("actions", [])
    governance = None
    if (
        actions
        or result.get("actionable")
        or result.get("type")
        in {
            "irrigation_advice",
            "fertilizer_advice",
            "pest_alert",
            "disease_alert",
            "contract_created",
        }
    ):
        governance = await main._validate_actions_via_guardrails(
            result, query, trusted_user_id, trusted_tenant_id, bearer=user.get("_mcp_bearer")
        )
        if governance.get("allowed") is not True or governance.get("requires_human_approval"):
            # Do not expose dosage/text/English alternatives or alleged executed
            # actions before a positive decision on this exact structured proposal.
            result = {
                "type": "governance_pending",
                "response": "لم تُعتمد التوصية للتنفيذ؛ يلزم استكمال بيانات التحقق أو المراجعة البشرية.",
                "structured": {"status": "withheld", "reason": governance.get("status")},
                "sources": [],
            }
    response_ar = main._format_arabic_response(result)
    elapsed = int((datetime.now(UTC) - start_time).total_seconds() * 1000)
    return main.AgentResponse(
        response_ar=response_ar,
        invocation_ids=trace,
        response_en=result.get("en_response"),
        structured_data=result.get("structured"),
        actions_triggered=[],  # This route recommends; it does not execute actuator commands.
        governance=governance,
        sources=(
            ["raster-service / NDVI"]
            if result.get("type") == "ndvi_report" and result.get("sources") == ["raster-service"]
            else result.get("sources", [])
        ),
        ai_generated=result.get("ai_generated") is True,
        facts_provenance=facts_provenance,
        processing_time_ms=elapsed,
        # `confidence` is the router's intent score: it is reported as intent_confidence,
        # never as confidence in the answer (which stays 0.0, uncalibrated).
        **answer_provenance(result, confidence),
    )


@router.post("/v1/agent/optimize")
async def optimize_farm(query: main.AgentQuery, user: dict = Depends(main._get_current_user)):
    # The Telegram bot sends here any free text holding «أفضل» or «حسّن».
    emergency, sentence = person_safety(query.query)
    if emergency:
        return _medical_help(emergency)
    answer = await _optimize(query, user)
    if isinstance(answer, dict):
        answer["trade_off_explanation"] += sentence
    else:
        answer.response_ar += sentence
    return answer


def _optimization_guidance(reason, provenance, *, market_missing=False):
    """Use only known owner reason codes. Never echo raw supplier errors to the farmer."""
    season = (provenance or {}).get("season") or {}
    weather = (provenance or {}).get("weather") or {}
    if reason == "crop_required":
        return {
            "no_active_season": "لم نجد موسمًا نشطًا لهذا الحقل. راجع المواسم وفعّل الموسم الحالي وحدّد محصوله.",
            "season_crop_missing": "بيانات محصول الموسم النشط غير مكتملة. راجع قائمة المحاصيل في سجل الموسم.",
            "multi_crop_season": "يضم الموسم أكثر من محصول. لا يمكن مقارنة العائد قبل توثيق المساحة لكل محصول.",
            "platform_season_context_unavailable": "تعذّرت قراءة موسم الحقل. لم تُستخدم بيانات بديلة لحساب العائد.",
        }.get(season.get("reason"), "راجع محصول الحقل في سجل الموسم النشط. لم تصدر توصية.")
    if reason == "crop_model_weather_required":
        return {
            "planting_date_required": "أكمل تاريخ الزراعة في سجل الموسم لتحديد فترة الطقس المطلوبة.",
            "season_not_started": "تاريخ الزراعة في المستقبل. لا توجد قراءات للموسم بعد.",
            "season_window_invalid": "راجع تاريخي الزراعة ونهاية الموسم. يجب ألا تسبق نهاية الموسم تاريخ الزراعة.",
            "season_weather_not_yet_archived": "لم تتوفر قراءات مؤرشفة للموسم حتى الآن. أعد الطلب بعد وصولها.",
            "field_location_missing": "استكمل إحداثيات الحقل في سجله لربطه بقراءات الطقس.",
            "weather_coverage_incomplete": "لم تثبت تغطية الطقس لكل يوم من الموسم. راجع سجلات الأيام الناقصة أو المكررة.",
        }.get(
            weather.get("reason"), "لم تكتمل بيانات الطقس الموثّقة للموسم. تعذّرت مقارنة خيارات الريّ."
        )
    if reason == "market_price_unavailable" and market_missing:
        return "حدّد السوق المطلوب. تستلزم مقارنة العائد سعرًا موثّقًا بالريال اليمني لكل كيلوغرام."
    return {
        "crop_model_inputs_rejected": "لم يقبل نموذج المحصول بيانات الموسم. راجع معلمات المحصول وقراءات الطقس.",
        "crop_model_yield_or_water_unavailable": "تنقص المحاكاة تقديرات الغلة أو استهلاك المياه. لم تصدر توصية.",
        "economics_plan_rejected": "لم يقبل محرك التخطيط بيانات التكلفة والسعر لهذا الموسم. لم يُحسب الربح.",
    }.get(reason)


def _matches_optimization_scope(context, tenant_id, field_id, simulation, quote):
    """Do not combine another season's simulation or another market's observation."""
    expected = {
        "tenant_id": tenant_id,
        "field_id": field_id,
        "crop": context.get("crop"),
        "season_id": context.get("season_id"),
        "market": context.get("market"),
    }
    for record in (simulation, simulation.get("structured"), quote, quote.get("structured")):
        if record is not None and (
            not isinstance(record, dict)
            or any(record[k] != value for k, value in expected.items() if k in record)
        ):
            return False
    return True


async def _optimize(query: main.AgentQuery, user: dict):
    start_time = datetime.now(UTC)
    if not query.field_id:
        raise HTTPException(status_code=400, detail="field_id required for optimization")
    # الهويّة من التوكن المُتحقَّق لا من جسم الطلب (منع انتحال المستأجر)
    trusted_tenant_id = user.get("tenant_id")
    if not trusted_tenant_id or not user.get("sub"):
        raise HTTPException(401, "Token missing user or tenant identity")
    # Same evidence binding as /v1/agent/query: server-fetched canonical field state and
    # the caller's verified bearer. Without them CropModelSkill never saw the crop and
    # always answered crop_required.
    skill_kwargs = await main._bound_skill_kwargs(query, user, trusted_tenant_id, "optimization")
    facts_provenance = skill_kwargs["context"].get("_facts_provenance")
    trace: list[str] = []

    def degraded(reason, *, market_missing=False):
        answer = main._degraded_response(
            start_time, "optimization", reason, facts_provenance, invocation_ids=trace
        )
        guidance = _optimization_guidance(reason, facts_provenance, market_missing=market_missing)
        if guidance:
            answer.response_ar = guidance
        return answer

    # The owner has already authorized the field. Missing season data cannot be
    # supplied by the caller, a satellite image or a market quote.
    if (facts_provenance or {}).get("trusted_path") and not skill_kwargs["context"].get("crop"):
        return degraded("crop_required")

    async def invoke(domain, intent):
        try:
            return await main._invoke_skill(domain, intent, user, trace, **skill_kwargs)
        except (CircuitOpenError, MCPError, httpx.HTTPError, TimeoutError):
            if domain != "remote_sensing":
                raise
            # No scenario uses the image. Without one the options are still compared, and a
            # missing price or cost keeps its own reason.
            return {}

    try:
        with main.mcp_client.bind_credentials(user.get("_mcp_bearer", ""), trusted_tenant_id):
            tasks = [
                asyncio.create_task(invoke(domain, intent))
                for domain, intent in (
                    ("remote_sensing", "full_analysis"),
                    ("crop_model", "simulate_current"),
                    ("market", "price_forecast"),
                )
            ]
            try:
                rs_result, cm_result, mk_result = await asyncio.gather(*tasks)
            finally:
                # A failed skill must not leave sibling calls running after the response.
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
    except (CircuitOpenError, MCPError, httpx.HTTPError, TimeoutError) as exc:
        return degraded(classify_mcp_error(exc))
    # _generate_scenarios يملأ الغائب بثوابت (yield=2000، water=400): محاكاة غير متاحة
    # (بلا محصول/طقس، أو فشل agriai المُغلَق) تُصبح سيناريوهات مُختلَقة. تدهور صريح بدلها.
    # Profit-ranked scenarios also need an observed market price; none is assumed (the
    # market skill reports USD for an unrecorded unit, never YER/kg).
    reason = main._optimization_inputs_gap(cm_result, mk_result)
    if reason:
        detail = mk_result.get("structured")
        return degraded(
            reason,
            market_missing=isinstance(detail, dict) and detail.get("reason") == "market_required",
        )
    if not _matches_optimization_scope(
        skill_kwargs["context"], trusted_tenant_id, query.field_id, cm_result, mk_result
    ):
        return degraded("economics_inconsistent")
    # airuntime-6: economics come from agriai /v1/plan (observed price, server-side costs);
    # an uncosted plan degrades instead of pricing invented unit costs.
    try:
        economics = await main._plan_economics(
            skill_kwargs["context"], main._observed_price_yer_kg(mk_result)
        )
    except (httpx.HTTPError, TimeoutError) as exc:
        return degraded(classify_mcp_error(exc))
    if economics.get("status") != "costed":
        return degraded(economics.get("reason") or "economics_unavailable")
    scenarios = main._generate_scenarios(rs_result, cm_result, mk_result, economics)
    if not scenarios:
        return degraded("economics_inconsistent")
    pareto_front = main._pareto_optimal(scenarios, query.preferred_objectives)
    recommended = main._select_balanced(pareto_front, query.preferred_objectives)
    # حَوكمة البوّابة (الإصلاح الأعلى قيمة): التوصية تمرّ عبر Guardrails /validate
    # قبل أن تصبح قابلة للتنفيذ — البوّابة حاكمة للمسار لا خطر محلّي فقط.
    governance = await main._validate_via_guardrails(
        recommended,
        rs_result,
        cm_result,
        query,
        x_user_id=user.get("sub"),
        trusted_tenant_id=trusted_tenant_id,
        bearer=user.get("_mcp_bearer"),
    )
    if governance.get("allowed") is not True or governance.get("requires_human_approval"):
        return {
            "invocation_ids": trace,
            "pareto_options": [],
            "recommended": None,
            "governance": governance,
            "trade_off_explanation": "لم تُعتمد سيناريوهات التحسين؛ يلزم استكمال بيانات التحقق.",
            "processing_time_ms": int((datetime.now(UTC) - start_time).total_seconds() * 1000),
            "sources": [],
            "facts_provenance": facts_provenance,
        }
    elapsed = int((datetime.now(UTC) - start_time).total_seconds() * 1000)
    return {
        "invocation_ids": trace,
        "pareto_options": pareto_front,
        "recommended": recommended,
        "governance": governance,  # قرار البوّابة الموحّد (LOW/MEDIUM/HIGH/CRITICAL)
        "trade_off_explanation": main._generate_tradeoff_arabic(
            recommended, pareto_front, query.preferred_objectives
        ),
        "processing_time_ms": elapsed,
        "economics": {
            "source": economics.get("source"),
            "evidence_hash": economics.get("evidence_hash"),
            "plan": economics.get("best"),
            "limitations": [
                "scenario cost is agriai's plan total; it does not vary with the irrigation or "
                "fertilizer multiplier because no per-unit cost is known server-side"
            ],
        },
        "facts_provenance": facts_provenance,
        "sources": list(
            dict.fromkeys(
                source
                for evidence in (
                    rs_result,
                    cm_result,
                    mk_result,
                    {"sources": [economics.get("source")]},
                )
                for source in (evidence.get("sources") or [])
                if isinstance(source, str) and source.strip()
            )
        ),
    }


@router.get("/v1/agent/tools")
async def list_tools(user: dict = Depends(main._get_current_user)):
    """يرجع كل الـtools المسجّلة + contracts. يتطلّب مصادقة (كان يكشف السجلّ علناً)."""
    tools = []
    for tool_id in main._tool_registry.list_tools():
        contract = main._tool_registry.get_contract(tool_id)
        tools.append(
            {
                "tool_id": contract.tool_id,
                "version": contract.version,
                "description": contract.description,
                "side_effects": contract.side_effects.value,
                "timeout_ms": contract.timeout_ms,
                "deterministic": contract.deterministic,
                "required_capabilities": contract.required_capabilities,
                "idempotent": contract.idempotent,
                "max_retries": contract.max_retries,
                # الأمثلة تُعرَض موسومةً لا كأدوات حيّة؛ invoke يرفضها.
                "example_only": contract.example_only,
                "available": contract.invocable,
            }
        )
    return {
        "total": len(tools),
        "available_total": sum(1 for t in tools if t["available"]),
        "tools": tools,
    }


@router.get("/v1/agent/journal/{invocation_id}")
async def get_journal_replay(invocation_id: str, user: dict = Depends(main._get_current_user)):
    """Replay لـinvocation (debug/audit) — مقصور على مستأجِر التوكن (كان مكشوفاً للجميع)."""
    tenant = user.get("tenant_id")
    if not tenant:
        raise HTTPException(401, "Tenant identity required")
    entries = await main._execution_journal.replay(invocation_id)
    # عزل المستأجِر: لا نكشف سجلّ invocation لمستأجِر آخر (404 لا 403 — لا تسريب وجود).
    entries = [e for e in entries if e.tenant_id == tenant]
    if not entries:
        raise HTTPException(404, "Invocation not found")
    return {
        "invocation_id": invocation_id,
        "scope": "process_local",
        "entries": [
            {
                "event": e.event,
                "tool_id": e.tool_id,
                "timestamp": e.timestamp,
                "tenant_id": e.tenant_id,
                "payload": e.payload,
            }
            for e in entries
        ],
    }


@router.get("/v1/agent/actuator-audit")
async def get_actuator_audit(user: dict = Depends(main._get_current_user)):
    """Audit لكلّ actuator invocations (ريّ/مضخّات). حسّاس — admin + مستأجِر التوكن.

    كان مكشوفاً بلا مصادقة وبـtenant_id من query ⇒ أيّ زائر يقرأ سجلّ actuator لأيّ مستأجِر.
    """
    if user.get("role") != "admin":
        raise HTTPException(403, "Admin role required")
    tenant_id = user.get("tenant_id")  # من التوكن لا من query
    if not tenant_id:
        raise HTTPException(401, "Tenant identity required")
    entries = await main._execution_journal.get_entries()
    actuator_tools = set(main._tool_registry.list_by_side_effect(SideEffectClass.ACTUATOR))
    audit = [
        {
            "invocation_id": e.invocation_id,
            "tool_id": e.tool_id,
            "event": e.event,
            "timestamp": e.timestamp,
            "tenant_id": e.tenant_id,
        }
        for e in entries
        if e.tool_id in actuator_tools and e.tenant_id == tenant_id
    ]
    return {
        "total": len(audit),
        "entries": audit,
        "scope": "process_local",
        "actuator_execution_enabled": bool(
            actuator_tools.intersection(main._tool_registry.list_invocable_tools())
        ),
    }
