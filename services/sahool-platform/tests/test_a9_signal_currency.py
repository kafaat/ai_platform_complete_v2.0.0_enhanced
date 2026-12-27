"""Preserve source eligibility through normalization and field-state composition."""

from types import SimpleNamespace

import pytest
from core import field_intelligence_adapters as adapters
from core.agronomic_state_engine import compose_field_state
from core.field_intelligence_coordinator import CollectorResult, normalize_signals


def _state(**raw):
    return compose_field_state("field", normalize_signals(CollectorResult(raw=raw)))


@pytest.mark.parametrize("meta", [{}, {"cloud_cover": {"current": False}}])
def test_unbound_or_stale_cloud_cannot_shift_radar_weight(meta):
    own = {"current": True, "field_coverage": 0.95}
    sensing = {
        "ndvi": 0.7,
        "rvi": 0.2,
        "index_observations": {"ndvi": own, "rvi": own, **meta},
    }
    baseline = _state(sensing=sensing).operational_truths
    state = _state(sensing={**sensing, "cloud_cover": 90.0})
    assert state.operational_truths["crop_vigor"] == baseline["crop_vigor"]
    assert state.operational_truths["cloud_cover_pct"] is None
    assert "cloud_cover (not current)" in state.missing_signals


@pytest.mark.parametrize("cloud", [0.0, 90.0])
@pytest.mark.parametrize("legacy", [True, False])
def test_current_and_legacy_cloud_are_preserved(cloud, legacy):
    sensing = {"ndvi": 0.7, "rvi": 0.2, "cloud_cover": cloud}
    if not legacy:
        sensing["index_observations"] = {
            key: {"current": True} for key in ("ndvi", "rvi", "cloud_cover")
        }
    assert _state(sensing=sensing).operational_truths["cloud_cover_pct"] == cloud


@pytest.mark.parametrize("flags", [{}, {"current": True}, {"current": False}])
def test_soil_currency_reaches_salinity_gate(flags):
    state = _state(soil={"ec_dsm": 9.0, **flags})
    current = flags.get("current", True)
    assert ("salinity_risk" in state.operational_truths) is current
    assert ("soil_ec (not current)" in state.missing_signals) is not current
    assert (state.confidence == "none") is not current


@pytest.mark.parametrize(
    ("answer", "heard"),
    [
        ({"cloud_cover": 90.0}, True),
        ({"cloud_cover": 90.0, "evidence": {"ndvi": {"cloud_pct": 5.0}}}, True),
        # Named by no image and by no caller: an answer without evidence cannot say whose it is.
        ({"cloud_pct": 90.0}, False),
    ],
)
def test_the_callers_own_cloud_is_heard(monkeypatch, answer, heard):
    monkeypatch.setattr(adapters, "get_indices_sync", lambda *_, **__: {"ndvi": 0.7} | answer)
    sensing = adapters.sensing_adapter(
        SimpleNamespace(field_id="field", tenant_id="tenant", lat=15.0, lon=44.0)
    )
    signals = normalize_signals(CollectorResult(raw={"sensing": sensing}))
    (cloud,) = [s for s in signals if s.source == "cloud_cover"]
    assert (cloud.value, cloud.current) == (90.0, heard)


@pytest.mark.parametrize("age, expected", [(364, True), (365, False), (-1, False), (None, False)])
def test_lab_ec_uses_its_own_day(age, expected):
    from datetime import UTC, datetime, timedelta

    from core.field_intelligence_adapters import soil_signal_from_profile

    today = datetime.now(UTC).date()
    ec = {
        "value": 9.0,
        "unit": "dS/m",
        "selected_source": "laboratory",
        "verification_required": False,
        "observed_at": (today - timedelta(days=age)).isoformat() if age is not None else None,
    }
    profile = {
        "quality_gate": {"passed": True},
        "effective_at": today.isoformat(),
        "layers": [{"properties": {"ec": ec}}],
    }
    soil = soil_signal_from_profile(profile)
    assert soil["current"] is expected
    assert ("salinity_risk" in _state(soil=soil).operational_truths) is expected


