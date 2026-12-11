"""Counterexamples for phase-one tests that previously returned silent report lists."""

from __future__ import annotations

import importlib.util
from pathlib import Path
from types import SimpleNamespace

import pytest

pytestmark = pytest.mark.unit


@pytest.fixture
def phase1():
    path = Path(__file__).resolve().parents[2] / "tests_v9/test_roadmap_phase1.py"
    spec = importlib.util.spec_from_file_location("phase1_oracle_subject", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_empty_timeline_oracle_rejects_nonempty_result(monkeypatch, phase1):
    import api.field_timeline as timeline

    monkeypatch.setattr(
        timeline,
        "assemble_timeline",
        lambda *args: SimpleNamespace(total_events=999, earliest_at=None),
    )
    with pytest.raises(AssertionError):
        phase1.test_timeline_empty()


def test_invalid_coordinate_oracle_requires_an_exception(monkeypatch, phase1):
    import api.scouting_pins as pins

    monkeypatch.setattr(pins, "make_pin", lambda *args: None)
    with pytest.raises(pytest.fail.Exception, match="DID NOT RAISE"):
        phase1.test_pin_rejects_outside_yemen()


def test_pdf_oracle_rejects_invalid_bytes(monkeypatch, phase1):
    pytest.importorskip("reportlab")
    import api.walk_plan_pdf as pdf

    monkeypatch.setattr(pdf, "walk_plan_to_pdf_bytes", lambda *args: b"not a PDF" * 200)
    with pytest.raises(AssertionError):
        phase1.test_walk_plan_pdf()


def test_conversion_oracle_preserves_the_absolute_error_limit(monkeypatch, phase1):
    import api.manual_converter as converter

    monkeypatch.setattr(
        converter,
        "convert_zone",
        lambda *args: SimpleNamespace(
            terraces_count=25.00001,
            kg_per_terrace=2.4000015,
            caps_per_terrace=4.800002,
            instruction_ar="تعليمات",
        ),
    )
    with pytest.raises(AssertionError):
        phase1.test_manual_broadcast()


def test_cli_runner_counts_false_properties_as_failures(monkeypatch, phase1):
    import api.field_timeline as timeline

    real = timeline.assemble_timeline

    def wrong_empty(field_id, events, **kwargs):
        result = real(field_id, events, **kwargs)
        if not events:
            result.total_events = 999
        return result

    monkeypatch.setattr(timeline, "assemble_timeline", wrong_empty)
    passed, failed = phase1.run_all()
    assert passed > 0
    assert failed >= 1


def test_cli_runner_does_not_count_missing_pdf_dependency_as_success(monkeypatch, phase1):
    def dependency_missing():
        pytest.skip("reportlab unavailable")

    monkeypatch.setattr(phase1, "test_walk_plan_pdf", dependency_missing)
    passed, failed = phase1.run_all2()
    assert passed == 2
    assert failed == 1
