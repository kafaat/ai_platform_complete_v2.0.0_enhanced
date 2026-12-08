"""Railway adapter contracts; production route definitions remain canonical."""

import importlib.util
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location(
    "railway_frontend", ROOT / "deploy/railway/render_frontend.py"
)
adapter = importlib.util.module_from_spec(spec)
spec.loader.exec_module(adapter)
SOURCE = (ROOT / "frontend/nginx.conf").read_text(encoding="utf-8")
ENV = {
    "SAHOOL_AUTH_UPSTREAM": "sahool-auth-main.railway.internal:8000",
    "SAHOOL_PLATFORM_UPSTREAM": "sahool-platform.railway.internal:8000",
    "PORT": "8099",
}


def _synthesised_named_source() -> str:
    """محاكاةُ شكل المناقع المُسمّاة — تُستعمَل **فقط** إن عاد المصدرُ الحيّ خالياً منها.

    فالشاهدُ يقيس الشكلَ لا مصدراً بعينه: أيُّهما كان قائماً، يبقى القياسُ نفسَه.
    """
    source = "resolver 127.0.0.11 valid=10s ipv6=off;\nresolver_timeout 5s;\n" + SOURCE
    for name in ("auth", "platform"):
        source = source.replace(f"http://sahool-{name}:8000", f"http://frontend_{name}")
        source = (
            f"upstream frontend_{name} {{\n    zone frontend_{name} 64k;\n"
            f"    server sahool-{name}:8000 resolve;\n}}\n" + source
        )
    return source


def test_adapter_preserves_routes_and_selects_private_auth():
    config = adapter.render(SOURCE, ENV, ["[fd12::10]", "10.0.0.2"])
    assert "server sahool-auth-main.railway.internal:8000 resolve;" in config
    assert "server sahool-platform.railway.internal:8000 resolve;" in config
    assert "resolver [fd12::10] 10.0.0.2 valid=10s ipv6=off;" in config
    assert "listen 8099;" in config and "listen [::]:8099;" in config
    assert "server sahool-auth:8000" not in config
    assert config.count("auth_request /_auth_verify;") == SOURCE.count(
        "auth_request /_auth_verify;"
    )
    assert "rewrite ^/auth/auth/(.*)$ /v1/auth/$1 break;" in config
    assert "rewrite ^/auth/(.*)$ /v1/auth/$1 break;" in config
    # **الأثرُ لا الآليّة:** المُهيّئُ يحقن `Host` حين لا يضبطه المصدر، ويُترجِمه حين
    # يضبطه. وكان هذا التأكيدُ مربوطاً بالحقن **وبمسافته البيضاء** معاً، فانكسر حين
    # صار المصدرُ يضبط `Host sahool-auth:8000` بنفسه — والسلوكُ سليمٌ في الحالتين.
    # فيُقاس ما يجب أن يصدق عنهما: سلطةُ auth في الرأس هي العنوانُ الخاصّ، لا اسمُ
    # الخدمة الداخليّ. وشاهدُ الحقن مفصولٌ أدناه كي لا يسقط ذلك المسارُ من القياس.
    assert re.search(
        r"proxy_set_header\s+Host\s+sahool-auth-main\.railway\.internal:8000;", config
    ), "سلطةُ Host لكتلة auth لم تُترجَم إلى العنوان الخاصّ"
    assert not re.search(r"proxy_set_header\s+Host\s+sahool-auth:8000;", config)
    assert 'proxy_set_header   X-Tenant-Id     "";' in config


