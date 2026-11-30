"""اختبارات وحدة (unit): دبابيس الاستطلاع الدائمة — منطق القراءة + الإدامة.

تثبت بلا قاعدة حيّة (conn مزيّف + tenant_connection مُرقَّع) أنّ:

  • نقطة القراءة ``GET /api/v1/scouting/pins`` تُرشِّح بـfield_id وتُرتِّب الأحدث
    أوّلاً، وتُحوّل الصفوف إلى dict مطابق لـ ScoutingPin.to_dict (مفتاح pin_id).
  • SQL القراءة بارامتريّ (لا حقن): يحوي ``WHERE field_id = $1`` و``ORDER BY
    created_at DESC`` ويختار من ``scouting_pins``.
  • ``_row_to_pin`` نقيّ: يُنسّق ``created_at`` ISO ويُمرّر كلّ الحقول.
  • القاعدة غير مفعّلة (``_DB_POOL is None``) ⇒ قائمة فارغة صريحة مع سبب
    (لا اختراع مشاهدات).
  • إدامة POST (``_persist_scouting_pin``) best-effort: تعذّر القاعدة ⇒ ``False``
    (لا استثناء يصعد، يبقى المسار offline-first سليماً)؛ ونجاحها يُمرّر SQL
    بارامتريّاً إلى جدول ``scouting_pins`` مع ``ON CONFLICT (pin_id) DO NOTHING``.

نواة بلا خدمات (لا Postgres). تُعلَّم unit.
"""

from __future__ import annotations

import datetime as _dt
import os
import sys
import uuid

import pytest

pytestmark = pytest.mark.unit

ROOT = os.path.join(os.path.dirname(__file__), "..")
CORE = os.path.join(ROOT, "services/sahool-platform")
if CORE not in sys.path:
    sys.path.insert(0, CORE)

pytest.importorskip("fastapi")


class _FakeUser:
    def __init__(self):
        self.tenant_id = uuid.uuid4()
        self.user_id = uuid.uuid4()
        self.role = "manager"


class _FakeConn:
    """conn مزيّف: يلتقط آخر استعلام fetch/execute ويُرجِع صفوفاً مُعدّة."""

    def __init__(self, rows=None):
        self._rows = rows or []
        self.fetch_sql: str | None = None
        self.fetch_args: tuple | None = None
        self.execute_sql: str | None = None
        self.execute_args: tuple | None = None
        self.asserted_field: str | None = None

    async def fetch(self, sql, *args):  # noqa: ANN001
        self.fetch_sql = sql
        self.fetch_args = args
        return self._rows

    async def execute(self, sql, *args):  # noqa: ANN001
        self.execute_sql = sql
        self.execute_args = args
        return "INSERT 0 1"

    async def fetchval(self, sql, *args):  # noqa: ANN001 — يُحاكي _assert_field_in_tenant
        return 1


class _FakeTenantConn:
    """async context manager يُحاكي tenant_connection (يُعيد conn مزيّفاً)."""

    def __init__(self, conn):
        self._conn = conn

    async def __aenter__(self):
        return self._conn

    async def __aexit__(self, *exc):
        return False


@pytest.fixture
def scouting_mod():
    # api.main يستورد الموجِّهات في نهايته (يحلّ الدورة) — نستورده أوّلاً ثمّ الموجِّه.
    import api.main  # noqa: F401, WPS433
    import api.routers.scouting as m  # noqa: WPS433

    return m


@pytest.fixture
def fields_mod():
    import api.main  # noqa: F401, WPS433
    import api.routers.fields as m  # noqa: WPS433

    return m


def _sample_row():
    """صفّ يُحاكي قراءة asyncpg (mapping بمفاتيح أعمدة scouting_pins)."""
    return {
        "pin_id": "pin-1",
        "field_id": "fld-1",
        "lat": 16.0,
        "lng": 45.0,
        "issue_category": "pest",
        "severity": "high",
        "status": "new",
        "persistence": "seasonal",
        "crop": "tomato",
        "issue_code": "tomato.tuta",
        "note_ar": "إصابة",
        "photo_uri": None,
        "color": "#ea580c",
        "created_by": "u-1",
        "created_at": _dt.datetime(2026, 6, 22, 8, 0, tzinfo=_dt.UTC),
    }


