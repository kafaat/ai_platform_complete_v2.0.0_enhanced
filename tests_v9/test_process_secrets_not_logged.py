"""No process writes the secrets it was given: not in its log, not in a traceback, not in a span.

A password holding ``/``, ``#`` or ``?`` breaks the connection URL, and the client library then
quotes a piece of the password in its error. The real libraries raise the errors here.
"""

from __future__ import annotations

import gc
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from shared import process_secrets
from shared.logging_config import JSONFormatter
from shared.tracing import configure_tracing

ROOT = Path(__file__).resolve().parents[1]
pytestmark = pytest.mark.unit

HEAD, TAIL = "QzHead7", "QzTail9"  # invented, never a credential

_PROBE = """
import asyncio, logging, os, sys
import asyncpg, redis
import shared
from shared.logging_config import setup_logging
how = sys.argv[1]
log = logging.getLogger("probe")
if how == "setup":
    setup_logging("probe")
elif how == "basic":
    logging.basicConfig(level=logging.INFO)
elif how == "bare":  # its first call adds a handler nobody has seen
    log = logging
elif how == "uvicorn":
    import logging.config, uvicorn.config
    logging.config.dictConfig(uvicorn.config.LOGGING_CONFIG)
    log = logging.getLogger("uvicorn.error")
elif how == "json":
    from shared.logging_config import JSONFormatter
    handler = logging.StreamHandler()
    handler.setFormatter(JSONFormatter("probe"))
    logging.getLogger().addHandler(handler)
for connect in (
    lambda: asyncio.run(asyncpg.connect(os.environ["DATABASE_URL"])),
    lambda: redis.from_url(os.environ["REDIS_URL"]).ping(),
):
    try:
        connect()
    except Exception as exc:
        log.warning("not reachable: %s", exc)
        log.error("traceback", exc_info=True)
    else:
        raise SystemExit("the broken URL was accepted")
def broken_pool():
    raise ValueError(os.environ["DATABASE_URL"])
class Opaque:
    def __repr__(self):
        return os.environ["DATABASE_URL"]
log.warning("url %s", os.environ["DATABASE_URL"], stack_info=True)
log.warning("key %s kept words", os.environ["PROBE_SIGNING_KEY"])
url = os.environ["REDIS_URL"]
log.warning("extra", extra={"dsn": url, "all": {"urls": [url]}, "pool": Opaque()})
"""


@pytest.mark.parametrize("breaker", ["/", "#", "?"])
@pytest.mark.parametrize("how", ["setup", "json", "basic", "bare", "nothing", "uvicorn"])
def test_a_library_error_never_quotes_a_piece_of_the_password(how, breaker):
    password = f"{HEAD}{breaker}{TAIL}"
    said = subprocess.run(
        [sys.executable, "-c", _PROBE, how],
        cwd=ROOT,
        env={
            **os.environ,
            "PYTHONPATH": str(ROOT),
            "DATABASE_URL": f"postgresql://app:{password}@127.0.0.1:1/db",
            "REDIS_URL": f"redis://:{password}@127.0.0.1:1/0",
            "PROBE_SIGNING_KEY": "QzWhole-value",
        },
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
        check=False,
    )
    out = said.stdout + said.stderr
    assert said.returncode == 0, out
    assert HEAD not in out and TAIL not in out and "QzWhole" not in out, out
    assert "not reachable: " in out and "Traceback" in out and "***" in out, out
    assert "kept words" in out, out


