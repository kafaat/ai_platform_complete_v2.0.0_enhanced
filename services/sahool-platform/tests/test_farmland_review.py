"""Synthetic project, inspection and water capacity for offline field review."""

import hashlib
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from api.farmland_review import Delivery, Observation, Scope, compare, handover
from api.feasibility_models import canonical_digest
from test_w3_boq import design, model

from shared.knowledge.georag_evidence import scope_annotations

AT = datetime(2026, 1, 1, tzinfo=UTC)
G = {
    "type": "Polygon",
    "coordinates": [[[44, 15], [44.01, 15], [44.01, 15.01], [44, 15.01], [44, 15]]],
}


def fixture(i=0, season="2025"):
    inputs = design(50)
    inputs["shared_unit_rates"][0].update(unit_price=10, service_life_years=5)
    s = model(inputs)
    report = s.evaluate()
    evaluation = report.get("evaluation_digest") or canonical_digest(
        {"schema": "lcc.v1", "report": report}
    )
    scope = Scope(
        tenant=f"tenant-{i}",
        field="f",
        project="p",
        season=season,
        evaluation=evaluation,
    )
    events = [
        dict(
            scope=scope,
            task="10000000-0000-4000-8000-000000000001",
            revision=k + 1,
            at=AT - timedelta(hours=10 - k),
            actor=f"user-{k}",
            stage=stage,
            evidence=hashlib.sha256(f"{scope}:{stage}".encode()).hexdigest(),
        )
        for k, stage in enumerate(
            "approved assigned failed corrected inspected accepted asset maintenance cost".split()
        )
    ]
    d = Delivery(
        scope=scope,
        item="cut",
        unit="m3",
        inspection_reference=dict(
            field_id=scope.field,
            task_id=events[4]["task"],
            digest=events[4]["evidence"],
            approval_revision=8,
            evidence_version=2,
        ),
        specification="ITP-v1",
        tolerance=1,
        measured=51,
        asset="a",
        invoice="r",
        actual_unit_price=12,
        currency="YER",
        events=events,
    )
    obs = Observation(
        scope=scope,
        synthetic=True,
        source="synthetic sensor",
        kind="measured",
        observed=AT,
        expires=AT + timedelta(days=1),
        capacity_m3_per_year=1010,
        uncertainty_m3_per_year=10,
    )
    annotation = dict(
        type="rag_annotation",
        verified=False,
        decision_authority="none",
        chunk_id="c",
        document_id="d",
        tenant_id=scope.tenant,
        source_class="tenant_document",
        source_uri="s3://example/d",
        source_revision="1",
        content_digest=hashlib.sha256(b"x").hexdigest(),
        text="x",
        spatial_scope={"geometry": G},
    )
    a = scope_annotations(
        [annotation], tenant_id=scope.tenant, field_id="f", field_geometry=G, zone_id=None
    )
    return dict(
        scenario=s, delivery=d, current=scope, observation=obs, at=AT, geometry=G, annotations=a
    )


def test_replay():
    args = fixture()
    r = compare(**args)
    assert r == compare(**fixture())
    assert r["status"] == "compare_only" and not r["direct_execution_permitted"]
    h = r["handover"]
    assert h["plan"]["status"] == "planned"
    assert Decimal(h["actual"]) == 612
    assert (
        Decimal(h["actual"]) - Decimal(h["planned"])
        == Decimal(h["quantity_variance"]) + Decimal(h["price_variance"])
        == 112
    )
    assert [o["cost"] for o in r["options"]] == [1020, 1320, 920]


@pytest.mark.parametrize(
    "bad",
    [
        "scope",
        "order",
        "actor",
        "unit",
        "cost",
        "missing",
        "digest",
        "repeat",
        "currency",
        "tolerance",
        "future",
        "ncr",
    ],
)
def test_stop(bad):
    a = fixture()
    d = a["delivery"].model_dump()
    e = d["events"]
    if bad == "scope":
        e[3]["scope"]["tenant"] = "other"
    if bad == "order":
        e[4]["at"] = e[3]["at"]
    if bad == "actor":
        e[4]["actor"] = e[3]["actor"]
    if bad == "unit":
        d["unit"] = "ha"
    if bad == "cost":
        d["actual_unit_price"] = -1
    if bad == "missing":
        d["events"] = e[:5] + e[6:]
    if bad == "digest":
        a["current"] = a["current"].model_copy(update={"evaluation": "1" * 64})
    if bad == "repeat":
        e[3]["evidence"] = e[2]["evidence"]
    if bad == "currency":
        d["currency"] = "USD"
    if bad == "tolerance":
        d["measured"] = "51.000001"
    if bad == "future":
        e[-1]["at"] = AT + timedelta(hours=1)
    if bad == "ncr":
        e[3]["stage"] = "failed"
    with pytest.raises(ValueError):
        compare(**(a | dict(delivery=Delivery(**d))))


@pytest.mark.parametrize(
    "bad",
    ["expired", "foreign", "missing", "estimated", "assumed", "conflict", "georag", "other_field"],
)
def test_refer(bad):
    a = fixture()
    o = a["observation"]
    if bad == "expired":
        a["at"] = o.expires
    if bad == "foreign":
        a["annotations"] = fixture(1)["annotations"]
    if bad == "missing":
        a["observation"] = None
    if bad in ("estimated", "assumed"):
        a["observation"] = o.model_copy(update=dict(kind=bad))
    if bad == "conflict":
        a["observation"] = o.model_copy(update=dict(capacity_m3_per_year=Decimal("1009.99")))
    if bad == "georag":
        a["annotations"] = None
    if bad == "other_field":
        a["observation"] = o.model_copy(update=dict(scope=fixture(1)["current"]))
    r = compare(**a)
    assert r["status"] == "refer" and not r["direct_execution_permitted"]
    assert not r["options"] or all(x["reason"] == "capacity_conflict" for x in r["options"])


@pytest.mark.parametrize(
    "key,value",
    [
        ("field_id", "wrong"),
        ("task_id", "20000000-0000-4000-8000-000000000001"),
        ("digest", "0" * 64),
    ],
)
def test_wrong_inspection(key, value):
    a = fixture()
    d = a["delivery"].model_dump()
    d["inspection_reference"][key] = value
    with pytest.raises(ValueError):
        handover(a["scenario"], Delivery(**d), a["current"])
