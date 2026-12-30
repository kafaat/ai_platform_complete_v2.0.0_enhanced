"""SAHOOL agriai-engine — main.py (النسخة في ``replay.SERVICE_VERSION`` وحدها)
Agricultural AI Engine — crop recommendations and yield optimization.

المنطق في وحدات صرفة (بلا FastAPI) قابلة للاختبار في طبقة الوحدات:
  evidence_bundle · replay · wofost_adapter · profit_planner
و``request_guard`` يحرس الجسم قبل النماذج. المعالِجات هنا: تجميع أدلّة ⇒ محاكاة ⇒ تخطيط ربح ⇒
توصية مع بصمتَي أدلّة/إعادة، والعمل المتناسب مع حجم المدخل يجري في خيطٍ لا في الحلقة.
"""

import asyncio
import logging
import math
import os
import re
import sys
import threading
from collections.abc import Callable, Iterator
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from datetime import date
from typing import Annotated, Any, NamedTuple

from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
from pydantic import AfterValidator, BaseModel, Field

# بلا try/except قصداً: غيابُ الوحدة عطلُ توصيلٍ يُرى لا يُبتلَع.
from shared.security.trusted_tenant import service_token_ok

# مجلّد الخدمة في مسار الاستيراد كي تعمل الوحدات الصرفة (والاختبارات تحمّل main عبر spec).
_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

import agronomic_context as ac  # noqa: E402
import evidence_bundle as eb  # noqa: E402
import profit_planner as pp  # noqa: E402
import replay as rp  # noqa: E402
import request_guard as rg  # noqa: E402
import wofost_adapter as wa  # noqa: E402

logging.basicConfig(
    level=logging.INFO,
    format='{"time":"%(asctime)s","svc":"agriai","level":"%(levelname)s","msg":"%(message)s"}',
)
logger = logging.getLogger("agriai-engine")

# مصدر النسخة الوحيد في ``replay`` (AGR-04): ``/healthz`` وبصمات الردود تقول النسخة نفسها.
VERSION = rp.SERVICE_VERSION
STRICT_AGRONOMIC_CONTEXT = os.getenv(
    "AGRIAI_STRICT_CONTEXT",
    "1" if os.getenv("SAHOOL_ENV", "development").lower() == "production" else "0",
) not in ("0", "false", "False", "")


# ── حدود المدخلات (AGR-01/02، ADR-0056) ──
# المحرّك أداة حوسبة داخليّة: كلّ مرشّح موسمُ محاكاةٍ كامل، وكلّ قاموسٍ حرّ يُبصَم ويُطبَّع
# بالكامل. بلا سقوف كان طلبٌ واحد يحمل آلاف المرشّحين أو قاموساً بعمق آلاف المستويات.
# هذه سقوف **الحقل الواحد**؛ مجموعُ الطلب (بايتات وقيم) في ``request_guard`` ويُفرَض قبلها.
# MAX_CANDIDATES: قائمةُ محاصيل يوازن بينها المزارع لحقلٍ واحد في موسم؛ عشرون تفوق قوائم
# المرشّحين في هذا المستودع (المُشرف يرسل مرشّحاً واحداً) وتبقى تحت مهلة الطلب بمحاكاةٍ حتميّة.
MAX_CANDIDATES = 20
MAX_EVIDENCE_ITEMS = 200
MAX_PAYLOAD_DEPTH = 12  # السياق الزراعيّ الأعمق في العقد اليوم ≈ 5 مستويات
MAX_CONTAINER_ITEMS = 1000  # يتّسع لسلسلة يوميّة بطول الأفق الأقصى
MAX_PAYLOAD_NODES = 20_000  # قيمٌ في الحقل الواحد (≈ 731 يوماً × 12 متغيّراً + هامش)
MAX_STRING_CHARS = 4096
MAX_NAME_CHARS = 128
MAX_INT_BITS = 1023  # أكبر عرضٍ يتّسع له float دون OverflowError
# الأفق الأقصى للمحاكاة: موسمان (سنتان كبيسة). WOFOST يحاكي حملةً واحدة؛ ما زاد ليس طلباً زراعيّاً.
MAX_SIMULATION_DAYS = 731


def _env_number(name: str, default: float, low: float, high: float) -> float:
    """قيمة بيئة رقميّة ضمن [low, high] أو فشلٌ صريح عند الإقلاع — لا سقفَ صامتاً مُضعَفاً."""
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        value = float(raw)
    except ValueError as exc:
        raise RuntimeError(f"{name} must be a number, got {raw!r}") from exc
    if not (math.isfinite(value) and low <= value <= high):
        raise RuntimeError(f"{name} must be within [{low}, {high}], got {raw!r}")
    return value