# ─── _row_to_pin (نقيّ) ────────────────────────────────────────────────────


def test_row_to_pin_maps_all_fields(scouting_mod):
    out = scouting_mod._row_to_pin(_sample_row())
    assert out["pin_id"] == "pin-1"
    assert out["field_id"] == "fld-1"
    assert out["issue_category"] == "pest"
    assert out["severity"] == "high"
    assert out["persistence"] == "seasonal"
    assert out["issue_code"] == "tomato.tuta"
    assert out["color"] == "#ea580c"
    # created_at يُنسّق ISO (timestamptz → نصّ)
    assert out["created_at"].startswith("2026-06-22T08:00:00")


def test_row_to_pin_handles_string_created_at(scouting_mod):
    row = _sample_row()
    row["created_at"] = "already-iso"
    out = scouting_mod._row_to_pin(row)
    assert out["created_at"] == "already-iso"


# ─── GET /api/v1/scouting/pins ─────────────────────────────────────────────


async def test_list_pins_db_off_returns_empty_with_reason(scouting_mod, monkeypatch):
    """القاعدة غير مفعّلة ⇒ قائمة فارغة + سبب (لا اختراع مشاهدات)."""
    monkeypatch.setattr(scouting_mod.platform_runtime, "_DB_POOL", None, raising=True)
    out = await scouting_mod.list_scouting_pins(field_id="fld-1", user=_FakeUser())
    assert out["pins"] == []
    assert out["total"] == 0
    assert "note_ar" in out


async def test_list_pins_reads_filtered_ordered(scouting_mod, monkeypatch):
    """يُرشِّح بـfield_id ويُرتّب الأحدث أوّلاً ويُحوّل الصفوف — SQL بارامتريّ."""
    conn = _FakeConn(rows=[_sample_row()])
    monkeypatch.setattr(scouting_mod.platform_runtime, "_DB_POOL", object(), raising=True)
    monkeypatch.setattr(
        scouting_mod, "tenant_connection", lambda user: _FakeTenantConn(conn), raising=True
    )

    out = await scouting_mod.list_scouting_pins(field_id="fld-1", user=_FakeUser())

    assert out["field_id"] == "fld-1"
    assert out["total"] == 1
    assert out["pins"][0]["pin_id"] == "pin-1"
    # SQL: من scouting_pins، مُرشَّح بـ$1، مُرتَّب الأحدث أوّلاً (بارامتريّ لا حقن).
    assert "FROM scouting_pins" in conn.fetch_sql
    assert "WHERE field_id = $1" in conn.fetch_sql
    assert "ORDER BY created_at DESC" in conn.fetch_sql
    assert conn.fetch_args == ("fld-1",)


async def test_list_pins_db_error_raises_503(scouting_mod, monkeypatch):
    """تعذّر القاعدة أثناء التنفيذ ⇒ 503 موثَّق (لا 500، لا تاريخ مخترَع)."""
    from fastapi import HTTPException

    class _BoomConn:
        async def fetchval(self, *a, **k):  # noqa: ANN001
            return 1

        async def fetch(self, *a, **k):  # noqa: ANN001
            raise RuntimeError("table missing")

    monkeypatch.setattr(scouting_mod.platform_runtime, "_DB_POOL", object(), raising=True)
    monkeypatch.setattr(
        scouting_mod, "tenant_connection", lambda user: _FakeTenantConn(_BoomConn()), raising=True
    )
    with pytest.raises(HTTPException) as ei:
        await scouting_mod.list_scouting_pins(field_id="fld-1", user=_FakeUser())
    assert ei.value.status_code == 503


# ─── إدامة POST: _persist_scouting_pin (best-effort) ───────────────────────


async def test_persist_pin_db_off_returns_false(fields_mod, monkeypatch):
    """القاعدة غير مفعّلة ⇒ False (لا استثناء — يبقى المسار offline-first سليماً)."""
    from api.scouting_pins import make_pin

    monkeypatch.setattr(fields_mod.platform_runtime, "_DB_POOL", None, raising=True)
    pin = make_pin("pin-x", "fld-1", 16.0, 45.0, "pest")
    ok = await fields_mod._persist_scouting_pin(_FakeUser(), pin)
    assert ok is False


