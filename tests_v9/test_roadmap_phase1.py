"""Phase-one pure-logic contracts: timeline, pins, manual application and trials.

Pytest tests assert every property and return None. The legacy CLI entry points
still return (passed, failed), counting test cases, including unavailable cases
as failures so a missing dependency cannot silently certify the domain suite.
"""

import os
import sys

import pytest

pytestmark = [
    pytest.mark.unit,
    pytest.mark.filterwarnings("error::pytest.PytestReturnNotNoneWarning"),
]

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "../services/sahool-platform"))


def test_timeline_assembly():
    from api.field_timeline import assemble_timeline

    events = [
        {
            "event_type": "field.created",
            "occurred_at": "2026-01-01T08:00:00+00:00",
            "payload": {"area_ha": 4.0},
        },
        {
            "event_type": "lifecycle.transitioned",
            "occurred_at": "2026-02-01T06:00:00+00:00",
            "payload": {"to_stage": "PLANTED"},
        },
        {
            "event_type": "operation.irrigation.completed",
            "occurred_at": "2026-02-05T18:00:00+00:00",
            "payload": {"water_m3": 320},
        },
        {
            "event_type": "scouting.pin.created",
            "occurred_at": "2026-03-10T10:00:00+00:00",
            "payload": {"issue": "tuta"},
        },
        {
            "event_type": "trueup.apply",
            "occurred_at": "2026-06-01T12:00:00+00:00",
            "payload": {"k_new": 1.05},
        },
    ]
    timeline = assemble_timeline("fld-1", events)
    assert timeline.total_events == len(timeline.events) == 5
    assert [event.event_type for event in timeline.events] == [
        "trueup.apply",
        "scouting.pin.created",
        "operation.irrigation.completed",
        "lifecycle.transitioned",
        "field.created",
    ]
    assert timeline.category_counts == {
        "system": 1,
        "lifecycle": 1,
        "operation": 1,
        "observation": 1,
        "calibration": 1,
    }
    irrigation = next(
        event for event in timeline.events if event.event_type == "operation.irrigation.completed"
    )
    assert "320" in irrigation.summary_ar and "م³" in irrigation.summary_ar


def test_timeline_filter():
    from api.field_timeline import assemble_timeline

    events = [
        {"event_type": "field.created", "occurred_at": "2026-01-01T08:00:00+00:00", "payload": {}},
        {
            "event_type": "operation.harvest.completed",
            "occurred_at": "2026-06-01T08:00:00+00:00",
            "payload": {},
        },
        {
            "event_type": "scouting.pin.created",
            "occurred_at": "2026-03-01T08:00:00+00:00",
            "payload": {},
        },
    ]
    timeline = assemble_timeline("fld-1", events, category_filter=["observation"])
    assert timeline.total_events == len(timeline.events) == 1
    assert timeline.events[0].event_type == "scouting.pin.created"


def test_timeline_empty():
    from api.field_timeline import assemble_timeline

    timeline = assemble_timeline("fld-1", [])
    assert timeline.total_events == 0
    assert timeline.events == []
    assert timeline.earliest_at is None and timeline.latest_at is None


def test_pin_creation_valid():
    from api.scouting_pins import make_pin

    pin = make_pin(
        "pin-1",
        "fld-1",
        16.0,
        45.0,
        "pest",
        "high",
        "new",
        "seasonal",
        crop="tomato",
        issue_code="tomato.tuta",
        note_ar="إصابة",
    ).to_dict()
    assert pin["issue_code"] == "tomato.tuta"
    assert pin["severity"] == "high"
    assert pin["persistence"] == "seasonal"


def test_pin_rejects_outside_yemen():
    from api.scouting_pins import make_pin

    with pytest.raises(ValueError):
        make_pin("pin-2", "fld-1", 50.0, 10.0, "pest")


def test_pin_rejects_bad_issue_code():
    from api.scouting_pins import validate_pin

    result = validate_pin(
        16.0, 45.0, "pest", "high", "new", "seasonal", crop="tomato", issue_code="wheat.rust"
    )
    assert not result.valid


def test_pin_taxonomy():
    from api.scouting_pins import NUTRIENT_DEFICIENCY_GUIDE, YEMEN_CROP_ISSUES, get_crop_issues

    assert len(YEMEN_CROP_ISSUES) >= 13
    assert any(issue["code"] == "tomato.tuta" for issue in get_crop_issues("tomato"))
    assert any(guide["code"] == "fe" for guide in NUTRIENT_DEFICIENCY_GUIDE)


def test_pin_enums_validated():
    from api.scouting_pins import validate_pin

    result = validate_pin(16.0, 45.0, "INVALID_CAT", "high", "new", "seasonal")
    assert not result.valid
    assert any("فئة" in issue for issue in result.issues)


def test_manual_kg_terrace():
    from api.manual_converter import kg_per_terrace

    assert abs(kg_per_terrace(120, 200) - 2.4) < 1e-9


