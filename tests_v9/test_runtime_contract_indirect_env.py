"""تكذيب عمى المولّد عن المتغيّرات المقروءة عبر ثابت — RUNTIME-CONTRACT-INDIRECT-ENV-01.

`ENV_CALL_RE` كان يلتقط اسم المتغيّر **فقط كنصّ حرفيّ داخل النداء**، فـ
`os.getenv(_CLOUD_POLICY_ENV, "strict")` في `services/raster-service/cdse_client.py`
كان غير مرئيّ تماماً. النتيجة أنّ `CDSE_CLOUD_POLICY` — وهو ما يحكم رفض/قبول بيانات
المشهد الوصفيّة التالفة — لم يظهر في أيّ عقد تشغيل ولا في أيّ ملفّ تهيئة، **بينما
`--check` يمرّ**. أي بوّابة اكتمال تُبلِغ باكتمال لا تملكه: الصمت كان يُقرأ «لا يوجد
متغيّر» لا «لم أنظر».

وليست حالةً واحدة: إصلاح النمط أظهر ثلاثة عشر متغيّراً مخفيّاً عبر خمس خدمات، منها
مفتاحا تعمية MFA في `auth`.

التكذيب يمرّ عبر `extract_env_names` — وهي **نفس الدالّة التي يقرأ بها المسح**، لا
`resolve_indirect_env` وحدها. الفرق ليس شكليّاً: أوّل محاولة تكذيب هنا فشلت. حذفتُ
نداء الحلّ من مسار المسح فبقيت الاختبارات خضراء، لأنّ اختبار الأثر المُولَّد يقرأ
ملفّاً مُولَّداً سلفاً واختبار الدالّة يستدعيها مباشرة — فلا أحد منهما يمرّ بالمسح.
أي أنّ الاختبار كان سيسمح بعودة العطل بشكله الأصليّ بالضبط: قدرة موجودة لا تجري.
لذا صار للمسح مَفصِل واحد يُمسَك منه.
"""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[1]
_SPEC = importlib.util.spec_from_file_location(
    "runtime_contract_generator", ROOT / "scripts/ci/runtime_contract_generator.py"
)
generator = importlib.util.module_from_spec(_SPEC)
assert _SPEC.loader is not None
_SPEC.loader.exec_module(generator)

CONTRACTS = ROOT / "runtime-contracts/generated/runtime_contracts.json"

# الحادثة الأصليّة: المصدر الحقيقيّ، لا نصّ مُصطنَع.
_CDSE_CLIENT = ROOT / "services/raster-service/cdse_client.py"

# متغيّرات مخفيّة أظهرها الإصلاح — (الخدمة، المتغيّر، أهو سرّ؟).
#
# `DECISION_WORKER_ASSERTION_KEY` كان مُثبَّتاً هنا `configuration`، وهذا الاختبار كان
# **يُثبِّت العطل**: مفتاح توقيع مُصنَّف تهيئةً لأنّ `SECRET_MARKERS` لا تحوي `KEY` مجرّدة.
# صحّحته `RUNTIME-CONTRACT-KEY-SUFFIX-NOT-SECRET-01` فسقط هذا الاختبار — وسقوطه صحيح.
# الدرس: اختبارٌ يلتقط الحالة الراهنة يُثبّت خطأها معها ما لم يُسأل عمّا **يجب** أن تكون.
_RECOVERED = [
    ("raster-service", "CDSE_CLOUD_POLICY", False),
    ("auth", "MFA_SECRET_ENCRYPTION_KEY", True),
    ("auth", "MFA_SECRET_DECRYPTION_KEYS", True),
    ("decision-service", "DECISION_WORKER_ASSERTION_KEY", True),
    ("edge-inference", "PEST_MODEL_PATH", False),
]


def _service(name: str) -> dict:
    contracts = json.loads(CONTRACTS.read_text(encoding="utf-8"))
    for entry in contracts["services"]:
        if entry["service"] == name:
            return entry
    raise AssertionError(f"الخدمة {name} غائبة عن عقود التشغيل")


