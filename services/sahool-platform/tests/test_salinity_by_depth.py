"""The owner's rule for a field's soil salinity (2026-12-26): the surface answers for the surface,
a critical reading is heard from any depth, and what was not measured is said to be missing.

The stored state and field intelligence read different stores; every case here goes through both."""

import asyncio
import functools
import importlib.util
import itertools
import math
import random
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest
from core.field_intelligence_adapters import soil_signal_from_profile
from core.salinity_policy import root_zone_ece, salinity_by_depth

TODAY = datetime.now(UTC).date()
SURFACE, DEEP, UNKNOWN = (0, 30), (30, 60), (None, None)


def _r(value, depth=SURFACE, days=10, *, ece=True, accepted=True, zone=None):
    return {
        "value": value,
        "ece": ece,
        "accepted": accepted,
        "sampled_on": None if days is None else TODAY - timedelta(days=days),
        "depth_from_cm": depth[0],
        "depth_to_cm": depth[1],
        "zone_id": zone,
    }


@functools.lru_cache
def _soil_service(name):
    path = Path(__file__).resolve().parents[2] / "soil-service" / f"{name}.py"
    spec = importlib.util.spec_from_file_location(f"salinity_soil_{name}", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _stored(readings):
    """The stored state's evidence, from the rows its query returns (accepted ones only)."""
    from api.lab_store import ece_evidence_from_candidates

    rows = [
        {
            "sampled_on": r["sampled_on"],
            "sampled_on_source": "sampled_on",
            "result": {"ec_dsm": r["value"]},
            "evidence_ref": f"soil_lab_results:r{i}",
            "method_code": "saturated_paste" if r["ece"] else "soil_water_1_5",
            "legacy_status": None,
            "age_days": 0.0,
            "depth_from_cm": r["depth_from_cm"],
            "depth_to_cm": r["depth_to_cm"],
            "zone_id": r["zone_id"],
            "sample_id": f"s{i}",
        }
        for i, r in enumerate(readings)
        if r["accepted"]
    ]
    return ece_evidence_from_candidates(sorted(rows, key=lambda x: x["sampled_on"], reverse=True))


def _profile(readings):
    """soil-service's own profile of the same readings, as it is sent to the platform."""
    stored = []
    for i, r in enumerate(readings):
        # Typed and published today: the day of the sample is in its provenance.
        stored.append(
            {
                "observation_id": f"o{i}",
                "property": "ec" if r["ece"] else "ec_1_5",
                "value_json": r["value"],
                "unit": "dS/m",
                "depth_from_cm": r["depth_from_cm"],
                "depth_to_cm": r["depth_to_cm"],
                "observed_at": datetime.now(UTC) - timedelta(minutes=1),
                "received_at": datetime.now(UTC),
                "source_type": "laboratory",
                "source_id": f"s{i}",
                "quality_status": "accepted" if r["accepted"] else "uncalibrated",
                "confidence": 0.98 if r["accepted"] else 0.55,
                "provenance": {
                    "sampled_on": r["sampled_on"].isoformat(),
                    "sampling_origin": {"zone_id": r["zone_id"]},
                },
            }
        )
    snapshot = _soil_service("profile_composer").compose_snapshot(
        tenant_id="00000000-0000-0000-0000-000000000001", field_id="f1", observations=stored
    )
    return snapshot.model_dump(mode="json")


def _state_of(readings, monkeypatch):
    """``soil_lab`` of the stored field state, and its alerts."""
    from api import field_state_projection as projection
    from core.salinity_policy import ece_label

    found = _stored(readings)
    fresh = {
        "soil_ec": found["ece"]["value"] if found["ece"] else None,
        "soil_ec_critical": ece_label(found["critical_ece"]),
    }
    state = {"execution_mode": "auto", "validity": "valid", "confidence": 0.9}
    projection._escalate_critical_ece_not_in_class(state, fresh)
    ec = fresh["soil_ec"]
    truths = {} if ec is None else {"salinity_class": "critical" if ec >= 8 else "low"}
    if truths.get("salinity_class") == "critical":
        state["execution_mode"] = "human_review"
    state["agronomic"] = {"operational_truths": truths}
    state["soil_lab"] = {
        "surface_status": found["surface_status"],
        "critical_ece": projection._critical_ece_not_in_class(fresh),
        "ece_layers": [ece_label(r) for r in found["layers"]],
    }
    alerts = {a["alert_type"]: a for a in projection._derive_alerts_from_state(state)}
    return truths.get("salinity_class"), state, alerts


def _intelligence_of(readings):
    from core.alert_engine import evaluate_alerts
    from core.field_intelligence_adapters import soil_signal_from_profile
    from core.field_intelligence_coordinator import FieldRequest, run_field_intelligence

    usable = [r for r in readings if r["depth_from_cm"] is not None]
    if not usable:
        return None, None, {}
    result = run_field_intelligence(
        FieldRequest(field_id="f1", lat=15.0, lon=44.0, crop="wheat", tenant_id="t1"),
        soil_fn=lambda _: soil_signal_from_profile(_profile(usable)),
        sensing_fn=lambda _: {"ndvi": 0.7, "field_coverage": 1.0},
    )
    alerts = {a["code"]: a for a in evaluate_alerts(result.canonical_state)}
    return result.canonical_state.operational_truths.get("salinity_class"), result, alerts


# ── the owner's table ────────────────────────────────────────────────────────────────────

TABLE = [
    # readings, surface class, critical ECe the class does not show, evidence asked for
    ([_r(12), _r(1, DEEP)], "critical", None, None),
    ([_r(1), _r(12, DEEP)], "low", (12, True), None),
    ([_r(12), _r(12, DEEP)], "critical", None, None),
    ([_r(1), _r(1, DEEP)], "low", None, None),
    ([_r(1, DEEP)], None, None, "missing"),
    ([_r(12, DEEP)], None, (12, True), "missing"),
    ([_r(1, days=400), _r(1, DEEP)], None, None, "old"),
    ([_r(1, UNKNOWN), _r(1, DEEP)], None, None, "unknown_depth"),
    # and what an old or an unplaced critical reading says
    ([_r(12, days=400), _r(1, DEEP)], None, (12, False), "old"),
    ([_r(12, UNKNOWN), _r(1, DEEP)], None, (12, True), "unknown_depth"),
    ([_r(1), _r(12, DEEP, days=400)], "low", (12, False), None),
]


@pytest.mark.parametrize("readings, surface, critical, asked", TABLE)
def test_the_owners_table_in_both_readers(readings, surface, critical, asked, monkeypatch):
    from core.salinity_policy import SURFACE_EVIDENCE_AR

    found = salinity_by_depth(readings, TODAY)
    assert found["status"] == (asked or "complete")
    kind, state, alerts = _state_of(readings, monkeypatch)
    assert kind == surface
    shown = state["soil_lab"]["critical_ece"]
    assert (shown and (shown["value_dsm"], shown["current"])) == critical
    review = surface == "critical" or critical is not None
    assert (state["execution_mode"] == "human_review") is review
    assert ("salinity_critical" in alerts) is review
    if critical:
        assert ("حدّ العمر" in alerts["salinity_critical"]["message_ar"]) is not critical[1]
    told = alerts.get("salinity_evidence_incomplete")
    assert (told and told["message_ar"]) == (SURFACE_EVIDENCE_AR[asked] if asked else None)

    if any(r["depth_from_cm"] is None for r in readings):
        return  # soil-service stores no laboratory sample without its depth (v156)
    kind, result, alerts = _intelligence_of(readings)
    assert kind == surface
    truth = result.canonical_state.operational_truths.get("critical_ece")
    assert (truth and (truth["value_dsm"], truth["current"])) == critical
    assert ("salinity_critical" in alerts) is review
    told = alerts.get("salinity_evidence_incomplete")
    assert (told and told["message_ar"]) == (SURFACE_EVIDENCE_AR[asked] if asked else None)
    if critical:
        assert result.policy_decision["requires_human_review"] is True


def test_nothing_measured_says_nothing_and_a_pending_reading_is_told():
    assert salinity_by_depth([], TODAY)["status"] == "missing"
    from core.salinity_policy import surface_evidence_ar

    assert surface_evidence_ar("missing", []) is None
    found = salinity_by_depth([_r(12, accepted=False)], TODAY)
    assert (found["surface"], found["critical"], found["status"]) == (None, None, "unverified")
    undated = salinity_by_depth([_r(12, days=None)], TODAY)
    assert (undated["surface"], undated["critical"], undated["status"]) == (
        None,
        None,
        "unverified",
    )


# ── age, extract, place ──────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("days, current", [(0, True), (364, True), (365, False), (366, False)])
@pytest.mark.parametrize("depth", [SURFACE, DEEP, UNKNOWN])
def test_each_reading_has_its_own_age(days, current, depth):
    found = salinity_by_depth([_r(12, depth, days), _r(12, (60, 90), 5)], TODAY)
    (own,) = [r for r in found["layers"] if r["depth_from_cm"] == depth[0]]
    assert own["current"] is current
    assert (found["surface"] is not None) is (depth == SURFACE and current)
    assert found["critical"]["current"] is True, "the one that counts today speaks first"
    alone = salinity_by_depth([_r(12, depth, days)], TODAY)["critical"]
    assert alone["current"] is current


def test_a_day_ahead_is_no_reading():
    found = salinity_by_depth([_r(12, days=-1), _r(1, days=20)], TODAY)
    assert (found["surface"]["value"], found["critical"]) == (1, None)


@pytest.mark.parametrize("bad", [None, True, "12", -1, float("nan"), float("inf"), 10**400])
def test_a_value_that_is_no_measurement_is_left_out(bad):
    assert salinity_by_depth([_r(bad)], TODAY)["status"] == "missing"


@pytest.mark.parametrize(
    "later, stands",
    [
        ([_r(1, DEEP, 5)], False),  # its own depth, measured again
        ([_r(1, (0, 30), 5)], True),  # another depth is not an answer
        ([_r(1, (30, 45), 5)], True),  # a part of it is not either
        ([_r(1, (30, 45), 5), _r(1, (45, 60), 4)], False),  # its parts together are
        ([_r(1, (30, 45), 5), _r(1, (46, 60), 4)], True),  # with a gap they are not
        ([_r(1, (0, 90), 5)], False),  # 1 over 90 cm cannot hide 8 in a third of it
        ([_r(3, (0, 90), 5)], True),  # 3 over 90 cm can
        ([_r(1, DEEP, 10)], True),  # the same day answers for nothing
        ([_r(1, DEEP, 5, accepted=False)], True),
        ([_r(1, DEEP, 5, ece=False)], True),
        ([_r(1, DEEP, 5, zone="b")], True),  # another place of the field
        ([_r(9, DEEP, 5)], True),  # still critical, by its own newer value
    ],
)
def test_a_critical_reading_stands_until_its_own_depth_and_place_answer(later, stands):
    found = salinity_by_depth([_r(12, DEEP, 10), *later], TODAY)
    assert (found["critical"] is not None) is stands


@pytest.mark.parametrize("blank", ["", "  ", None])
def test_a_blank_place_is_the_whole_field(blank):
    """Kept as a place of its own it would be answered by nothing the field measures later."""
    found = _stored([_r(12, days=20, zone=blank), _r(1, days=5)])
    assert (found["ece"]["value"], found["critical_ece"], len(found["layers"])) == (1, None, 1)


def test_one_places_low_salinity_does_not_clear_anothers():
    found = salinity_by_depth([_r(14, days=30, zone="a"), _r(2, days=5, zone="b")], TODAY)
    assert (found["surface"]["value"], found["status"]) == (2, "complete")
    assert (found["critical"]["value"], found["critical"]["zone_id"]) == (14, "a")
    answered = salinity_by_depth(
        [_r(14, days=30, zone="a"), _r(2, days=5, zone="b"), _r(3, days=4, zone="a")], TODAY
    )
    assert answered["critical"] is None


def test_two_samples_of_one_place_and_day_that_disagree_take_the_higher():
    found = salinity_by_depth([_r(2), _r(11)], TODAY)
    assert (found["surface"]["value"], found["status"]) == (11, "conflicting")
    assert salinity_by_depth([_r(2), _r(3)], TODAY)["status"] == "complete"


@pytest.mark.parametrize("age", [20, 364, 365, 500])
def test_the_critical_of_unknown_depth_is_closed_by_a_measured_profile_alone(age):
    critical = _r(12, UNKNOWN, age)
    assert salinity_by_depth([critical, _r(1, days=5)], TODAY)["critical"]["value"] == 12
    whole = [critical, _r(1, days=5), _r(1, DEEP, 5)]
    assert salinity_by_depth(whole, TODAY)["critical"] is None
    # What lies right under the surface is not measured by a deeper sample, nor by a skin of it.
    for missed in ((60, 90), (0, 31), (30, 45)):
        found = salinity_by_depth([critical, _r(1, days=5), _r(1, missed, 5)], TODAY)
        assert found["critical"]["value"] == 12, missed
    # A thick sample's mean may hide a critical layer as thick as the surface's.
    for value, thick, stands in ((7.9, (0, 90), True), (2.6, (0, 90), False), (7.9, DEEP, False)):
        found = salinity_by_depth([critical, _r(1, days=5), _r(value, thick, 5)], TODAY)["critical"]
        assert (found is not None) is stands, (value, thick)
    alone = salinity_by_depth([critical, _r(1, DEEP, 5)], TODAY)["critical"]
    assert alone["current"] is (age < 365)


# ── against an independent reference ─────────────────────────────────────────────────────


def _reference(readings):
    """The same rule worked out another way: centimetre by centimetre, reading by reading."""
    good = [r for r in readings if r["accepted"] and r["sampled_on"] <= TODAY]
    ece = [r for r in good if r["ece"]]

    def young(r):
        return r["sampled_on"] > TODAY - timedelta(days=365)

    def top_layer(r):
        return r["depth_from_cm"] == 0 and r["depth_to_cm"] in range(1, 31)

    surface = None
    tops = sorted((r for r in good if top_layer(r)), key=lambda r: r["sampled_on"])
    if tops:
        last_day = [r for r in tops if r["sampled_on"] == tops[-1]["sampled_on"] and r["ece"]]
        if last_day and young(last_day[0]):
            surface = max(r["value"] for r in last_day)

    def answered(mine, after):
        covered = set()
        for x in after:
            if x["depth_from_cm"] is None:
                continue
            its = set(range(x["depth_from_cm"], x["depth_to_cm"]))
            both = mine & its
            # The most a part of a mixed sample can hold is the whole of its salt.
            if both and (its <= mine or x["value"] * len(its) < 8 * len(both)):
                covered |= both
        return covered >= mine

    standing = []
    for r in [*ece, *(r for r in readings if r.get("doubted") and r["ece"])]:
        if r["value"] < 8 or r["sampled_on"] > TODAY:
            continue
        after = [
            x for x in ece if x["sampled_on"] > r["sampled_on"] and x["zone_id"] == r["zone_id"]
        ]
        if r["depth_from_cm"] is None:
            closed = answered(set(range(30)), after) and answered(set(range(30, 60)), after)
        else:
            closed = answered(set(range(r["depth_from_cm"], r["depth_to_cm"])), after)
        if not closed:
            standing.append((young(r), not r.get("doubted"), r["value"]))
    return surface, max(standing, default=None)


def _summary(readings):
    found = salinity_by_depth(readings, TODAY)
    critical = found["critical"]
    return (
        found["surface"] and found["surface"]["value"],
        critical and (critical["current"], not critical.get("doubted"), critical["value"]),
    )


_DEPTHS = [(0, 15), (0, 20), (0, 30), (0, 60), (15, 30), (30, 60), (30, 45), (45, 60), (60, 90)]


def _random_field(rng):
    return [
        _r(
            rng.choice([1, 2, 3, 4, 7.9, 8, 9, 12, 20]),
            rng.choice([*_DEPTHS, UNKNOWN]),
            rng.choice([-3, 1, 1, 30, 200, 364, 365, 366, 500, 900]),
            ece=rng.random() > 0.15,
            accepted=rng.random() > 0.15,
            zone=rng.choice([None, None, "a", "b"]),
        )
        | ({"accepted": False, "doubted": True} if rng.random() < 0.15 else {})
        for _ in range(rng.randint(1, 7))
    ]


def test_twenty_thousand_fields_of_many_depths_agree_with_the_reference():
    rng = random.Random(20261226)
    seen = {"surface": 0, "critical": 0, "old": 0}
    for _ in range(20_000):
        readings = _random_field(rng)
        got, expected = _summary(readings), _reference(readings)
        assert got == expected, readings
        seen["surface"] += got[0] is not None
        seen["critical"] += got[1] is not None
        seen["old"] += got[1] is not None and not got[1][0]
    assert min(seen.values()) > 1000, seen


def test_the_order_of_arrival_changes_nothing():
    rng = random.Random(7)
    for _ in range(60):
        readings = _random_field(rng)[:5]
        results = {repr(_summary(list(p))) for p in itertools.permutations(readings)}
        assert len(results) == 1, readings


def test_six_thousand_ages_read_the_same_in_both_stores():
    """The stored rows and soil-service's own profile of the same samples give one answer."""
    from core.field_intelligence_adapters import soil_signal_from_profile

    rng = random.Random(365)
    for _ in range(6_000):
        readings = [
            _r(
                rng.choice([1, 5, 8, 12]),
                rng.choice([SURFACE, SURFACE, DEEP, (0, 60)]),
                rng.randint(0, 800),
                ece=rng.random() > 0.2,
                zone=rng.choice([None, "a"]),
            )
            for _ in range(rng.randint(1, 4))
        ]
        stored, heard = _stored(readings), soil_signal_from_profile(_profile(readings))
        assert heard["current"] is (stored["ece"] is not None), readings
        if heard["current"]:
            assert heard["ec_dsm"] == stored["ece"]["value"], readings
        assert heard["evidence_status"] == stored["surface_status"], readings
        shown = stored["critical_ece"]
        if stored["ece"] and stored["ece"]["value"] >= 8:
            shown = None  # the class says it
        both = [
            x and (x["value_dsm"] if "value_dsm" in x else x["value"], x["current"])
            for x in (shown, heard["critical_ece"])
        ]
        assert both[0] == both[1], readings


@pytest.mark.parametrize(("age", "current"), [(364, True), (365, False)])
def test_surface_age_uses_the_utc_day_in_both_stores(monkeypatch, age, current):
    from api import lab_store
    from core import field_intelligence_adapters

    instant = datetime(2026, 12, 29, 22, 30, tzinfo=UTC)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return instant.astimezone(tz)

    class LocalDate(date):
        @classmethod
        def today(cls):
            return instant.date() + timedelta(days=1)

    monkeypatch.setattr(lab_store, "datetime", Clock)
    monkeypatch.setattr(lab_store, "date", LocalDate)
    monkeypatch.setattr(field_intelligence_adapters, "datetime", Clock)

    readings = [_r(2) | {"sampled_on": instant.date() - timedelta(days=age)}]
    stored = _stored(readings)
    profile = soil_signal_from_profile(_profile(readings))
    assert profile["current"] is current
    assert (stored["ece"] is not None) is current
    assert stored["surface_status"] == profile["evidence_status"]


# ── what reads it ────────────────────────────────────────────────────────────────────────


def test_the_root_zone_is_its_measured_depths_weighted_or_unknown():
    layers = salinity_by_depth([_r(2), _r(8, DEEP)], TODAY)["layers"]
    assert root_zone_ece(layers, 60)["ece"] == 5
    assert root_zone_ece(layers, 45)["ece"] == 4
    assert root_zone_ece(layers, 30)["ece"] == 2
    part = root_zone_ece(layers, 90)
    assert (part["ece"], part["covered_share"]) == (None, 0.6667)
    places = salinity_by_depth([_r(2.5, zone="a"), _r(5, zone="b")], TODAY)["layers"]
    assert root_zone_ece(places, 30)["ece"] == root_zone_ece(places[::-1], 30)["ece"] == 5
    old = salinity_by_depth([_r(2), _r(8, DEEP, 400)], TODAY)["layers"]
    assert root_zone_ece(old, 60)["ece"] is None
    assert root_zone_ece(salinity_by_depth([_r(2, UNKNOWN)], TODAY)["layers"], 30)["ece"] is None


def test_irrigation_advice_says_the_salinity_it_does_not_count():
    from api.irrigation_recommendation_policy import (
        LIMIT_CRITICAL_SOIL_SALINITY,
        recommend_irrigation,
        state_soil_salinity,
    )

    def advice(readings, *, by_a_person=False):
        rec = recommend_irrigation(
            et0_mm=6.0, crop="wheat", stage="mid", rain_recent_mm=0.0, forecast_rain_mm=0.0
        )
        before = {k: rec[k] for k in ("net_irrigation_mm", "gross_irrigation_mm")}
        state_soil_salinity(rec, _stored(readings), by_a_person=by_a_person)
        assert {k: rec[k] for k in before} == before, "no amount is changed, no leaching added"
        assert rec["salinity_leaching_mm"] == 0
        return rec

    none = advice([])
    assert "لا فحص EC مخبريّ" in none["rationale_ar"] and not none["requires_expert_review"]
    low = advice([_r(1)])
    assert "لا فحص EC مخبريّ" not in low["rationale_ar"] and "1 dS/m" in low["rationale_ar"]
    assert LIMIT_CRITICAL_SOIL_SALINITY not in low["limitations"]
    assert low["requires_expert_review"] is False
    for readings in ([_r(12)], [_r(1), _r(12, DEEP)], [_r(12, days=500)]):
        held = advice(readings)
        assert held["requires_expert_review"] is True
        assert LIMIT_CRITICAL_SOIL_SALINITY in held["limitations"]
        assert "مراجعةٌ بشريّة" in held["rationale_ar"]
        asked = advice(readings, by_a_person=True)
        assert asked["requires_expert_review"] is False, "a person asks; the approval decides"
        assert "مراجعةٌ بشريّة" in asked["rationale_ar"]
    assert "لا قياسَ لملوحة سطح" in advice([_r(1, DEEP)])["rationale_ar"]


def test_a_sample_whose_depth_is_not_recorded_is_not_published_as_the_surface(monkeypatch):
    from api import soil_evidence_bridge as bridge

    monkeypatch.setenv("SAHOOL_AGENT_TOKEN", "test-only")
    for depth in ({}, {"depth_cm_from": 0}, {"depth_cm_from": None, "depth_cm_to": 30}):
        with pytest.raises(RuntimeError, match="depth is not recorded"):
            asyncio.run(
                bridge.publish_soil_lab_evidence(
                    tenant_id="t",
                    field_id="f",
                    sample={"sample_id": "s", "sampled_on": date(2026, 1, 1), **depth},
                    results={"ec_dsm": 1.0},
                )
            )


def test_the_newest_analysis_of_a_sample_is_its_value_in_both_stores():
    from api.lab_store import ece_evidence_from_candidates
    from core.field_intelligence_adapters import soil_signal_from_profile

    day = TODAY - timedelta(days=9)
    row = {
        "sampled_on": day,
        "sampled_on_source": "sampled_on",
        "method_code": "saturated_paste",
        "age_days": 9.0,
        "depth_from_cm": 0,
        "depth_to_cm": 30,
        "zone_id": None,
        "sample_id": "s1",
    }
    rows = [  # the query gives the newest analysis first
        {**row, "result": {"ec_dsm": 2.0}, "evidence_ref": "soil_lab_results:new"},
        {**row, "result": {"ec_dsm": 12.0}, "evidence_ref": "soil_lab_results:first"},
    ]
    found = ece_evidence_from_candidates(rows)
    assert (found["ece"]["value"], found["critical_ece"]) == (2.0, None)
    # Another extract of the same sample is another measurement: it does not replace its ECe.
    rows = [
        {**rows[0], "method_code": "soil_water_1_5", "evidence_ref": "soil_lab_results:1-5"},
        rows[1],
    ]
    found = ece_evidence_from_candidates(rows)
    assert (found["ece"]["value"], found["critical_ece"]["value"]) == (12.0, 12.0)

    def said(value, hour):
        at = f"{day.isoformat()}T0{hour}:00:00+00:00"
        return {
            "value": value,
            "unit": "dS/m",
            "source_type": "laboratory",
            "accepted": True,
            "confidence": 0.98,
            "observed_at": day.isoformat(),
            "analysed_at": at,
            "source_id": "s1",
        }

    ec = {
        "value": 12.0,
        "unit": "dS/m",
        "selected_source": "laboratory",
        "verification_required": False,
        "confidence": 0.98,
        "observed_at": day.isoformat(),
        "alternatives": [said(12.0, 1), said(2.0, 5)],
    }
    layer = {"depth_from_cm": 0, "depth_to_cm": 30, "properties": {"ec": ec}}
    soil = soil_signal_from_profile({"quality_gate": {"passed": True}, "layers": [layer]})
    assert (soil["ec_dsm"], soil["critical_ece"]) == (2.0, None)
    # A profile composed before each reading told its day has the selected value alone.
    ec["alternatives"] = [{"observation_id": "x", "value": 2.0, "source_type": "laboratory"}]
    soil = soil_signal_from_profile({"quality_gate": {"passed": True}, "layers": [layer]})
    assert soil["ec_dsm"] == 12.0


@pytest.mark.parametrize(
    ("confidence", "trusted"),
    [(0.8, True), (1.0, True), (1, True)]
    + [(x, False) for x in (0.7999, 0.2, 0, 1.01, -0.1, None, True, "0.9", math.nan, 10**400)],
)
@pytest.mark.parametrize("told", [True, False])
def test_a_reading_its_laboratory_is_unsure_of_is_told_and_not_used(confidence, trusted, told):
    """The owner's patch of 2026-12-26 for #2139: a passed profile vouches for no single value."""
    profile = _profile([_r(9.0), _r(1.0, DEEP)])
    top = profile["layers"][0]["properties"]["ec"]
    top["confidence"] = confidence
    for x in top["alternatives"]:
        x["confidence"] = confidence
    if not told:  # composed before the profile named each reading
        top["alternatives"] = []
    signal = soil_signal_from_profile(profile)
    assert signal["current"] is trusted
    assert signal["ec_dsm"] == (9.0 if trusted else None)
    assert signal["evidence_status"] == ("complete" if trusted else "unverified")
    critical = signal["critical_ece"]  # said by the surface's class, or asks for a person
    assert (critical and (critical["value_dsm"], critical["doubted"])) == (
        None if trusted else (9.0, True)
    )


@pytest.mark.parametrize(
    ("readings", "surface", "critical"),
    [
        # value, depth, days, sure; what the class says; the critical that asks for a person
        ([(12, DEEP, 10, False)], None, (12, True, True)),
        ([(1, SURFACE, 10, True), (12, DEEP, 10, False)], "low", (12, True, True)),
        ([(12, SURFACE, 10, False)], None, (12, True, True)),
        ([(12, SURFACE, 400, False)], None, (12, False, True)),
        ([(1, SURFACE, 10, True), (12, SURFACE, 10, False)], "low", (12, True, True)),
        # a sure one speaks first, and only a sure one answers
        ([(12, DEEP, 10, False), (9, DEEP, 10, True)], None, (9, True, None)),
        ([(12, DEEP, 10, False), (1, DEEP, 5, True)], None, None),
        ([(12, DEEP, 10, False), (1, DEEP, 5, False)], None, (12, True, True)),
        ([(12, DEEP, 10, True), (1, DEEP, 5, False)], None, (12, True, None)),
        ([(7.9, DEEP, 10, False)], None, None),
    ],
)
def test_a_critical_reading_its_laboratory_is_unsure_of_asks_for_a_person(
    readings, surface, critical, monkeypatch
):
    unsure = {f"s{i}" for i, r in enumerate(readings) if not r[3]}
    told = _profile

    def doubted(rows):
        profile = told(rows)
        for layer in profile["layers"]:
            ec = layer["properties"]["ec"]
            for x in [ec, *ec["alternatives"]]:
                if x["source_id"] in unsure:
                    x["confidence"] = 0.79
        return profile

    monkeypatch.setitem(globals(), "_profile", doubted)
    kind, result, alerts = _intelligence_of([_r(v, depth, days) for v, depth, days, _ in readings])
    assert kind == surface
    truth = result.canonical_state.operational_truths.get("critical_ece")
    got = truth and (truth["value_dsm"], truth["current"], truth.get("doubted"))
    assert got == critical
    alert = alerts.get("salinity_critical")
    assert (alert is not None) is (critical is not None)
    if critical:
        assert result.policy_decision["requires_human_review"] is True
        assert ("ثقةُ المختبر" in alert["message_ar"]) is (critical[2] is True)
        # What is missing of the surface is asked for beside it, whoever measured the subsoil.
        evidence = result.canonical_state.operational_truths.get("salinity_evidence")
        assert surface or evidence, evidence


def test_a_pending_analysis_does_not_hide_the_doubted_one_of_its_sample():
    profile = _profile([_r(12, DEEP), _r(2, DEEP, accepted=False)])
    ec = profile["layers"][0]["properties"]["ec"]
    for x in ec["alternatives"]:
        x["source_id"] = "one"
        x["confidence"] = 0.5
        x["analysed_at"] = "2026-12-02" if x["accepted"] is not True else "2026-12-01"
    assert soil_signal_from_profile(profile)["critical_ece"]["value_dsm"] == 12


@pytest.mark.parametrize(
    ("readings", "critical"),
    [
        ([_r(12), _r(1, DEEP)], None),  # said by the surface's own class
        ([_r(12), _r(1, DEEP, 9)], None),
        ([_r(12, days=400), _r(1, DEEP, 9)], (12, False)),
        ([_r(1, days=400), _r(12, DEEP, 400)], (12, False)),
        ([_r(1), _r(12, DEEP)], (12, True)),
        (
            [_r(1, days=30, zone="b"), _r(12, days=30, zone="a"), _r(2, days=5, zone="b")],
            (12, True),
        ),
        ([_r(12, days=30, zone="a"), _r(1, days=5, zone="a")], None),
        ([_r(12, days=5, zone="a"), _r(1, days=30, zone="a")], None),
    ],
)
def test_one_report_of_several_samples_loses_none(readings, critical):
    """A direct push names one report for all its depths, places and days: whatever order it was
    stored in, the signal is the one the same samples give under a report each."""

    def said(profile):
        signal = soil_signal_from_profile(profile)
        layers = [{k: v for k, v in x.items() if k != "evidence_ref"} for x in signal["ece_layers"]]
        told = signal["critical_ece"]
        return signal | {
            "ece_layers": layers,
            "critical_ece": told and (told["value_dsm"], told["current"]),
        }

    for stored in itertools.permutations(readings):
        profile = _profile(stored)
        apart = said(profile)
        for layer in profile["layers"]:
            for reading in layer["properties"]["ec"]["alternatives"]:
                reading["source_id"] = "report-1"
        assert said(profile) == apart
        assert apart["critical_ece"] == critical


def test_a_zone_named_only_in_the_rows_own_column_is_a_place():
    composer = _soil_service("profile_composer")
    row = {"observation_id": "o", "value_json": 9, "zone_id": "a", "provenance": {}}
    assert composer._lab_ec_reading(row)["zone_id"] == "a"
    row["provenance"] = {"sampling_origin": {"zone_id": "b"}}
    assert composer._lab_ec_reading(row)["zone_id"] == "b"


def test_a_profile_tells_every_laboratory_reading_not_the_first_few():
    many = [_r(1, days=i, zone="b") for i in range(1, 30)]
    soil = soil_signal_from_profile(_profile([_r(12, days=300, zone="a"), *many]))
    assert soil["critical_ece"]["value_dsm"] == 12


def test_the_stored_evidence_reads_every_reading_of_the_field(monkeypatch):
    from api import lab_store

    async def candidates(_conn, *, limit, **_):
        assert limit >= 1000, "a critical reading older than the newest few is still heard"
        return []

    monkeypatch.setattr(lab_store, "soil_analyte_candidates", candidates)
    asyncio.run(lab_store.soil_ece_evidence(None, field_id="f1"))


@pytest.mark.parametrize(("days", "shown"), [(20, None), (3, 4)])
def test_an_unplaced_reading_does_not_speak_over_a_newer_extract(days, shown):
    found = _stored([_r(4, UNKNOWN, days), _r(1, days=10, ece=False)])
    assert (found["unplaced_ece"] and found["unplaced_ece"]["value"]) == shown


def test_what_the_class_does_not_show_reaches_the_card_the_guard_and_the_soil_agent(monkeypatch):
    from core import field_intelligence_adapters as adapters
    from core.field_intelligence_card import _field_condition

    from shared.federated_agents_phase11 import run_specialist_agents

    _, result, _ = _intelligence_of([_r(12, DEEP)])
    truths = result.canonical_state.operational_truths
    assert "salinity_class" not in truths and truths["critical_ece"]["value_dsm"] == 12
    condition = _field_condition(truths)
    assert condition["critical_ece"] == truths["critical_ece"]
    alone = _field_condition({"critical_ece": truths["critical_ece"]})
    assert alone["primary_driver"] == "salinity_limited"
    agents = run_specialist_agents({"truths": truths | {"vigor": 0.2}})
    (soil,) = [p for p in agents if p["agent_role"] == "soil"]
    assert soil["action"] == "block" and soil["evidence"]["critical_ece"] == truths["critical_ece"]
    assert "fertilize" not in {p["action"] for p in agents}
    # and the guard that judges the decision is told of it
    sent = []
    monkeypatch.setattr(adapters, "AGENT_TOKEN", "token")
    monkeypatch.setattr(adapters, "_map_decision_to_guardrails_action", lambda _d: "irrigation")
    monkeypatch.setattr(
        adapters, "_post_json", lambda _u, payload, **_k: sent.append(payload) or {"approved": True}
    )
    adapters.guardrails_adapter({"structured": {}}, result.canonical_state)
    assert sent[0]["farm_context"]["critical_ece"] == truths["critical_ece"]


@pytest.mark.parametrize("old_confidence", [1.0, 0.98])
def test_an_old_reading_does_not_hide_the_newer_one_of_its_depth(old_confidence):
    """The profile selects by confidence first; the salinity is judged from every reading."""
    from core.field_intelligence_adapters import soil_signal_from_profile

    def row(name, value, days, confidence):
        return {
            "observation_id": name,
            "property": "ec",
            "value_json": value,
            "unit": "dS/m",
            "depth_from_cm": 0,
            "depth_to_cm": 30,
            "observed_at": datetime.now(UTC) - timedelta(days=days),
            "received_at": datetime.now(UTC),
            "source_type": "laboratory",
            "source_id": name,
            "quality_status": "accepted",
            "confidence": confidence,
            "provenance": {},
        }

    snapshot = _soil_service("profile_composer").compose_snapshot(
        tenant_id="00000000-0000-0000-0000-000000000001",
        field_id="f1",
        observations=[row("old", 1.0, 400, old_confidence), row("new", 5.0, 10, 0.98)],
    )
    told = soil_signal_from_profile(snapshot.model_dump(mode="json"))
    assert (told["ec_dsm"], told["current"], told["evidence_status"]) == (5.0, True, "complete")
