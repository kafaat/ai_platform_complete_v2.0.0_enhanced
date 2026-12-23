"""تهيئةُ local-ai-rag تُعاد بحدود وتراجعٍ، و/readyz يميّز الفشلَ النهائيّ عن التحميل (P0).

التدقيق الموحَّد 2026-09-13: كانت ``_init_models_background`` محاولةً واحدة؛ تأخّرُ
Qdrant/Ollama ثوانيَ عند الإقلاع يترك الخدمة 503 إلى الأبد بينما /readyz يقول «قيد
التحميل». الوحدةُ النقيّة ``init_retry`` تُختبَر بحقن ``sleep`` ومُهيّئ صناعيّ — بلا
شبكة ولا FastAPI؛ وربطُها بـ``main.py`` و``/readyz`` يُثبَّت على المصدر.
"""

from __future__ import annotations

import asyncio
import importlib.util
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[1]
SERVICE = ROOT / "services" / "local-ai-rag"
MAIN = SERVICE / "main.py"


@pytest.fixture(scope="module")
def retry():
    spec = importlib.util.spec_from_file_location(
        "_local_ai_rag_init_retry", SERVICE / "init_retry.py"
    )
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


def test_backoff_is_exponential_and_capped(retry):
    assert retry.backoff_seconds(1, base=5, cap=60) == 5
    assert retry.backoff_seconds(2, base=5, cap=60) == 10
    assert retry.backoff_seconds(4, base=5, cap=60) == 40
    assert retry.backoff_seconds(9, base=5, cap=60) == 60


def test_backoff_stays_bounded_for_huge_attempt_budgets(retry):
    """Copilot على #1001 (مكتومة): `2 ** (attempt-1)` كان يُحسَب قبل `min` — سقفٌ ضخم يبني عدداً
    هائلاً (تعليق/MemoryError) عند جدولة الإعادة."""
    assert retry.backoff_seconds(10**9, base=5, cap=60) == 60
    assert retry.backoff_seconds(10**9, base=0, cap=60) == 0.0
    assert retry.backoff_seconds(3, base=5, cap=12) == 12  # يتوقّف عند السقف


def test_backoff_fails_closed_on_negative_or_non_finite_bounds(retry):
    """Copilot على #1001 (مكتومة): قاعدةٌ سالبة كانت تُعيد زمناً سالباً ⇒ حلقةُ إعادة ضيّقة."""
    for base, cap in ((-5, 60), (5, -1), (float("nan"), 60), (5, float("inf"))):
        with pytest.raises(ValueError):
            retry.backoff_seconds(1, base=base, cap=cap)


def test_non_numeric_attempt_budget_falls_back_instead_of_killing_the_import(retry):
    """Copilot على #1001: `int(os.getenv(...))` على نصّ غير رقميّ كان يُسقِط الوحدة عند الاستيراد."""
    assert retry.int_or_default("abc", 6, name="X") == 6
    assert retry.int_or_default("", 6, name="X") == 6
    assert retry.int_or_default(None, 6, name="X") == 6
    assert retry.int_or_default(" 3 ", 6, name="X") == 3
    assert retry.int_or_default("-2", 6, name="X") == -2  # التقييدُ الأدنى مسؤوليّةُ المُنادي
    src = MAIN.read_text(encoding="utf-8")
    assert 'int_or_default(\n    os.getenv("RAG_INIT_MAX_ATTEMPTS", "6")' in src
    assert 'int(os.getenv("RAG_INIT_MAX_ATTEMPTS"' not in src, (
        "نصٌّ غير رقميّ في RAG_INIT_MAX_ATTEMPTS يُسقِط الخدمة قبل /readyz — يجب أن يمرّ بحدود الإعداد"
    )


