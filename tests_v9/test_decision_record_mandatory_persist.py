"""Unit/security tests: إلزاميّة إدامة القرار القابل للتنفيذ + فحص ملكيّة الحقل (Stage A P0).

الفجوة المُثبَتة (تدقيق المعماريّة): `persist_decision_if_enabled` كانت تُدِيم القرار فقط
إذا رُفِع علم SAHOOL_AUTO_PERSIST_DECISIONS — فقد يُتصرَّف بقرارٍ **قابل للتنفيذ** (أقرّت
حوكمته التوزيع) بلا سجلّ دائم. كما لم يكن ثمّ فحص ملكيّة/مستأجِر قبل الإدراج — فقد يُكتَب
قرار على حقلٍ لا يملكه المنادي.

الخطّ الأحمر المُثبَّت هنا (صدق + أمان، fail-closed):
  (أ) قرار قابل للتنفيذ يُدام **رغم إطفاء العلم** (إلزاميّ).
  (ب) قرار استشاريّ يبقى محكوماً بالعلم (مُطفأ ⇒ لا إدامة).
  (ج) عدم تطابق المستأجِر ⇒ يُرفَض (403).
  (د) OwnerLookupUnavailable ⇒ 503 (fail-closed).
  (هـ) بلا DATABASE_URL (DB-less/CI) ⇒ لا حجب (تُبقى خضرة CI).

الجسر الانتقاليّ (INTERIM): المنصّة هي مصدر السجلّ المؤقّت — تُدِيم القرار عبر كتابة قاعدة
موثوقة (``tenant_connection`` + INSERT + ``_emit_domain_event``) **ثمّ** تعكسها best-effort
إلى decision-service (مِرْآة غير موثوقة لا تُفشِل الطلب). نقيّ بلا قاعدة: نُرقِّع
``tenant_connection``/``_emit_domain_event`` لالتقاط الكتابة الموثوقة، ونُرقِّع المِرْآة
(``_mirror_decision_to_service``) لتكون بلا أثر — نتحقّق أنّ المنصّة تحفظ فحص الملكيّة
والإلزاميّة والإغلاق المرن على **كتابتها الموثوقة**.
"""

from __future__ import annotations

import os
import sys

import pytest

# تبعيّات الخدمة (fastapi…) غير مثبّتة في بيئة الوحدات بـCI ⇒ تخطٍّ على مستوى الوحدة
# (لا خطأ تجميع يُقاطع الجلسة كلّها)، مطابقةً لبقيّة اختبارات الخدمة في tests_v9.
pytest.importorskip("fastapi")
from fastapi import HTTPException  # noqa: E402

CORE = os.path.join(os.path.dirname(__file__), "..", "services/sahool-platform")
if CORE not in sys.path:
    sys.path.insert(0, CORE)

import api.main  # noqa: F401,E402 — تهيئة api.main قبل استيراد الموجِّه
import api.routers.decision_record as dr  # noqa: E402
from core.canonical_schemas import UserRole, UserSchema  # noqa: E402

_TENANT = "00000000-0000-0000-0000-000000000007"
_OTHER_TENANT = "00000000-0000-0000-0000-000000000099"

_USER = UserSchema(
    user_id="u-mand",
    tenant_id=_TENANT,
    role=UserRole.OWNER,
    name_ar="إلزاميّة",
)

_EXECUTABLE_DECISION = {
    "decision_id": "dec_exec",
    "actionable": True,
    "governance": {"status": "approved"},
}
_ADVISORY_DECISION = {
    "decision_id": "dec_adv",
    "actionable": True,
    "governance": {"status": "not_evaluated"},
}


class _FailConn:
    async def execute(self, *args, **kwargs):
        raise RuntimeError("simulated platform DB failure")

    fetchval = execute  # the INSERT now returns the inserted id (replay detection)


class _FailTenantConn:
    async def __aenter__(self):
        return _FailConn()

    async def __aexit__(self, *exc):
        return False


def _wire_failing_platform_write(monkeypatch):
    """Authoritative platform write fails (tenant_connection.execute raises)."""
    monkeypatch.setattr(dr, "tenant_connection", lambda user: _FailTenantConn())

    async def _noop_mirror(payload, *, tenant_id=None):
        return {"accepted": True, "authoritative": False, "persisted": False}

    monkeypatch.setattr(dr, "_mirror_decision_to_service", _noop_mirror)


