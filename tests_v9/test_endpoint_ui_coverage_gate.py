"""حارس عقد «backend ⇒ واجهة»: كلّ endpoint جوهريّ يبقى بدليل واجهة/hook.

يستدعي منطق scripts/ci/endpoint_ui_coverage_gate.py نفسه (لا نسخ) — إن أُزيل
استدعاء واجهة لمسار جوهريّ (مثل farm-ledger/profitability أو crop-cards) يفشل
الحارس محليّاً وفي CI قبل أن تصبح القدرة الخلفيّة يتيمة عن المستخدم من جديد.
"""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
GATE = REPO / "scripts" / "ci" / "endpoint_ui_coverage_gate.py"
CONFIG = REPO / "config" / "endpoint_ui_coverage.json"


def _load_gate():
    spec = importlib.util.spec_from_file_location("endpoint_ui_coverage_gate_mod", GATE)
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod


@pytest.mark.unit
def test_no_waiver_has_real_ui_evidence() -> None:
    """حارس ضدّ الدَّين الوهميّ: أيّ إعفاء backlog-ui له دليل واجهة حقيقيّ (تطابق
    حدوديّ في طبقة-API/هوك/مكوّن) يجب ترقيته إلى core لا إبقاؤه ديناً كاذباً.

    يمنع تضخّم سجلّ الإعفاءات بمسارات مرتبطة فعلاً — كما اكتُشف في مراجعة الوكلاء
    (183 إعفاءً وهميّاً رُقّيت). admin-ops/operational مستثناة (لا تتطلّب شاشة).
    """
    import re as _re

    mod = _load_gate()
    waived = mod.load_waivers()
    # ملفّات طبقة-API/مكوّن فقط (لا اختبارات) — دليل تشغيليّ حقيقيّ.
    fe: list[tuple[str, str]] = []
    for root in mod.FRONTEND_ROOTS:
        base = REPO / root
        if not base.exists():
            continue
        for f in base.rglob("*"):
            rel = str(f.relative_to(REPO))
            if not mod.runtime_source(f):
                continue
            fe.append((rel, f.read_text(encoding="utf-8", errors="ignore")))

    def boundary_hit(path: str) -> str | None:
        stem = _re.split(r"\{", path)[0].rstrip("/")
        alt = stem.replace("/api/v1/auth", "/auth")
        cands = {c for c in (stem, alt) if len(c) > len("/api/v1/") or c.startswith("/auth")}
        # الجذعُ قبل أوّل `{` وحدَه يجعل كلَّ مسارٍ تحت `/api/v1/fields/{field_id}/…`
        # «مربوطاً» بأيّ ملفٍّ يذكر حقلاً (قيس: `indicator-observations/{view}` ⇒
        # `drawingFeatureApi.ts`). فالمقطعُ الحرفيُّ الأخير يجب أن يظهر في الملفّ نفسِه؛
        # ومسارٌ بلا مقطعٍ بعد المعامِل (آخرُ مقاطعه في الجذع) يبقى كما كان حرفيّاً.
        literal = [seg for seg in path.split("/") if seg and not seg.startswith("{")]
        last = literal[-1] if literal else ""
        for rel, txt in fe:
            if last and last not in stem and last not in txt:
                continue
            for c in cands:
                pat = _re.escape(c) + r"""(?:['"`?]|/\$\{|/[a-z]|$)"""
                if _re.search(pat, txt) and any(
                    k in rel
                    for k in (
                        "/services/",
                        "/hooks/",
                        "api.ts",
                        "/components/",
                        "/sections/",
                        "/screens/",
                    )
                ):
                    return rel
        return None

    false_debt = []
    for ep, w in waived.items():
        if w.get("reason_category") != "backlog-ui":
            continue  # admin-ops/operational: إعفاء دائم مشروع.
        ev = boundary_hit(ep)
        if ev:
            false_debt.append(f"{ep} → {ev}")
    assert not false_debt, "إعفاءات backlog-ui لها دليل واجهة حقيقيّ (رقّها إلى core): " + "; ".join(
        false_debt[:12]
    )


