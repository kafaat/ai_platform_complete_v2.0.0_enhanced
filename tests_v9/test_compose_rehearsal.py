"""Exercise a disposable subset of the production Compose graph, without published ports."""

from __future__ import annotations

import argparse
import json
import os
import re
import secrets
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timedelta
from pathlib import Path

import pytest
import yaml

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[1]
BASE = ROOT / "docker-compose.v9.yml"
PROD = ROOT / "docker-compose.production.yml"
PG, REDIS = "sahool-postgres", "sahool-redis"
API, ENGINE = "sahool-weather-service", "sahool-weather-signal-engine"
MIGRATE = "sahool-migrate"
OVERLAY = "sahool-weather-overlay-worker"
IMPORTER = "sahool-weather-grid-import"
PROVIDER = "fixture-provider"
TENANT = "74929236-90e4-45e5-8ec4-c02486ed822a"
OTHER = "efcce4b6-d5ad-4d48-9012-d83fd698c76b"

# No requests leave the internal Compose network. The readiness probe and JSON
# normalisation run in the real application against this independent TLS server.
STUB = """
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json, ssl
class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        if 'apikey' in self.path or not self.path.startswith('/v1/forecast?'):
            return self.send_error(400)
        body = json.dumps({'current': {'time':datetime.now(timezone.utc).isoformat(),
           'temperature_2m':-4, 'relative_humidity_2m':65, 'wind_speed_10m':7.2,
           'wind_direction_10m':180, 'weather_code':0, 'precipitation':0.5,
           'surface_pressure':1013, 'cloud_cover':10, 'is_day':1}}).encode()
        self.send_response(200)
        self.send_header('Content-Type','application/json')
        self.send_header('Content-Length',str(len(body)))
        self.end_headers()
        self.wfile.write(body)
context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
context.load_cert_chain('/tls/server.pem','/tls/server-key.pem')
server = ThreadingHTTPServer(('0.0.0.0',8443),Handler)
server.socket = context.wrap_socket(server.socket, server_side=True)
server.serve_forever()
"""


def require(condition, description):
    if not condition:
        raise RuntimeError(description)


# Fixed local targets only. Exercise normal reads and the same validation path
# used for bad coordinates, without sending traffic outside the test container.
HTTP_SAMPLE = """
import concurrent.futures, json, math, statistics, time, urllib.request, urllib.error

def sample(i):
    invalid = i % 5 == 0
    lat = "NaN" if invalid else f"15.{i % 8}"
    url = f"http://127.0.0.1:8000/v1/weather/current?lat={lat}&lon=44.3"
    start = time.perf_counter()
    try:
        response = urllib.request.urlopen(url, timeout=8)
    except urllib.error.HTTPError as exc:
        response = exc
    with response:
        data = json.loads(response.read())
        if invalid:
            if response.status != 422 or not data.get("detail"):
                raise RuntimeError("invalid coordinates were not refused")
        elif response.status != 200 or data.get("temperature_c") != -4 or data.get("wind_speed_ms") != 2:
            raise RuntimeError("inconsistent observation")
        return response.status, (time.perf_counter()-start)*1000

start = time.perf_counter()
with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
    results = list(pool.map(sample, range(120)))
elapsed = time.perf_counter()-start
times = sorted(duration for code, duration in results if code == 200)
print(json.dumps(dict(requests=len(results), concurrency=6, valid_200=len(times),
    rejected_422=sum(code==422 for code,_ in results), elapsed_sec=round(elapsed,3),
    valid_median_ms=round(statistics.median(times),2),
    valid_p95_ms=round(times[math.ceil(0.95*len(times))-1],2))))
"""


def verify_source(expected):
    if expected is None:
        return
    require(re.fullmatch("[0-9a-f]{40}", expected) is not None, "expected a full commit")

    def git(*args):
        return subprocess.check_output(
            ["git", *args], cwd=ROOT, text=True, encoding="utf-8"
        ).strip()

    require(git("rev-parse", "HEAD") == expected, "checkout does not match the requested commit")
    require(not git("status", "--porcelain", "--untracked-files=normal"), "clean checkout required")


def check_build(metadata, service, values):
    require(
        metadata.get("git_sha") == values["TESTED_SHA"]
        and metadata.get("build_id") == values["SAHOOL_BUILD_ID"]
        and metadata.get("service") == service,
        "unexpected application build identity",
    )