def _ec(value, *, days=10, verified=True, name="ec", source="laboratory", **layer):
    from datetime import UTC, datetime, timedelta

    ec = {
        "value": value,
        "unit": "dS/m",
        "selected_source": source,
        "verification_required": None if verified is None else not verified,
        "observed_at": (datetime.now(UTC) - timedelta(days=days)).isoformat(),
    }
    return {"properties": {name: ec}, **layer}


@pytest.mark.parametrize(
    "surface, expected",
    [
        # The subsoil does not answer for a surface whose reading does not count ...
        ([_ec(9.0, verified=False, depth_from_cm=0, depth_to_cm=30)], None),
        ([_ec(9.0, days=400, depth_from_cm=0, depth_to_cm=30)], None),
        # ... but another reading of the surface does.
        (
            [
                _ec(1.0, days=400, depth_from_cm=0, depth_to_cm=20),
                _ec(9.0, depth_from_cm=0, depth_to_cm=30),
            ],
            "critical",
        ),
        # A flag that is absent is not a verification; another extract, or one nobody named, is
        # not compared with the limits, and hides the subsoil all the same.
        ([_ec(9.0, verified=None, depth_from_cm=0, depth_to_cm=30)], None),
        ([_ec(9.0, name="ec_unspecified", depth_from_cm=0, depth_to_cm=30)], None),
        ([_ec(9.0, name="ec_1_5", depth_from_cm=0, depth_to_cm=30)], None),
        # A high reading still to be verified is not hidden by a lower one; a low one hides none.
        (
            [
                _ec(9.0, verified=False, depth_from_cm=0, depth_to_cm=15),
                _ec(1.0, depth_from_cm=0, depth_to_cm=30),
            ],
            None,
        ),
        (
            [
                _ec(1.0, verified=False, depth_from_cm=0, depth_to_cm=15),
                _ec(9.0, depth_from_cm=0, depth_to_cm=30),
            ],
            "critical",
        ),
        (
            [
                _ec(9.5, verified=False, depth_from_cm=0, depth_to_cm=15),
                _ec(9.0, depth_from_cm=0, depth_to_cm=30),
            ],
            "critical",
        ),
        (
            [
                _ec(5.0, verified=False, depth_from_cm=0, depth_to_cm=15),
                _ec(5.0, depth_from_cm=0, depth_to_cm=30),
            ],
            "moderate",
        ),
        # A year later the high one is history, and the new one speaks.
        (
            [
                _ec(9.0, days=400, depth_from_cm=0, depth_to_cm=15),
                _ec(1.0, depth_from_cm=0, depth_to_cm=30),
            ],
            "low",
        ),
    ],
)
def test_the_salinity_of_the_surface_is_its_own_or_unknown(surface, expected):
    from core.field_intelligence_adapters import soil_signal_from_profile

    layers = [_ec(1.0, depth_from_cm=60, depth_to_cm=90), *surface]
    soil = soil_signal_from_profile({"quality_gate": {"passed": True}, "layers": layers})
    assert soil["depth_from_cm"] == 0
    state = _state(soil=soil)
    assert state.operational_truths.get("salinity_class") == expected
    assert any("soil_ec" in missing for missing in state.missing_signals) is (expected is None)


