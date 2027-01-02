"""عزل المستأجرين في تسجيل أتمتة الطقس/الصور — لا كتابة عبر مسبح المهامّ (BYPASSRLS).

``POST /api/v1/automation/weather/register`` كان يمرّر ``field_id`` غير مُتحقَّق منه إلى
``weather_automation.register_location_persistent`` الذي يكتب على ``self._pool`` — مسبح
المهامّ (``sahool_jobs``، BYPASSRLS) — بـ``ON CONFLICT (location_key) DO UPDATE SET
field_id=EXCLUDED.field_id``: فيتجاوز سياسة v73 ويستولي مستأجِرٌ على ارتباط موقع حقل
غيره. هذه الاختبارات تثبّت:
  • حقلٌ لا يملكه المستأجِر ⇒ 404 ولا كتابة إطلاقاً (لا ذاكرة ولا قاعدة).
  • الكتابة تمرّ عبر اتّصال المستأجِر (``tenant_connection``) لا عبر مسبح المهامّ.
  • نقطة الصور الشقيقة تتحقّق من الملكيّة قبل الحفظ عبر مسبح المهامّ.
  • عقد معماريّ: لا موجِّه تحت ``api/routers/`` يستدعي مسار الكتابة عبر مسبح المهامّ.
"""

from __future__ import annotations

import ast
import os
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

pytestmark = pytest.mark.unit

_CORE = Path(__file__).resolve().parents[1] / "services" / "sahool-platform"
_ROUTERS = _CORE / "api" / "routers"
_TENANT = "00000000-0000-0000-0000-0000000000a1"


def _load():
    if str(_CORE) not in sys.path:
        sys.path.insert(0, str(_CORE))
    import api.main  # noqa: F401 — يحلّ دورة استيراد الموجِّهات
    import api.routers.automation as automation

    return automation


class _TenantConn:
    def __init__(self, owned: set[str]):
        self.owned = owned
        self.calls: list[tuple[str, tuple]] = []

    async def fetchval(self, sql, *args):
        self.calls.append((sql, args))
        if "FROM fields" in sql:
            field_id, tenant = args
            return 1 if (field_id in self.owned and tenant == _TENANT) else None
        return None

    async def execute(self, sql, *args):
        self.calls.append((sql, args))
        return "SELECT 1"


class _JobsPoolMustNotBeUsed:
    def acquire(self):
        raise AssertionError("مسار الطلب كتب عبر مسبح المهامّ (BYPASSRLS)")


def _user():
    return SimpleNamespace(tenant_id=_TENANT, user_id="u1", role="farmer")


@pytest.fixture
def wired(monkeypatch):
    automation = _load()
    from api.weather_automation import WeatherAutomation

    wa = WeatherAutomation()
    wa.set_pool(_JobsPoolMustNotBeUsed())
    conn = _TenantConn(owned={"f-own"})
    opened: list[object] = []

    @asynccontextmanager
    async def tenant_connection(user):
        opened.append(user)
        yield conn

    monkeypatch.setattr(automation, "weather_automation", wa)
    monkeypatch.setattr(automation, "tenant_connection", tenant_connection)
    return SimpleNamespace(mod=automation, wa=wa, conn=conn, opened=opened)


@pytest.mark.asyncio
async def test_foreign_field_is_rejected_and_nothing_is_written(wired):
    with pytest.raises(HTTPException) as e:
        await wired.mod.weather_register_endpoint(
            lat=15.0, lon=44.0, field_id="f-of-another-tenant", user=_user()
        )
    assert e.value.status_code == 404
    assert not any("weather_register_cell" in sql for sql, _ in wired.conn.calls)
    assert wired.wa.registered_count() == 0


@pytest.mark.asyncio
async def test_owned_field_is_written_on_the_tenant_connection_not_the_jobs_pool(wired):
    out = await wired.mod.weather_register_endpoint(
        lat=15.0, lon=44.0, field_id="f-own", user=_user()
    )
    assert out["registered"] is True and out["field_id"] == "f-own"
    assert wired.opened, "لم يُفتح اتّصال المستأجِر"
    inserts = [
        (s, a)
        for s, a in wired.conn.calls
        if s.startswith("SELECT 1 WHERE public.weather_register_cell")
    ]
    assert len(inserts) == 1
    sql, args = inserts[0]
    # لا سرقة لارتباط صفّ قائم (قد يملكه مستأجِرٌ آخر غير مرئيّ تحت FORCE RLS).
    assert "public.weather_register_cell" in sql and "UPDATE" not in sql
    assert args[-1] == "f-own"
    # الذاكرة تُحدَّث بعد الالتزام فقط.
    assert wired.wa.registered_count() == 1


