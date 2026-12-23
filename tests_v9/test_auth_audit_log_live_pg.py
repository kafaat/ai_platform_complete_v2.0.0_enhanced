"""R-H3: سجلّ التدقيق الأمنيّ لـauth يصل فعلاً إلى ``auth_audit_log`` (DW-03، v314) — على القاعدة الحقيقيّة.

**العطل المقيس:** من كلّ أحداث auth كانت أربعة أنواعٍ فقط تصل؛ الدخول والتسجيل
والأدوار وكلمات المرور وMFA تضيع صامتةً لثلاثة أسباب مجتمعة:
  1. ``audit_log`` تحت FORCE RLS بـWITH CHECK (v237) يشترط ``tenant_id`` = مستأجِر السياق،
     وauth لا تضبط ``app.current_tenant`` ⇒ كلّ صفّ يحمل ``tenant_id`` يُرفَض.
  2. مواقع النداء تمرّر ``"authenticated"``/``"system"`` إلى عمود ``inet`` ⇒ يُرفَض الصفّ كلّه.
  3. المساعِد يبتلع الخطأ.

يُقاس هنا بالمساعِد الحقيقيّ (``main.audit_log``) على مسبح asyncpg حقيقيّ بدورٍ مقيَّد
(لا بديلَ اتّصال — FAKE-CONNECTION-ENFORCES-NOTHING-01)، والصفوف تُقرأ بالدور المدير.

التشغيل: ``TEST_DATABASE_ADMIN_URL=… TEST_DATABASE_URL=… pytest -m integration``

In CI (step "Auth audit log single writer (DW-03, v314, restricted role)")
``AUTH_AUDIT_LOG_CERTIFICATION_REQUIRED=1`` turns every skip into a failure: no database, no
v314, or a ``TEST_DATABASE_URL`` role that bypasses RLS fails the module instead of a green skip.
"""

from __future__ import annotations

import asyncio
import os
import uuid

import pytest

from tests_v9.service_module import load_service_main

pytestmark = [pytest.mark.integration, pytest.mark.slow]

# Switch read before any import: on a certifying runner a missing dependency must fail the
# module, not importorskip it into a green skip (certification-switch-before-importorskip).
_REQUIRED = os.getenv("AUTH_AUDIT_LOG_CERTIFICATION_REQUIRED") == "1"

try:
    import asyncpg
except ImportError:
    if _REQUIRED:
        raise
    asyncpg = pytest.importorskip("asyncpg", reason="asyncpg غير مثبّت")

_ADMIN_DSN = os.getenv("TEST_DATABASE_ADMIN_URL") or ""
_APP_DSN = os.getenv("TEST_DATABASE_URL") or ""


async def _probe() -> str:
    """Empty when the module can measure: both DSNs, v314 applied, a restricted app role."""
    if not (_ADMIN_DSN and _APP_DSN):
        return "TEST_DATABASE_ADMIN_URL and TEST_DATABASE_URL are both required"
    try:
        app = await asyncpg.connect(_APP_DSN, timeout=5)
    except Exception as exc:  # noqa: BLE001 - any failure means "no database here"
        return f"{type(exc).__name__}: {exc}"
    try:
        if await app.fetchval("SELECT to_regclass('public.auth_audit_log')") is None:
            return "schema not migrated (auth_audit_log missing: v314)"
        priv = await app.fetchrow(
            "SELECT rolsuper, rolbypassrls FROM pg_roles WHERE rolname = current_user"
        )
        if priv["rolsuper"] or priv["rolbypassrls"]:
            return "TEST_DATABASE_URL role bypasses RLS: it cannot measure v314's policy"
    finally:
        await app.close()
    return ""


_WHY = asyncio.run(_probe()) if asyncpg is not None else "asyncpg missing"


@pytest.fixture(autouse=True)
def _database_or_declared_skip():
    if _WHY:
        message = f"auth_audit_log live certification cannot run: {_WHY}"
        if _REQUIRED:
            pytest.fail(message, pytrace=False)
        pytest.skip(f"declared skip (not a pass): {message}")


