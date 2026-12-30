from dataclasses import replace
from datetime import date

import pytest
from api import recommendations_hub as hub


def sample():
    return hub.RecommendationContext(
        field_id="a",
        crop="wheat",
        stage="development",
        sowing_date=date(2026, 4, 8),
        today=date(2026, 5, 8),
        et0_mm=6,
        rain_recent_mm=0,
        forecast_rain_mm=0,
        temp_c=21,
        humidity_pct=81,
        rain_mm_3d=12,
        salinity_class="low",
    )


def results(ev):
    return {row.id: row.status for row in ev.engines}


@pytest.mark.parametrize("name", [engine.id for engine in hub._REGISTRY])
def test_exception_is_local_and_never_authorizes_irrigation_on_safety_failure(name, monkeypatch):
    ctx = sample()
    original = hub.build_recommendations(ctx)

    def broken(copy):
        copy.stage = None
        raise RuntimeError("private detail")

    modified = [replace(e, builder=broken) if e.id == name else e for e in hub._REGISTRY]
    monkeypatch.setattr(hub, "_REGISTRY", modified)
    batch = hub.evaluate_recommendations(ctx)
    failed_category = "irrigation" if name == "salinity_caution" else name
    assert batch.recommendations == [r for r in original if r.category != failed_category]
    assert ctx.stage == "development" and batch.partial
    assert results(batch)[name] == "failed"
    if name == "salinity_caution":
        assert results(batch)["irrigation"] == "blocked"
    assert "private detail" not in str(batch)


def test_every_required_input_is_enforced_without_silencing_other_engines():
    for engine in hub._REGISTRY:
        for key in engine.required_inputs:
            batch = hub.evaluate_recommendations(replace(sample(), **{key: None}))
            assert results(batch)[engine.id] == "missing_data"
            for other in hub._REGISTRY:
                if key not in other.required_inputs:
                    assert results(batch)[other.id] in {"ready", "no_action"}


def test_disabled_and_source_failure_have_separate_statuses():
    batch = hub.evaluate_recommendations(
        replace(sample(), temp_c=None),
        enabled_ids={"yield", "disease"},
        unavailable=frozenset({"temp_c"}),
    )
    assert results(batch) == dict(
        irrigation="disabled",
        fertilizer="disabled",
        salinity_caution="disabled",
        disease="unavailable",
        **{"yield": "ready"},
    )
    assert (
        results(hub.evaluate_recommendations(replace(sample(), salinity_class="critical")))[
            "salinity_caution"
        ]
        == "ready"
    )


def test_permission_failure_is_not_a_partial_result(monkeypatch):
    def denied(_ctx):
        raise PermissionError

    monkeypatch.setattr(hub, "_REGISTRY", [replace(hub._REGISTRY[0], builder=denied)])
    with pytest.raises(PermissionError):
        hub.evaluate_recommendations(sample())
