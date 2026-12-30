"""Loopback-only HTTP qualification of platform and auth, using the strict local PG laboratory.

Use a disposable database. No external destination, production URL, credentials or user data
are accepted. Each invocation commits synthetic rows in this private copy. No raw response,
user identifier, request body or token is exported.
"""

from __future__ import annotations

import argparse
import asyncio
import csv
import json
import logging
import os
import re
import secrets
import socket
import sys
from collections import Counter
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import asyncpg
import httpx
import pyotp
import uvicorn
from cryptography.fernet import Fernet

ROOT = Path(__file__).resolve().parents[2]
PLATFORM = "sahool-platform"
# Baseline of completed cases in V7, keyed on host, verb and exact route template.
DONE = (
    {("auth", "POST", "/v1/auth/" + x) for x in ("login", "refresh")}
    | {
        (PLATFORM, method, "/api/v1/" + path)
        for method in ("GET", "POST")
        for path in (
            "farms",
            "fields",
            "devices",
            "documents",
            "master-data",
            "equipment",
            "inventory/items",
        )
    }
    | {(PLATFORM, "GET", "/api/v1/fields/{field_id}" + s) for s in ("", "/history")}
)


def remaining():
    with (ROOT / "route_inventory.csv").open(encoding="utf-8-sig") as f:
        all_rows = [r for r in csv.DictReader(f) if r["service"] in (PLATFORM, "auth")]
    cases = [r for r in all_rows if (r["service"], r["method"], r["path"]) not in DONE]
    if len(all_rows) - len(cases) != len(DONE):
        raise RuntimeError("baseline_mismatch")
    return cases


def restrict_network(event, args):
    if event == "socket.connect":
        dest = args[1]
        if isinstance(dest, tuple) and dest[0] not in ("127.0.0.1", "::1"):
            raise OSError("external network disabled for test")
    if event == "socket.getaddrinfo" and args[0] not in (None, "localhost", "127.0.0.1", "::1"):
        raise OSError("external lookup disabled for test")


def local_setup(weather):
    host = os.environ.get("PGHOST", "")
    name = os.environ.get("PGDATABASE", "")
    if (
        not __debug__
        or os.environ.get("PGUSER") != "s7admin"
        or not re.fullmatch(r"/tmp/s[78][A-Za-z0-9_-]+", host)
        or not re.fullmatch("v8app[a-z0-9]*", name)
        or os.environ.get("PGPORT") != "55437"
    ):
        raise RuntimeError("private socket database required")
    redis_url = os.environ.get("REDIS_URL", "")
    if not re.fullmatch(r"redis://127\.0\.0\.1:\d{1,5}/1", redis_url):
        raise RuntimeError("private Redis required")
    sys.addaudithook(restrict_network)
    # Clear inherited deployment/provider settings before importing service modules.
    for key in list(os.environ):
        if key not in {
            "PGHOST",
            "PGDATABASE",
            "PGPORT",
            "PGUSER",
            "REDIS_URL",
            "PATH",
            "PYTHONPATH",
            "LD_LIBRARY_PATH",
            "HOME",
            "LANG",
            "TMPDIR",
            "TZ",
        }:
            os.environ.pop(key)
    dsn = f"@/{name}?host={host}&port=55437"
    secret = secrets.token_urlsafe(48)
    os.environ.update(
        SAHOOL_ENV="test",
        JWT_SECRET=secret,
        SAHOOL_JWT_SECRET=secret,
        ENFORCE_SENSITIVE_MFA="true",
        MFA_SECRET_ENCRYPTION_KEY=Fernet.generate_key().decode(),
        DENYLIST_REDIS_URL=redis_url,
        SAHOOL_OWNER_CALLS="required",
        SAHOOL_RATE_LIMIT_PER_MIN="3000",
        DATABASE_URL="postgresql://sahool_auth_api" + dsn,
    )
    if weather:
        os.environ["WEATHER_SERVICE_URL"] = "http://127.0.0.1:32798"
    sys.path[:0] = [str(ROOT), str(ROOT / "services/auth"), str(ROOT / "services/sahool-platform")]
    import main as auth

    os.environ["DATABASE_URL"] = "postgresql://sahool_platform" + dsn
    os.environ["JOBS_DATABASE_URL"] = "postgresql://sahool_platform_jobs" + dsn
    from api import main as platform

    return auth, platform