# العزل (AGR-02): المحاكاة متزامنة ثقيلة (PCSE بايثون صرف). تُشغَّل في منفّذ خيوطٍ مخصّص بعدد
# عمّال = عدد الفتحات، بمهلة لكلّ محاكاة ومهلة للطلب كلّه. مهلة الطلب الافتراضيّة دون مهلة
# عميل المُشرف (20 ث في crop_model_skill.py) كي يصله سببٌ مُسمّى لا انقطاع.
SIMULATION_TIMEOUT_S = _env_number("AGRIAI_SIMULATION_TIMEOUT_S", 10.0, 0.01, 120.0)
REQUEST_DEADLINE_S = _env_number("AGRIAI_REQUEST_DEADLINE_S", 18.0, 0.01, 120.0)
_slots = _env_number("AGRIAI_MAX_CONCURRENT_SIMULATIONS", 2, 1, 16)
if _slots != int(_slots):
    raise RuntimeError(f"AGRIAI_MAX_CONCURRENT_SIMULATIONS must be a whole number, got {_slots}")
MAX_CONCURRENT_SIMULATIONS = int(_slots)
_SLOT_POLL_S = 0.005
# الفتحة تُحجَز قبل الإرسال وتُحرَّر عند **انتهاء الخيط** لا عند انقضاء المهلة: خيطٌ لا يُلغى
# يبقى يشغل فتحته، فلا تتراكم محاكاةٌ متروكة فوق الحدّ.
_SIM_SLOTS = threading.BoundedSemaphore(MAX_CONCURRENT_SIMULATIONS)
_SIM_EXECUTOR = ThreadPoolExecutor(
    max_workers=MAX_CONCURRENT_SIMULATIONS, thread_name_prefix="agriai-sim"
)
# عدُّ القيم والتطبيع والبصم وتسلسل الردّ: بايثون صرف يتناسب مع حجم المدخل، فلا يعمل في الحلقة.
# عاملٌ واحد قصداً: خيطان لا يسرّعان بايثون صرفاً، والواحد يحدّ النسخ المؤقّتة الحيّة معاً.
_INPUT_EXECUTOR = ThreadPoolExecutor(max_workers=1, thread_name_prefix="agriai-inputs")


@asynccontextmanager
async def lifespan(app: FastAPI):
    logger.info("✅ agriai-engine started")
    yield
    logger.info("agriai-engine stopped")


app = FastAPI(title="SAHOOL AgriAI Engine", version=VERSION, lifespan=lifespan)

MAX_REPORTED_VALIDATION_ERRORS = 20


@app.exception_handler(RequestValidationError)
async def _request_validation_error(_request: Request, exc: RequestValidationError):
    """422 بالموضع والسبب فقط، بلا صدى المدخل.

    المعالِج الافتراضيّ يُعيد ``input`` كاملاً: قاموسٌ تجاوز سقف الحجم يُردّ إلى المُنادي كما هو،
    وقيمةٌ غير منتهية (NaN يقبله محلّل JSON) تُسقط تسلسل ردّ الخطأ نفسه إلى 500.
    """
    errors = exc.errors()
    detail = [
        {"type": e.get("type"), "loc": list(e.get("loc", ())), "msg": e.get("msg")}
        for e in errors[:MAX_REPORTED_VALIDATION_ERRORS]
    ]
    body: dict[str, Any] = {"detail": detail}
    if len(errors) > MAX_REPORTED_VALIDATION_ERRORS:
        body["truncated_errors"] = len(errors) - MAX_REPORTED_VALIDATION_ERRORS
    return JSONResponse(status_code=422, content=body)


@app.get("/healthz")
async def healthz():
    return {"status": "alive", "service": "agriai-engine", "version": VERSION}


@app.get("/health", include_in_schema=False)
async def legacy_health():
    return await healthz()


@app.get("/readyz")
async def readyz(response: Response):
    # في وضع الإنتاج، الجاهزيّة العلميّة تتطلّب مساراً **مُثبَتاً تكامليّاً** لا مجرّد توفّر
    # مكتبة pcse (بُناة الموفِّر أقلّاب حتى إكمال التكامل — SIM_PCSE_INTEGRATION_VERIFIED).
    # خارج الإنتاج تبقى الخدمة حوسبةً صرفةً جاهزةً بصدق مع وسم حالة المسار العلميّ.
    production_mode = os.getenv("AGRIAI_PRODUCTION_MODE", "0").lower() in {"1", "true", "yes", "on"}
    sci = wa.scientific_path_status()
    # حقيقة واحدة (AGR-03): ``execution_refusal`` هو الرفض نفسه الذي يرفعه ``simulate`` —
    # جاهزيّةٌ مُعلَنة ومحاكاةٌ ترفض (أو العكس) تناقضٌ لا يُسمَح به.
    ready = ((not production_mode) or sci["scientific_ready"]) and sci["execution_refusal"] is None
    response.status_code = 200 if ready else 503
    if sci["scientific_ready"]:
        pcse_state = "ready"
    elif production_mode:
        pcse_state = "verified_missing"  # مكتبة قد تكون متاحة لكن التكامل غير مُثبَت
    else:
        pcse_state = "optional_unverified"
    return {
        "status": "ready" if ready else "not_ready",
        "service": "agriai-engine",
        "ready": ready,
        "implemented_runtime": True,
        "runtime_mode": "pcse-required" if production_mode else "development-compatible",
        "execution_mode": sci["execution_mode"],
        "execution_refusal": sci["execution_refusal"],
        "scientific_path": sci,
        "dependencies": {"pcse": pcse_state},
    }