@pytest.fixture
def captured_inserts(monkeypatch):
    """يلتقط **الكتابة الموثوقة** في المنصّة (INSERT INTO decision_record) بترقيع
    ``tenant_connection``/``_emit_domain_event``، مع جعل المِرْآة بلا أثر.

    كلّ عنصر في المُسجِّل هو استدعاء INSERT الموثوق. فحص الملكيّة يسبق الكتابة؛ رفض الملكيّة
    ⇒ لا كتابة ⇒ مُسجِّل فارغ.
    """
    recorder: list = []

    class _Conn:
        async def execute(self, sql, *args):
            if "INSERT INTO decision_record" in sql:
                recorder.append({"sql": sql, "args": args})

        async def fetchval(self, sql, *args):
            # INSERT … RETURNING decision_id: a fresh row returns its id (not a replay).
            await self.execute(sql, *args)
            return args[0] if "INSERT INTO decision_record" in sql else None

    class _TenantConn:
        async def __aenter__(self):
            return _Conn()

        async def __aexit__(self, *exc):
            return False

    monkeypatch.setattr(dr, "tenant_connection", lambda user: _TenantConn())

    async def _fake_emit(*args, **kwargs):
        return None

    monkeypatch.setattr(dr, "_emit_domain_event", _fake_emit)

    async def _noop_mirror(payload, *, tenant_id=None):
        return {"accepted": True, "authoritative": False, "persisted": False}

    monkeypatch.setattr(dr, "_mirror_decision_to_service", _noop_mirror)
    return recorder


# ── (أ) القرار القابل للتنفيذ يُدام رغم إطفاء العلم ──────────────────────────
@pytest.mark.unit
async def test_executable_persists_even_when_flag_off(captured_inserts, monkeypatch):
    monkeypatch.delenv("SAHOOL_AUTO_PERSIST_DECISIONS", raising=False)
    # بلا DATABASE_URL ⇒ فحص الملكيّة لا يحجب (CI)؛ الإدامة تبقى إلزاميّة.
    monkeypatch.setattr(dr, "DATABASE_URL", "")

    ok = await dr.persist_decision_if_enabled(
        _USER,
        decision_id="dec_exec",
        decision_type="field_intelligence",
        decision_value=_EXECUTABLE_DECISION,
        field_id="F-EXEC-1",
    )
    assert ok is True
    assert len(captured_inserts) == 1  # أُدِيم فعلاً رغم العلم المُطفأ


@pytest.mark.unit
async def test_executable_via_explicit_param_persists(captured_inserts, monkeypatch):
    """تمرير executable=True صراحةً يفرض الإدامة الإلزاميّة أيّاً كان شكل decision_value."""
    monkeypatch.delenv("SAHOOL_AUTO_PERSIST_DECISIONS", raising=False)
    monkeypatch.setattr(dr, "DATABASE_URL", "")

    ok = await dr.persist_decision_if_enabled(
        _USER,
        decision_id="dec_x",
        decision_type="crop_twin",
        decision_value={"any": "shape"},
        field_id=None,
        executable=True,
    )
    assert ok is True
    assert len(captured_inserts) == 1


@pytest.mark.unit
async def test_executable_persist_failure_fails_closed(monkeypatch):
    """فشل الكتابة الموثوقة لقرار قابل للتنفيذ ⇒ 503 (fail-closed، لا يُمضى كأنّه سُجِّل)."""
    monkeypatch.delenv("SAHOOL_AUTO_PERSIST_DECISIONS", raising=False)
    monkeypatch.setattr(dr, "DATABASE_URL", "")
    _wire_failing_platform_write(monkeypatch)

    with pytest.raises(HTTPException) as exc:
        await dr.persist_decision_if_enabled(
            _USER,
            decision_id="dec_exec",
            decision_type="field_intelligence",
            decision_value=_EXECUTABLE_DECISION,
            field_id=None,
            executable=True,
        )
    assert exc.value.status_code == 503


# ── (ب) القرار الاستشاريّ يبقى محكوماً بالعلم ────────────────────────────────
@pytest.mark.unit
async def test_advisory_gated_by_flag_off(captured_inserts, monkeypatch):
    monkeypatch.delenv("SAHOOL_AUTO_PERSIST_DECISIONS", raising=False)
    monkeypatch.setattr(dr, "DATABASE_URL", "")

    ok = await dr.persist_decision_if_enabled(
        _USER,
        decision_id="dec_adv",
        decision_type="crop_twin",
        decision_value=_ADVISORY_DECISION,
        field_id="F-ADV-1",
    )
    assert ok is False
    assert captured_inserts == []  # لا مسّ بالقاعدة عند الإطفاء (best-effort)