@pytest.mark.parametrize(
    ("environ", "hidden", "shown"),
    [
        ({"DATABASE_URL": "postgresql://app:longpassword@db/x"}, "longpassword", "app db"),
        ({"DATABASE_URL": "postgresql://app:p%40ssword1@db/x"}, "p@ssword1", "app"),
        ({"NATS_TOKEN": "abcdefgh1"}, "abcdefgh1", "abcdefgh"),
        ({"SYNC_HMAC_KEY_PREVIOUS": "long-enough"}, "long-enough", "enough"),
        ({"FORMS_PREVIOUS_KEY_ID": "forms-key-1"}, None, "forms-key-1"),
        ({"NATS_URL": "nats://a:first-one@x,nats://b:second-one@y"}, "second-one", "x"),
        ({"JWT_PUBLIC_KEY": "published-key"}, None, "published-key"),
        ({"JWT_PUBLIC_KEYS": "published-key"}, None, "published-key"),
        ({"SMTP_PASS": "long-enough"}, "long-enough", "enough"),
        ({"MFA_SECRET_DECRYPTION_KEYS": "k1:long-enough"}, "k1:long-enough", "k1"),
        ({"FCM_CREDENTIALS_JSON": "{long: enough}"}, "{long: enough}", "long"),
        ({"TENANT_BYPASS": "disabled"}, None, "disabled"),
        ({"BROKER_URL": "nats://token-alone@broker:4222"}, "token-alone", "broker"),
        ({"SITE_URL": "https://example.test/a@b"}, None, "example.test"),
        ({"REDIS_URL": "redis://:dev@cache:6379/0"}, None, "dev device"),  # too short to mask
        ({"NATS_TOKEN": "dev"}, None, "dev device"),
        ({}, None, "anything"),
    ],
)
def test_only_secret_values_are_masked(monkeypatch, environ, hidden, shown):
    monkeypatch.setattr(process_secrets, "_known_secrets", None)
    for name in list(os.environ):
        monkeypatch.delenv(name)
    for name, value in environ.items():
        monkeypatch.setenv(name, value)
    process_secrets.install_secret_redaction()
    assert process_secrets.redact_secrets(shown) == shown
    if hidden:
        assert process_secrets.redact_secrets(f"[{hidden}]") == "[***]"


@pytest.mark.parametrize(
    ("line", "masked"),
    [
        (
            "failed redis://:short@cache:6379/0, see https://host/a",
            "failed redis://***@cache:6379/0, see https://host/a",
        ),
        ("nats://u:p@h1:4222,nats://u:q@h2:4222", "nats://***@h1:4222,nats://***@h2:4222"),
        ("nats://tok-en@broker:4222", "nats://***@broker:4222"),
        ("amqp://u:p/a@b#c@broker/v", "amqp://***@broker/v"),
        ("https://host/a@b", None),
        ("http://host:8080/users/a@b", None),
        ("http://[::1]/a", None),
    ],
)
def test_a_url_loses_its_credentials_and_keeps_its_address(line, masked):
    assert process_secrets.redact_secrets(line) == (masked or line)


#: Invented: it came with a request, so no environment of the process knows it.
CAME = "Qz-came_with0123456789"
_JWT = f"eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.{CAME}"