@app.get("/metrics")
async def metrics():
    return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)


# Runtime identity is read from a build-time generated, read-only image file.
# Mutable runtime environment values are deliberately not trusted.
@app.get("/runtime-identity", include_in_schema=True)
def runtime_evidence_identity():
    from shared.runtime_identity import http_build_identity as load_build_identity

    return load_build_identity("agriai-engine")


# ── نماذج التحقّق ──


def _check_text(value: str) -> str:
    """نصٌّ لا يُرمَّز UTF-8 (نصف زوجٍ بديل ``\\ud800`` يقبله JSON) كان يُسقط البصمة أو الردّ لاحقاً."""
    if not value.isascii():
        try:
            value.encode("utf-8")
        except UnicodeEncodeError as exc:
            raise ValueError("text_not_utf8") from exc
    return value


def _check_json_bounds(value: Any) -> Any:
    """يرفض قيمةً حرّة الشكل تتجاوز سقوف العمق/الحجم/النصّ أو تحمل رقماً أو نصّاً لا يُمثَّل.

    تكراريّ بمكدّس (لا عودية) ويتوقّف عند أوّل تجاوز. ``ValueError`` ⇒ 422 من Pydantic باسم السقف.
    """
    nodes = 0
    stack: list[tuple[Any, int]] = [(value, 1)]
    while stack:
        node, depth = stack.pop()
        nodes += 1
        if nodes > MAX_PAYLOAD_NODES:
            raise ValueError(f"payload_too_large:max_{MAX_PAYLOAD_NODES}_values")
        if isinstance(node, (dict, list)):
            if depth > MAX_PAYLOAD_DEPTH:
                raise ValueError(f"payload_too_deep:max_depth_{MAX_PAYLOAD_DEPTH}")
            if len(node) > MAX_CONTAINER_ITEMS:
                raise ValueError(f"container_too_large:max_{MAX_CONTAINER_ITEMS}_entries")
            children = node.values() if isinstance(node, dict) else node
            if isinstance(node, dict):
                for key in node:
                    if len(key) > MAX_STRING_CHARS:
                        raise ValueError(f"key_too_long:max_{MAX_STRING_CHARS}_chars")
                    _check_text(key)
            stack.extend((child, depth + 1) for child in children)
        elif isinstance(node, str):
            if len(node) > MAX_STRING_CHARS:
                raise ValueError(f"string_too_long:max_{MAX_STRING_CHARS}_chars")
            _check_text(node)
        elif isinstance(node, float):
            if not math.isfinite(node):
                raise ValueError("non_finite_number")
        elif isinstance(node, int) and node.bit_length() > MAX_INT_BITS:
            # عددٌ صحيح خارج مدى float: ``float(node)`` في المُحوِّلات يرفع OverflowError.
            raise ValueError("number_out_of_range")
    return value


BoundedDict = Annotated[dict[str, Any], AfterValidator(_check_json_bounds)]
BoundedValue = Annotated[Any, AfterValidator(_check_json_bounds)]
Name = Annotated[str, Field(max_length=MAX_NAME_CHARS), AfterValidator(_check_text)]


class EvidenceItemIn(BaseModel):
    """بند دليل مُصنَّف — strength ضمن هرميّة Lab>IoT>Weather>Satellite>RAG/KG."""

    source: Name
    kind: Name
    value: BoundedValue = None
    unit: Name | None = None
    observed_at: Name | None = None
    strength: Name
    confidence: float | None = Field(default=None, ge=0, le=1, allow_inf_nan=False)


class CandidateIn(BaseModel):
    """مرشّح محصول: بارامترات المحصول + سعر + بنود كلفة.

    السعر والكلفة بلا افتراض صفريّ: غيابهما يجعل المرشّح «غير كافٍ» في المُخطِّط لا رابحاً.
    """

    name: Name
    crop: BoundedDict = Field(default_factory=dict)
    price_per_kg: float | None = Field(default=None, allow_inf_nan=False)
    costs: BoundedDict = Field(default_factory=dict)


class RecommendRequest(BaseModel):
    """طلب توصية — يقود خطّ الأنابيب كاملاً (أدلّة ⇒ محاكاة ⇒ ربح)."""

    field_id: Name = ""
    crop: Name = "wheat"
    ndvi: float | None = Field(default=None, ge=-1.0, le=1.0)
    soil_ph: float | None = Field(default=None, ge=0, le=14)
    evidence: list[EvidenceItemIn] = Field(default_factory=list, max_length=MAX_EVIDENCE_ITEMS)
    candidates: list[CandidateIn] = Field(default_factory=list, max_length=MAX_CANDIDATES)
    weather: BoundedDict = Field(default_factory=dict)
    soil: BoundedDict = Field(default_factory=dict)
    agromanagement: BoundedDict = Field(default_factory=dict)
    agronomic_context: BoundedDict = Field(default_factory=dict)