async def fixtures(auth):
    from mfa_crypto import encrypt_secret

    admin = await asyncpg.connect()
    try:
        assert await admin.fetchval(
            "SELECT current_user='s7admin' AND inet_server_addr() IS NULL AND current_database()=$1",
            os.environ["PGDATABASE"],
        )
        tenant = uuid4()
        ids = {
            k: k[:3] + "_" + uuid4().hex[:12]
            for k in ("farm_id", "field_id", "season_id", "doc_id")
        }
        ids["tenant_id"] = str(tenant)
        actors = {}
        password = secrets.token_urlsafe(24)
        hashed = auth.bcrypt.hashpw(password.encode(), auth.bcrypt.gensalt(10)).decode()
        async with admin.transaction():
            for key in ("owner", "viewer", "other", "agronomist", "worker", "manager"):
                otp = pyotp.random_base32()
                email = uuid4().hex + "@example.org"
                user_id = await admin.fetchval(
                    """INSERT INTO users(email,password_hash,role,full_name,tenant_id,active,mfa_enabled,encrypted_mfa_secret)
                 VALUES ($1,$2,$3,'matrix',$4,true,true,$5) RETURNING id""",
                    email,
                    hashed,
                    "viewer" if key == "other" else key,
                    tenant if key != "other" else uuid4(),
                    encrypt_secret(otp),
                )
                actors[key] = (email, password, otp)
                if key == "owner":
                    ids["user_id"] = str(user_id)
            await admin.execute(
                "INSERT INTO farms(farm_id,tenant_id,name) VALUES($1,$2,'Matrix farm')",
                ids["farm_id"],
                tenant,
            )
            await admin.execute(
                """INSERT INTO fields(field_id,tenant_id,farm_id,name,crop,area_ha,lat,lon)
             VALUES($1,$2,$3,'Matrix field','wheat',2,15.3,44.2)""",
                ids["field_id"],
                tenant,
                ids["farm_id"],
            )
            await admin.execute(
                "INSERT INTO documents(doc_id,tenant_id,field_id,category,title) VALUES($1,$2,$3,'report','Matrix report')",
                ids["doc_id"],
                tenant,
                ids["field_id"],
            )
            await admin.execute(
                "INSERT INTO seasons(season_id,tenant_id,field_id,sowing_date) VALUES($1,$2,$3,CURRENT_DATE-10)",
                ids["season_id"],
                tenant,
                ids["field_id"],
            )
        return ids, actors
    finally:
        await admin.close()


@asynccontextmanager
async def transport(auth, platform):
    calls = []

    async def host(scope, receive, send):
        app = auth.app if scope["path"].startswith("/auth-svc/") else platform.app
        if app is auth.app:
            path = scope["path"].removeprefix("/auth-svc")
            scope = {**scope, "path": path, "raw_path": path.encode()}
        item = {}
        calls.append(item)
        try:

            async def capture(message):
                if message["type"] == "http.response.start":
                    item["handler"] = getattr(scope.get("endpoint"), "__name__", "")
                await send(message)

            await app(scope, receive, capture)
        except Exception as exc:
            item["exception"] = type(exc).__name__
            raise
        finally:
            item["handler"] = getattr(scope.get("endpoint"), "__name__", "")

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        base = f"http://127.0.0.1:{sock.getsockname()[1]}"
        server = uvicorn.Server(
            uvicorn.Config(host, lifespan="off", access_log=False, log_level="critical")
        )
        task = asyncio.create_task(server.serve(sockets=[sock]))
        try:
            async with asyncio.timeout(10):
                while not server.started:
                    if task.done():
                        raise RuntimeError("http_start_failed")
                    await asyncio.sleep(0.02)
            async with httpx.AsyncClient(base_url=base, trust_env=False, timeout=55) as client:
                yield client, calls
        finally:
            server.should_exit = True
            await task