@pytest.mark.asyncio
async def test_location_without_field_is_refused_before_any_write(wired):
    """صفٌّ بلا ``field_id`` مرئيٌّ لكلّ مستأجِر تحت سياسة v73 (``field_id IS NULL OR …``):
    كان يُكتَب فيُكشَف موقعُ المستأجِر للجميع. الآن 422 قبل فتح أيّ اتّصال."""
    with pytest.raises(HTTPException) as e:
        await wired.mod.weather_register_endpoint(lat=16.0, lon=45.0, field_id=None, user=_user())
    assert e.value.status_code == 422
    assert wired.conn.calls == [] and wired.opened == []
    assert wired.wa.registered_count() == 0


@pytest.mark.asyncio
async def test_imagery_register_rejects_a_foreign_field_before_the_jobs_pool_write(
    wired, monkeypatch
):
    persisted: list[str] = []

    async def register_field_persistent(field_id, bbox, tenant_id=None):
        persisted.append(field_id)

    monkeypatch.setattr(
        wired.mod.imagery_automation, "register_field_persistent", register_field_persistent
    )
    req = SimpleNamespace(field_id="f-of-another-tenant", bbox=[44.0, 15.0, 44.1, 15.1])
    with pytest.raises(HTTPException) as e:
        await wired.mod.imagery_register_field_endpoint(req=req, user=_user())
    assert e.value.status_code == 404
    assert persisted == []


def _router_sources():
    for path in sorted(_ROUTERS.glob("*.py")):
        yield path, path.read_text(encoding="utf-8")


def test_routers_do_not_write_through_the_jobs_pool():
    """الموجِّهات تخدم طلبات مستأجِر: لا تلمس مسبح المهامّ ولا مسار كتابة الطقس المبنيّ عليه."""
    offenders: list[str] = []
    for path, src in _router_sources():
        tree = ast.parse(src)
        for node in ast.walk(tree):
            name = None
            if isinstance(node, ast.Name):
                name = node.id
            elif isinstance(node, ast.Attribute):
                name = node.attr
            elif isinstance(node, ast.alias):
                name = node.name
            if name in {"_JOBS_POOL", "register_location_persistent"}:
                offenders.append(f"{path.name}:{getattr(node, 'lineno', '?')}:{name}")
    assert not offenders, offenders


def test_architecture_guard_sees_the_routers_directory():
    # حارسٌ لا يرى شيئاً يمرّ صامتاً — تأكيد أنّ المجموعة غير فارغة وتشمل automation.
    names = {p.name for p, _ in _router_sources()}
    assert "automation.py" in names and len(names) > 10, os.fspath(_ROUTERS)


# ── قراءة الطقس المُخزَّن: لا تُخدَم إحداثيّةٌ لم يسجّلها مستأجِر المُستدعي ─────────────────
# كانت ``GET /automation/weather/cached`` تقرأ ذاكرة العمليّة المشتركة بمفتاح lat/lon وحده
# لأيّ مستخدم: المستأجِر ب يقرأ طقس حقل أ، و200/404 يكشف أين لمستأجرين آخرين حقول.


def _seed_shared_cache(automation, monkeypatch):
    import time

    from api.weather_automation import CachedWeather, WeatherAutomation

    wa = WeatherAutomation()
    wa._cache[wa._key(15.111, 44.111)] = CachedWeather(
        lat=15.111, lon=44.111, data={"field_hint": "A"}, fetched_at=time.time()
    )
    monkeypatch.setattr(automation, "weather_automation", wa)
    return wa


@pytest.mark.asyncio
async def test_cached_weather_of_an_untracked_cell_is_not_served(monkeypatch):
    automation = _load()
    _seed_shared_cache(automation, monkeypatch)
    asked: list[tuple] = []

    async def tracks(user, lat, lon, *, fetched_at=None):
        asked.append((user.tenant_id, lat, lon))
        return False

    monkeypatch.setattr(automation, "_caller_tracks", tracks)
    out = await automation.weather_cached_endpoint(lat=15.1112, lon=44.1109, user=_user())
    assert out.status_code == 404
    assert b"field_hint" not in out.body
    assert asked == [(_TENANT, 15.1112, 44.1109)]