def test_scan_seam_resolves_the_indirect_read_through_a_module_constant():
    """المصدر الذي كشف العطل: `_CLOUD_POLICY_ENV = "CDSE_CLOUD_POLICY"` ثمّ نداء به.

    عبر `extract_env_names` قصداً — فصلُ الحلّ عن المسح يُفشِل هذا الاختبار، وهو ما
    لم يكن يفعله استدعاء `resolve_indirect_env` مباشرةً.
    """
    names = generator.extract_env_names(_CDSE_CLIENT.read_text(encoding="utf-8"), _CDSE_CLIENT.name)
    assert "CDSE_CLOUD_POLICY" in names


def test_literal_reads_still_resolve_alongside_the_indirect_ones():
    """الإضافة لا تُزيح النمط الحرفيّ — نفس الملفّ يقرأ `CDSE_ENABLED` حرفيّاً."""
    names = generator.extract_env_names(_CDSE_CLIENT.read_text(encoding="utf-8"), _CDSE_CLIENT.name)
    assert "CDSE_ENABLED" in names


def test_unresolvable_identifier_is_dropped_not_guessed():
    """اسم لا يُحلّ يُسقَط — اختراع اسم أسوأ من الإغفال الذي يُصلحه هذا التغيير."""
    assert generator.extract_env_names('os.getenv(name_from_caller, "x")') == set()


def test_constant_never_passed_to_a_read_is_not_admitted():
    """الحلّ مربوط بالاستعمال لا بوجود الثابت — وإلّا صار كلّ نصّ كبير متغيّر بيئة."""
    assert generator.extract_env_names('_UNUSED = "NOT_AN_ENV_VAR"\nvalue = 1\n') == set()


@pytest.mark.parametrize(("service", "var", "is_secret"), _RECOVERED)
def test_recovered_variables_are_present_in_the_generated_contract(
    service: str, var: str, is_secret: bool
):
    """الأثر المُولَّد نفسه — لا الدالّة وحدها: قدرة لا تجري تساوي غيابها."""
    entry = _service(service)
    bucket = "secrets" if is_secret else "configuration"
    assert var in entry[bucket], (
        f"{var} غائب عن {bucket} في عقد {service}؛ عودة الغياب تعني عودة العمى نفسه."
    )


def test_service_scan_does_not_turn_response_keys_into_probe_routes(tmp_path, monkeypatch):
    service = tmp_path / "services" / "fixture"
    service.mkdir(parents=True)
    (service / "main.py").write_text(
        '@app.get("/readyz")\n'
        "def ready():\n"
        '    return state.get("ready")\n'
        'health = state.get("health")\n'
        'metrics = state.get("metrics")\n'
        'upstream = client.get("http://upstream/readyz")\n',
        encoding="utf-8",
    )
    monkeypatch.setattr(generator, "ROOT", tmp_path)
    contract = generator.scan_service({"service": "fixture", "main": "services/fixture/main.py"})
    assert contract["endpoints"] == {"health": [], "readiness": ["/readyz"], "metrics": []}


@pytest.mark.parametrize(
    "test_path",
    [
        "tests/test_probe.py",
        "tests/helpers.py",
        "tests_v9/helpers.py",
        "test_probe.py",
        "probe_test.py",
        "conftest.py",
    ],
)
def test_service_scan_excludes_test_clients_and_fixture_routes(tmp_path, monkeypatch, test_path):
    service = tmp_path / "services" / "fixture"
    (service / "routers").mkdir(parents=True)
    (service / "main.py").write_text(
        '@app.get("/healthz")\ndef health():\n    return {"status": "ok"}\n',
        encoding="utf-8",
    )
    (service / "routers" / "readiness.py").write_text(
        '@router.get("/ready")\ndef ready():\n    return {"status": "ok"}\n',
        encoding="utf-8",
    )
    fixture = service / test_path
    fixture.parent.mkdir(parents=True, exist_ok=True)
    fixture.write_text(
        'assert client.get("/readyz").status_code == 503\n'
        '@fixture_app.get("/metrics")\ndef fixture_metrics():\n    return {}\n'
        'test_token = os.getenv("FIXTURE_ONLY_API_KEY")\n',
        encoding="utf-8",
    )
    monkeypatch.setattr(generator, "ROOT", tmp_path)

    contract = generator.scan_service({"service": "fixture", "main": "services/fixture/main.py"})

    assert contract["endpoints"] == {
        "health": ["/healthz"],
        "readiness": ["/ready"],
        "metrics": [],
    }
    assert contract["evidence_paths"]["routes"] == [
        "services/fixture/main.py",
        "services/fixture/routers/readiness.py",
    ]
    assert "FIXTURE_ONLY_API_KEY" not in contract["secrets"]


