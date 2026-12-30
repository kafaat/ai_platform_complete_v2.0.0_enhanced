"""Exercise inventory declarations on real ASGI applications in isolated child processes.

Read-only PostgreSQL is opt-in (--pg-socket and --pg-port, dedicated test DB named
v8other). No service secrets are inherited. Mutating endpoints receive negative
probes, not commands. No response bodies or auth headers are recorded.
"""

from __future__ import annotations

import argparse
import asyncio
import csv
import importlib
import json
import os
import re
import secrets
import subprocess
import sys
import tempfile
import traceback
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from contextlib import AsyncExitStack
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
EXCLUDED = {
    "sahool-platform",
    "weather-service",
    "auth",
    "actuator-service",
    "scout-ingest-service",
}
TENANT = "93eceeaa-83c4-4a56-a2e5-619ab933d692"
OBJECT = "513fb0d1-10b1-4ffc-bc32-4586301ac68e"
LIFESPAN = {"soil-service", "guardrails-engine", "decision-service", "edge-inference"}
# Pure computations only; all other write-shaped routes get negative probes.
WHEAT = {
    "name": "wheat",
    "base_temp_c": 5.0,
    "max_yield_kg_ha": 7600.0,
    "gdd_to_maturity": 1500.0,
    "water_use_efficiency": 18.0,
    "harvest_index": 0.45,
}
SIMULATION = {
    "weather": {"gdd": 1500.0, "total_rain_mm": 300.0},
    "soil": {"available_water_mm": 100.0},
    "agromanagement": {"irrigation_mm": 100.0},
}
CANDIDATES = [{"name": "wheat", "crop": WHEAT, "price_per_kg": 0.5, "costs": {"seed": 300.0}}]
CALCULATIONS = {
    ("agriai-engine", "/v1/recommend"): {
        **SIMULATION,
        "field_id": "matrix-field",
        "crop": "wheat",
        "ndvi": 0.59,
        "soil_ph": 6.9,
        "candidates": CANDIDATES,
    },
    ("agriai-engine", "/v1/plan"): {**SIMULATION, "candidates": CANDIDATES},
    ("agriai-engine", "/v1/simulate"): {**SIMULATION, "crop": WHEAT},
    ("agriai-engine", "/v1/replay/verify"): {"inputs": {}, "prior_hash": "0" * 64},
    ("knowledge-graph", "/graphql"): {"query": '{ edges(subject:"wheat") { relation } }'},
}
QUERIES = {
    "start": "2026-03-01",
    "end": "2026-03-08",
    "available_before": "2026-03-08T12:00:00Z",
    "adapter_id": "matrix-adapter",
    "model_id": "matrix-model",
    "west": "44.10",
    "east": "44.12",
    "north": "15.39",
    "south": "15.37",
    "lat": "15.38",
    "lon": "44.11",
    "longitude": "44.11",
    "latitude": "15.38",
    "index": "ndvi",
    "field_id": "matrix-field",
    "tenant_id": TENANT,
    "start_date": "2026-03-01",
    "end_date": "2026-03-08",
    "sowing_date": "2026-03-01",
    "harvest_date": "2026-06-15",
    "as_of": "2026-03-08T12:00:00Z",
    "as_of_utc": "2026-03-08T12:00:00Z",
    "indicator": "ndvi",
    "field_ids": "matrix-field",
    "season_id": "ssn_matrix",
    "limit": "2",
    "worker_id": "matrix-fixture",
    "created_before": "2026-03-08T12:00:00Z",
    "date": "2026-03-08",
    "crop": "wheat",
}

DEPS = {
    "tts-service": "tts",
    "raster-service": "raster",
    "raster-tiler-service": "tiler",
    "local-ai-rag": "rag",
}


def inventory():
    with (ROOT / "route_inventory.csv").open(encoding="utf-8-sig") as stream:
        return [r for r in csv.DictReader(stream) if r["service"] not in EXCLUDED]


def application(row):
    s = row["service"]
    if s == "mcp_servers":
        return "generic_context_server" if "shared/" in row["file"] else Path(row["file"]).stem
    if s == "realtime-session":
        return (
            "realtime_session.xiaozhi_gateway"
            if "xiaozhi_gateway" in row["file"]
            else "realtime_session.session_runtime"
        )
    return "ai_agronomist.main" if s == "ai_agronomist" else "main"