def test_manual_broadcast():
    from api.manual_converter import ApplicationMethod, EquipmentSpec, convert_zone

    result = convert_zone(
        "z1",
        120,
        0.5,
        ApplicationMethod.BROADCAST_TERRACE,
        EquipmentSpec(terrace_area_m2=200, cap_weight_kg=0.5),
    )
    assert abs(result.terraces_count - 25) < 1e-6
    assert abs(result.kg_per_terrace - 2.4) < 1e-6
    assert abs(result.caps_per_terrace - 4.8) < 1e-6
    assert result.instruction_ar


def test_manual_reject_missing():
    from api.manual_converter import ApplicationMethod, EquipmentSpec, convert_zone

    with pytest.raises(ValueError):
        convert_zone("z1", 120, 0.5, ApplicationMethod.BROADCAST_TERRACE, EquipmentSpec())


def _walk_plan():
    from api.manual_converter import ApplicationMethod, EquipmentSpec
    from api.walk_plan import ZoneRateInput, generate_walk_plan

    return generate_walk_plan(
        "fld-1",
        "wheat",
        [
            ZoneRateInput("z_problem", 80, 0.3, "problem"),
            ZoneRateInput("z_high", 180, 0.5, "high"),
            ZoneRateInput("z_low", 100, 0.4, "low"),
        ],
        ApplicationMethod.BROADCAST_TERRACE,
        EquipmentSpec(terrace_area_m2=200, cap_weight_kg=0.5),
    )


def test_walk_plan_order():
    plan = _walk_plan().to_dict()
    assert [step["zone_class"] for step in plan["steps"]] == ["high", "low", "problem"]
    assert abs(plan["total_product_kg"] - 154) < 0.1
    assert plan["total_estimated_hours"] > 0


def test_walk_plan_pdf():
    pytest.importorskip("reportlab")
    from api.walk_plan_pdf import walk_plan_to_pdf_bytes

    pdf = walk_plan_to_pdf_bytes(_walk_plan().to_dict())
    assert pdf.startswith(b"%PDF")
    assert len(pdf) > 1000


def test_manual_converter():
    from api.manual_converter import ApplicationMethod, EquipmentSpec, convert_zone, kg_per_terrace

    assert abs(kg_per_terrace(120, 200) - 2.4) < 1e-9
    result = convert_zone(
        "z1",
        120,
        0.5,
        ApplicationMethod.BROADCAST_TERRACE,
        EquipmentSpec(terrace_area_m2=200, cap_weight_kg=0.5),
    )
    assert abs(result.terraces_count - 25) < 1e-6
    assert abs(result.kg_per_terrace - 2.4) < 1e-6
    with pytest.raises(ValueError):
        convert_zone("z2", 120, 0.5, ApplicationMethod.BROADCAST_TERRACE, EquipmentSpec())


def test_walk_plan():
    plan = _walk_plan().to_dict()
    assert plan["steps"][0]["zone_class"] == "high"
    assert plan["steps"][-1]["zone_class"] == "problem"
    assert abs(plan["total_product_kg"] - 154) < 0.1


def test_deterministic_randomization():
    from api.trial_randomization import (
        RandomizationConfig,
        generate_block_assignments,
        verify_assignment,
    )

    config = RandomizationConfig("t1", 6, "hash_chain", hash_chain_input="aljawf-2026")
    first = generate_block_assignments(config)
    second = generate_block_assignments(config)
    assert len(first.blocks) == len(second.blocks) == 6
    assert [block.treatment_position for block in first.blocks] == [
        block.treatment_position for block in second.blocks
    ]
    assert all(verify_assignment(block) for block in first.blocks)
    block = first.blocks[0]
    block.treatment_position = "south" if block.treatment_position == "north" else "north"
    assert not verify_assignment(block)
    with pytest.raises(ValueError):
        generate_block_assignments(RandomizationConfig("t2", 2, "user_provided", seed_value=42))
    assert "master_seed" not in first.to_dict()


def _run_suites(suites):
    """Keep legacy report consumers truthful; count cases, not conditional appends."""
    passed = failed = 0
    for suite in suites:
        try:
            suite()
        except pytest.skip.Exception as error:
            failed += 1
            print(f"  NOT_RUN {suite.__name__}: {error}")
        except (Exception, pytest.fail.Exception) as error:
            failed += 1
            print(f"  ✗ {suite.__name__}: {error}")
        else:
            passed += 1
            print(f"  ✓ {suite.__name__}")
    print(f"  Passed cases: {passed}/{passed + failed}")
    return passed, failed


def run_all():
    return _run_suites(
        [
            test_timeline_assembly,
            test_timeline_filter,
            test_timeline_empty,
            test_pin_creation_valid,
            test_pin_rejects_outside_yemen,
            test_pin_rejects_bad_issue_code,
            test_pin_taxonomy,
            test_pin_enums_validated,
            test_manual_kg_terrace,
            test_manual_broadcast,
            test_manual_reject_missing,
            test_walk_plan_order,
            test_walk_plan_pdf,
        ]
    )


def run_all2():
    return _run_suites([test_manual_converter, test_walk_plan, test_walk_plan_pdf])


def run_all3():
    return _run_suites([test_deterministic_randomization])


if __name__ == "__main__":
    counts = [run_all(), run_all2(), run_all3()]
    sys.exit(0 if all(failed == 0 for _, failed in counts) else 1)