@pytest.mark.unit
async def test_advisory_persists_when_flag_on(captured_inserts, monkeypatch):
    monkeypatch.setenv("SAHOOL_AUTO_PERSIST_DECISIONS", "1")
    monkeypatch.setattr(dr, "DATABASE_URL", "")

    ok = await dr.persist_decision_if_enabled(
        _USER,
        decision_id="dec_adv",
        decision_type="crop_twin",
        decision_value=_ADVISORY_DECISION,
        field_id=None,
    )
    assert ok is True
    assert len(captured_inserts) == 1


@pytest.mark.unit
async def test_advisory_persist_failure_is_best_effort(monkeypatch):
    """فشل الكتابة الموثوقة لقرار استشاريّ (العلم مرفوع) ⇒ False بلا رمي (لا يكسر الإصدار)."""
    monkeypatch.setenv("SAHOOL_AUTO_PERSIST_DECISIONS", "1")
    monkeypatch.setattr(dr, "DATABASE_URL", "")
    _wire_failing_platform_write(monkeypatch)

    ok = await dr.persist_decision_if_enabled(
        _USER,
        decision_id="dec_adv",
        decision_type="crop_twin",
        decision_value=_ADVISORY_DECISION,
        field_id=None,
    )
    assert ok is False


# ── (ج) عدم تطابق المستأجِر ⇒ 403 ────────────────────────────────────────────
@pytest.mark.unit
@pytest.mark.security
async def test_tenant_mismatch_denied(captured_inserts, monkeypatch):
    """الحقل مملوك لمستأجِر آخر ⇒ 403، ولا إدراج إطلاقاً (حتى لقرار قابل للتنفيذ)."""
    monkeypatch.delenv("SAHOOL_AUTO_PERSIST_DECISIONS", raising=False)
    monkeypatch.setattr(dr, "DATABASE_URL", "postgresql://x")  # قاعدة مُهيّأة

    async def _owner(_field_id):
        return _OTHER_TENANT  # مالك مختلف عن مستأجِر المنادي

    monkeypatch.setattr(dr, "_field_owner_tenant", _owner)

    with pytest.raises(HTTPException) as exc:
        await dr.persist_decision_if_enabled(
            _USER,
            decision_id="dec_exec",
            decision_type="field_intelligence",
            decision_value=_EXECUTABLE_DECISION,
            field_id="F-OTHER",
            executable=True,
        )
    assert exc.value.status_code == 403
    assert captured_inserts == []  # لم يُكتَب شيء على حقل الغير


@pytest.mark.unit
@pytest.mark.security
async def test_field_not_found_denied(captured_inserts, monkeypatch):
    """الحقل غير موجود رغم القاعدة المُهيّأة ⇒ 404، لا إدراج."""
    monkeypatch.setattr(dr, "DATABASE_URL", "postgresql://x")

    async def _owner(_field_id):
        return None  # استعلام نجح بلا صفّ ⇒ حقل غير موجود

    monkeypatch.setattr(dr, "_field_owner_tenant", _owner)

    with pytest.raises(HTTPException) as exc:
        await dr.persist_decision_if_enabled(
            _USER,
            decision_id="dec_exec",
            decision_type="field_intelligence",
            decision_value=_EXECUTABLE_DECISION,
            field_id="F-GHOST",
            executable=True,
        )
    assert exc.value.status_code == 404
    assert captured_inserts == []


@pytest.mark.unit
@pytest.mark.security
async def test_owner_match_allows_persist(captured_inserts, monkeypatch):
    """المالك = مستأجِر المنادي ⇒ يُسمح بالإدامة."""
    monkeypatch.setattr(dr, "DATABASE_URL", "postgresql://x")

    async def _owner(_field_id):
        return _TENANT  # نفس مستأجِر المنادي

    monkeypatch.setattr(dr, "_field_owner_tenant", _owner)

    ok = await dr.persist_decision_if_enabled(
        _USER,
        decision_id="dec_exec",
        decision_type="field_intelligence",
        decision_value=_EXECUTABLE_DECISION,
        field_id="F-MINE",
        executable=True,
    )
    assert ok is True
    assert len(captured_inserts) == 1


# ── (د) تعذّر إثبات الملكيّة ⇒ 503 (fail-closed) ─────────────────────────────
@pytest.mark.unit
@pytest.mark.security
async def test_owner_lookup_unavailable_returns_503(captured_inserts, monkeypatch):
    monkeypatch.setattr(dr, "DATABASE_URL", "postgresql://x")

    async def _owner(_field_id):
        raise dr.OwnerLookupUnavailable("connect failed")

    monkeypatch.setattr(dr, "_field_owner_tenant", _owner)

    with pytest.raises(HTTPException) as exc:
        await dr.persist_decision_if_enabled(
            _USER,
            decision_id="dec_exec",
            decision_type="field_intelligence",
            decision_value=_EXECUTABLE_DECISION,
            field_id="F-UNREACHABLE",
            executable=True,
        )
    assert exc.value.status_code == 503
    assert captured_inserts == []  # تعذّر الإثبات ⇒ لا كتابة على غموض


