"""Exercise the Flutter client via loopback HTTP against real auth and platform routers.

Run as its own process, with Flutter, Docker (local redis:7-alpine) and TEST_DATABASE_URL
for the strict sahool_platform login, plus TEST_DATABASE_ADMIN_URL for fixture creation
in the same disposable, fully migrated local database. SAHOOL_OWNER_CALLS=required.
No service ports are exposed off loopback. All SQL is rolled back, sequences may advance.
The proxy only mirrors the gateway's /auth path mapping. It is not a gateway test.
"""

from __future__ import annotations

import asyncio
import json
import os
import secrets
import socket
import subprocess
import sys
import tempfile
from contextlib import asynccontextmanager, contextmanager
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import pytest

pytestmark = pytest.mark.unit
ROOT = Path(__file__).resolve().parents[1]
APP = ROOT / "mobile/sahool_app"


@contextmanager
def temporary_redis():
    cid = subprocess.check_output(
        [
            "docker",
            "run",
            "--pull=never",
            "--rm",
            "-d",
            "-p",
            "127.0.0.1::6379",
            "redis:7-alpine",
            "redis-server",
            "--save",
            "",
            "--appendonly",
            "no",
        ],
        text=True,
        encoding="utf-8",
    ).strip()
    try:
        port = int(
            subprocess.check_output(
                ["docker", "port", cid, "6379/tcp"], text=True, encoding="utf-8"
            ).split(":")[-1]
        )
        yield f"redis://127.0.0.1:{port}/0"
    finally:
        subprocess.run(["docker", "stop", "-t", "2", cid], stdout=subprocess.DEVNULL, check=True)


def lab_apps():
    sys.path[:0] = [str(ROOT), str(ROOT / "services/auth"), str(ROOT / "services/sahool-platform")]
    import main as auth
    from api import platform_runtime as runtime
    from api.routers import devices, documents, equipment, farms, fields, inventory, master_data
    from core.authorization import Permission
    from core.canonical_schemas import UserRole

    app = FastAPI()
    for route in (devices, documents, equipment, farms, fields, inventory, master_data):
        app.include_router(route.router)

    def check(permission):
        async def protected(actor=Depends(runtime.require_permission(permission))):
            return actor.role.value

        return protected

    # Exercise the actual role dependency for every permission without invoking
    # any unrelated operation or commanding real equipment.
    for permission in Permission:
        app.add_api_route("/_lab/" + permission.name, check(permission), methods=["GET"])

    # Field writes run their real transaction. Do not contact any external
    # imagery or equipment provider from these isolated client tests.
    async def no_provider(**kwargs):
        return None

    fields._kick_imagery_processing = no_provider
    evidence = []

    async def serve(scope, receive, send):
        dest = app
        if scope["path"].startswith("/auth/"):
            path = "/v1" + scope["path"]
            scope = {**scope, "path": path, "raw_path": path.encode("ascii")}
            dest = auth.app

        async def record(event):
            if event["type"] == "http.response.start" and not scope["path"].startswith("/_lab/"):
                evidence.append(
                    {"method": scope["method"], "path": scope["path"], "status": event["status"]}
                )
            await send(event)

        await dest(scope, receive, record)

    return auth, runtime, UserRole, Permission, serve, evidence


async def sessions(conn, auth, client, roles, permissions):
    from mfa_crypto import encrypt_secret

    secret = secrets.token_urlsafe(24)
    hashed = auth.bcrypt.hashpw(secret.encode(), auth.bcrypt.gensalt(10)).decode()
    home = uuid4()
    sessions = {}
    matrix = {}
    accounts = []
    fixture_ids = []
    for i, role in enumerate([*(r.value for r in roles), "other_tenant"]):
        outside = role == "other_tenant"
        actor = "viewer" if outside else role
        tenant = uuid4() if outside else home
        email = f"lab-{uuid4().hex}@example.org"
        otp = pyotp.random_base32()
        await conn.execute("SELECT set_config('app.current_role','admin',true)")
        user_id = await conn.fetchval(
            """INSERT INTO users(email,password_hash,role,full_name,tenant_id,active,mfa_enabled,encrypted_mfa_secret)
               VALUES($1,$2,$3,$4,$5,true,true,$6) RETURNING id""",
            email,
            hashed,
            actor,
            f"mobile-{i}",
            tenant,
            encrypt_secret(otp),
        )
        accounts.append((role, actor, outside, email, otp))
        fixture_ids.append(user_id)
    await conn.execute("SET LOCAL SESSION AUTHORIZATION sahool_auth_api")
    await verify_login(conn, "sahool_auth_api")
    for role, actor, outside, email, otp in accounts:
        payload = {"email": email, "password": secret}
        denied = await client.post("/auth/login", json=payload)
        assert denied.status_code == 401 and denied.headers.get("x-mfa-required") == "true", (
            role,
            denied.status_code,
        )
        login = await client.post(
            "/auth/login", json={**payload, "mfa_code": pyotp.TOTP(otp).now()}
        )
        assert login.status_code == 200, (role, login.status_code)
        body = login.json()
        sessions[role] = {key: body[key] for key in ("access_token", "refresh_token")}
        if outside:
            continue
        matrix[role] = {"allowed": [], "denied": []}
        for permission in permissions:
            response = await client.get(
                "/_lab/" + permission.name,
                headers={"Authorization": "Bearer " + body["access_token"]},
            )
            assert response.status_code in (200, 403), (role, permission, response.status_code)
            if response.status_code == 200:
                assert response.json() == actor
            matrix[role]["allowed" if response.status_code == 200 else "denied"].append(
                permission.value
            )
    baseline = json.loads(
        Path(__file__).with_name("mobile_role_policy.json").read_text(encoding="utf-8")
    )
    if {role: sorted(entries["allowed"]) for role, entries in matrix.items()} != baseline:
        raise RuntimeError("Role grants drifted from reviewed role policy")
    return sessions, matrix, fixture_ids


