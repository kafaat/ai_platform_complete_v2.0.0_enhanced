"""Read-only W5 screening. All inputs are generated, never real owner evidence."""

from datetime import timedelta
from decimal import Decimal

import pytest
from api.farmland_review import KnowledgeTerms, LocalContext, compare
from test_farmland_review import AT, fixture


@pytest.mark.parametrize("key", ["tenant", "field", "project", "season", "evaluation"])
def test_foreign_capacity_is_never_exported(key):
    a = fixture()
    foreign = a["current"].model_copy(update={key: "x" if key != "evaluation" else "0" * 64})
    a["observation"] = a["observation"].model_copy(
        update={"scope": foreign, "source": "foreign meter"}
    )
    r = compare(**a)
    assert r["status"] == "refer"
    assert r["evidence"] is None and r["synthetic"] is None
    assert "foreign meter" not in str(r)


def test_real_capacity_requires_scope_bound_knowledge():
    a = fixture()
    a["observation"] = a["observation"].model_copy(update={"synthetic": False})
    r = compare(**a)
    assert r["status"] == "refer" and not r["options"]
    assert "missing_knowledge_terms" in r["reasons"]


def test_energy_conflict_cannot_enter_alternative_count(monkeypatch):
    a = fixture()
    cls = type(a["scenario"])
    original = cls.evaluate

    def different(self):
        report = original(self)
        for o in report["options"][1:]:
            o["energy_scope_comparison"] = "different_or_mixed_scope"
        return report

    monkeypatch.setattr(cls, "evaluate", different)
    r = compare(**a)
    assert r["status"] == "refer"
    assert [o["reason"] for o in r["options"]][1:] == ["energy_scope_conflict"] * 2


def owner_export():
    a = fixture()
    # Exercise the non-simulation gate with generated values only.
    a["observation"] = a["observation"].model_copy(update={"synthetic": False})
    a["context"] = LocalContext(crop="wheat", region="a")
    a["terms"] = KnowledgeTerms(
        scope=a["current"],
        context=a["context"],
        evidence_digest=a["annotations"]["evidence_digest"],
        license_ref="example-license",
        revision="2025.11",
        valid_from=AT,
        valid_until=AT + timedelta(days=2),
    )
    return a


@pytest.mark.parametrize(
    "change", ["crop", "region", "early", "expired", "digest", "tenant", "missing_context"]
)
def test_unusable_terms_withhold_comparison_without_disclosing_license(change):
    a = owner_export()
    if change in ("crop", "region"):
        a["context"] = a["context"].model_copy(update={change: "different"})
    elif change == "missing_context":
        a.pop("context")
    else:
        changes = {
            "early": {"valid_from": AT + timedelta(seconds=1)},
            "expired": {"valid_until": AT},
            "digest": {"evidence_digest": "0" * 64},
            "tenant": {"scope": fixture(7)["current"]},
        }
        a["terms"] = a["terms"].model_copy(update=changes[change])
    r = compare(**a)
    assert r["status"] == "refer" and not r["options"]
    assert "invalid_knowledge_terms" in r["reasons"]
    assert "example-license" not in str(r)


def test_replay_binds_owner_revision_and_derived_limit():
    a = owner_export()
    r = compare(**a)
    assert r["status"] == "compare_only" and r["owner_verification_required"]
    assert not r["production_accepted"] and not r["direct_execution_permitted"]
    assert Decimal(r["capacity_lower_m3_per_year"]) == 1000
    assert {o["required_m3_per_year"] for o in r["options"]} == {1000}
    assert {o["energy_scope"] for o in r["options"]} == {"manual_scope_unverified"}
    a["terms"] = KnowledgeTerms.model_validate_json(a["terms"].model_dump_json())
    assert compare(**a) == r
    a["terms"] = a["terms"].model_copy(update={"revision": "2025.12"})
    assert compare(**a)["review_digest"] != r["review_digest"]


def test_foreign_readings_do_not_affect_public_digest():
    a = fixture()
    o = fixture(2)["observation"]
    first = compare(**(a | dict(observation=o)))
    updated = o.model_copy(update={"capacity_m3_per_year": Decimal(8), "source": "hidden"})
    assert first == compare(**(a | dict(observation=updated)))


def test_capacity_deficit_survives_caller_rounding():
    from decimal import localcontext

    a = fixture()
    a["observation"] = a["observation"].model_copy(
        update={"capacity_m3_per_year": Decimal("1009.999999")}
    )
    with localcontext() as ctx:
        ctx.prec = 5
        r = compare(**a)
    assert r["status"] == "refer"
    assert Decimal(r["capacity_lower_m3_per_year"]) == Decimal("999.999999")