@pytest.mark.parametrize(
    ("line", "masked"),
    [
        (
            f"GET /k?X-Amz-Date=1&X-Amz-Signature={CAME}&x=1",
            "GET /k?X-Amz-Date=1&X-Amz-Signature=***&x=1",
        ),
        (
            f"?X-Amz-Security-Token={CAME}&X-Amz-Credential={CAME}%2Fd",
            "?X-Amz-Security-Token=***&X-Amz-Credential=***",
        ),
        (f"Authorization: Bearer {CAME}==", "Authorization: Bearer ***"),
        (f"{{'authorization': 'Basic {CAME}'}}", "{'authorization': 'Basic ***'}"),
        (f'{{"access_token": "{CAME}", "day": 3}}', '{"access_token": "***", "day": 3}'),
        (f"{{'refresh_token':'{CAME}'}}", "{'refresh_token':'***'}"),
        (f'{{"password": "a\\"{CAME}", "x": "y"}}', '{"password": "***", "x": "y"}'),
        (f'"{{\\"token\\": \\"{CAME}\\", \\"a\\": 1}}"', '"{\\"token\\": \\"***\\", \\"a\\": 1}"'),
        (f'cut short: {{"api_key": "{CAME}', 'cut short: {"api_key": "***'),
        (f"X-Agent-Token: {CAME}\nHost: h", "X-Agent-Token: ***\nHost: h"),
        (f"apikey: {CAME}, next", "apikey: ***, next"),
        (f"session {_JWT} refused", "session *** refused"),
        (
            f"https://api.telegram.org/bot123456789:{CAME}/send",
            "https://api.telegram.org/bot***/send",
        ),
        (
            f"[(b'x-agent-token', b'{CAME}'), (b'host', b'h')]",
            "[(b'x-agent-token', b'***'), (b'host', b'h')]",
        ),
        (
            f"?X-Goog-Signature={CAME}&X-Goog-Credential={CAME}",
            "?X-Goog-Signature=***&X-Goog-Credential=***",
        ),
        (f"/x?authorization=Bearer%20{CAME}", "/x?authorization=Bearer%20***"),
        (
            f"X-Hub-Signature: {CAME}, X-Client-Secret: {CAME}",
            "X-Hub-Signature: ***, X-Client-Secret: ***",
        ),
        # Two patterns meet: the word after the header's name is not its whole value.
        (f"X-Agent-Token: Bearer {CAME}", "X-Agent-Token: *** ***"),
        (f"User(name='n', password='a \\'{CAME}', day=3)", "User(name='n', password=***, day=3)"),
        (f"Key (grant_token)=({CAME}) already exists.", "Key (grant_token)=*** already exists."),
        (
            f"{{'x_agent_token': '{CAME}'}} X-Agent-Token={CAME}&a=1",
            "{'x_agent_token': '***'} X-Agent-Token=***&a=1",
        ),
        (
            f"claim_token={CAME}&delivery_token={CAME}&enrollment_token={CAME}",
            "claim_token=***&delivery_token=***&enrollment_token=***",
        ),
        (
            f"current_password={CAME}&new_password={CAME}",
            "current_password=***&new_password=***",
        ),
        (f"x_client_secret: {CAME}", "x_client_secret: ***"),
        # What an operator needs stays.
        ('allowed: "x-agent-token", "x-tenant-id"', None),
        ('{"token": "", "day": "3"}', None),
        ("missing: 'token', 'password'", None),
        ("automatic run: field=f authorization=auth-0123456789abcdef", None),
        ("token: invalid audience, bearer token missing, basic irrigation", None),
        ('{"token_count": "12", "authorization": "auth-0123456789abcdef"}', None),
        ("X-Request-Id: 0123456789abcdef0123, Idempotency-Key: order-1", None),
        ("bot 12345 stopped, /bots/12345:run", None),
    ],
)
def test_a_secret_that_came_with_a_request_is_known_by_its_place(line, masked):
    assert process_secrets.redact_secrets(line) == (masked or line)


def test_a_named_value_is_masked_whatever_it_looks_like():
    given = {
        "X-Agent-Token": "abc",
        "x_api_key": "abc",
        "token": ["abc"],
        "access_token": b"abc",
        "in": [{"password": "abc"}],
    }
    kept = {
        "token_kind": "access",
        "tokens": 5,
        "token": None,
        "authorization": "auth-1",
        "day": "2026-12-30",
    }
    told = process_secrets.redact_values(given)
    assert told == {
        "X-Agent-Token": "***",
        "x_api_key": "***",
        "token": "***",
        "access_token": "***",
        "in": [{"password": "***"}],
    }
    assert process_secrets.redact_values(kept) == kept
    record = logging.LogRecord("a", logging.INFO, "f", 1, "m", (), None)
    record.__dict__.update(given, day="2026-12-30")
    line = json.loads(JSONFormatter("s").format(record))
    assert {name: line[name] for name in told if name != "access_token"} == {
        name: said for name, said in told.items() if name != "access_token"
    }
    assert line["day"] == "2026-12-30" and "abc" not in json.dumps(line)


