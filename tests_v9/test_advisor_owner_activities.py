"""Trace selected laboratory readings and completed activities to their owner records."""

import json
import os
import subprocess
import sys

import pytest

from tests_v9.test_advisor_shows_measurements import (
    _OWNERS,
    ROOT,
    _at_fixture_time,
    ask,
    owner_state,
    reading,
    soil,
)
from tests_v9.test_b6m4_structured_advisory import FIELD, TENANT

pytestmark = pytest.mark.unit

SALINITY = "ما ملوحة التربة السطحية؟"
LAST = "ما آخر عملية زراعية؟"


def test_real_surface_result_survives_two_owner_utc_encodings(monkeypatch):
    _at_fixture_time(monkeypatch)
    # Use the service composers and canonical projection, not a handcrafted snapshot.
    script = _OWNERS.replace("top=30, bottom=60", "top=0, bottom=30")
    assert script != _OWNERS
    ran = subprocess.run(
        [sys.executable, "-c", script, str(ROOT), TENANT, FIELD],
        capture_output=True,
        encoding="utf-8",
        timeout=120,
        env={**os.environ, "INTERNAL_SERVICE_TOKEN": "t" * 40, "PYTHONIOENCODING": "utf-8"},
        check=False,
    )
    assert ran.returncode == 0, ran.stderr[-3000:]
    current = json.loads(ran.stdout.split("STATE", 1)[1])
    current["ai_context_pack"] = {"field_id": FIELD, "tenant_id": TENANT}
    body, audit = ask(monkeypatch, current, {"question": SALINITY})
    assert "ECe 6.4 dS/m (عمق 0–30 سم" in body["answer_ar"]
    assert "field-reading:soil" in audit.await_args.kwargs["evidence_ids"]


def _lab(value, stamp, zone):
    return {
        "value": value,
        "unit": "dS/m",
        "accepted": True,
        "confidence": 0.9,
        "source_type": "laboratory",
        "zone_id": zone,
        "observed_at": stamp,
    }


@pytest.mark.parametrize(
    "stamp,other_zone,show",
    [
        ("2026-11-02T08:00:00+00:00", False, True),
        ("2026-11-02T08:00:01Z", False, False),
        ("2026-11-02T08:00:00Z", "2026-11-01T08:00:00Z", False),
        ("2026-11-02T08:00:00Z", "2026-11-02T08:00:00Z", False),
    ],
)
def test_surface_requires_same_instant_and_no_hidden_higher_zone(
    monkeypatch, stamp, other_zone, show
):
    _at_fixture_time(monkeypatch)
    alternatives = [_lab(1.2, stamp, "east")]
    if other_zone:
        alternatives.append(_lab(6.4, other_zone, "west"))
    ec = reading(1.2, "dS/m", alternatives=alternatives)
    current = owner_state(soil=soil((0, 30, {"ec": ec})))
    body, _ = ask(monkeypatch, current, {"question": SALINITY})
    assert ("ECe 1.2" in body["answer_ar"]) is show
    if other_zone:
        assert "field-reading:soil" not in body["evidence_ids"]
        assert "منطقة أخرى" in body["answer_ar"] and "6.4" not in body["answer_ar"]


def _event(key, kind, day, **extra):
    return {
        "event_id": key,
        "event_type": "activity.recorded",
        "occurred_at": "2026-12-28T15:00:00Z",
        "payload": {
            "field_id": FIELD,
            "season_id": "season-1",
            "activity_type": kind,
            "status": "done",
            "performed_on": day,
            "note": "UNTRUSTED_ECHO",
            **extra,
        },
    }


def _irrigation():
    event = _event("i", "irrigation", "2026-12-21")
    event["event_type"] = "operation.irrigation.completed"
    return event


def _chat(monkeypatch, events, question=LAST, **options):
    _at_fixture_time(monkeypatch)
    current = owner_state()
    if "active" in options:
        current["ai_context_pack"]["active_season"] = options.pop("active")
    current["ai_context_pack"]["operations_timeline"] = {
        "available": True,
        "total": len(events),
        "events": events,
        **options,
    }
    body, audit = ask(monkeypatch, current, {"question": question})
    assert "UNTRUSTED_ECHO" not in body["answer_ar"]
    return body["answer_ar"], audit.await_args.kwargs["evidence_ids"]


@pytest.mark.parametrize(
    "kind,label", [("pruning", "تقليم"), ("weeding", "إزالة الأعشاب"), ("tillage", "حراثة")]
)
def test_done_activity_beats_later_entry_of_older_work(monkeypatch, kind, label):
    latest = _event("p", kind, "2026-12-24")
    latest["occurred_at"] = "2026-12-25T10:00:00Z"
    plan = _event("s", "scouting", None, status="planned")
    answer, ids = _chat(monkeypatch, [_irrigation(), latest, plan])
    assert label in answer and "2026-12-24" in answer and "2026-12-28" not in answer
    assert "field-reading:operations_timeline" in ids
    assert f"field-memory:{FIELD}:events:3" in ids


@pytest.mark.parametrize(
    "question",
    ["متى كانت آخر رية؟", "متى آخر مرة سقينا؟", "آخر عملية ري؟", "When did we last irrigate?"],
)
def test_last_irrigation_skips_newer_work_of_another_kind(monkeypatch, question):
    recent = _event("p", "pruning", "2026-12-24")
    answer, _ = _chat(monkeypatch, [recent, _irrigation()], question)
    assert "آخر ري" in answer and "2026-12-21" in answer and "2026-12-24" not in answer


