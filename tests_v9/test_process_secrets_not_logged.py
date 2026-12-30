"""No process writes the secrets it was given: not in its log, not in a traceback, not in a span.

A password holding ``/``, ``#`` or ``?`` breaks the connection URL, and the client library then
quotes a piece of the password in its error. The real libraries raise the errors here.
"""

from __future__ import annotations

import gc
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


def test_a_long_text_without_spaces_costs_little():
    """200 kB of base64 took about 18 s when each letter could start a URL."""
    gc.collect()  # what earlier tests left behind is not the cost of this text
    begun = time.process_time()
    for text in ("aB3" * 66_000, "a://" * 20_000, "://:" * 50_000, "a://b:" * 33_000):
        assert process_secrets.redact_secrets(text) == text
    assert time.process_time() - begun < 1  # 0.1 s here; ``://:`` alone took 1.1 s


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