@pytest.mark.parametrize(
    ("line", "masked"),
    [
        ("Authorization: Bearer {}", "Authorization: Bearer ***"),
        ("X-Agent-Token: {}", "X-Agent-Token: ***"),
        ("/k?token={}&a=1", "/k?token=***&a=1"),
        ("said {} here", "said *** here"),
    ],
)
@pytest.mark.parametrize("breaker", ["!", ",", ":", '"', " "])
def test_the_process_secret_is_masked_whole_where_a_pattern_stops_inside_it(
    monkeypatch, line, masked, breaker
):
    monkeypatch.setattr(process_secrets, "_known_secrets", None)
    secret = f"Qw3rtyUi0pAsdFghZZ{breaker}REMAINDER99"
    monkeypatch.setenv("AGENT_TOKEN", secret)
    # A secret that is an ordinary word must not hide the name another one is known by.
    monkeypatch.setenv("OLD_PASSWORD", "password")
    process_secrets.install_secret_redaction()
    assert process_secrets.redact_secrets(line.format(secret)) == masked
    assert CAME not in process_secrets.redact_secrets(f"password={CAME}")
    assert process_secrets.redact_secrets(f"?sig=front-password-{CAME}") == "?sig=***"


def _cost(text):
    """The least of five runs: another process can only add to a run, never take from it."""
    runs = []
    for _ in range(5):
        begun = time.process_time()
        process_secrets.redact_secrets(text)
        runs.append(time.process_time() - begun)
    return min(runs)