def grouped(rows):
    groups = defaultdict(list)
    for row in rows:
        groups[(row["service"], application(row))].append(row)
    return groups


def evidence(row, kind, status, note):
    return {k: row[k] for k in ("service", "file", "line", "method", "path")} | {
        "kind": kind,
        "status": status,
        "note": note,
    }


def restrict(sock):
    # Only the private test cluster's Unix socket may be dialed. No network
    # service (including production defaults) or DNS request leaves the worker.
    def hook(event, args):
        if event == "socket.connect":
            if sock is not None and args[1] == sock:
                return
            raise ConnectionRefusedError("disabled network")
        if event == "socket.getaddrinfo":
            raise ConnectionRefusedError("disabled DNS")

    sys.addaudithook(hook)


def load(service, module):
    local = ROOT / "services" / service
    paths = [local, ROOT, ROOT / "services", ROOT / "services/sahool-platform"]
    deps = os.environ.get("MATRIX_DEPS")
    if deps and service in DEPS:
        paths.insert(0, Path(deps) / DEPS[service])
    if service == "realtime-session":
        paths.append(ROOT / "services/realtime-agent")
    sys.path[:0] = [str(p) for p in paths]
    if service == "mcp_servers":
        import shared

        shared.__path__.append(str(ROOT / "shared"))
    mod = importlib.import_module(module)
    app = mod.create_gateway() if module.endswith("xiaozhi_gateway") else mod.app
    return mod, app


def url_for(row, mod):
    path = row["path"]
    if path == "<dynamic>":
        return mod.transport.path
    samples = {
        "z": "1",
        "x": "0",
        "y": "0",
        "index_name": "ndvi",
        "index": "ndvi",
        "year": "2026",
        "date": "2026-05-12",
        "tenant_id": TENANT,
        "field_id": "matrix-field",
        "run_id": "1",
        "layer": "elevation",
        "tile_size": "256",
    }
    return re.sub(r"\{([^}:]+)(?::[^}]+)?\}", lambda m: samples.get(m[1], OBJECT), path)


async def websocket(app, row, url):
    sent = []

    async def receive():
        return {"type": "websocket.connect"}

    async def send(msg):
        sent.append((msg["type"], msg.get("code")))

    await app(
        {
            "type": "websocket",
            "path": url,
            "raw_path": url.encode(),
            "scheme": "wss",
            "headers": [],
            "query_string": b"",
            "server": ("matrix.invalid", 443),
            "client": ("127.0.0.1", 45301),
            "root_path": "",
            "subprotocols": [],
            "asgi": {"version": "3.0", "spec_version": "2.4"},
        },
        receive,
        send,
    )
    if sent and sent[-1][0] == "websocket.close":
        code = sent[-1][1]
        kind = "dependency" if code in {1011, 1013, 4503} else "denied"
        return evidence(row, kind, None, f"ASGI WebSocket closed {code}")
    return evidence(row, "error", None, "unexpected WebSocket disposition")


def verified_shape(url, data):
    """Check the evidence boundary in addition to HTTP success."""
    if not isinstance(data, dict):
        return False
    if url == "/v1/recommend":
        # Complete simulation inputs but no verified field context: continue
        # planning, withhold the actionable recommendation.
        return (
            data.get("evidence_sufficient") is False
            and "recommendation" in data
            and data["recommendation"] is None
            and data.get("plan", {}).get("best") == "wheat"
        )
    if url == "/v1/plan":
        return data.get("best") == "wheat"
    if url == "/v1/simulate":
        return data.get("yield_kg_ha") == 7600
    if url == "/v1/replay/verify":
        return data.get("verified") is False and data.get("proves_prior_output") is False
    if url == "/graphql":
        return isinstance(data.get("edges"), list)
    return False


def classify(status, handler, registered):
    if 200 <= status < 300:
        return "success"
    if status in (401, 403):
        return "denied"
    if status in (400, 413, 415, 422):
        return "validation"
    if status in (402, 409, 412, 423, 424, 428, 429, 501, 502, 503, 504):
        return "dependency"
    if status in (404, 405) and handler:
        return "contract"
    if status in (307, 308) and registered:
        return "contract"
    return "error"