@pytest.mark.parametrize(
    "sample_age, approved, expected",
    [(800, True, None), (10, True, "critical"), (10, False, None)],
)
def test_a_lab_sample_typed_today_is_judged_by_the_day_it_was_collected(
    monkeypatch, sample_age, approved, expected
):
    """The platform's payload, soil-service's own intake and profile, and back to the signal."""
    import asyncio
    import importlib.util
    import json
    from datetime import UTC, datetime, timedelta
    from pathlib import Path

    from api import soil_evidence_bridge as bridge
    from core.field_intelligence_adapters import soil_signal_from_profile

    def soil_service(name):
        path = Path(__file__).resolve().parents[2] / "soil-service" / f"{name}.py"
        spec = importlib.util.spec_from_file_location(f"a9_soil_{name}", path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    sent = {}

    class _Client:
        def __init__(self, **_kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_exc):
            return False

        async def post(self, _url, json, headers):
            sent.update(json)
            raise RuntimeError("only the payload is needed")

    monkeypatch.setenv("SAHOOL_AGENT_TOKEN", "test-only")
    monkeypatch.setattr(bridge.httpx, "AsyncClient", _Client)
    now = datetime.now(UTC)
    row = {"observed_at": now, "method_code": "saturated_paste"}
    tenant = "00000000-0000-0000-0000-000000000001"
    with pytest.raises(RuntimeError, match="only the payload"):
        asyncio.run(
            bridge.publish_soil_lab_evidence(
                tenant_id=tenant,
                field_id="f1",
                sample={
                    "sample_id": "s-1",
                    "sampled_on": now.date() - timedelta(days=sample_age),
                    "created_at": now,
                },
                results={"ec_dsm": 9.0, "ph": 7.0},
                result_rows=[
                    {**row, "analyte": "ec_dsm", "result_id": "r-1", "value_json": "9.0"},
                    {**row, "analyte": "ph", "result_id": "r-2", "value_json": "7.0"},
                ],
            )
        )
    wire = json.loads(json.dumps(sent))
    times = {k: datetime.fromisoformat(v) for k, v in wire["observed_at_by_property"].items()}
    take = soil_service("evidence_adapters").observations_from_properties
    stored = []
    for name, value in wire["properties"].items():
        [item] = take(
            tenant_id=tenant,
            field_id="f1",
            source_type=soil_service("evidence_adapters").SoilObservationSource.LABORATORY,
            source_id=wire["source_id"],
            properties={name: value},
            observed_at_by_property=times,
            approved=approved or name == "ph",  # an accepted pH passes the profile's gate
            provenance=wire["provenance"],
        )
        stored.append(
            item.model_dump()
            | {
                "value_json": item.value,
                "source_type": item.source_type.value,
                "quality_status": item.quality_status.value,
                "provenance": json.dumps(item.provenance),  # as PostgreSQL gives it back
            }
        )
    snapshot = soil_service("profile_composer").compose_snapshot(
        tenant_id=tenant, field_id="f1", observations=stored
    )
    profile = snapshot.model_dump(mode="json")
    assert profile["quality_gate"]["passed"] is True
    state = _state(soil=soil_signal_from_profile(profile))
    assert state.operational_truths.get("salinity_class") == expected


def test_a_sample_without_a_collection_day_is_of_the_day_it_was_registered():
    from datetime import UTC, date, datetime

    from api.soil_evidence_bridge import _sampled_on

    registered = datetime(2026, 3, 4, 23, 30, tzinfo=UTC)
    assert _sampled_on({"sampled_on": date(2026, 3, 1), "created_at": registered}) == "2026-03-01"
    assert _sampled_on({"sampled_on": None, "created_at": registered}) == "2026-03-04"
    assert _sampled_on({}) is None


def test_the_age_of_a_lab_reading_is_in_calendar_days_and_a_later_instant_is_ahead():
    from datetime import UTC, datetime, time, timedelta

    from core.field_intelligence_adapters import soil_signal_from_profile

    now = datetime.now(UTC)
    last_moment = datetime.combine(now.date() - timedelta(days=365), time.max, UTC)
    for sampled in (last_moment, now + timedelta(minutes=5)):
        layer = _ec(9.0, depth_from_cm=0)
        layer["properties"]["ec"]["observed_at"] = sampled.isoformat()
        soil = soil_signal_from_profile({"quality_gate": {"passed": True}, "layers": [layer]})
        assert soil["current"] is False, sampled


def test_a_sensor_or_a_field_meter_near_the_surface_hides_no_laboratory_reading():
    from core.field_intelligence_adapters import soil_signal_from_profile

    near = [_ec(1.0, source=source, depth_from_cm=0) for source in ("sensor", "field")]
    layers = [*near, _ec(9.0, depth_from_cm=20)]
    soil = soil_signal_from_profile({"quality_gate": {"passed": True}, "layers": layers})
    assert (soil["ec_dsm"], soil["current"]) == (9.0, True)


@pytest.mark.parametrize("value", [-1, float("inf"), float("nan"), 10**400, True, 0.0])
def test_a_value_that_is_no_measurement_is_no_signal(value):
    from core.field_intelligence_adapters import soil_signal_from_profile

    soil = soil_signal_from_profile({"quality_gate": {"passed": True}, "layers": [_ec(value)]})
    assert (soil and soil["current"]) == (None if value != 0.0 or value is True else True)


@pytest.mark.parametrize(
    "surface, deep, expected",
    [
        # The warning of the subsoil is heard over a surface that is not known ...
        (_ec(1.0, name="ec_unspecified", depth_from_cm=0), {"value": 8.0}, "critical"),
        (_ec(1.0, days=400, depth_from_cm=0), {"value": 9.0}, "critical"),
        # ... what is less than one reassures, and is not.
        (_ec(9.0, verified=False, depth_from_cm=0), {"value": 7.9}, None),
        # It must count itself, and it does not outweigh a surface that is known.
        (_ec(1.0, name="ec_1_5", depth_from_cm=0), {"value": 9.0, "days": 400}, None),
        (_ec(1.0, name="ec_1_5", depth_from_cm=0), {"value": 9.0, "verified": False}, None),
        (_ec(1.0, name="ec_1_5", depth_from_cm=0), {"value": 9.0, "name": "ec_1_5"}, None),
        (_ec(1.0, depth_from_cm=0), {"value": 9.0}, "low"),
    ],
)
def test_the_subsoil_warns_but_does_not_reassure(surface, deep, expected):
    from core.field_intelligence_adapters import soil_signal_from_profile

    layers = [_ec(1.0, depth_from_cm=30), _ec(depth_from_cm=60, **deep), surface]
    soil = soil_signal_from_profile({"quality_gate": {"passed": True}, "layers": layers})
    assert _state(soil=soil).operational_truths.get("salinity_class") == expected


def test_a_higher_reading_that_does_not_count_hides_no_warning_of_the_subsoil():
    from core.field_intelligence_adapters import soil_signal_from_profile

    layers = [
        _ec(1.0, name="ec_1_5", depth_from_cm=0),
        _ec(8.5, depth_from_cm=30),
        _ec(9.5, verified=False, depth_from_cm=60),
    ]
    soil = soil_signal_from_profile({"quality_gate": {"passed": True}, "layers": layers})
    assert (soil["ec_dsm"], soil["current"]) == (8.5, True)
    assert not {"in_time", "too_old"} & set(soil)


@pytest.mark.parametrize("change", [{"unit": "uS/cm"}, {"name": "ecology"}, {"name": "ph"}])
def test_only_electrical_conductivity_in_its_own_unit_is_read(change):
    from core.field_intelligence_adapters import soil_signal_from_profile

    layer = _ec(9000.0, name=change.get("name", "ec"))
    for reading in layer["properties"].values():
        reading["unit"] = change.get("unit", "dS/m")
    assert soil_signal_from_profile({"quality_gate": {"passed": True}, "layers": [layer]}) is None


_THEN = "2024-05-01T08:00:00+00:00"


def _deep(value, top, bottom, at=None, **said):
    layer = _ec(value, depth_from_cm=top, **said) | {"depth_to_cm": bottom}
    if at:
        layer["properties"]["ec"]["observed_at"] = at
    return layer


def _run(layers, monkeypatch):
    """The whole path on an accepted profile, with every other gate open."""
    from core.field_intelligence_adapters import soil_signal_from_profile
    from core.field_intelligence_coordinator import FieldRequest, run_field_intelligence

    monkeypatch.setenv("FIELD_INTELLIGENCE_DIRECT_EXECUTABLE_ENABLED", "1")
    profile = {"quality_gate": {"passed": True}, "layers": layers}
    return run_field_intelligence(
        FieldRequest(field_id="f1", lat=15.0, lon=44.0, crop="wheat", tenant_id="t1"),
        soil_fn=lambda _: soil_signal_from_profile(profile),
        sensing_fn=lambda _: {"ndvi": 0.6, "field_coverage": 1.0},
        ndvi_history=[0.8, 0.75, 0.7, 0.65, 0.6],  # falling: the decision is actionable
        guardrails_fn=lambda *_: {"status": "approved"},
    )


@pytest.mark.parametrize(
    "layers, asked",
    [
        ([_ec(9.0, days=400, depth_from_cm=0)], 9.0),
        ([_ec(9.0, days=365, depth_from_cm=0)], 9.0),
        ([_ec(8.0, days=400, depth_from_cm=0)], 8.0),
        ([_ec(7.9, days=400, depth_from_cm=0)], None),
        # From any depth, and past a newer reading that does not count as ECe.
        ([_ec(1.0, days=400, depth_from_cm=0), _ec(9.0, days=500, depth_from_cm=30)], 9.0),
        ([_ec(3.0, name="ec_1_5", depth_from_cm=0), _ec(9.0, days=400, depth_from_cm=0)], 9.0),
        # A current reading answers instead; another extract, a day ahead or one that is not
        # old but still to be verified was never the last ECe.
        ([_ec(1.0, depth_from_cm=0), _ec(9.0, days=400, depth_from_cm=0)], None),
        ([_ec(9.0, name="ec_1_5", days=400, depth_from_cm=0)], None),
        ([_ec(9.0, days=-2, depth_from_cm=0)], None),
        ([_ec(9.0, verified=False, depth_from_cm=0)], None),
        ([_ec(9.0, days=400, verified=False, depth_from_cm=0)], None),
        # A later ECe of the whole of its depth was the last one there, old itself or not.
        ([_deep(1.0, 0, 60, days=400), _deep(9.0, 0, 30, days=800)], None),
        ([_deep(1.0, 0, 30, days=400), _deep(9.0, 0, 30, days=800)], None),
        ([_deep(1.0, 0, 60, days=800), _deep(9.0, 0, 30, days=400)], 9.0),
        ([_deep(1.0, 0, 60, at=_THEN), _deep(9.0, 0, 30, at=_THEN)], 9.0),
        ([_deep(1.0, "0", "60", days=400), _deep(9.0, 0, 30, days=800)], 9.0),
        ([_deep(1.0, 10, 60, days=400), _deep(9.0, 0, 30, days=800)], 9.0),
        ([_deep(1.0, 0, 20, days=400), _deep(9.0, 0, 30, days=800)], 9.0),
        ([_deep(1.0, 0, 60, days=-2), _deep(9.0, 0, 30, days=800)], 9.0),
        ([_deep(1.0, 0, 60, days=400, verified=False), _deep(9.0, 0, 30, days=800)], 9.0),
        ([_deep(1.0, 0, None, days=400), _deep(9.0, 0, 30, days=800)], 9.0),
        (
            [
                _ec(3.0, name="ec_1_5", depth_from_cm=0),
                _deep(9.0, 30, 60, days=400),
                _deep(1.0, 30, 90),
            ],
            None,
        ),
    ],
)
def test_the_last_critical_salinity_past_its_age_asks_a_person(layers, asked, monkeypatch):
    """The owner, 2026-12-26: a critical salinity older than a year asks for a human review."""
    from core.alert_engine import evaluate_alerts

    result = _run(layers, monkeypatch)
    state, decision = result.canonical_state, result.policy_decision
    assert decision["actionable"] is True
    assert "critical" != state.operational_truths.get("salinity_class")
    told = [a for a in evaluate_alerts(state) if a["code"] == "salinity_critical"]
    if asked is None:
        assert "requires_human_review" not in decision and told == []
        assert "last_critical_ece" not in state.operational_truths
        assert (result.executable, result.dispatch_block_reason) == (True, None)
        return
    assert state.operational_truths["last_critical_ece"]["ec_dsm"] == asked
    assert "soil_ec (not current)" in state.missing_signals
    assert decision["requires_human_review"] is True
    assert any(f"({asked:g} dS/m)" in x for x in decision["recommendations_ar"])
    assert (result.executable, result.dispatch_block_reason) == (False, "human_review_required")
    assert [a["requires_human_review"] for a in told] == [True]


def test_a_current_critical_salinity_is_told_once(monkeypatch):
    from core.alert_engine import evaluate_alerts

    layers = [
        _ec(1.0, name="ec_1_5", depth_from_cm=0),
        _ec(8.5, depth_from_cm=30),
        _ec(9.5, days=400, depth_from_cm=60),
    ]
    result = _run(layers, monkeypatch)
    told = [a for a in evaluate_alerts(result.canonical_state) if a["code"] == "salinity_critical"]
    assert len(told) == 1 and "requires_human_review" not in told[0]
    assert result.canonical_state.operational_truths["salinity_class"] == "critical"


def test_a_snapshot_tells_that_the_last_critical_salinity_was_added():
    from core.evidence_snapshot import recommendation_hash

    prints = {
        recommendation_hash({"operational_truths": truths})
        for truths in ({}, {"last_critical_ece": {"ec_dsm": 9.0}}, {"last_critical_ece": None})
    }
    assert len(prints) == 2
