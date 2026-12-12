"""Open-Meteo key scope: the paid key reaches only a commercial Open-Meteo host.

Two findings from the post-hoc review of #1689, held here by behaviour through each
caller's real request path (``httpx.MockTransport``, no network):

* ``OPEN-METEO-KEY-SENT-TO-ANY-HOST``: each of the four callers attached
  ``OPEN_METEO_API_KEY`` whenever it was set, whatever the host or mode. A third-party
  URL, a self-hosted URL, or the free host with commercial mode off received the paid
  key. ``test_wave1_readiness_safety.py`` deleted the key before probing the
  self-hosted case, so nothing exercised it with the key set.
* ``OPEN-METEO-FREE-HOST-DENYLIST-DRIFT``: four drifted copies of the free-host set
  (weather-service lacked ``geocoding-api``), and the redaction filter sat on the
  ``httpcore`` parent logger, where it never runs: logger filters apply only to records
  logged on that logger, and httpcore logs on its child loggers.

The callers are driven through their own request functions so that a caller that
stops consulting the shared policy turns these red.
"""

from __future__ import annotations

import importlib.util
import logging
import os
import re
import sys
from datetime import date
from pathlib import Path

import httpx
import pytest

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[1]
_MCP_DIR = ROOT / "services" / "mcp_servers"

# A sentinel, never a real key: the assertions look for this exact value on the wire
# and in rendered log lines.
_KEY = "test-sentinel-key-not-real-0001"

_PAYLOAD = {
    "daily": {
        "time": ["2024-01-01"],
        "temperature_2m_max": [30.0],
        "temperature_2m_min": [20.0],
        "precipitation_sum": [0.0],
        "shortwave_radiation_sum": [20.0],
        "et0_fao_evapotranspiration": [5.0],
    },
    "hourly": {},
    "current": {},
}


# ─── Caller loading ─────────────────────────────────────────────────────────


def _load_weather_service():
    path = ROOT / "services" / "weather-service" / "open_meteo.py"
    spec = importlib.util.spec_from_file_location("sahool_test_open_meteo_key_scope", path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _install_real_module(name: str, path: Path) -> None:
    existing = sys.modules.get(name)
    if existing is not None:
        origin = Path(getattr(existing, "__file__", "")).resolve()
        assert origin == path.resolve(), f"{name} shadowed by {origin}"
        return
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)


def _load_mcp_weather_server():
    # The MCP image merges root shared/ and services/mcp_servers/shared/ into one
    # package; install the MCP-side modules from their production location.
    _install_real_module("shared.oauth_middleware", _MCP_DIR / "shared" / "oauth_middleware.py")
    _install_real_module("shared.streamable_http", _MCP_DIR / "shared" / "streamable_http.py")
    if str(_MCP_DIR) not in sys.path:
        sys.path.append(str(_MCP_DIR))
    import weather_server

    return weather_server


def _load_platform_connector():
    import api.connectors.openmeteo as om

    return om


def _load_wofost_engine():
    from shared.wofost import engine

    return engine


def _setenv_as_delivered(monkeypatch: pytest.MonkeyPatch, name: str, value: str) -> None:
    """Set a variable the way a process environment carries it: as UTF-8 bytes.

    ``monkeypatch.setenv`` encodes with the filesystem encoding, which is ASCII under step 10
    of the pre-push protocol (``LC_ALL=C PYTHONUTF8=0``), so a host with a non-ASCII dot raised
    ``UnicodeEncodeError`` in the fixture before any caller ran. Written to ``os.environb``,
    the value reaches the callers exactly as a deployment's would under that locale, and
    ``open_meteo_policy.env_url`` must recover the written host from it. Under a UTF-8 locale
    this is the same as ``setenv``.
    """
    monkeypatch.setitem(os.environb, name.encode("ascii"), value.encode("utf-8"))


# ─── Request drivers: one per caller, each through its own request function ──


async def _drive_weather_service(url: str, monkeypatch: pytest.MonkeyPatch) -> None:
    mod = _load_weather_service()
    await mod._fetch_json(url, {"latitude": 15.3, "longitude": 44.2})