class SimulateRequest(BaseModel):
    crop: BoundedDict = Field(default_factory=dict)
    weather: BoundedDict = Field(default_factory=dict)
    soil: BoundedDict = Field(default_factory=dict)
    agromanagement: BoundedDict = Field(default_factory=dict)
    agronomic_context: BoundedDict = Field(default_factory=dict)


class PlanRequest(BaseModel):
    candidates: list[CandidateIn] = Field(default_factory=list, max_length=MAX_CANDIDATES)
    weather: BoundedDict = Field(default_factory=dict)
    soil: BoundedDict = Field(default_factory=dict)
    agromanagement: BoundedDict = Field(default_factory=dict)
    evidence: list[EvidenceItemIn] = Field(default_factory=list, max_length=MAX_EVIDENCE_ITEMS)
    agronomic_context: BoundedDict = Field(default_factory=dict)


class ReplayVerifyRequest(BaseModel):
    inputs: BoundedDict = Field(default_factory=dict)
    prior_hash: Name
    engine_version: Name | None = None


AGENT_TOKEN = os.getenv("SAHOOL_AGENT_TOKEN", "")


def _require_service_token(x_agent_token: str = Header(None)) -> None:
    if not AGENT_TOKEN:
        raise HTTPException(503, "SAHOOL_AGENT_TOKEN غير مضبوط — معطّل بأمان")
    # ``compare_digest`` يرفع TypeError على نصٍّ غير ASCII: توكنٌ خاطئ هو 401 لا 500.
    if not (x_agent_token or "").isascii() or not service_token_ok(x_agent_token, AGENT_TOKEN):
        raise HTTPException(401, "توكن خدمة غير صالح")


# موعد الطلب يبدأ عند قبول التوكن، فيشمل قراءة الجسم وعدّه لا المحاكاة وحدها.
_REQUEST_DEADLINE_AT: ContextVar[float | None] = ContextVar("agriai_request_deadline", default=None)


def _begin_request() -> float:
    deadline = asyncio.get_running_loop().time() + REQUEST_DEADLINE_S
    _REQUEST_DEADLINE_AT.set(deadline)
    return deadline


def _request_deadline() -> float:
    """موعد الطلب المطلق على ساعة الحلقة: قراءة الجسم والتحضير وكلّ المحاكاة تتقاسمه."""
    deadline = _REQUEST_DEADLINE_AT.get()
    return _begin_request() if deadline is None else deadline


async def _run_blocking(fn: Callable[..., Any], *args: Any, deadline: float) -> Any:
    """يُنفّذ عملاً على المدخلات خارج الحلقة وضمن موعد الطلب؛ انقضاؤه ⇒ 504 مُسمّى.

    العمل نفسه محدودٌ بسقوف الطلب، فلا خيطَ يبقى بلا نهاية بعد 504؛ وما لم يبدأ بعدُ يُلغى.
    """
    future = _INPUT_EXECUTOR.submit(fn, *args)
    remaining = deadline - asyncio.get_running_loop().time()
    try:
        return await asyncio.wait_for(asyncio.wrap_future(future), timeout=max(0.0, remaining))
    except TimeoutError as exc:
        raise HTTPException(
            504, {"error": "request_timeout", "reason": "request_deadline_exceeded"}
        ) from exc


# كلّ مسارٍ بجسم يُعلَن بعد هذا السطر محروس: توكنٌ قبل قراءة الجسم، وسقوفٌ قبل تحليله، وتحقّقٌ خارج
# الحلقة. وفحصُ التوكن داخل كلّ معالِج باقٍ عمداً: لا يعتمد مسارٌ على صنف المسار وحده.
app.router.route_class = rg.guarded_route_class(
    authorize=_require_service_token, begin_request=_begin_request, run_blocking=_run_blocking
)


# ── مساعدات رفيعة تربط النماذج بالوحدات الصرفة ──


# رمزٌ مُصنَّف: كلمتان فأكثر بشرطة سفليّة، ثمّ نهاية النصّ أو ``:`` والتفصيل.
_TYPED_REASON = re.compile(r"[a-z][a-z0-9]*(?:_[a-z0-9]+)+(?::|\Z)")


@contextmanager
def _caller_input_stage(stage: str) -> Iterator[None]:
    """يحوّل ``ValueError`` (ومعه أخطاء الشكل) من معالجة مدخلات المُنادي إلى 422 مُسمّى.

    المُحوِّلات (``agronomic_adapters``)، وتطبيع السياق (``agronomic_context``)، وحزمة الأدلّة
    (``evidence_bundle``) ترفع ``ValueError`` برموزٍ مُصنَّفة — كانت تتسرّب 500 عارية. ما لا يبدأ
    برمز (نصُّ بايثون مثل ``could not convert string``) يصير ``invalid_<stage>``. و``TypeError``
    و``AttributeError`` هنا صنفُ «شكلٍ غير متوقّع» (قائمةٌ حيث يُنتظر قاموس) فيُسمّيان بالمرحلة
    دون نصّ الاستثناء الداخليّ. يُطبَّق على مراحل المدخلات وحدها، لا على المحاكاة.
    """
    try:
        yield
    except HTTPException:
        raise
    except ValueError as exc:
        reason = str(exc)[:200] if _TYPED_REASON.match(str(exc)) else f"invalid_{stage}"
        raise HTTPException(
            422, {"error": "inputs_invalid", "stage": stage, "reason": reason}
        ) from exc
    except (TypeError, AttributeError) as exc:
        raise HTTPException(
            422, {"error": "inputs_invalid", "stage": stage, "reason": f"malformed_{stage}"}
        ) from exc