def certificates(tmp: Path):
    def openssl(*args):
        subprocess.run(["openssl", *args], cwd=tmp, check=True, capture_output=True)

    (tmp / "ca").mkdir()
    openssl(
        "req",
        "-x509",
        "-newkey",
        "rsa:2048",
        "-nodes",
        "-keyout",
        "root.key",
        "-out",
        "ca/ca.pem",
        "-days",
        "2",
        "-subj",
        "/CN=SAHOOL Temporary Rehearsal CA",
        "-addext",
        "basicConstraints=critical,CA:TRUE",
    )
    for name in (PG, REDIS, PROVIDER):
        target = tmp / name / "server"
        target.mkdir(parents=True)
        key = target / "server-key.pem"
        openssl(
            "req",
            "-new",
            "-newkey",
            "rsa:2048",
            "-nodes",
            "-keyout",
            key,
            "-out",
            "request.csr",
            "-subj",
            f"/CN={name}",
        )
        (tmp / "extensions").write_text(
            f"subjectAltName=DNS:{name}\nextendedKeyUsage=serverAuth\n", encoding="utf-8"
        )
        openssl(
            "x509",
            "-req",
            "-in",
            "request.csr",
            "-CA",
            "ca/ca.pem",
            "-CAkey",
            "root.key",
            "-CAcreateserial",
            "-days",
            "1",
            "-out",
            target / "server.pem",
            "-extfile",
            "extensions",
        )
        if name != PG:
            key.chmod(0o444)  # private temporary directory, mounted in that one service only
    for public in (tmp / "ca", tmp / REDIS / "server", tmp / PROVIDER / "server"):
        public.chmod(0o755)
        for cert in public.glob("*.pem"):
            cert.chmod(0o444)
    # A checkout made with umask 077 cannot be read by the postgres UID.
    hba = tmp / "pg_hba.conf"
    hba.write_bytes((ROOT / "postgres/pg_hba.conf").read_bytes())
    hba.chmod(0o444)
    (tmp / PG / "ca").mkdir()
    (tmp / PG / "ca/ca.pem").write_bytes((tmp / "ca/ca.pem").read_bytes())


def sample_feed(issued="2026-10-30T18:00:00Z"):
    return {
        "source": "simulation",
        "issued": issued,
        "cells": [
            {
                "grid_id": name,
                "lat": lat,
                "lon": lon,
                "hours": [
                    {
                        "time": (datetime.fromisoformat(issued) + timedelta(hours=h)).strftime(
                            "%Y-%m-%dT%H:00:00Z"
                        ),
                        "temperature_2m_c": -5 if h < 6 else 12,
                        "humidity_percent": 40,
                        "wind_speed_10m_ms": 1,
                        "precipitation_mm": 0.5,
                        "precipitation_probability": 50,
                        "et0_mm": 0.1,
                        "delta_t_c": 1,
                    }
                    for h in range(24)
                ],
            }
            for name, lat, lon in (("cell-1", 15.3, 44.3), ("cell-2", 15.6, 44.6))
        ],
    }


def variables():
    # Satisfy required interpolations in inactive services with unique synthetic values.
    names = re.findall(
        r"\$\{([A-Z][A-Z0-9_]*):\?",
        BASE.read_text(encoding="utf-8") + PROD.read_text(encoding="utf-8"),
    )
    values = {name: secrets.token_hex(24) for name in names}
    head = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=ROOT, capture_output=True, text=True, encoding="utf-8"
    )
    values.update(
        SAHOOL_ENV="production",
        TESTED_SHA=head.stdout.strip() if head.returncode == 0 else "0" * 40,
        SAHOOL_BUILD_ID="disposable-compose-rehearsal",
        PIP_INDEX_URL="https://pypi.org/simple",
        ZLMEDIAKIT_IMAGE="unused@sha256:" + secrets.token_hex(32),
        WEATHER_SIGNAL_INTERVAL_SEC="5",
        OPEN_METEO_API_KEY="never-send-this-to-self-hosted",
        OPEN_METEO_FORECAST_URL=f"https://{PROVIDER}:8443/v1/forecast",
        OPEN_METEO_ARCHIVE_URL=f"https://{PROVIDER}:8443/v1/archive",
        WEATHER_OVERLAY_PLAN=json.dumps(
            [{"tenant": TENANT, "field": "demo-field", "source": "simulation"}]
        ),
        WEATHER_OVERLAY_INTERVAL_SEC="10",
        WEATHER_GRID_SOURCE="simulation",
    )
    for var, role in (
        ("WEATHER_GRID_DATABASE_URL", "grid"),
        ("WEATHER_OVERLAY_DATABASE_URL", "overlay"),
        ("WEATHER_SIGNAL_READER_DATABASE_URL", "reader"),
        ("WEATHER_SIGNAL_WRITER_DATABASE_URL", "writer"),
    ):
        values[f"QA_{role.upper()}"] = secrets.token_hex(24)
        values[var] = (
            f"postgresql://sahool_weather_{role}:"
            + values[f"QA_{role.upper()}"]
            + "@sahool-postgres:5432/sahool?sslmode=verify-full&sslrootcert=/etc/sahool/postgres-ca/ca.pem"
        )
    return values


