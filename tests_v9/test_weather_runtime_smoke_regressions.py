"""Exercise the real smoke CLI against local HTTP responses, with no provider I/O."""

from __future__ import annotations

import json
import threading
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from scripts import weather_runtime_smoke as smoke

pytestmark = pytest.mark.unit
TOKEN = "local-weather-test-token-not-a-deployed-secret"


@contextmanager
def local_http(respond):
    requests = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            headers = dict(self.headers)
            requests.append((self.path, headers))
            status, body, extra = respond(self.path, headers)
            data = json.dumps(body).encode() if not isinstance(body, bytes) else body
            self.send_response(status)
            self.send_header("Content-Length", str(len(data)))
            for name, value in extra.items():
                self.send_header(name, value)
            self.end_headers()
            try:
                self.wfile.write(data)
            except (BrokenPipeError, ConnectionResetError):
                pass

        def log_message(self, *_args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}", requests
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def selected(path):
    return next(p for p in smoke._default_probes(True) if p.path == path)


def output(capsys):
    captured = capsys.readouterr()
    assert TOKEN not in captured.out + captured.err
    return json.loads(captured.out)


@pytest.mark.parametrize(
    ("path", "body"),
    [
        ("/api/v1/weather/runtime-contract", {"status": "ok", "frontend_contract": {}}),
        ("/api/v1/weather/env-doctor", {"status": "ok", "checks": {"local": True}}),
        ("/api/v1/weather/metrics.prom", b'sahool_weather_cache_items{state="total"} 0\n'),
    ],
)
def test_protected_probes_use_the_environment_token(monkeypatch, capsys, path, body):
    monkeypatch.setenv("SAHOOL_AGENT_TOKEN", TOKEN)

    def respond(_path, headers):
        if headers.get("X-Agent-Token") != TOKEN:
            return 403, {"detail": "service token required"}, {}
        return 200, body, {}

    with local_http(respond) as (base, _requests):
        assert smoke.run(base, [selected(path)]) == 0
    assert output(capsys)["ok"] is True


def test_public_probe_does_not_receive_the_service_token(monkeypatch, capsys):
    monkeypatch.setenv("SAHOOL_AGENT_TOKEN", TOKEN)
    with local_http(lambda *_: (200, {"status": "ok", "checks": {}}, {})) as (base, seen):
        assert smoke.run(base, [selected("/api/v1/weather/self-test")]) == 0
    assert seen[0][1].get("X-Agent-Token") is None
    assert output(capsys)["ok"] is True


@pytest.mark.parametrize(
    ("backend", "entries", "local_entries"), [("memory", 0, 0), ("redis", None, 3)]
)
def test_cache_stats_accepts_the_owned_service_schema(capsys, backend, entries, local_entries):
    body = {
        "backend": backend,
        "ttl_s": 600,
        "stale_ttl_s": 3600,
        "redis_configured": backend == "redis",
        "entries": entries,
        "local_entries": local_entries,
        "local_max_entries": 2048,
        "local_expired_evictions": 0,
        "local_size_evictions": 0,
    }
    with local_http(lambda *_: (200, body, {})) as (base, _seen):
        assert smoke.run(base, [selected("/api/v1/weather/tile-cache/stats")]) == 0
    assert output(capsys)["ok"] is True


@pytest.mark.parametrize(
    "body",
    [
        b"items entries local_entries",
        [{"backend": "memory", "items": 0, "entries": 0, "local_entries": 0}],
        {"backend": "memory", "items": 0, "local_entries": 0},
        {"backend": "memory", "items": 0, "entries": None, "local_entries": 0},
        {"backend": "memory", "items": 0, "entries": False, "local_entries": 0},
        {"backend": "memory", "items": 0, "entries": -1, "local_entries": 0},
        {"backend": "redis", "items": 0, "entries": None, "local_entries": "0"},
        {"backend": "unavailable", "items": 0, "entries": 0, "local_entries": 0},
    ],
)
def test_cache_stats_rejects_keyword_only_or_malformed_responses(capsys, body):
    with local_http(lambda *_: (200, body, {})) as (base, _seen):
        assert smoke.run(base, [selected("/api/v1/weather/tile-cache/stats")]) == 1
    assert output(capsys)["ok"] is False