# ── (هـ) بلا DATABASE_URL (DB-less/CI) ⇒ لا حجب ─────────────────────────────
@pytest.mark.unit
async def test_db_less_does_not_block_ownership(captured_inserts, monkeypatch):
    """بلا DATABASE_URL: _field_owner_tenant يعيد None ⇒ لا حجب — تُبقى خضرة CI."""
    monkeypatch.setattr(dr, "DATABASE_URL", "")

    owner = await dr._field_owner_tenant("F-ANY")
    assert owner is None  # وضع بلا قاعدة مقصود

    # قرار قابل للتنفيذ على حقلٍ، بلا قاعدة ⇒ يُدام دون حجب ملكيّة.
    ok = await dr.persist_decision_if_enabled(
        _USER,
        decision_id="dec_exec",
        decision_type="field_intelligence",
        decision_value=_EXECUTABLE_DECISION,
        field_id="F-DBLESS",
        executable=True,
    )
    assert ok is True
    assert len(captured_inserts) == 1


# ── منطق استنباط القابليّة للتنفيذ (نقيّ) ────────────────────────────────────
@pytest.mark.unit
def test_executable_derivation_pure():
    assert (
        dr._decision_is_executable({"actionable": True, "governance": {"status": "approved"}}, None)
        is True
    )
    assert (
        dr._decision_is_executable({"actionable": True, "governance": {"status": "passed"}}, None)
        is True
    )
    # actionable لكن الحوكمة غير مُقَرّة ⇒ ليس قابلاً للتنفيذ.
    assert (
        dr._decision_is_executable(
            {"actionable": True, "governance": {"status": "not_evaluated"}}, None
        )
        is False
    )
    assert (
        dr._decision_is_executable({"actionable": True, "governance": {"status": "error"}}, None)
        is False
    )
    # actionable بلا حوكمة ⇒ ليس قابلاً للتنفيذ (fail-closed).
    assert dr._decision_is_executable({"actionable": True}, None) is False
    # مفتاح executable صريح يُحترَم.
    assert dr._decision_is_executable({"executable": True}, None) is True
    assert (
        dr._decision_is_executable(
            {"executable": False, "actionable": True, "governance": {"status": "approved"}}, None
        )
        is False
    )
    # تمرير صريح يَسبق الاستنباط.
    assert dr._decision_is_executable({"governance": {"status": "not_evaluated"}}, True) is True
    assert (
        dr._decision_is_executable(
            {"governance": {"status": "approved"}, "actionable": True}, False
        )
        is False
    )


@pytest.mark.unit
@pytest.mark.parametrize("client_depth", [None, 99.0])
async def test_strict_outcome_uses_stored_decision_plan(monkeypatch, client_depth):
    """The owner, not the caller or platform mirror, supplies the planned label after cutover."""
    from types import SimpleNamespace

    monkeypatch.setattr(
        dr,
        "get_platform_decision_sor_mode",
        lambda: SimpleNamespace(strict_decision_service_required=True),
    )
    monkeypatch.delenv("SAHOOL_FARM_SCOPE_ENFORCE", raising=False)
    submitted = []

    async def read_owner(path, user, params, **identity):
        assert path == "/v1/decisions/dec_label/lineage"
        assert user == _USER and identity == {"decision_id": "dec_label"}
        return {
            "decision_id": "dec_label",
            "decision": {
                "decision_id": "dec_label",
                "field_id": "field-label",
                "decision_value": {"recommended_irrigation_mm": 12.0},
            },
        }

    async def write_owner(payload, *, tenant_id):
        submitted.append(payload)
        return {
            "authoritative": True,
            "persisted": True,
            "tenant_id": tenant_id,
            "decision_id": payload["decision_id"],
            "outcome_id": payload["outcome_id"],
            "outcome": payload,
            "replayed": False,
        }

    monkeypatch.setattr(dr, "read_decision_owner", read_owner)
    monkeypatch.setattr(dr, "_mirror_outcome_to_service", write_owner)
    request = dr.OutcomeRecordRequest(
        decision_id="dec_label",
        field_id="field-label",
        planned=dr.OutcomePlannedIn(recommended_irrigation_mm=client_depth),
        actual=dr.OutcomeActualIn(actual_irrigation_mm=12.0),
    )
    if client_depth is not None:
        with pytest.raises(HTTPException) as exc:
            await dr.record_outcome(request, _USER)
        assert exc.value.status_code == 422 and not submitted
    else:
        result = await dr.record_outcome(request, _USER)
        assert submitted[0]["planned"]["recommended_irrigation_mm"] == 12.0
        assert result["metrics"] == submitted[0]["metrics"]
        assert result["planned_sources"]["recommended_irrigation_mm"] == "decision_record"