async def test_persist_pin_inserts_parameterized(fields_mod, monkeypatch):
    """نجاح الإدامة: INSERT بارامتريّ على scouting_pins مع ON CONFLICT idempotent."""
    from api.scouting_pins import make_pin

    conn = _FakeConn()
    monkeypatch.setattr(fields_mod.platform_runtime, "_DB_POOL", object(), raising=True)
    monkeypatch.setattr(
        fields_mod, "tenant_connection", lambda user: _FakeTenantConn(conn), raising=True
    )
    user = _FakeUser()
    pin = make_pin("pin-y", "fld-1", 16.0, 45.0, "pest", "high", "new", "seasonal", crop="tomato")
    ok = await fields_mod._persist_scouting_pin(user, pin)

    assert ok is True
    assert "INSERT INTO scouting_pins" in conn.execute_sql
    assert "ON CONFLICT (pin_id) DO NOTHING" in conn.execute_sql
    # القيم مُمرَّرة بارامتريّاً: pin_id ثمّ tenant ثمّ field …
    assert conn.execute_args[0] == "pin-y"
    assert conn.execute_args[1] == str(user.tenant_id)
    assert conn.execute_args[2] == "fld-1"
    assert isinstance(conn.execute_args[-1], _dt.datetime)
    assert conn.execute_args[-1].tzinfo is not None


async def test_persist_pin_failure_best_effort(fields_mod, monkeypatch):
    """فشل الإدامة لا يرفع — best-effort: يُرجَع False (persisted=false)."""
    from api.scouting_pins import make_pin

    class _BoomConn:
        async def execute(self, *a, **k):  # noqa: ANN001
            raise RuntimeError("table missing")

    monkeypatch.setattr(fields_mod.platform_runtime, "_DB_POOL", object(), raising=True)
    monkeypatch.setattr(
        fields_mod, "tenant_connection", lambda user: _FakeTenantConn(_BoomConn()), raising=True
    )
    pin = make_pin("pin-z", "fld-1", 16.0, 45.0, "pest")
    ok = await fields_mod._persist_scouting_pin(_FakeUser(), pin)
    assert ok is False


# ─── حدود الإدامة: حقلٌ خارج المستأجِر، إعادة إرسال مطابقة/متعارضة، عدم تطابق المسار ───


class _ExistingPinConn(_FakeConn):
    """conn يحاكي دبّوساً مخزَّناً مسبقاً (ON CONFLICT ⇒ INSERT 0 0) ثمّ يُرجِع صفّه."""

    def __init__(self, stored: dict):
        super().__init__()
        self._stored = stored

    async def execute(self, sql, *args):  # noqa: ANN001
        self.execute_sql = sql
        self.execute_args = args
        return "INSERT 0 0"

    async def fetchrow(self, sql, *args):  # noqa: ANN001
        return self._stored


async def test_persist_pin_field_outside_tenant_is_404(fields_mod, monkeypatch):
    """حقلٌ لا يُرى ضمن مستأجِر المستدعي (RLS) ⇒ 404 قبل أيّ INSERT."""
    from api.scouting_pins import make_pin
    from fastapi import HTTPException

    class _NoFieldConn(_FakeConn):
        async def fetchval(self, sql, *args):  # noqa: ANN001
            return None

    conn = _NoFieldConn()
    monkeypatch.setattr(fields_mod.platform_runtime, "_DB_POOL", object(), raising=True)
    monkeypatch.setattr(fields_mod, "tenant_connection", lambda user: _FakeTenantConn(conn))
    with pytest.raises(HTTPException) as exc:
        await fields_mod._persist_scouting_pin(
            _FakeUser(), make_pin("p1", "fld-x", 16.0, 45.0, "pest")
        )
    assert exc.value.status_code == 404
    assert conn.execute_sql is None