def test_lifespan_owns_and_cancels_the_init_task():
    """Copilot على #1001 (مكتومة): مهمّةُ التهيئة كانت fire-and-forget — تستمرّ بعد الإيقاف وتتسرّب."""
    src = MAIN.read_text(encoding="utf-8")
    lifespan = src.split("async def lifespan(", 1)[1].split("\n\n\n", 1)[0]
    assert "init_task = asyncio.create_task(_init_models_background())" in lifespan
    assert "finally:" in lifespan and "init_task.cancel()" in lifespan
    assert "with suppress(asyncio.CancelledError):\n                await init_task" in lifespan
    assert "asyncio.create_task(_init_models_background())\n" not in src.replace(
        "init_task = asyncio.create_task(_init_models_background())\n", ""
    ), "إنشاءُ مهمّةٍ بلا احتفاظ بمرجعها يعني تهيئةً تستمرّ بعد توقّف التطبيق"


def test_config_boundary_normalises_backoff_values(retry):
    """القيمُ غير الصالحة تُستبدَل بالافتراضيّ عند الحدود (لا في منتصف حلقة الإعادة)."""
    ok = retry.non_negative_float("2.5", 5.0, name="X")
    assert ok == 2.5
    assert retry.non_negative_float(None, 5.0, name="X") == 5.0
    assert retry.non_negative_float("  ", 5.0, name="X") == 5.0
    for bad in ("-5", "nan", "inf", "-inf", "abc"):
        assert retry.non_negative_float(bad, 60.0, name="X") == 60.0, bad
    assert retry.non_negative_float("0", 60.0, name="X") == 0.0  # الصفر مسموح (بلا تراجع)
    # main.py يمرّ بهذه الحدود لكلا المتغيّرين — لا `float(os.getenv(...))` عارٍ.
    src = MAIN.read_text(encoding="utf-8")
    for var, default in (("RAG_INIT_BACKOFF_BASE_S", "5"), ("RAG_INIT_BACKOFF_CAP_S", "60")):
        assert f'non_negative_float(\n    os.getenv("{var}", "{default}")' in src, var
        assert f'float(os.getenv("{var}"' not in src, (
            f"{var} يُقرأ بلا تطبيع — السالبُ يصير تراجعاً صفريّاً وحلقةَ إعادة ضيّقة"
        )


@pytest.mark.asyncio
async def test_transient_failure_is_retried_until_ready(retry):
    attempts = {"n": 0}
    sleeps: list[float] = []

    async def flaky():
        attempts["n"] += 1
        if attempts["n"] < 3:
            raise ConnectionError("qdrant not up yet")

    async def fake_sleep(s):
        sleeps.append(s)

    state = retry.new_state()
    out = await retry.run_init_with_retry(
        flaky, state, max_attempts=5, base=5, cap=60, sleep=fake_sleep
    )
    assert out["status"] == "ready" and out["attempts"] == 3
    assert out["last_error"] is None
    assert state == out  # الحالة المشتركة (التي يقرؤها /readyz) حُدِّثت في مكانها
    assert sleeps == [5, 10]


@pytest.mark.asyncio
async def test_exhausted_attempts_are_reported_as_failed_not_pending(retry):
    def always_down():
        raise RuntimeError("collection missing")

    async def no_sleep(_s):
        return None

    state = retry.new_state()
    out = await retry.run_init_with_retry(
        always_down, state, max_attempts=3, base=1, cap=1, sleep=no_sleep
    )
    assert out["status"] == "failed" and out["attempts"] == 3
    assert "collection missing" in out["last_error"]


@pytest.mark.asyncio
async def test_intermediate_state_is_retrying_not_pending(retry):
    seen: list[str] = []
    state = retry.new_state()

    async def observe(_s):
        seen.append(state["status"])

    calls = {"n": 0}

    def once_then_ok():
        calls["n"] += 1
        if calls["n"] == 1:
            raise TimeoutError("ollama")

    await retry.run_init_with_retry(
        once_then_ok, state, max_attempts=2, base=1, cap=1, sleep=observe
    )
    assert seen == ["retrying"] and state["status"] == "ready"


