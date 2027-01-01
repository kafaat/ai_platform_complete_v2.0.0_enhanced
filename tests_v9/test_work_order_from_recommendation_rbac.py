"""``POST /api/v1/work-orders/from-recommendation`` يتطلّب ``ACTIVITY_PLAN``.

الفجوة (تمرين المشرف ← المفتّش، ٢٠٢٦-١١-١٢): كان المسار بـ``get_current_user`` وحده،
فكان المشاهِد والعامل يُنشئان أوامر عملٍ مُثبَّتة. الرفضُ يقع في التبعيّة قبل أيّ اتّصال
بقاعدة، فيُقاس عبر HTTP بلا قاعدة: على main كان الطلبُ يصل المعالِج ويُعيد 200.
"""

from __future__ import annotations

import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[1]
CORE = ROOT / "services" / "sahool-platform"
TENANT = "11111111-1111-1111-1111-111111111111"
PATH = "/api/v1/work-orders/from-recommendation"
BODY = {
    "field_id": "fld-1",
    "recommendation": {"action_type": "irrigate", "recommendation_id": "rec-1"},
}


@pytest.fixture(scope="module")
def app_mod():
    if str(CORE) not in sys.path:
        sys.path.insert(0, str(CORE))
    pytest.importorskip("fastapi")
    import api.main as m

    return m


def _token(m, role: str) -> str:
    now = datetime.now(UTC)
    return m.jwt.encode(
        {
            "sub": "u_wo_rbac",
            "tenant_id": TENANT,
            "role": role,
            "name_ar": "مختبِر",
            "aud": "sahool",
            "iss": "sahool-platform",
            "iat": now,
            "exp": now + timedelta(hours=1),
        },
        m.JWT_SECRET,
        algorithm=m.JWT_ALGORITHM,
    )


# farmer ⇒ WORKER عبر _ROLE_ALIASES: مستخدمو خدمة الهويّة «farmer» يُرفَضون كذلك.
@pytest.mark.parametrize("role", ["viewer", "worker", "farmer"])
def test_viewer_and_worker_cannot_create_work_orders(app_mod, role):
    from fastapi.testclient import TestClient

    client = TestClient(app_mod.app, raise_server_exceptions=False)
    r = client.post(PATH, json=BODY, headers={"Authorization": f"Bearer {_token(app_mod, role)}"})
    assert r.status_code == 403, r.text
    assert "activity:plan" in r.text


@pytest.mark.parametrize("role", ["owner", "manager", "agronomist"])
def test_planners_pass_the_permission_dependency(app_mod, role):
    from api.routers import agro_intelligence
    from core.canonical_schemas import UserRole, UserSchema

    route = next(r for r in agro_intelligence.router.routes if getattr(r, "path", None) == PATH)
    dep = next(d.call for d in route.dependant.dependencies if d.name == "user")
    user = UserSchema(user_id="u1", tenant_id=TENANT, role=UserRole(role), name_ar="مخطِّط")
    assert dep(user=user) is user


def test_pure_agro_compute_routes_keep_authenticated_only_access(app_mod):
    """النقاطُ الحسابيّة الصرفة (بلا كتابة) لم تُشدَّد: الصلاحيةُ على مسار الكتابة وحده."""
    from api.main import get_current_user
    from api.routers import agro_intelligence

    for route in agro_intelligence.router.routes:
        dep = next(d.call for d in route.dependant.dependencies if d.name == "user")
        if route.path == PATH:
            assert dep is not get_current_user
        else:
            assert route.path.startswith("/api/v1/agro/") and dep is get_current_user


# ── الأنواع الكيميائيّة والنصّ المنفيّ (لا قاعدة: الرفض يقع قبل أيّ اتّصال) ──────────────
# كان «لا ترش قبل تأكيد التشخيص» يُنتج أمر رشّ مخطَّطاً، وقاموسٌ حرّ بـ``action: spray`` واسم
# مبيدٍ وجرعة يُنتج أمر رشّ بلا توصيةٍ مُخزَّنة ولا تشخيص — متجاوزاً بوّابة /pest-escalation.


def _planner_post(app_mod, body):
    from fastapi.testclient import TestClient

    client = TestClient(app_mod.app, raise_server_exceptions=False)
    auth = {"Authorization": f"Bearer {_token(app_mod, 'manager')}"}
    return client.post(PATH, json=body, headers=auth)