async def test_persist_pin_identical_resend_returns_stored_row(fields_mod, monkeypatch):
    """إعادة إرسال مطابقة ⇒ True ويُرجَع created_at المخزَّن (لا تكرار ولا ختم جديد)."""
    from api.scouting_pins import make_pin

    pin = make_pin("p2", "fld-1", 16.0, 45.0, "pest")
    stored_at = _dt.datetime(2026, 1, 2, 3, 4, 5, tzinfo=_dt.UTC)
    stored = {k: v for k, v in pin.to_dict().items() if k != "created_at"} | {
        "created_at": stored_at
    }
    monkeypatch.setattr(fields_mod.platform_runtime, "_DB_POOL", object(), raising=True)
    monkeypatch.setattr(
        fields_mod, "tenant_connection", lambda user: _FakeTenantConn(_ExistingPinConn(stored))
    )
    assert await fields_mod._persist_scouting_pin(_FakeUser(), pin) is True
    assert pin.created_at == stored_at.isoformat()


async def test_persist_pin_conflicting_resend_is_409(fields_mod, monkeypatch):
    """المُعرِّف نفسه بإحداثيات مختلفة ⇒ 409 (لا يُعلَن نجاحٌ بحمولةٍ غير المخزَّنة)."""
    from api.scouting_pins import make_pin
    from fastapi import HTTPException

    pin = make_pin("p3", "fld-1", 16.0, 45.0, "pest")
    stored = pin.to_dict() | {"lat": 16.5}
    monkeypatch.setattr(fields_mod.platform_runtime, "_DB_POOL", object(), raising=True)
    monkeypatch.setattr(
        fields_mod, "tenant_connection", lambda user: _FakeTenantConn(_ExistingPinConn(stored))
    )
    with pytest.raises(HTTPException) as exc:
        await fields_mod._persist_scouting_pin(_FakeUser(), pin)
    assert exc.value.status_code == 409


async def test_create_pin_rejects_body_field_differing_from_path(fields_mod):
    """field_id في الجسم يخالف المسار ⇒ 422 قبل التحقّق والإدامة."""
    from api.api_models import PinCreateRequest
    from fastapi import HTTPException

    req = PinCreateRequest(
        pin_id="p4", field_id="fld-other", lat=16.0, lng=45.0, issue_category="pest"
    )
    with pytest.raises(HTTPException) as exc:
        await fields_mod.create_pin("fld-1", req, _FakeUser())
    assert exc.value.status_code == 422


# ─── v257: مصدر الموقع ودقّته (الصورة ليست في scouting_pins: v260 scout_photo_evidence) ───


def test_location_source_defaults_to_unknown_and_round_trips():
    from api.scouting_pins import make_pin

    legacy = make_pin("p-old", "fld-1", 16.0, 45.0, "pest")
    assert legacy.location_source == "unknown" and legacy.accuracy_m is None
    gps = make_pin("p-gps", "fld-1", 16.0, 45.0, "pest", location_source="gps", accuracy_m=7.5)
    assert gps.to_dict()["location_source"] == "gps"
    assert gps.to_dict()["accuracy_m"] == 7.5


@pytest.mark.parametrize(
    "source,accuracy",
    [
        ("field_centroid", 5.0),
        ("manual", 1.0),
        ("unknown", 3.0),
        ("gps", -1.0),
        ("satellite", None),
    ],
)
def test_accuracy_belongs_to_a_gps_fix_only(source, accuracy):
    from api.scouting_pins import make_pin

    with pytest.raises(ValueError):
        make_pin("p", "fld-1", 16.0, 45.0, "pest", location_source=source, accuracy_m=accuracy)


def test_request_model_rejects_unknown_source_and_defaults_unknown():
    from api.api_models import PinCreateRequest
    from pydantic import ValidationError

    base = {"pin_id": "p", "field_id": "f", "lat": 16.0, "lng": 45.0, "issue_category": "pest"}
    assert PinCreateRequest(**base).location_source == "unknown"
    with pytest.raises(ValidationError):
        PinCreateRequest(**base, location_source="satellite")