def test_main_wires_background_init_and_readyz_through_the_shared_state():
    src = MAIN.read_text(encoding="utf-8")
    assert "import init_retry" in src
    assert "_init_state: dict = init_retry.new_state()" in src
    assert "await init_retry.run_init_with_retry(" in src
    assert "max_attempts=INIT_MAX_ATTEMPTS" in src
    # /readyz يميّز الفشل النهائيّ ويذكر المحاولات وآخر خطأ.
    readyz = src[src.index('@app.get("/readyz")') :]
    assert '"init_failed" if failed else "initialising"' in readyz
    assert '"init_attempts": _init_state.get("attempts", 0)' in readyz
    assert '"last_error": _init_state.get("last_error")' in readyz


@pytest.mark.asyncio
async def test_initializer_returning_a_task_or_future_is_awaited_not_assumed_ready(retry):
    """Copilot على #1001: Task/Future awaitable لا coroutine — يجب انتظاره لا اعتباره نجاحاً."""
    import asyncio

    calls = {"n": 0}

    def init_returning_future():
        calls["n"] += 1
        fut = asyncio.get_running_loop().create_future()
        if calls["n"] == 1:
            fut.set_exception(RuntimeError("qdrant down"))
        else:
            fut.set_result(None)
        return fut

    async def no_sleep(_s):
        return None

    state = retry.new_state()
    out = await retry.run_init_with_retry(
        init_returning_future, state, max_attempts=3, base=1, cap=1, sleep=no_sleep
    )
    assert out["status"] == "ready" and out["attempts"] == 2

    async def slow_ok():
        await asyncio.sleep(0)

    def init_returning_task():
        return asyncio.create_task(slow_ok())

    state2 = retry.new_state()
    out2 = await retry.run_init_with_retry(
        init_returning_task, state2, max_attempts=1, base=1, cap=1, sleep=no_sleep
    )
    assert out2["status"] == "ready"


def test_readyz_reports_the_clamped_attempt_budget_not_the_raw_env():
    """Copilot على #1001: صفرٌ أو سالب في RAG_INIT_MAX_ATTEMPTS يُقيَّد إلى 1 عند التعريف
    — فما يُنفَّذ وما يُبلَّغ في /readyz قيمةٌ واحدة، ويُسجَّل تحذير."""
    src = MAIN.read_text(encoding="utf-8")
    assert "INIT_MAX_ATTEMPTS = max(1, _INIT_MAX_ATTEMPTS_RAW)" in src
    assert "if _INIT_MAX_ATTEMPTS_RAW < 1:" in src
    readyz = src[src.index('@app.get("/readyz")') :]
    assert '"init_max_attempts": INIT_MAX_ATTEMPTS' in readyz
    assert "_INIT_MAX_ATTEMPTS_RAW" not in readyz


# ── تدقيقُ التشغيل الحيّ 2026-09-29: الاستسلامُ النهائيّ وسببُه المجهول ─────────────────
#
# على آلةٍ نظيفة استُنفِدت المحاولاتُ الستّ والنماذجُ لم تُسحَب بعد، فصارت الحالةُ `failed`
# **إلى الأبد** (لا إعادةَ حتّى إعادةِ تشغيل الحاوية)، وآخرُ خطأٍ عامٌّ لا يقول أيُّ تبعيّةٍ غابت.
# مقيسٌ بالشيفرة الأصليّة أمام Ollama بلا نماذج: `attempts=6 status=failed reason=None` ثمّ
# تعود الدالّة، و`last_error='RuntimeError: Ollama not available — …'`.