@pytest.mark.parametrize(
    "unit",
    [
        *("aB3", "a://", "://:", "a://b:", "eyJ", "eyJaaaaa-", "bearer ", "x-a-"),
        *('"token":"\\"', '"token":\'', "\\", '"x-', '"token"', "('x-a-token',", "token='", "x_a-"),
    ],
)
def test_a_long_text_without_spaces_costs_little(unit):
    """200 kB of base64 took about 18 s when each letter could start a URL.

    What is held is the growth, not the seconds, which are the machine's: four times the text costs
    about four times as much, and sixteen times where each letter reads the rest of the text again.
    """
    gc.collect()  # what earlier tests left behind is not the cost of this text
    short, long = (unit * (size // len(unit)) for size in (10_000, 40_000))
    long_cost = _cost(long)
    assert long_cost < 9 * _cost(short)
    assert long_cost < 0.4  # 0.02 s at most here


@pytest.mark.parametrize(
    "text",
    ["aB3" * 9_000, "a://" * 9_000, "://:" * 9_000, "a://b:" * 9_000]
    + ["eyJ" * 9_000, "eyJaaaaa-" * 9_000, "bearer " * 9_000, "x-a-" * 9_000],
    ids=lambda text: text[:9],
)
def test_a_long_text_that_holds_no_secret_is_left_as_it_is(text):
    assert process_secrets.redact_secrets(text) == text


def test_a_span_leaves_without_the_secrets_of_its_request(monkeypatch):
    from opentelemetry.exporter.otlp.proto.http import trace_exporter
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
    from opentelemetry.trace import Link

    exporter = InMemorySpanExporter()
    monkeypatch.setattr(trace_exporter, "OTLPSpanExporter", lambda *, endpoint: exporter)
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://collector:4318")
    monkeypatch.setenv("OTEL_TRACES_SAMPLER", "always_on")
    app = FastAPI()

    @app.get("/image")
    def image():
        raise RuntimeError(f"store refused http://store/x?signature={HEAD}")

    assert configure_tracing(app, "unit")
    client = TestClient(app, raise_server_exceptions=False)
    assert client.get(f"/image?token={TAIL}&day=2026-12-29").status_code == 500
    tracer = app.state.sahool_tracer_provider.get_tracer("unit")
    seen = tracer.start_span("seen")
    seen.end()
    links = [Link(seen.get_span_context(), {"url": f"/x?token={TAIL}", "all": (f"sig={HEAD}",)})]
    with pytest.raises(ValueError), tracer.start_as_current_span("job", links=links):
        raise ValueError(f"refused password={HEAD}")
    assert app.state.sahool_tracer_provider.force_flush()
    spans = exporter.get_finished_spans()
    told = "".join(span.to_json() for span in spans)
    assert HEAD not in told and TAIL not in told, told
    assert "day=2026-12-29" in told and "signature=***" in told and "GET /image" in told
    [job] = [span for span in spans if span.name == "job"]
    assert job.status.description == "ValueError: refused password=***"
    assert job.links[0].attributes["url"] == "/x?token=***"
    [server] = [span for span in spans if span.parent is None and span.name.startswith("GET")]
    assert server.resource.attributes["service.name"] == "unit"
    assert job.instrumentation_scope.name == "unit"
    assert server.end_time > server.start_time and server.status.status_code.name == "ERROR"


def _run(code, *argv, **env):
    said = subprocess.run(
        [sys.executable, "-c", code, *argv],
        cwd=ROOT,
        env={**os.environ, "PYTHONPATH": str(ROOT), **env},
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=120,
        check=False,
    )
    return said.returncode, said.stdout + said.stderr


BROKEN = f"redis://:{HEAD}/{TAIL}@127.0.0.1:1/0"


@pytest.mark.parametrize("where", ["main", "thread"])
def test_the_last_traceback_of_a_process_is_masked_too(where):
    code = """
import sys, threading, redis, os, shared
def work():
    redis.from_url(os.environ["REDIS_URL"]).ping()
if sys.argv[1] == "main":
    work()
thread = threading.Thread(target=work)
thread.start()
thread.join()
"""
    ended, out = _run(code, where, REDIS_URL=BROKEN)
    assert ended == (1 if where == "main" else 0)
    assert "Traceback" in out and "ValueError" in out and "***" in out, out
    assert HEAD not in out and TAIL not in out, out


def test_a_thread_that_ends_by_leaving_says_nothing():
    code = """
import sys, threading, shared
thread = threading.Thread(target=sys.exit, args=("left",))
thread.start()
thread.join()
"""
    assert _run(code) == (0, "")


@pytest.mark.parametrize(
    ("folder", "code"),
    [
        (
            "services/raster-service",
            "import cache_invalidation_worker as w; w.logger.error(w.os.environ['REDIS_URL'])",
        ),
        ("services/sahool-platform", "import api.platform_runtime"),
        (
            "services/scout-ingest-service",
            "import projection_worker as w; w.logger.error(w.os.environ['REDIS_URL'])",
        ),
    ],
)
def test_what_a_service_logs_while_it_is_imported_is_masked(folder, code):
    """The handlers are set later, by its main module or not at all."""
    path = os.pathsep.join([str(ROOT / folder), str(ROOT)])
    ended, out = _run(code, PYTHONPATH=path, REDIS_URL=BROKEN, SAHOOL_ENV="test")
    assert "***" in out, (ended, out)
    assert HEAD not in out and TAIL not in out, out


@pytest.mark.parametrize(
    ("tool", "said"),
    [
        ("migration_runner.py", ["--check"]),
        ("backfill.py", ["--verify-review"]),
        ("platform_sor_revoke.py", ["--check"]),
        ("decision_sor_role_certify.py", []),
    ],
)
def test_a_tool_of_the_deployment_masks_a_broken_address(tool, said):
    """Started by path, as the deployment script and CI do: nothing puts the root on its path."""
    url = f"postgresql://owner:{HEAD}/{TAIL}@127.0.0.1:1/db"
    names = [
        "DATABASE_URL",
        "DECISION_DATABASE_URL",
        "DECISION_SOR_ADMIN_DATABASE_URL",
        "DECISION_SOR_AUDIT_DATABASE_URL",
        "DECISION_SOR_SERVICE_URL",
    ]
    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    ended = subprocess.run(
        [sys.executable, str(ROOT / "services" / "decision-service" / tool), *said],
        env={**env, **dict.fromkeys(names, url), "DECISION_SOR_PLATFORM_ROLE": "sahool_app"},
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
        check=False,
    )
    out = ended.stdout + ended.stderr
    assert ended.returncode != 0 and "***" in out, out
    assert HEAD not in out and TAIL not in out, out


def test_the_mcp_image_masks_too(tmp_path):
    """It lays its own ``shared`` over the root's, whose ``__init__`` is then gone."""
    for source in ("shared", "services/mcp_servers/shared"):
        shutil.copytree(
            ROOT / source,
            tmp_path / "shared",
            dirs_exist_ok=True,
            ignore=shutil.ignore_patterns("__pycache__"),
        )
    code = "import logging, os, shared; logging.error(os.environ['REDIS_URL'])"
    ended, out = _run(code, PYTHONPATH=str(tmp_path), REDIS_URL=BROKEN)
    assert ended == 0 and "redis://***@127.0.0.1" in out, out


def test_a_stack_and_a_secret_that_holds_another_are_masked_whole(monkeypatch):
    monkeypatch.setattr(process_secrets, "_known_secrets", None)
    monkeypatch.setenv("NATS_TOKEN", HEAD + "-one")
    monkeypatch.setenv("REDIS_TOKEN", HEAD + "-one-and-more")
    process_secrets.install_secret_redaction()
    record = logging.getLogger("x").makeRecord(
        "x",
        logging.INFO,
        "f.py",
        1,
        "used %s",
        (HEAD + "-one-and-more",),
        None,
        sinfo=HEAD + "-one",
    )
    assert record.getMessage() == "used ***" and record.stack_info == "***"


def test_an_access_line_loses_the_secret_of_its_query():
    from uvicorn.logging import AccessFormatter

    record = logging.getLogger("uvicorn.access").makeRecord(
        "uvicorn.access",
        logging.INFO,
        "f.py",
        1,
        '%s - "%s %s HTTP/%s" %d',
        ("127.0.0.1:1", "GET", f"/ws?token={TAIL}&day=1", "1.1", 200),
        None,
    )
    line = AccessFormatter('%(client_addr)s "%(request_line)s" %(status_code)s').format(record)
    assert TAIL not in line and "token=***&day=1" in line and "200" in line


#: Images without the repository's ``shared`` folder: nothing here masks what they log.
NOT_COVERED = {
    "services/model-registry-adapter",
}


def test_every_image_carries_what_masks_its_secrets():
    bare = set()
    images = [
        p for top in ("services", "agents", "bots") for p in ROOT.glob(f"{top}/*/Dockerfile*")
    ]
    assert len(images) > 30
    for image in images:
        text = image.read_text(encoding="utf-8")
        whole = re.search(r"^COPY shared/? ", text, re.M)
        alone = "COPY shared/__init__.py " in text and "COPY shared/process_secrets.py " in text
        if not (whole or alone):
            bare.add(image.parent.relative_to(ROOT).as_posix())
    assert bare == NOT_COVERED
    for package in ("shared", "services/mcp_servers/shared"):  # one is laid over the other
        init = (ROOT / package / "__init__.py").read_text(encoding="utf-8")
        assert "from shared import process_secrets" in init


def test_every_process_imports_what_masks_its_secrets():
    """Itself, or through a module beside it. Without it the process logs as if nothing were here."""
    found, without = 0, set()
    for entry in sorted(
        (
            *ROOT.glob("services/**/*.py"),
            *ROOT.glob("agents/notification/*.py"),
            *ROOT.glob("bots/telegram/*.py"),
        )
    ):
        name = entry.relative_to(ROOT).as_posix()
        if not re.search(r"/(main|seed|agent|\w+_main|(\w+_)?workers?|\w+_server)\.py$", name):
            continue
        if entry.name.startswith("test_") or {"routers", "tests"} & set(entry.parts):
            continue
        if "/".join(name.split("/")[:2]) in NOT_COVERED:
            continue
        found += 1
        text = entry.read_text(encoding="utf-8")
        beside = [
            entry.parent / f"{m}.py" for m in re.findall(r"^(?:from|import) (\w+)", text, re.M)
        ]
        texts = [text, *(p.read_text(encoding="utf-8") for p in beside if p.is_file())]
        if not any(re.search(r"^\s*(?:from|import) shared\b", one, re.M) for one in texts):
            without.add(name)
    assert found > 35
    assert without == set()


def test_a_source_line_that_opens_no_value_does_not_hide_the_rest_of_the_traceback():
    said = (
        '    raise ValueError("refused token=" + kind)\n'
        "ValueError: field 7 is not irrigated\n"
        '  File "runner.py", line 3\n'
    )
    written = process_secrets.redact_secrets(said)
    assert "ValueError: field 7 is not irrigated\n" in written and 'File "runner.py"' in written
    assert process_secrets.redact_secrets("password='abc def'\nnext") == "password=***\nnext"