async def run_flutter(url, sessions):
    with tempfile.TemporaryDirectory(prefix="mobile-roles-") as folder:
        f = Path(folder) / "sessions.json"
        f.write_text(json.dumps({"url": url, "roles": sessions}), encoding="utf-8")
        f.chmod(0o600)
        env = {
            k: os.environ[k]
            for k in ("PATH", "HOME", "PUB_CACHE", "FLUTTER_ROOT", "LANG")
            if k in os.environ
        }
        env.update(MOBILE_ROLE_LAB=str(f), FLUTTER_SUPPRESS_ANALYTICS="true", CI="true")
        child = await asyncio.create_subprocess_exec(
            "flutter",
            "test",
            "--no-pub",
            "--reporter=expanded",
            "test/live/mobile_roles_test.dart",
            cwd=APP,
            env=env,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
        try:
            out, _ = await asyncio.wait_for(child.communicate(), timeout=240)
        finally:
            if child.returncode is None:
                child.kill()
                await child.wait()
        result = Path(folder) / "report.json"
        if not result.is_file():
            for line in out.decode(errors="replace").splitlines():
                if "mobile_roles_test.dart:" in line and "Error:" in line:
                    print(line)
            raise RuntimeError("No Flutter client result")
        data = json.loads(result.read_text(encoding="utf-8"))
        if child.returncode != 0 or data["errors"]:
            print(data["errors"])
            raise RuntimeError("Flutter role checks failed")
        return data["checks"]


async def verify_login(conn, expected):
    runtime = {"sahool_auth_api": "auth", "sahool_platform": "sahool-platform"}[expected]
    safe = await conn.fetchval(
        """
        SELECT session_user = current_user AND current_user=$1
            AND NOT (rolsuper OR rolbypassrls OR rolcreaterole OR rolcreatedb OR rolreplication)
        FROM pg_roles WHERE rolname=current_user""",
        expected,
    )
    if not safe:
        raise RuntimeError("Unexpected database role")
    registry = json.loads(
        (ROOT / "docs/architecture/embedded_writer_commands.json").read_text(encoding="utf-8")
    )
    targets = [r["table"] for r in registry["records"] if r["runtime"] == runtime]
    if expected == "sahool_platform":
        targets += ["iot_devices", "device_telemetry"]
    if not targets:
        raise RuntimeError("No protected tables in scope")
    for table in targets:
        if await conn.fetchval(
            """SELECT has_any_column_privilege($1::text,'INSERT,UPDATE')
                  OR has_table_privilege($1::text,'DELETE,TRUNCATE')""",
            table,
        ):
            raise RuntimeError(f"Unexpected direct DML for {expected} on {table}")


@asynccontextmanager
async def transaction(key):
    db = await asyncpg.connect(os.environ[key], timeout=5)
    tx = db.transaction()
    await tx.start()
    try:
        yield LiveConnection(db)
    finally:
        await tx.rollback()
        await db.close()


async def probe():
    auth, runtime, roles, permissions, app, evidence = lab_apps()
    async with (
        transaction("TEST_DATABASE_ADMIN_URL") as auth_conn,
        transaction("TEST_DATABASE_URL") as conn,
        redis.from_url(os.environ["REDIS_URL"], decode_responses=True) as cache,
    ):
        assert await cache.ping()
        await verify_login(conn, "sahool_platform")
        for table in [
            "users",
            "fields",
            "farms",
            "master_data",
            "documents",
            "equipment",
            "iot_devices",
            "inventory_items",
        ]:
            assert await conn.fetchval("SELECT row_security_active($1::text::regclass)", table), (
                table
            )
        # Serial requests share the disposable transaction; normal request
        # scope and SQL authorization still run via each service's own helpers.
        auth._pool = auth_conn
        runtime._DB_POOL = conn
        auth._redis = cache
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            url = f"http://127.0.0.1:{sock.getsockname()[1]}"
            server = uvicorn.Server(
                uvicorn.Config(app, log_level="critical", lifespan="off", access_log=False)
            )
            task = asyncio.create_task(server.serve(sockets=[sock]))
            try:
                for _ in range(100):
                    if server.started:
                        break
                    await asyncio.sleep(0.05)
                assert server.started
                async with httpx.AsyncClient(base_url=url, trust_env=False) as client:
                    assert (await client.get("/api/v1/fields")).status_code == 401
                    signed, results, fixture_ids = await sessions(
                        auth_conn, auth, client, roles, permissions
                    )
                    print("Login and role matrix ready", len(results), len(permissions), flush=True)
                    before = len(evidence)
                    mobile = await run_flutter(url, signed)
                    requests = evidence[before:]
                    if sum(r["path"] == "/v1/auth/refresh" for r in requests) != len(signed):
                        raise RuntimeError("Refresh was not coalesced")
                    if not requests or not mobile or any(r["status"] >= 500 for r in requests):
                        raise RuntimeError("No qualifying client evidence")
            finally:
                server.should_exit = True
                await task
        # Inspect only the synthetic IDs after both HTTP listeners have stopped.
        # Keep the auth runtime append-only; service credentials never read the audit table.
        await auth_conn.execute("SET LOCAL SESSION AUTHORIZATION DEFAULT")
        audit = await auth_conn.fetch(
            """SELECT user_id FROM auth_audit_log WHERE action='login'
               AND user_id=ANY($1::integer[])""",
            fixture_ids,
        )
        if sorted(r["user_id"] for r in audit) != sorted(fixture_ids):
            raise RuntimeError("Each successful login requires its own durable audit insert")
    return {
        "login_audit_inserts": len(audit),
        "scope": "loopback_auth_and_platform_routers_flutter_tester",
        "strict_owner_calls": True,
        "database_roles": ["sahool_platform", "sahool_auth_api"],
        "external_imagery_disabled": True,
        "external_deployment": False,
        "android_or_ios_device": False,
        "native_secure_storage": False,
        "credentials": "synthetic users with encrypted TOTP, disposable Redis and rolled-back PostgreSQL",
        "login_and_mfa": evidence[:before],
        "dependency_matrix": results,
        "flutter_results": mobile,
        "flutter_http": requests,
    }


def local_db(dsn):
    url = urlsplit(dsn)
    query = parse_qs(url.query)
    if set(query) - {"host", "port"} or url.scheme not in {"postgres", "postgresql"}:
        return False
    hosts = query.get("host", [url.hostname])
    return (
        len(hosts) == 1
        and bool(hosts[0])
        and (hosts[0] in ("127.0.0.1", "::1") or hosts[0].startswith("/"))
    )


def test_local_database_is_required_even_for_a_loopback_proxy():
    assert local_db("postgresql://127.0.0.1/lab")
    assert local_db("postgresql:///lab?host=/tmp/lab")
    assert not local_db("postgresql://remote.invalid/lab")
    assert not local_db("postgresql://127.0.0.1/lab?host=remote.invalid")
    assert not local_db("postgresql:///lab?host=/tmp/lab&host=remote.invalid")


def main():
    if not __debug__ or os.environ.get("SAHOOL_OWNER_CALLS") != "required":
        raise SystemExit("Requires assertions and SAHOOL_OWNER_CALLS=required")
    if any(
        not local_db(os.environ.get(k, ""))
        for k in ("TEST_DATABASE_URL", "TEST_DATABASE_ADMIN_URL")
    ):
        raise SystemExit("Only local test databases are supported.")
    key = secrets.token_urlsafe(48)
    with temporary_redis() as redis_url:
        os.environ.update(
            SAHOOL_ENV="test",
            JWT_SECRET=key,
            SAHOOL_JWT_SECRET=key,
            JWT_PRIVATE_KEY="",
            JWT_PUBLIC_KEY="",
            ENFORCE_SENSITIVE_MFA="true",
            MFA_SECRET_ENCRYPTION_KEY=Fernet.generate_key().decode(),
            REDIS_URL=redis_url,
            DENYLIST_REDIS_URL=redis_url,
        )
        output = asyncio.run(probe())
        print("ROLE_REPORT=" + json.dumps(output, ensure_ascii=False))


if __name__ == "__main__":
    # Keep optional live-lab dependencies out of normal pytest collection.
    import asyncpg
    import httpx
    import pyotp
    import redis.asyncio as redis
    import uvicorn
    from cryptography.fernet import Fernet
    from fastapi import Depends, FastAPI
    from live_connection import LiveConnection

    main()