async def test_persist_pin_writes_source_and_accuracy(fields_mod, monkeypatch):
    from api.scouting_pins import make_pin

    conn = _FakeConn()
    monkeypatch.setattr(fields_mod.platform_runtime, "_DB_POOL", object(), raising=True)
    monkeypatch.setattr(fields_mod, "tenant_connection", lambda user: _FakeTenantConn(conn))
    pin = make_pin("p-src", "fld-1", 16.0, 45.0, "pest", location_source="gps", accuracy_m=4.0)
    assert await fields_mod._persist_scouting_pin(_FakeUser(), pin) is True
    assert "location_source, accuracy_m" in conn.execute_sql
    assert conn.execute_args[15:17] == ("gps", 4.0)


async def test_persist_pin_resend_with_other_source_is_409(fields_mod, monkeypatch):
    from api.scouting_pins import make_pin
    from fastapi import HTTPException

    pin = make_pin("p5", "fld-1", 16.0, 45.0, "pest", location_source="gps", accuracy_m=3.0)
    stored = pin.to_dict() | {"location_source": "field_centroid", "accuracy_m": None}
    monkeypatch.setattr(fields_mod.platform_runtime, "_DB_POOL", object(), raising=True)
    monkeypatch.setattr(
        fields_mod, "tenant_connection", lambda user: _FakeTenantConn(_ExistingPinConn(stored))
    )
    with pytest.raises(HTTPException) as exc:
        await fields_mod._persist_scouting_pin(_FakeUser(), pin)
    assert exc.value.status_code == 409


def test_row_to_pin_reads_source_and_accuracy(scouting_mod):
    row = _sample_row() | {"location_source": "gps", "accuracy_m": 6.0}
    out = scouting_mod._row_to_pin(row)
    assert (out["location_source"], out["accuracy_m"]) == ("gps", 6.0)


def test_row_to_pin_legacy_row_is_unknown(scouting_mod):
    out = scouting_mod._row_to_pin(_sample_row())
    assert out["location_source"] == "unknown"
    assert out["accuracy_m"] is None


def test_list_sql_selects_source_and_accuracy(scouting_mod):
    cols = scouting_mod._PIN_SELECT_COLS
    for name in ("location_source", "accuracy_m"):
        assert name in cols


def test_the_pin_carries_no_second_photo_link(scouting_mod):
    """Owner decision 2026-11-13: one photo source, scout_photo_evidence (v260).

    v257 must not add scouting_pins.photo_document_id, the pin request takes no photo body,
    and the pin list does not read the documents registry for a photo.
    """
    from api.api_models import PinCreateRequest

    with open(
        os.path.join(ROOT, "migrations", "v257_scouting_pin_location_photo.sql"), encoding="utf-8"
    ) as fh:
        sql = fh.read()
    code = "\n".join(line for line in sql.splitlines() if not line.lstrip().startswith("--"))
    assert "photo_document_id" not in code
    assert "documents" not in code
    assert "photo" not in PinCreateRequest.model_fields
    assert "photo_document_id" not in scouting_mod._PIN_SELECT_COLS
    assert "photo" not in scouting_mod._row_to_pin(_sample_row())


# ─── وقت المشاهدة وموقعها (S-H2) ───────────────────────────────────────────
def test_an_unparseable_observation_time_is_a_422_not_a_silent_persisted_false():
    from api.scouting_pins import _pin_created_at
    from fastapi import HTTPException

    with pytest.raises(HTTPException) as err:
        _pin_created_at("yesterday morning")
    assert err.value.status_code == 422


def test_a_naive_observation_time_is_read_as_utc():
    from api.scouting_pins import _pin_created_at

    assert _pin_created_at("2026-11-12T07:25:00").utcoffset().total_seconds() == 0
    assert _pin_created_at("2026-11-12T07:25:00Z").utcoffset().total_seconds() == 0


def test_the_pin_is_checked_against_the_field_boundary_before_the_insert():
    import inspect

    from api import scouting_pins

    source = inspect.getsource(scouting_pins.persist_scouting_pin)
    assert source.index("_assert_pin_inside_field(") < source.index("INSERT INTO scouting_pins")
    assert scouting_pins.PIN_FIELD_TOLERANCE_M == 25.0
