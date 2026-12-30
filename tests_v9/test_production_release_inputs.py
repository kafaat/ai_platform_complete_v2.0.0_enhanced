from __future__ import annotations

import io
import json
import subprocess
import sys
import tarfile

import pytest
import yaml

from scripts.ci import collect_runtime_evidence as observe
from scripts.deploy import production_release as release

pytestmark = pytest.mark.unit
SHA = "ab" * 20
DIGEST = "cd" * 32


def spec():
    chart = yaml.safe_load((release.CHART / "values.yaml").read_text(encoding="utf-8"))
    images = {k: v["image"] for k, v in chart["workloads"].items() if v["enabled"]}
    images.update(gateway=chart["gateway"]["image"], migration=chart["jobs"]["migration"]["image"])
    pins = {k: "ghcr.io/kafaat/" + k + "@sha256:" + DIGEST for k in images}
    pins["migration"] = "ghcr.io/kafaat/sahool-migrate@sha256:" + DIGEST
    pins["gateway"] = release.gateway_image()
    return dict(
        commit=SHA,
        images=pins,
        migration="verify",
        host="farm.company.ye",
        specialtyEnforce=True,
        farmScopeEnforce=True,
        OPEN_METEO_FORECAST_URL="https://customer-api.open-meteo.com/v1/forecast",
        OPEN_METEO_ARCHIVE_URL="https://customer-archive-api.open-meteo.com/v1/archive",
        weatherSecret="weather-key",
    )


@pytest.mark.parametrize(
    "change",
    [
        {"host": "app.sahool.example.invalid"},
        {"host": "localhost"},
        {"host": "foo.example.com"},
        {"migration": True},
        {"farmScopeEnforce": False},
        {"specialtyEnforce": "true"},
        {"weatherSecret": ""},
        {"commit": "ed" * 20},
        {"images": {}},
        {"OPEN_METEO_FORECAST_URL": "https://api.open-meteo.com/v1/forecast"},
        {"OPEN_METEO_ARCHIVE_URL": "http://farm.company.ye/v1/archive"},
    ],
)
def test_release_rejects_unsafe_defaults(change):
    with pytest.raises((ValueError, RuntimeError)):
        release.release_values(spec() | change, SHA)


def test_pin_is_required():
    data = spec()
    data["images"]["migration"] = data["images"]["migration"].split("@")[0]
    with pytest.raises(ValueError):
        release.release_values(data, SHA)


def test_production_values():
    for mode in ("verify", "apply"):
        result = release.release_values(spec() | {"migration": mode}, SHA)
        assert result["jobs"]["migration"]["apply"] is (mode == "apply")
        assert result["jobs"]["migration"]["requireComplete"] is True
        assert result["global"]["secretRefs"]["openMeteoKey"] == "weather-key"
        for name in ("sahool-platform", "sahool-weather-service"):
            service = result["workloads"][name]
            assert service["secretEnv"]["OPEN_METEO_API_KEY"] == "openMeteoKey"
            assert service["env"]["OPEN_METEO_COMMERCIAL_MODE"] == "true"


def test_attestation_failure_precedes_read(monkeypatch, tmp_path):
    pack = tmp_path / "not-a-pack"
    pack.write_bytes(b"broken")

    def refuse(cmd, check):
        assert cmd[-1] == SHA and "--source-digest" in cmd and "--signer-workflow" in cmd
        assert check
        raise subprocess.CalledProcessError(1, cmd)

    monkeypatch.setattr(subprocess, "run", refuse)
    with pytest.raises(subprocess.CalledProcessError):
        release.verify_pack(pack, SHA)


def test_pending_evidence_is_never_accepted(monkeypatch, tmp_path):
    pack = tmp_path / "pending.tar.gz"
    with tarfile.open(pack, "w:gz") as tf:
        for item in release.evidence.BLOCKERS:
            data = json.dumps({"status": "pending"}).encode()
            info = tarfile.TarInfo("evidence/" + item["required_file"])
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))
    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: None)
    with pytest.raises(ValueError, match="unverified"):
        release.verify_pack(pack, SHA)


