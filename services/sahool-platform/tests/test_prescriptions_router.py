"""اختبارات وحدة لموجِّه الوصفات اليدويّة (v95 — Manual VRT Prescriptions).

صدق: مسار كتابة/قراءة DB الفعليّ تكامليّ (يتطلّب Postgres+RLS — كـscouting_pins).
هنا نختبر وحدويّاً ما يُتحقَّق حتميّاً بلا قاعدة حيّة:

  • نقاوة المُحوِّل ``_row_to_prescription`` (تطبيع الصفّ، تفكيك zones JSONB نصّاً،
    تنسيق created_at ISO) — مطابقة الحفظ↔القراءة.
  • سرد بقاعدة معطَّلة ⇒ قائمة فارغة صادقة + سبب (لا اختراع وصفات).
  • السرد بمحاكاة ``tenant_connection`` (RLS) يُرجِع ما يُعيده الاتّصال فقط — والعزل
    بالمستأجِر يُفرَض على مستوى الاتّصال (SET app.current_tenant) لا في SQL.
  • توصيل الموجِّه: النقطتان مُضمَّنتان بأفعال HTTP الصحيحة (POST/GET) وأذونات
    FIELD_EDIT/FIELD_VIEW.
"""

from __future__ import annotations

import api.main  # noqa: F401 — تهيئة api.main قبل استيراد الموجِّه
import pytest
from api.routers import prescriptions as rx

pytestmark = pytest.mark.unit


# ─── المُحوِّل النقيّ ─────────────────────────────────────────────


def test_row_to_prescription_maps_fields_and_parses_zones_json():
    """يطبّع الصفّ ويفكّك zones إن عادت نصّاً (asyncpg JSONB) وينسّق created_at ISO."""

    class _DT:
        def isoformat(self):
            return "2026-06-22T10:00:00+00:00"

    row = {
        "prescription_id": "rx_1",
        "field_id": "fld_1",
        "name": "وصفة قمح",
        "product_type": "seed",
        "zones": '[{"geometry": {"type": "Polygon"}, "rate": 450, "unit": "seeds/m2"}]',
        "created_by": "user_1",
        "created_at": _DT(),
    }
    out = rx._row_to_prescription(row)
    assert out["prescription_id"] == "rx_1"
    assert out["field_id"] == "fld_1"
    assert out["name"] == "وصفة قمح"
    assert out["product_type"] == "seed"
    assert out["created_by"] == "user_1"
    assert out["created_at"] == "2026-06-22T10:00:00+00:00"
    assert isinstance(out["zones"], list) and len(out["zones"]) == 1
    assert out["zones"][0]["rate"] == 450
    assert out["zones"][0]["unit"] == "seeds/m2"


def test_row_to_prescription_accepts_already_parsed_zones_list():
    """zones قائمةً أصلاً (mock) تُمرَّر كما هي؛ created_at نصّاً يُمرَّر كما هو."""
    row = {
        "prescription_id": "rx_2",
        "field_id": "fld_2",
        "name": "تسميد",
        "product_type": "fertility",
        "zones": [{"geometry": {"type": "Polygon"}, "rate": 120, "unit": "kg/ha"}],
        "created_by": None,
        "created_at": "2026-01-01T00:00:00+00:00",
    }
    out = rx._row_to_prescription(row)
    assert out["zones"][0]["unit"] == "kg/ha"
    assert out["created_at"] == "2026-01-01T00:00:00+00:00"
    assert out["created_by"] is None


def test_row_to_prescription_malformed_zones_falls_back_to_empty():
    """zones نصّاً تالفاً ⇒ قائمة فارغة (لا انهيار، لا اختراع مناطق)."""
    row = {
        "prescription_id": "rx_3",
        "field_id": "fld_3",
        "name": "x",
        "product_type": "seed",
        "zones": "{not json",
        "created_by": "u",
        "created_at": "",
    }
    out = rx._row_to_prescription(row)
    assert out["zones"] == []