@pytest.mark.parametrize(
    "title", ["لا ترش قبل تأكيد التشخيص", "تجنب الري عند توقع أمطار", "كشف آفة: مكافحة محتملة"]
)
def test_negated_or_chemical_prose_creates_no_work_order(app_mod, title):
    r = _planner_post(app_mod, {"field_id": "fld-1", "recommendation": {"title": title}})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["inferred"] is False and body["persisted"] is False, body
    assert body["work_order"] is None
    assert body["classification"] in {"negated", "chemical_requires_explicit_type"}


@pytest.mark.parametrize(
    "body",
    [
        {
            "field_id": "fld-1",
            "recommendation": {
                "action": "spray",
                "wo_type": "spraying",
                "reason_ar": "إيميداكلوبريد",
                "quantity": 2,
                "unit": "L/ha",
            },
        },
        {"field_id": "fld-1", "wo_type": "fertilization", "recommendation": {"id": "rec-1"}},
    ],
)
def test_chemical_work_order_without_lineage_is_422(app_mod, body):
    r = _planner_post(app_mod, body)
    assert r.status_code == 422, r.text
    detail = r.json()["detail"]
    assert detail["code"] == "CHEMICAL_LINEAGE_REQUIRED"
    assert {"MISSING_SEASON_ID", "MISSING_DIAGNOSIS_REF"} <= set(detail["violations"])
    assert detail["chemical_lineage_audit"]["boundary"] == "work_order"


def test_chemical_work_order_whose_stored_recommendation_cannot_be_read_fails_closed(app_mod):
    """كلّ المراجع حاضرة لكن لا قاعدة تُثبت التوصية المُخزَّنة ⇒ 503 لا أمر رشّ."""
    body = {
        "field_id": "fld-1",
        "wo_type": "spraying",
        "season_id": "s-2026",
        "diagnosis_ref": "diag-1",
        "crop": "wheat",
        "recommendation": {"id": "rec-1"},
    }
    r = _planner_post(app_mod, body)
    assert r.status_code == 503, r.text
    assert r.json()["detail"]["code"] == "CHEMICAL_LINEAGE_UNVERIFIABLE"


def test_explicit_non_chemical_type_and_unknown_type(app_mod):
    ok = _planner_post(
        app_mod, {"field_id": "fld-1", "wo_type": "scouting", "recommendation": {"id": "r"}}
    )
    assert ok.status_code == 200, ok.text
    assert ok.json()["inferred"] is True and ok.json()["work_order"]["wo_type"] == "scouting"
    assert ok.json()["classification"] == "explicit"
    bad = _planner_post(app_mod, {"field_id": "fld-1", "wo_type": "fumigation"})
    assert bad.status_code == 422, bad.text