async def _drive_platform(url: str, monkeypatch: pytest.MonkeyPatch) -> None:
    om = _load_platform_connector()
    om._OPENMETEO_BREAKER.reset()
    try:
        await om._fetch_json(url, {"latitude": 15.3, "longitude": 44.2}, 5.0)
    finally:
        om._OPENMETEO_BREAKER.reset()


async def _drive_mcp(url: str, monkeypatch: pytest.MonkeyPatch) -> None:
    ws = _load_mcp_weather_server()
    _setenv_as_delivered(monkeypatch, "OPEN_METEO_FORECAST_URL", url)
    await ws._execute("get_weather_forecast", {"lat": 15.3, "lon": 44.2, "days": 1})


async def _drive_wofost(url: str, monkeypatch: pytest.MonkeyPatch) -> None:
    eng = _load_wofost_engine()
    _setenv_as_delivered(monkeypatch, "OPEN_METEO_ARCHIVE_URL", url)
    await eng.fetch_weather_real(15.3, 44.2, date(2024, 1, 1), date(2024, 1, 1))


async def _drive_mcp_archive(url: str, monkeypatch: pytest.MonkeyPatch) -> None:
    ws = _load_mcp_weather_server()
    _setenv_as_delivered(monkeypatch, "OPEN_METEO_ARCHIVE_URL", url)
    await ws._execute(
        "get_historical_weather",
        {"lat": 15.3, "lon": 44.2, "start_date": "2024-01-01", "end_date": "2024-01-02"},
    )


_CALLERS = {
    "weather-service": _drive_weather_service,
    "sahool-platform": _drive_platform,
    "mcp-weather": _drive_mcp,
    "mcp-weather-archive": _drive_mcp_archive,
    "wofost": _drive_wofost,
}