def test_model_evidence_requires_all_approved_weights():
    cap = dict(active=True, sha256_verified=True, actual_sha256=DIGEST, expected_sha256=DIGEST)
    edge = dict(
        production_required=True,
        agent_token_configured=True,
        all_required_models_active=True,
        readiness_mode="strict",
        capabilities=dict(pest_detect=cap, yield_estimate=cap),
    )
    sam = dict(
        model_loaded=True,
        artifact_digest_verified=True,
        load_error_present=False,
        artifact_digest=DIGEST,
    )
    pins = dict(pest_detect=DIGEST, yield_estimate=DIGEST, sam2=DIGEST)
    assert observe.models(edge, sam, pins)["artifacts"] == pins
    for override in (
        {"model_loaded": False},
        {"artifact_digest": "12" * 32},
        {"load_error_present": True},
    ):
        with pytest.raises(ValueError):
            observe.models(edge, sam | override, pins)
    with pytest.raises(ValueError):
        observe.models(edge | {"production_required": False}, sam, pins)


@pytest.mark.parametrize("key", ["gateway", "sahool-auth", "migration"])
def test_unrelated_registry_is_rejected(key):
    data = spec()
    data["images"][key] = "other.invalid/" + data["images"][key]
    with pytest.raises(ValueError):
        release.release_values(data, SHA)


WEATHER_BUILD = "gha-image-12345-2-weather-service"
WEATHER_INVOCATION = f"https://github.com/{release.REPO}/actions/runs/12345/attempts/2"


def _attestation(invocation):
    return {"verificationResult": {"signature": {"certificate": {"runInvocationURI": invocation}}}}


def test_verify_images_binds_each_digest_and_predicate_to_commit(monkeypatch):
    data = spec()
    values = release.release_values(data, SHA)
    seen = []

    def verify(cmd, check, stdout, encoding):
        assert check
        assert cmd[:3] == ["gh", "attestation", "verify"]
        assert cmd[-2:] == ["--source-digest", SHA]
        assert cmd[cmd.index("--signer-workflow") + 1] == f"{release.REPO}/{release.IMAGE_WORKFLOW}"
        assert cmd[cmd.index("--format") + 1] == "json"
        assert stdout == subprocess.PIPE and encoding == "utf-8"
        seen.append((cmd[3], cmd[cmd.index("--predicate-type") + 1]))
        verified = [_attestation("other"), _attestation(WEATHER_INVOCATION)]
        return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(verified))

    monkeypatch.setattr(subprocess, "run", verify)
    release.verify_images(values, SHA, WEATHER_BUILD)
    assert len(seen) == 24
    assert set(seen) == {
        ("oci://" + digest, predicate)
        for key, digest in data["images"].items()
        if key != "gateway"
        for predicate in ("https://slsa.dev/provenance/v1", "https://cyclonedx.org/bom")
    }


def test_builder_produces_helm_pins_and_separate_compose_manifest(tmp_path):
    # upload-artifact preserves directories under their common ancestor.
    jobs = yaml.safe_load((release.ROOT / release.IMAGE_WORKFLOW).read_text(encoding="utf-8"))[
        "jobs"
    ]
    matrix = jobs["build-and-attest"]["strategy"]["matrix"]["include"]
    steps = jobs["publish-manifest"]["steps"]
    fragments = tmp_path / steps[0]["with"]["path"] / "image-manifest-fragments"
    fragments.mkdir(parents=True)
    for row in matrix:
        assert (release.ROOT / row["dockerfile"]).is_file()
        service = row["service"]
        image = "ghcr.io/kafaat/" + row["image_name"] + "@sha256:" + DIGEST
        (fragments / f"{service}.json").write_text(
            json.dumps(dict(service=service, source_sha=SHA, image=image)), encoding="utf-8"
        )
    env = dict(
        SOURCE_SHA=SHA,
        GITHUB_REPOSITORY=release.REPO,
        GITHUB_REF="refs/heads/main",
        GITHUB_RUN_ID="1",
    )
    import os

    subprocess.run(["bash", "-ec", steps[1]["run"]], cwd=tmp_path, env=os.environ | env, check=True)
    pins = json.loads((tmp_path / "helm-images.json").read_text(encoding="utf-8"))
    assert pins | {"gateway": release.gateway_image()} == spec()["images"]
    compose = json.loads((tmp_path / "runtime-image-manifest.json").read_text(encoding="utf-8"))
    from scripts.ci.prepare_attested_runtime_images import BUILDER_SERVICES

    assert set(compose["images"]) == BUILDER_SERVICES