@pytest.mark.unit
@pytest.mark.parametrize("about_another", ["head", "receipt", "receipt_id"])
async def test_strict_outcome_answered_for_something_else_is_not_reported_as_stored(
    monkeypatch, about_another
):
    from types import SimpleNamespace

    strict = SimpleNamespace(strict_decision_service_required=True)
    monkeypatch.setattr(dr, "get_platform_decision_sor_mode", lambda: strict)
    monkeypatch.delenv("SAHOOL_FARM_SCOPE_ENFORCE", raising=False)
    submitted = []

    async def read_owner(*_args, **_identity):
        named = "dec_other" if about_another == "head" else "dec_label"
        return {
            "decision": {
                "decision_id": named,
                "field_id": "field-label",
                "decision_value": {"recommended_irrigation_mm": 12.0},
            }
        }

    async def write_owner(payload, *, tenant_id):
        submitted.append(payload)
        wrong = {"receipt": {"decision_id": "dec_other"}, "receipt_id": {"outcome_id": "out_other"}}
        return {
            "authoritative": True,
            "persisted": True,
            "tenant_id": tenant_id,
            "decision_id": payload["decision_id"],
            "outcome_id": payload["outcome_id"],
            "outcome": payload | wrong.get(about_another, {}),
            "replayed": False,
        }

    monkeypatch.setattr(dr, "read_decision_owner", read_owner)
    monkeypatch.setattr(dr, "_mirror_outcome_to_service", write_owner)
    request = dr.OutcomeRecordRequest(
        decision_id="dec_label",
        field_id="field-label",
        actual=dr.OutcomeActualIn(actual_irrigation_mm=12.0),
    )
    with pytest.raises(HTTPException) as exc:
        await dr.record_outcome(request, _USER)
    assert exc.value.status_code == 503
    assert bool(submitted) is (about_another != "head")


@pytest.mark.unit
@pytest.mark.parametrize(
    "name", ["actual_irrigation_mm", "actual_yield_t_ha", "actual_water_used_mm"]
)
@pytest.mark.parametrize("value", [-0.1, float("nan"), float("inf")])
def test_no_measurement_is_negative_or_without_end(name, value):
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        dr.OutcomeActualIn(**{name: value})
    assert getattr(dr.OutcomeActualIn(**{name: 0}), name) == 0


@pytest.mark.unit
@pytest.mark.parametrize("number", ["NaN", "Infinity", "-1e309", '"NaN"', '"1e309"', "-5"])
@pytest.mark.parametrize("part", ["actual", "planned"])
def test_a_number_json_cannot_hold_is_refused_and_not_a_server_error(part, number):
    """The refusal repeats what was sent, and an answer cannot hold such a number either."""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    app = FastAPI()

    @app.post("/")
    async def outcome(req: dr.OutcomeRecordRequest):
        return {}

    name = {"actual": "actual_irrigation_mm", "planned": "recommended_irrigation_mm"}[part]
    answer = TestClient(app, raise_server_exceptions=False).post(
        "/",
        content=f'{{"{part}": {{"{name}": {number}}}}}',
        headers={"Content-Type": "application/json"},
    )
    assert answer.status_code == 422, answer.text
    assert TestClient(app).post("/", json={part: {name: 1.5}}).status_code == 200