@pytest.mark.parametrize(
    ("stored", "wo_type", "allowed"),
    [
        ({"wo_type": "spraying", "title": "لا ترش قبل تأكيد التشخيص"}, "spraying", False),
        ({"wo_type": "spraying", "title": "رش وقائي دون تأخير"}, "spraying", True),
        ({"wo_type": "spraying", "title": "ما ترش اليوم"}, "spraying", False),
        ({"wo_type": "spraying", "title": "وما ترش اليوم"}, "spraying", False),
        ({"wo_type": "spraying", "title": "فما ترش اليوم"}, "spraying", False),
        ({"wo_type": "fertilization", "title": "Don’t apply fertilizer"}, "fertilization", False),
        ({"wo_type": "unknown", "action": "spray"}, "spraying", False),
        ({"wo_type": "spraying"}, "spraying", True),
        ({"action": "apply fertilizer"}, "fertilization", True),
        ({"wo_type": "spraying", "title": "لاترش"}, "spraying", False),
        # R12: short expressions are not an affirmative stored operation.
        ({"wo_type": "spraying", "title": "الرش لاحقا"}, "spraying", False),
        ({"wo_type": "spraying", "title": "يجب ألّا ترش المبيد"}, "spraying", False),
        ({"wo_type": "spraying", "title": "ينبغي ألا ترش المبيد"}, "spraying", False),
        ({"wo_type": "spraying", "title": "رش المبيد. لاحقاً"}, "spraying", False),
        ({"wo_type": "spraying", "title": "Spray. Later."}, "spraying", False),
        ({"wo_type": "spraying", "title": "Do you spray"}, "spraying", False),
        ({"wo_type": "spraying", "title": "Did you spray"}, "spraying", False),
        ({"wo_type": "spraying", "title": "ما في داعي للرش"}, "spraying", False),
        ({"wo_type": "spraying", "title": "الرش خطر اليوم"}, "spraying", False),
        ({"wo_type": "spraying", "title": "بعد الرش"}, "spraying", False),
        ({"wo_type": "spraying", "title": "ترش؟"}, "spraying", False),
        pytest.param(
            {"wo_type": "spraying", "title": "Should I spray"},
            "spraying",
            False,
            id="modal_without_qmark_spray",
        ),
        pytest.param(
            {"wo_type": "fertilization", "title": "Can we fertilize"},
            "fertilization",
            False,
            id="modal_without_qmark_fert",
        ),
        pytest.param(
            {"wo_type": "fertilization", "action": "Could you apply fertilizer"},
            "fertilization",
            False,
            id="modal_without_qmark_apply",
        ),
        ({"wo_type": "spraying", "title": "spraying prohibited"}, "spraying", False),
        ({"wo_type": "spraying", "title": "بلا رش"}, "spraying", False),
        ({"wo_type": "spraying", "title": "أجّل الرش"}, "spraying", False),
        ({"wo_type": "spraying", "title": "الغ الرش"}, "spraying", False),
        ({"wo_type": "spraying", "title": "الرش مؤجل"}, "spraying", False),
        ({"wo_type": "spraying", "title": "can't spray now"}, "spraying", False),
        ({"wo_type": "spraying", "title": "تأخير الرش"}, "spraying", False),
        ({"wo_type": "spraying", "title": "وقف الرش"}, "spraying", False),
        ({"wo_type": "spraying", "title": "انتظر قبل الرش"}, "spraying", False),
        ({"wo_type": "spraying", "title": "ما يحتاج رش"}, "spraying", False),
        ({"wo_type": "spraying", "title": "الرش مو مطلوب"}, "spraying", False),
        ({"wo_type": "spraying", "title": "لم يعد الرش مطلوبا"}, "spraying", False),
        ({"wo_type": "spraying", "title": "أجّل الرش حتى تهدأ الرياح"}, "spraying", False),
        ({"wo_type": "spraying", "title": "رش مبيد لكن لا ترش"}, "spraying", False),
        ({"wo_type": "spraying", "title": "ري ثم لا ترش"}, "spraying", False),
        ({"wo_type": "spraying", "title": "رش مبيد ثم أوقف الرش"}, "spraying", False),
        ({"wo_type": "spraying", "title": "رش مبيد لا يقل عن 2 لتر"}, "spraying", True),
        ({"wo_type": "spraying", "title": "رش المبيد مع تجنب الرياح"}, "spraying", True),
        ({"wo_type": "spraying", "title": "رش المبيد وتجنب ساعات الحر"}, "spraying", True),
        ({"wo_type": "spraying", "title": "رش مبيد فطري على البقع غير المعالجة"}, "spraying", True),
        ({"wo_type": "spraying", "title": "رش السماد الورقي"}, "spraying", True),
        ({"wo_type": "spraying", "title": "ري ثم رش المبيد"}, "spraying", True),
        ({"wo_type": "spraying", "title": "Spray fungicide without delay"}, "spraying", True),
        ({"wo_type": "spraying", "title": "Spray fungicide, avoid windy hours"}, "spraying", True),
        ({"wo_type": "spraying", "title": "Spray no more than 2 L/ha"}, "spraying", True),
        ({"wo_type": "irrigation", "title": "رش مبيد"}, "spraying", False),
    ],
)
def test_stored_recommendation_authorization_gates_writes(
    app_mod, monkeypatch, stored, wo_type, allowed
):
    """The server's own delivered row must authorize the action, not a conflicting declaration."""
    from api.routers import agro_intelligence, tasks

    writes = []

    async def stored_recommendation(user, rec_id):
        assert rec_id == "rec-1"
        return {
            "field_id": "fld-1",
            "crop": "wheat",
            "delivered": True,
            "recommendation": stored,
        }

    async def persist(*args, **kwargs):
        writes.append("work_order")
        return "wo-1"

    async def emit(*args, **kwargs):
        writes.append("event")

    async def create_task(*args, **kwargs):
        writes.append("task")
        return {"requested": True, "created": True, "task_id": "task-1"}

    monkeypatch.setattr(agro_intelligence, "_stored_recommendation", stored_recommendation)
    monkeypatch.setattr(agro_intelligence, "_persist_work_order", persist)
    monkeypatch.setattr(agro_intelligence, "_emit_domain_event", emit)
    monkeypatch.setattr(tasks, "create_field_task_from_work_order", create_task)
    response = _planner_post(
        app_mod,
        {
            "field_id": "fld-1",
            "wo_type": wo_type,
            "season_id": "s-2026",
            "diagnosis_ref": "diag-1",
            "crop": "wheat",
            "recommendation": {"id": "rec-1"},
            "create_field_task": True,
        },
    )
    if allowed:
        assert response.status_code == 200, response.text
        assert writes == ["work_order", "task"]
        assert response.json()["persisted"] is True
        return
    assert writes == [], response.text
    assert response.status_code == 422, response.text
    assert response.json()["detail"]["code"] == "CHEMICAL_LINEAGE_REQUIRED"
    assert "RECOMMENDATION_DOES_NOT_AUTHORIZE_WO_TYPE" in response.json()["detail"]["violations"]