# ─── السرد: قاعدة معطّلة ⇒ فارغ صادق ────────────────────────────


async def test_list_prescriptions_db_disabled_returns_empty_with_reason(monkeypatch):
    """``_DB_POOL is None`` ⇒ قائمة فارغة + note_ar (لا وصفات مخترَعة، لا 500)."""
    monkeypatch.setattr(rx.platform_runtime, "_DB_POOL", None)
    out = await rx.list_prescriptions(field_id="fld_x", user=object())
    assert out["field_id"] == "fld_x"
    assert out["prescriptions"] == []
    assert out["total"] == 0
    assert "note_ar" in out


# ─── السرد: محاكاة tenant_connection (RLS) ───────────────────────


class _FakeConn:
    """اتّصال وهميّ: fetch يُرجِع صفوفاً مُهيّأة، fetchval (assert_field) ⇒ 1."""

    def __init__(self, rows):
        self._rows = rows

    async def fetchval(self, *a, **k):
        return 1  # الحقل ضمن المستأجِر

    async def fetch(self, *a, **k):
        return self._rows


class _FakeCtx:
    def __init__(self, conn):
        self._conn = conn

    async def __aenter__(self):
        return self._conn

    async def __aexit__(self, *a):
        return False


async def test_list_prescriptions_maps_rows_from_connection(monkeypatch):
    """السرد يُرجِع فقط ما يعيده الاتّصال (المُرشَّح بـRLS) عبر المُحوِّل النقيّ."""
    rows = [
        {
            "prescription_id": "rx_a",
            "field_id": "fld_1",
            "name": "أ",
            "product_type": "seed",
            "zones": [{"geometry": {"type": "Polygon"}, "rate": 400, "unit": "seeds/m2"}],
            "created_by": "u1",
            "created_at": "2026-06-22T10:00:00+00:00",
        }
    ]
    monkeypatch.setattr(rx.platform_runtime, "_DB_POOL", object())  # مُفعَّل (مسار القاعدة)
    monkeypatch.setattr(rx, "tenant_connection", lambda user: _FakeCtx(_FakeConn(rows)))

    async def _ok_assert(conn, field_id):
        return None

    monkeypatch.setattr(rx, "_assert_field_in_tenant", _ok_assert)
    out = await rx.list_prescriptions(field_id="fld_1", user=object())
    assert out["total"] == 1
    assert out["prescriptions"][0]["prescription_id"] == "rx_a"
    assert out["prescriptions"][0]["zones"][0]["rate"] == 400


async def test_list_prescriptions_tenant_isolation_empty_when_no_rows(monkeypatch):
    """مستأجِر بلا صفوف (RLS يرشّح) ⇒ قائمة فارغة صادقة (لا تسريب)."""
    monkeypatch.setattr(rx.platform_runtime, "_DB_POOL", object())
    monkeypatch.setattr(rx, "tenant_connection", lambda user: _FakeCtx(_FakeConn([])))

    async def _ok_assert(conn, field_id):
        return None

    monkeypatch.setattr(rx, "_assert_field_in_tenant", _ok_assert)
    out = await rx.list_prescriptions(field_id="fld_other", user=object())
    assert out["prescriptions"] == []
    assert out["total"] == 0


# ─── الحفظ: التحقّق ومحاكاة الإدراج ──────────────────────────────


async def test_create_prescription_rejects_unknown_product_type():
    """نوع منتج غير مدعوم ⇒ 422 (يدويّ صرف — لا يتجاوز ما تنتجه الواجهة)."""
    from fastapi import HTTPException

    req = rx.PrescriptionCreateRequest(
        prescription_id="rx_1", name="x", product_type="pesticide", zones=[]
    )
    with pytest.raises(HTTPException) as ei:
        await rx.create_prescription(req=req, field_id="fld_1", user=object())
    assert ei.value.status_code == 422