@pytest.mark.unit
def test_config_is_valid_and_nonempty() -> None:
    cfg = json.loads(CONFIG.read_text(encoding="utf-8"))
    assert cfg["core_endpoints"], "العقد فارغ — يجب أن يلزم مسارات جوهريّة"
    assert cfg["classifications"], "التصنيف فارغ"
    audiences = {"farmer", "agronomist", "manager", "admin", "owner", "internal"}
    for entry in cfg["core_endpoints"]:
        assert entry["audience"] in audiences, entry
        assert entry["evidence"].startswith("/"), entry
        # المسارات الداخليّة لا تُطالَب بواجهة مستخدم — لا يجوز إلزامها في العقد.
        assert entry["audience"] != "internal", f"internal endpoint في العقد الملزم: {entry}"
    for rule in cfg["classifications"]:
        assert rule["audience"] in audiences, rule


@pytest.mark.unit
def test_every_core_endpoint_has_frontend_evidence() -> None:
    mod = _load_gate()
    assert mod.run_gate() == 0, "endpoint جوهريّ فقد دليله في الواجهة — راجع مخرجات البوّابة"


@pytest.mark.unit
def test_backend_route_collector_finds_platform_routes() -> None:
    """اكتشاف المسارات يعمل فعلاً (لا بوّابة فارغة تنجح بالصمت)."""
    mod = _load_gate()
    routes = mod.collect_backend_routes()
    assert len(routes) > 300, f"جامع المسارات وجد {len(routes)} فقط — انكسر النمط؟"
    assert any(p.startswith("/api/v1/farm-ledger/") for p in routes)
    assert any(p.startswith("/api/v1/crop-cards") for p in routes)


@pytest.mark.unit
def test_service_token_routes_not_ui_debt() -> None:
    """مسار محميّ بـService Token (مستهلكه آلة) لا يُصنّف دَين واجهة (backlog-ui).

    جوهر «من المستهلك»: القدرات الآليّة (scheduler/worker/خدمة داخليّة) لا تحتاج شاشة
    مستخدم — تصنيفها دَيناً يضخّم قائمة العمل بمطالب واجهة بلا مستهلك بشريّ. مكانها
    operational. هذا يمنع الخلط مصدريّاً.
    """
    mod = _load_gate()
    waived = mod.load_waivers()
    svc = mod.service_token_routes()
    misfiled = [
        ep for ep, w in waived.items() if w.get("reason_category") == "backlog-ui" and ep in svc
    ]
    assert not misfiled, (
        "مسارات service-token (مستهلكها آلة) مُصنّفة دَين واجهة — انقلها إلى operational: "
        + "; ".join(misfiled[:12])
    )


@pytest.mark.unit
def test_every_waiver_declares_intended_consumer() -> None:
    """كلّ إعفاء يعلن مستهلكه المقصود (human/machine/mixed) — لا لبس في الغرض.

    operational/admin-ops ⇒ machine (لا شاشة). backlog-ui ⇒ human أو mixed (يحتاج
    شاشة أو مراجعة). يمنع عودة السؤال «هل هذا للواجهة؟» بلا جواب مُوثَّق.
    """
    mod = _load_gate()
    waived = mod.load_waivers()
    valid = {"human", "machine", "mixed"}
    for ep, w in waived.items():
        assert w.get("intended_consumer") in valid, f"إعفاء بلا مستهلك مُعلَن: {ep}"
        if w.get("reason_category") in {"operational", "admin-ops"}:
            assert w["intended_consumer"] == "machine", (
                f"مسار تشغيليّ يجب أن يكون مستهلكه machine: {ep}"
            )
        if w.get("reason_category") == "backlog-ui":
            # بعد الفرز الكامل: كلّ دَين واجهة مستهلكه human محسوم (لا mixed غير محسوم).
            # mixed مسموح مؤقّتاً لمسارات جديدة قبل فرزها، لكن لا يجب أن يتراكم.
            assert w["intended_consumer"] in {"human", "mixed"}, (
                f"دَين واجهة يجب أن يكون مستهلكه human/mixed: {ep}"
            )