def override(tmp: Path, ca_bundle: Path | None):
    production = yaml.safe_load(PROD.read_text(encoding="utf-8"))["services"]
    base = yaml.safe_load(BASE.read_text(encoding="utf-8"))["services"]
    ca = f"{tmp}/ca:/qa-ca:ro"
    pg_ca = f"{tmp}/{PG}/ca:/etc/sahool/postgres-ca:ro"
    redis_command = (
        base[REDIS]["command"]
        + " --port 0 --tls-port 6379 --tls-auth-clients no --tls-cert-file /tls/server.pem --tls-key-file /tls/server-key.pem --tls-ca-cert-file /qa-ca/ca.pem"
    )
    services = {
        "sahool-postgres-tls-init": {"volumes": [f"{tmp}/{PG}:/etc/service-tls"]},
        PG: {"ports": [], "volumes": [f"{tmp}/pg_hba.conf:/etc/postgresql/pg_hba.conf:ro"]},
        MIGRATE: {"volumes": [pg_ca], "environment": {"SAHOOL_MIGRATE_APPLY": "1"}},
        REDIS: {
            "volumes": [ca, f"{tmp}/{REDIS}/server:/tls:ro"],
            "command": redis_command,
            "healthcheck": {
                "test": [
                    "CMD-SHELL",
                    'redis-cli --tls --cacert /qa-ca/ca.pem -h sahool-redis --user sahool-redis-admin -a "$$REDIS_PASSWORD" --no-auth-warning ping | grep -q PONG',
                ]
            },
        },
        PROVIDER: {
            "image": production["sahool-postgres-tls-init"]["image"],
            "command": ["python", "-c", STUB],
            "networks": ["sahool-internal"],
            "depends_on": {"production-preflight": {"condition": "service_completed_successfully"}},
            "volumes": [f"{tmp}/{PROVIDER}/server:/tls:ro"],
            "read_only": True,
        },
        API: {
            "volumes": [ca],
            "environment": {
                "SSL_CERT_FILE": "/qa-ca/ca.pem",
                "NO_PROXY": "fixture-provider,localhost,127.0.0.1",
                "no_proxy": "fixture-provider,localhost,127.0.0.1",
                "WEATHER_REDIS_URL": "rediss://sahool-weather-service:${REDIS_WEATHER_PASSWORD}@sahool-redis:6379/4?ssl_ca_certs=/qa-ca/ca.pem&ssl_cert_reqs=required&ssl_check_hostname=True",
            },
            "depends_on": {PROVIDER: {"condition": "service_started"}},
        },
        ENGINE: {"volumes": [pg_ca]},
        OVERLAY: {"volumes": [pg_ca]},
        IMPORTER: {"volumes": [pg_ca]},
    }
    cfg = {
        "services": services,
        "networks": {"sahool-internal": {"internal": True}, "default": {"internal": True}},
    }
    if ca_bundle:
        cfg["secrets"] = {"pip_ca": {"file": str(ca_bundle.resolve(strict=True))}}
        for name in (API, ENGINE, OVERLAY, IMPORTER):
            services[name]["build"] = {"secrets": ["pip_ca"]}
    return yaml.safe_dump(cfg, sort_keys=False).replace("ports: []", "ports: !reset []")