async def test_create_prescription_db_disabled_returns_503(monkeypatch):
    """قاعدة معطّلة ⇒ 503 موثَّق (لا ادّعاء حفظ)."""
    from fastapi import HTTPException

    monkeypatch.setattr(rx.platform_runtime, "_DB_POOL", None)
    req = rx.PrescriptionCreateRequest(
        prescription_id="rx_1", name="x", product_type="seed", zones=[]
    )
    with pytest.raises(HTTPException) as ei:
        await rx.create_prescription(req=req, field_id="fld_1", user=object())
    assert ei.value.status_code == 503


async def test_create_prescription_persists_and_returns_payload(monkeypatch):
    """الحفظ يُدرِج (مُعامَل) ويُرجِع الوصفة مع persisted=True."""

    captured = {}

    class _WConn:
        # INSERT ... RETURNING via fetchval: capture it and return the id (row inserted).
        async def fetchval(self, sql, *args, **k):
            if "INSERT INTO prescriptions" in sql:
                captured["sql"] = sql
                captured["args"] = args
                return args[0]  # prescription_id ⇒ a real insert happened
            return 1

    class _User:
        tenant_id = "11111111-1111-1111-1111-111111111111"
        user_id = "user_1"

    monkeypatch.setattr(rx.platform_runtime, "_DB_POOL", object())
    monkeypatch.setattr(rx, "tenant_connection", lambda user: _FakeCtx(_WConn()))

    async def _ok_assert(conn, field_id):
        return None

    monkeypatch.setattr(rx, "_assert_field_in_tenant", _ok_assert)
    req = rx.PrescriptionCreateRequest(
        prescription_id="rx_1",
        name="وصفة قمح",
        product_type="seed",
        zones=[rx.PrescriptionZone(geometry={"type": "Polygon"}, rate=450, unit="seeds/m2")],
    )
    out = await rx.create_prescription(req=req, field_id="fld_1", user=_User())
    assert out["persisted"] is True and out["idempotent_replay"] is False
    assert out["prescription_id"] == "rx_1"
    assert out["field_id"] == "fld_1"
    assert out["zones"][0]["rate"] == 450
    # INSERT ... RETURNING (بارامتريّ، لا حقن) — القيم تُمرَّر كوسائط.
    assert "ON CONFLICT (prescription_id) DO NOTHING" in captured["sql"]
    assert "RETURNING prescription_id" in captured["sql"]
    assert "rx_1" in captured["args"]


def _stored_row(**over):
    row = {
        "prescription_id": "rx_1",
        "field_id": "fld_1",
        "season_id": None,
        "season_resolution_status": "unresolved",
        "name": "وصفة قمح",
        "product_type": "seed",
        # rate is a float field ⇒ what gets stored (json of model_dump) is 450.0, not 450.
        "zones": [{"geometry": {"type": "Polygon"}, "rate": 450.0, "unit": "seeds/m2"}],
        "created_by": "user_1",
        "created_at": "2026-06-22T10:00:00+00:00",
    }
    row.update(over)
    return row


def _conflict_conn(existing_row):
    """A connection whose INSERT conflicts (fetchval→None) and whose read-back
    (fetchrow) returns ``existing_row`` (None ⇒ invisible/cross-tenant)."""

    class _CConn:
        async def fetchval(self, sql, *args, **k):
            if "INSERT INTO prescriptions" in sql:
                return None  # ON CONFLICT DO NOTHING ⇒ no row inserted
            return 1

        async def fetchrow(self, *a, **k):
            return existing_row

    return _CConn()


async def _make_req(**over):
    kw = dict(
        prescription_id="rx_1",
        name="وصفة قمح",
        product_type="seed",
        zones=[rx.PrescriptionZone(geometry={"type": "Polygon"}, rate=450, unit="seeds/m2")],
    )
    kw.update(over)
    return rx.PrescriptionCreateRequest(**kw)