def test_a_source_without_an_explicit_host_gets_one_injected():
    """**مسارُ الحقن يبقى مقيساً ولو لم يعد المصدرُ الحيُّ يبلغه.**

    المُهيّئُ يحقن `Host` **فقط** حين تخلو الكتلةُ منه (`if not re.search(… Host …)`)،
    ومنبعٌ مُسمّى بلا ذلك يُغيّر سلطةَ إعادة التوجيه الافتراضيّة في nginx. وكان هذا
    المسارُ مقيساً ضمناً حين كان المصدرُ خالياً منه؛ فلمّا صار يضبطه صراحةً سقط القياسُ
    صامتاً — فيُبنى هنا المصدرُ الخالي نصّاً ويُقاس عليه.
    """
    # الحقنُ خاصٌّ بـ`proxy_pass` **المباشر** (`DIRECT_PROXY`)، فمصدرٌ ذو مناقعَ
    # مُسمّاة لا يبلغه بنيويّاً. فيُبنى الشكلُ الحرفيُّ من المصدر الحيّ عكسيّاً — لا
    # نصّاً بيد، كي تبقى البادئةُ وأسماءُ المواقع كما يشترطها `LOCATION` فعلاً.
    source = re.sub(r"(?ms)^upstream [a-zA-Z0-9_]+ \{\n.*?^\}\n", "", SOURCE)
    source = re.sub(r"(?m)^resolver(?:_timeout)?\s+[^;]+;\n", "", source)
    for name in ("auth", "platform"):
        source = source.replace(f"http://frontend_{name}", f"http://sahool-{name}:8000")
    source = re.sub(r"(?m)^\s*proxy_set_header\s+Host\s+[^;]+;\n", "", source)
    assert not re.search(r"proxy_set_header\s+Host", source)
    config = adapter.render(source, ENV, ["10.0.0.2"])
    assert "proxy_set_header Host sahool-auth-main.railway.internal:8000;" in config


def test_named_upstream_source_is_adapted_without_duplicate_groups():
    """«يمكن أن يهبط قبل هذا المُهيّئ أو بعده» — **وقد هبط، فيُقاس الواقعُ لا محاكاتُه.**

    كان هذا يبني مناقعَ مُسمّاةً فوق مصدرٍ خالٍ منها. ولمّا حوّلت شريحةُ DNS المصدرَ
    الحيَّ إلى مناقعَ مُسمّاة انقلبت المحاكاةُ **ازدواجاً**: تُضيف ما هو موجود، فصار
    `upstream frontend_auth` مرّتين وسقط الشاهد. والمُهيّئُ سليمٌ ويدعم الشكلين بنصّ
    وثيقته؛ والعطلُ في مُهيّئٍ يفترض شكلَ ملفٍّ لا يملكه.
    """
    source = SOURCE if "upstream frontend_auth {" in SOURCE else _synthesised_named_source()
    config = adapter.render(source, ENV, ["10.0.0.2"])
    assert config.count("upstream frontend_auth {") == 1
    assert "upstream railway_sahool_auth {" not in config
    assert "127.0.0.11" not in config
    assert config.count("resolver_timeout") == 1


@pytest.mark.parametrize(
    "key,value",
    [
        ("SAHOOL_AUTH_UPSTREAM", ""),
        ("SAHOOL_PLATFORM_UPSTREAM", ""),
        ("SAHOOL_AUTH_UPSTREAM", "http://user:password@auth:8000"),
        ("SAHOOL_AUTH_UPSTREAM", "auth:8000; include /tmp/injected;"),
        ("SAHOOL_AUTH_UPSTREAM", "auth:8000\nserver evil:80"),
        ("SAHOOL_PLATFORM_UPSTREAM", "platform:65536"),
        ("SAHOOL_PLATFORM_UPSTREAM", "platform..internal:8000"),
        ("PORT", "80"),
        ("PORT", "8080;"),
        ("SAHOOL_DNS_IPV6", "off; include /tmp/injected;"),
        ("SAHOOL_AUTH_UPSTREAM", "absent"),
        ("SAHOOL_PLATFORM_UPSTREAM", "absent"),
    ],
)
def test_invalid_environment_fails_before_writing_config(key, value):
    with pytest.raises(ValueError):
        adapter.render(SOURCE, {**ENV, key: value}, ["10.0.0.2"])