class Stack:
    def __init__(self, tmp: Path, ca_bundle: Path | None):
        self.name = "sahool-qa-" + secrets.token_hex(6)
        self.tmp = tmp
        self.values = variables()
        (tmp / "qa.yaml").write_text(override(tmp, ca_bundle), encoding="utf-8")
        (tmp / "qa.env").write_text(
            "".join(f"{k}='{v}'\n" for k, v in self.values.items()), encoding="utf-8"
        )
        self.base = [
            "docker",
            "compose",
            "--project-name",
            self.name,
            "--env-file",
            str(tmp / "qa.env"),
            "-f",
            str(BASE),
            "-f",
            str(PROD),
            "-f",
            str(tmp / "qa.yaml"),
            "--profile",
            "weather-overlay",
            "--profile",
            "weather-import",
        ]
        # Do not let a caller's .env or shell redirect jobs, mounts or credentials.
        self.env = {
            k: os.environ[k]
            for k in (
                "PATH",
                "HOME",
                "XDG_RUNTIME_DIR",
                "DOCKER_CONFIG",
                "BUILDX_CONFIG",
                "HTTP_PROXY",
                "HTTPS_PROXY",
                "NO_PROXY",
                "http_proxy",
                "https_proxy",
                "no_proxy",
                "SSL_CERT_FILE",
            )
            if k in os.environ
        }
        self.env["DOCKER_HOST"] = os.environ.get("DOCKER_HOST", "unix:///var/run/docker.sock")
        require(self.env["DOCKER_HOST"].startswith("unix://"), "a local Docker daemon is required")

    def run(self, *args, stdin=None, timeout=300, fail=False):
        result = subprocess.run(
            [*self.base, *args],
            cwd=ROOT,
            env=self.env,
            input=stdin,
            text=True,
            capture_output=True,
            timeout=timeout,
            encoding="utf-8",
        )
        if bool(result.returncode) != fail:
            error = (result.stderr or result.stdout)[-1300:]
            for value in sorted(self.values.values(), key=len, reverse=True):
                if len(value) > 7:
                    error = error.replace(value, "[redacted]")
            raise RuntimeError(f"Compose {args[0]} unexpected status {result.returncode}: {error}")
        return (result.stdout + result.stderr if fail else result.stdout).strip()

    def sql(self, statement, database="sahool"):
        return self.run(
            "exec",
            "-T",
            PG,
            "psql",
            "-XAtq",
            "-v",
            "ON_ERROR_STOP=1",
            "-U",
            "sahool_user",
            "-d",
            database,
            stdin=statement,
        )

    def start_db(self):
        config = json.loads(self.run("config", "--format", "json"))
        services = config["services"]
        command = services[API]["healthcheck"]["test"]
        require(command[0] == "CMD", "expected exec health check")
        self.health_command = command[1:]
        require(config["networks"]["sahool-internal"]["internal"], "network is not isolated")
        print("Starting Compose infrastructure", file=sys.stderr)
        for name in (
            API,
            ENGINE,
            PG,
            REDIS,
            OVERLAY,
            IMPORTER,
            PROVIDER,
            MIGRATE,
            "production-preflight",
            "sahool-postgres-tls-init",
        ):
            require(not services[name].get("ports"), f"{name} published a port")
            if services[name].get("network_mode") == "none":
                continue
            for network in services[name]["networks"]:
                require(config["networks"][network].get("internal"), f"{name} has external routing")
        self.run("up", "-d", "--no-build", MIGRATE, REDIS, timeout=240)
        self.run("wait", MIGRATE, timeout=480)
        log = self.run("logs", "--no-color", MIGRATE)
        require("SCHEMA_INSPECTION status=PASS" in log, "migration probe did not pass")
        denial = self.run(
            "run",
            "--rm",
            "--no-deps",
            "-e",
            "OPEN_METEO_FORECAST_URL=https://API.open-meteo.com:443/v1/forecast",
            "production-preflight",
            fail=True,
        )
        require(
            "commercial or self-hosted weather endpoint required" in denial,
            "unexpected preflight failure",
        )

    def seed(self):
        for role in ("overlay", "reader", "writer", "grid"):
            password = self.values["QA_" + role.upper()]
            self.sql(
                f"CREATE ROLE sahool_weather_{role} LOGIN NOINHERIT NOBYPASSRLS PASSWORD '{password}'"
            )
        provisioning = (ROOT / "scripts/deploy/weather_roles.psql").read_text(encoding="utf-8")
        for _ in range(2):
            self.sql((ROOT / "scripts/deploy/weather_grid.psql").read_text(encoding="utf-8"))
            self.sql(f"\\set weather_tenants {TENANT}\n" + provisioning)
        self.sql(f"""
            INSERT INTO fields(field_id,tenant_id,name,lat,lon,geometry)
            SELECT CASE WHEN t='{TENANT}' THEN 'demo-field' ELSE 'other-field' END, t::uuid, 'Rehearsal',15.5,44.5,
                ST_AsGeoJSON(ST_MakeEnvelope(44,15,45,16,4326))::jsonb
            FROM unnest(ARRAY['{TENANT}','{OTHER}']) t;
            INSERT INTO weather_grid VALUES ('cell-1','simulation',0.1,15.3,44.3,
                ST_SetSRID(ST_Point(44.3,15.3),4326)),
                ('cell-2','simulation',0.1,15.6,44.6,ST_SetSRID(ST_Point(44.6,15.6),4326));
            INSERT INTO field_weather_overlay(tenant_id,field_id,time)
            VALUES ('{OTHER}','other-field',date_trunc('hour',now()));
            """)
        # An unfinished historical writer left 23 hours for only one of the two cells.
        self.sql("""
            INSERT INTO weather_forecasts
            (time,grid_id,forecast_reference_time,source,temperature_2m_c,humidity_percent,
             wind_speed_10m_ms,precipitation_mm,precipitation_probability,et0_mm,delta_t_c)
            SELECT date_trunc('hour',now())+h*interval '1 hour','cell-1',date_trunc('hour',now()),
                'simulation',CASE WHEN h<6 THEN -5 ELSE 12 END,40,1,0.5,50,0.1,1
            FROM generate_series(0,22) h ON CONFLICT DO NOTHING;
            """)

    def import_forecast(self):
        meta = self.run(
            "run", "--no-deps", "--rm", "-T", IMPORTER, "cat", "/app/.sahool-build-metadata.json"
        )
        check_build(json.loads(meta), "weather-service", self.values)
        issued = self.sql("""SELECT to_char(date_trunc('hour',now() AT TIME ZONE 'UTC'),
                            'YYYY-MM-DD"T"HH24:00:00"Z"')""")
        feed = sample_feed(issued)

        def submit(batch, fail=False, login=None):
            env = ["-e", "WEATHER_GRID_DATABASE_URL=" + self.values[login]] if login else []
            output = self.run(
                "run", "--no-deps", "--rm", "-T", *env, IMPORTER, stdin=json.dumps(batch), fail=fail
            )
            if fail:
                require("grid import rejected" in output, "unexpected import failure")
                return
            return json.loads(output)

        count = "SELECT count(*) FROM weather_forecasts"
        submit(feed, fail=True, login="WEATHER_OVERLAY_DATABASE_URL")
        submit(feed | {"cells": feed["cells"][:1]}, fail=True)
        feed["cells"][1]["hours"].pop()
        submit(feed, fail=True)
        feed = sample_feed(issued)
        feed["cells"][0]["hours"][0]["humidity_percent"] = 45
        submit(feed, fail=True)
        require(self.sql(count) == "23", "conflicting forecast did not roll back")
        feed = sample_feed(issued)
        first = submit(feed)
        require(first["inserted"] == 25 and first["observations"] == 48, "grid import count")
        require(submit(feed)["inserted"] == 0 and self.sql(count) == "48", "grid replay")
        return {
            "inserted": 25,
            "observations": 48,
            "replayed_inserts": 0,
            "conflict_rolled_back": True,
            "unapproved_role_rejected": True,
            "incomplete_grid_rejected": True,
        }

    def start_services(self):
        self.run("up", "-d", "--no-build", "--no-deps", PROVIDER, API, ENGINE, OVERLAY)

    def endpoint(self, path):
        body = self.run(
            "exec", "-T", API, "curl", "--max-time", "8", "-fsS", "http://127.0.0.1:8000/" + path
        )
        return json.loads(body)

    def eventually(self, check, description, seconds=90):
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            try:
                if check():
                    return
            except (RuntimeError, json.JSONDecodeError):
                pass
            time.sleep(2)
        raise RuntimeError("Timed out waiting for " + description)

    def projection_status(self):
        return json.loads(
            self.run("exec", "-T", OVERLAY, "cat", "/tmp/weather-overlay-status.json")
        )

    def exercise(self):
        def has_signal():
            return (
                self.sql(f"""SELECT count(*) FROM weather_signals WHERE tenant_id='{TENANT}'
                  AND field_id='demo-field' AND signal_type='frost_imminent'
                  AND confidence_score > 0 AND confidence_score < 0.25""")
                == "1"
            )

        self.eventually(has_signal, "frost signal")
        identity_sql = "SELECT id,time,valid_until,xmin FROM weather_signals"
        original = self.sql(identity_sql)
        require(
            self.sql(
                "SELECT valid_until=date_trunc('hour',now())+interval '24 hours' FROM weather_signals"
            )
            == "t",
            "signal horizon",
        )
        self.eventually(
            lambda: self.projection_status()["already_recorded"] == 1, "idempotent replay"
        )
        require(
            self.sql("SELECT count(*) FROM weather_signals") == "1", "signal leakage or duplicates"
        )
        require(
            self.sql(f"""SELECT precipitation_sum_mm=12 AND grid_cells_count=2 AND
          frost_evaluable_hours=24 AND frost_risk_hours=6 FROM field_weather_overlay
          WHERE tenant_id='{TENANT}'""")
            == "t",
            "forecast units or frost hours",
        )
        require(
            self.sql(f"""BEGIN; SET LOCAL ROLE sahool_weather_reader;
          SET LOCAL app.current_tenant='{OTHER}';
          SELECT count(*) FROM field_weather_overlay WHERE tenant_id='{OTHER}';ROLLBACK;""")
            == "0",
            "out-of-scope tenant visible",
        )
        require(
            self.sql("""SELECT count(DISTINCT a.usename) FROM pg_stat_activity a
                   JOIN pg_stat_ssl s USING(pid) WHERE s.ssl AND s.version IN ('TLSv1.2','TLSv1.3')
                   AND a.usename IN ('sahool_weather_reader','sahool_weather_writer')""")
            == "2",
            "missing encrypted PostgreSQL worker connections",
        )
        self.eventually(lambda: self.endpoint("readyz")["status"] == "ready", "weather readiness")
        forecast = self.endpoint("v1/weather/current?lat=15.3&lon=44.3")
        require(
            forecast["temperature_c"] == -4 and forecast["wind_speed_ms"] == 2,
            "HTTP response normalization",
        )
        sample = json.loads(self.run("exec", "-T", API, "python", "-c", HTTP_SAMPLE))
        require(
            sample["valid_200"] == 96 and sample["rejected_422"] == 24,
            "unexpected HTTP sample counts",
        )
        code = """import cache
cache.set('probe',{'temperature':-4})
if cache.stats()['backend']!='redis' or 'probe' in cache._CACHE:
    raise SystemExit('cache failed')
"""
        # Use two processes so a fallback in the first process cannot pass this test.
        self.run("exec", "-T", API, "python", "-c", code)
        self.run(
            "exec",
            "-T",
            API,
            "python",
            "-c",
            """import cache
payload,state,age=cache.get('probe')
if payload!={'temperature':-4} or state!='fresh' or age is None:
    raise SystemExit('cross-process read failed')
""",
        )
        self.run("exec", "-T", API, *self.health_command)
        self.run("stop", "-t", "8", REDIS)
        try:

            def degraded():
                current = self.endpoint("readyz")
                return (
                    current["status"] == "degraded"
                    and current["upstream_open_meteo"]["ok"]
                    and bool(current["cache"].get("redis_error"))
                )

            self.eventually(degraded, "Redis outage reflected on /readyz", 25)
            self.run("exec", "-T", API, *self.health_command, fail=True)
            during = self.endpoint("v1/weather/current?lat=15.5&lon=44.5")
            require(during["temperature_c"] == -4, "cache fallback during Redis outage")
        finally:
            self.run("start", REDIS)

        def restored():
            status = self.endpoint("readyz")
            return (
                status["status"] == "ready"
                and status["cache"]["backend"] == "redis"
                and not status["cache"].get("redis_error")
            )

        self.eventually(restored, "Redis recovery")
        self.run("exec", "-T", API, *self.health_command)
        # Discard previous log history and status files so that the assertions
        # below must observe the two newly started processes.
        self.run("up", "-d", "--no-deps", "--no-build", "--force-recreate", ENGINE, OVERLAY)
        self.eventually(
            lambda: self.projection_status()["already_recorded"] == 1, "worker recovery"
        )
        self.eventually(
            lambda: "[processed]" in self.run("logs", "--tail", "3", ENGINE),
            "signal worker recovery",
        )
        require(
            has_signal() and self.sql("SELECT count(*) FROM weather_signals") == "1",
            "duplicate on restart",
        )
        require(self.sql(identity_sql) == original, "signal rewritten during replay")
        return {
            "scope": "isolated_docker_compose",
            "http_sample": sample,
            "image_metadata_matches": [API, ENGINE, OVERLAY, IMPORTER],
            "unchanged_signal_id_expiry_and_row_version": True,
            "compose_healthcheck": ["passed", "failed", "passed"],
            "synthetic_only": True,
            "provider": "local HTTPS fixture",
            "unlicensed_endpoint": "rejected",
            "hours_evaluated": 24,
            "frost_hours": 6,
            "rain_mm": 12,
            "compose_services": 10,
            "published_ports": 0,
            "postgres_tls_principals": 2,
            "tenant_isolation": "passed",
            "temperature_c": forecast["temperature_c"],
            "wind_speed_ms": forecast["wind_speed_ms"],
            "frost_signals_after_restart": 1,
            "redis_tls_roundtrip": "passed",
            "redis_outage_fallback": "passed",
            "readyz": ["ready", "degraded", "ready"],
            "hardware_commands": 0,
        }

    def scenario(self):
        self.start_db()
        # Don't straddle a new issue boundary while testing an intentionally partial feed.
        remaining = int(self.sql("SELECT 3600-floor(extract(epoch from now()))::bigint%3600"))
        if remaining < 120:
            print("Waiting for next UTC forecast hour", file=sys.stderr)
            time.sleep(remaining + 1)
        print("Schema and preflight passed. Testing worker roles and forecasts", file=sys.stderr)
        self.seed()
        self.start_services()
        for name, service in (
            (API, "weather-service"),
            (ENGINE, "weather-signal-engine"),
            (OVERLAY, "weather-service"),
        ):
            metadata = json.loads(
                self.run("exec", "-T", name, "cat", "/app/.sahool-build-metadata.json")
            )
            check_build(metadata, service, self.values)
        self.eventually(
            lambda: self.projection_status()["failed"] == 1, "rejection of incomplete input"
        )
        require(
            self.sql(f"SELECT count(*) FROM field_weather_overlay WHERE tenant_id='{TENANT}'")
            == "0",
            "incomplete forecast accepted",
        )
        print("Partial feed rejected. Testing full feed and recovery", file=sys.stderr)
        imported = self.import_forecast()
        result = self.exercise()
        result["grid_import"] = imported
        result.update(incomplete_forecast="rejected", migration_schema="passed")
        return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--build-ca", type=Path, help="PEM CA bundle for build-time package downloads"
    )
    parser.add_argument("--expected-sha", help="Require a clean checkout at this exact Git commit")
    args = parser.parse_args()
    verify_source(args.expected_sha)
    with tempfile.TemporaryDirectory(prefix="sahool-qa-") as directory:
        tmp = Path(directory)
        certificates(tmp)
        stack = Stack(tmp, args.build_ca)
        try:
            stack.run("build", API, ENGINE, OVERLAY, IMPORTER, timeout=900)
            report = stack.scenario()
            verify_source(args.expected_sha)
            report["verified_checkout"] = args.expected_sha
        finally:
            # Only this random project's containers, local tags and temporary volumes.
            stack.run("down", "--volumes", "--rmi", "local", "--timeout", "8", timeout=240)
        print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()