def test_every_compose_startup_path_waits_for_preflight():
    # A standalone dependency (including an init container) can start even when
    # its consumer is gated. Check the merged startup graph from its roots.
    base = yaml.safe_load((release.ROOT / "docker-compose.v9.yml").read_text(encoding="utf-8"))[
        "services"
    ]
    production = yaml.safe_load(
        (release.ROOT / "docker-compose.production.yml").read_text(encoding="utf-8")
    )["services"]
    gate = "production-preflight"
    assert not production[gate].get("depends_on")
    waiting = set(base)
    checked = {gate}
    while waiting:
        ready = set()
        for name in waiting:
            deps = {}
            for source in (base, production):
                entries = source.get(name, {}).get("depends_on", {})
                deps.update(entries if isinstance(entries, dict) else dict.fromkeys(entries))
            if gate in deps:
                assert deps[gate]["condition"] == "service_completed_successfully"
                assert deps[gate].get("required", True)
            if deps and set(deps) <= checked:
                ready.add(name)
        assert ready, sorted(waiting)
        waiting -= ready
        checked.update(ready)


@pytest.fixture
def redis_report(monkeypatch):
    monkeypatch.setenv("WEATHER_REDIS_INTEGRATION_URL", "rediss://cache.invalid/0")
    cache = {"backend": "redis", "redis_configured": True, "roundtrip_verified": True}
    monkeypatch.setattr(
        observe,
        "ready",
        lambda service, variable: {"cache": cache, "runtime_identity": identity(service)},
    )

    def install(status="", name="test_weather_cache_live_redis_roundtrip"):
        def run(cmd, **kwargs):
            assert cmd[4].endswith("::test_weather_cache_live_redis_roundtrip")
            dsn = kwargs["env"]["WEATHER_REDIS_INTEGRATION_URL"]
            assert "ssl_cert_reqs=required" in dsn
            assert "ssl_check_hostname=true" in dsn
            report = observe.Path(cmd[-1].removeprefix("--junitxml="))
            report.write_text(
                f'<testsuites><testsuite><testcase name="{name}">{status}</testcase></testsuite></testsuites>',
                encoding="utf-8",
            )
            return subprocess.CompletedProcess(cmd, 0)

        monkeypatch.setattr(observe.subprocess, "run", run)
        return cache

    return install


def test_redis_evidence_accepts_verified_roundtrip(redis_report):
    redis_report()
    result = observe.redis_fields()
    assert result["redis_url_kind"] == "rediss"
    assert result["readyz_cache_backend"] == "redis"
    assert "cache.invalid" not in json.dumps(result)


def test_redis_evidence_rejects_plaintext(monkeypatch, redis_report):
    redis_report()
    monkeypatch.setenv("WEATHER_REDIS_INTEGRATION_URL", "redis://cache.invalid/0")
    with pytest.raises(ValueError, match="TLS"):
        observe.redis_fields()


@pytest.mark.parametrize("tag", ["skipped", "failure", "error"])
def test_redis_evidence_rejects_incomplete_roundtrip(redis_report, tag):
    redis_report(f"<{tag}/>")
    with pytest.raises(ValueError, match="exactly one passing"):
        observe.redis_fields()


@pytest.mark.parametrize(
    "change",
    [
        {"backend": "memory"},
        {"redis_configured": False},
        {"redis_error": True},
        {"roundtrip_verified": False},
    ],
)
def test_redis_evidence_rejects_degraded_cache(redis_report, change):
    redis_report().update(change)
    with pytest.raises(ValueError, match="cache is not ready"):
        observe.redis_fields()


@pytest.mark.parametrize(
    "option",
    [
        "ssl_cert_reqs=none",
        "ssl_check_hostname=false",
        "ssl_cert_reqs=required&ssl_cert_reqs=optional",
    ],
)
def test_redis_evidence_rejects_disabled_tls_checks(monkeypatch, redis_report, option):
    redis_report()
    monkeypatch.setenv("WEATHER_REDIS_INTEGRATION_URL", f"rediss://cache.invalid/0?{option}")
    with pytest.raises(ValueError, match="verification"):
        observe.redis_fields()


