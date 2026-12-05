"""Local profile overrides must not transfer to a different standard edition."""

from dataclasses import replace
from datetime import date, timedelta

import pytest
from standards_registry import (
    Clause,
    ClauseOverride,
    ComplianceProfile,
    Standard,
    StandardsRegistry,
    StandardsRegistryError,
)

pytestmark = pytest.mark.unit


def _standard(version, starts, clause_id="ece"):
    return Standard(
        standard_id="SYNTHETIC-STD",
        version=version,
        title="Synthetic test only",
        issuer="Synthetic issuer",
        effective_from=starts,
        status="active",
        clauses=(
            Clause(clause_id, "ece_ds_m", "dS/m", "max", "test", "test clause", upper=4),
        ),
    )


def _registry(new_clause_id="ece"):
    reg = StandardsRegistry()
    today = date.today()
    reg.register(_standard("v1", today - timedelta(days=10)))
    reg.register(_standard("v2", today + timedelta(days=10), new_clause_id))
    return reg, today


def _profile(*overrides, standards=("SYNTHETIC-STD",)):
    return ComplianceProfile("synthetic-farm", "YE", standards, overrides=overrides)


def _override():
    return ClauseOverride("SYNTHETIC-STD", "ece", "synthetic local review", upper=3)


@pytest.mark.parametrize("new_clause_id", ["ece", "renamed"])
def test_floating_override_refuses_new_edition(new_clause_id):
    reg, today = _registry(new_clause_id)
    reg.register_profile(_profile(_override()))
    assert reg.profile_standards("synthetic-farm", today)[0].clause("ece").upper == 3
    with pytest.raises(StandardsRegistryError, match="override_version_mismatch"):
        reg.profile_standards("synthetic-farm", today + timedelta(days=11))


def test_duplicate_override_rejected():
    reg, _ = _registry()
    with pytest.raises(StandardsRegistryError, match="duplicate_override"):
        reg.register_profile(_profile(_override(), replace(_override(), upper=2)))


def test_multiple_refs_for_overridden_standard_rejected():
    reg, _ = _registry()
    with pytest.raises(StandardsRegistryError, match="override_ambiguous_standard"):
        reg.register_profile(_profile(_override(), standards=("SYNTHETIC-STD", "SYNTHETIC-STD@v1")))


def test_pinned_override_stays_on_original_edition():
    reg, today = _registry()
    reg.register_profile(_profile(_override(), standards=("SYNTHETIC-STD@v1",)))
    standard = reg.profile_standards("synthetic-farm", today + timedelta(days=11))[0]
    assert standard.version == "v1"
    assert standard.clause("ece").upper == 3


def test_unmodified_floating_profile_still_resolves_new_edition():
    reg, today = _registry()
    reg.register_profile(_profile())
    assert reg.profile_standards("synthetic-farm", today + timedelta(days=11))[0].version == "v2"