@pytest.mark.asyncio
async def test_keep_retrying_outlives_the_budget_and_recovers_when_the_dependency_appears(retry):
    """بعد الميزانية: `failed` صادقة **والإعادةُ مستمرّة** بفاصلٍ مسقوف، والتعافي بلا إعادة تشغيل."""
    calls = {"n": 0}
    seen: list[tuple[str, str | None, float | None]] = []
    state = retry.new_state()

    def dependency_appears_on_attempt_nine():
        calls["n"] += 1
        if calls["n"] < 9:
            raise retry.InitNotReady("collection_missing", "sahool_agri_kb does not exist")

    async def observe(delay):
        seen.append((state["status"], state["reason"], state["next_retry_s"]))
        assert delay == state["next_retry_s"]

    out = await retry.run_init_with_retry(
        dependency_appears_on_attempt_nine,
        state,
        max_attempts=6,
        base=5,
        cap=60,
        sleep=observe,
        keep_retrying=True,
    )
    assert out["status"] == "ready" and out["attempts"] == 9
    assert out["reason"] is None and out["next_retry_s"] is None and out["last_error"] is None
    assert [s for s, _, _ in seen] == ["retrying"] * 5 + ["failed"] * 3
    assert {r for _, r, _ in seen} == {"collection_missing"}
    assert [d for _, _, d in seen] == [5, 10, 20, 40, 60, 60, 60, 60], "الفاصلُ غيرُ مسقوف"


@pytest.mark.asyncio
async def test_keep_retrying_never_becomes_a_hot_loop(retry):
    """تراجعٌ صفريّ مسموحٌ داخل الميزانية؛ بلا نهايةٍ للمحاولات يصير حلقةً ساخنة — فالأرضيّة."""
    delays: list[float] = []

    async def record(delay):
        delays.append(delay)
        if len(delays) >= 4:
            raise asyncio.CancelledError

    def always_down():
        raise ConnectionError("qdrant down")

    state = retry.new_state()
    with pytest.raises(asyncio.CancelledError):
        await retry.run_init_with_retry(
            always_down, state, max_attempts=2, base=0, cap=0, sleep=record, keep_retrying=True
        )
    assert delays[0] == 0.0
    assert all(d >= retry.PERSISTENT_RETRY_FLOOR_S for d in delays[1:])
    assert state["status"] == "failed" and state["reason"] == "unclassified"


@pytest.mark.asyncio
async def test_the_default_still_ends_at_the_budget(retry):
    """السلوكُ الافتراضيّ للوحدة لم يتبدّل: من لا يطلب الاستمرار يحصل على نهايةٍ مُعلَنة."""

    async def no_sleep(_s):
        return None

    def down():
        raise retry.InitNotReady("model_missing", "nomic-embed-text:latest")

    state = retry.new_state()
    out = await retry.run_init_with_retry(
        down, state, max_attempts=2, base=1, cap=1, sleep=no_sleep
    )
    assert out["status"] == "failed" and out["attempts"] == 2
    assert out["reason"] == "model_missing" and out["next_retry_s"] is None


def test_only_init_not_ready_names_a_reason(retry):
    """``URLError.reason`` نصٌّ حرّ — لا يُقرأ رمزاً؛ الرمزُ من ``InitNotReady`` وحدَه."""
    import urllib.error

    assert retry.reason_of(retry.InitNotReady("qdrant_unavailable", "x")) == "qdrant_unavailable"
    assert retry.reason_of(urllib.error.URLError("timed out")) == "unclassified"
    assert retry.reason_of(RuntimeError("boom")) == "unclassified"


def test_main_keeps_retrying_and_readyz_names_the_reason():
    """يُقرأ **النداءُ المُنفَّذ** بـast لا نصُّ الدالّة: docstring الدالّة نفسُه يذكر
    ``keep_retrying=True``، فالفحصُ النصّيّ كان يمرّ على حذف الوسيط (كُذِّب فعلاً)."""
    import ast

    src = MAIN.read_text(encoding="utf-8")
    tree = ast.parse(src)
    background = next(
        n
        for n in tree.body
        if isinstance(n, ast.AsyncFunctionDef) and n.name == "_init_models_background"
    )
    calls = [
        node
        for node in ast.walk(background)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "run_init_with_retry"
    ]
    assert len(calls) == 1
    keep = {k.arg: k.value for k in calls[0].keywords}.get("keep_retrying")
    assert isinstance(keep, ast.Constant) and keep.value is True, (
        "الخدمةُ تستسلم نهائيّاً بعد الميزانية"
    )
    readyz = src[src.index('@app.get("/readyz")') :]
    assert '"reason": _init_state.get("reason")' in readyz
    assert '"next_retry_s": _init_state.get("next_retry_s")' in readyz