_CLIENT = "203.0.113.25"


async def _scenario(main):
    admin = await asyncpg.connect(_ADMIN_DSN)
    pool = await asyncpg.create_pool(_APP_DSN, min_size=1, max_size=2, statement_cache_size=0)
    saved = main._pool
    tenant = str(uuid.uuid4())
    marker = f"rh3-{uuid.uuid4().hex[:10]}"
    try:
        role = await pool.fetchval("SELECT current_user")
        priv = await admin.fetchrow(
            "SELECT rolsuper, rolbypassrls FROM pg_roles WHERE rolname=$1", role
        )
        assert priv is not None and not priv["rolsuper"] and not priv["rolbypassrls"], (
            f"الدور {role} يتجاوز RLS ⇒ لا يقيس WITH CHECK"
        )
        user_id = await admin.fetchval(
            "INSERT INTO users (email, password_hash, full_name, tenant_id) "
            "VALUES ($1, 'x', 'R-H3 witness', $2::uuid) RETURNING id",
            f"{marker}@example.invalid",
            tenant,
        )
        main._pool = pool
        results = {
            # register/login: المستأجِر مُمرَّر صراحةً (كانت WITH CHECK ترفضه).
            "login": await main.audit_log(
                "login", user_id, _CLIENT, details=marker, tenant_id=tenant
            ),
            # change_password/MFA/reset: كانت تمرّر وسماً نصّيّاً بدل العنوان، وبلا مستأجِر.
            "mfa_disabled": await main.audit_log("mfa_disabled", user_id, _CLIENT, details=marker),
            "password_reset_confirm": await main.audit_log(
                "password_reset_confirm", user_id, "system", details=marker
            ),
        }
        rows = await admin.fetch(
            "SELECT action, host(ip_address) AS ip, tenant_id::text AS tenant "
            "FROM auth_audit_log WHERE details=$1 ORDER BY id",
            marker,
        )
        # DW-03: nothing reaches the platform's table, and the read view sees auth's rows.
        leaked = await admin.fetchval("SELECT count(*) FROM audit_log WHERE details=$1", marker)
        seen = await admin.fetchval(
            "SELECT count(*) FROM audit_log_all WHERE details=$1 AND source='auth_audit_log'",
            marker,
        )
        assert (leaked, seen) == (0, len(rows)), (leaked, seen)
        return results, [dict(r) for r in rows], tenant
    finally:
        main._pool = saved
        await pool.close()
        await admin.close()


def test_auth_security_events_reach_the_audit_log_with_tenant_and_valid_ip():
    main = load_service_main("services/auth", required_attrs=("audit_log", "_acquire"))
    results, rows, tenant = asyncio.run(_scenario(main))
    by_action = {r["action"]: r for r in rows}
    assert set(by_action) == {"login", "mfa_disabled", "password_reset_confirm"}, rows
    assert all(r["tenant"] == tenant for r in rows), rows
    assert by_action["login"]["ip"] == _CLIENT
    assert by_action["mfa_disabled"]["ip"] == _CLIENT
    assert by_action["password_reset_confirm"]["ip"] is None  # وسمٌ غير عنوان ⇒ NULL لا ضياع
    assert results == dict.fromkeys(results, True)


def test_a_failed_audit_write_is_reported_not_swallowed(caplog):
    """قاعدةٌ ترفض الصفّ (مستأجِرٌ يخالف مستأجِر المستخدم) ⇒ ``False`` + سطر error مرئيّ."""
    main = load_service_main("services/auth", required_attrs=("audit_log", "_acquire"))

    async def run():
        pool = await asyncpg.create_pool(_APP_DSN, min_size=1, max_size=1, statement_cache_size=0)
        saved = main._pool
        main._pool = pool
        try:
            return await main.audit_log("login", None, _CLIENT, tenant_id="not-a-uuid")
        finally:
            main._pool = saved
            await pool.close()

    before = main.AUDIT_WRITE_FAILURES._value.get()
    with caplog.at_level("ERROR"):
        ok = asyncio.run(run())
    assert ok is False
    assert any("audit_log row LOST" in r.getMessage() for r in caplog.records)
    # The loss is counted, not only logged (the ADR-0043 deploy-order note relies on it).
    assert main.AUDIT_WRITE_FAILURES._value.get() == before + 1


