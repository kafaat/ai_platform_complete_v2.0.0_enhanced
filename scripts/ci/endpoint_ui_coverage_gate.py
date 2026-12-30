#!/usr/bin/env python3
"""SAHOOL endpoint-ui-coverage-gate.

بوّابة ساكنة لعقد «backend ⇒ واجهة»:
  1. تفحص أنّ كلّ endpoint جوهريّ (مُصنَّف في config/endpoint_ui_coverage.json
     بجمهور غير internal/admin-internal) يملك دليلاً نصّيّاً في الواجهة
     (frontend/src أو mobile/lib) — لا endpoint منتِج يبقى بلا hook/شاشة.
  2. تولّد (بـ--report) مصفوفة تغطية كاملة backend⇄frontend مُصنَّفة بالجمهور
     إلى docs/api/BACKEND_FRONTEND_COVERAGE.md.

صدق: الدليل نصّ حقيقيّ في الكود (نفس فلسفة service_feature_ui_contract_gate) —
لا توليد وثائق يُعتمَد عليه وحده. المسارات الداخليّة/العامل/الإدارة الخالصة تُصنَّف
internal ولا تُطالَب بواجهة مستخدم.
"""

from __future__ import annotations

import argparse
import ast
import json
import re
import sys
from pathlib import Path

# GUARD-DIES-PRINTING-ITS-OWN-SUCCESS-UNDER-C-LOCALE-01: مخرَجُ هذا السكربت عربيّ،
# و`print` يُرمّز بلغة الآلة. فتحت `LC_ALL=C` كان يحسب **صحيحاً** ثمّ يموت وهو يطبع
# نتيجته (UnicodeEncodeError) ⇒ خروجٌ بغير صفر يُقرَأ حجباً وهو قد مرّ.
# **عند التحميل لا داخل `main()`** — بعضُ المخرَج يُطبَع من جسد الوحدة قبل أيّ نداء.
for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        _stream.reconfigure(encoding="utf-8")

REPO = Path(__file__).resolve().parents[2]
CONFIG = REPO / "config" / "endpoint_ui_coverage.json"
REPORT = REPO / "docs" / "api" / "BACKEND_FRONTEND_COVERAGE.md"
WAIVERS = REPO / "config" / "endpoint_ui_coverage_waivers.json"

ROUTE_RE = re.compile(
    r'@(?:router|app)\.(get|post|put|delete|patch|websocket)\(\s*["\']([^"\']+)["\']'
)

# جذور الواجهة الفعليّة. ملاحظة: مسار Flutter هو mobile/sahool_app/lib (لا mobile/lib)
# — الخطأ السابق كان يُخفي كلّ أدلّة تطبيق الجوّال عن البوّابة بصمت.
FRONTEND_ROOTS = ("frontend/src", "mobile/sahool_app/lib")

# الجماهير المواجِهة للمستخدم — يجب أن يكون كلّ مسار منها في العقد (بدليل) أو مُعفى صراحةً.
USER_FACING_AUDIENCES = frozenset({"farmer", "agronomist", "manager", "admin", "owner"})

# ملفّات «سرد-فقط» تُقصى من corpus الدليل: تسرد مسارات دون استدعائها فعلاً، فاعتبارها
# دليل تغطية يُنتِج «تغطية وهميّة» (مسار مغطّى بلا شاشة). backendCoverageRegistry
# سجلّ توثيق config صريح (٨٥ مساراً، صفر استدعاء). أضِف أيّ سجلّ مماثل هنا.
PHANTOM_EVIDENCE_FILES = (
    "config/backendCoverageRegistry.ts",
    "sections/fieldWorkspaceCompletionContract.ts",
)


def runtime_source(path: Path) -> bool:
    return path.suffix.lower() in {".ts", ".tsx", ".js", ".jsx", ".dart"} and production_client(
        path.relative_to(REPO)
    )