@pytest.mark.asyncio
async def test_cached_weather_without_a_database_is_503_not_another_tenants_reading(monkeypatch):
    """لا قاعدة ⇒ لا تحقّق من التسجيل ⇒ 503؛ لا قراءةٌ من الذاكرة المشتركة بلا تحقّق."""
    from core.canonical_schemas import UserRole, UserSchema

    automation = _load()
    _seed_shared_cache(automation, monkeypatch)
    viewer = UserSchema(user_id="u-b", tenant_id=_TENANT, role=UserRole.VIEWER, name_ar="")
    with pytest.raises(HTTPException) as e:
        await automation.weather_cached_endpoint(lat=15.111, lon=44.111, user=viewer)
    assert e.value.status_code == 503


@pytest.mark.asyncio
async def test_cached_weather_of_a_tracked_cell_and_for_the_platform_operator(monkeypatch):
    automation = _load()
    _seed_shared_cache(automation, monkeypatch)

    async def tracks(user, lat, lon, *, fetched_at=None):
        return True

    monkeypatch.setattr(automation, "_caller_tracks", tracks)
    out = await automation.weather_cached_endpoint(lat=15.111, lon=44.111, user=_user())
    assert out["found"] is True and out["data"]["field_hint"] == "A"
    monkeypatch.undo()
    _seed_shared_cache(automation, monkeypatch)
    monkeypatch.setattr(automation, "_is_platform_operator", lambda user: True)
    out = await automation.weather_cached_endpoint(lat=15.111, lon=44.111, user=_user())
    assert out["found"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize("warm", [True, False])
@pytest.mark.parametrize("own_row_visible", [True, False])
async def test_weather_conflict_answers_from_the_callers_own_row(
    wired, monkeypatch, warm, own_row_visible
):
    """Since v309 the conflict target is (cell, field): a conflict is this field's own row.

    ``registered`` is read back from the caller's tenant (its field in this cell), the count
    is this tenant's, and memory is left as it was (the cell is already tracked or will be
    on the scheduler's next sync).
    """
    if warm:
        wired.wa.register_location(15.0, 44.0, "first")
    before = dict(wired.wa._locations)
    reads = []
    original_fetchval = wired.conn.fetchval

    async def conflict(sql, *args):
        assert sql.startswith("SELECT 1 WHERE public.weather_register_cell")
        return "SELECT 0"

    async def readback(sql, *args):
        if "weather_automation_locations" not in sql:
            return await original_fetchval(sql, *args)
        if "count(*)" in sql:
            assert args == (_TENANT,)
            return 1 if own_row_visible else 0
        reads.append(args)
        assert "f.tenant_id::text = $2 AND l.field_id = $3" in sql
        return 1 if own_row_visible else None

    monkeypatch.setattr(wired.conn, "execute", conflict)
    monkeypatch.setattr(wired.conn, "fetchval", readback)
    out = await wired.mod.weather_register_endpoint(
        lat=15.0001, lon=44.0001, field_id="f-own", user=_user()
    )
    assert out["registered"] is own_row_visible
    assert out["field_id"] == "f-own"
    assert out["total_registered"] == (1 if own_row_visible else 0)
    assert ("الدورة القادمة" in out["note_ar"]) is own_row_visible
    assert reads == [(wired.wa._key_str(15.0001, 44.0001), _TENANT, "f-own")]
    assert wired.wa._locations == before


@pytest.mark.asyncio
async def test_weather_commit_failure_never_publishes_location(wired, monkeypatch):
    @asynccontextmanager
    async def fail_commit(user):
        yield wired.conn
        raise RuntimeError("commit failed")

    monkeypatch.setattr(wired.mod, "tenant_connection", fail_commit)
    with pytest.raises(HTTPException) as exc:
        await wired.mod.weather_register_endpoint(lat=15, lon=44, field_id="f-own", user=_user())
    assert exc.value.status_code == 503
    assert wired.wa.registered_count() == 0


# ── Lab receipt 1875-v2: the registration answer must not reveal another tenant's cell ──────
# ``weather_automation_locations`` was keyed by the rounded ~110 m cell alone, across tenants,
# and the insert was ``ON CONFLICT (location_key) DO NOTHING``. So ``registered`` was false in a
# cell another tenant already held and true in a free one, and ``total_registered`` (the
# process-wide cell count) rose by 0 or 1 the same way. These tests drive the endpoint against
# a fake database that enforces the conflict target the code's INSERT names (with no target,
# the unique index v309 builds) and RLS-style visibility by tenant, then compare the caller's
# answers with and without a neighbour in the cell.

_TENANT_B = "00000000-0000-0000-0000-0000000000b2"


class _SharedWeatherDb:
    """Rows of every tenant; each ``_TenantView`` sees only its own tenant's rows."""

    def __init__(self, fields: dict[str, str]):
        self.fields = fields  # field_id -> tenant_id
        self.rows: list[dict] = []
        self.unique_key = ("location_key", "field_id")  # uq_weather_automation_locations_cell_field

    def view(self, tenant: str) -> _TenantView:
        return _TenantView(self, tenant)


class _TenantView:
    def __init__(self, db: _SharedWeatherDb, tenant: str):
        self.db = db
        self.tenant = tenant

    def _visible(self, row: dict) -> bool:
        return self.db.fields.get(row["field_id"]) == self.tenant

    async def fetchval(self, sql, *args):
        if "FROM fields" in sql:
            field_id, tenant = args
            return 1 if tenant == self.tenant and self.db.fields.get(field_id) == tenant else None
        assert "weather_automation_locations" in sql, sql
        if "count(" in sql.lower():
            (tenant,) = args
            assert tenant == self.tenant
            return sum(1 for row in self.db.rows if self._visible(row))
        key, tenant, field_id = args
        assert tenant == self.tenant
        hit = any(
            self._visible(row) and row["location_key"] == key and row["field_id"] == field_id
            for row in self.db.rows
        )
        return 1 if hit else None

    async def execute(self, sql, *args):
        assert sql.lstrip().startswith("SELECT 1 WHERE public.weather_register_cell"), sql
        key, lat, lon, field_id = args
        # WITH CHECK of the v73 policy: the field belongs to the writing tenant.
        assert self.db.fields.get(field_id) == self.tenant
        row = {"location_key": key, "lat": lat, "lon": lon, "field_id": field_id}
        # Model the owner's v309 per-field uniqueness. Actual PostgreSQL
        # ownership, retries and conflicts run in test_weather_owner_commands_live_pg.
        columns = self.db.unique_key
        if any(all(other[c] == row[c] for c in columns) for other in self.db.rows):
            return "SELECT 0"
        self.db.rows.append(row)
        return "SELECT 1"


def _tenant_user(tenant: str):
    return SimpleNamespace(tenant_id=tenant, user_id="u-" + tenant[-2:], role="farmer")


def _world(monkeypatch, fields: dict[str, str], db_class=None):
    automation = _load()
    from api.weather_automation import WeatherAutomation

    wa = WeatherAutomation()
    wa.set_pool(_JobsPoolMustNotBeUsed())
    db = (db_class or _SharedWeatherDb)(fields)

    @asynccontextmanager
    async def tenant_connection(user):
        yield db.view(str(user.tenant_id))

    monkeypatch.setattr(automation, "weather_automation", wa)
    monkeypatch.setattr(automation, "tenant_connection", tenant_connection)

    async def register(tenant: str, lat: float, lon: float, field_id: str) -> dict:
        return await automation.weather_register_endpoint(
            lat=lat, lon=lon, field_id=field_id, user=_tenant_user(tenant)
        )

    return SimpleNamespace(db=db, wa=wa, register=register)


_FIELDS = {"fa": _TENANT, "fa-2": _TENANT, "fb": _TENANT_B}


@pytest.mark.asyncio
async def test_registration_answer_is_the_same_with_or_without_another_tenant_in_the_cell(
    monkeypatch,
):
    free = _world(monkeypatch, _FIELDS)
    alone = await free.register(_TENANT_B, 15.0, 44.0, "fb")

    occupied = _world(monkeypatch, _FIELDS)
    # Tenant A holds the same rounded cell, and one more elsewhere, before B arrives.
    assert (await occupied.register(_TENANT, 15.0001, 44.0001, "fa"))["registered"] is True
    assert (await occupied.register(_TENANT, 16.0, 45.0, "fa-2"))["registered"] is True
    beside = await occupied.register(_TENANT_B, 15.0, 44.0, "fb")

    assert beside == alone
    assert alone["registered"] is True
    assert alone["total_registered"] == 1, "B's count is B's registrations, not the platform's"
    assert "الدورة القادمة" in alone["note_ar"]


@pytest.mark.asyncio
async def test_two_tenants_in_one_cell_each_hold_their_own_registration(monkeypatch):
    world = _world(monkeypatch, _FIELDS)
    a = await world.register(_TENANT, 15.0, 44.0, "fa")
    b = await world.register(_TENANT_B, 15.0002, 43.9998, "fb")
    assert a["registered"] is True and b["registered"] is True
    assert a["total_registered"] == 1 and b["total_registered"] == 1
    key = world.wa._key_str(15.0, 44.0)
    assert sorted(r["field_id"] for r in world.db.rows if r["location_key"] == key) == ["fa", "fb"]
    # The scheduler still tracks the cell once: one external fetch per cell, not per tenant.
    assert world.wa.registered_count() == 1


@pytest.mark.asyncio
async def test_same_field_registered_twice_stays_one_row(monkeypatch):
    world = _world(monkeypatch, _FIELDS)
    first = await world.register(_TENANT, 15.0, 44.0, "fa")
    again = await world.register(_TENANT, 15.0004, 44.0004, "fa")
    assert first["registered"] is True and again["registered"] is True
    assert again["total_registered"] == 1
    assert len(world.db.rows) == 1


# ── Verifier mutants on PR #1884: the timing gate, the shared payload and the count ─────────
# A cell's cache is shared by every tenant registered in it (v309). A reading fetched before
# the caller's own registration exists only because a neighbour held the cell, so the cached
# endpoint must date the gate with the reading's own fetch time; the shared payload must not
# carry any field's identity; and the count names the tenant even on a connection without RLS.


def _owner(tenant: str):
    from core.canonical_schemas import UserRole, UserSchema

    return UserSchema(user_id="u-" + tenant[-2:], tenant_id=tenant, role=UserRole.OWNER, name_ar="")


class _DatedRegistrations:
    """Registrations as (location_key, tenant, registered_at epoch); answers the gate's read.

    It applies what the gate's SQL states (the tenant named, and, when a fetch instant is
    given, a registration made no later than that fetch). The SQL itself is witnessed on
    PostgreSQL in ``test_freshness_page_live_pg``.
    """

    def __init__(self, rows: list[tuple[str, str, float]]):
        self.rows = rows
        self.asked: list[tuple] = []

    def view(self, tenant: str):
        db = self

        class _Conn:
            async def fetchval(self, sql, *args):
                assert "weather_automation_locations" in sql and "registered_at" in sql, sql
                key, asked_tenant, fetched_at = args
                db.asked.append((asked_tenant, fetched_at))
                assert asked_tenant == tenant
                hit = any(
                    k == key and t == tenant and (fetched_at is None or at <= fetched_at)
                    for k, t, at in db.rows
                )
                return 1 if hit else None

        return _Conn()


@pytest.mark.asyncio
async def test_cached_weather_fetched_before_the_callers_registration_is_not_served(monkeypatch):
    """M4: B registers beside A after the cell's reading was fetched; C registers in a free
    cell. B must get exactly C's answer (404), not A's earlier reading; A still reads it."""
    import time

    from api.weather_automation import CachedWeather, WeatherAutomation

    automation = _load()
    tenant_c = "00000000-0000-0000-0000-0000000000c3"
    wa = WeatherAutomation()
    fetched = time.time() - 3600
    shared, free = (15.111, 44.111), (15.555, 44.555)
    wa._cache[wa._key(*shared)] = CachedWeather(*shared, {"temperature_c": 30}, fetched)
    db = _DatedRegistrations(
        [
            (wa._key_str(*shared), _TENANT, fetched - 7200),  # A, before the fetch
            (wa._key_str(*shared), _TENANT_B, fetched + 1800),  # B, after it
            (wa._key_str(*free), tenant_c, fetched + 1800),  # C, alone
        ]
    )

    @asynccontextmanager
    async def tenant_connection(user):
        yield db.view(str(user.tenant_id))

    monkeypatch.setattr(automation, "weather_automation", wa)
    monkeypatch.setattr(automation, "tenant_connection", tenant_connection)

    beside = await automation.weather_cached_endpoint(*shared, user=_owner(_TENANT_B))
    alone = await automation.weather_cached_endpoint(*free, user=_owner(tenant_c))
    owner = await automation.weather_cached_endpoint(*shared, user=_owner(_TENANT))

    assert getattr(beside, "status_code", 200) == 404
    assert getattr(alone, "status_code", 200) == 404
    assert beside.body == alone.body
    assert owner["found"] is True and owner["data"] == {"temperature_c": 30}
    # The gate is dated with the reading's own fetch instant, for the tenant asking.
    assert db.asked[0] == (_TENANT_B, fetched)
    assert db.asked[2] == (_TENANT, fetched)


@pytest.mark.asyncio
async def test_refreshed_cell_cache_carries_no_field_identity(monkeypatch):
    """M9: the scheduler's payload is shared by every tenant in the cell, in memory, in the
    persisted cache, and through /weather/cached: it must not name the field that registered."""
    import json

    from api import weather_automation as wa_mod
    from api import weather_service_client as wc

    automation = _load()
    reading = wc.current_from_view(
        {
            "temperature_c": 25.0,
            "humidity_pct": 40.0,
            "wind_speed_ms": 1.0,
            "precipitation_mm": 0.0,
            "cloud_cover_pct": 0.0,
            "weather_code": 0,
            "timestamp": "2026-12-16T00:00:00+00:00",
            "quality_status": "validated",
        }
    )

    # Distinct markers catch a leak from either registration order, including nested data.
    field_a, field_b = "private-field-A-4f9618", "private-field-B-6f120a"
    requested = []

    async def current(lat, lon, **_kw):
        requested.append((lat, lon))
        return reading

    persisted: list[dict] = []

    class _JobsConn:
        async def fetch(self, sql, *args):
            assert sql.startswith("SELECT location_key, lat, lon, field_id"), sql
            rows = [
                {"location_key": "15.0,44.0", "lat": 15.0001, "lon": 44.0001, "field_id": field_a},
                {"location_key": "15.0,44.0", "lat": 15.0002, "lon": 44.0002, "field_id": field_b},
            ]
            return rows if not requested else list(reversed(rows))

        async def execute(self, sql, *args):
            assert sql.startswith("SELECT public.weather_publish_cell"), sql
            persisted.append(json.loads(args[1]))

    class _JobsPool:
        @asynccontextmanager
        async def acquire(self):
            yield _JobsConn()

    monkeypatch.setattr(wc, "current_reading", current)
    wa = wa_mod.WeatherAutomation()
    wa.set_pool(_JobsPool())
    assert (await wa.refresh_all())["refreshed"] == 1

    assert (await wa.refresh_all())["refreshed"] == 1
    assert requested == [(15.0, 44.0), (15.0, 44.0)]
    assert persisted[0] == persisted[1]

    cached = wa.get_cached(15.0, 44.0)
    assert cached is not None and len(persisted) == 2
    for payload in (cached.data, *persisted):
        assert payload["source"] == "weather-service"

    async def tracks(user, lat, lon, *, fetched_at=None):
        return True

    monkeypatch.setattr(automation, "weather_automation", wa)
    monkeypatch.setattr(automation, "_caller_tracks", tracks)
    served = await automation.weather_cached_endpoint(lat=15.0, lon=44.0, user=_owner(_TENANT_B))
    assert served["found"] is True
    for payload in (cached.data, *persisted, served):
        serialized = json.dumps(payload, default=str)
        assert '"field_id"' not in serialized
        assert field_a not in serialized and field_b not in serialized


class _NoRlsWeatherDb(_SharedWeatherDb):
    """A connection that sees every tenant's rows (no RLS): only the SQL's own predicate
    keeps the count to the caller's tenant (defence in depth, M11)."""

    def view(self, tenant: str) -> _TenantView:
        db = self

        class _Unrestricted(_TenantView):
            async def fetchval(self, sql, *args):
                if "count(" not in sql.lower():
                    return await super().fetchval(sql, *args)
                assert "weather_automation_locations" in sql and "JOIN fields" in sql, sql
                named = "f.tenant_id::text = $1" in sql
                return sum(
                    1
                    for row in db.rows
                    if row["field_id"] is not None
                    and (not named or db.fields.get(row["field_id"]) == args[0])
                )

        return _Unrestricted(db, tenant)


@pytest.mark.asyncio
async def test_registration_count_names_the_tenant_even_without_rls(monkeypatch):
    world = _world(monkeypatch, _FIELDS, _NoRlsWeatherDb)
    assert (await world.register(_TENANT, 15.0, 44.0, "fa"))["total_registered"] == 1
    assert (await world.register(_TENANT, 16.0, 45.0, "fa-2"))["total_registered"] == 2
    beside = await world.register(_TENANT_B, 15.0, 44.0, "fb")
    assert beside["registered"] is True
    assert beside["total_registered"] == 1, "a neighbour's rows must not enter B's count"
    assert len(world.db.rows) == 3