def test_redis_evidence_rejects_unrelated_passing_test(redis_report):
    redis_report(name="test_different_case")
    with pytest.raises(ValueError, match="identity"):
        observe.redis_fields()


def identity(service):
    return dict(
        service=service, git_sha=SHA, build_id="gha-1", metadata_source="immutable-image-file"
    )


@pytest.mark.parametrize("service", ["weather-service", "sam2-inference", "edge-inference"])
def test_observer_binds_this_replica_to_this_commit(monkeypatch, service):
    monkeypatch.setenv("GITHUB_SHA", SHA)
    monkeypatch.setenv("SERVICE_URL", "https://example.invalid/readyz")
    data = {"status": "ready", "service": service}
    monkeypatch.setattr(
        observe.httpx,
        "get",
        lambda *a, **k: observe.httpx.Response(
            200, json=data, request=observe.httpx.Request("GET", a[0])
        ),
    )
    for invalid in (None, identity(service) | {"git_sha": "de" * 20}, identity("other")):
        data["runtime_identity"] = invalid
        with pytest.raises(ValueError, match="runtime identity"):
            observe.ready(service, "SERVICE_URL")
    data["runtime_identity"] = identity(service)
    assert observe.ready(service, "SERVICE_URL")["runtime_identity"] == identity(service)


def test_release_rechecks_observed_model_replicas():
    name = "model_provisioning_summary.json"
    values = {s: identity(s) for s in ("edge-inference", "sam2-inference")}
    row = {"commit": SHA, "runtime_identities": values}
    release.check_record(name, row, SHA)
    values["edge-inference"]["git_sha"] = "de" * 20
    with pytest.raises(ValueError, match="runtime identity"):
        release.check_record(name, row, SHA)
    del values["edge-inference"]
    with pytest.raises(ValueError, match="incomplete"):
        release.check_record(name, row, SHA)


def test_production_compose_inspects_without_implicitly_applying():
    path = release.ROOT / "docker-compose.production.yml"
    env = yaml.safe_load(path.read_text(encoding="utf-8"))["services"]["sahool-migrate"][
        "environment"
    ]
    assert env["SAHOOL_MIGRATE_APPLY"] == "0"
    assert env["SAHOOL_REQUIRE_COMPLETE_SCHEMA"] == "1"


@pytest.mark.parametrize(
    ("status", "backend", "error", "healthy"),
    [
        ("ready", "redis", None, True),
        # Open-Meteo is down. The gateway waits for this check, so it must still start.
        ("degraded", "redis", None, True),
        ("degraded", "redis", "ConnectionError", False),
        ("degraded", "memory", None, False),
    ],
)
def test_the_weather_health_check_asks_for_redis_not_for_open_meteo(
    status, backend, error, healthy
):
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer

    compose = yaml.safe_load(
        (release.ROOT / "docker-compose.production.yml").read_text(encoding="utf-8")
    )
    weather = compose["services"]["sahool-weather-service"]
    # Without it /readyz never asks Redis, and a dead one would look healthy.
    assert weather["environment"]["WEATHER_REDIS_REQUIRED"] == "1"
    command = weather["healthcheck"]["test"]
    assert command[:3] == ["CMD", "python", "-c"]
    cache = {"backend": backend} | ({"redis_error": error} if error else {})

    class Ready(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200 if self.path == "/readyz" else 404)
            self.end_headers()
            self.wfile.write(json.dumps({"status": status, "cache": cache}).encode())

        def log_message(self, *args):
            pass

    with HTTPServer(("127.0.0.1", 0), Ready) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            assert "127.0.0.1:8000" in command[3]
            code = command[3].replace("127.0.0.1:8000", f"127.0.0.1:{server.server_port}")
            result = subprocess.run([sys.executable, "-I", "-c", code], timeout=30)
        finally:
            server.shutdown()
    assert (result.returncode == 0) is healthy