@pytest.mark.unit
@pytest.mark.parametrize("replay_decision", ["dec_label", "dec_other"])
async def test_strict_outcome_replay_does_not_claim_new_measurement(monkeypatch, replay_decision):
    from types import SimpleNamespace

    monkeypatch.setattr(
        dr,
        "get_platform_decision_sor_mode",
        lambda: SimpleNamespace(strict_decision_service_required=True),
    )
    monkeypatch.delenv("SAHOOL_FARM_SCOPE_ENFORCE", raising=False)

    async def read_owner(*args, **kwargs):
        return {"decision": None}

    async def write_owner(payload, *, tenant_id):
        return {
            "authoritative": True,
            "persisted": True,
            "tenant_id": tenant_id,
            "decision_id": replay_decision,
            "outcome_id": "out_stored",
            "replayed": True,
            "outcome": {
                "decision_id": replay_decision,
                "field_id": "field-label",
                "region": None,
                "outcome_id": "out_stored",
                "metrics": {
                    "canonical": "stored",
                    "outcome_provenance": {
                        "version": 1,
                        "requested_decision_id": replay_decision,
                        "field_id": "field-label",
                        "region": None,
                        "decision_link_status": "unlinked",
                        "planned_sources": {},
                    },
                },
                "success": True,
                "created_by": "original-user",
                "planned": {"recommended_irrigation_mm": 12.0},
                "actual": {"actual_irrigation_mm": 12.0},
            },
        }

    monkeypatch.setattr(dr, "read_decision_owner", read_owner)
    monkeypatch.setattr(dr, "_mirror_outcome_to_service", write_owner)
    request = dr.OutcomeRecordRequest(
        decision_id="dec_label",
        field_id="field-label",
        idempotency_key="same-key",
        actual=dr.OutcomeActualIn(actual_irrigation_mm=99.0),
    )
    if replay_decision != request.decision_id:
        with pytest.raises(HTTPException) as exc:
            await dr.record_outcome(request, _USER)
        assert (exc.value.status_code, exc.value.detail) == (409, "idempotency_key_in_use")
    else:
        result = await dr.record_outcome(request, _USER)
        assert result["replayed"] and result["metrics"]["canonical"] == "stored"
        assert result["planned_sources"] == {} and result["decision_link_status"] == "unlinked"
        assert result["success"] is True and result["recorded_by"] == "original-user"


@pytest.mark.unit
@pytest.mark.parametrize(
    "stored_field,request_field,expected",
    [
        ("field-label", None, "linked"),
        (None, "field-label", "unlinked"),
        (None, None, "missing"),
    ],
)
async def test_strict_outcome_field_and_orphan_truth(
    monkeypatch, stored_field, request_field, expected
):
    from types import SimpleNamespace

    monkeypatch.setattr(
        dr,
        "get_platform_decision_sor_mode",
        lambda: SimpleNamespace(strict_decision_service_required=True),
    )
    monkeypatch.delenv("SAHOOL_FARM_SCOPE_ENFORCE", raising=False)
    submitted = []

    async def read_owner(*args, **kwargs):
        return {
            "decision": {"decision_id": "dec_label", "field_id": stored_field, "decision_value": {}}
            if stored_field
            else None
        }

    async def write_owner(payload, *, tenant_id):
        submitted.append(payload)
        return {
            "authoritative": True,
            "persisted": True,
            "tenant_id": tenant_id,
            "decision_id": payload["decision_id"],
            "outcome_id": payload["outcome_id"],
            "outcome": payload,
        }

    monkeypatch.setattr(dr, "read_decision_owner", read_owner)
    monkeypatch.setattr(dr, "_mirror_outcome_to_service", write_owner)
    request = dr.OutcomeRecordRequest(
        decision_id="dec_label",
        field_id=request_field,
        planned=dr.OutcomePlannedIn(recommended_irrigation_mm=12.0),
    )
    if expected == "missing":
        with pytest.raises(HTTPException) as exc:
            await dr.record_outcome(request, _USER)
        assert exc.value.status_code == 404 and not submitted
    else:
        out = await dr.record_outcome(request, _USER)
        assert out["decision_link_status"] == expected
        assert submitted[0]["field_id"] == "field-label"
        assert out["planned_sources"]["recommended_irrigation_mm"] == "client_unverified"


@pytest.mark.unit
async def test_strict_outcome_replay_from_old_peer_does_not_invent_stored_metrics(monkeypatch):
    from types import SimpleNamespace

    monkeypatch.setattr(
        dr,
        "get_platform_decision_sor_mode",
        lambda: SimpleNamespace(strict_decision_service_required=True),
    )
    monkeypatch.delenv("SAHOOL_FARM_SCOPE_ENFORCE", raising=False)

    async def write_owner(payload, *, tenant_id):
        return {
            "authoritative": True,
            "persisted": True,
            "tenant_id": tenant_id,
            "decision_id": payload["decision_id"],
            "outcome_id": "out_stored",
            "replayed": True,
        }

    monkeypatch.setattr(dr, "_mirror_outcome_to_service", write_owner)
    with pytest.raises(HTTPException) as exc:
        await dr.record_outcome(dr.OutcomeRecordRequest(idempotency_key="one"), _USER)
    assert exc.value.status_code == 503


