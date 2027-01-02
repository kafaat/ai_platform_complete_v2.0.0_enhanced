"""``AI_PROVIDER=vllm`` بلا خادم vLLM حيّ ⇒ سببٌ مُسمّى في ``/readyz`` لا صمت (مراجعة v25).

**العطل:** ``docker-compose.v9.yml`` يضبط ``AI_PROVIDER: ${AI_PROVIDER:-local}`` لخدمتَي
المنصّة والمستشار، والحاوي ``sahool-vllm-jais`` لا يعمل إلّا تحت ``profiles: [vllm]``.
فاختيارُ vllm بلا الملفّ الشخصيّ كان يجعل فحصَ الإقلاع يُعيد ``not_requested`` —
``/readyz`` يقول «لم يُطلَب توليد» — ثمّ يسقط كلُّ نداءٍ حيٍّ بـ``ConnectError`` إلى جواب
الأدلّة صامتاً.

**ما يُثبِته هذا الملفّ** بـ``httpx.MockTransport`` (لا شبكة):
  • خادمٌ غيرُ قابلٍ للحلّ/الوصول ⇒ ``vllm_unreachable`` + تلميحٌ يُسمّي ``--profile vllm``.
  • مهلة ⇒ ``vllm_timeout`` · ردٌّ غيرُ 200 ⇒ ``vllm_http_error`` · نموذجٌ غيرُ مخدوم ⇒
    ``vllm_model_not_served`` · خادمٌ يخدمه ⇒ ``completed``.
  • الفحصُ ``GET /models`` بلا جسم — لا بياناتِ مستخدم ولا تركيب.
  • ``lifespan`` و``/readyz`` **الحقيقيّتان**: الإيصالُ الفاشل يظهر في ``/readyz``، والخدمةُ
    تبقى ``ready`` (التوليدُ اختياريٌّ بعقدٍ fail-safe) — لا 503 ولا انهيار.

**ما لا يفحصه، صراحةً:** لا يُشغّل vLLM حقيقيّاً. شكلُ ``GET /v1/models`` (``data[].id``)
مأخوذٌ من عقد OpenAI-compatible الذي يُعلنه vLLM، لا من قياسٍ حيٍّ في هذه الجلسة.
والمنصّةُ (``sahool-platform``) لا تنادي vLLM وقتَ التشغيل أصلاً — ``ai_provider_config``
يُغذّي كتالوجاً ثابتاً (``/api/v1/ai/models``) و``chat_proxy_reference`` ملفٌّ مرجعيّ غيرُ
مُركَّب — فلا فحصَ جاهزيّةٍ يُضاف لها.
"""

from __future__ import annotations

import asyncio
import types
from datetime import datetime

import httpx
import pytest

pytestmark = pytest.mark.unit

from services.ai_agronomist import ai_generation as G  # noqa: E402

_MODEL = "jais-natural-farmer"


@pytest.fixture(autouse=True)
def _vllm_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AI_PROVIDER", "vllm")
    monkeypatch.setenv("AI_GENERATION_ENABLED", "true")
    monkeypatch.setenv("VLLM_BASE_URL", "http://sahool-vllm-jais:8000/v1")
    monkeypatch.setenv("VLLM_API_KEY", "probe-key")
    for name in ("AI_MODEL", "AI_MODELS", "VLLM_MODEL"):
        monkeypatch.delenv(name, raising=False)


def _route(monkeypatch: pytest.MonkeyPatch, handler) -> list[httpx.Request]:
    seen: list[httpx.Request] = []
    real = httpx.AsyncClient

    def recording(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return handler(request)

    monkeypatch.setattr(
        httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(recording), **kw)
    )
    return seen


def _unreachable(request: httpx.Request) -> httpx.Response:
    # ما يقع فعلاً حين لا يعمل الحاوي: اسمُ الخدمة لا يُحَلّ على شبكة compose.
    raise httpx.ConnectError("[Errno -2] Name or service not known", request=request)