@pytest.mark.unit
def test_phantom_registry_excluded_from_evidence() -> None:
    """سجلّ السرد (backendCoverageRegistry) والتعليقات لا تُحتسب دليل تغطية.

    يمنع «التغطية الوهميّة»: مسار يُعدّ مغطّى لمجرّد وروده في سجلّ توثيق أو تعليق
    بلا شاشة/هوك يستدعيه فعلاً. نتحقّق أنّ نصّ السجلّ الفريد غائب عن corpus الدليل.
    """
    mod = _load_gate()
    corpus = mod.collect_frontend_corpus()
    registry = REPO / "frontend" / "src" / "config" / "backendCoverageRegistry.ts"
    if registry.exists():
        # علامة فريدة للسجلّ (تعريف النوع) — وجودها في corpus يعني تسرّب السجلّ.
        assert "interface BackendCoverageLayer" not in corpus, (
            "سجلّ السرد الزائف تسرّب إلى corpus الدليل — التغطية قد تصبح وهميّة"
        )
        assert "BackendCoverageLayer[]" not in corpus, "تعريف مصفوفة السجلّ تسرّب"


@pytest.mark.unit
def test_comment_only_path_is_not_evidence() -> None:
    """مسار مذكور في تعليق // فقط لا يُعدّ دليلاً (يُزال قبل بناء corpus)."""
    mod = _load_gate()
    corpus = mod.collect_frontend_corpus()
    # نمط تعليق شائع في lib/agroCalculators: '// GET /api/v1/seed/...'
    # المسار قد يظهر في corpus عبر هوك حقيقيّ، لكن سطر التعليق نفسه يجب أن يختفي.
    assert "// GET /api/v1/seed/germination-rate" not in corpus, (
        "سطر تعليق تسرّب إلى corpus الدليل — التعليقات لا تُزال"
    )


@pytest.mark.unit
def test_reverse_gate_no_userfacing_route_escapes_contract() -> None:
    """البوّابة العكسيّة: لا مسار مواجِه للمستخدم بلا (core+دليل) أو إعفاء صريح.

    هذا هو وعد العقد الحقيقيّ — إضافة backend مواجِه جديد بلا hook/شاشة/إعفاء تُفشِل
    CI هنا قبل أن تصبح القدرة يتيمة عن المستخدم.
    """
    mod = _load_gate()
    assert mod.run_reverse_gate() == 0, (
        "مسار مواجِه للمستخدم فلت من العقد — أضِفه إلى core (بدليل) أو إلى "
        "config/endpoint_ui_coverage_waivers.json بسبب صريح."
    )


@pytest.mark.unit
def test_every_waiver_has_explicit_reason() -> None:
    """كلّ إعفاء يحمل سبباً غير فارغ وفئة معروفة — لا إعفاء صامت.

    وطبقة التصنيف الثانية: دَين الواجهة (backlog-ui) يجب أن يحمل priority/ui_effort/
    ui_surface_hint — فالتصنيف قائمة عمل مُرتّبة لا مجرّد وسم «دَين». المسارات
    التشغيليّة (admin-ops/operational) تحمل none (لا شاشة مطلوبة).
    """
    mod = _load_gate()
    waived = mod.load_waivers()
    valid_cats = {"admin-ops", "operational", "backlog-ui"}
    valid_prio = {"high", "medium", "low", "none"}
    valid_effort = {"button", "panel", "page", "none"}
    for ep, w in waived.items():
        assert w.get("reason", "").strip(), f"إعفاء بلا سبب: {ep}"
        assert w.get("reason_category") in valid_cats, f"فئة إعفاء غير معروفة: {ep}"
        # طبقة ثانية إلزاميّة
        assert w.get("priority") in valid_prio, f"أولويّة مفقودة/غير صالحة: {ep}"
        assert w.get("ui_effort") in valid_effort, f"تقدير جهد مفقود/غير صالح: {ep}"
        assert w.get("ui_surface_hint", "").strip(), f"سطح واجهة مقترح مفقود: {ep}"
        if w["reason_category"] == "backlog-ui":
            # طبقة ثانية: أولويّة/جهد فعليّان (لا none).
            assert w["priority"] != "none", f"دَين backlog-ui بلا أولويّة فعليّة: {ep}"
            assert w["ui_effort"] != "none", f"دَين backlog-ui بلا تقدير جهد: {ep}"
            # طبقة ثالثة: تصنيف أهمّية إلزاميّ (حرجيّة وظيفيّة + درجة + شريحة).
            assert w.get("criticality") in {"critical", "decision-support", "informational"}, (
                f"دَين backlog-ui بلا تصنيف حرجيّة: {ep}"
            )
            assert isinstance(w.get("importance"), int) and w["importance"] > 0, (
                f"دَين backlog-ui بلا درجة أهمّية: {ep}"
            )
            assert w.get("importance_tier") in {"P0-حرِج", "P1-عالٍ", "P2-متوسّط", "P3-منخفض"}, (
                f"دَين backlog-ui بشريحة أهمّية غير صالحة: {ep}"
            )
        else:
            assert w["priority"] == "none", f"مسار تشغيليّ بأولويّة واجهة: {ep}"


