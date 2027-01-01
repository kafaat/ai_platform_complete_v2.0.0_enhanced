"""عقد ``api/canonical_spectral_state.resolve_canonical_spectral_state`` (P0-2، نصف الطيف).

المُحلِّل يجيب سؤالاً واحداً: **ما الذي تعرفه المنصّة فعلاً عن طيف هذا الحقل الآن؟**
والجواب إمّا منتَج كنسيّ يقبله ``core/canonical_field_state.py``، أو ``None``.

الخطأ الذي تمنعه هذه الاختبارات ليس «قيمة خاطئة» بل **حضورٌ بلا معرفة**: منتَج مؤشّراته
كلّها ``None`` يرفع ``availability.spectral`` إلى ``True`` فتبدو الحالة أغنى ممّا هي.
الغياب المُعلَن أصدق من حضور فارغ.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from core.canonical_field_state import compose_canonical_field_state

pytestmark = pytest.mark.unit


def _grid(mean, *, real=True, source="cdse", date="2026-06-10", scene="S2_ABC", quality=None):
    return {
        "real_data": real,
        "source": source,
        "date": date,
        "scene_id": scene,
        "stats": {"mean": mean},
        **({"quality_status": quality} if quality is not None else {}),
    }


def _patch_grid(monkeypatch, by_index):
    """يُرقِّع الواجهة القانونيّة الوحيدة لحدود raster-service، لا النقل تحتها."""
    from api import canonical_spectral_state as mod

    calls: list[str] = []

    async def _fake(field_id, *, tenant_id=None, index="ndvi", date="latest", timeout_s=20.0):
        calls.append(index)
        value = by_index.get(index)
        if value is None:
            raise RuntimeError(f"no product for {index}")
        return value

    monkeypatch.setattr("api.raster_service_client.get_indicator_grid", _fake)
    return mod, calls


@pytest.mark.asyncio
async def test_absent_master_index_yields_absence_not_an_empty_product(monkeypatch):
    """NDVI سيّد: غيابه ⇒ ``None``. منتَج بمؤشّرات فارغة كان سيُعلن حضوراً بلا معرفة."""
    mod, _ = _patch_grid(monkeypatch, {"ndmi": _grid(0.31), "msi": _grid(1.2)})
    assert await mod.resolve_canonical_spectral_state(tenant_id="t1", field_id="f1") is None


@pytest.mark.asyncio
async def test_simulated_or_unreal_products_are_not_authority(monkeypatch):
    """`real_data=false` أو ``source=simulation`` ⇒ لا سلطة خادميّة (لا خلط مصادر)."""
    mod, _ = _patch_grid(monkeypatch, {"ndvi": _grid(0.62, source="simulation")})
    assert await mod.resolve_canonical_spectral_state(tenant_id="t1", field_id="f1") is None

    mod, _ = _patch_grid(monkeypatch, {"ndvi": _grid(0.62, real=False)})
    assert await mod.resolve_canonical_spectral_state(tenant_id="t1", field_id="f1") is None


@pytest.mark.asyncio
async def test_empty_field_id_does_not_call_raster_at_all(monkeypatch):
    mod, calls = _patch_grid(monkeypatch, {"ndvi": _grid(0.62)})
    assert await mod.resolve_canonical_spectral_state(tenant_id="t1", field_id="") is None
    assert calls == [], "حقل بلا معرّف لا يستحقّ نداءً شبكيّاً"


@pytest.mark.asyncio
async def test_resolved_product_is_accepted_by_the_composer(monkeypatch):
    """الاختبار الحاسم: المنتَج يمرّ **فعلاً** عبر فحص المخطّط في النواة.

    ``build_canonical_spectral_state`` يُصدِر المفتاح ``schema`` لا ``schema_version``؛
    و``_schema_of`` يقبل الاثنين. لو تغيّر أحدهما لصار المنتَج يُرفَض بصمت بوصفه
    ``spectral_noncanonical_schema`` — أي وصلٌ يبدو قائماً ولا يصل شيئاً.
    """
    mod, _ = _patch_grid(
        monkeypatch,
        {"ndvi": _grid(0.62), "ndre": _grid(0.28), "ndmi": _grid(0.31), "msi": _grid(1.2)},
    )
    product = await mod.resolve_canonical_spectral_state(tenant_id="t1", field_id="f1")
    assert product is not None
    assert product["schema"] == "canonical_spectral_state.v1"
    assert product["indices"] == {"ndvi": 0.62, "ndre": 0.28, "ndmi": 0.31, "msi": 1.2}
    assert product["evidence_ids"] == ["S2_ABC"]
    assert product["acquisition_date"] == "2026-06-10"

    state = compose_canonical_field_state(
        field_id="f1", season_id=None, as_of_time="2026-06-10T00:00:00Z", spectral=product
    )
    assert state.availability["spectral"] is True
    assert "spectral_missing" not in state.limitations
    assert "spectral_noncanonical_schema" not in state.limitations
    assert "spectral" in state.evidence_digests


@pytest.mark.asyncio
async def test_temporal_compatibility_is_declared_unverified_not_assumed(monkeypatch):
    """المسار الخادميّ لا يملك إثبات التوافق الزمنيّ بين NDMI وMSI، فلا يدّعيه.

    تمرير ``temporal_compatible=True`` كان سيرفع ``confirmation_available`` بلا دليل
    ويحوّل قراءتين من مشهدين مختلفين إلى «تأكيد إجهاد».
    """
    mod, _ = _patch_grid(monkeypatch, {"ndvi": _grid(0.62), "ndmi": _grid(0.31), "msi": _grid(1.2)})
    product = await mod.resolve_canonical_spectral_state(tenant_id="t1", field_id="f1")
    assert product["water_stress"]["confirmation_available"] is False
    assert product["water_stress"]["temporal_compatible"] is None
    assert "ndmi_msi_temporal_compatibility_not_verified" in product["limitations"]


@pytest.mark.asyncio
@pytest.mark.parametrize("quality, status", [(None, "degraded"), ("validated", "available")])
async def test_partial_indices_are_named_missing_not_dropped(monkeypatch, quality, status):
    # A real provider observation is not evidence that its scientific quality was validated.
    mod, _ = _patch_grid(monkeypatch, {"ndvi": _grid(0.62, quality=quality)})
    product = await mod.resolve_canonical_spectral_state(tenant_id="t1", field_id="f1")
    assert product["indices"]["ndvi"] == 0.62
    assert sorted(product["missing_indices"]) == ["msi", "ndmi", "ndre"]
    assert product["status"] == status
    assert product["quality_status"] == (quality or "unknown")
    assert product["index_provenance"]["ndvi"]["quality_status"] == (quality or "unknown")
    assert product["source_authority"] == "raster-service"
    assert product["water_stress"]["confirmation_available"] is False
    assert ("spectral_quality_not_eligible_for_confirmation" in product["limitations"]) is (
        quality != "validated"
    )


@pytest.mark.asyncio
async def test_transport_failure_on_the_master_index_is_absence_not_an_exception(monkeypatch):
    """fail-soft: انقطاع raster-service يُترجَم غياباً مُعلَناً، لا انفجاراً في مسار خدمة-لخدمة."""
    from api import canonical_spectral_state as mod

    async def _boom(*a, **k):
        raise TimeoutError("raster unreachable")

    monkeypatch.setattr("api.raster_service_client.get_indicator_grid", _boom)
    assert await mod.resolve_canonical_spectral_state(tenant_id="t1", field_id="f1") is None


_REPLY = Path(__file__).resolve().parents[3] / "tests_v9/fixtures/raster_indicator_grid_reply.json"


def _reply(index, *, mean=0.5, product=None, named=None, **more):
    """raster-service's recorded reply. Its own test_clip_grid compares it with the live one."""
    body = json.loads(_REPLY.read_text(encoding="utf-8"))
    body |= {
        "field_id": "f1",
        "index": named or index,
        "stats": {"min": mean, "max": mean, "mean": mean},
    }
    body["indicator_product"].update(field_id="f1", index=named or index)
    body["indicator_product"].update(product or {})
    return body | more