async def probe(app, mod, client, row, observed, paths):
    url = url_for(row, mod)
    method = row["method"]
    if method == "WEBSOCKET":
        return await websocket(app, row, url)
    headers = {}
    if method == "GET" and not url.startswith(
        ("/health", "/ready", "/metrics", "/runtime-identity")
    ):
        headers.update({"X-Tenant-Id": TENANT, "X-Agent-Token": os.environ["SAHOOL_AGENT_TOKEN"]})
        if row["service"] == "decision-service":
            headers["Authorization"] = "Bearer " + os.environ["DECISION_SERVICE_AUTH_TOKEN"]
        if row["service"] == "field-management-service" and url.startswith(
            "/internal/field-tasks/"
        ):
            headers.update(
                {
                    "X-Field-Tasks-Token": os.environ["FIELD_TASKS_SERVICE_TOKEN"],
                    "X-User-Id": OBJECT,
                    "X-User-Role": "agronomist",
                }
            )
    endpoint = paths.get(row["path"] if row["path"] != "<dynamic>" else url, {}).get(
        method.lower(), {}
    )
    params = {
        spec["name"]: QUERIES[spec["name"]]
        for spec in endpoint.get("parameters", [])
        if spec.get("in") == "query" and spec.get("required") and spec["name"] in QUERIES
    }
    calculation = CALCULATIONS.get((row["service"], url)) if method == "POST" else None
    if calculation is not None:
        headers["X-Tenant-Id"] = TENANT
        headers["X-Agent-Token"] = os.environ["SAHOOL_AGENT_TOKEN"]
    if row["service"] == "decision-service" and url == "/runtime-identity":
        headers["Authorization"] = "Bearer " + os.environ["DECISION_SERVICE_AUTH_TOKEN"]
    observed.clear()
    result = await client.request(
        method,
        url,
        headers=headers,
        params=params,
        **(
            {"json": calculation if calculation is not None else []}
            if method in ("POST", "PUT", "PATCH")
            else {}
        ),
    )
    scope = observed.get("scope", {})
    handler = getattr(scope.get("endpoint"), "__name__", None)
    registered = method.lower() in paths.get(row["path"] if row["path"] != "<dynamic>" else url, {})
    kind = classify(result.status_code, handler, registered)
    detail = "ASGI " + ("handler" if handler else "middleware")
    if handler and handler != row["function"]:
        detail += " alternate=" + handler
    if kind == "dependency" and url == "/runtime-identity" and result.status_code == 503:
        if (
            result.json() != {"detail": "immutable_build_identity_unavailable"}
            or result.headers.get("cache-control") != "no-store"
        ):
            return evidence(row, "error", 503, "identity error envelope")
        detail += " missing immutable image stamp"
    if kind == "success" and calculation is not None:
        data = result.json()
        if not verified_shape(url, data):
            return evidence(row, "error", result.status_code, "unexpected computation result")
        detail += " isolated calculation"
    if kind == "success" and method != "GET" and calculation is None:
        kind = "error"
        detail += " unexpected mutation acceptance"
    if kind == "success" and ("ready" in url or "health" in url):
        try:
            body = result.json()
        except ValueError:
            body = None
        if isinstance(body, dict) and (
            body.get("ready") is False
            or body.get("status") in ("degraded", "unavailable", "not_ready", "unhealthy", "error")
        ):
            kind = "dependency"
            detail += " degraded"
    if result.status_code == 422:
        try:
            errors = result.json().get("detail")
            if isinstance(errors, list):
                missing = [
                    str(e["loc"][-1])
                    for e in errors
                    if e.get("type") == "missing" and e.get("loc") and e["loc"][0] == "query"
                ]
                if missing:
                    detail += " required " + ",".join(missing[:3])
        except (ValueError, KeyError, TypeError, AttributeError):
            pass
    return evidence(row, kind, result.status_code, detail)


async def run(rows):
    mod, app = load(rows[0]["service"], application(rows[0]))
    import httpx

    paths = app.openapi().get("paths", {})
    observed = {}

    async def capture(scope, receive, send):
        observed["scope"] = scope
        await app(scope, receive, send)

    output = []
    async with AsyncExitStack() as stack:
        if rows[0]["service"] in LIFESPAN:
            await stack.enter_async_context(app.router.lifespan_context(app))
        client = await stack.enter_async_context(
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=capture),
                base_url="http://matrix.invalid",
                trust_env=False,
            )
        )
        for row in rows:
            try:
                async with asyncio.timeout(4):
                    output.append(await probe(app, mod, client, row, observed, paths))
            except Exception as exc:
                output.append(
                    evidence(
                        row,
                        "error",
                        None,
                        "ASGI "
                        + type(exc).__name__
                        + " "
                        + traceback.extract_tb(exc.__traceback__)[-1].name,
                    )
                )
    return output


