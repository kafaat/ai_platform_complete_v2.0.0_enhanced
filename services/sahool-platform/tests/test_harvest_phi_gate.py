"""بوّابة PHI على تسجيل الحصاد — المستهلك الإنتاجيّ لـ``phi_gate``.

كانت ``core.engines.pesticide.phi_gate`` (مهارة ``pesticide_phi_gate`` الحرجة للسلامة) بلا
مستدعٍ إنتاجيّ: نشاط حصاد أو دفعة حصاد يُقبَلان في اليوم التالي للرشّ. هنا:

* اختبارات نقيّة لقرار ``evaluate_harvest_phi`` (بلا قاعدة، بلا اتّصال وهميّ).
* اختبارات قرار التجاوز ``phi_override_record`` (409 / 422 / 403 / سجلّ).
* تأكيد مصدريّ أدنى أنّ المسارين يستدعيان البوّابة **قبل** الإدراج ويحفظان نتيجتها.
"""

from __future__ import annotations

import asyncio
import inspect
import re
from datetime import date, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from core.authorization import UserRole, UserSchema
from core.engines.pesticide import (
    SprayRecord,
    evaluate_harvest_phi,
    phi_days_from_details,
    spray_product_from_details,
)
from fastapi import HTTPException

pytestmark = pytest.mark.unit

PLATFORM = Path(__file__).resolve().parents[1]
SPRAY = date(2026, 10, 1)


def _spray(phi, on=SPRAY, product="كلوربيريفوس", aid="act_s1"):
    return SprayRecord(performed_on=on, phi_days=phi, product=product, activity_id=aid)


def _user(role: UserRole) -> UserSchema:
    return UserSchema(
        user_id=f"u_{role.value}",
        tenant_id="tnt_001",
        role=role,
        name_ar="test",
        farm_ids_access=[],
        is_active=True,
    )


# ─── القرار النقيّ ────────────────────────────────────────────────────────────
def test_three_days_after_spray_with_phi_14_is_refused_with_earliest_safe_date():
    check = evaluate_harvest_phi(SPRAY + timedelta(days=3), [_spray(14)])
    assert check.allowed is False
    assert check.days_since_spray == 3
    assert check.earliest_safe_date == date(2026, 10, 15)
    assert check.blocking_spray is not None and check.blocking_spray.phi_days == 14
    # الرسالة عربيّة وتسمّي المنتج وأقرب تاريخ آمن.
    assert "كلوربيريفوس" in check.message_ar
    assert "2026-10-15" in check.message_ar
    out = check.to_dict()
    assert out["earliest_safe_date"] == "2026-10-15"
    assert out["blocking_spray"]["product"] == "كلوربيريفوس"


def test_twenty_days_after_spray_with_phi_14_is_allowed():
    check = evaluate_harvest_phi(SPRAY + timedelta(days=20), [_spray(14)])
    assert check.allowed is True
    assert check.limitations == []
    assert check.earliest_safe_date is None


def test_exactly_phi_days_is_allowed_boundary_inclusive():
    assert evaluate_harvest_phi(SPRAY + timedelta(days=14), [_spray(14)]).allowed is True
    assert evaluate_harvest_phi(SPRAY + timedelta(days=13), [_spray(14)]).allowed is False


def test_unknown_phi_on_last_spray_warns_but_does_not_block():
    check = evaluate_harvest_phi(SPRAY + timedelta(days=1), [_spray(None)])
    assert check.allowed is True
    assert check.limitations == ["phi_unknown"]
    assert "PHI" in check.message_ar and "غير مسجَّلة" in check.message_ar


@pytest.mark.parametrize("reverse", [True, False])
@pytest.mark.parametrize("known_days", [1, 14])
def test_unknown_phi_survives_a_newer_known_spray(reverse, known_days):
    records = [_spray(None, product="قديم"), _spray(known_days, on=SPRAY + timedelta(days=1))]
    result = evaluate_harvest_phi(
        SPRAY + timedelta(days=5), reversed(records) if reverse else records
    )
    assert result.limitations == ["phi_unknown"]
    assert result.allowed is (known_days == 1)
    assert "غير مسجَّلة" in result.message_ar
    if result.allowed:
        assert SPRAY.isoformat() in result.message_ar and "قديم" in result.message_ar
        assert result.days_since_spray == 4


def test_future_unknown_does_not_taint_elapsed_sprays():
    result = evaluate_harvest_phi(SPRAY, [_spray(0), _spray(None, on=SPRAY + timedelta(days=1))])
    assert result.allowed and not result.limitations