def client_call(entry: dict) -> bool:
    """Require method and full URL template together in the client owning a new binding."""
    path = REPO / entry["client_file"]
    if not path.is_file() or not runtime_source(path):
        return False
    source = _LINE_COMMENT.sub("", _read(path))
    source = re.sub(r"/\*.*?\*/", "", source, flags=re.DOTALL)
    method, literal = entry["method"].lower(), entry["evidence"]
    # Dart's Dio accepts nested type parameters e.g. Map<String, dynamic>.
    # A mentioned path or a verb on another receiver is not a call.
    if path.suffix == ".dart":
        receiver, generic = "_dio", r"(?:<[\w,\s?]+(?:<[\w,\s?]+>)?>)?"
    else:
        receiver, generic = "kongApi", r"(?:<[^>]+>)?"
    if "endpoint" in entry:
        resolved = re.sub(r"\$(?:\{[^}]+\}|\w+)", "{}", literal)
        if resolved != re.sub(r"\{[^}]+\}", "{}", entry["endpoint"]):
            return False
    pattern = (
        rf"""\b{receiver}\.{re.escape(method)}{generic}\s*\(\s*(['"`]){re.escape(literal)}\1"""
    )
    return re.search(pattern, source) is not None


# نمط تعليق سطريّ TS/JS: مسار داخل تعليق ليس استدعاءً — يُزال قبل بناء corpus الدليل.
_LINE_COMMENT = re.compile(r"^\s*//.*$", re.MULTILINE)


# The field-state dependency verifies the service credential selected by its request mode.
_TOKEN_MARKERS = frozenset(
    {"_require_service_token", "x_agent_token", "_require_field_state_service"}
)


def _identifiers(nodes: list[ast.AST]) -> set[str]:
    """Names and attribute names *used* in these nodes (ast.Name / ast.Attribute).

    Parameter declarations (ast.arg), string literals and comments are not identifiers, so
    `x_agent_token: str = Header(None)` alone, `description="x_agent_token ..."` and
    `# _require_service_token` give no evidence, and `_require_service_token_ready` is a
    different name from `_require_service_token`.
    """
    found: set[str] = set()
    for root in nodes:
        for sub in ast.walk(root):
            if isinstance(sub, ast.Name):
                found.add(sub.id)
            elif isinstance(sub, ast.Attribute):
                found.add(sub.attr)
    return found