@pytest.mark.unit
@pytest.mark.parametrize(
    "stored_value,expected_success", [({}, None), ({"recommended_irrigation_mm": 12.0}, True)]
)
async def test_strict_outcome_persists_label_provenance_and_excludes_unverified(
    monkeypatch, stored_value, expected_success
):
    from types import SimpleNamespace

    from api.evidence_registry import evidence_from_persisted_outcomes

    monkeypatch.setattr(
        dr,
        "get_platform_decision_sor_mode",
        lambda: SimpleNamespace(strict_decision_service_required=True),
    )
    monkeypatch.delenv("SAHOOL_FARM_SCOPE_ENFORCE", raising=False)
    submitted = []

    async def read_owner(*args, **kwargs):
        return {
            "decision": {
                "decision_id": "dec_label",
                "field_id": "field-label",
                "decision_value": stored_value,
            }
        }

    async def write_owner(payload, *, tenant_id):
        submitted.append(payload)
        return {
            "authoritative": True,
            "persisted": True,
            "tenant_id": tenant_id,
            "decision_id": payload["decision_id"],
            "outcome_id": payload["outcome_id"],
            "outcome": payload,
        }

    monkeypatch.setattr(dr, "read_decision_owner", read_owner)
    monkeypatch.setattr(dr, "_mirror_outcome_to_service", write_owner)
    out = await dr.record_outcome(
        dr.OutcomeRecordRequest(
            decision_id="dec_label",
            planned=dr.OutcomePlannedIn(recommended_irrigation_mm=12.0),
            actual=dr.OutcomeActualIn(actual_irrigation_mm=12.0),
        ),
        _USER,
    )
    assert out["success"] is expected_success
    saved = submitted[0]["metrics"]
    assert saved["outcome_provenance"]["planned_sources"]["recommended_irrigation_mm"] == (
        "decision_record" if expected_success else "client_unverified"
    )
    if expected_success is None:
        assert saved["n_evaluated"] == 0 and saved["n_success"] == 0 and not saved["success_flags"]
        assert evidence_from_persisted_outcomes("R", [{"metrics": saved}])["sample_count"] == 0


@pytest.mark.unit
@pytest.mark.parametrize(
    "field,region,explicit",
    [
        ("field-b", "R", False),
        ("field-a", "Other", False),
        ("field-a", "R", True),
        ("field-a", "R", False),
    ],
)
async def test_standalone_idempotency_cannot_replay_different_operation(
    monkeypatch, field, region, explicit
):
    from types import SimpleNamespace

    monkeypatch.setattr(
        dr,
        "get_platform_decision_sor_mode",
        lambda: SimpleNamespace(strict_decision_service_required=True),
    )
    monkeypatch.delenv("SAHOOL_FARM_SCOPE_ENFORCE", raising=False)

    async def write_owner(payload, *, tenant_id):
        return {
            "authoritative": True,
            "persisted": True,
            "tenant_id": tenant_id,
            "decision_id": "dec_prior",
            "outcome_id": "out_prior",
            "replayed": True,
            "outcome": {
                "decision_id": "dec_prior",
                "outcome_id": "out_prior",
                "field_id": "field-a",
                "region": "R",
                "success": None,
                "metrics": {
                    "outcome_provenance": {
                        "version": 1,
                        "requested_decision_id": "dec_prior" if explicit else None,
                        "field_id": "field-a",
                        "region": "R",
                        "decision_link_status": "linked" if explicit else "unlinked",
                        "planned_sources": {},
                    }
                },
            },
        }

    monkeypatch.setattr(dr, "_mirror_outcome_to_service", write_owner)
    request = dr.OutcomeRecordRequest(field_id=field, region=region, idempotency_key="same-key")
    if field == "field-a" and region == "R" and not explicit:
        result = await dr.record_outcome(request, _USER)
        assert result["replayed"] is True and result["decision_id"] == "dec_prior"
        assert result["planned_sources"] == {} and result["decision_link_status"] == "unlinked"
    else:
        with pytest.raises(HTTPException) as exc:
            await dr.record_outcome(request, _USER)
        assert (exc.value.status_code, exc.value.detail) == (409, "idempotency_key_in_use")


