"""تحقّق V66.1 — وصل النشرة الإقليميّة بنقطة HTTP (محوّل الصفوف + حارس الراوت الساكن).

- ``bulletin_rows_to_records`` يحوّل صفوف DB (gov→governorate، NDVI، scene_count) لسجلّات.
- الراوت يعزل بالمستأجِر (tenant_connection) ويبني النشرة الصرف؛ لا NDVI ⇒ unknown.
- منطق المحوّل صرف (قابل للاختبار)؛ الاستعلام SQL يُغطّى بالتكامل (حارس ساكن هنا).
"""

from __future__ import annotations

import pathlib

from core.regional_bulletin import build_regional_bulletin, bulletin_rows_to_records

_RB_ROUTE = pathlib.Path(__file__).resolve().parents[1] / "api" / "routers" / "regional_bulletin.py"


def test_rows_to_records_maps_gov_and_ndvi():
    rows = [
        {
            "field_id": "f1",
            "gov": "Sanaa",
            "tenant_id": "t1",
            "ndvi_current": 0.6,
            "ndvi_historical_mean": 0.45,
            "scene_count": 8,
        }
    ]
    recs = bulletin_rows_to_records(rows)
    assert recs[0]["governorate"] == "Sanaa"  # gov → governorate
    assert recs[0]["ndvi_current"] == 0.6 and recs[0]["ndvi_historical_mean"] == 0.45


def test_rows_to_records_handles_null_ndvi_and_malformed():
    rows = [{"field_id": "f2", "gov": "Ibb", "tenant_id": "t1"}, "bad", None]
    recs = bulletin_rows_to_records(rows)
    assert len(recs) == 1  # المشوّه يُسقَط
    assert recs[0]["ndvi_current"] is None  # لا اختلاق


def test_end_to_end_rows_to_bulletin_with_privacy():
    # 6 حقول محافظة واحدة ⇒ منشورة؛ NDVI شذوذ +0.15 ⇒ exceptional.
    rows = [
        {
            "field_id": f"f{i}",
            "gov": "Dhamar",
            "tenant_id": "t1",
            "ndvi_current": 0.65,
            "ndvi_historical_mean": 0.50,
            "scene_count": 6,
        }
        for i in range(6)
    ]
    bulletin = build_regional_bulletin(bulletin_rows_to_records(rows))
    gov = bulletin["governorates"][0]
    assert gov["status"] == "published" and gov["condition"] == "exceptional"
    # صغيرة (2 حقول) ⇒ مكتومة للخصوصيّة.
    small = build_regional_bulletin(bulletin_rows_to_records(rows[:2]))["governorates"][0]
    assert small["status"] == "suppressed_for_privacy"


def test_null_ndvi_group_is_unknown_not_guessed():
    rows = [
        {"field_id": f"f{i}", "gov": "Taiz", "tenant_id": "t1", "scene_count": 0} for i in range(6)
    ]
    gov = build_regional_bulletin(bulletin_rows_to_records(rows))["governorates"][0]
    assert gov["status"] == "published"
    assert gov["condition"] == "unknown"  # لا NDVI ⇒ لا تخمين


# ── حارس ساكن للراوت: عزل مستأجِر + منطق صرف + إغلاق آمن + خصوصيّة ─────────────────
def test_route_is_tenant_scoped_and_privacy_safe():
    src = _RB_ROUTE.read_text(encoding="utf-8")
    assert "tenant_connection(user)" in src, "الراوت يجب أن يعزل بالمستأجِر (RLS)"
    assert "require_permission(Permission.FIELD_VIEW)" in src, "الراوت يجب أن يتطلّب صلاحيّة"
    assert "build_regional_bulletin" in src and "bulletin_rows_to_records" in src
    assert "_DB_POOL is None" in src, "القاعدة غير مفعّلة ⇒ نشرة فارغة موثَّقة (لا اختلاق)"
    assert "min_fields_privacy" in src, "أرضيّة الخصوصيّة مُمرَّرة"
    assert "status_code=503" in src  # تعذّر القاعدة ⇒ فشل موثَّق


def test_route_refuses_a_floor_below_the_server_minimum():
    """RFC R3 DS-R01: ``Query(5, ge=1)`` let a caller ask for k=1. The floor is now the minimum
    the query parameter accepts, so a lower value is a 422, not a smaller k."""
    src = _RB_ROUTE.read_text(encoding="utf-8")
    assert "ge=1," not in src, "the privacy floor must not be lowerable by the caller"
    assert "ge=MIN_FIELDS_PRIVACY" in src


def test_route_scopes_the_aggregate_to_the_callers_farms():
    """RLS limits the bulletin to the tenant only; a user limited to some farms used to get
    aggregates over fields of farms they cannot see (RFC R3 review, farm-level bypass)."""
    src = _RB_ROUTE.read_text(encoding="utf-8")
    assert "f.farm_id = ANY($1::text[])" in src
    assert "conn.fetch(_BULLETIN_SQL, _farm_scope(user))" in src


def test_an_absent_farm_scope_is_refused_and_a_server_scope_is_exact():
    """F180-N06 (ADR-0053): the scope comes from the server (``require_server_farm_scope``,
    called inside the connection before the query). An unhydrated user is refused (503), never
    read as "every farm"; a hydrated non-owner gets exactly its grants (none = no farm) and an
    owner every farm. Live proof: tests_v9/test_server_farm_scope_live_pg.py."""
    import pytest
    from api.routers.regional_bulletin import _farm_scope
    from core.canonical_schemas import UserRole, UserSchema
    from fastapi import HTTPException

    def user(farms, *, loaded=True, role=UserRole.WORKER):
        u = UserSchema("u", "t", role, "w", farm_ids_access=farms)
        u.farm_scope_loaded = loaded
        u.farm_access_all = loaded and role == UserRole.OWNER
        return u

    for farms in ([], ["farm_a"]):
        with pytest.raises(HTTPException) as refused:
            _farm_scope(user(farms, loaded=False))
        assert (refused.value.status_code, refused.value.detail) == (503, "farm_scope_unavailable")
    assert _farm_scope(user([])) == []
    assert _farm_scope(user(["farm_b", "", "farm_a"])) == ["farm_a", "farm_b"]
    assert _farm_scope(user([], role=UserRole.OWNER)) is None
    src = _RB_ROUTE.read_text(encoding="utf-8")
    assert src.index("await require_server_farm_scope(conn, user)") < src.index(
        "conn.fetch(_BULLETIN_SQL, _farm_scope(user))"
    )