def test_error_response_never_echoes_a_service_token(monkeypatch, capsys):
    monkeypatch.setenv("SAHOOL_AGENT_TOKEN", TOKEN)
    with local_http(lambda *_: (502, {"detail": TOKEN}, {})) as (base, _seen):
        assert smoke.run(base, [selected("/api/v1/weather/runtime-contract")]) == 1
    assert output(capsys)["ok"] is False


@pytest.mark.parametrize("redirect_status", [301, 302, 303, 307, 308])
def test_redirects_are_not_followed_or_given_credentials(monkeypatch, capsys, redirect_status):
    monkeypatch.setenv("SAHOOL_AGENT_TOKEN", TOKEN)
    with local_http(lambda *_: (200, {"status": "ok", "frontend_contract": {}}, {})) as (
        other,
        leaked,
    ):
        with local_http(lambda *_: (redirect_status, b"", {"Location": other + "/sink"})) as (
            base,
            _seen,
        ):
            assert smoke.run(base, [selected("/api/v1/weather/runtime-contract")]) == 1
        assert leaked == []
    assert output(capsys)["ok"] is False


@pytest.mark.parametrize("suffix", ["credentials", "query", "fragment"])
def test_base_url_rejects_embedded_secrets_without_printing_them(capsys, suffix):
    with local_http(lambda *_: (200, {"status": "ok", "checks": {}}, {})) as (base, seen):
        bad = {
            "credentials": base.replace("http://", "http://user:" + TOKEN + "@"),
            "query": base + "?token=" + TOKEN,
            "fragment": base + "#" + TOKEN,
        }[suffix]
        assert smoke.run(bad, [selected("/api/v1/weather/self-test")]) == 1
        assert seen == []
    assert output(capsys)["ok"] is False


@pytest.mark.parametrize("status", [200, 503])
def test_degraded_readiness_is_not_deployment_acceptance(capsys, status):
    body = {
        "service": "weather-engine",
        "status": "degraded",
        "degraded_reasons": ["local_checks_failed"],
    }
    with local_http(lambda *_: (status, body, {})) as (base, _seen):
        assert smoke.run(base, [selected("/api/v1/weather/readyz")]) == 1
    assert output(capsys)["ok"] is False


def test_optional_external_refusal_is_explicitly_not_provider_success(capsys):
    probe = next(p for p in smoke._default_probes(True) if "/tile-data/" in p.path)
    with local_http(lambda *_: (502, {"detail": "provider unavailable"}, {})) as (base, _seen):
        assert smoke.run(base, [probe]) == 0
    item = output(capsys)["results"][0]
    assert item["outcome"] == "allowed_operational_refusal"
    assert item["provider_success"] is False


def test_oversized_response_is_rejected_without_a_preview(capsys):
    with local_http(lambda *_: (200, b"checks" + b"x" * 2_000_000, {})) as (base, _seen):
        assert smoke.run(base, [selected("/api/v1/weather/self-test")]) == 1
    item = output(capsys)["results"][0]
    assert "body_preview" not in item


def test_missing_token_stops_the_default_plan_before_any_request(monkeypatch, capsys):
    monkeypatch.delenv("SAHOOL_AGENT_TOKEN", raising=False)
    with local_http(lambda *_: (200, {}, {})) as (base, seen):
        assert smoke.run(base, smoke._default_probes()) == 1
        assert seen == [], "missing service credentials must fail before any network I/O"
    assert output(capsys)["error"] == "service_token_missing_or_invalid"


@pytest.mark.parametrize(
    ("path", "body"),
    [
        ("/api/v1/weather/readyz", {"service": "different-service", "status": "ready"}),
        ("/api/v1/weather/self-test", {"status": "ok", "checks": None}),
        ("/api/v1/weather/runtime-smoke-plan", {"status": "ok", "critical_endpoints": "broken"}),
        ("/api/v1/weather/layers", {"observability_endpoints": [], "tile_interpolation": {}}),
        ("/api/v1/weather/observability", {"metrics": {"requests": "broken"}}),
    ],
)
def test_malformed_control_fields_do_not_pass_by_name(capsys, path, body):
    with local_http(lambda *_: (200, body, {})) as (base, _seen):
        assert smoke.run(base, [selected(path)]) == 1
    assert output(capsys)["ok"] is False