def _validated_context(context: dict[str, Any]) -> dict[str, Any]:
    with _caller_input_stage("agronomic_context"):
        result = ac.validate_context(context, strict=STRICT_AGRONOMIC_CONTEXT)
    if STRICT_AGRONOMIC_CONTEXT and not result["complete"]:
        raise HTTPException(422, {"error": "agronomic_context_incomplete", **result})
    return result


def _context_inputs(
    context: dict[str, Any], crop: dict, weather: dict, soil: dict, management: dict
):
    if not context:
        return crop, weather, soil, management
    with _caller_input_stage("agronomic_context"):
        ccrop, cweather, csoil, cmanagement = ac.normalized_engine_inputs(context)
    return ccrop or crop, cweather or weather, csoil or soil, cmanagement or management


def _iso_day(value: Any) -> date | None:
    try:
        return date.fromisoformat(str(value).strip()[:10])
    except ValueError:
        return None


def _days(value: Any) -> float:
    """مدّةٌ بالأيّام رقماً أو نصّاً رقميّاً؛ ما لا يُقرأ رقماً ليس مدّةً (0) وPCSE يرفضه باسمه."""
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return 0.0
    try:
        return float(value)
    except ValueError:
        return 0.0


def _check_horizon(weather: Any, agromanagement: Any) -> None:
    """أفق المحاكاة ≤ ``MAX_SIMULATION_DAYS`` — على المدخلات **بعد** تطبيع السياق، فيشمل المسارين.

    PCSE يتطلّب سلسلة يوميّة تغطّي الموسم، فسقف طول السلسلة يحدّ زمن التشغيل؛ والحدّ الأقصى
    للمدّة ومدى الزراعة–الحصاد يُرفضان باسمهما قبل أن يصلا إلى المحرّك.
    """
    weather = weather if isinstance(weather, dict) else {}
    management = agromanagement if isinstance(agromanagement, dict) else {}
    exceeded: str | None = None
    daily = weather.get("daily")
    if isinstance(daily, list) and len(daily) > MAX_SIMULATION_DAYS:
        exceeded = "weather.daily"
    if _days(management.get("max_duration_days")) > MAX_SIMULATION_DAYS:
        exceeded = "agromanagement.max_duration_days"
    start = _iso_day(management.get("planting_date"))
    end = _iso_day(management.get("harvest_date"))
    if start is not None and end is not None and (end - start).days > MAX_SIMULATION_DAYS:
        exceeded = "agromanagement.planting_date..harvest_date"
    if exceeded is not None:
        raise HTTPException(
            422,
            {
                "error": "simulation_horizon_exceeded",
                "reason": exceeded,
                "max_days": MAX_SIMULATION_DAYS,
            },
        )


def _build_bundle(
    req_evidence: list[EvidenceItemIn], *, ndvi: float | None, soil_ph: float | None
) -> dict[str, Any]:
    """Keep explicit evidence and preserve legacy scalars as unverified inputs.

    A scalar has no acquisition time or source identity. Receiving one does not
    establish that a satellite or laboratory measured it.
    """
    items: list[dict[str, Any]] = []
    with _caller_input_stage("evidence"):
        for ev in req_evidence:
            items.append(
                eb.make_evidence_item(
                    source=ev.source,
                    kind=ev.kind,
                    value=ev.value,
                    unit=ev.unit,
                    observed_at=ev.observed_at,
                    strength=ev.strength,
                    confidence=ev.confidence,
                )
            )
        return eb.assemble_bundle(
            items, context={"unverified_inputs": {"ndvi": ndvi, "soil_ph": soil_ph}}
        )


def _release_simulation_slot(_future: Future) -> None:
    _SIM_SLOTS.release()


async def _acquire_simulation_slot(deadline: float) -> None:
    """ينتظر فتحة محاكاة حتى موعد الطلب دون حجب الحلقة؛ نفادها ⇒ 503 مُسمّى."""
    loop = asyncio.get_running_loop()
    while not _SIM_SLOTS.acquire(blocking=False):
        if loop.time() >= deadline:
            raise HTTPException(
                503,
                {
                    "error": "simulation_capacity_exhausted",
                    "reason": "no_simulation_slot_before_request_deadline",
                    "max_concurrent_simulations": MAX_CONCURRENT_SIMULATIONS,
                },
                headers={"Retry-After": "1"},
            )
        await asyncio.sleep(_SLOT_POLL_S)