def test_older_spray_with_longer_phi_still_binds():
    # رشّة قديمة PHI=30 تحكم رغم أنّ الأحدث PHI=3 انقضت فترتها.
    old = _spray(30, on=SPRAY, product="قديم", aid="a_old")
    new = _spray(3, on=SPRAY + timedelta(days=10), product="جديد", aid="a_new")
    check = evaluate_harvest_phi(SPRAY + timedelta(days=15), [new, old])
    assert check.allowed is False
    assert check.blocking_spray.activity_id == "a_old"
    assert check.earliest_safe_date == SPRAY + timedelta(days=30)


def test_violation_still_blocks_when_latest_spray_phi_is_unknown():
    known = _spray(21, on=SPRAY, aid="a_known")
    unknown = _spray(None, on=SPRAY + timedelta(days=2), aid="a_unknown")
    check = evaluate_harvest_phi(SPRAY + timedelta(days=5), [known, unknown])
    assert check.allowed is False
    assert check.limitations == ["phi_unknown"]


def test_spray_after_harvest_date_and_no_spray_are_ignored():
    assert evaluate_harvest_phi(SPRAY, [_spray(14, on=SPRAY + timedelta(days=1))]).allowed
    check = evaluate_harvest_phi(SPRAY, [])
    assert check.allowed is True and check.limitations == []


def test_phi_and_product_are_read_from_spraying_details():
    assert phi_days_from_details({"phi_days": 14}) == 14
    assert phi_days_from_details({"phi": "7"}) == 7
    assert phi_days_from_details({"pre_harvest_interval_days": 7.2}) == 8  # يُقرَّب للأعلى
    assert phi_days_from_details({"phi_days": 0}) == 0
    for bad in ({"phi_days": -1}, {"phi_days": True}, {"phi_days": "abc"}, {}, None):
        assert phi_days_from_details(bad) is None
    assert spray_product_from_details({"product": " مانكوزيب "}) == "مانكوزيب"
    assert spray_product_from_details({"product_name": ""}) is None


# ─── قرار التجاوز ─────────────────────────────────────────────────────────────
def _blocked():
    return evaluate_harvest_phi(SPRAY + timedelta(days=3), [_spray(14)])


def test_no_override_refuses_with_409_naming_product_and_date():
    from api.field_context import phi_override_record

    with pytest.raises(HTTPException) as e:
        phi_override_record(_user(UserRole.OWNER), _blocked(), False, None)
    assert e.value.status_code == 409
    assert e.value.detail["code"] == "phi_not_elapsed"
    assert e.value.detail["earliest_safe_date"] == "2026-10-15"
    assert e.value.detail["product"] == "كلوربيريفوس"


def test_override_needs_a_reason_and_the_owner_permission():
    from api.field_context import phi_override_record

    with pytest.raises(HTTPException) as e:
        phi_override_record(_user(UserRole.OWNER), _blocked(), True, "  ")
    assert e.value.status_code == 422
    with pytest.raises(HTTPException) as e:
        phi_override_record(_user(UserRole.AGRONOMIST), _blocked(), True, "فحص مخبري سليم")
    assert e.value.status_code == 403
    # قيمة غير منطقيّة صريحة (نصّ "true") ليست تجاوزاً.
    with pytest.raises(HTTPException) as e:
        phi_override_record(_user(UserRole.OWNER), _blocked(), "true", "سبب")
    assert e.value.status_code == 409
    rec = phi_override_record(_user(UserRole.OWNER), _blocked(), True, "فحص مخبري سليم")
    assert rec["reason"] == "فحص مخبري سليم" and rec["by"] == "u_owner" and rec["at"]


def test_non_harvest_activity_details_pass_through_without_db():
    from api.field_context import activity_details_with_phi_gate

    req = SimpleNamespace(activity_type="spraying", details={"phi_days": 14})
    out = asyncio.run(activity_details_with_phi_gate(None, None, "fld_1", req))
    assert out == {"phi_days": 14}


# ─── تصحيح رشّةٍ منفَّذة: ما تقرؤه البوّابة هو ما يحكم السلطة المطلوبة ─────────────
def _spray_row(details, kind="spraying", status="done"):
    return {
        "activity_type": kind,
        "status": status,
        "performed_on": SPRAY,
        "details": details,
    }


OVERRIDE = {"phi_override": True, "phi_override_reason": "فحص مخبري سليم"}