def _exec_main_functions(names: set[str], namespace: dict) -> dict:
    """الدوالُّ الحقيقيّة من main.py بلا LangChain (نمطُ test_readiness_software_repairs)."""
    import ast

    tree = ast.parse(MAIN.read_text(encoding="utf-8"))
    nodes = [
        n
        for n in tree.body
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name in names
    ]
    assert {n.name for n in nodes} == names
    exec(compile(ast.Module(body=nodes, type_ignores=[]), str(MAIN), "exec"), namespace)
    return namespace


class _Resp:
    def __init__(self, status: int, payload: dict):
        self.status_code = status
        self._payload = payload
        self.text = str(payload)

    def json(self):
        return self._payload


class _Client:
    def __init__(self, *, tags=None, tags_error=None, pull=None):
        self._tags, self._tags_error, self._pull = tags, tags_error, pull
        self.posts: list[str] = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_exc):
        return None

    async def get(self, url, **_kw):
        if self._tags_error:
            raise self._tags_error
        return _Resp(200, {"models": [{"name": m} for m in self._tags]})

    async def post(self, url, json=None, **_kw):  # noqa: A002 - شكلُ httpx
        self.posts.append(json["name"])
        return self._pull


def _wait_for_ollama(retry, client):
    import logging
    import types

    async def no_sleep(_s):
        return None

    loop_shim = types.SimpleNamespace(sleep=no_sleep, get_event_loop=asyncio.get_event_loop)
    namespace = {
        "asyncio": loop_shim,
        "httpx": types.SimpleNamespace(AsyncClient=lambda **_kw: client),
        "logger": logging.getLogger("test-local-ai-rag"),
        "OLLAMA_BASE_URL": "http://sahool-ollama:11434",
        "LLM_MODEL": "llama3.2:3b",
        "EMBED_MODEL": "nomic-embed-text",
        "init_retry": retry,
    }
    return _exec_main_functions({"_model_name", "wait_for_ollama"}, namespace)["wait_for_ollama"]


@pytest.mark.asyncio
async def test_wait_for_ollama_names_the_failed_pull_and_its_cause(retry):
    client = _Client(
        tags=[],
        pull=_Resp(500, {"error": "pull model manifest: lookup registry.ollama.ai: no such host"}),
    )
    with pytest.raises(retry.InitNotReady) as info:
        await _wait_for_ollama(retry, client)(timeout=0.05)
    assert info.value.reason == "model_pull_failed"
    assert "llama3.2:3b" in info.value.detail and "no such host" in info.value.detail


@pytest.mark.asyncio
async def test_wait_for_ollama_names_missing_models_while_a_pull_is_in_progress(retry):
    client = _Client(tags=["llama3.2:3b"], pull=_Resp(200, {"status": "success"}))
    with pytest.raises(retry.InitNotReady) as info:
        await _wait_for_ollama(retry, client)(timeout=0.05)
    assert info.value.reason == "model_missing"
    assert "nomic-embed-text:latest" in info.value.detail
    assert "llama3.2:3b" not in info.value.detail, "يُسمّي حاضراً غائباً"


@pytest.mark.asyncio
async def test_wait_for_ollama_names_an_unreachable_api(retry):
    client = _Client(tags_error=ConnectionError("[Errno 111] Connection refused"))
    with pytest.raises(retry.InitNotReady) as info:
        await _wait_for_ollama(retry, client)(timeout=0.05)
    assert info.value.reason == "ollama_unreachable"
    assert "Connection refused" in info.value.detail
    assert client.posts == []