def test_auth_audit_rows_are_append_only_and_tenant_scoped():
    """v314 keeps audit_log's guarantees on the new table: no UPDATE/DELETE, RLS by tenant."""

    async def run():
        admin = await asyncpg.connect(_ADMIN_DSN)
        app = await asyncpg.connect(_APP_DSN)
        try:
            mine, other = str(uuid.uuid4()), str(uuid.uuid4())
            marker = f"dw03-{uuid.uuid4().hex[:8]}"
            for tenant in (mine, other):
                await admin.execute(
                    "INSERT INTO auth_audit_log (action, details, tenant_id) "
                    "VALUES ('login', $1, $2::uuid)",
                    marker,
                    tenant,
                )
            with pytest.raises(asyncpg.PostgresError):
                await admin.execute("UPDATE auth_audit_log SET action='x' WHERE details=$1", marker)
            with pytest.raises(asyncpg.PostgresError):
                await admin.execute("DELETE FROM auth_audit_log WHERE details=$1", marker)
            await app.execute("SELECT set_config('app.current_tenant', $1, false)", mine)
            visible = await app.fetch(
                "SELECT tenant_id::text AS t FROM auth_audit_log WHERE details=$1", marker
            )
            return [r["t"] for r in visible], mine
        finally:
            await app.close()
            await admin.close()

    visible, mine = asyncio.run(run())
    assert visible == [mine], visible


def test_the_read_view_applies_the_callers_rls_and_neither_loses_nor_doubles_rows():
    """audit_log_all is security_invoker: a tenant sees its own rows from both tables, once each."""

    async def run():
        admin = await asyncpg.connect(_ADMIN_DSN)
        app = await asyncpg.connect(_APP_DSN)
        try:
            mine, other = str(uuid.uuid4()), str(uuid.uuid4())
            marker = f"dw03v-{uuid.uuid4().hex[:8]}"
            for table in ("audit_log", "auth_audit_log"):
                for tenant in (mine, other):
                    await admin.execute(
                        f"INSERT INTO {table} (action, details, tenant_id) "
                        "VALUES ('login', $1, $2::uuid)",
                        marker,
                        tenant,
                    )
            await app.execute("SELECT set_config('app.current_tenant', $1, false)", mine)
            rows = await app.fetch(
                "SELECT source, tenant_id::text AS t FROM audit_log_all WHERE details=$1 "
                "ORDER BY source",
                marker,
            )
            total = await admin.fetchval(
                "SELECT count(*) FROM audit_log_all WHERE details=$1", marker
            )
            return [(r["source"], r["t"]) for r in rows], total, mine
        finally:
            await app.close()
            await admin.close()

    rows, total, mine = asyncio.run(run())
    assert rows == [("audit_log", mine), ("auth_audit_log", mine)], rows
    assert total == 4  # two tables x two tenants: nothing lost, nothing doubled