def _probe() -> dict[str, str]:
    return asyncio.run(G.preload_local_generation())


async def test_provider_snapshot_detects_ollama_digest_drift_and_outage_after_startup(monkeypatch):
    from services.ai_agronomist import main

    monkeypatch.setenv("AI_PROVIDER", "local")
    monkeypatch.setenv("OLLAMA_BASE_URL", "http://sahool-ollama:11434")
    monkeypatch.setenv("OLLAMA_REQUIRED_GENERATION_DIGEST", "sha256:" + "a" * 64)
    monkeypatch.setattr(
        main.app.state,
        "generation_startup",
        {"status": "completed", "model": "llama3.2:3b"},
        raising=False,
    )
    outcomes = iter(["a" * 64, "b" * 64, None])

    def inventory(request):
        digest = next(outcomes)
        if digest is None:
            raise httpx.ConnectError("synthetic provider outage", request=request)
        return httpx.Response(200, json={"models": [{"name": "llama3.2:3b", "digest": digest}]})

    seen = _route(monkeypatch, inventory)
    for expected in ("model_observed", "digest_mismatch", "unavailable"):
        snapshot = await main.ai_provider_snapshot()
        assert snapshot["available"] is True  # existing configuration verdict
        observed = snapshot["runtime_observation"]
        assert observed["status"] == expected
        assert observed["probe"] == "model_inventory"
        assert observed["model"] == "llama3.2:3b"
        assert datetime.fromisoformat(observed["observed_at"]) < datetime.fromisoformat(
            observed["expires_at"]
        )
    assert [(request.method, request.url.path) for request in seen] == [("GET", "/api/tags")] * 3


@pytest.mark.parametrize(
    "provider,enabled,status", [("vllm", "false", "disabled"), ("anthropic", "true", "not_probed")]
)
async def test_provider_snapshot_does_not_contact_disabled_or_external_provider(
    monkeypatch, provider, enabled, status
):
    from services.ai_agronomist import main

    monkeypatch.setenv("AI_PROVIDER", provider)
    monkeypatch.setenv("AI_GENERATION_ENABLED", enabled)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "probe-key")
    monkeypatch.setenv("ANTHROPIC_MODEL", "configured-test-model")
    monkeypatch.setenv("AI_MODELS", "configured-test-model")
    seen = _route(monkeypatch, _unreachable)
    snapshot = await main.ai_provider_snapshot()
    assert snapshot["available"] is True
    assert snapshot["runtime_observation"] == {"status": status}
    assert seen == []


@pytest.mark.parametrize("model", [_MODEL, "different-model"])
async def test_vllm_observation_checks_the_model_currently_served(monkeypatch, model):
    seen = _route(monkeypatch, lambda _: httpx.Response(200, json={"data": [{"id": model}]}))
    observation = await G.observe_provider_inventory()
    assert observation["status"] == ("model_observed" if model == _MODEL else "model_missing")
    assert observation["provider"] == "vllm"
    (request,) = seen
    assert request.method == "GET"
    assert request.url.path == "/v1/models"


@pytest.mark.parametrize("digest_matches", [True, False])
async def test_ollama_pin_controls_both_preload_and_generation(monkeypatch, digest_matches):
    monkeypatch.setenv("AI_PROVIDER", "local")
    monkeypatch.setenv("OLLAMA_BASE_URL", "http://sahool-ollama:11434")
    monkeypatch.setenv("OLLAMA_REQUIRED_GENERATION_DIGEST", "a" * 64)
    digest = ("a" if digest_matches else "b") * 64

    def rpc(request):
        if request.url.path == "/api/tags":
            return httpx.Response(200, json={"models": [{"name": "llama3.2:3b", "digest": digest}]})
        if request.url.path == "/api/generate":
            return httpx.Response(200, json={"done": True})
        return httpx.Response(200, json={"choices": [{"message": {"content": "جواب"}}]})

    seen = _route(monkeypatch, rpc)
    preload = await G.preload_local_generation()
    generation = await G.generate("سؤال", "أدلة")
    paths = [request.url.path for request in seen]
    if digest_matches:
        assert preload["status"] == "completed"
        assert generation is not None and generation.text == "جواب"
        assert paths == ["/api/tags", "/api/generate", "/api/tags", "/v1/chat/completions"]
    else:
        assert preload["status"] == "failed" and preload["reason"] == "digest_mismatch"
        assert generation is None
        assert paths == ["/api/tags", "/api/tags"]