@pytest.mark.parametrize(
    "exists, reason",
    [(False, "collection_missing"), (ConnectionError("qdrant: refused"), "qdrant_unavailable")],
)
def test_init_vectorstore_names_a_missing_or_unreachable_collection(
    retry, monkeypatch, exists, reason
):
    import types

    class _Qdrant:
        def __init__(self, **_kw):
            return None

        def collection_exists(self, _name):
            if isinstance(exists, Exception):
                raise exists
            return exists

    monkeypatch.setitem(sys.modules, "qdrant_client", types.SimpleNamespace(QdrantClient=_Qdrant))
    namespace = {
        "_vectorstore": None,
        "OllamaEmbeddings": lambda **_kw: object(),
        "QdrantVectorStore": None,
        "EMBED_MODEL": "nomic-embed-text",
        "OLLAMA_BASE_URL": "http://sahool-ollama:11434",
        "QDRANT_URL": "http://sahool-qdrant:6333",
        "QDRANT_API_KEY": None,
        "COLLECTION_NAME": "sahool_agri_kb",
        "RAG_REINDEX_PROFILE_MANIFEST": None,
        "init_retry": retry,
        "logger": None,
    }
    init_vectorstore = _exec_main_functions({"init_vectorstore"}, namespace)["init_vectorstore"]
    with pytest.raises(retry.InitNotReady) as info:
        init_vectorstore()
    assert info.value.reason == reason


# ── REPORT3-RAG-06-01: عقدُ الترميز على قارئ local-ai-rag المستقلّ ─────────────────────────
# المسترجِعُ القانونيّ يرفض مُرمِّزاً قديماً أمام مجموعة ``sahool_rag_reindex_*`` (production_qdrant)
# ويسبق الاستعلامَ بـ``search_query: ``؛ هذا القارئُ يُضمِّن النصَّ الخامَ بـOllamaEmbeddings فلا يستطيع
# الوفاءَ بذلك العقد — فيجب أن يرفض مغلقاً بسببٍ مُسمّى بدل أن يقارن متّجهاتٍ غيرَ متكافئة بصمت.
PRODUCTION_QDRANT = ROOT / "services" / "sahool-platform" / "core" / "rag" / "production_qdrant.py"


@pytest.mark.parametrize(
    "collection, manifest",
    [
        ("sahool_rag_reindex_v1", None),
        ("sahool_rag_reindex_nomic_768", ""),
        ("sahool_agri_kb", "/etc/sahool/rag_profile.json"),
    ],
)
def test_encoding_guard_refuses_a_contract_this_reader_cannot_honour(retry, collection, manifest):
    with pytest.raises(retry.InitNotReady) as info:
        retry.assert_legacy_encoder_collection(collection, manifest)
    assert info.value.reason == "encoding_profile_unsupported"
    assert collection in info.value.detail


@pytest.mark.parametrize("manifest", [None, "", "   "])
def test_encoding_guard_admits_a_legacy_collection_without_a_profile(retry, manifest):
    assert retry.assert_legacy_encoder_collection("sahool_agri_kb", manifest) is None


def test_encoding_guard_prefix_matches_the_canonical_retriever(retry):
    """البادئةُ نفسُها التي يرفض عندها المسترجِعُ القانونيّ المُرمِّزَ القديم — لا نسخةٌ تنجرف."""
    assert retry.REINDEX_COLLECTION_PREFIX == "sahool_rag_reindex_"
    assert f'"{retry.REINDEX_COLLECTION_PREFIX}"' in PRODUCTION_QDRANT.read_text(encoding="utf-8")


def test_init_vectorstore_calls_the_encoding_guard_before_building_embeddings():
    import ast

    src = MAIN.read_text(encoding="utf-8")
    fn = next(
        n
        for n in ast.parse(src).body
        if isinstance(n, ast.FunctionDef) and n.name == "init_vectorstore"
    )
    first_call: dict[str, int] = {}
    for node in ast.walk(fn):
        if isinstance(node, ast.Call):
            func = node.func
            name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
            first_call[name] = min(node.lineno, first_call.get(name, node.lineno))
    assert "assert_legacy_encoder_collection" in first_call, "القارئُ المستقلّ يخدم بلا عقد ترميز"
    assert first_call["assert_legacy_encoder_collection"] < first_call["OllamaEmbeddings"]
    readyz_doc = src.split("async def readyz(", 1)[1].split('"""', 2)[1]
    assert "encoding_profile_unsupported" in readyz_doc