@pytest.mark.parametrize(
    ("wo_type", "title", "allowed"),
    [
        ("irrigation", "ري بعد الرش", True),
        ("scouting", "فحص الحقل بعد الرش", True),
        ("scouting", "لا ترش، افحص الحقل", True),
        ("scouting", "افحص الحقل بعد الرش، لا تفحص الحقل", False),
        ("scouting", "افحص الحقل بعد الرش، لا تفقد الحقل", False),
        ("irrigation", "ري بعد الرش، لا ترو اليوم", False),
        ("irrigation", "ري بعد الرش، ثم رش مبيد", False),
        ("irrigation", "ري بعد الرش ثم رش مبيد", False),
        ("irrigation", "ري ثم رش مبيد", False),
        ("scouting", "لا ترش، لا تفحص الحقل", False),
        ("scouting", "رش ثم افحص الحقل", False),
        ("irrigation", "رش مبيد ثم ري", False),
    ],
)
def test_r9_nonchemical_primary_through_http_route(app_mod, monkeypatch, wo_type, title, allowed):
    from api.routers import agro_intelligence

    writes = []

    async def persist(*args, **kwargs):
        writes.append("work_order")
        return "wo-r9"

    monkeypatch.setattr(agro_intelligence, "_persist_work_order", persist)
    response = _planner_post(
        app_mod,
        {"field_id": "fld-1", "wo_type": wo_type, "recommendation": {"title": title}},
    )
    assert response.status_code == 200, response.text
    work_order = response.json()["work_order"]
    if allowed:
        assert work_order["wo_type"] == wo_type
        assert writes == ["work_order"]
    else:
        assert work_order is None
        assert writes == []


@pytest.mark.parametrize(
    ("wo_type", "action", "title"),
    [
        ("scouting", "لا تفحص الحقل", "لا ترش، افحص الحقل"),
        ("scouting", "حصاد", "فحص الحقل بعد الرش"),
        ("irrigation", "harvest", "Irrigate after spraying"),
    ],
)
def test_r10_cross_field_contradiction_denies_http_writes(
    app_mod, monkeypatch, wo_type, action, title
):
    from api.routers import agro_intelligence

    writes = []

    async def persist(*args, **kwargs):
        writes.append("work_order")
        return "wo-r10"

    monkeypatch.setattr(agro_intelligence, "_persist_work_order", persist)
    response = _planner_post(
        app_mod,
        {
            "field_id": "fld-1",
            "wo_type": wo_type,
            "recommendation": {"action": action, "title": title},
        },
    )
    assert response.status_code == 200, response.text
    assert response.json()["work_order"] is None
    assert writes == []


@pytest.mark.parametrize("claim", [None, "approved", "revoked", "expired"])
def test_spray_plan_never_certifies_a_product_from_recommendation_data(app_mod, monkeypatch, claim):
    """Neither delivered intent nor a client claim proves current local registration."""
    from api.routers import agro_intelligence

    saved = []

    async def stored_recommendation(user, rec_id):
        rec = {"wo_type": "spraying"}
        if claim:
            rec.update(product_id="product-1", product_approval={"status": claim})
        return {"field_id": "fld-1", "crop": "wheat", "delivered": True, "recommendation": rec}

    async def persist(user, wo, idem, **kwargs):
        saved.append(wo)
        return "wo-1"

    monkeypatch.setattr(agro_intelligence, "_stored_recommendation", stored_recommendation)
    monkeypatch.setattr(agro_intelligence, "_persist_work_order", persist)
    body = {
        "field_id": "fld-1",
        "wo_type": "spraying",
        "season_id": "s-2026",
        "diagnosis_ref": "diag-1",
        "recommendation": {
            "id": "rec-1",
            "product_approval": {"status": "approved", "execution_authorized": True},
        },
    }
    response = _planner_post(app_mod, body)
    assert response.status_code == 200, response.text
    order = response.json()["work_order"]
    assert saved == [order]
    assert order["status"] == "planned"
    review = order["payload"]["product_approval"]
    assert review["status"] == "unverified"
    assert review["execution_authorized"] is False
    assert review["reason"] == "product_registry_unavailable"
    assert review["warning_ar"]