@pytest.mark.unit
@pytest.mark.parametrize(
    "parent_created,field,region,explicit,expected",
    [
        ("2026-01-01T00:00:00+00:00", "field-label", "R", True, 200),
        ("2026-01-03T00:00:00+00:00", "field-label", "R", True, 503),
        ("2026-01-01T00:00:00+00:00", "field-other", "R", True, 409),
        ("2026-01-01T00:00:00+00:00", "field-label", "Other", True, 409),
        ("2026-01-01T00:00:00+00:00", "field-label", "R", False, 503),
    ],
)
async def test_historical_outcome_replay_requires_provable_older_parent(
    monkeypatch, parent_created, field, region, explicit, expected
):
    from types import SimpleNamespace

    monkeypatch.setattr(
        dr,
        "get_platform_decision_sor_mode",
        lambda: SimpleNamespace(strict_decision_service_required=True),
    )
    monkeypatch.delenv("SAHOOL_FARM_SCOPE_ENFORCE", raising=False)

    async def read_owner(*args, **kwargs):
        return {
            "decision": {
                "decision_id": "dec_old",
                "field_id": field,
                "created_at": parent_created,
                "decision_value": {},
            }
        }

    async def write_owner(payload, *, tenant_id):
        return {
            "authoritative": True,
            "persisted": True,
            "tenant_id": tenant_id,
            "decision_id": "dec_old",
            "outcome_id": "out_old",
            "replayed": True,
            "outcome": {
                "decision_id": "dec_old",
                "outcome_id": "out_old",
                "field_id": "field-label",
                "region": "R",
                "created_at": "2026-01-02T00:00:00+00:00",
                "metrics": {
                    "old": True,
                    "data_completeness": 1.0,
                    "metrics": [{"key": "irrigation", "status": "followed"}],
                    "n_evaluated": 1,
                    "n_success": 1,
                },
                "success": True,
            },
        }

    monkeypatch.setattr(dr, "read_decision_owner", read_owner)
    monkeypatch.setattr(dr, "_mirror_outcome_to_service", write_owner)
    request = dr.OutcomeRecordRequest(
        decision_id="dec_old" if explicit else None,
        field_id=field,
        region=region,
        idempotency_key="old-key",
    )
    if expected == 200:
        out = await dr.record_outcome(request, _USER)
        assert (
            out["replayed"]
            and out["planned_sources"] is None
            and out["decision_link_status"] == "unavailable"
        )
        assert out["success"] is None and out["historical_success"] is True
        assert out["historical_metrics"]["metrics"][0]["status"] == "followed"
        assert out["metrics"]["data_completeness"] == 0.0
        assert all(item["status"] == "needs_data" for item in out["metrics"]["metrics"])
        assert out["metrics"]["n_evaluated"] == out["metrics"]["n_success"] == 0
    else:
        with pytest.raises(HTTPException) as exc:
            await dr.record_outcome(request, _USER)
        assert exc.value.status_code == expected


@pytest.mark.unit
async def test_strict_outcome_uses_owner_canonical_downgrade(monkeypatch):
    from types import SimpleNamespace

    monkeypatch.setattr(
        dr,
        "get_platform_decision_sor_mode",
        lambda: SimpleNamespace(strict_decision_service_required=True),
    )
    monkeypatch.delenv("SAHOOL_FARM_SCOPE_ENFORCE", raising=False)

    async def read_owner(*args, **kwargs):
        return {
            "decision": {
                "decision_id": "dec_label",
                "field_id": "field-label",
                "decision_value": {"recommended_irrigation_mm": 12.0},
            }
        }

    async def write_owner(payload, *, tenant_id):
        metrics = {
            **payload["metrics"],
            "n_evaluated": 0,
            "n_success": 0,
            "success_flags": [],
            "outcome_provenance": {
                **payload["metrics"]["outcome_provenance"],
                "settlement": "unverified",
                "owner_label_verification": "unverified",
            },
        }
        return {
            "authoritative": True,
            "persisted": True,
            "tenant_id": tenant_id,
            "decision_id": payload["decision_id"],
            "outcome_id": payload["outcome_id"],
            "replayed": False,
            "outcome": {**payload, "metrics": metrics, "success": None},
        }

    monkeypatch.setattr(dr, "read_decision_owner", read_owner)
    monkeypatch.setattr(dr, "_mirror_outcome_to_service", write_owner)
    response = await dr.record_outcome(
        dr.OutcomeRecordRequest(
            decision_id="dec_label",
            field_id="field-label",
            actual=dr.OutcomeActualIn(actual_irrigation_mm=12.0),
        ),
        _USER,
    )
    assert response["success"] is None
    assert response["metrics"]["outcome_provenance"]["owner_label_verification"] == "unverified"


@pytest.mark.unit
@pytest.mark.parametrize("bad", [-1, "NaN", "Infinity"])
@pytest.mark.parametrize(
    "name", ["recommended_irrigation_mm", "expected_yield_t_ha", "season_budget_mm"]
)
def test_no_planned_number_is_negative_or_endless(name, bad):
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        dr.OutcomePlannedIn(**{name: bad})
    assert getattr(dr.OutcomePlannedIn(**{name: 0}), name) == 0