def test_init_vectorstore_refuses_a_reindex_collection_before_any_io(retry, monkeypatch):
    """سلوكيّاً على الدالّة الحقيقيّة: لا مُضمِّنٌ يُبنى ولا Qdrant يُسأل حين يُرفَض العقد."""
    import types

    touched: list[str] = []

    def _qdrant(**_kw):
        touched.append("qdrant")
        raise AssertionError("Qdrant contacted before the encoding contract was checked")

    def _embeddings(**_kw):
        touched.append("embeddings")
        raise AssertionError("OllamaEmbeddings built before the encoding contract was checked")

    monkeypatch.setitem(sys.modules, "qdrant_client", types.SimpleNamespace(QdrantClient=_qdrant))
    namespace = {
        "_vectorstore": None,
        "OllamaEmbeddings": _embeddings,
        "QdrantVectorStore": None,
        "EMBED_MODEL": "nomic-embed-text",
        "OLLAMA_BASE_URL": "http://sahool-ollama:11434",
        "QDRANT_URL": "http://sahool-qdrant:6333",
        "QDRANT_API_KEY": None,
        "COLLECTION_NAME": "sahool_rag_reindex_v1",
        "RAG_REINDEX_PROFILE_MANIFEST": None,
        "init_retry": retry,
        "logger": None,
    }
    init_vectorstore = _exec_main_functions({"init_vectorstore"}, namespace)["init_vectorstore"]
    with pytest.raises(retry.InitNotReady) as info:
        init_vectorstore()
    assert info.value.reason == "encoding_profile_unsupported"
    assert touched == []


# ── REPORT3-RAG-06-01 (بقيّة الشريحة): العقدُ على النتيجة لا على الاسم وحده ─────────────────
# حارسُ الاسم أعلاه يرفض ``sahool_rag_reindex_*`` قبل أيّ I/O، لكنّ المسترجِعَ القانونيّ يرفض
# أيضاً **كلَّ نتيجةٍ** تحمل ``metadata.document_embedding_prefix`` مهما كان اسمُ المجموعة
# (production_qdrant.py: «prefixed collection cannot use the legacy query encoder»). فمجموعةٌ
# مُبادَأةٌ باسمٍ آخر (اسمٌ مستعار، أو نسخةٌ أُعيدت تسميتُها) كانت تمرّ هنا فيُجيب النموذجُ من
# متّجهاتٍ غيرِ متكافئة بصمت.
_PREFIXED = {"tenant_id": "t1", "document_embedding_prefix": "search_document: "}
_LEGACY = {"tenant_id": "t1", "source_file": "wheat.pdf"}


def test_hit_guard_mirrors_the_canonical_per_hit_rule(retry):
    canonical = PRODUCTION_QDRANT.read_text(encoding="utf-8")
    assert 'get("metadata", {}).get("document_embedding_prefix")' in canonical
    with pytest.raises(retry.InitNotReady) as info:
        retry.assert_legacy_encoder_hits([_LEGACY, _PREFIXED], "sahool_agri_kb")
    assert info.value.reason == "encoding_profile_unsupported"
    assert "search_document: " in info.value.detail
    assert "sahool_agri_kb" in info.value.detail


@pytest.mark.parametrize(
    "metas", [[], [_LEGACY], [None, {}, {"document_embedding_prefix": ""}, _LEGACY]]
)
def test_hit_guard_admits_legacy_hits(retry, metas):
    assert retry.assert_legacy_encoder_hits(metas, "sahool_agri_kb") is None


class _HTTPError(Exception):
    def __init__(self, status_code, detail=None):
        super().__init__(status_code, detail)
        self.status_code = status_code
        self.detail = detail