class _U:
    tenant_id = "11111111-1111-1111-1111-111111111111"
    user_id = "user_1"


async def test_create_prescription_idempotent_replay_returns_persisted_false(monkeypatch):
    """Same id + same content ⇒ NOT a new write: persisted=False, returns the stored row."""
    monkeypatch.setattr(rx.platform_runtime, "_DB_POOL", object())
    monkeypatch.setattr(
        rx, "tenant_connection", lambda user: _FakeCtx(_conflict_conn(_stored_row()))
    )

    async def _ok_assert(conn, field_id):
        return None

    monkeypatch.setattr(rx, "_assert_field_in_tenant", _ok_assert)
    out = await rx.create_prescription(req=await _make_req(), field_id="fld_1", user=_U())
    assert out["persisted"] is False and out["idempotent_replay"] is True
    assert out["prescription_id"] == "rx_1"  # the STORED row is returned


async def test_create_prescription_same_id_different_content_is_409(monkeypatch):
    """Same id, different content ⇒ 409 IDEMPOTENCY_CONFLICT (never claim persistence)."""
    from fastapi import HTTPException

    monkeypatch.setattr(rx.platform_runtime, "_DB_POOL", object())
    monkeypatch.setattr(
        rx, "tenant_connection", lambda user: _FakeCtx(_conflict_conn(_stored_row(name="مختلف")))
    )

    async def _ok_assert(conn, field_id):
        return None

    monkeypatch.setattr(rx, "_assert_field_in_tenant", _ok_assert)
    with pytest.raises(HTTPException) as ei:
        await rx.create_prescription(req=await _make_req(), field_id="fld_1", user=_U())
    assert ei.value.status_code == 409
    assert ei.value.detail["code"] == "IDEMPOTENCY_CONFLICT"


async def test_create_prescription_cross_tenant_id_collision_is_409(monkeypatch):
    """Id exists but invisible to this tenant (global PK owned elsewhere) ⇒ 409, not success."""
    from fastapi import HTTPException

    monkeypatch.setattr(rx.platform_runtime, "_DB_POOL", object())
    monkeypatch.setattr(rx, "tenant_connection", lambda user: _FakeCtx(_conflict_conn(None)))

    async def _ok_assert(conn, field_id):
        return None

    monkeypatch.setattr(rx, "_assert_field_in_tenant", _ok_assert)
    with pytest.raises(HTTPException) as ei:
        await rx.create_prescription(req=await _make_req(), field_id="fld_1", user=_U())
    assert ei.value.status_code == 409
    assert ei.value.detail["code"] == "IDEMPOTENCY_CONFLICT"


# ─── توصيل الموجِّه ──────────────────────────────────────────────


def test_prescription_endpoints_wired():
    """النقطتان مُضمَّنتان في التطبيق بأفعالهما الصحيحة (POST/GET)."""
    routes = {(r.path, m) for r in api.main.app.routes for m in getattr(r, "methods", set())}
    assert ("/api/v1/fields/{field_id}/prescriptions", "POST") in routes
    assert ("/api/v1/fields/{field_id}/prescriptions", "GET") in routes