async def sign_in(client, actors):
    tokens = {}
    for key, (email, password, otp) in actors.items():
        res = await client.post(
            "/auth-svc/v1/auth/login",
            json={"email": email, "password": password, "mfa_code": pyotp.TOTP(otp).now()},
        )
        assert res.status_code == 200, (key, res.status_code)
        tokens[key] = {"Authorization": "Bearer " + res.json()["access_token"]}
    return tokens


async def run(args):
    logging.disable(logging.WARNING)
    auth, platform = local_setup(args.weather)
    if args.weather:
        async with httpx.AsyncClient(trust_env=False) as probe:
            status = await probe.get(os.environ["WEATHER_SERVICE_URL"] + "/healthz")
            assert (
                status.status_code == 200
                and status.headers.get("X-Sahool-Weather-Lab") == "synthetic"
            )
    ids, actors = await fixtures(auth)
    async with (
        auth.app.router.lifespan_context(auth.app),
        platform.app.router.lifespan_context(platform.app),
    ):
        from scripts.staging.writer_cutover import check

        for pool, service in ((auth._pool, "auth"), (platform._DB_POOL, PLATFORM)):
            async with pool.acquire() as conn:
                report = await check(conn, service)
                assert report["status"] == "PASS", report["blockers"]
        assert await auth._redis.ping()
        async with transport(auth, platform) as (client, calls):
            tokens = await sign_in(client, actors)
            print("Connected", len(remaining()), flush=True)
            await qualify(args, auth, platform, client, calls, tokens, ids)


def sample(ids):
    today = date.today()
    return {
        **ids,
        "crop": "wheat",
        "crop_id": "wheat",
        "crop_ids": "wheat",
        "zone": "tihama",
        "zone_key": "tihama",
        "region": "al_jawf",
        "variety_id": "wheat_aziz",
        "run_id": 1,
        "view": "observations",
        "lat": 15.3,
        "lon": 44.2,
        "area_ha": 2,
        "country": "YE",
        "month": 5,
        "altitude_m": 1200,
        "location": "Sana'a",
        "year": today.year,
        "method": "drip",
        "previous": "maize",
        "crop_ar": "قمح",
        "current_role": "owner",
        "new_role": "viewer",
        "role": "viewer",
        "permission": "field:view",
        "moisture_pct": 25,
        "sprouted": 80,
        "total": 100,
        "temp_f": 77,
        "humidity_pct": 60,
        "catchment_area_m2": 250,
        "annual_rain_mm": 300,
        "local_rain_mm": 30,
        "ece": 1.2,
        "vwc": 0.23,
        "total_cost": 200,
        "yield_t_per_ha": 2,
        "stage_ar": "النمو",
        "z": 8,
        "x": 159,
        "y": 116,
        "path": "healthz",
        "alias": "sample",
        "revision": 1,
        "date_iso": str(today),
        "end_date": str(today),
        "sowing_date": str(today - timedelta(days=10)),
        "start_date": str(today - timedelta(days=5)),
        "candidate": "wheat",
        "pest": "aphid",
        "current_season": "winter",
        "previous_season": "summer",
    }


def endpoint(case, values, schema):
    method = case["method"] if case["method"] != "ANY" else "GET"
    template = re.sub(r":path}", "}", case["path"])
    path = re.sub(
        r"{([^}]+)}",
        lambda m: str(values.get(m[1], "00000000-0000-4000-8000-000000000888")),
        template,
    )
    spec = schema["paths"].get(template, {}).get(method.lower(), {})
    query = {
        p["name"]: values.get(p["name"], "sample")
        for p in spec.get("parameters", [])
        if p.get("required") and p["in"] == "query"
    }
    if template in ("/api/v1/farm-book/monthly", "/api/v1/farm-book/export"):
        query["month"] = date.today().strftime("%Y-%m")
    if case["service"] == "auth":
        path = "/auth-svc" + path
    return method, path, query