def _run_query_rag(retry, monkeypatch, metas, llm_calls):
    """``query_rag`` الحقيقيّة من main.py بمُضاعَفاتٍ محقونة — بلا LangChain ولا Qdrant ولا Ollama."""
    import datetime as dt
    import logging
    import types

    class _Doc:
        def __init__(self, meta):
            self.page_content = "سياق"
            self.metadata = meta

    class _Retriever:
        def invoke(self, _q):
            return [_Doc(m) for m in metas]

    class _VS:
        def as_retriever(self, **_kw):
            return _Retriever()

    class _LLM:
        # ADV-06: generation is the model's async call under the service deadline.
        async def ainvoke(self, prompt):
            llm_calls.append(prompt)
            return types.SimpleNamespace(content="جواب")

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
        "init_retry": retry,
        "HTTPException": _HTTPError,
        "_shadow_canonical_retrieval": _shadow,
        "_GLOBAL_REFERENCE_TENANT": "__global__",
        "_NO_KNOWLEDGE_AR": "لا",
        "_GROUNDED_PROMPT": "{context}\n{question}",
        "LLM_MODEL": "m",
        "GENERATION_TIMEOUT_S": 5.0,
        "COLLECTION_NAME": "sahool_agri_kb",
        "datetime": dt.datetime,
        "UTC": dt.UTC,
        "logger": logging.getLogger("test-local-ai-rag"),
        "Document": object,
    }
    query_rag = _exec_main_functions(
        {"query_rag", "_is_refusal_answer", "_source_citation", "_generate_with_deadline"},
        namespace,
    )["query_rag"]
    return asyncio.run(query_rag("كيف أسمّد القمح؟", "t1"))


def test_query_rag_refuses_prefixed_hits_before_the_llm_answers(retry, monkeypatch):
    """نتيجةٌ مُبادَأة تحت اسمٍ قديم ⇒ 503 صريح، والنموذجُ لا يُستدعى ليُجيب منها."""
    llm_calls: list[str] = []
    with pytest.raises(_HTTPError) as info:
        _run_query_rag(retry, monkeypatch, [_LEGACY, _PREFIXED], llm_calls)
    assert info.value.status_code == 503
    assert llm_calls == []


def test_query_rag_still_answers_from_legacy_hits(retry, monkeypatch):
    llm_calls: list[str] = []
    out = _run_query_rag(retry, monkeypatch, [_LEGACY], llm_calls)
    assert out["answer"] == "جواب"
    assert len(llm_calls) == 1
    assert out["sources"][0]["source"] == "wheat.pdf"


def test_shadow_retrieval_sends_the_same_scope_and_size_as_the_direct_set(monkeypatch):
    """AI-OV-02 (audit 2026-12-05): the canonical shadow call dropped field_id/crop and was
    capped at 10 while the direct set kept up to k=20 scoped hits, so the parity log compared
    different scopes and sizes."""
    import logging
    import types

    sent: dict = {}

    class _Client:
        def __init__(self, **_kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_a):
            return False

        async def post(self, url, json, headers):
            sent.update(json)
            return types.SimpleNamespace(
                raise_for_status=lambda: None,
                json=lambda: {"annotations": [{"text": f"doc {i}"} for i in range(10)]},
            )

    class _Doc:
        def __init__(self, text):
            self.page_content = text

    namespace = {
        "RAG_RETRIEVAL_SHADOW": True,
        "RAG_RETRIEVAL_URL": "http://rag",
        "AGENT_TOKEN": "t",
        "httpx": types.SimpleNamespace(AsyncClient=_Client),
        "logger": logging.getLogger("test-shadow"),
        "hashlib": __import__("hashlib"),
        "Document": object,
        "_rag_retrieval_headers": lambda tenant_id, _path: {"X-Tenant-Id": tenant_id},
    }
    fns = _exec_main_functions({"_shadow_canonical_retrieval", "_retrieval_fingerprint"}, namespace)
    direct = [_Doc(f"doc {i}") for i in range(20)]
    asyncio.run(
        fns["_shadow_canonical_retrieval"]("q", "t1", 20, direct, field_id="F1", crop="wheat")
    )
    assert sent["field_id"] == "F1"
    assert sent["crop"] == "wheat"
    assert sent["final_k"] == 10
