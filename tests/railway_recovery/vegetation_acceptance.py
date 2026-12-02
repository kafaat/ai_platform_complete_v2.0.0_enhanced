#!/usr/bin/env python3
"""Manual Vegetation acceptance (HTTP + read-only catalog + rolled-back RLS probe).

Runs ONCE as a manual Railway job in the recovery environment.  It reuses the
pinned core helper (``http_acceptance``: two synthetic owners, MFA, ONE farm) and
the pinned field helper (``raster_field_fixture``: ONE synthetic field A), then
exercises the deployed Vegetation service directly and through the frontend
prefix ``/api/vegetation``.  It has no listener, no scheduler and imports no
application module.  Python stdlib + asyncpg only.

Environment (names only; values are never printed):
  AUTH_BASE_URL PLATFORM_BASE_URL FRONTEND_BASE_URL VEGETATION_BASE_URL
      service origins (http[s]://host[:port], no path)
  DATABASE_URL                 application-role reference (sahool_app)
  EXPECTED_FIELD_TRIGGER_SHA256  must equal the reviewed digest pinned below
  RUN_ID                       fresh, ``sahool-vegetation-<8..64 chars>``
  EXPECTED_JWT_ALGORITHM       ES256 (default)
  RAILWAY_PROJECT_ID / RAILWAY_ENVIRONMENT_ID  Railway-injected, checked exactly

Side effects (honest list): the core creates two owners, two tenants, MFA state,
ONE farm and its FARM_CREATED outbox row; the fixture appends ONE synthetic
field and ONE field_geometry_history row.  The anomaly RLS probe writes inside a
transaction that is ALWAYS rolled back.  Nothing is deleted or reset, assets /
registry / COG / S3 are never written, and no provider, imagery, weather,
processing, notification, /analyze or anomaly-mutation route is called.  There is
NO automatic retry: a failed run leaves its synthetic rows; use a new RUN_ID.

Only one JSON document goes to stdout: fixed error labels, counters, synthetic IDs.
Response bodies, passwords, JWT/TOTP/recovery codes, DB URLs and tracebacks are
never emitted.  Exit code 0 only if every assertion passed.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import sys
import urllib.parse
import uuid
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

PINNED_HELPERS = {
    "http_acceptance.py": "108570726919c30433ea749d61506122c957bcce734f8267f34f7d27372fec78",
    "raster_field_fixture.py": "48262b5b7a270e1751594fa2e8235d7e315ea43591bdbea2d5a1f2117610c112",
}
REVIEWED_TRIGGER_DIGEST = "6beba1d4a54c1dafeb9714d538ce0220c64616dc3259c4a6949296f30460f808"
PROJECT_ID = "bc906195-22f7-4d49-85f5-3e9e61acafec"
ENVIRONMENT_ID = "52d69fd0-3e83-4256-acea-274904d5babc"
RUN_ID_SHAPE = re.compile(r"sahool-vegetation-[A-Za-z0-9._:-]{8,64}\Z")
SCHEMA = "sahool-vegetation-acceptance/v1"

OK_NDVI_CODES = {"NO_PROCESSED_IMAGERY", "NO_VALIDATED_NDVI_ASSET"}
EXPECTED_COLUMNS = [
    (1, "anomaly_ref", "text", True), (2, "tenant_id", "uuid", True),
    (3, "field_id", "text", True), (4, "season_id", "text", True),
    (5, "status", "text", True), (6, "version", "integer", True),
    (7, "task_ref", "text", False), (8, "payload_json", "jsonb", True),
    (9, "created_at", "timestamp with time zone", True),
    (10, "updated_at", "timestamp with time zone", True),
]
_TENANT_EXPR = "(tenant_id = (current_setting('app.current_tenant'::text, true))::uuid)"
EXPECTED_POLICY = ("signal_anomalies_tenant", "*", True, ["0"], _TENANT_EXPR, _TENANT_EXPR)
EXPECTED_CONSTRAINTS = {
    ("signal_anomalies_pkey", "p"): "PRIMARY KEY (anomaly_ref)",
    ("signal_anomalies_status_check", "c"): (
        "CHECK ((status = ANY (ARRAY['detected'::text, 'triaged'::text, "
        "'verification_requested'::text, 'confirmed'::text, 'rejected'::text, "
        "'inconclusive'::text, 'diagnosis_proposed'::text, 'decision_referred'::text, "
        "'resolved'::text])))"
    ),
    ("signal_anomalies_version_check", "c"): "CHECK ((version >= 1))",
}
GEOMETRY = {
    "type": "Polygon",
    "coordinates": [[[-0.0005, -0.0005], [0.0005, -0.0005], [0.0005, 0.0005],
                     [-0.0005, 0.0005], [-0.0005, -0.0005]]],
}


def sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def verify_helper_hashes(require: Any, directory: Path = HERE) -> None:
    for name, digest in PINNED_HELPERS.items():
        try:
            actual = sha256_file(directory / name)
        except OSError:
            actual = ""
        require(actual == digest, "helper_hash_" + name.removesuffix(".py"))


def validate_config(require: Any, env: dict[str, str]) -> dict[str, str]:
    """Pure validation before ANY network or database I/O."""
    require(env.get("RAILWAY_PROJECT_ID") == PROJECT_ID, "config_project_id")
    require(env.get("RAILWAY_ENVIRONMENT_ID") == ENVIRONMENT_ID, "config_environment_id")
    require(env.get("EXPECTED_FIELD_TRIGGER_SHA256") == REVIEWED_TRIGGER_DIGEST,
            "config_trigger_digest")
    require(RUN_ID_SHAPE.fullmatch(env.get("RUN_ID", "")) is not None, "config_run_id_prefix")
    require(env.get("EXPECTED_JWT_ALGORITHM", "ES256") == "ES256", "config_jwt_algorithm")
    dsn = env.get("DATABASE_URL", "")
    require(dsn.startswith(("postgres://", "postgresql://")), "config_database_url")
    return {"run_id": env["RUN_ID"], "dsn": dsn}


# ── pure classification helpers (unit-tested) ───────────────────────────────
def classify_current_ndvi(status: int, body: Any) -> str:
    """Fixed label for GET /v1/ndvi/current/{A} as the owning tenant."""
    detail = body.get("detail") if isinstance(body, dict) else None
    code = detail.get("code") if isinstance(detail, dict) else None
    if status == 424 and isinstance(code, str) and code in OK_NDVI_CODES:
        return "ok"
    if status == 424:
        return "raster_failure_code"
    if status in (502, 503):
        return "field_owner_unavailable_or_contract"
    if status == 200:
        return "unexpected_success"
    return "unexpected_status"


def all_fields_has_field_once(body: Any, field_id: str) -> int:
    rows = body.get("fields") if isinstance(body, dict) else None
    if not isinstance(rows, list):
        return -1
    return sum(1 for r in rows if isinstance(r, dict) and r.get("field_id") == field_id)


def unavailable_row_is_honest(body: Any, field_id: str) -> bool:
    rows = body.get("fields") if isinstance(body, dict) else []
    for r in rows if isinstance(rows, list) else []:
        if isinstance(r, dict) and r.get("field_id") == field_id:
            return (r.get("ndvi") is None and r.get("available") is False
                    and r.get("real_data") is False)
    return False


def tamper(token: str) -> str:
    head, payload, sig = token.split(".")
    flipped = ("A" if sig[0] != "A" else "B") + sig[1:]
    return ".".join((head, payload, flipped))


# ── database gates ──────────────────────────────────────────────────────────
async def catalog_gate(conn: Any, require: Any) -> dict[str, int]:
    """Initial v191 catalog check inside a READ ONLY transaction; any drift fails closed."""
    tx = conn.transaction(readonly=True)
    await tx.start()
    try:
        return await inspect_catalog(conn, require)
    finally:
        await tx.rollback()


async def inspect_catalog(conn: Any, require: Any) -> dict[str, int]:
    """Full identity/role/schema/RLS/policy/constraint/trigger inspection.

    Opens NO transaction: the caller owns it (read-only for the initial gate, the
    locked write transaction for the pre-INSERT re-check).  Any trigger, external or
    internal, fails closed.
    """
    async def q(label: str, sql: str, *args: Any) -> list[Any]:
        try:
            return list(await conn.fetch(sql, *args))
        except Exception:
            require(False, label)
            return []

    role = await q(
        "db_catalog_role",
        "SELECT current_database() d, current_user u, r.rolsuper s, r.rolbypassrls b, "
        "current_setting('row_security') rs, current_setting('session_replication_role') rr "
        "FROM pg_catalog.pg_roles r WHERE r.rolname = current_user",
    )
    row = role[0] if role else None
    require(row is not None and row["d"] == "sahool_recovery" and row["u"] == "sahool_app",
            "db_catalog_identity")
    require(row["s"] is False and row["b"] is False, "db_catalog_role_flags")
    require(row["rs"] == "on" and row["rr"] == "origin", "db_catalog_row_security")
    rel = await q(
        "db_catalog_relation",
        "SELECT c.oid::int8 AS oid, c.relkind::text k, c.relrowsecurity r, "
        "c.relforcerowsecurity f, "
        "has_table_privilege(current_user, c.oid, 'SELECT') s, "
        "has_table_privilege(current_user, c.oid, 'INSERT') i, "
        "has_table_privilege(current_user, c.oid, 'UPDATE') u "
        "FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace "
        "WHERE n.nspname='public' AND c.relname='signal_anomalies'",
    )
    require(len(rel) == 1, "db_catalog_table_present")
    t = rel[0]
    require(t["k"] == "r", "db_catalog_table_regular")
    require(t["r"] is True and t["f"] is True, "db_catalog_rls_force")
    require(t["s"] is True and t["i"] is True and t["u"] is True, "db_catalog_grants")
    oid = t["oid"]
    cols = await q(
        "db_catalog_columns",
        "SELECT a.attnum::int n, a.attname::text name, "
        "pg_catalog.format_type(a.atttypid, a.atttypmod) typ, a.attnotnull nn "
        "FROM pg_catalog.pg_attribute a WHERE a.attrelid=$1::oid AND a.attnum>0 "
        "AND NOT a.attisdropped ORDER BY a.attnum", oid,
    )
    require([(c["n"], c["name"], c["typ"], c["nn"]) for c in cols] == EXPECTED_COLUMNS,
            "db_catalog_columns_exact")
    cons = await q(
        "db_catalog_constraints",
        "SELECT conname::text name, contype::text typ, "
        "pg_catalog.pg_get_constraintdef(oid) def FROM pg_catalog.pg_constraint "
        "WHERE conrelid=$1::oid AND contype <> 'n'", oid,
    )
    require({(c["name"], c["typ"]): c["def"] for c in cons} == EXPECTED_CONSTRAINTS
            and len(cons) == len(EXPECTED_CONSTRAINTS), "db_catalog_constraints_exact")
    pols = await q(
        "db_catalog_policies",
        "SELECT polname::text name, polcmd::text cmd, polpermissive perm, "
        "ARRAY(SELECT x::text FROM unnest(polroles) x) roles, "
        "pg_catalog.pg_get_expr(polqual, polrelid) qual, "
        "pg_catalog.pg_get_expr(polwithcheck, polrelid) chk "
        "FROM pg_catalog.pg_policy WHERE polrelid=$1::oid", oid,
    )
    require(len(pols) == 1 and (pols[0]["name"], pols[0]["cmd"], pols[0]["perm"],
                                list(pols[0]["roles"]), pols[0]["qual"], pols[0]["chk"])
            == EXPECTED_POLICY, "db_catalog_policy_exact")
    trg = await q(
        "db_catalog_triggers",
        "SELECT count(*) FILTER (WHERE NOT tgisinternal) AS ext, "
        "count(*) FILTER (WHERE tgisinternal) AS internal "
        "FROM pg_catalog.pg_trigger WHERE tgrelid=$1::oid", oid,
    )
    require(len(trg) == 1 and trg[0]["ext"] == 0 and trg[0]["internal"] == 0,
            "db_catalog_no_triggers")
    return {"catalog_columns": len(cols), "catalog_policies": len(pols),
            "catalog_constraints": len(cons), "catalog_internal_triggers": 0}


async def rls_probe(conn: Any, require: Any, tenant_a: str, tenant_b: str, field_a: str,
                    tag: str) -> dict[str, int]:
    """Populated-row RLS proof inside a transaction that is ALWAYS rolled back."""
    ref = "syn-rls-" + tag + "-" + uuid.uuid4().hex[:12]
    season = "syn-rls-season-" + tag
    payload = json.dumps({"synthetic": True, "probe": "rls_rollback"}, sort_keys=True)
    state = {"started": False}
    failure: BaseException | None = None

    async def run(label: str, op: Any, *args: Any) -> Any:
        try:
            return await op(*args)
        except Exception:
            require(False, label)

    async def tenant(t: str) -> None:
        await run("db_probe_tenant_context", conn.fetchval,
                  "SELECT set_config('app.current_tenant', $1, true)", t)

    tx = conn.transaction()
    try:
        await run("db_probe_begin", tx.start)
        state["started"] = True
        await run("db_probe_lock_timeout", conn.execute,
                  "SET LOCAL lock_timeout = '5s'")
        await run("db_probe_statement_timeout", conn.execute,
                  "SET LOCAL statement_timeout = '15s'")
        await run("db_probe_table_lock", conn.execute,
                  "LOCK TABLE public.signal_anomalies IN ROW EXCLUSIVE MODE")
        # Same full inspection, now under the lock and immediately before any INSERT.
        await inspect_catalog(conn, require)
        await tenant(tenant_a)
        await run("db_probe_insert_a", conn.execute,
                  "INSERT INTO public.signal_anomalies (anomaly_ref,tenant_id,field_id,season_id,"
                  "status,version,payload_json) VALUES ($1,$2::uuid,$3,$4,'detected',1,$5::jsonb)",
                  ref, tenant_a, field_a, season, payload)
        own = await run("db_probe_read_a", conn.fetchval,
                        "SELECT count(*) FROM public.signal_anomalies WHERE anomaly_ref=$1", ref)
        require(own == 1, "db_probe_owner_reads_own_row")
        await tenant(tenant_b)
        other = await run("db_probe_read_b", conn.fetchval,
                          "SELECT count(*) FROM public.signal_anomalies WHERE anomaly_ref=$1", ref)
        require(other == 0, "db_probe_other_tenant_cannot_read")
        upd = await run("db_probe_update_b", conn.execute,
                        "UPDATE public.signal_anomalies SET status='triaged' WHERE anomaly_ref=$1",
                        ref)
        require(upd == "UPDATE 0", "db_probe_other_tenant_cannot_update")
        sp = conn.transaction()
        await run("db_probe_savepoint", sp.start)
        sqlstate = None
        inserted = False
        try:
            await conn.execute(
                "INSERT INTO public.signal_anomalies (anomaly_ref,tenant_id,field_id,season_id,"
                "status,version,payload_json) VALUES ($1,$2::uuid,$3,$4,'detected',1,$5::jsonb)",
                ref + "-x", tenant_a, field_a, season, payload)
            inserted = True
        except Exception as exc:  # classified by SQLSTATE only, text discarded
            sqlstate = getattr(exc, "sqlstate", None)
        finally:
            await run("db_probe_savepoint_rollback", sp.rollback)
        require(not inserted, "db_probe_cross_tenant_insert_rejected")
        require(sqlstate == "42501", "db_probe_cross_tenant_insert_sqlstate")
    except BaseException as exc:  # noqa: BLE001 - re-raised after rollback
        failure = exc
    finally:
        if state["started"]:
            try:
                await tx.rollback()
            except Exception:
                failure = failure or RuntimeError("db_probe_rollback")
    persisted = -1
    try:
        check = conn.transaction(readonly=True)
        await check.start()
        try:
            await conn.fetchval("SELECT set_config('app.current_tenant', $1, true)", tenant_a)
            persisted = await conn.fetchval(
                "SELECT count(*) FROM public.signal_anomalies WHERE anomaly_ref=$1 OR "
                "anomaly_ref=$2 OR field_id=$3", ref, ref + "-x", field_a)
        finally:
            await check.rollback()
    except Exception:
        persisted = -1
    if failure is not None:
        raise failure
    require(persisted == 0, "db_probe_nothing_persisted_after_rollback")
    return {"rls_probe_assertions": 6, "rls_probe_rows_persisted": 0}


async def final_effects(conn: Any, require: Any, fixture: Any, tenant_a: str,
                        field_a: str) -> dict[str, int]:
    effects = await fixture.verify_no_field_effects(conn, require, tenant_a, field_a)
    tx = conn.transaction(readonly=True)
    await tx.start()
    try:
        await conn.fetchval("SELECT set_config('app.current_tenant', $1, true)", tenant_a)
        row = await conn.fetchrow(
            "SELECT (SELECT count(*) FROM public.raster_assets WHERE tenant_id=$1::uuid "
            "AND field_id=$2) a, (SELECT count(*) FROM public.raster_registry "
            "WHERE tenant_id=$1::uuid AND field_id=$2) r, "
            "(SELECT count(*) FROM public.signal_anomalies WHERE field_id=$2) n",
            tenant_a, field_a)
    except Exception:
        row = None
    finally:
        await tx.rollback()
    require(row is not None and row["a"] == 0, "final_no_raster_assets_for_field")
    require(row["r"] == 0, "final_no_raster_registry_for_field")
    require(row["n"] == 0, "final_no_persisted_anomalies_for_field")
    return dict(effects)


# ── HTTP section ─────────────────────────────────────────────────────────────
def _get(core: Any, http: Any, summary: Any, origin: str, path: str, label: str,
         token: str | None = None, headers: dict[str, str] | None = None) -> Any:
    """GET like core.Http.request, optionally with extra (forged) headers."""
    if not headers:
        return http.request(origin, path, label, token=token)
    import urllib.error
    import urllib.request
    hdrs = {"Accept": "application/json", "Accept-Encoding": "identity",
            "User-Agent": "sahool-synthetic-acceptance/1", **headers}
    if token:
        hdrs["Authorization"] = "Bearer " + token
    summary.http_requests += 1
    summary.last_http = None
    try:
        try:
            stream = http.opener.open(
                urllib.request.Request(origin + path, headers=hdrs, method="GET"),
                timeout=core.HTTP_TIMEOUT_SECONDS)
        except urllib.error.HTTPError as err:
            stream = err
        with stream:
            body = stream.read(core.MAX_RESPONSE_BYTES + 1)
            if len(body) > core.MAX_RESPONSE_BYTES:
                raise core.AcceptanceFailure(label + "_response_too_large")
            resp = core.HttpResponse(stream.code, stream.headers, body)
            summary.last_http = {"step": label, "status": resp.status,
                                 "detail_codes": core.safe_detail_codes(resp)}
            return resp
    except core.AcceptanceFailure:
        raise
    except Exception:
        raise core.AcceptanceFailure(label + "_transport") from None


def _json(resp: Any) -> Any:
    try:
        return json.loads(resp.body)
    except (ValueError, UnicodeError, RecursionError):
        return None


def vegetation_checks(core: Any, http: Any, summary: Any, origin: str, name: str,
                      tok_a: str, tok_b: str, field_a: str, tenant_a: str, season: str) -> None:
    req = summary.require
    p = "veg_" + name + "_"

    def get(path: str, label: str, token: str | None = None, headers: Any = None) -> Any:
        return _get(core, http, summary, origin, path, p + label, token, headers)

    # health (available, not fabricated provenance)
    r = get("/healthz", "healthz")
    req(r.status == 200, p + "healthz_status")
    r = get("/readyz", "readyz")
    body = _json(r)
    req(r.status == 200 and isinstance(body, dict) and body.get("ready") is True
        and body.get("runtime_mode") == "authoritative-raster-only"
        and body.get("router_import_failures") == {}, p + "readyz_contract")
    # registry + JWT enforcement
    for who, tok in (("a", tok_a), ("b", tok_b)):
        r = get("/v1/indicators/registry", "registry_" + who, tok)
        body = _json(r)
        req(r.status == 200 and isinstance(body, dict) and isinstance(body.get("indicators"), (list, dict))
            and "version" in body, p + "registry_" + who + "_contract")
    req(get("/v1/indicators/registry", "registry_missing").status == 401, p + "registry_missing_401")
    req(get("/v1/indicators/registry", "registry_tampered", tamper(tok_a)).status == 401,
        p + "registry_tampered_401")
    # all_fields
    r = get("/v1/all_fields", "all_fields_a", tok_a)
    body = _json(r)
    req(r.status == 200, p + "all_fields_a_status")
    req(all_fields_has_field_once(body, field_a) == 1, p + "all_fields_a_field_once")
    req(unavailable_row_is_honest(body, field_a), p + "all_fields_a_honest_unavailable")
    r = get("/v1/all_fields", "all_fields_b", tok_b)
    req(r.status == 200 and all_fields_has_field_once(_json(r), field_a) == 0,
        p + "all_fields_b_field_absent")
    # current NDVI: honest rejection, never a value
    r = get("/v1/ndvi/current/" + field_a, "current_a", tok_a)
    verdict = classify_current_ndvi(r.status, _json(r))
    req(verdict == "ok", p + "current_a_" + verdict)
    req(get("/v1/ndvi/current/" + field_a, "current_b", tok_b).status == 404, p + "current_b_404")
    req(get("/v1/ndvi/current/" + field_a, "current_missing").status == 401, p + "current_missing_401")
    # forged tenant selectors must not change B's scope
    forged = {"X-Tenant-Id": tenant_a, "X-Forwarded-Tenant": tenant_a}
    q = "?tenant_id=" + urllib.parse.quote(tenant_a)
    r = get("/v1/all_fields" + q, "spoof_all_fields", tok_b, forged)
    req(r.status not in (502, 503), p + "spoof_all_fields_owner_error")
    req(r.status == 200 and all_fields_has_field_once(_json(r), field_a) == 0,
        p + "spoof_all_fields_stays_b")
    r = get("/v1/ndvi/current/" + field_a + q, "spoof_current", tok_b, forged)
    req(r.status not in (502, 503), p + "spoof_current_owner_error")
    req(r.status == 404, p + "spoof_current_stays_b")
    # anomalies list: PostgreSQL pool/SELECT only; HTTP proof of empty list
    path = "/v1/fields/" + field_a + "/signal-anomalies?season_id=" + urllib.parse.quote(season)
    for who, tok in (("a", tok_a), ("b", tok_b)):
        r = get(path, "anomalies_" + who, tok)
        body = _json(r)
        req(r.status == 200 and isinstance(body, dict) and body.get("anomalies") == [],
            p + "anomalies_" + who + "_empty_list")


def frontend_internal_check(http: Any, summary: Any, frontend: str) -> None:
    r = http.request(frontend + "/api/vegetation",
                     "/internal/anomalies/syn-safe-id/verification-context",
                     "veg_frontend_internal_blocked")
    summary.require(r.status == 404, "veg_frontend_internal_404")


# ── orchestration ────────────────────────────────────────────────────────────
async def run(summary: Any, core: Any, fixture: Any, env: dict[str, str]) -> dict[str, Any]:
    out: dict[str, Any] = {"phases": []}
    verify_helper_hashes(summary.require)
    cfg = validate_config(summary.require, env)
    auth = core.origin_env("AUTH_BASE_URL", "config_auth_base_url")
    platform = core.origin_env("PLATFORM_BASE_URL", "config_platform_base_url")
    frontend = core.origin_env("FRONTEND_BASE_URL", "config_frontend_base_url")
    vegetation = core.origin_env("VEGETATION_BASE_URL", "config_vegetation_base_url")
    summary.require(None not in (auth, platform, frontend, vegetation), "config_origins")
    tag = hashlib.sha256(cfg["run_id"].encode("utf-8")).hexdigest()[:20]

    try:
        import asyncpg
    except ImportError:
        summary.require(False, "config_asyncpg_missing")
    try:
        conn = await asyncpg.connect(cfg["dsn"], timeout=10, command_timeout=30)
    except Exception:
        summary.require(False, "db_connect")
    try:
        out["catalog"] = await catalog_gate(conn, summary.require)
        out["phases"].append("catalog_gate")
        inv = await fixture.inventory_and_guard(
            conn, summary.require, env["EXPECTED_FIELD_TRIGGER_SHA256"])
        out["trigger_inventory"] = {k: v for k, v in inv.items()}
        out["phases"].append("trigger_inventory")

        owners: list[Any] = []
        original = core.register_owner

        def capture(http: Any, summ: Any, auth_url: str, owner: Any) -> None:
            original(http, summ, auth_url, owner)
            owners.append(owner)

        core.register_owner = capture
        try:
            core.run(summary)  # unchanged core: 2 owners, MFA, ONE farm
        finally:
            core.register_owner = original
        summary.require(len(owners) == 2, "core_owner_capture")
        owner_a, owner_b = owners
        farm_id = summary.synthetic_ids.get("farm_id")
        summary.require(isinstance(farm_id, str), "core_farm_id")
        out["phases"].append("core")

        field_a = "fld_syn_" + tag
        await fixture.create_field_fixture(conn, summary.require, owner_a.tenant_id,
                                           owner_a.user_id, farm_id, field_a, GEOMETRY,
                                           cfg["run_id"])
        summary.synthetic_ids["field_id"] = field_a
        out["phases"].append("field_fixture")

        http = core.Http(summary)
        season = "syn-season-" + tag
        for name, origin in (("direct", vegetation), ("frontend", frontend + "/api/vegetation")):
            vegetation_checks(core, http, summary, origin, name, owner_a.token, owner_b.token,
                              field_a, owner_a.tenant_id, season)
            out["phases"].append("vegetation_" + name)
        frontend_internal_check(http, summary, frontend)
        out["phases"].append("frontend_internal_blocked")

        out["rls_probe"] = await rls_probe(conn, summary.require, owner_a.tenant_id,
                                           owner_b.tenant_id, field_a, tag)
        out["phases"].append("db_rls_probe_rolled_back")
        out["effects"] = await final_effects(conn, summary.require, fixture,
                                             owner_a.tenant_id, field_a)
        out["phases"].append("final_effects")
    finally:
        fixture.forget_connection(conn)
        try:
            await conn.close(timeout=5)
        except Exception:
            pass
    return out


def main() -> int:
    import http_acceptance as core
    import raster_field_fixture as fixture

    summary = core.Summary()
    extra: dict[str, Any] = {}
    try:
        extra = asyncio.run(run(summary, core, fixture, dict(os.environ)))
    except core.AcceptanceFailure as err:
        summary.fail(err.args[0] if err.args else "internal_error")
    except fixture.FixtureGuardError as err:
        summary.fail(err.args[0] if err.args else "internal_error")
    except KeyboardInterrupt:
        summary.fail("interrupted")
    except BaseException:  # noqa: BLE001 - never emit exception text or traceback
        summary.fail("internal_error")
    doc = summary.result()
    doc["schema"] = SCHEMA
    doc["acceptance"] = {k: v for k, v in extra.items() if k in (
        "phases", "catalog", "trigger_inventory", "rls_probe", "effects")}
    doc["limits"] = ["http_and_database_acceptance_only", "no_analyze_run", "no_assets_written",
                     "farm_created_outbox_row_expected"]
    print(json.dumps(doc, ensure_ascii=True, separators=(",", ":"), sort_keys=True))
    return 0 if not summary.error_labels else 1


if __name__ == "__main__":
    sys.exit(main())