def child():
    rows = json.loads(sys.stdin.read())
    restrict(os.environ.get("MATRIX_PG_SOCKET"))
    os.environ.update(
        {
            "FIELD_TASKS_SERVICE_TOKEN": secrets.token_hex(32),
            "SAHOOL_AGENT_TOKEN": secrets.token_hex(32),
            "DECISION_SERVICE_AUTH_TOKEN": secrets.token_hex(32),
            "SOIL_PROJECTION_WORKER_ENABLED": "false",
            "OFFLINE_MODE": "true",
            "EDGE_SYNC_DIR": str(Path.cwd() / "edge"),
            "KG_SQLITE_PATH": str(Path.cwd() / "graph.sqlite"),
        }
    )
    try:
        result = asyncio.run(run(rows))
    except Exception as exc:
        reason = type(exc).__name__
        if isinstance(exc, ModuleNotFoundError):
            reason += " " + str(exc.name)
        result = [evidence(row, "blocked", None, "startup " + reason) for row in rows]
    Path("result.json").write_text(json.dumps(result), encoding="utf-8")


def worker(rows, options):
    with tempfile.TemporaryDirectory(prefix="sahool-matrix-") as tmp:
        env = {
            "HOME": tmp,
            "PATH": os.environ["PATH"],
            "OPENBLAS_NUM_THREADS": "1",
            "OMP_NUM_THREADS": "1",
            "MKL_NUM_THREADS": "1",
        }
        if options.deps:
            env["MATRIX_DEPS"] = str(options.deps.resolve())
        if options.pg_socket:
            path = options.pg_socket.resolve()
            if (
                not re.fullmatch(r"/tmp/[A-Za-z0-9_.-]+", str(path))
                or not 1 <= options.pg_port <= 65535
            ):
                raise ValueError("expected private test socket and port")
            env["MATRIX_PG_SOCKET"] = str(path / f".s.PGSQL.{options.pg_port}")
            env["DATABASE_URL"] = (
                f"postgresql://sahool_platform@/v8other?host={path}&port={options.pg_port}&default_transaction_read_only=on"
            )
        try:
            subprocess.run(
                [sys.executable, "-I", str(Path(__file__).resolve()), "--child"],
                cwd=tmp,
                input=json.dumps(rows).encode(),
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                env=env,
                check=True,
                timeout=100,
            )
            return json.loads((Path(tmp) / "result.json").read_text(encoding="utf-8"))
        except (subprocess.SubprocessError, OSError) as exc:
            return [evidence(r, "blocked", None, "process " + type(exc).__name__) for r in rows]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--pg-socket", type=Path)
    parser.add_argument("--pg-port", type=int)
    parser.add_argument("--deps", type=Path)
    parser.add_argument("--jobs", type=int, default=2)
    parser.add_argument("--services", nargs="+")
    opt = parser.parse_args()
    selected = inventory()
    if opt.services:
        selected = [r for r in selected if r["service"] in opt.services]
    if not selected or not 1 <= opt.jobs <= 4 or bool(opt.pg_socket) != bool(opt.pg_port):
        parser.error(
            "select declared services, one to four workers and both database arguments or neither"
        )
    with ThreadPoolExecutor(max_workers=opt.jobs) as pool:
        tasks = [pool.submit(worker, rows, opt) for rows in grouped(selected).values()]
        results = []
        for future in tasks:
            items = future.result()
            print(items[0]["service"], Counter(i["kind"] for i in items), flush=True)
            results.extend(items)

    def key(r):
        return tuple(r[k] for k in ("service", "file", "line", "method", "path"))

    index = {key(r): r for r in results}
    assert len(index) == len(selected)
    opt.output.write_text(
        json.dumps([index[key(r)] for r in selected], indent=2) + "\n", encoding="utf-8"
    )
    return 1 if any(r["kind"] in ("blocked", "error") for r in results) else 0


if __name__ == "__main__":
    if sys.argv[1:] == ["--child"]:
        child()
    else:
        raise SystemExit(main())