async def _run_simulation(
    crop: dict[str, Any],
    weather: dict[str, Any],
    soil: dict[str, Any],
    agromanagement: dict[str, Any],
    *,
    deadline: float,
) -> dict[str, Any]:
    """يشغّل المُحوِّل معزولاً (خيط + مهلة + فتحة) ويترجم إخفاقاته المُصنَّفة إلى 422/503/504.

    المهلة = الأقلّ من مهلة المحاكاة وما بقي من موعد الطلب. انقضاؤها ⇒ 504 والطلبُ كلّه يُلغى:
    لا خطّة جزئيّة ولا توصية من مرشّحين حُوكوا قبل الانقضاء.
    """
    _check_horizon(weather, agromanagement)
    loop = asyncio.get_running_loop()
    if loop.time() >= deadline:
        raise HTTPException(
            504, {"error": "simulation_timeout", "reason": "request_deadline_exceeded"}
        )
    await _acquire_simulation_slot(deadline)
    try:
        future = _SIM_EXECUTOR.submit(
            wa.simulate, crop=crop, weather=weather, soil=soil, agromanagement=agromanagement
        )
    except RuntimeError as exc:
        # المنفّذ مُغلَق (إيقاف الخدمة): لا خيط سيُحرّر الفتحة، فتُحرَّر هنا.
        _SIM_SLOTS.release()
        raise HTTPException(
            503, {"error": "simulation_unavailable", "reason": "simulation_executor_unavailable"}
        ) from exc
    future.add_done_callback(_release_simulation_slot)
    remaining = deadline - loop.time()
    budget = max(0.0, min(SIMULATION_TIMEOUT_S, remaining))
    try:
        result = await asyncio.wait_for(asyncio.wrap_future(future), timeout=budget)
    except TimeoutError as exc:
        reason = (
            "request_deadline_exceeded"
            if remaining < SIMULATION_TIMEOUT_S
            else "simulation_timeout_exceeded"
        )
        logger.warning("simulation timed out after %.3fs (%s)", budget, reason)
        raise HTTPException(
            504, {"error": "simulation_timeout", "reason": reason, "timeout_s": round(budget, 3)}
        ) from exc
    except wa.SimulationInputError as exc:
        # بُناة PCSE (``pcse_inputs``) يرفضون النقص باسمه: يومٌ بلا ضغط بخار، موقعٌ بلا ارتفاع،
        # موسمٌ لا يغطّيه الطقس... خطأُ المُنادي لا عطلُ المحرّك ⇒ 422 برمزه، لا 503 ولا رقمٌ مُختلَق.
        raise HTTPException(
            422,
            {"error": "simulation_inputs_invalid", "reason": exc.code, "detail": exc.detail},
        ) from exc
    except RuntimeError as exc:
        # المُحوِّل يفشل مُغلَقاً برموز مُصنَّفة (إنتاج بلا محرّك · راية مشعلة بلا pcse/مدخلات ·
        # محصول خارج السجلّ · فشل PCSE). كانت تتسرّب 500 عارية بلا سبب، فلا يميّز المُنادي
        # (supervisor) «المحرّك غير متاح» من عطل عابر. الرمز المُصنَّف وحده يُعاد (ثوابت المُحوِّل
        # + اسم المحصول المُرسَل)؛ استثناء PCSE الداخليّ يبقى في ``__cause__`` لا في الجسم.
        raise HTTPException(503, {"error": "simulation_unavailable", "reason": str(exc)}) from exc
    if not all(_finite_numbers(result)):
        # يُفحَص هنا قبل المُخطِّط: كان ``profit_planner`` يعدّ غلّةً لانهائيّة «مدخلاً ناقصاً».
        raise HTTPException(
            503, {"error": "simulation_output_invalid", "reason": "non_finite_output"}
        )
    return result


def _finite_numbers(node: Any) -> Iterator[bool]:
    """مخرَج المُحوِّل صغيرٌ ومعلوم الشكل: ``False`` لكلّ float غير منتهٍ فيه."""
    if isinstance(node, dict):
        node = list(node.values())
    if isinstance(node, list):
        for child in node:
            yield from _finite_numbers(child)
    elif isinstance(node, float):
        yield math.isfinite(node)


def _respond(result: dict[str, Any]) -> JSONResponse:
    """يُلحق نسخة المحرّك وبصمة الردّ (AGR-05) ويُسلسله — في الخيط لا في الحلقة.

    مخرَج المحاكاة فُحص منتهياً في ``_run_simulation``، فما لا ينتهي هنا حسابُ الربح وحده: سعرٌ أو
    كلفةٌ منتهيان يفيض جداؤهما عن float ⇒ 422، لا ردّ بلا بصمة.
    """
    result["engine_version"] = rp.ENGINE_VERSION
    try:
        result["output_hash"] = rp.compute_output_hash(result)
    except ValueError as exc:
        raise HTTPException(
            422,
            {"error": "inputs_invalid", "stage": "economics", "reason": "economics_out_of_range"},
        ) from exc
    return JSONResponse(result)