def verdict(case, event, status):
    if status is None:
        return "error"
    if event.get("handler") != case["function"]:
        return "unmatched"
    if status in (401, 403):
        return "denied"
    if status == 404:
        return "not_found"
    if status in (400, 409, 410, 412, 415, 422, 428):
        return "validation"
    if status in (502, 503, 504):
        return "dependency"
    if 200 <= status < 300:
        return "success"
    return "error"


async def invoke(client, calls, case, values, schema, headers=None, payload=None):
    method, path, params = endpoint(case, values, schema)
    before = len(calls)
    status = None
    reason = None
    try:
        res = await client.request(method, path, params=params, headers=headers, json=payload)
        status = res.status_code
        if status == 422:
            detail = res.json().get("detail")
            if isinstance(detail, list):
                reason = ",".join(str(x.get("loc", [""])[-1]) for x in detail if x.get("loc"))[:160]
        if status == 200 and case["function"] == "get_document":
            data = res.json()
            assert data["doc_id"] == values["doc_id"] and datetime.fromisoformat(data["created_at"])
    except httpx.RequestError as err:
        reason = type(err).__name__
    event = calls[before] if len(calls) > before else {}
    kind = verdict(case, event, status)
    return dict(
        kind=kind,
        status=status,
        handler=event.get("handler"),
        note=event.get("exception") or reason or "",
    )


async def ws_flow(client, tokens, ids):
    import websockets

    address = (
        str(client.base_url).rstrip("/").replace("http://", "ws://") + "/api/v1/notifications/ws"
    )
    async with asyncio.timeout(8):
        async with websockets.connect(address, proxy=None) as ws:
            await ws.send(json.dumps({"type": "auth", "token": "invalid"}))
            await ws.wait_closed()
            assert ws.close_code == 1008
        async with websockets.connect(address, proxy=None) as ws:
            await ws.send(
                json.dumps({"type": "auth", "token": tokens["owner"]["Authorization"][7:]})
            )
            assert json.loads(await ws.recv())["type"] == "auth_ok"
            entry = json.loads(await ws.recv())
            assert entry["type"] == "subscribed" and entry["tenant_id"] == ids["tenant_id"]
            await ws.send("ping")
            assert json.loads(await ws.recv())["type"] == "pong"
    return {
        "kind": "success",
        "status": 101,
        "note": "invalid=1008, auth_ok, tenant subscription, pong",
    }


async def document_flow(client, tokens, ids):
    for role in ("viewer", "other"):
        res = await client.get("/api/v1/documents", headers=tokens[role])
        assert res.status_code == 200
        docs = res.json()
        if role == "other":
            assert not docs
        else:
            assert len(docs) == 1 and docs[0]["doc_id"] == ids["doc_id"]
            assert datetime.fromisoformat(docs[0]["created_at"])
    res = await client.get("/api/v1/documents/" + ids["doc_id"], headers=tokens["other"])
    assert res.status_code == 404