@pytest.mark.parametrize("key", ["phi_days", "phi", "pre_harvest_interval_days"])
def test_a_correction_that_ends_the_restriction_earlier_needs_the_override_authority(key):
    from api.field_context import phi_correction_override

    details = {key: 14}
    row, earlier = _spray_row(details), SPRAY - timedelta(days=1)
    for role, command, status in (
        (UserRole.OWNER, None, 409),
        (UserRole.MANAGER, OVERRIDE, 403),
        (UserRole.OWNER, {"phi_override": True}, 422),
    ):
        with pytest.raises(HTTPException) as e:
            phi_correction_override(_user(role), row, earlier, details, command)
        assert e.value.status_code == status
    # القيمة نفسها التي تقرؤها البوّابة: تقصير PHI بلا نقل التاريخ يحتاجها أيضاً، ومثله محوُه.
    for shorter in ({key: 13}, {}):
        with pytest.raises(HTTPException):
            phi_correction_override(_user(UserRole.MANAGER), row, SPRAY, shorter, None)
    granted = phi_correction_override(_user(UserRole.OWNER), row, earlier, details, OVERRIDE)
    assert granted["by"] == "u_owner" and granted["reason"] == "فحص مخبري سليم"


def test_a_correction_that_ends_nothing_earlier_stays_open():
    from api.field_context import phi_correction_override

    manager, day = _user(UserRole.MANAGER), timedelta(days=1)
    for row, performed_on, details in (
        (_spray_row({"phi_days": 14}), SPRAY, {"phi_days": 14}),
        (_spray_row({"phi_days": 14}), SPRAY + day, {"phi_days": 14}),
        (_spray_row({"phi_days": 14}), SPRAY - day, {"phi_days": 15}),
        (_spray_row({}), SPRAY - day, {}),
        (_spray_row({"phi_days": 0}), SPRAY - day, {"phi_days": 0}),
        (_spray_row({"phi_days": 14}, kind="fertilization"), SPRAY - day, {"phi_days": 14}),
    ):
        assert phi_correction_override(manager, row, performed_on, details, None) is None


def test_the_gate_counts_the_days_a_spray_was_moved_forward_from():
    from api.field_context import _restriction_start

    day = timedelta(days=1)
    moved = {"performed_on_from": SPRAY.isoformat(), "performed_on_to": "2026-10-10"}
    now = date(2026, 10, 10)
    assert _restriction_start(now, [moved], SPRAY + day) == SPRAY
    assert _restriction_start(now, [moved], now + day) == now
    assert _restriction_start(now, [moved], SPRAY - day) is None
    assert _restriction_start(now, [], SPRAY + day) is None
    settled = {"performed_on_from": "2026-10-05", "phi_override": {"by": "u_owner"}}
    assert _restriction_start(now, [moved, settled], SPRAY + day) is None


# ─── تأكيد مصدريّ أدنى: البوّابة موصولة قبل الإدراج في المسارين ─────────────────
def _func_source(path: Path, name: str) -> str:
    src = path.read_text(encoding="utf-8")
    m = re.search(rf"^async def {name}\(.*?(?=^@router|\Z)", src, re.S | re.M)
    assert m, name
    return m.group(0)


def test_create_activity_runs_the_phi_gate_before_insert_and_stores_its_result():
    body = _func_source(PLATFORM / "api/routers/fields.py", "create_activity")
    gate = body.index("await activity_details_with_phi_gate(conn, user, field_id, req)")
    assert gate < body.index("INSERT INTO activities")
    assert "json.dumps(details_out)" in body  # ما يُدرَج هو التفاصيل بعد البوّابة
    # وما يُعاد هو الصفّ المُدرَج نفسه (RETURNING)، لا نسخةٌ مركَّبة بجانبه.
    assert "RETURNING {agg.ACTIVITY_COLUMNS}" in body
    assert "agg.activity_lifecycle_view(row)" in body


def test_completing_a_planned_harvest_runs_the_phi_gate_before_the_update():
    """ACTIVITY-LIFECYCLE-CREATE-ONLY-01: إنجاز حصادٍ مُخطَّط على صفّه لا يتجاوز البوّابة."""
    body = _func_source(PLATFORM / "api/field_aggregate.py", "apply_activity_lifecycle")
    gate = body.index("await activity_details_with_phi_gate(")
    assert gate < body.index("UPDATE activities SET")


def test_create_harvest_lot_runs_the_phi_gate_before_insert_and_records_it():
    body = _func_source(PLATFORM / "api/routers/harvest_traceability.py", "create_harvest_lot")
    gate = body.index("await harvest_lot_phi_check(conn, user, req, harvest_date)")
    assert gate < body.index("INSERT INTO harvest_lots")
    assert '"phi_check": phi' in body  # في حمولة HARVEST_LOT_CREATED وفي الاستجابة


def test_phi_check_reads_only_done_sprays_up_to_the_harvest_date():
    from api import field_context

    sql = " ".join(field_context._DONE_SPRAYS_SQL.split())
    assert "activity_type = 'spraying'" in sql and "status = 'done'" in sql
    assert "performed_on <= $2" in sql
    assert "evaluate_harvest_phi" in inspect.getsource(field_context.harvest_phi_check)