def test_system_dns_supports_ipv4_and_ipv6(tmp_path):
    config = tmp_path / "resolv.conf"
    config.write_text(
        "search railway.internal\nnameserver fd12::10\nnameserver 10.0.0.2 # resolver\n",
        encoding="utf-8",
    )
    assert adapter.read_nameservers(config) == ["[fd12::10]", "10.0.0.2"]
    config.write_text("search railway.internal\n", encoding="utf-8")
    with pytest.raises(ValueError, match="No nameservers"):
        adapter.read_nameservers(config)


def test_listener_and_upstream_drift_fail_explicitly():
    with pytest.raises(ValueError, match="listener contract"):
        adapter.render(SOURCE.replace("listen 8080;", "listen 9090;"), ENV, ["10.0.0.2"])
    with pytest.raises(ValueError, match="missing the expected"):
        adapter.render(
            SOURCE.replace("sahool-auth:8000", "unexpected-auth:8000"), ENV, ["10.0.0.2"]
        )


ABSENT_ENV = {
    **ENV,
    "SAHOOL_RAG_RETRIEVAL_UPSTREAM": "absent",
    "SAHOOL_SUPERVISOR_AGENT_UPSTREAM": "absent",
    "SAHOOL_REMOTE_SENSING_WORKSPACE_BFF_UPSTREAM": "absent",
}


def test_a_declared_absent_service_is_never_looked_up_and_answers_503():
    """**العطلُ المقيس:** على staging (2026-09-29) لا خدمةَ Railway لثلاثة منابع، فكان nginx
    يسجّل «could not be resolved» كلَّ 10ث لكلٍّ منها ويدفن الأخطاءَ الحقيقيّة، ومساراتُها
    تُجيب 502 مُبهَماً. المُعلَنُ غائباً يُوجَّه إلى جذعٍ محلّيّ **بلا بحث DNS** يُجيب 503 صادقاً.
    """
    config = adapter.render(SOURCE, ABSENT_ENV, ["10.0.0.2"])
    for host in ("sahool-rag-retrieval", "sahool-supervisor-agent"):
        assert f"server {host}.railway.internal" not in config
    assert config.count(f"server unix:{adapter.ABSENT_SOCKET};") == 3
    assert f"listen unix:{adapter.ABSENT_SOCKET};" in config
    assert 'return 503 \'{"error":"service_not_deployed"}\';' in config
    # الحاضرُ لا يُمَسّ: يبقى يُحَلّ حيّاً فيُوجَّه إليه متى نُشِر بلا إعادة إقلاع.
    assert "server sahool-tts-service.railway.internal:8000 resolve;" in config
    assert "server sahool-auth-main.railway.internal:8000 resolve;" in config
    # الغيابُ يُغيّر المنبعَ لا حدَّ المصادقة.
    assert config.count("auth_request /_auth_verify;") == SOURCE.count(
        "auth_request /_auth_verify;"
    )


@pytest.mark.parametrize(
    ("prefix", "key", "group", "paths"),
    [
        (
            "ai-agronomist",
            "SAHOOL_AI_AGRONOMIST_UPSTREAM",
            "frontend_ai_agronomist",
            ("readyz", "metrics", "healthz/ai-provider"),
        ),
        ("rag", "SAHOOL_RAG_RETRIEVAL_UPSTREAM", "frontend_rag", ("readyz", "metrics")),
    ],
)
def test_diagnostics_use_the_declared_absent_upstream(prefix, key, group, paths):
    config = adapter.render(SOURCE, {**ENV, key: "absent"}, ["10.0.0.2"])
    upstream = config.split(f"upstream {group} {{", 1)[1].split("}", 1)[0]
    assert f"server unix:{adapter.ABSENT_SOCKET};" in upstream
    assert " resolve;" not in upstream
    for path in paths:
        location = f"location = /api/{prefix}/{path} {{"
        body = config.split(location, 1)[1].split("}", 1)[0]
        assert "auth_request /_auth_verify;" in body
        assert f"proxy_pass http://{group}/{path};" in body