@pytest.mark.unit
def test_no_stale_waivers() -> None:
    """لا إعفاء لمسار غير موجود أو صار مغطّى — السجلّ يبقى نظيفاً حيّاً."""
    mod = _load_gate()
    cfg = json.loads(CONFIG.read_text(encoding="utf-8"))
    corpus = mod.collect_frontend_corpus()
    routes = mod.collect_backend_routes()
    core = {e["endpoint"] for e in cfg["core_endpoints"]}
    live = set(routes)
    stale = []
    for ep in mod.load_waivers():
        if ep not in live:
            stale.append(f"{ep} (غير موجود)")
        elif ep in core and mod.has_frontend_evidence(ep, corpus):
            stale.append(f"{ep} (صار مغطّى)")
    assert not stale, f"إعفاءات بائتة يجب إزالتها: {stale[:10]}"


@pytest.mark.unit
def test_mobile_frontend_root_is_scanned() -> None:
    """جذر Flutter الصحيح (mobile/sahool_app/lib) يُفحَص فعلاً — لا يُخفى بصمت."""
    mod = _load_gate()
    assert any("sahool_app/lib" in r for r in mod.FRONTEND_ROOTS), (
        "جذر الجوّال يجب أن يشير إلى mobile/sahool_app/lib"
    )
    corpus = mod.collect_frontend_corpus()
    # دليل حقيقيّ من تطبيق الجوّال (يُثبِت أنّ الجذر ليس فارغاً).
    assert "/api/v1/fields" in corpus


@pytest.mark.unit
def test_every_discovered_route_is_classified() -> None:
    """توصية تقرير التحقّق: كلّ مسار مُكتشَف (652+) يجب أن يقع في تصنيف صريح —
    core/admin/expert/farmer/manager/internal — لا unclassified يمرّ بصمت.
    غير /api/v1 يقع internal افتراضاً (تحرسه بوّابة عقود الخدمات الـ26)."""
    mod = _load_gate()
    cfg = json.loads(CONFIG.read_text(encoding="utf-8"))
    routes = mod.collect_backend_routes()
    unclassified = sorted(
        p for p in routes if mod.classify(p, cfg["classifications"]) == "unclassified"
    )
    assert unclassified == [], f"مسارات بلا تصنيف ({len(unclassified)}): {unclassified[:8]}"


@pytest.mark.unit
def test_service_token_scan_reads_each_route_function_on_the_real_tree() -> None:
    """The service-token check is read in each route's own decorators and code.

    A fixed 700-character window attributed the next route's token check to a short
    route before it, and missed checks in long functions and in decorators with extra
    arguments. A mention in a docstring or comment is not a check.
    """
    mod = _load_gate()
    svc = mod.service_token_routes()
    # Short routes with no token check of their own, followed by a token route.
    for ep in ("/api/v1/weather/self-test", "/health", "/healthz", "/metrics"):
        assert ep not in svc, ep
    # Last route in its file: helper code after it is not its check.
    assert "/runtime-identity" not in svc
    # Mentions the removed token only in its docstring; it is a browser route.
    assert "/v1/fields/{field_id}/timeseries" not in svc
    # /readyz calls _require_service_token_ready(), which checks that the service's own
    # token is configured, not a caller's token: a different name, not a check.
    assert "/readyz" not in svc
    # A check placed deep inside a long signature.
    assert "/internal/fields/{field_id}/state" in svc
    # Decorators with extra arguments (status_code=, response_model=).
    assert "/v1/validate" in svc
    assert "/v1/fields/{field_id}/soil/sampling-plans" in svc
    # The four weather service-token routes stay classified.
    for ep in (
        "/api/v1/weather/env-doctor",
        "/api/v1/weather/runtime-contract",
        "/api/v1/weather/tile-cache/prune",
        "/api/v1/weather/wind-source-selftest",
    ):
        assert ep in svc, ep


