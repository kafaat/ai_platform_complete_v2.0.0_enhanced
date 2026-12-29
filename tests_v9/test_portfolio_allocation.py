"""اختبار توزيع ماء المزرعة متعدّد المصادر (#386) — نقيّ حتميّ.

يثبت: (أ) «إجهاد الحقل الأدنى لحماية الأعلى أولويّة»؛ (ب) الأرضيّة الدنيا تُحمى أوّلاً؛
(ج) قيد المصادر (حقل يُسحَب من بئره فقط)؛ (د) سعة المصدر لا تُتجاوَز؛ (هـ) ماء وافر ⇒
الكلّ full؛ (و) unmet عند النقص؛ (ز) calibrated=False. بلا شبكة/قاعدة.
"""

from __future__ import annotations

import os
import sys

import pytest

pytestmark = pytest.mark.unit

_PLATFORM = os.path.join(os.path.dirname(__file__), "..", "services/sahool-platform")
if _PLATFORM not in sys.path:
    sys.path.insert(0, _PLATFORM)

from api.portfolio_allocation import (  # noqa: E402
    PortfolioField,
    WaterSource,
    allocate_portfolio,
)


def _f(fid, margin, demand, priority=1, floor=0.0, srcs=None):
    return PortfolioField(
        fid, margin, demand, priority=priority, min_water_fraction=floor, source_ids=srcs or []
    )


def test_high_priority_protected_low_stressed():
    # ماء يكفي حقلاً واحداً؛ الأولويّة الأعلى (field1) تُحمى، field3 يُجهَد.
    fields = [
        _f("field1", margin=1000.0, demand=1000.0, priority=5),
        _f("field3", margin=1200.0, demand=1000.0, priority=1),
    ]
    sources = [WaterSource("well", 1000.0)]
    res = allocate_portfolio(fields, sources)
    by = {f["field_id"]: f for f in res["fields"]}
    assert by["field1"]["status"] == "full"  # محميّ رغم إنتاجيّته الأدنى
    assert by["field3"]["status"] == "unmet"  # أُجهِد لحماية الأعلى أولويّة
    assert "field3" in res["unmet_fields"]


def test_minimum_floor_protected_first():
    # field_low أولويّة أدنى لكن له أرضيّة 0.5 ⇒ يُحمى نصفه قبل تعظيم الأعلى.
    fields = [
        _f("hi", margin=1000.0, demand=1000.0, priority=5),
        _f("low", margin=900.0, demand=1000.0, priority=1, floor=0.5),
    ]
    sources = [WaterSource("well", 1200.0)]  # 500 أرضيّة low + 700 لـhi
    res = allocate_portfolio(fields, sources)
    by = {f["field_id"]: f for f in res["fields"]}
    assert by["low"]["allocated_m3"] >= 500.0  # أرضيّته محميّة
    assert by["hi"]["allocated_m3"] == pytest.approx(700.0)  # الباقي
    assert "low" in res["protected_fields"]


def test_source_eligibility_respected():
    # field_a يُسحَب من well_a فقط؛ well_b لا يخدمه رغم سعته.
    fields = [_f("a", 1000.0, 500.0, srcs=["well_a"])]
    sources = [WaterSource("well_a", 200.0), WaterSource("well_b", 1000.0)]
    res = allocate_portfolio(fields, sources)
    by = {f["field_id"]: f for f in res["fields"]}
    assert by["a"]["allocated_m3"] == pytest.approx(200.0)  # محدود بـwell_a
    assert by["a"]["sources_used"] == {"well_a": 200.0}


def test_source_capacity_not_exceeded():
    fields = [_f("a", 1000.0, 2000.0)]
    sources = [WaterSource("w1", 300.0), WaterSource("w2", 400.0)]
    res = allocate_portfolio(fields, sources)
    for s in res["sources"]:
        assert s["used_m3"] <= s["capacity_m3"] + 1e-9
    assert res["total_allocated_m3"] == pytest.approx(700.0)