# Positive probes are limited to calculations and synthetic tenant records.
# Never request dispatch, real integrations, payment, control, deletion or promotion.
CALCULATIONS = frozenset(
    """
agro/crop-risk agro/plant-soil-feedback agro/plant-soil-feedback/trend agro/crop-rotation
agro/season-comparison agro/decision-playbook astronomical-timing/cross-check
chemical-safety/check confidence/ndvi confidence/irrigation confidence-gate crop-suitability
crop-twin/compose crop-twin/decision-candidate crop-twin/decision crop-twin/decision/profit-aware
data-readiness decision/unified decision/dispatch/evaluate decision/policies/resolve diagnose
drawing-features/validate economics/feasibility escalation/assess fields/{field_id}/etc-dual
evidence/corroborate failures/check farm-ledger/autowrite-preview field-portfolio/optimize field-portfolio/allocate
fields/{field_id}/wind/drift-risk fields/{field_id}/growth-narrative fields/validate-geometry
fields/{field_id}/yield-estimate fields/{field_id}/timeline fields/{field_id}/zones gdd/track
gis/cloud-native/ai-boundary/plan gis/cloud-native/management-zones/summary
gis/cloud-native/phase6/boundaries/extract gis/cloud-native/phase6/management-zones/generate
gis/validate gis/union introduction/field-fit irrigation-method/gross irrigation/mpc/plan
irrigation/mpc/simulate fields/{field_id}/irrigation/mpc/recommendation
fields/{field_id}/irrigation/mpc/hourly-recommendation irrigation/network/feasibility
irrigation-plan irrigation-recommendation fields/{field_id}/irrigation-recommendation
agro/kc-timeseries learning/external-prior-blend lifecycle/validate-transition
fields/{field_id}/ndvi-analysis nutrients/4r-plan outcome/measure
fields/{field_id}/productivity-zones fields/{field_id}/zone-sampling-plan
recommendations recommendations/for-field recommendations/economic-adaptation recommendations/candidates
reports/build salinity/assess scenario/economics scenario/water-twin
scenario/temperature scenario/planting-date scenario/rainfall seed/evaluate-source
simulate/what-if temporal/check temporal/coherence trials/analyze water-balance
water-sensitivity/stress-risk water-sensitivity/integrated-advice fields/{field_id}/water-twin
weather-analytics/analyze weather-analytics/planting-guide fields/{field_id}/yield-interval
""".split()
)
RECORDS = frozenset(
    """
alerts decision/policies harvest-lots farm-book/parties lab/samples irrigation/valves
fields/{field_id}/rotations fields/{field_id}/pins fields/{field_id}/water-ledger
gis/cloud-native/editing-sessions gis/cloud-native/locks
""".split()
)