_STDLIB_HTTP_HANDLER = """from http.server import BaseHTTPRequestHandler

class HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path not in {"/healthz", "/readyz"}:
            self.send_response(404)
            self.end_headers()
            return
        self.send_response(200)
        self.end_headers()
"""


def _scan_fixture_source(tmp_path, monkeypatch, source, filename="main.py"):
    path = tmp_path / "services" / "fixture" / filename
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(source, encoding="utf-8")
    monkeypatch.setattr(generator, "ROOT", tmp_path)
    return generator.scan_service({"service": "fixture", "main": "services/fixture/main.py"})


def test_service_scan_preserves_real_stdlib_http_handler_routes():
    contract = generator.scan_service(
        {"service": "model-registry-adapter", "main": "services/model-registry-adapter/service.py"}
    )
    assert contract["endpoints"] == {
        "health": ["/healthz"],
        "readiness": ["/readyz"],
        "metrics": [],
    }
    assert "services/model-registry-adapter/service.py" in contract["evidence_paths"]["routes"]


@pytest.mark.parametrize("alias", ["BaseHTTPRequestHandler", "ImportedHandler"])
def test_service_scan_reads_imported_stdlib_handler_allowlists(tmp_path, monkeypatch, alias):
    source = _STDLIB_HTTP_HANDLER.replace(
        "import BaseHTTPRequestHandler", f"import BaseHTTPRequestHandler as {alias}"
    ).replace("HealthHandler(BaseHTTPRequestHandler)", f"HealthHandler({alias})")
    contract = _scan_fixture_source(tmp_path, monkeypatch, source)
    assert contract["endpoints"] == {
        "health": ["/healthz"],
        "readiness": ["/readyz"],
        "metrics": [],
    }


@pytest.mark.parametrize(
    "source",
    [
        'ROUTES = {"/healthz", "/readyz"}\n',
        repr(_STDLIB_HTTP_HANDLER),
        _STDLIB_HTTP_HANDLER.replace("from http.server", "from unrelated_module"),
        _STDLIB_HTTP_HANDLER.replace(
            "HealthHandler(BaseHTTPRequestHandler)", "HealthHandler(object)"
        ),
        _STDLIB_HTTP_HANDLER.replace("def do_GET", "def do_POST"),
        _STDLIB_HTTP_HANDLER.replace("self.path", "self.upstream_path"),
        _STDLIB_HTTP_HANDLER.replace(" not in ", " in "),
        _STDLIB_HTTP_HANDLER.replace('{"/healthz", "/readyz"}', "configured_paths"),
        _STDLIB_HTTP_HANDLER.replace("self.send_response(404)", "self.send_response(200)"),
        _STDLIB_HTTP_HANDLER.replace("            return\n", ""),
    ],
    ids=[
        "arbitrary-strings",
        "quoted-example",
        "other-import",
        "unrelated-class",
        "other-method",
        "other-attribute",
        "not-an-exclusion",
        "nonliteral-paths",
        "not-found-status-missing",
        "reject-return-missing",
    ],
)
def test_service_scan_does_not_invent_stdlib_handler_routes(tmp_path, monkeypatch, source):
    contract = _scan_fixture_source(tmp_path, monkeypatch, source)
    assert contract["endpoints"] == {"health": [], "readiness": [], "metrics": []}


@pytest.mark.parametrize("filename", ["tests/fixture_handler.py", "test_http_handler.py"])
def test_service_scan_excludes_stdlib_handler_test_copies(tmp_path, monkeypatch, filename):
    contract = _scan_fixture_source(tmp_path, monkeypatch, _STDLIB_HTTP_HANDLER, filename)
    assert contract["endpoints"] == {"health": [], "readiness": [], "metrics": []}
    assert contract["evidence_paths"]["routes"] == []


# ─── env_url: the locale-independent Open-Meteo reader ──────────────────────
#
# Moving the Open-Meteo URL readers onto `open_meteo_policy.env_url` without teaching the
# scan about it dropped eight OPEN_METEO_*_URL entries from three contracts while --check
# stayed green (review of #1820). The same blindness as the indirect case above.