def test_compose_rehearsal_ignores_local_credentials(tmp_path, monkeypatch):
    monkeypatch.setenv("APP_DB_PASSWORD", "unrelated-password")
    monkeypatch.setenv("COMPOSE_PROJECT_NAME", "existing")
    monkeypatch.setenv("DOCKER_HOST", "unix:///var/run/docker.sock")
    stack = Stack(tmp_path, None)
    assert stack.name.startswith("sahool-qa-")
    assert "COMPOSE_PROJECT_NAME" not in stack.env
    assert "APP_DB_PASSWORD" not in stack.env
    assert stack.values["APP_DB_PASSWORD"] != "unrelated-password"
    assert stack.values["QA_OVERLAY"] != stack.values["QA_READER"] != stack.values["QA_WRITER"]
    assert "ports: !reset []" in (tmp_path / "qa.yaml").read_text(encoding="utf-8")


def test_compose_rehearsal_refuses_remote_daemon(tmp_path, monkeypatch):
    monkeypatch.setenv("DOCKER_HOST", "tcp://example.invalid:2376")
    with pytest.raises(RuntimeError, match="local Docker daemon"):
        Stack(tmp_path, None)


@pytest.mark.parametrize("key", ["git_sha", "build_id", "service"])
def test_identity_mismatch_fails_the_rehearsal(key):
    values = {"TESTED_SHA": "a" * 40, "SAHOOL_BUILD_ID": "disposable"}
    metadata = {"git_sha": "a" * 40, "build_id": "disposable", "service": "weather-service"}
    check_build(metadata, "weather-service", values)
    with pytest.raises(RuntimeError, match="identity"):
        check_build(metadata | {key: "other"}, "weather-service", values)