async def test_optional_ollama_pin_cannot_attest_a_different_catalog_model(monkeypatch):
    monkeypatch.setenv("AI_PROVIDER", "local")
    monkeypatch.setenv("AI_MODEL", "llama3.2:3b")
    monkeypatch.setenv("AI_MODELS", "llama3.2:3b,other:latest")
    monkeypatch.setenv("OLLAMA_REQUIRED_GENERATION_DIGEST", "a" * 64)
    seen = _route(monkeypatch, _unreachable)

    assert await G.generate("سؤال", "أدلة", "other:latest") is None
    assert seen == []


def test_unreachable_vllm_is_a_named_failure_with_the_profile_hint(monkeypatch) -> None:
    seen = _route(monkeypatch, _unreachable)
    receipt = _probe()
    assert receipt["status"] == "failed"
    assert receipt["provider"] == "vllm"
    assert receipt["reason"] == "vllm_unreachable"
    assert receipt["error"] == "ConnectError"
    assert receipt["model"] == _MODEL
    assert "--profile vllm" in receipt["hint_ar"]
    assert "sahool-vllm-jais" in receipt["hint_ar"]
    assert len(seen) == 1


def test_the_probe_is_a_bodyless_get_models_with_the_configured_auth(monkeypatch) -> None:
    """لا تركيبَ ولا بياناتِ مستخدم — ``GET /v1/models`` فقط، وبمفتاح المشغّل إن ضُبط."""
    seen = _route(
        monkeypatch,
        lambda r: httpx.Response(200, json={"object": "list", "data": [{"id": _MODEL}]}),
    )
    receipt = _probe()
    assert receipt == {"status": "completed", "provider": "vllm", "model": _MODEL}
    (request,) = seen
    assert request.method == "GET"
    assert request.url.path == "/v1/models"
    assert request.content == b""
    assert request.headers["authorization"] == "Bearer probe-key"


@pytest.mark.parametrize(
    ("handler", "reason", "extra"),
    [
        pytest.param(
            lambda r: (_ for _ in ()).throw(httpx.ReadTimeout("slow", request=r)),
            "vllm_timeout",
            {"error": "ReadTimeout"},
            id="مهلة",
        ),
        pytest.param(
            lambda r: httpx.Response(401, json={"error": "unauthorized"}),
            "vllm_http_error",
            {"http_status": "401"},
            id="401 — مفتاحٌ خاطئ",
        ),
        pytest.param(
            lambda r: httpx.Response(200, text="<html>not vllm</html>"),
            "vllm_invalid_response",
            {},
            id="ليس JSON",
        ),
        pytest.param(
            lambda r: httpx.Response(200, json={"data": [{"id": "other-model"}]}),
            "vllm_model_not_served",
            {"served_models": "other-model"},
            id="نموذجٌ آخر مخدوم",
        ),
    ],
)
def test_each_failure_class_has_its_own_named_reason(monkeypatch, handler, reason, extra) -> None:
    _route(monkeypatch, handler)
    receipt = _probe()
    assert receipt["status"] == "failed" and receipt["provider"] == "vllm"
    assert receipt["reason"] == reason
    for key, value in extra.items():
        assert receipt[key] == value