async def _candidates_to_plan(
    candidates: list[CandidateIn],
    weather: dict[str, Any],
    soil: dict[str, Any],
    agromanagement: dict[str, Any],
    *,
    deadline: float,
) -> list[dict[str, Any]]:
    """يشغّل المُحوِّل لكلّ مرشّح ويبني مدخلات المُخطِّط (اسم/غلّة/نطاقها/سعر/كلفة).

    تسلسليّاً داخل الطلب: الطلب الواحد يشغل فتحة واحدة، والتوازي بين الطلبات محدود بالفتحات.
    """
    plan_inputs: list[dict[str, Any]] = []
    for c in candidates:
        sim = await _run_simulation(c.crop, weather, soil, agromanagement, deadline=deadline)
        plan_inputs.append(
            {
                "name": c.name,
                "yield_kg_ha": sim["yield_kg_ha"],
                "yield_interval": sim["yield_interval"],
                "price_per_kg": c.price_per_kg,
                "costs": c.costs,
                "provenance": sim["provenance"],
                "execution_mode": sim.get("execution_mode"),
                "integration_verified": sim.get("integration_verified") is True,
            }
        )
    return plan_inputs


def _plan_with_labels(plan_inputs: list[dict[str, Any]], evidence_hash: str) -> dict[str, Any]:
    """خطّةٌ تحمل وسم أضعف مرشّحٍ فيها؛ ولكلّ مرشّحٍ وسمُه في ``ranked``/``insufficient``."""
    plan = pp.plan_profit(plan_inputs, evidence_hash=evidence_hash)
    return {**plan, **wa.weakest_execution(plan_inputs)}


class _Prepared(NamedTuple):
    """مدخلات الطلب بعد التحقّق والتطبيع والبصم — كلُّها محسوبةٌ في الخيط."""

    context_validation: dict[str, Any]
    crop: dict[str, Any]
    weather: dict[str, Any]
    soil: dict[str, Any]
    management: dict[str, Any]
    bundle: dict[str, Any]
    evidence_hash: str


def _snapshot_ndvi(context: dict[str, Any]) -> tuple[bool, Any]:
    """(وُجد؟، القيمة) من ``vegetation_snapshot.indices.ndvi.value``؛ شكلٌ آخر ⇒ 422 لا 500."""
    with _caller_input_stage("vegetation_snapshot"):
        indices = (context.get("vegetation_snapshot") or {}).get("indices") or {}
        item = indices.get("ndvi") or {}
        return "value" in item.keys(), item.get("value")


def _prepare(
    req: "SimulateRequest | PlanRequest | RecommendRequest",
    *,
    crop: dict[str, Any] | None = None,
) -> _Prepared:
    context_validation = _validated_context(req.agronomic_context)
    crop, weather, soil, management = _context_inputs(
        req.agronomic_context, crop or {}, req.weather, req.soil, req.agromanagement
    )
    ndvi = soil_ph = None
    if isinstance(req, RecommendRequest):
        found, value = _snapshot_ndvi(req.agronomic_context)
        ndvi = value if found else req.ndvi
        soil_ph = soil.get("ph", req.soil_ph)
    bundle = _build_bundle(getattr(req, "evidence", []), ndvi=ndvi, soil_ph=soil_ph)
    with _caller_input_stage("evidence"):
        evidence_hash = eb.bundle_hash(bundle)
    return _Prepared(context_validation, crop, weather, soil, management, bundle, evidence_hash)


def _recommendation(
    req: RecommendRequest, prepared: _Prepared, plan_inputs: list[dict[str, Any]]
) -> JSONResponse:
    bundle, evidence_hash = prepared.bundle, prepared.evidence_hash
    context_validation = prepared.context_validation
    with _caller_input_stage("evidence"):
        confidence = eb.compose_confidence(bundle["items"])
    plan = _plan_with_labels(plan_inputs, evidence_hash)
    labels = wa.weakest_execution(plan_inputs)

    # مدخلات إعادة التشغيل: قانونيّة وخالية من الطوابع الحيّة.
    replay_inputs = {
        "field_id": req.field_id,
        "evidence_bundle": bundle,
        "candidates": plan_inputs,
        "weather": prepared.weather,
        "soil": prepared.soil,
        "agromanagement": prepared.management,
        "agronomic_context": req.agronomic_context,
        "agronomic_context_hash": context_validation["context_hash"],
    }
    with _caller_input_stage("replay_inputs"):
        envelope = rp.build_envelope(replay_inputs, {"plan": plan}, evidence_hash=evidence_hash)

    evidence_sufficient = context_validation["complete"] and any(
        eb.evidence_is_usable(item) for item in bundle["items"]
    )
    notes = []
    if not evidence_sufficient:
        notes.append("لا أدلّة كافية — الثقة منخفضة عمداً (fail-closed)")

    veg = req.agronomic_context.get("vegetation_snapshot") or {}
    return _respond(
        {
            "field_id": req.field_id,
            "evidence_hash": evidence_hash,
            "replay_hash": envelope["replay_hash"],
            "evidence_sufficient": evidence_sufficient,
            "confidence": confidence,
            "agronomic_context_validation": context_validation,
            "vegetation_snapshot_hash": veg.get("snapshot_hash"),
            **labels,
            "plan": plan,
            # الاختيار نتيجةُ مقارنةٍ بكلّ المرشّحين، فوسمُه وسمُ أضعفهم لا وسمُ الفائز.
            "recommendation": {
                "crop": plan["best"],
                "expected_profit": plan["best_expected_profit"],
                **labels,
            }
            if evidence_sufficient
            else None,
            "notes": notes,
        }
    )