@pytest.mark.parametrize(
    "mismatch", ["run", "attempt", "repository", "sbom", "missing", "predicate"]
)
def test_same_source_cannot_substitute_a_different_weather_build(monkeypatch, mismatch):
    values = release.release_values(spec(), SHA)
    weather = "oci://" + values["workloads"]["sahool-weather-service"]["image"]

    def checked(cmd, **kwargs):
        rows = [_attestation(WEATHER_INVOCATION)]
        if cmd[3] == weather:
            wrong = {
                "run": WEATHER_INVOCATION.replace("/12345/", "/12346/"),
                "attempt": WEATHER_INVOCATION[:-1] + "1",
                "repository": WEATHER_INVOCATION.replace("/kafaat/", "/elsewhere/"),
                "sbom": "unrelated" if "https://cyclonedx.org/bom" in cmd else WEATHER_INVOCATION,
            }
            rows = [_attestation(wrong.get(mismatch, None))]
            if mismatch == "missing":
                rows = []
            if mismatch == "predicate":
                rows = [
                    {
                        "verificationResult": {
                            "statement": {"predicate": {"runInvocationURI": WEATHER_INVOCATION}}
                        }
                    }
                ]
        return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(rows))

    monkeypatch.setattr(subprocess, "run", checked)
    with pytest.raises(ValueError, match="measured build"):
        release.verify_images(values, SHA, WEATHER_BUILD)


@pytest.mark.parametrize(
    "build", ["local-1", "gha-image-12345-0-weather-service", "gha-image-12345-2-sam2-inference"]
)
def test_weather_build_requires_the_image_workflow(build):
    with pytest.raises(ValueError, match="weather build"):
        release.verify_images(release.release_values(spec(), SHA), SHA, build)


def test_build_id_comes_from_the_signed_weather_record(monkeypatch, tmp_path):
    pack = tmp_path / "verified.tar.gz"
    with tarfile.open(pack, "w:gz") as archive:
        records = {b["required_file"] for b in release.evidence.BLOCKERS}
        for name in sorted(records | {release.evidence.MANIFEST.name}):
            row = dict(
                status="verified",
                commit=SHA,
                repository=release.REPO,
                workflow="Production Certification Blockers",
            )
            if name == "redis_live_test_summary.json":
                row["runtime_identities"] = {
                    "weather-service": identity("weather-service") | {"build_id": WEATHER_BUILD}
                }
            if name == "model_provisioning_summary.json":
                row["runtime_identities"] = {
                    k: identity(k) for k in ("edge-inference", "sam2-inference")
                }
            data = json.dumps(row).encode()
            info = tarfile.TarInfo("evidence/" + name)
            info.size = len(data)
            archive.addfile(info, io.BytesIO(data))
    monkeypatch.setattr(subprocess, "run", lambda *args, **kwargs: None)
    monkeypatch.setattr(release.evidence, "check_files", lambda: None)
    assert release.verify_pack(pack, SHA) == WEATHER_BUILD


@pytest.mark.parametrize("missing", [None, "PLATFORM", "AUTHORITY", "DATABASE"])
def test_claim_configuration_warning_never_requires_credentials_in_preflight(missing):
    import os

    preflight = yaml.safe_load(
        (release.ROOT / "docker-compose.production.yml").read_text(encoding="utf-8")
    )["services"]["production-preflight"]
    env = {
        "PATH": os.environ.get("PATH", ""),
        "SAHOOL_ENV": "production",
        "FIELD_SERVICE_TENANT_ASSERTION_KEY": "x" * 32,
        "ZLMEDIAKIT_IMAGE": "media@sha256:" + DIGEST,
        "OPEN_METEO_FORECAST_URL": "https://forecast.example.test/weather",
        "OPEN_METEO_ARCHIVE_URL": "https://forecast.example.test/archive",
    }
    for name, variable in (
        ("PLATFORM", "DECISION_CLAIM_PLATFORM_URL"),
        ("AUTHORITY", "DECISION_CLAIM_AUTHORITY_KEY"),
        ("DATABASE", "DECISION_CLAIM_AUTH_DATABASE_URL"),
    ):
        marker = f"CLAIM_{name}_SET"
        assert preflight["environment"][marker] == "${" + variable + ":+yes}"
        assert variable not in preflight["environment"]
        env[marker] = "" if name == missing else "yes"
    command = [item.replace("$$", "$") for item in preflight["command"]]
    result = subprocess.run(command, env=env, encoding="utf-8", capture_output=True, timeout=10)
    assert result.returncode == 0 and "production-preflight-ok" in result.stdout
    assert ("live irrigation claim settings incomplete" in result.stderr) == (missing is not None)