def test_auth_audit_log_forces_rls_and_refuses_an_app_insert_for_another_tenant():
    """v314's FORCE ROW LEVEL SECURITY and WITH CHECK, measured: the flag in pg_class, and an
    insert by the app role (NOBYPASSRLS) for a tenant other than its context is refused."""

    async def run():
        admin = await asyncpg.connect(_ADMIN_DSN)
        app = await asyncpg.connect(_APP_DSN)
        try:
            flags = await admin.fetchrow(
                "SELECT relrowsecurity, relforcerowsecurity FROM pg_class "
                "WHERE oid = 'public.auth_audit_log'::regclass"
            )
            mine, other = str(uuid.uuid4()), str(uuid.uuid4())
            marker = f"dw03f-{uuid.uuid4().hex[:8]}"
            await app.execute("SELECT set_config('app.current_tenant', $1, false)", mine)
            refused = None
            try:
                await app.execute(
                    "INSERT INTO auth_audit_log (action, details, tenant_id) "
                    "VALUES ('login', $1, $2::uuid)",
                    marker,
                    other,
                )
            except asyncpg.PostgresError as exc:
                refused = exc.sqlstate
            # The same insert for the context tenant goes through: the refusal is the policy.
            await app.execute(
                "INSERT INTO auth_audit_log (action, details, tenant_id) "
                "VALUES ('login', $1, $2::uuid)",
                marker,
                mine,
            )
            stored = await admin.fetch(
                "SELECT tenant_id::text AS t FROM auth_audit_log WHERE details=$1", marker
            )
            return dict(flags), refused, [r["t"] for r in stored], mine
        finally:
            await app.close()
            await admin.close()

    flags, refused, stored, mine = asyncio.run(run())
    assert flags == {"relrowsecurity": True, "relforcerowsecurity": True}, flags
    assert refused == "42501", f"insert for another tenant was not refused by RLS: {refused}"
    assert stored == [mine], stored


def test_auth_audit_log_policy_admits_tenantless_rows_and_shows_them_to_their_user_only():
    """v314's policy arms one by one, as the restricted role: a row with no tenant (an auth event
    before the tenant is known) may be written (the NULL arm of WITH CHECK), is hidden from a
    tenant context, and is shown to its own user (the user_id arm of USING) and to no other."""

    async def run():
        admin = await asyncpg.connect(_ADMIN_DSN)
        app = await asyncpg.connect(_APP_DSN)
        try:
            mine = str(uuid.uuid4())
            marker = f"dw03n-{uuid.uuid4().hex[:8]}"
            owner = await admin.fetchval(
                "INSERT INTO users (email, password_hash, full_name, tenant_id) "
                "VALUES ($1, 'x', 'DW-03 witness', $2::uuid) RETURNING id",
                f"{marker}@example.invalid",
                mine,
            )
            await app.execute("SELECT set_config('app.current_tenant', $1, false)", mine)
            await app.execute("SELECT set_config('app.current_user_id', '', false)")
            await app.execute("SELECT set_config('app.current_role', '', false)")
            refused = None
            try:
                await app.execute(
                    "INSERT INTO auth_audit_log (action, details, tenant_id) "
                    "VALUES ('login', $1, NULL)",
                    marker,
                )
            except asyncpg.PostgresError as exc:
                refused = exc.sqlstate
            await admin.execute(
                "INSERT INTO auth_audit_log (action, user_id, details, tenant_id) "
                "VALUES ('mfa_disabled', $1, $2, NULL)",
                owner,
                marker,
            )

            async def seen(user_id: str) -> list[str]:
                await app.execute("SELECT set_config('app.current_user_id', $1, false)", user_id)
                rows = await app.fetch(
                    "SELECT action FROM auth_audit_log WHERE details=$1 AND user_id IS NOT NULL",
                    marker,
                )
                return [r["action"] for r in rows]

            visible = {
                "tenant only": await seen(""),
                "own user": await seen(str(owner)),
                "other user": await seen(str(owner + 1_000_000)),
            }
            stored = await admin.fetchval(
                "SELECT count(*) FROM auth_audit_log WHERE details=$1 AND tenant_id IS NULL",
                marker,
            )
            return refused, visible, stored
        finally:
            await app.close()
            await admin.close()

    refused, visible, stored = asyncio.run(run())
    assert refused is None, f"a tenantless auth row was refused ({refused}): the NULL arm"
    assert stored == 2, stored
    assert visible == {
        "tenant only": [],
        "own user": ["mfa_disabled"],
        "other user": [],
    }, visible
