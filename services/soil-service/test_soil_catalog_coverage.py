"""A catalogue record without executable clauses cannot certify a whole profile."""

from datetime import date

import pytest
from compliance_engine import Observation, evaluate_profile
from standards_registry import (
    Clause,
    ComplianceProfile,
    Standard,
    StandardAdoption,
    StandardsRegistry,
)

pytestmark = pytest.mark.unit
ON = date(2026, 12, 1)


def _report(value, *, include_metadata=True, include_measurable=True, adopt_metadata=False):
    registry = StandardsRegistry()
    measurable = Standard(
        "SYNTHETIC-MEASURED",
        "v1",
        "Test only",
        "Synthetic",
        date(2020, 1, 1),
        "active",
        (Clause("ec", "ece", "dS/m", "max", "test", "synthetic clause", upper=4),),
    )
    metadata = Standard(
        "SYNTHETIC-METADATA",
        "v1",
        "Test only",
        "Synthetic",
        date(2020, 1, 1),
        "active",
        (),
    )
    standards, adoptions = [], []
    if include_measurable:
        standards.append(measurable)
        adoptions.append(
            StandardAdoption(measurable.standard_id, "adopted", "Synthetic", "test", ON)
        )
    if include_metadata:
        standards.append(metadata)
        if adopt_metadata:
            adoptions.append(
                StandardAdoption(metadata.standard_id, "adopted", "Synthetic", "test", ON)
            )
    for standard in standards:
        registry.register(standard)
    registry.register_profile(
        ComplianceProfile(
            "synthetic-180ha", "YE", tuple(s.ref for s in standards), adoption=tuple(adoptions)
        )
    )
    return evaluate_profile(
        registry, "synthetic-180ha", [Observation("ece", value, "dS/m", "synthetic", ON)], on=ON
    )


@pytest.mark.parametrize("adopt_metadata", [False, True])
def test_mixed_profile_missing_clauses_cannot_certify(adopt_metadata):
    report = _report(2, adopt_metadata=adopt_metadata)
    assert report.verdict == "incomplete"
    assert report.legally_binding is False
    assert report.to_dict()["standards"]["SYNTHETIC-METADATA@v1"]["clause_count"] == 0
    assert report.counts["pass"] == 1


def test_known_failure_still_dominates_missing_clauses():
    report = _report(5)
    assert report.verdict == "non_compliant"
    assert report.legally_binding is False
    assert report.counts["fail"] == 1


def test_metadata_only_is_explicitly_incomplete():
    report = _report(2, include_measurable=False)
    assert report.verdict == "incomplete" and not report.legally_binding
    assert report.to_dict()["standards"]["SYNTHETIC-METADATA@v1"]["clause_count"] == 0
    assert report.results == []


def test_measurable_only_retains_binding_verdict():
    report = _report(2, include_metadata=False)
    assert report.verdict == "compliant" and report.legally_binding
    assert report.counts["pass"] == 1