def test_expected_commit_requires_an_unchanged_checkout(monkeypatch):
    revision = "b" * 40

    def dirty(args, **kwargs):
        return revision if "rev-parse" in args else " M example.txt"

    monkeypatch.setattr(subprocess, "check_output", dirty)
    for value in ("short", "c" * 40, revision):
        with pytest.raises(RuntimeError):
            verify_source(value)


@pytest.fixture
def importer(monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / "services/weather-service"))
    import grid_import

    return grid_import


def test_grid_import_contract(importer):
    feed = sample_feed()
    issued, points, rows = importer.parse_feed(json.dumps(feed).encode(), "simulation")
    assert len(points) == 2 and len(rows) == 48
    assert rows[23][1] - issued == timedelta(hours=23)
    assert rows[24][1] == issued
    assert rows[0][0] == "cell-1"
    assert rows[0][2:] == (-5, 40, 1, 0.5, 50, 0.1, 1)


@pytest.mark.parametrize(
    "key,value",
    [
        ("temperature_2m_c", True),
        ("humidity_percent", 101),
        ("wind_speed_10m_ms", -1),
        ("precipitation_mm", "2"),
        ("precipitation_probability", 101),
        ("et0_mm", -1),
        ("delta_t_c", float("inf")),
        ("humidity_percent", None),
        ("temperature_2m_c", float("nan")),
        ("time", "2026-10-30T19:00:00Z"),
        ("unrecognised", 1),
    ],
)
def test_grid_invalid_observations(importer, key, value):
    feed = sample_feed()
    feed["cells"][0]["hours"][0][key] = value
    with pytest.raises(ValueError):
        importer.parse_feed(json.dumps(feed).encode(), "simulation")