def test_abundant_all_full():
    fields = [_f("a", 1000.0, 500.0), _f("b", 800.0, 500.0)]
    sources = [WaterSource("w", 5000.0)]
    res = allocate_portfolio(fields, sources)
    assert all(f["status"] == "full" for f in res["fields"])
    assert res["total_expected_margin"] == pytest.approx(1800.0)


def test_calibrated_false():
    res = allocate_portfolio([_f("a", 100.0, 100.0)], [WaterSource("w", 100.0)])
    assert res["calibrated"] is False


def test_reassigns_across_a_chain_without_reducing_protected_fields():
    fields = [
        _f("a", 9, 100, 3, 1, ["1", "2"]),
        _f("b", 6, 100, 2, 1, ["2", "3"]),
        _f("c", 1, 100, 1, 1, ["1"]),
    ]
    plan = allocate_portfolio(fields, [WaterSource(k, 100) for k in "123"])
    assert [row["sources_used"] for row in plan["fields"]] == [{"2": 100}, {"3": 100}, {"1": 100}]


def test_rejects_duplicate_capacity_identifiers():
    with pytest.raises(ValueError):
        allocate_portfolio([], [WaterSource("a", 12), WaterSource("a", 14)])


def test_trace_ions_stay_distinct_and_require_complete_active_shares():
    from core.irrigation_water_analysis import compute_blend_water_quality

    parts = [
        dict(source_id="a", mixing_ratio=0.25, boron_mg_l=0, chloride_mg_l=20),
        dict(source_id="b", mixing_ratio=0.75, boron_mg_l=2),
        dict(source_id="c", mixing_ratio=0),
    ]
    out = compute_blend_water_quality(parts)
    assert out["boron_mg_l"] == 1.5
    assert out["chloride_mg_l"] is None
    parts[1]["chloride_mg_l"] = 100
    assert compute_blend_water_quality(parts)["chloride_mg_l"] == 80
    parts[1]["boron_mg_l"] = float("nan")
    assert compute_blend_water_quality(parts)["boron_mg_l"] is None


def test_http_rejects_duplicate_capacity_identifiers():
    from api.platform_runtime import get_current_user
    from api.routers.field_portfolio import router
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_current_user] = lambda: object()
    response = TestClient(app).post(
        "/api/v1/field-portfolio/allocate",
        json={"sources": [{"source_id": "A", "capacity_m3": 1}] * 2},
    )
    assert response.status_code == 422


@pytest.mark.parametrize(
    "path,data",
    [
        ("allocate", {"sources": [{"source_id": "A", "capacity_m3": True}]}),
        (
            "allocate",
            {
                "fields": [
                    dict(field_id="f", expected_margin=1, water_demand_m3=5, min_water_fraction=50)
                ]
            },
        ),
        ("optimize", {"fields": [dict(field_id="f", expected_margin=1, water_demand_m3=5)] * 2}),
        ("optimize", {"fields": [dict(field_id="f", expected_margin=1, water_demand_m3=-5)]}),
    ],
)
def test_bad_capacity_or_field_inputs_are_rejected(path, data):
    from api.platform_runtime import get_current_user
    from api.routers.field_portfolio import router
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_current_user] = lambda: object()
    assert TestClient(app).post("/api/v1/field-portfolio/" + path, json=data).status_code == 422


def test_a_large_farm_group_is_allocated_without_searching_every_pair():
    """600 fields over 100 shared sources took seconds: the search went on after every source
    had been asked, and after the last cubic metre was gone."""
    import random

    from api import portfolio_allocation as owner

    pick = random.Random(1)
    names = [f"s{i}" for i in range(100)]
    fields = [_f(f"f{i}", 5, pick.uniform(1, 100), srcs=pick.sample(names, 3)) for i in range(600)]
    sources = [WaterSource(name, 100) for name in names]
    pops = 0

    class Counted(owner.deque):
        def popleft(self):
            nonlocal pops
            pops += 1
            return super().popleft()

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(owner, "deque", Counted)
        out = allocate_portfolio(fields, sources)
    assert sum(f["allocated_m3"] for f in out["fields"]) == pytest.approx(10_000, abs=5)
    assert pops < 30_000