_OPEN_METEO_URLS = [
    ("mcp_servers", "OPEN_METEO_BASE_URL"),
    ("mcp_servers", "OPEN_METEO_FORECAST_URL"),
    ("mcp_servers", "OPEN_METEO_ARCHIVE_URL"),
    ("sahool-platform", "OPEN_METEO_FORECAST_URL"),
    ("sahool-platform", "OPEN_METEO_ARCHIVE_URL"),
    ("sahool-platform", "OPEN_METEO_GEOCODING_URL"),
    ("weather-service", "OPEN_METEO_FORECAST_URL"),
    ("weather-service", "OPEN_METEO_ARCHIVE_URL"),
]


def test_scan_sees_a_read_through_env_url_across_lines():
    source = 'URL = open_meteo_policy.env_url(\n    "OPEN_METEO_FORECAST_URL", "https://x"\n)\n'
    assert generator.extract_env_names(source) == {"OPEN_METEO_FORECAST_URL"}


def test_scan_resolves_env_url_through_a_module_constant():
    source = '_VAR = "OPEN_METEO_ARCHIVE_URL"\nURL = env_url(_VAR, "https://x")\n'
    assert generator.extract_env_names(source) == {"OPEN_METEO_ARCHIVE_URL"}


# `xenv_url`, `Xenv_url` and `v2env_url` hold the lookbehind to every word character, not just
# `_` or letters: `(?<!_)` admitted `xenv_url(` and survived lab receipt 1820-v1 (G3), and
# `(?<![A-Za-z_])` admitted a digit before the name (review of #1821). `بenv_url` is a valid
# Python name whose last letter is not ASCII: `(?<![A-Za-z0-9_])` admitted it (lab mutation G3d).
@pytest.mark.parametrize(
    "call",
    [
        "get_env_url",
        "_env_url",
        "my_env_url",
        "xenv_url",
        "Xenv_url",
        "obj.renv_url",
        "v2env_url",
        "بenv_url",
        "بِenv_url",
        "x\u0301env_url",
        "x٣env_url",
    ],
)
def test_scan_does_not_admit_functions_that_only_end_in_env_url(call: str):
    # `بِenv_url` and `x\u0301env_url` end in a combining mark, which continues a Python name
    # but is not `\w`: the `\w` lookbehind admitted both (review of #1821).
    assert generator.extract_env_names(f'{call}("NOT_AN_ENV_READ")') == set()
    indirect = f'_VAR = "NOT_AN_ENV_READ"\nURL = {call}(_VAR, "https://x")\n'
    assert generator.extract_env_names(indirect) == set()


@pytest.mark.parametrize("prefix", ["", "\n", " ", "(", ".", "open_meteo_policy.", "[", ","])
def test_scan_admits_env_url_after_anything_that_ends_a_name(prefix: str):
    assert generator.extract_env_names(f'{prefix}env_url("OPEN_METEO_FORECAST_URL", "x")') == {
        "OPEN_METEO_FORECAST_URL"
    }


def test_a_read_at_the_very_start_of_a_file_is_kept_whatever_the_file_ends_with():
    # At offset 0 there is no character before the call; without the `start` check the filter
    # would read content[-1], the file's last character, and drop the read (review of #1823).
    source = 'env_url("OPEN_METEO_FORECAST_URL", "x")\nvalue = 1'
    assert generator.extract_env_names(source) == {"OPEN_METEO_FORECAST_URL"}


@pytest.mark.parametrize("call", ["_getenv", "mygetenv", "x.os.getenv", "cfg.os.environ.get"])
def test_the_env_url_filter_leaves_the_other_read_calls_as_they_were(call: str):
    # The name-character filter is for `env_url` only: the other read calls matched inside a
    # longer name before it and still do, so the regeneration changes no contract (review of #1823).
    assert generator.extract_env_names(f'{call}("SOME_SETTING")') == {"SOME_SETTING"}
    indirect = f'_VAR = "SOME_SETTING"\nvalue = {call}(_VAR)\n'
    assert generator.extract_env_names(indirect) == {"SOME_SETTING"}


@pytest.mark.parametrize(("service", "var"), _OPEN_METEO_URLS)
def test_open_meteo_urls_are_present_in_the_generated_contract(service: str, var: str):
    assert var in _service(service)["configuration"], (
        f"{var} غائب عن عقد {service}؛ المسح لم يعد يرى قارئ env_url."
    )