@pytest.fixture
def wire(monkeypatch: pytest.MonkeyPatch) -> list[httpx.Request]:
    """Every request any caller sends, captured by a mock transport (no network)."""
    seen: list[httpx.Request] = []
    real_client = httpx.AsyncClient

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json=_PAYLOAD)

    class _RecordingClient(real_client):  # type: ignore[misc, valid-type]
        def __init__(self, *args, **kwargs):
            kwargs["transport"] = httpx.MockTransport(handler)
            super().__init__(*args, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", _RecordingClient)
    return seen


def _set_mode(monkeypatch: pytest.MonkeyPatch, *, commercial: bool) -> None:
    monkeypatch.setenv("OPEN_METEO_API_KEY", _KEY)
    monkeypatch.setenv("OPEN_METEO_COMMERCIAL_MODE", "1" if commercial else "false")


def _key_on_the_wire(request: httpx.Request) -> bool:
    return _KEY in str(request.url) or request.url.params.get("apikey") is not None


# ─── Finding 1: the key goes only to a commercial Open-Meteo host ───────────

# (url, commercial mode, key expected on the wire)
_SCOPE_CASES = [
    pytest.param("https://weather.example.net/v1/forecast", False, False, id="foreign-host"),
    pytest.param("https://weather.example.net/v1/forecast", True, False, id="foreign-host-cm"),
    pytest.param("http://open-meteo.internal:8080/v1/forecast", False, False, id="self-hosted"),
    pytest.param("http://open-meteo.internal:8080/v1/forecast", True, False, id="self-hosted-cm"),
    pytest.param("https://api.open-meteo.com/v1/forecast", False, False, id="free-host"),
    pytest.param(
        "https://archive-api.open-meteo.com/v1/archive", False, False, id="free-archive-host"
    ),
    pytest.param(
        "https://customer-api.open-meteo.com.attacker.example/v1/forecast",
        False,
        False,
        id="suffix-lookalike",
    ),
    pytest.param(
        "https://customer-api.open-meteo.com@attacker.example/v1/forecast",
        False,
        False,
        id="userinfo-lookalike",
    ),
    pytest.param(
        "http://customer-api.open-meteo.com/v1/forecast", False, False, id="customer-plaintext"
    ),
    pytest.param("https://customer-api.open-meteo.com/v1/forecast", True, True, id="customer-cm"),
    pytest.param("https://customer-api.open-meteo.com/v1/forecast", False, True, id="customer"),
    pytest.param(
        "https://customer-archive-api.open-meteo.com/v1/archive",
        True,
        True,
        id="customer-archive-cm",
    ),
    # Behaviour change (3) the owner signed off: a non-canonical spelling of a customer
    # host is sent without the key. httpx IDNA-maps U+3002 to "." and reaches the customer
    # host, which is why the written host is compared too (Devin review of #1697).
    pytest.param(
        "https://customer-api.open-meteo\u3002com/v1/forecast",
        False,
        False,
        id="customer-ideographic-dot",
    ),
    pytest.param(
        "https://customer-api.open-meteo\u3002com/v1/forecast",
        True,
        False,
        id="customer-ideographic-dot-cm",
    ),
    pytest.param(
        "https://customer-api.open-meteo.com./v1/forecast", False, False, id="customer-root-dot"
    ),
    # The full-width dots httpx IDNA-maps to "." as well: same rule, same outcome.
    pytest.param(
        "https://customer-api.open-meteo\uff0ecom/v1/forecast",
        False,
        False,
        id="customer-fullwidth-dot",
    ),
    pytest.param(
        "https://customer-api.open-meteo\uff61com/v1/forecast",
        False,
        False,
        id="customer-halfwidth-ideographic-dot",
    ),
]


@pytest.mark.parametrize("caller", sorted(_CALLERS))
@pytest.mark.parametrize(("url", "commercial", "expect_key"), _SCOPE_CASES)
async def test_key_reaches_only_a_commercial_open_meteo_host(
    caller: str,
    url: str,
    commercial: bool,
    expect_key: bool,
    wire: list[httpx.Request],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _set_mode(monkeypatch, commercial=commercial)

    await _CALLERS[caller](url, monkeypatch)

    assert len(wire) == 1, f"{caller} sent {len(wire)} requests for {url}"
    sent = wire[0]
    if expect_key:
        assert sent.url.params.get("apikey") == _KEY, (
            f"{caller} must attach OPEN_METEO_API_KEY to the commercial host {sent.url.host}"
        )
    else:
        assert not _key_on_the_wire(sent), (
            f"{caller} sent the paid Open-Meteo key to {sent.url.host} "
            f"(commercial mode {'on' if commercial else 'off'}); only an https "
            "customer-*.open-meteo.com host may receive it"
        )


# ─── Finding 2: one fail-closed policy, every free host, every caller ───────

_FREE_HOSTS = ["api.open-meteo.com", "archive-api.open-meteo.com", "geocoding-api.open-meteo.com"]
# Free-tier Open-Meteo hosts no copy of the old denylist named: commercial mode must
# refuse them too, rather than trust a list that can only ever lag the provider.
_UNLISTED_NON_COMMERCIAL_HOSTS = ["ensemble-api.open-meteo.com", "open-meteo.com"]
# Spellings of a free host that urlsplit() keeps verbatim but httpx still connects to the
# free host: a trailing root dot (DNS resolves it), an ideographic full stop (U+3002,
# IDNA-mapped to "." by httpx) and upper case. Classifying the raw urlsplit() hostname let
# these pass commercial mode as "self-hosted" (hospital review of #1697).
_DISGUISED_FREE_HOSTS = ["api.open-meteo.com.", "api.open-meteo\u3002com", "API.OPEN-METEO.COM"]


@pytest.mark.parametrize("caller", sorted(_CALLERS))
@pytest.mark.parametrize(
    "host", _FREE_HOSTS + _UNLISTED_NON_COMMERCIAL_HOSTS + _DISGUISED_FREE_HOSTS
)
async def test_commercial_mode_refuses_every_non_commercial_open_meteo_host(
    caller: str, host: str, wire: list[httpx.Request], monkeypatch: pytest.MonkeyPatch
) -> None:
    _set_mode(monkeypatch, commercial=True)

    with pytest.raises(RuntimeError, match="commercial or self-hosted"):
        await _CALLERS[caller](f"https://{host}/v1/forecast", monkeypatch)

    assert wire == [], f"{caller} reached {host} although commercial mode refuses it"


@pytest.mark.parametrize("caller", sorted(_CALLERS))
async def test_commercial_mode_requires_the_key_for_the_customer_host(
    caller: str, wire: list[httpx.Request], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OPEN_METEO_COMMERCIAL_MODE", "1")
    monkeypatch.delenv("OPEN_METEO_API_KEY", raising=False)

    with pytest.raises(RuntimeError, match="OPEN_METEO_API_KEY"):
        await _CALLERS[caller]("https://customer-api.open-meteo.com/v1/forecast", monkeypatch)

    assert wire == []


# ─── Redaction where the records originate ──────────────────────────────────


def _httpcore_logger_names() -> list[str]:
    """Logger names the installed httpcore actually logs on, read from its source."""
    spec = importlib.util.find_spec("httpcore")
    assert spec is not None and spec.origin is not None
    names: set[str] = set()
    pattern = re.compile(r"logging\.getLogger\(\s*[\"'](httpcore[\w.]*)[\"']\s*\)")
    for path in Path(spec.origin).parent.rglob("*.py"):
        names.update(pattern.findall(path.read_text(encoding="utf-8")))
    return sorted(names)


def test_httpcore_logs_on_child_loggers_this_suite_enumerates() -> None:
    # Guards the parametrisation below: if httpcore stopped logging on child loggers,
    # the redaction test would pass vacuously.
    names = _httpcore_logger_names()
    assert names, "httpcore declares no loggers; the redaction test would be vacuous"
    assert all(n.startswith("httpcore.") for n in names), names


class _Capture(logging.Handler):
    def __init__(self) -> None:
        super().__init__(level=logging.DEBUG)
        self.lines: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.lines.append(record.getMessage())


@pytest.mark.parametrize("logger_name", ["httpx", *_httpcore_logger_names()])
def test_key_in_a_record_from_the_originating_logger_is_redacted(logger_name: str) -> None:
    # Loading the callers installs the redaction; each one imports it at module load.
    for load in (
        _load_weather_service,
        _load_platform_connector,
        _load_mcp_weather_server,
        _load_wofost_engine,
    ):
        load()
    # The handler sits on the root of the hierarchy, as an application's handler does;
    # parent-logger filters never see a propagated record, so only a filter on the
    # originating logger can redact it.
    parent = logging.getLogger(logger_name.split(".", 1)[0])
    capture = _Capture()
    parent.addHandler(capture)
    try:
        record = logging.LogRecord(
            name=logger_name,
            level=logging.DEBUG,
            pathname=__file__,
            lineno=1,
            msg="send_request_headers.started url=%s",
            args=(f"https://customer-api.open-meteo.com/v1/forecast?lat=15&apikey={_KEY}",),
            exc_info=None,
        )
        logging.getLogger(logger_name).handle(record)
    finally:
        parent.removeHandler(capture)

    assert capture.lines, f"{logger_name} record never reached the handler"
    rendered = "\n".join(capture.lines)
    assert _KEY not in rendered, f"{logger_name} rendered OPEN_METEO_API_KEY: {rendered!r}"
    assert "apikey=REDACTED" in rendered


# ─── The host matcher itself: anchored, case-folded, one customer-* label ───


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://customer-api.open-meteo.com/v1/forecast", True),
        ("https://CUSTOMER-API.OPEN-METEO.COM/v1/forecast", True),
        ("https://customer-api.open-meteo.com:443/v1/forecast", True),
        ("https://customer-historical-forecast-api.open-meteo.com/v1/x", True),
        ("https://customer-.open-meteo.com/v1/forecast", False),
        ("https://customer-api.open-meteo.com./v1/forecast", False),
        ("https://customer-api.open-meteo\u3002com/v1/forecast", False),
        ("https://customer-api.open-meteo\uff0ecom/v1/forecast", False),
        ("https://customer-api.open-meteo\uff61com/v1/forecast", False),
        ("https://sub.customer-api.open-meteo.com/v1/forecast", False),
        ("https://xcustomer-api.open-meteo.com/v1/forecast", False),
        ("https://customer-api.open-meteo.co/v1/forecast", False),
        ("https://customer-api-open-meteo.com/v1/forecast", False),
        ("https://[::1/v1/forecast", False),
        ("customer-api.open-meteo.com/v1/forecast", False),
    ],
)
def test_api_key_may_be_sent_only_to_an_https_customer_host(url: str, expected: bool) -> None:
    from shared import open_meteo_policy

    assert open_meteo_policy.api_key_may_be_sent(url) is expected


# ─── The URL variables read the same under every locale ────────────────────


@pytest.mark.parametrize(
    "written",
    [
        "https://customer-api.open-meteo.com/v1/forecast",
        "https://customer-api.open-meteo\u3002com/v1/forecast",
        "https://api.open-meteo\uff0ecom/v1/forecast",
        "https://api.open-meteo\uff61com/v1/forecast",
    ],
)
def test_env_url_returns_the_written_url_whatever_the_locale(
    written: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from shared import open_meteo_policy

    _setenv_as_delivered(monkeypatch, "OPEN_METEO_FORECAST_URL", written)
    assert open_meteo_policy.env_url("OPEN_METEO_FORECAST_URL", "unused") == written


def test_env_url_falls_back_only_when_the_variable_is_absent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from shared import open_meteo_policy

    monkeypatch.delitem(os.environb, b"OPEN_METEO_FORECAST_URL", raising=False)
    assert open_meteo_policy.env_url("OPEN_METEO_FORECAST_URL", "fallback") == "fallback"
    monkeypatch.setitem(os.environb, b"OPEN_METEO_FORECAST_URL", b"")
    assert open_meteo_policy.env_url("OPEN_METEO_FORECAST_URL", "fallback") == ""


def test_env_url_keeps_bytes_that_are_not_utf8_escaped(monkeypatch: pytest.MonkeyPatch) -> None:
    """Undecodable bytes are not guessed into a host: they stay escaped and are refused."""
    from shared import open_meteo_policy

    monkeypatch.setitem(os.environb, b"OPEN_METEO_FORECAST_URL", b"https://api.open-meteo\xffcom/")
    assert open_meteo_policy.env_url("OPEN_METEO_FORECAST_URL", "unused") == (
        "https://api.open-meteo\udcffcom/"
    )


# ─── Every Open-Meteo URL reader goes through env_url ──────────────────────
#
# The drivers above hand weather-service and the platform connector a URL directly, and
# set only OPEN_METEO_FORECAST_URL for the MCP server, so reverting three of the switched
# readers to os.getenv stayed green under both locales (review of #1820). These hold each
# reader: by source, so a reader cannot drift back to getenv, and by behaviour, through
# the module constant each one computes at import.

_URL_READERS = {
    "services/mcp_servers/weather_server.py": {
        "OPEN_METEO_BASE_URL",
        "OPEN_METEO_FORECAST_URL",
        "OPEN_METEO_ARCHIVE_URL",
    },
    "shared/wofost/engine.py": {"OPEN_METEO_ARCHIVE_URL"},
    "services/weather-service/open_meteo.py": {"OPEN_METEO_FORECAST_URL", "OPEN_METEO_ARCHIVE_URL"},
    "services/sahool-platform/api/connectors/openmeteo.py": {
        "OPEN_METEO_FORECAST_URL",
        "OPEN_METEO_ARCHIVE_URL",
        "OPEN_METEO_GEOCODING_URL",
    },
}
_URL_VAR = re.compile(r"OPEN_METEO_\w*URL")


def _url_reads(rel: str) -> dict[str, set[str]]:
    import ast

    tree = ast.parse((ROOT / rel).read_text(encoding="utf-8"))
    reads: dict[str, set[str]] = {}
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or not node.args:
            continue
        first = node.args[0]
        if not (isinstance(first, ast.Constant) and isinstance(first.value, str)):
            continue
        if not _URL_VAR.fullmatch(first.value):
            continue
        func = node.func
        name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "?")
        reads.setdefault(name, set()).add(first.value)
    return reads


@pytest.mark.parametrize("rel", sorted(_URL_READERS))
def test_every_open_meteo_url_variable_is_read_through_env_url(rel: str) -> None:
    reads = _url_reads(rel)
    assert reads.get("env_url", set()) == _URL_READERS[rel], reads
    other = {name: names for name, names in reads.items() if name != "env_url"}
    assert not other, f"{rel} reads an Open-Meteo URL outside env_url: {other}"


_WRITTEN_HOST = "https://api.open-meteo｡com/v1"


def _fresh(name: str, path: Path, monkeypatch: pytest.MonkeyPatch):
    """A second copy of a reader, executed now, so its import-time constants see this env.

    Registered in ``sys.modules`` for the duration of the test (dataclasses look their module
    up there) and removed afterwards, so the copy never shadows the production module. The MCP
    server installs a SIGTERM handler at import; the process handler is put back afterwards,
    so the copy is not left bound to the process past the test.
    """
    import signal

    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, name, module)
    previous_sigterm = signal.getsignal(signal.SIGTERM)
    try:
        spec.loader.exec_module(module)
    finally:
        signal.signal(signal.SIGTERM, previous_sigterm)
    return module