async def _resolved(monkeypatch, **case):
    mod, _ = _patch_grid(monkeypatch, {"ndvi": _reply("ndvi", **case)})
    return await mod.resolve_canonical_spectral_state(tenant_id="t1", field_id="f1")


@pytest.mark.asyncio
async def test_an_image_that_passed_rasters_gate_is_validated_and_says_by_what(monkeypatch):
    product = await _resolved(monkeypatch)
    assert "quality_status" not in _reply("ndvi"), "raster-service sends no such field"
    assert product["quality_status"] == "validated" and product["status"] == "available"
    record = product["index_provenance"]["ndvi"]
    assert record["quality_status"] == "validated"
    assert record["quality_basis"] == "raster_quality_gate"
    assert product["limitations"] == ["spectral_water_confirmation_unavailable"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case",
    [
        {"product": {"quality_gate_passed": None}},
        {"product": {"quality_gate_passed": "true"}},
        {"product": {"estimated": True}},
        {"field_id": None},
        {"indicator_product": None},
        {"quality_status": "degraded"},
    ],
)
async def test_nothing_less_than_the_gate_validates_an_image(monkeypatch, case):
    product = await _resolved(monkeypatch, **case)
    assert product["quality_status"] == "unknown"
    assert "quality_basis" not in product["index_provenance"]["ndvi"]
    assert "spectral_quality_not_eligible_for_confirmation" in product["limitations"]