async def test_profile_choices_scope_and_revision(monkeypatch):
    import json
    from datetime import UTC, datetime
    from types import SimpleNamespace

    row = dict(
        profile_id="one",
        vendor="TC",
        controller_model="M",
        task_controller_version="4",
        supported_units='["kg/ha"]',
        updated_at=datetime.now(UTC),
        tenant_id="T",
    )

    class Choices(_FakeConn):
        async def fetch(self, query, tenant):
            assert tenant == "T" and "active AND supports_isoxml" in query
            assert "tenant_id = $1" in query
            return [row, {**row, "vendor": ""}, {**row, "supported_units": "null"}]

        async def fetchval(self, query, *args):
            assert query.startswith("SELECT")
            if "prescription_id" in query:
                assert "WHERE field_id = $1 AND prescription_id = $2" in query
                assert args == ("F", "R")
            return 1

    def connect(user, *, read_only):
        assert read_only and user.tenant_id == "T"
        return _FakeCtx(Choices([]))

    monkeypatch.setattr(rx.platform_runtime, "_DB_POOL", object())
    monkeypatch.setattr(rx, "has_permission", lambda u, p: p == rx.Permission.EQUIPMENT_MANAGE)
    monkeypatch.setattr(rx, "tenant_connection", connect)
    response = await rx.export_prescription(
        field_id="F",
        prescription_id="R",
        fmt="isoxml",
        machine_profile_id=None,
        artifact_id=None,
        profiles_only=True,
        user=SimpleNamespace(tenant_id="T"),
    )
    assert "no-store" in response.headers["cache-control"]
    body = json.loads(response.body)
    assert body["field_id"] == "F" and body["prescription_id"] == "R"
    assert len(body["profiles"]) == 1
    choice = body["profiles"][0]
    assert choice["revision"] == row["updated_at"].isoformat()
    assert "tenant_id" not in choice and choice["supported_units"] == ["kg/ha"]


@pytest.mark.parametrize(
    ("profile", "artifact", "status"), [(None, None, 403), ("P", None, 422), (None, "A", 422)]
)
async def test_profile_choices_refuse_mixed_actions_and_unauthorized_read(
    monkeypatch, profile, artifact, status
):
    monkeypatch.setattr(rx, "has_permission", lambda *_: False)
    with pytest.raises(rx.HTTPException) as caught:
        await rx.export_prescription(
            field_id="F",
            prescription_id="R",
            fmt="isoxml",
            machine_profile_id=profile,
            artifact_id=artifact,
            profiles_only=True,
            user=object(),
        )
    assert caught.value.status_code == status