@pytest.mark.parametrize(
    "fault",
    [
        "coordinates",
        "duplicate_id",
        "duplicate_point",
        "duplicate_key",
        "missing_hour",
        "missing_field",
        "source",
        "missing_zone",
        "extra",
        "empty",
        "wrong_type",
        "limit",
    ],
)
def test_grid_rejects_partial_or_ambiguous_feeds(importer, fault):
    feed = sample_feed()
    cell = feed["cells"][1]
    if fault == "coordinates":
        cell["lon"] = -181
    elif fault == "duplicate_id":
        cell["grid_id"] = "cell-1"
    elif fault == "duplicate_point":
        cell.update(lat=15.3, lon=44.3)
    elif fault == "missing_hour":
        cell["hours"].pop()
    elif fault == "missing_field":
        del cell["hours"][0]["humidity_percent"]
    elif fault == "source":
        feed["source"] = "other"
    elif fault == "missing_zone":
        feed["issued"] = "2026-10-30T18:00:00"
    elif fault == "extra":
        feed["tenant"] = "unused"
    elif fault == "empty":
        feed["cells"] = []
    elif fault == "wrong_type":
        feed["cells"] = True
    raw = json.dumps(feed).encode()
    if fault == "limit":
        raw += b" " * importer.MAX_BYTES
    if fault == "duplicate_key":
        raw = b'{"source":"simulation",' + raw[1:]
    with pytest.raises(ValueError):
        importer.parse_feed(raw, "simulation")