def test_generation_disabled_does_not_probe_vllm(monkeypatch) -> None:
    monkeypatch.setenv("AI_GENERATION_ENABLED", "false")
    seen = _route(monkeypatch, _unreachable)
    assert _probe() == {"status": "not_requested"}
    assert seen == [], "vLLM لا يُستعمَل حين التوليدُ مُعطَّل — فلا فحص"


def test_the_real_lifespan_and_readyz_report_the_named_reason_without_503(monkeypatch) -> None:
    """الشاهدُ الطرفيّ: ``lifespan`` تُشغّل الفحصَ الحقيقيّ و``/readyz`` تكشف إيصالَه.

    الاعتماديّاتُ الصلبة (RAG/KG/platform) جاهزة، وvLLM غيرُ قابلٍ للحلّ. المتوقَّع:
    ``ready`` (التوليد اختياريّ بعقد) **و** ``generation_startup.reason == vllm_unreachable``.
    """
    pytest.importorskip("fastapi")
    from services.ai_agronomist import main as M

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/readyz"):
            if "rag-retrieval" in request.url.host:
                return httpx.Response(
                    200,
                    json={
                        "status": "ready",
                        "embedding_contract_parity": True,
                        "collection_vector_schema_parity": True,
                        "sparse_index_hydrated": True,
                        "sparse_index_count": 3,
                        "canonical_payload_parity": False,
                    },
                )
            return httpx.Response(200, json={"status": "ready"})
        return _unreachable(request)

    seen = _route(monkeypatch, handler)
    monkeypatch.setattr(M, "_GENERATION_RETRY_DELAYS", (0.0,))

    async def scenario() -> dict:
        app = types.SimpleNamespace(state=types.SimpleNamespace())
        monkeypatch.setattr(M, "app", app)
        async with M.lifespan(app):
            for _ in range(400):
                models_calls = [r for r in seen if r.url.path.endswith("/models")]
                if len(models_calls) >= 2:  # الفحصُ الأوّل + إعادةٌ واحدة من الجدول
                    break
                await asyncio.sleep(0.005)
            await asyncio.sleep(0.01)
            return await M.readyz()

    body = asyncio.run(scenario())
    assert body["status"] == "ready"
    startup = body["generation_startup"]
    assert startup["status"] == "failed"
    assert startup["reason"] == "vllm_unreachable"
    assert "--profile vllm" in startup["hint_ar"]
    assert sum(1 for r in seen if r.url.path.endswith("/models")) == 2, (
        "الفشلُ يُعاد فحصُه بجدول AI_GENERATION_PRELOAD_RETRY_DELAYS نفسِه"
    )


@pytest.mark.parametrize("served", ["other", None, "", False, _MODEL])
async def test_generation_refuses_conflicting_served_model(monkeypatch, served):
    _route(
        monkeypatch,
        lambda req: httpx.Response(
            200, json={"model": served, "choices": [{"message": {"content": "جواب"}}]}
        ),
    )
    answer = await G.generate("سؤال", "أدلة")
    assert (answer is not None) == (served == _MODEL)


@pytest.mark.parametrize("provider", ["local", "vllm"])
async def test_native_tools_require_explicit_model_before_execution(monkeypatch, provider):
    monkeypatch.setenv("AI_PROVIDER", provider)
    attempted = []

    async def record(*args, **kwargs):
        attempted.append(args)
        return {}

    monkeypatch.setattr(G.tool_loop, "run_tool_calls_in_thread", record)
    call = {
        "id": "read",
        "type": "function",
        "function": {"name": "get_field_state", "arguments": "{}"},
    }
    data = {
        "choices": [
            {"finish_reason": "tool_calls", "message": {"content": None, "tool_calls": [call]}}
        ]
    }
    seen = _route(monkeypatch, lambda req: httpx.Response(200, json=data))
    result = await G.generate(
        "اقرأ الحقل",
        "أدلة",
        tenant_id="farm",
        allowed_capabilities=["can_read_field_data"],
        tool_fetcher=lambda *args: {},
    )
    assert not attempted
    assert result is None and len(seen) == 1