def test_unavailable_server_reports_a_safe_connection_code(capsys):
    with local_http(lambda *_: (200, {}, {})) as (base, _seen):
        pass
    assert smoke.run(base, [selected("/api/v1/weather/self-test")]) == 1
    item = output(capsys)["results"][0]
    assert item["error"] == "connection_failed"
    assert "body_preview" not in item


# Hospital review of #1772: four weakenings of the smoke CLI that no case above caught.


def test_an_oversized_response_is_named_response_too_large(capsys):
    json_body = body = b'{"status": "ok"}' + b" " * (smoke.MAX_RESPONSE_BYTES + 1)
    probe = smoke.Probe("/probe", expected=(200,))
    with local_http(lambda *_: (200, json_body, {})) as (base, _seen):
        assert smoke.run(base, [probe]) == 1
    item = output(capsys)["results"][0]
    assert item["error"] == "response_too_large" and len(body) > smoke.MAX_RESPONSE_BYTES


def test_a_status_outside_the_expected_set_fails_even_with_a_valid_body(capsys):
    probe = smoke.Probe("/probe", expected=(200,))
    with local_http(lambda *_: (203, {"status": "ok"}, {})) as (base, _seen):
        assert smoke.run(base, [probe]) == 1
    item = output(capsys)["results"][0]
    assert item["error"] == "unexpected_http_status" and item["outcome"] == "failed"


def test_only_an_external_probe_may_pass_as_an_operational_refusal(capsys):
    internal = smoke.Probe("/probe", expected=(200, 429), json_fields=("status",))
    with local_http(lambda *_: (429, b"not json", {})) as (base, _seen):
        assert smoke.run(base, [internal]) == 1
    item = output(capsys)["results"][0]
    assert item["outcome"] == "failed" and "provider_success" not in item


def test_an_unexpected_exception_is_reported_without_its_message(monkeypatch, capsys):
    def explode(_base, _probe):
        raise RuntimeError("internal-detail-that-must-not-leak")

    monkeypatch.setattr(smoke, "_fetch", explode)
    assert smoke.run("http://127.0.0.1:9", [smoke.Probe("/probe", expected=(200,))]) == 1
    captured = capsys.readouterr().out
    item = json.loads(captured)["results"][0]
    assert item["error"] == "request_failed" and item["error_type"] == "RuntimeError"
    assert "internal-detail-that-must-not-leak" not in captured


def test_operator_probe_modes_and_receipt_scope(monkeypatch, capsys):
    import sys

    calls = []

    def reply(path, headers):
        calls.append((path, headers.get("X-Agent-Token")))
        if path.endswith("wind-source-selftest"):
            return 200, {"status": "ok", "resolved": {"wind_direction_10m_deg": 0}}, {}
        return 200, {"effective_backend": "memory", "memory_items": 0, "memory_buckets": 0}, {}

    monkeypatch.setenv("SAHOOL_AGENT_TOKEN", TOKEN)
    with local_http(reply) as (base, _):
        for operation in ("--inspect-backends", "--wind-source"):
            monkeypatch.setattr(sys, "argv", ["smoke", "--base-url", base, operation])
            assert smoke.main() == 0
    assert [x[1] for x in calls] == [None, None, TOKEN]
    assert TOKEN not in capsys.readouterr().out
    assert smoke._body_error(
        smoke._wind_source(), '{"status":"ok","resolved":{"wind_direction_10m_deg":true}}'
    )
    assert smoke._body_error(smoke._expired_tiles(), '{"removed":1,"affects_redis":true}')


def test_operator_pruning_does_not_run_in_default_checks(monkeypatch):
    import sys

    assert all(p.method == "GET" for p in smoke._default_probes(True))
    monkeypatch.setattr(
        sys, "argv", ["smoke", "--base-url", "http://example.test", "--prune-expired"]
    )
    with pytest.raises(SystemExit):
        smoke.main()