def payload_for(case, values, schema):
    path = case["path"]
    key = path.removeprefix("/api/v1/")
    if (
        case["method"] != "POST"
        or not path.startswith("/api/v1/")
        or key not in CALCULATIONS | RECORDS
    ):
        return None
    geo = {
        "type": "Polygon",
        "coordinates": [
            [[44.2, 15.3], [44.201, 15.3], [44.201, 15.301], [44.2, 15.301], [44.2, 15.3]]
        ],
    }
    today = str(date.today())
    defaults = {
        **values,
        "name": "Field matrix",
        "chemical": "test",
        "ndvi_value": 0.52,
        "observation_date": today,
        "field_area_ha": 2,
        "ph": 7,
        "ec_dsm": 1.0,
        "field_id": values["field_id"],
        "provided_fields": ["crop", "lat"],
        "t_min_c": 14,
        "t_max_c": 27,
        "temp_shift_c": 1,
        "rain_baseline_mm": 10,
        "rain_scenario_mm": 14,
        "stage_key": "development",
        "depletion_pct": 20,
        "geojson": geo,
        "geometry": geo,
        "feature": {"type": "Feature", "geometry": geo, "properties": {}},
        "net_mm": 10,
        "taw_mm": 100,
        "raw_mm": 40,
        "quantity_kg": 7,
        "harvest_date": today,
        "ledger_date": today,
        "current_date": today,
        "certified": False,
        "previous": {},
        "current": {},
        "crop_grown_in_yemen": True,
        "values": [0.4, 0.5, 0.6],
        "symptoms": ["yellowing"],
        "party_type": "customer",
        "pin_id": "seed-pin",
        "issue_category": "other",
        "latitude": 15.3,
        "longitude": 44.2,
        "lng": 44.2,
        "kind": "soil",
        "severity": "low",
        "alert_type": "weather",
        "from_stage": "planted",
        "to_stage": "growing",
        "actual": 9.5,
        "planned": 10.0,
        "currency": "YER",
        "baseline": {},
        "revenue_date": today,
        "occurred_on": today,
        "operation_type": "irrigation",
        "action_type": "review",
        "risk_level": "low",
        "source": "field",
        "signals": [],
        "temps": [[14, 27], [16, 26]],
        "days": 3,
        "forecast": [{"et0_mm": 4, "rain_mm": 0}],
        "temps_baseline": [22, 23],
        "temps_scenario": [23, 24],
    }
    spec = (
        schema["paths"][path]["post"]
        .get("requestBody", {})
        .get("content", {})
        .get("application/json", {})
        .get("schema", {})
    )
    if "$ref" in spec:
        spec = schema["components"]["schemas"][spec["$ref"].split("/")[-1]]
    data = {}
    for name in spec.get("required", []):
        field = spec.get("properties", {}).get(name, {})
        typ = field.get("type")
        generic = {
            "number": 1.5,
            "integer": 1,
            "string": "sample",
            "array": [],
            "boolean": False,
        }.get(typ, {})
        data[name] = field["enum"][0] if field.get("enum") else defaults.get(name, generic)
    temperatures = [{"t_min_c": 15, "t_max_c": 27}, {"t_min_c": 14, "t_max_c": 28}]
    daily = [{"et0_mm": 4, "kc": 0.85, "rain_mm": 0, "irrigation_mm": 2, "etc_mm": 3.4}]
    calibration = {
        "alerts": {"alert_type": "heat_stress", "severity": "info", "field_id": values["field_id"]},
        "irrigation-recommendation": {"rain_recent_mm": 0, "forecast_rain_mm": 0},
        "water-balance": {"rain_mm": 0},
        "scenario/temperature": {"rain_mm": 0},
        "scenario/planting-date": {"temps_baseline": temperatures, "temps_scenario": temperatures},
        "scenario/water-twin": {"days": daily},
        "economics/feasibility": {"area_ha": 2, "yield_t_per_ha": 3, "price_per_t": 400},
        "fields/{field_id}/etc-dual": {
            "days_after_planting": 10,
            "temp_min_c": 14,
            "temp_max_c": 28,
            "humidity_pct": 55,
            "wind_speed_m_s": 2,
            "solar_radiation_mj_m2": 18,
            "latitude_deg": 15,
            "elevation_m": 900,
            "day_of_year": 180,
        },
        "fields/{field_id}/yield-estimate": {
            "field_id": values["field_id"],
            "crop": "wheat",
            "days_in_growing": 65,
            "avg_ndvi_growing": 0.61,
        },
        "fields/{field_id}/water-ledger": {
            "rain_mm": 0,
            "irrigation_mm": 1,
            "et0_mm": 4,
            "kc": 0.8,
        },
        "fields/{field_id}/water-twin": {
            "taw_mm": 100,
            "raw_mm": 40,
            "daily_rain_mm": 0,
            "daily_etc_mm": 4,
            "initial_depletion_mm": 10,
        },
        "drawing-features/validate": {
            "feature": {
                "type": "Feature",
                "kind": "scout-pin",
                "properties": {},
                "geometry": {"type": "Point", "coordinates": [44, 15]},
            }
        },
        "lifecycle/validate-transition": {"from_stage": "CREATED", "to_stage": "PREPARED"},
        "gdd/track": {"temps": temperatures},
        "lab/samples": {"depth_cm_from": 5, "depth_cm_to": 20, "sampled_on": today},
        "agro/season-comparison": {
            "previous": {"season_id": "previous", "crop_id": "wheat"},
            "current": {"season_id": values["season_id"], "crop_id": "wheat"},
        },
    }
    if key == "crop-twin/decision-candidate":
        data.update(
            field_id=values["field_id"], season_id=values["season_id"], crop="wheat", submit=False
        )
    if "forecast" in data:
        data["forecast"] = daily
    data.update(calibration.get(key, {}))
    return data


async def edits(client, calls, case, values, schema, tokens, extended=False):
    # Deliberate ordering ensures a rejected lock cannot prevent the next owner action.
    root = "/api/v1/gis/cloud-native/"
    path = case["path"].removeprefix(root)
    if path not in (
        "editing-sessions",
        "editing-sessions/undo-redo",
        "locks",
        "locks/{field_id}",
        "cog-registry",
    ):
        return {}
    body = {"field_id": values["field_id"]}
    if path == "editing-sessions/undo-redo":
        body.update(action="push", event={"change": "test"})
    elif path == "cog-registry":
        body.update(
            product_date=str(date.today()),
            index_type="ndvi",
            cog_url="https://example.invalid/blank.tif",
        )
    elif path == "locks/{field_id}":
        body = None
    out = {}
    group = (
        ("agronomist", "worker", "manager")
        if extended
        else ("viewer", "agronomist", "worker", "owner")
    )
    for name in group:
        allowed = name in ("manager", "owner")
        if path == "cog-registry" and allowed:
            continue
        e = await invoke(client, calls, case, values, schema, tokens[name], body)
        assert e["status"] in ((200, 201) if allowed else (403,)), (case["function"], name, e)
        out[name] = e
    assert set(out) == {k for k in group if path != "cog-registry" or k not in ("manager", "owner")}
    return out