async def test_profile_query_outage_does_not_disclose_database_diagnostics(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    conn = _FakeConn([])
    conn.fetch = AsyncMock(side_effect=RuntimeError("private connection diagnostics"))
    monkeypatch.setattr(rx.platform_runtime, "_DB_POOL", object())
    monkeypatch.setattr(rx, "has_permission", lambda *_: True)
    monkeypatch.setattr(rx, "tenant_connection", lambda user, read_only: _FakeCtx(conn))

    with pytest.raises(rx.HTTPException) as caught:
        await rx.export_prescription(
            field_id="F",
            prescription_id="R",
            fmt="isoxml",
            profiles_only=True,
            machine_profile_id=None,
            artifact_id=None,
            user=SimpleNamespace(tenant_id="tenant"),
        )
    conn.fetch.assert_awaited_once()
    assert caught.value.status_code == 503
    assert "private connection diagnostics" not in str(caught.value.detail)


async def test_profile_read_boundary_locks_before_reusing_existing_artifact(monkeypatch):
    import json
    from datetime import UTC, datetime
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    stamp = datetime(2026, 6, 1, tzinfo=UTC)
    profile = dict(
        profile_id="P",
        equipment_id=None,
        vendor="TC",
        controller_model="M",
        task_controller_version="4",
        firmware_version=None,
        unit_system="metric",
        supported_units=["seeds/m2"],
        supports_isoxml=True,
        active=True,
        updated_at=stamp,
    )
    user = SimpleNamespace(tenant_id="tenant")
    artifact = "fd9008f4-0d7b-4d31-bb99-34955f191637"
    pkg = SimpleNamespace(
        package_bytes=b"existing archive",
        package_sha256="a" * 64,
        prescription_digest="b" * 64,
        zone_lineage_digest="c" * 64,
    )
    conn = _FakeConn([])
    conn.fetchrow = AsyncMock(
        side_effect=[_stored_row(season_resolution_status="resolved"), profile]
    )
    conn.fetchval = AsyncMock(side_effect=[1, None, artifact])
    monkeypatch.setattr(rx.platform_runtime, "_DB_POOL", object())
    monkeypatch.setattr(rx, "has_permission", lambda *_: True)
    monkeypatch.setattr(rx, "tenant_connection", lambda user: _FakeCtx(conn))
    monkeypatch.setattr(rx, "generate_export_package", lambda *a, **kw: pkg)
    result = await rx.export_prescription(
        field_id="fld_1",
        prescription_id="rx_1",
        fmt="isoxml",
        machine_profile_id="P",
        artifact_id=None,
        profile_revision=stamp.isoformat(),
        user=user,
    )
    field, lock, lookup = conn.fetchval.await_args_list
    assert field.args[1:] == ("fld_1",)
    assert "pg_advisory_xact_lock" in lock.args[0]
    assert json.loads(lock.args[1]) == ["tenant", "rx_1", "P", pkg.package_sha256]
    assert "artifact_id" in lookup.args[0] and lookup.args[0].startswith("SELECT")
    assert lookup.args[1:] == ("rx_1", "P", pkg.package_sha256)
    assert result.headers["x-artifact-id"] == artifact
    assert result.headers["x-package-sha256"] == pkg.package_sha256
    assert "no-store" in result.headers["cache-control"]
    assert result.body == pkg.package_bytes


async def test_profile_revision_change_requires_new_review(monkeypatch):
    from datetime import UTC, datetime

    class Changed(_FakeConn):
        async def fetchrow(self, sql, *args):
            if args == ("R", "F"):
                assert "WHERE prescription_id = $1 AND field_id = $2" in sql
                return dict(
                    prescription_id="R",
                    field_id="F",
                    name="seed",
                    product_type="seed",
                    zones=[],
                    created_by="actor",
                    created_at="",
                    season_resolution_status="resolved",
                )
            return {"updated_at": datetime.now(UTC)}

    monkeypatch.setattr(rx.platform_runtime, "_DB_POOL", object())
    monkeypatch.setattr(rx, "has_permission", lambda *_: True)
    monkeypatch.setattr(rx, "tenant_connection", lambda _: _FakeCtx(Changed([])))
    with pytest.raises(rx.HTTPException) as caught:
        await rx.export_prescription(
            field_id="F",
            prescription_id="R",
            fmt="isoxml",
            machine_profile_id="P",
            profile_revision="previous",
            artifact_id=None,
            user=object(),
        )
    assert caught.value.status_code == 409


@pytest.mark.parametrize(
    "asked",
    (
        {"profiles_only": True, "fmt": "shapefile"},
        {"profiles_only": True, "profile_revision": "r"},
        {"fmt": "shapefile", "machine_profile_id": "P", "profile_revision": "r"},
        {"profile_revision": "r"},
        {"machine_profile_id": "P", "artifact_id": "A", "profile_revision": "r"},
    ),
)
async def test_a_revision_or_a_list_asked_beside_something_else_is_refused(monkeypatch, asked):
    monkeypatch.setattr(rx.platform_runtime, "_DB_POOL", object())
    monkeypatch.setattr(rx, "has_permission", lambda *_: True)
    asked = {"fmt": "isoxml", "machine_profile_id": None, "artifact_id": None, **asked}
    with pytest.raises(rx.HTTPException) as caught:
        await rx.export_prescription(field_id="F", prescription_id="R", user=object(), **asked)
    assert caught.value.status_code == 422


@pytest.mark.parametrize(("state", "status"), [("off", 503), ("broken", 503), ("no_rx", 404)])
async def test_the_controllers_list_names_what_it_could_not_read(monkeypatch, state, status):
    """A missing prescription and a database that did not answer are not an empty list."""
    from types import SimpleNamespace

    class Conn(_FakeConn):
        async def fetchval(self, query, *args):
            if "FROM prescriptions" not in query:
                return 1
            if state == "broken":
                raise RuntimeError("connection lost")
            return None

    monkeypatch.setattr(rx.platform_runtime, "_DB_POOL", None if state == "off" else object())
    monkeypatch.setattr(rx, "has_permission", lambda *_: True)
    monkeypatch.setattr(rx, "tenant_connection", lambda *_a, **_k: _FakeCtx(Conn([])))
    with pytest.raises(rx.HTTPException) as caught:
        await rx.export_prescription(
            field_id="F",
            prescription_id="R",
            fmt="isoxml",
            machine_profile_id=None,
            artifact_id=None,
            profiles_only=True,
            user=SimpleNamespace(tenant_id="T"),
        )
    assert caught.value.status_code == status


async def test_the_controllers_list_asks_first_whether_the_field_is_the_callers(monkeypatch):
    """With farm scope on, the shared field check is what refuses another farm's manager."""
    from types import SimpleNamespace

    async def refused(_conn, field_id):
        assert field_id == "F"
        raise rx.HTTPException(status_code=404, detail="field")

    class Conn(_FakeConn):
        async def fetchval(self, *_args):
            pytest.fail("the prescription was read before the field was checked")

    monkeypatch.setattr(rx.platform_runtime, "_DB_POOL", object())
    monkeypatch.setattr(rx, "has_permission", lambda *_: True)
    monkeypatch.setattr(rx, "tenant_connection", lambda *_a, **_k: _FakeCtx(Conn([])))
    monkeypatch.setattr(rx, "_assert_field_in_tenant", refused)
    with pytest.raises(rx.HTTPException) as caught:
        await rx._list_export_profiles("F", "R", SimpleNamespace(tenant_id="T"))
    assert (caught.value.status_code, caught.value.detail) == (404, "field")


@pytest.mark.parametrize("units", ([1, "kg/ha"], ["kg/ha", " "], {"kg/ha": 1}, "not json"))
async def test_a_controller_whose_units_cannot_be_read_is_not_offered(monkeypatch, units):
    from datetime import UTC, datetime
    from types import SimpleNamespace

    row = dict.fromkeys(("profile_id", "vendor", "controller_model"), "x")
    row |= {"task_controller_version": "4", "updated_at": datetime.now(UTC)}

    class Conn(_FakeConn):
        async def fetchval(self, *_args):
            return 1

        async def fetch(self, *_args):
            return [{**row, "supported_units": units}, {**row, "supported_units": ["kg/ha"]}]

    monkeypatch.setattr(rx.platform_runtime, "_DB_POOL", object())
    monkeypatch.setattr(rx, "has_permission", lambda *_: True)
    monkeypatch.setattr(rx, "tenant_connection", lambda *_a, **_k: _FakeCtx(Conn([])))
    listed = await rx._list_export_profiles("F", "R", SimpleNamespace(tenant_id="T"))
    assert [p["supported_units"] for p in listed["profiles"]] == [["kg/ha"]]


@pytest.mark.parametrize(("stored", "revision", "status"), [(True, "", 409), (False, "r", 404)])
async def test_an_empty_revision_is_stale_and_a_missing_controller_is_missing(
    monkeypatch, stored, revision, status
):
    from datetime import UTC, datetime

    rx_row = dict.fromkeys(("prescription_id", "field_id", "name", "created_by", "created_at"), "x")
    rx_row |= {"product_type": "seed", "season_resolution_status": "resolved"}
    rx_row["zones"] = [{"geometry": {"type": "Polygon"}, "rate": 1, "unit": "kg/ha"}]

    class Conn(_FakeConn):
        async def fetchrow(self, sql, *_args):
            if "FROM prescriptions" in sql:
                return rx_row
            return {"updated_at": datetime.now(UTC)} if stored else None

    monkeypatch.setattr(rx.platform_runtime, "_DB_POOL", object())
    monkeypatch.setattr(rx, "has_permission", lambda *_: True)
    monkeypatch.setattr(rx, "tenant_connection", lambda *_a, **_k: _FakeCtx(Conn([])))
    with pytest.raises(rx.HTTPException) as caught:
        await rx.export_prescription(
            field_id="F",
            prescription_id="R",
            fmt="isoxml",
            machine_profile_id="P",
            profile_revision=revision,
            artifact_id=None,
            crop=None,
            user=object(),
        )
    assert caught.value.status_code == status


@pytest.mark.parametrize(
    ("failure", "status"),
    [("disabled", 503), ("field", 404), ("prescription", 404), ("query", 503)],
)
async def test_profile_read_boundary_failures(monkeypatch, failure, status):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    conn = _FakeConn([])
    conn.fetchval = AsyncMock(side_effect=[failure != "field", failure != "prescription"])
    conn.fetch = AsyncMock(side_effect=RuntimeError("private connection diagnostics"))
    pool = None if failure == "disabled" else object()
    monkeypatch.setattr(rx.platform_runtime, "_DB_POOL", pool)
    monkeypatch.setattr(rx, "has_permission", lambda *_: True)
    monkeypatch.setattr(rx, "tenant_connection", lambda user, read_only: _FakeCtx(conn))

    with pytest.raises(rx.HTTPException) as caught:
        await rx.export_prescription(
            field_id="F",
            prescription_id="R",
            fmt="isoxml",
            profiles_only=True,
            machine_profile_id=None,
            artifact_id=None,
            user=SimpleNamespace(tenant_id="tenant"),
        )
    assert caught.value.status_code == status
    assert "private connection diagnostics" not in str(caught.value.detail)
    expected_reads = {"disabled": 0, "field": 1, "prescription": 2, "query": 2}
    assert conn.fetchval.await_count == expected_reads[failure]
    assert conn.fetch.await_count == int(failure == "query")


async def test_profile_read_boundary_discards_corrupt_rows_individually(monkeypatch):
    import json
    from datetime import UTC, datetime
    from types import SimpleNamespace

    valid = dict(
        vendor="TC",
        controller_model="M",
        task_controller_version="4",
        updated_at=datetime(2026, 6, 1, tzinfo=UTC),
    )
    rows = [
        dict(valid, profile_id="invalid-json", supported_units='["kg/ha"'),
        dict(valid, profile_id="blank", supported_units=["kg/ha", " "]),
        dict(valid, profile_id="mixed", supported_units=["kg/ha", 3]),
        dict(valid, profile_id="good", supported_units=["seeds/m2"]),
    ]
    monkeypatch.setattr(rx.platform_runtime, "_DB_POOL", object())
    monkeypatch.setattr(rx, "has_permission", lambda *_: True)
    monkeypatch.setattr(rx, "tenant_connection", lambda user, read_only: _FakeCtx(_FakeConn(rows)))
    response = await rx.export_prescription(
        field_id="F",
        prescription_id="R",
        fmt="isoxml",
        profiles_only=True,
        machine_profile_id=None,
        artifact_id=None,
        user=SimpleNamespace(tenant_id="tenant"),
    )
    assert [
        (p["profile_id"], p["supported_units"]) for p in json.loads(response.body)["profiles"]
    ] == [("good", ["seeds/m2"])]


@pytest.mark.parametrize(
    ("fmt", "profile", "artifact"),
    [("isoxml", None, None), ("isoxml", "P", "A"), ("shapefile", "P", None)],
)
async def test_profile_read_boundary_rejects_revision_outside_creation(
    monkeypatch, fmt, profile, artifact
):
    monkeypatch.setattr(rx.platform_runtime, "_DB_POOL", None)
    with pytest.raises(rx.HTTPException) as caught:
        await rx.export_prescription(
            field_id="F",
            prescription_id="R",
            fmt=fmt,
            machine_profile_id=profile,
            artifact_id=artifact,
            profile_revision="2026-06-01T00:00:00+00:00",
            user=object(),
        )
    assert caught.value.status_code == 422