@app.post("/v1/recommend")
async def recommend(req: RecommendRequest, x_agent_token: str = Header(None)):
    """توصية مُدقَّقة: أدلّة ⇒ محاكاة ⇒ تخطيط ربح، مع بصمتَي evidence_hash + replay_hash."""
    _require_service_token(x_agent_token)
    deadline = _request_deadline()
    prepared = await _run_blocking(_prepare, req, deadline=deadline)
    # مرشّحون صريحون أو مرشّح واحد افتراضيّ من req.crop يُحاكى باسمه. بلا سعر ولا كلفة فهو
    # «غير كافٍ» في المُخطِّط (fail-closed) لا ربحٌ من أصفار مُفترَضة.
    candidates = req.candidates or [CandidateIn(name=req.crop, crop={"name": req.crop})]
    plan_inputs = await _candidates_to_plan(
        candidates, prepared.weather, prepared.soil, prepared.management, deadline=deadline
    )
    return await _run_blocking(_recommendation, req, prepared, plan_inputs, deadline=deadline)


@app.post("/v1/simulate")
async def simulate(req: SimulateRequest, x_agent_token: str = Header(None)):
    """محاكاة غلّة/كتلة حيويّة/ماء عبر مُحوِّل PCSE/WOFOST (أو البديل الحتميّ)."""
    _require_service_token(x_agent_token)
    deadline = _request_deadline()
    prepared = await _run_blocking(lambda: _prepare(req, crop=req.crop), deadline=deadline)
    result = await _run_simulation(
        prepared.crop, prepared.weather, prepared.soil, prepared.management, deadline=deadline
    )
    result["agronomic_context_validation"] = prepared.context_validation
    return await _run_blocking(_respond, result, deadline=deadline)


@app.post("/v1/plan")
async def plan(req: PlanRequest, x_agent_token: str = Header(None)):
    """خطّة ربح مرتّبة من مرشّحين، مع بصمة حزمة الأدلّة الحاكمة."""
    _require_service_token(x_agent_token)
    deadline = _request_deadline()
    prepared = await _run_blocking(_prepare, req, deadline=deadline)
    plan_inputs = await _candidates_to_plan(
        req.candidates, prepared.weather, prepared.soil, prepared.management, deadline=deadline
    )

    def _finish() -> JSONResponse:
        result = _plan_with_labels(plan_inputs, prepared.evidence_hash)
        result["agronomic_context_validation"] = prepared.context_validation
        return _respond(result)

    return await _run_blocking(_finish, deadline=deadline)


@app.post("/v1/replay/verify")
async def replay_verify(req: ReplayVerifyRequest, x_agent_token: str = Header(None)):
    """إعادة حساب بصمة **مدخلات** يقدّمها المُنادي ومقارنتها بـ``prior_hash`` — لا أكثر (AGR-05).

    لا تُثبت أنّ المحرّك أنتج ردّاً سابقاً: المحرّك لا يحفظ مخرجاته ولا يوقّعها، والمدخلات من
    المُنادي. لذا يقول الردّ ``proves_prior_output=false`` صراحةً. لمقارنة ردٍّ محفوظ: أعد حساب
    ``output_hash`` عليه (``replay.compute_output_hash``) وقارنه بما أعاده المحرّك حينها.
    """
    _require_service_token(x_agent_token)
    engine_version = req.engine_version or rp.ENGINE_VERSION

    def _recompute() -> tuple[str, bool]:
        with _caller_input_stage("replay_inputs"):
            return (
                rp.compute_replay_hash(req.inputs, engine_version=engine_version),
                rp.verify_replay(req.inputs, req.prior_hash, engine_version=engine_version),
            )

    recomputed, verified = await _run_blocking(_recompute, deadline=_request_deadline())
    return {
        "check": "input_hash_recomputation",
        "verified": verified,
        "proves_prior_output": False,
        # لا محاكاة هنا ولا رقمَ محرّك: أيُّ وسمٍ داخل ``inputs`` قولُ المُنادي ولا يُنقَل عنه.
        "execution_mode": wa.EXECUTION_NOT_RUN,
        "integration_verified": False,
        "provenance": None,
        "recomputed_hash": recomputed,
        "prior_hash": req.prior_hash,
        "engine_version": engine_version,
        "current_engine_version": rp.ENGINE_VERSION,
    }


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="0.0.0.0", port=8000)