async def qualify(args, auth, platform, client, calls, tokens, ids):
    selected = remaining()
    repair = {}
    if args.retry:
        for row in json.loads(args.retry.read_text(encoding="utf-8")):
            failed = {
                name
                for name, e in row["events"].items()
                if e["kind"] in ("unmatched", "error", "validation", "not_found", "dependency")
            }
            if failed:
                repair[row["function"], row["path"]] = failed
        selected = [r for r in selected if (r["function"], r["path"]) in repair]
    if args.only:
        allow = set(args.only.read_text(encoding="utf-8").splitlines())
        selected = [r for r in selected if r["function"] in allow or r["path"] in allow]
        assert selected
    schemas = {"auth": auth.app.openapi(), PLATFORM: platform.app.openapi()}
    values = sample(ids)
    results = []
    if args.phase == "full" and not args.only and not args.retry:
        await document_flow(client, tokens, ids)
        print("documents: visible timestamp, cross-tenant list and detail isolation OK", flush=True)
    for case in selected:
        events = {}
        needed = repair.get(
            (case["function"], case["path"]), {"anonymous", "owner", "post", "viewer", "socket"}
        )
        schema = schemas[case["service"]]
        if args.phase in ("full", "edits", "roles") and case["path"].startswith(
            "/api/v1/gis/cloud-native/"
        ):
            events.update(
                await edits(
                    client, calls, case, values, schema, tokens, extended=args.phase == "roles"
                )
            )
        if case["method"] == "WEBSOCKET":
            if args.phase == "full":
                events["socket"] = await ws_flow(client, tokens, ids)
        else:
            if args.phase in ("full", "business", "linked"):
                data = payload_for(case, values, schema)
                if (
                    data is not None
                    and "post" in needed
                    and case["function"] not in ("upsert_editing_session", "acquire_geometry_lock")
                ):
                    if "viewer" in needed and case["path"].removeprefix("/api/v1/") in RECORDS:
                        events["viewer"] = await invoke(
                            client, calls, case, values, schema, tokens["viewer"], data
                        )
                    events["post"] = await invoke(
                        client, calls, case, values, schema, tokens["owner"], data
                    )
            if "anonymous" in needed and args.phase in ("full", "anonymous", "trace"):
                events["anonymous"] = await invoke(client, calls, case, values, schema)
            if (
                "owner" in needed
                and case["method"] in ("GET", "ANY")
                and args.phase in ("full", "reads", "trace", "linked")
            ):
                events["owner"] = await invoke(client, calls, case, values, schema, tokens["owner"])
        if events:
            results.append({**case, "events": events})
        if events and len(results) % 50 == 0:
            args.output.write_text(json.dumps(results), encoding="utf-8")
            print(len(results), flush=True)
    if args.phase == "roles" and not args.only and not args.retry:
        assert len(results) == 5 and sum(len(row["events"]) for row in results) == 14
    if not results:
        raise ValueError("no applicable cases")
    args.output.write_text(json.dumps(results, indent=2) + "\n", encoding="utf-8")
    if any(e["kind"] in ("unmatched", "error") for r in results for e in r["events"].values()):
        raise RuntimeError("unmatched_handler_or_failed_request")
    print(
        len(results), Counter(x["kind"] for r in results for x in r["events"].values()), flush=True
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--weather", action="store_true")
    parser.add_argument("--only", type=Path)
    parser.add_argument("--retry", type=Path)
    parser.add_argument(
        "--phase",
        default="full",
        choices=("full", "reads", "anonymous", "business", "trace", "edits", "linked", "roles"),
    )
    asyncio.run(run(parser.parse_args()))