def _function_evidence(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> set[str]:
    """Identifiers used by the function's parameter defaults and body, docstring excluded."""
    body = list(fn.body)
    if (
        body
        and isinstance(body[0], ast.Expr)
        and isinstance(body[0].value, ast.Constant)
        and isinstance(body[0].value.value, str)
    ):
        body = body[1:]
    defaults = [d for d in [*fn.args.defaults, *fn.args.kw_defaults] if d is not None]
    return _identifiers([*defaults, *body])


def service_token_routes() -> set[str]:
    """المسارات المحميّة بـService Token (مستهلكها آلة/خدمة داخليّة لا مستخدم).

    تُشتقّ من الكود بشجرة الصياغة، بأسماء مستعملة لا بنصّ: لكلّ دالّة مزخرَفة بـ
    @router.<method>("path", ...) يُعدّ المسار آليّاً إن **استُعمل** الاسم
    `_TOKEN_MARKERS` (ast.Name / ast.Attribute، مطابقةً تامّة) في
    قيم معاملاتها الافتراضيّة أو جسمها (بلا docstring) — فيسري على كلّ مساراتها — أو في
    وسائط مُزخرِف ذلك المسار نفسه (`dependencies=`) — فيسري على مساره وحده.

    لا يُحتسب: ذكرٌ في docstring أو تعليق أو نصّ حرفيّ (`description=`)، ولا إعلانُ معامل
    `x_agent_token` لا يُستعمل، ولا اسمٌ آخر يحتوي الرمز (`_require_service_token_ready`
    في /readyz يفحص ضبط رمز الخدمة نفسها لا رمز المستدعي). ويستبدل هذا نافذةً ثابتة من
    700 حرف بعد كلّ مُزخرِف كانت تنسب فحص المسار التالي إلى مسارٍ قصير قبله.
    """
    out: set[str] = set()
    services = REPO / "services"
    if not services.exists():
        return out
    files = list(services.rglob("routers/*.py")) + list(services.rglob("main.py"))
    for f in files:
        if "__pycache__" in str(f):
            continue
        txt = _read(f)
        try:
            tree = ast.parse(txt)
        except SyntaxError:
            print(f"warning: service_token_routes skipped unparsable {f}", file=sys.stderr)
            continue
        for node in ast.walk(tree):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            routed: list[tuple[str, ast.Call]] = []
            for dec in node.decorator_list:
                if (
                    isinstance(dec, ast.Call)
                    and isinstance(dec.func, ast.Attribute)
                    and isinstance(dec.func.value, ast.Name)
                    and dec.func.value.id == "router"
                    and dec.args
                    and isinstance(dec.args[0], ast.Constant)
                    and isinstance(dec.args[0].value, str)
                ):
                    routed.append((dec.args[0].value, dec))
            if not routed:
                continue
            shared = bool(_function_evidence(node) & _TOKEN_MARKERS)
            for path, dec in routed:
                own = _identifiers([*dec.args[1:], *(k.value for k in dec.keywords)])
                if shared or own & _TOKEN_MARKERS:
                    out.add(path)
    return out


def _read(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return ""


# Loaded by structural CI without importing services or their environment.
# The Platform test compares every mounted HTTP operation with this snapshot.
PLATFORM_OPERATIONS = REPO / "config/platform_http_operations.json"
PLATFORM_ROOT = "services/sahool-platform/api/"
PROBE_PATHS = frozenset(
    {"/health", "/healthz", "/readyz", "/livez", "/metrics", "/runtime-identity"}
)
WEATHER_OPERATIONS = frozenset(
    {"GET /api/v1/weather/health", "GET /api/v1/weather/readyz", "GET /api/v1/weather/metrics.prom"}
)


DECISION_WEB_OPERATIONS = frozenset(
    {
        "GET /api/v1/decision/dispatch/decisions",
        "GET /api/v1/decision/dispatch/queue",
        "GET /api/v1/decision/ledger",
        "GET /api/v1/decision/policies",
        "POST /api/v1/decision/dispatch/evaluate",
        "POST /api/v1/outcome/measure",
    }
)


def _check_decision_contract(operations: dict[str, str], review: dict) -> None:
    # CI invokes this file directly, and tests also load it as a module.
    if __name__ == "__main__" and not __package__:
        import s5_exec_01_writer_cutover_guard as cutover
    else:
        from scripts.ci import s5_exec_01_writer_cutover_guard as cutover

    retired = {key for key, row in review.items() if row.get("consumer") == "retired"}
    if retired != set(cutover.RETIRED_OPERATIONS):
        raise ValueError("retired operations must match the E03 compatibility routes")
    for key in retired:
        if operations.get(key) != cutover.RETIRED_ROUTER or review[key] != {
            "consumer": "retired",
            "owner": "decision-service",
            "tracking": "E03",
        }:
            raise ValueError(f"invalid retirement evidence: {key}")
    if errors := cutover.retirement_findings():
        raise ValueError(f"retired writer contract violated: {errors}")
    for key in DECISION_WEB_OPERATIONS:
        if review.get(key, {}).get("consumer") != "web":
            raise ValueError(f"missing decision UI evidence: {key}")


def platform_inventory() -> tuple[dict[str, str], dict[str, dict]]:
    document = json.loads(PLATFORM_OPERATIONS.read_text(encoding="utf-8"))
    if document["service"] != "sahool-platform" or document["protocol"] != "HTTP":
        raise ValueError("incorrect application or protocol")
    operations = {}
    for source, keys in document["mounts"].items():
        if not source.startswith(PLATFORM_ROOT) or not (REPO / source).is_file():
            raise ValueError(f"unknown Platform source: {source}")
        for key in keys:
            if key in operations:
                raise ValueError(f"duplicate HTTP operation: {key}")
            operations[key] = source
    review = document["review"]
    _check_decision_contract(operations, review)
    for key, item in review.items():
        if key not in operations:
            raise ValueError(f"stale operation decision: {key}")
        kind = item["consumer"]
        if kind == "web":
            chain = item.get("call_chain")
            if (
                isinstance(chain, list)
                and all(isinstance(part, str) and part.strip() for part in chain)
                and (len(chain) in (3, 5) or (len(chain) == 7 and chain[2] == chain[4]))
            ):
                continue  # each edge is checked by the TypeScript test, including local JSX
        if kind == "retired":
            continue  # verified by the writer guard, never counted as a client
        if kind == "pending" and item.get("owner") and item.get("tracking"):
            continue  # explicitly outstanding, never counted as UI coverage
        if kind == "operations" and key in WEATHER_OPERATIONS:
            continue
        raise ValueError(f"missing or invalid consumer evidence: {key}")
    cfg = load_config()
    core = {e["endpoint"] for e in cfg["core_endpoints"]}
    waivers = load_waivers()
    for key in operations:
        method, path = key.split(" ", 1)
        if method == "GET" and path in PROBE_PATHS:
            continue
        audience = classify(path, cfg["classifications"])
        if audience == "unclassified":
            raise ValueError(f"unclassified Platform operation: {key}")
        if (
            audience in USER_FACING_AUDIENCES
            and key not in review
            and path not in core
            and path not in waivers
        ):
            raise ValueError(f"missing consumer decision: {key}")
    return operations, review


def mounted_http(routes) -> dict[str, str]:
    """Read FastAPI's final paths, retaining the method and the owning module."""
    import inspect

    from fastapi.routing import APIRoute

    mounted = {}
    for route in routes:
        if not isinstance(route, APIRoute):
            continue  # e.g. websocket routes must never satisfy HTTP evidence
        source = Path(inspect.getfile(route.endpoint)).resolve().relative_to(REPO).as_posix()
        for method in route.methods:
            key = f"{method} {route.path}"
            if key in mounted:
                raise ValueError(f"duplicate registration in the same app: {key}")
            mounted[key] = source
    return mounted


def operation_drift(actual: dict[str, str], expected: dict[str, str]) -> list[str]:
    return [
        key
        for key in sorted(actual.keys() | expected.keys())
        if actual.get(key) != expected.get(key)
    ]


def production_client(path: Path) -> bool:
    return not (
        set(path.parts) & {"test", "tests", "__tests__", "e2e", "mocks", "__mocks__"}
        or re.search(r"\.(?:spec|test|stories|d)\.[jt]sx?$|_test\.dart$", path.name)
        or any(path.as_posix().endswith(p) for p in PHANTOM_EVIDENCE_FILES)
    )


def collect_backend_routes() -> dict[str, set[str]]:
    """Effective Platform paths and the separate service contracts, including WS."""
    operations, _ = platform_inventory()
    routes: dict[str, set[str]] = {}
    for key, source in operations.items():
        method, path = key.split(" ", 1)
        if method == "GET" and path in PROBE_PATHS:
            continue
        routes.setdefault(path, set()).add(f"{method.lower()}@{source}")
    for py in (REPO / "services").rglob("*.py"):
        if set(py.parts) & {"tests", "__pycache__", "node_modules"} or py.name.startswith("test_"):
            continue
        source = py.relative_to(REPO).as_posix()
        for m in ROUTE_RE.finditer(_read(py)):
            method, path = m.groups()
            if source.startswith(PLATFORM_ROOT) and method != "websocket":
                continue
            if method == "get" and path in PROBE_PATHS:
                continue
            routes.setdefault(path, set()).add(f"{method}@{source}")
    return routes


def collect_frontend_corpus() -> str:
    """نصّ الواجهة كاملاً (للبحث عن أدلّة المسارات).

    يُقصي ملفّات السرد-فقط (PHANTOM_EVIDENCE_FILES) ويُزيل التعليقات السطريّة —
    فالمسار المذكور في تعليق أو سجلّ توثيق ليس دليل استدعاء حقيقيّ. هذا يمنع
    «التغطية الوهميّة»: مسار يُعدّ مغطّى لمجرّد وروده نصّاً بلا شاشة تستدعيه.
    """
    chunks: list[str] = []
    for root in FRONTEND_ROOTS:
        base = REPO / root
        if not base.exists():
            continue
        for f in base.rglob("*"):
            if not runtime_source(f):
                continue
            text = _read(f)
            text = _LINE_COMMENT.sub("", text)  # مسار في تعليق ليس استدعاءً.
            chunks.append(text)
    return "\n".join(chunks)


def load_config() -> dict:
    return json.loads(CONFIG.read_text(encoding="utf-8"))


def classify(path: str, classifications: list[dict]) -> str:
    for rule in classifications:
        if path.startswith(rule["prefix"]):
            return rule["audience"]
    # المسارات غير المُبوَّبة عبر /api/v1 عقودُ خدمةٍ داخليّةٌ (workers/بروكسي بوّابة/
    # ML runtime) تحرسها بوّابة service_feature_ui_contract المنفصلة (26/26) —
    # فتصنيفها الافتراضيّ internal لا unclassified. أمّا /api/v1/* فيجب تصنيفه
    # صراحةً في config (الحارس يفرض صفر unclassified).
    if not path.startswith("/api/v1/"):
        return "internal"
    return "unclassified"


_AUTH_BACKEND_PREFIX_RE = re.compile(r"^/(?:api/v1|v1)/auth")


def has_frontend_evidence(path: str, corpus: str) -> bool:
    """هل لجذع المسار دليل نصّيّ في الواجهة؟ (مع تطبيع إعادة كتابة البوّابة للـauth).

    الواجهة تستدعي ``/auth/x`` بينما يعرّف backend اصطلاحَين: منصّة sahool-platform تحت
    ``/api/v1/auth/x`` وخدمة auth المستقلّة تحت ``/v1/auth/x`` (مُرقَّاة —
    API-VERSIONING-GUARD-IS-A-MIRROR-01)؛ nginx يُطبّع كليهما إلى ``/auth/x`` للعميل.
    فنقبل أيّاً من الأشكال الثلاثة كدليل، وإلّا تُنتِج البوّابة أيتاماً كاذبة.
    """
    stem = re.split(r"\{", path)[0].rstrip("/")
    if len(stem) <= len("/api/v1/"):
        # مسارات قصيرة جدّاً (مثل /auth/me) — تحقّق من الحرفيّ مباشرةً.
        return bool(stem) and stem in corpus
    if stem in corpus:
        return True
    # تطبيع auth: /api/v1/auth/* ⇄ /v1/auth/* ⇄ /auth/*
    alt = _AUTH_BACKEND_PREFIX_RE.sub("/auth", stem)
    return alt != stem and alt in corpus


def load_waivers() -> dict[str, dict]:
    """سجلّ الإعفاءات ⇒ {endpoint: waiver}. غيابه يعني لا إعفاءات (سلوك أكثر صرامةً)."""
    if not WAIVERS.exists():
        return {}
    data = json.loads(WAIVERS.read_text(encoding="utf-8"))
    return {w["endpoint"]: w for w in data.get("waivers", [])}


def run_gate() -> int:
    """الاتّجاه الأوّل (أصليّ): كلّ endpoint في العقد الملزِم يملك دليل واجهة."""
    cfg = load_config()
    corpus = collect_frontend_corpus()
    failures: list[str] = []
    for entry in cfg["core_endpoints"]:
        evidence = entry["evidence"]
        if evidence not in corpus or ("client_file" in entry and not client_call(entry)):
            failures.append(
                f"  ✗ {entry['endpoint']} (جمهور: {entry['audience']}) — لا دليل واجهة للنمط `{evidence}`"
            )
    if failures:
        print("endpoint-ui-coverage-gate: FAIL — endpoints جوهريّة بلا واجهة/hook:")
        print("\n".join(failures))
        return 1
    print(
        f"endpoint-ui-coverage-gate: PASS — {len(cfg['core_endpoints'])} endpoint جوهريّ كلّها بدليل واجهة."
    )
    return 0


def run_reverse_gate() -> int:
    """الاتّجاه العكسيّ (الجوهر): لا مسار مواجِه للمستخدم يفلت من العقد.

    كلّ مسار backend مُصنَّف جمهوراً مواجِهاً (farmer/agronomist/manager/admin/owner) يجب أن
    يكون إمّا (أ) في العقد الملزِم core_endpoints بدليل واجهة فعليّ، أو (ب) في سجلّ
    الإعفاءات waivers بسبب صريح. أيّ مسار جديد بلا أحدهما ⇒ فشل. هذا يمنع إضافة
    backend مواجِه بلا hook/شاشة/إعفاء — وعد العقد الحقيقيّ.
    """
    cfg = load_config()
    corpus = collect_frontend_corpus()
    routes = collect_backend_routes()
    operations, review = platform_inventory()
    core_entries = {e["endpoint"]: e for e in cfg["core_endpoints"]}
    core = set(core_entries)
    waived = load_waivers()

    def _covered(path: str) -> bool:
        """المسار مغطّى بالعقد إن كان core و: له دليل واجهة ذاتيّ، أو دليل واجهة downstream.

        منتِج (مثل حدّ crop→decision candidate) واجهتُه الحقيقيّة هي السطح الـdownstream الذي
        يستهلك مخرجَه (طابور مراجعة مركز القرار). عندئذٍ لا يظهر جذعُه في الواجهة، لكن سطحه
        الـdownstream (`downstream_surface`) يظهر — فيُعدّ مغطّى بلا إعفاء. البوّابة الأماميّة
        تتحقّق أصلاً من وجود `evidence` نصّيّاً؛ هنا نقبل الدليل الـdownstream الصريح كذلك.
        """
        if path not in core_entries:
            return False
        if "client_file" in core_entries[path]:
            return client_call(core_entries[path])
        if has_frontend_evidence(path, corpus):
            return True
        ds = core_entries[path].get("downstream_surface")
        return bool(ds) and ds in corpus

    escapes: list[str] = []
    stale_waivers: list[str] = []

    for path in sorted(routes):
        audience = classify(path, cfg["classifications"])
        if audience not in USER_FACING_AUDIENCES:
            continue  # داخليّ/عامل — تحرسه بوّابة عقود الخدمات المنفصلة.
        # A decision for a Platform GET never exempts a different service or POST.
        reviewed = {
            f"{method.lower()}@{operations[key]}"
            for method in ("GET", "POST", "PUT", "PATCH", "DELETE")
            if (key := f"{method} {path}") in review
        }
        if routes[path] <= reviewed:
            continue
        if _covered(path):
            continue  # مغطّى بالعقد (دليل ذاتيّ أو downstream فعليّ).
        if path in waived:
            continue  # مُعفى صراحةً بسبب مُوثَّق.
        methods = "+".join(sorted(routes[path]))
        escapes.append(f"  ✗ [{audience:10}] {methods:14} {path}")

    # نظافة السجلّ: إعفاء لمسار لم يعد موجوداً/صار مغطّى ⇒ يجب إزالته (لا إعفاء ميّت).
    live = set(routes)
    for ep in sorted(waived):
        if ep not in live:
            stale_waivers.append(f"  ⚠ إعفاء لمسار غير موجود: {ep}")
        elif _covered(ep):
            stale_waivers.append(f"  ⚠ إعفاء لمسار صار مغطّى (انقله من الإعفاءات): {ep}")

    if escapes:
        print(
            "endpoint-ui-coverage-reverse-gate: FAIL — مسارات مواجِهة للمستخدم "
            f"بلا عقد/دليل/إعفاء ({len(escapes)}):"
        )
        print("\n".join(escapes))
        print(
            "\nالحلّ: أضِف المسار إلى config/endpoint_ui_coverage.json (core) مع دليل واجهة، "
            "أو إلى config/endpoint_ui_coverage_waivers.json بسبب صريح."
        )
        if stale_waivers:
            print("\nإعفاءات بائتة (نظّفها):")
            print("\n".join(stale_waivers))
        return 1

    if stale_waivers:
        print("endpoint-ui-coverage-reverse-gate: FAIL — إعفاءات بائتة يجب تنظيفها:")
        print("\n".join(stale_waivers))
        return 1

    covered_core = sum(
        1
        for p in routes
        if classify(p, cfg["classifications"]) in USER_FACING_AUDIENCES and p in core
    )
    print(
        f"endpoint-ui-coverage-reverse-gate: PASS — {covered_core} legacy core paths, "
        f"{len(waived)} registered waivers, {len(review)} method-specific decisions, "
        f"{sum(x['consumer'] == 'retired' for x in review.values())} retired, "
        f"{sum(x['consumer'] == 'pending' for x in review.values())} pending, not covered."
    )
    return 0


def write_report() -> None:
    cfg = load_config()
    corpus = collect_frontend_corpus()
    routes = collect_backend_routes()
    classifications = cfg["classifications"]

    _, review = platform_inventory()
    decisions: dict[str, list[str]] = {}
    for key, item in review.items():
        method, path = key.split(" ", 1)
        decisions.setdefault(path, []).append(f"{method} {item['consumer']}")
    rows: list[tuple[str, str, str]] = []
    audience_counts: dict[str, list[int]] = {}
    bindings = {e["endpoint"]: e for e in cfg["core_endpoints"] if "client_file" in e}
    for path in sorted(routes):
        audience = classify(path, classifications)
        # دليل التغطية: المسار الحرفيّ أو جذعه قبل أوّل {param} موجود في نصّ الواجهة.
        stem = re.split(r"\{", path)[0].rstrip("/")
        covered = bool(stem) and len(stem) > len("/api/v1/") and stem in corpus
        if path in bindings:
            covered = client_call(bindings[path])
        if path in decisions:
            # A retired POST neither supplies coverage nor masks an evidenced GET.
            active = [d for d in decisions[path] if not d.endswith(" retired")]
            covered = bool(active) and all(d.endswith(" web") for d in active)
            label = ", ".join(decisions[path])
        else:
            label = "✅" if covered else "—"
        rows.append((path, audience, label))
        agg = audience_counts.setdefault(audience, [0, 0])
        agg[0] += 1
        agg[1] += 1 if covered else 0

    lines = [
        "# مصفوفة تغطية Backend ⇄ Frontend",
        "",
        "> تُولَّد بـ`python3 scripts/ci/endpoint_ui_coverage_gate.py --report` — لا تُحرَّر يدويّاً.",
        "> «مغطّى» = جذع المسار (قبل أوّل معامل) يظهر حرفيّاً في frontend/src أو mobile/lib.",
        "> التغطية النصّيّة استدلاليّة: وجود الجذع لا يعني شاشة كاملة، وغيابه لمسار داخليّ ليس نقصاً.",
        "",
        "> للتصنيفات حسب الطريقة يُحتسب web وحده، وتبقى pending وoperations وretired خارج تغطية الواجهة.",
        "## ملخّص حسب الجمهور",
        "",
        "| الجمهور | المسارات | مغطّى نصّيّاً |",
        "|---|---|---|",
    ]
    for aud in sorted(audience_counts):
        total, cov = audience_counts[aud]
        lines.append(f"| {aud} | {total} | {cov} |")
    lines += [
        "",
        f"العقد الملزِم (core): {len(cfg['core_endpoints'])} endpoint في `config/endpoint_ui_coverage.json` — تحرسها بوّابة CI.",
        "",
        "## استدعاءات تتحقق البوابة من طريقتها ومسارها داخل ملف العميل",
        "",
        "تُعرض صلاحيات الدور عندما يتحقق الاختبار من مطابقتها لمصفوفة الخادم. قد تتطلب العملية منحًا إضافية للمزرعة أو للاختصاص.",
        "",
        "| الطلب | الملف | الصلاحية | الأدوار |",
        "|---|---|---|---|",
    ]
    for path, entry in sorted(bindings.items()):
        roles = ", ".join(entry.get("ui_roles", [])) or "—"
        permission = entry.get("permission") or entry.get("authorization", "—")
        lines.append(
            f"| `{entry['method']} {path}` | `{entry['client_file']}` | {permission} | {roles} |"
        )
    lines += [
        "",
        "## الجدول الكامل",
        "",
        "| المسار | الجمهور | مغطّى |",
        "|---|---|---|",
    ]
    for path, audience, covered in rows:
        lines.append(f"| `{path}` | {audience} | {covered} |")
    REPORT.parent.mkdir(parents=True, exist_ok=True)
    REPORT.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"report: {REPORT.relative_to(REPO)} ({len(rows)} مساراً)")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--report", action="store_true", help="توليد مصفوفة التغطية")
    parser.add_argument(
        "--forward-only",
        action="store_true",
        help="فحص الاتّجاه الأصليّ فقط (core⇒دليل) دون البوّابة العكسيّة",
    )
    parser.add_argument(
        "--reverse-only",
        action="store_true",
        help="البوّابة العكسيّة فقط (لا مسار مواجِه يفلت من العقد)",
    )
    args = parser.parse_args()
    if args.report:
        write_report()
        return 0
    if args.reverse_only:
        return run_reverse_gate()
    if args.forward_only:
        return run_gate()
    # الافتراض: كلا الاتّجاهين — العقد كامل فقط إن مرّ الاثنان.
    return run_gate() or run_reverse_gate()


if __name__ == "__main__":
    sys.exit(main())