def test_absence_is_declared_never_inferred():
    """بلا إعلانٍ لا جذعَ: الناتجُ كما كان حرفيّاً، فخدمةٌ تُنشَر لاحقاً تُوجَّه بلا تغيير."""
    config = adapter.render(SOURCE, ENV, ["10.0.0.2"])
    assert "unix:" not in config
    assert "service_not_deployed" not in config
    assert "server sahool-rag-retrieval.railway.internal:8000 resolve;" in config


# ── W0-09: dedicated service tokens of the routes ported from nginx.v9.conf ──
TOKEN_HEADERS = {
    "SCOUT_MEDIA_SERVICE_TOKEN": "X-Scout-Media-Token",
    "SEASON_ENTRY_SERVICE_TOKEN": "X-Season-Entry-Token",
    "FIELD_TASKS_SERVICE_TOKEN": "X-Field-Tasks-Token",
}


def _token_values(config: str, header: str) -> list[str]:
    return re.findall(rf'proxy_set_header\s+{header}\s+"([^"]*)";', config)


def test_source_carries_placeholders_never_nginx_variables():
    """``${NAME}`` would be an unknown nginx variable: the unrendered image would not start."""
    for key, header in TOKEN_HEADERS.items():
        assert f'"@{key}@"' in SOURCE, f"{header} placeholder missing from frontend/nginx.conf"
        assert f"${{{key}}}" not in SOURCE, f"{key} written as an nginx variable"


def test_tokens_are_filled_from_the_environment():
    env = {**ENV, **{key: f"{key.lower()}-fixture-0123" for key in TOKEN_HEADERS}}
    config = adapter.render(SOURCE, env, ["10.0.0.2"])
    for key, header in TOKEN_HEADERS.items():
        values = _token_values(config, header)
        expected = f"{key.lower()}-fixture-0123"
        assert expected in values, f"{header} not filled in its owning block: {values}"
        # Blocks of other services clear the header ("") so a client value never passes.
        assert set(values) == {expected, ""}, f"{header} has an unexpected value: {values}"
    assert "_TOKEN@" not in config, "a placeholder survived rendering"
    assert adapter.unset_tokens(SOURCE, env) == [], "all tokens set, none reported"


def test_an_unset_token_renders_empty_so_the_owner_refuses():
    config = adapter.render(SOURCE, ENV, ["10.0.0.2"])
    for header in TOKEN_HEADERS.values():
        assert set(_token_values(config, header)) == {""}, f"{header} should be empty"
    assert adapter.unset_tokens(SOURCE, ENV) == sorted(TOKEN_HEADERS), "unset names not reported"


def test_a_token_of_an_absent_service_is_never_written():
    env = {
        **ENV,
        **{key: "fixture-token-0123" for key in TOKEN_HEADERS},
        "SAHOOL_SCOUT_INGEST_UPSTREAM": "absent",
        "SAHOOL_FIELD_MANAGEMENT_UPSTREAM": "absent",
    }
    config = adapter.render(SOURCE, env, ["10.0.0.2"])
    assert "fixture-token-0123" not in config, "token of an absent service written into config"
    assert config.count(f"server unix:{adapter.ABSENT_SOCKET};") == 2, "two absent upstreams"
    assert adapter.unset_tokens(SOURCE, {**ENV, **env}) == [], "absent services need no token"


@pytest.mark.parametrize(
    "value",
    ['abc"; include /tmp/x; "', "abc def", "abc\nproxy_pass http://evil", "$host", "a;b", "{x}"],
)
def test_a_token_outside_the_alphabet_is_refused(value):
    with pytest.raises(ValueError, match="token alphabet") as caught:
        adapter.render(SOURCE, {**ENV, "SEASON_ENTRY_SERVICE_TOKEN": value}, ["10.0.0.2"])
    assert value not in str(caught.value), "the refusal must not echo the token value"


def test_an_unknown_token_placeholder_is_refused():
    source = SOURCE.replace('"@FIELD_TASKS_SERVICE_TOKEN@"', '"@SOMETHING_NEW_TOKEN@"', 1)
    with pytest.raises(ValueError, match="Unknown service token placeholder"):
        adapter.render(source, ENV, ["10.0.0.2"])