def test_weather_service_constants_hold_the_written_urls(monkeypatch: pytest.MonkeyPatch) -> None:
    _setenv_as_delivered(monkeypatch, "OPEN_METEO_FORECAST_URL", f"{_WRITTEN_HOST}/forecast")
    _setenv_as_delivered(monkeypatch, "OPEN_METEO_ARCHIVE_URL", f"{_WRITTEN_HOST}/archive")
    mod = _fresh(
        "sahool_test_open_meteo_locale_weather_service",
        ROOT / "services" / "weather-service" / "open_meteo.py",
        monkeypatch,
    )
    assert mod.FORECAST_URL == f"{_WRITTEN_HOST}/forecast"
    assert mod.ARCHIVE_URL == f"{_WRITTEN_HOST}/archive"


def test_platform_connector_constants_hold_the_written_urls(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _load_platform_connector()  # the package and its dependencies, from production paths
    for var, tail in (
        ("OPEN_METEO_FORECAST_URL", "forecast"),
        ("OPEN_METEO_ARCHIVE_URL", "archive"),
        ("OPEN_METEO_GEOCODING_URL", "search"),
    ):
        _setenv_as_delivered(monkeypatch, var, f"{_WRITTEN_HOST}/{tail}")
    import api.connectors.openmeteo as om

    mod = _fresh("api.connectors.sahool_test_openmeteo_locale", Path(om.__file__), monkeypatch)
    assert mod.FORECAST_URL == f"{_WRITTEN_HOST}/forecast"
    assert mod.HISTORICAL_URL == f"{_WRITTEN_HOST}/archive"
    assert mod.GEOCODING_URL == f"{_WRITTEN_HOST}/search"


def test_mcp_base_url_holds_the_written_host(monkeypatch: pytest.MonkeyPatch) -> None:
    ws = _load_mcp_weather_server()
    _setenv_as_delivered(monkeypatch, "OPEN_METEO_BASE_URL", _WRITTEN_HOST)
    monkeypatch.delitem(os.environb, b"OPEN_METEO_FORECAST_URL", raising=False)
    import signal

    # A handler of the test's own, so restoring SIG_DFL instead of the saved handler fails here:
    # under pytest the process handler is SIG_DFL already (lab mutation S2).
    def _own_handler(signum, frame):  # pragma: no cover - never delivered
        pass

    original = signal.signal(signal.SIGTERM, _own_handler)
    try:
        mod = _fresh("sahool_test_mcp_weather_server_locale", Path(ws.__file__), monkeypatch)
        kept = signal.getsignal(signal.SIGTERM)
    finally:
        signal.signal(signal.SIGTERM, original)
    assert kept is _own_handler, "the copy did not give back the process SIGTERM handler"
    assert mod.OPEN_METEO_URL == _WRITTEN_HOST
    assert mod._open_meteo_forecast_url() == f"{_WRITTEN_HOST}/forecast"