@pytest.mark.unit
def test_service_token_scan_on_a_synthetic_router(tmp_path, monkeypatch) -> None:
    mod = _load_gate()
    routers = tmp_path / "services" / "svc" / "routers"
    routers.mkdir(parents=True)
    long_params = "".join(f"    p{i}: int = 0,\n" for i in range(80))
    (routers / "r.py").write_text(
        '@router.get("/short")\n'
        "async def short():\n"
        "    return {}\n\n"
        '@router.post("/guarded")\n'
        "async def guarded(_=Depends(_require_service_token)):\n"
        "    return {}\n\n"
        '@router.post("/long")\n'
        "async def long_route(\n" + long_params + "    _=Depends(_require_service_token),\n"
        "):\n"
        "    return {}\n\n"
        '@router.get("/docstring-only")\n'
        "async def docstring_only():\n"
        '    """x_agent_token was removed: this is a browser route."""\n'
        "    return {}\n\n"
        '@router.get("/comment-only")\n'
        "async def comment_only():\n"
        "    # no _require_service_token here any more\n"
        "    return {}\n\n"
        '@router.get("/stacked-a")\n'
        '@router.get("/stacked-b")\n'
        "async def stacked(_=Depends(_require_service_token)):\n"
        "    return {}\n\n"
        '@router.post("/kwargs", status_code=201)\n'
        "async def with_kwargs(x_agent_token: str = Header(None)):\n"
        "    auth(x_agent_token)\n"
        "    return {}\n\n"
        '@router.post("/in-dependencies", dependencies=[Depends(_require_service_token)])\n'
        "async def in_dependencies():\n"
        "    return {}\n\n"
        '@router.get("/public")\n'
        '@router.get("/private", dependencies=[Depends(_require_service_token)])\n'
        "async def unequal_decorators():\n"
        "    return {}\n\n"
        "@router.get(\n"
        '    "/decorator-comment",\n'
        "    # _require_service_token was removed\n"
        ")\n"
        "async def decorator_comment():\n"
        "    return {}\n\n"
        '@router.get("/description-only", description="x_agent_token was removed")\n'
        "async def description_only():\n"
        "    return {}\n\n"
        '@router.post("/declared-only")\n'
        "async def declared_only(x_agent_token: str = Header(None)):\n"
        "    return {}\n\n"
        '@router.get("/readyz-like")\n'
        "async def readyz_like():\n"
        "    _require_service_token_ready()\n"
        "    return {}\n\n"
        "def _helper_after_the_last_route():\n"
        "    return _require_service_token\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(mod, "REPO", tmp_path)
    assert mod.service_token_routes() == {
        "/guarded",
        "/long",
        "/stacked-a",
        "/stacked-b",
        "/kwargs",
        "/in-dependencies",
        "/private",
    }


@pytest.mark.unit
def test_description_test_and_wrong_method_cannot_substitute_for_live_client(tmp_path, monkeypatch):
    gate = _load_gate()
    monkeypatch.setattr(gate, "REPO", tmp_path)
    root = tmp_path / "frontend/src"
    root.mkdir(parents=True)
    for file in (
        "hooks/read.test.tsx",
        "lib/api.spec.ts",
        "views/__tests__/x.ts",
        "sections/fieldWorkspaceCompletionContract.ts",
        "config/backendCoverageRegistry.ts",
    ):
        p = root / file
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("kongApi.get('/private/only-in-test')", encoding="utf-8")
    assert "only-in-test" not in gate.collect_frontend_corpus()
    p = root / "source.ts"
    entry = {"method": "GET", "client_file": "frontend/src/source.ts", "evidence": "/a/${id}/b"}
    for bad in (
        "kongApi.post(`/a/${id}/b`)",
        "kongApi.get('/a/')",
        "// kongApi.get(`/a/${id}/b`)",
        "/* kongApi.get(`/a/${id}/b`) */",
        "const path = `/a/${id}/b`",
    ):
        p.write_text(bad, encoding="utf-8")
        assert not gate.client_call(entry)
    p.write_text("await kongApi.get<Result>(\n `/a/${id}/b`, {signal})", encoding="utf-8")
    assert gate.client_call(entry)


@pytest.mark.unit
def test_governed_bindings_match_route_permission_and_effective_roles(monkeypatch):
    import ast

    monkeypatch.syspath_prepend(str(REPO / "services" / "sahool-platform"))
    from core.authorization import Permission, UserRole, has_permission
    from core.canonical_schemas import UserSchema

    gate = _load_gate()
    cfg = gate.load_config()
    entries = {entry["endpoint"]: entry for entry in cfg["core_endpoints"]}
    routes = gate.collect_backend_routes()
    guarded = {path for path, entry in entries.items() if entry.get("permission")}
    assert len(guarded) >= 12
    for path in sorted(guarded):
        entry = entries[path]
        assert gate.client_call(entry)
        assert gate.classify(path, cfg["classifications"]) == entry["audience"]
        assert entry["audience"] in gate.USER_FACING_AUDIENCES
        method = entry["method"].lower()
        [file] = [pair.split("@")[1] for pair in routes[path] if pair.startswith(method + "@")]
        [handler] = [
            node
            for node in ast.parse((REPO / file).read_text(encoding="utf-8")).body
            if isinstance(node, ast.AsyncFunctionDef)
            and any(
                isinstance(dec, ast.Call)
                and getattr(dec.func, "attr", None) == method
                and dec.args
                and getattr(dec.args[0], "value", None) == path
                for dec in node.decorator_list
            )
        ]
        permission = entry["permission"]
        assert f"Depends(require_permission(Permission.{permission}))" in [
            ast.unparse(arg) for arg in handler.args.defaults
        ]
        assert set(entry["ui_roles"]) == {
            role.value
            for role in UserRole
            if has_permission(
                UserSchema(user_id="u", tenant_id="t", role=role, name_ar="user"),
                Permission[permission],
            )
        }


@pytest.mark.unit
def test_native_device_actions_have_independent_verbs_and_live_entry():
    gate = _load_gate()
    root = "/api/v1/realtime/xiaozhi/leases"
    entries = {i["endpoint"]: i for i in gate.load_config()["core_endpoints"]}
    methods = gate.collect_backend_routes()
    for endpoint, verb in ((root, "POST"), (root + "/{session_id}", "DELETE")):
        entry = entries[endpoint]
        assert entry["method"] == verb
        assert entry["client_file"].endswith("/device_lease_api.dart")
        assert gate.client_call(entry)
        assert not gate.client_call(dict(entry, method="GET"))
        assert not gate.client_call(dict(entry, endpoint=root + "/different"))
        assert (
            f"{verb.lower()}@services/realtime-session/realtime_session/xiaozhi_gateway.py"
            in methods[endpoint]
        )
    mobile = REPO / "mobile/sahool_app/lib"
    screen = (mobile / "features/realtime/device_lease_screen.dart").read_text(encoding="utf-8")
    assert "import 'device_lease_api.dart'" in screen
    assert "_api!.create(" in screen and "_api!.close(" in screen
    assert "DeviceLeaseScreen(fieldId: _fieldId)" in (
        mobile / "screens/field_workspace_screen.dart"
    ).read_text(encoding="utf-8")


@pytest.mark.unit
def test_completed_interface_backlog_cannot_silently_be_waived_again():
    gate = _load_gate()
    entries = gate.load_config()["core_endpoints"]
    backlog = [
        item for item in gate.load_waivers().values() if item["reason_category"] == "backlog-ui"
    ]
    assert not backlog
    # Require each action even if a neighboring route shares an identical stem.
    by_client = {}
    for entry in entries:
        if "client_file" in entry:
            by_client.setdefault(Path(entry["client_file"]).name, set()).add(entry["endpoint"])
    assert {
        k: len(by_client[k])
        for k in (
            "decisionOperations.ts",
            "planActions.ts",
            "modelRelease.ts",
            "waterQuality.ts",
            "device_lease_api.dart",
        )
    } == {
        "decisionOperations.ts": 3,
        "planActions.ts": 1,
        "modelRelease.ts": 4,
        "waterQuality.ts": 1,
        "device_lease_api.dart": 2,
    }

    assert (
        "/api/v1/dispatch-authorizations/{dispatch_authorization_id}/execute"
        in by_client["planActions.ts"]
    )
    assert not any(e["endpoint"] == "/api/v1/decision/dispatch/consume" for e in entries)