@pytest.mark.asyncio
async def test_an_image_named_for_another_index_is_no_state_at_all(monkeypatch):
    assert await _resolved(monkeypatch, named="ndmi") is None


@pytest.mark.asyncio
async def test_an_image_raster_refused_is_no_state_at_all(monkeypatch):
    assert await _resolved(monkeypatch, product={"quality_gate_passed": False}) is None


@pytest.mark.asyncio
async def test_the_gate_of_two_images_confirms_no_water_stress(monkeypatch):
    """ADR-0069 shows the index. Whether it may raise an irrigation alarm is not decided there."""
    from datetime import date

    from api.canonical_water_stress import canonical_water_stress, water_stress_spectral_inputs

    dry = {"ndvi": 0.5, "ndre": 0.2, "ndmi": -0.3, "msi": 1.9}
    mod, _ = _patch_grid(monkeypatch, {ix: _reply(ix, mean=v) for ix, v in dry.items()})
    product = await mod.resolve_canonical_spectral_state(tenant_id="t1", field_id="f1")
    assert product["quality_status"] == "validated"
    inputs = water_stress_spectral_inputs(product)
    assert inputs["ndmi"] == -0.3 and inputs["quality_status"] == "unknown"
    row = {"depletion_mm": 95.0, "taw_mm": 100.0, "depletion_confidence": 0.9}
    told = canonical_water_stress(
        {**row, **inputs}, as_of=date(2026, 5, 2), max_spectral_age_days=12
    )
    assert told["water_stress_class"] == "critical"
    assert told["spectral_confirmation_available"] is False
    assert told["escalation_eligible"] is False
    # The same reading with a quality its owner declared: the pair is what the gate leaves open.
    declared = canonical_water_stress(
        {**row, **inputs, "quality_status": "validated"},
        as_of=date(2026, 5, 2),
        max_spectral_age_days=12,
    )
    assert declared["escalation_eligible"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("legacy", "captured", "compatible"),
    [
        ("2026-06-10", "2026-06-11T00:30:00+03:00", True),
        ("2026-06-11T00:30:00+03:00", "2026-06-10", True),
        ("2026-06-10T21:30:00Z", "2026-06-11T00:30:00+03:00", True),
        ("2026-06-10", "2026-06-10T00:30:00+03:00", False),
        ("2026-06-10", "bad-clock", False),
    ],
)
async def test_acquisition_aliases_must_agree_in_utc(monkeypatch, legacy, captured, compatible):
    product = await _resolved(
        monkeypatch,
        date=legacy,
        product={"date": None, "provenance": {"capture_datetime": captured}},
    )
    if compatible:
        assert product["index_provenance"]["ndvi"]["acquisition_date"] == legacy
    else:
        assert product is None


@pytest.mark.asyncio
async def test_inconsistent_geometry_revision_is_not_an_observation(monkeypatch):
    assert (
        await _resolved(monkeypatch, geometry_revision=2, grid_identity={"geometry_revision": 3})
        is None
    )
