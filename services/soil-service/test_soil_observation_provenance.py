"""Synthetic reclamation measurements require a traceable source reference."""

from datetime import date

import pytest
from compliance_engine import Observation, evaluate_clause
from standards_registry import Clause, Standard

pytestmark = pytest.mark.unit
ON = date(2026, 12, 1)
CLAUSE = Clause("ec", "ece", "dS/m", "max", "Synthetic", "synthetic clause", upper=4)
STANDARD = Standard("SYNTHETIC-EC", "v1", "Test", "Synthetic", ON, "active", (CLAUSE,))


@pytest.mark.parametrize("source", ["", " \t", None])
@pytest.mark.parametrize("value", [2.0, 5.0])
def test_missing_source_withholds_clause_evaluation(source, value):
    result = evaluate_clause(STANDARD, CLAUSE, Observation("ece", value, "dS/m", source, ON), on=ON)
    assert result.status == "not_evaluated"
    assert result.reason == "observation_source_missing"
    assert result.evidence["observed"]["source"] == source


@pytest.mark.parametrize("value,expected", [(2.0, "pass"), (5.0, "fail")])
def test_declared_source_keeps_technical_evaluation(value, expected):
    source = "synthetic:180ha:soil-sample-01"
    result = evaluate_clause(STANDARD, CLAUSE, Observation("ece", value, "dS/m", source, ON), on=ON)
    assert result.status == expected
    assert result.evidence["observed"]["source"] == source