@pytest.mark.parametrize(
    "other",
    [
        _event("p", "pruning", "2027-01-03"),
        _event("p", "pruning", None),
        _event("p", "pruning", "2026-12-21"),
        _event("p", "pruning", "2026-12-23", transition="correct"),
        _event("p", "pruning", "2026-12-23", field_id="another"),
        _event("p", "pruning", "2026-12-23", season_id="previous"),
        _event("p", "pruning", "2026-12-23", tenant_id="another"),
        _event("i", "pruning", "2026-12-23"),
    ],
)
def test_incomparable_completion_does_not_make_an_older_answer_true(monkeypatch, other):
    answer, ids = _chat(monkeypatch, [_irrigation(), other])
    assert "لم أتحقق" in answer and "2026-" not in answer
    assert "field-reading:operations_timeline" not in ids


@pytest.mark.parametrize("opts", [{"total": 2}, {"omitted_by_budget": 1}])
def test_partial_history_cannot_establish_the_latest(monkeypatch, opts):
    answer, ids = _chat(monkeypatch, [_irrigation()], **opts)
    assert "لم أتحقق" in answer and "field-reading:operations_timeline" not in ids


@pytest.mark.parametrize(
    "question",
    [
        "What was the last water temperature?",
        "When was the last water test?",
        "متى كانت آخر رية للموسم السابق؟",
        "متى آخر رية في الحقل الآخر؟",
    ],
)
def test_unrelated_water_question_does_not_get_an_irrigation_date(monkeypatch, question):
    answer, ids = _chat(monkeypatch, [_irrigation()], question)
    assert "2026-12-21" not in answer and "field-reading:operations_timeline" not in ids


def test_cap_is_ambiguous(monkeypatch):
    plans = [_event(str(i), "scouting", None, status="planned") for i in range(119)]
    answer, _ = _chat(monkeypatch, [_irrigation(), *plans])
    assert "2026-12-21" not in answer


def test_foreign_active_season(monkeypatch):
    answer, _ = _chat(monkeypatch, [_irrigation()], active={"season_id": "other"})
    assert "2026-12-21" not in answer


@pytest.mark.parametrize("kind", ["pruning", "weeding", "fertilization", "tillage", "irrigation"])
def test_corrected_activity_must_be_related_to_last_irrigation(monkeypatch, kind):
    correction = _event("p", kind, "2026-12-23", transition="correct")
    answer, _ = _chat(monkeypatch, [_irrigation(), correction], "متى آخر ري؟")
    assert ("2026-12-21" in answer) == (kind != "irrigation")


def test_surface_must_equal_the_accepted_lab_value(monkeypatch):
    _at_fixture_time(monkeypatch)
    alt = _lab(3.1, "2026-11-02T08:00:00Z", "east")
    ec = reading(1.2, "dS/m", alternatives=[alt])
    body, _ = ask(monkeypatch, owner_state(soil=soil((0, 30, {"ec": ec}))), {"question": SALINITY})
    assert "field-reading:soil" not in body["evidence_ids"]
    assert "1.2" not in body["answer_ar"] and "3.1" not in body["answer_ar"]


def test_work_saved_without_a_season_does_not_hide_the_field(monkeypatch):
    """The owner publishes ``season_id: null`` for it (``activity_event_payload``)."""
    late = _event("p", "pruning", "2026-12-24", season_id=None, field_id=None, tenant_id=None)
    for question, day in ((LAST, "2026-12-24"), ("متى آخر ري؟", "2026-12-21")):
        with monkeypatch.context() as wire:
            answer, _ = _chat(wire, [_irrigation(), late], question)
        assert day in answer


@pytest.mark.parametrize("extra", [{}, {"transition": "correct"}])
def test_older_work_of_the_last_season_does_not_hide_this_one(monkeypatch, extra):
    old = _event("o", "irrigation", "2026-03-02", season_id="previous", **extra)
    lost = _event("u", "irrigation", None, season_id="previous")
    for events in ([_irrigation(), old, lost], [lost, old, _irrigation()]):
        for question in (LAST, "متى آخر ري؟"):
            with monkeypatch.context() as wire:
                answer, _ = _chat(wire, events, question)
            assert "2026-12-21" in answer and "2026-03-02" not in answer


@pytest.mark.parametrize("days", [("2026-12-23", "2026-03-02"), ("2026-03-02", "2026-12-21")])
def test_later_work_of_another_season_stops_the_answer(monkeypatch, days):
    others = [_event(f"o{day}", "irrigation", day, season_id="previous") for day in days]
    for events in ([_irrigation(), *others], others):
        with monkeypatch.context() as wire:
            answer, ids = _chat(wire, events, "متى آخر ري؟")
        assert "2026-" not in answer and "field-reading:operations_timeline" not in ids


def test_planned_work_is_not_completed(monkeypatch):
    event = _event("pending", "pruning", "2026-12-24", status="planned")
    answer, _ = _chat(monkeypatch, [_irrigation(), event])
    assert "2026-12-21" in answer and "2026-12-24" not in answer
