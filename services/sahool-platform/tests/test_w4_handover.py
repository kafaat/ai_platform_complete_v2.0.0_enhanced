"""Owner exports are synthetic. Nothing here issues approval or writes a ledger."""

from datetime import timedelta
from decimal import Decimal, localcontext

import pytest
from api.farmland_review import Delivery, TaskExport, compare, handover, review_work_package
from test_farmland_review import AT, fixture
from test_w3_boq import design, model


def sample():
    a = fixture()
    return a["scenario"], a["delivery"].model_dump(), a["current"]


def test_declared_boq_specification_requires_matching_revision():
    inputs = design(50)
    spec = dict(reference="cut", revision="B", document_digest="a" * 64)
    inputs["shared_quantity_items"][0]["specification"] = spec
    scenario = model(inputs)
    _, d, current = sample()
    scope = current.model_copy(update={"evaluation": scenario.evaluate()["evaluation_digest"]})
    d["scope"] = scope
    for event in d["events"]:
        event["scope"] = scope
    with pytest.raises(ValueError, match="specification"):
        handover(scenario, Delivery(**d), scope)
    d["design_specification"] = spec
    assert handover(scenario, Delivery(**d), scope)["design_specification"] == spec
    d["design_specification"] = spec | dict(revision="A")
    with pytest.raises(ValueError, match="specification"):
        handover(scenario, Delivery(**d), scope)


def test_decimal_context_does_not_change_variance():
    s, d, c = sample()
    d.update(measured="50.123456", actual_unit_price="999999999999.999999")
    exact = Decimal(d["measured"]) * Decimal(d["actual_unit_price"])
    delivery = Delivery(**d)
    with localcontext() as ctx:
        ctx.prec = 7
        r = handover(s, delivery, c)
    assert Decimal(r["actual"]) == exact
    assert Decimal(r["quantity_variance"]) + Decimal(r["price_variance"]) == exact - 500


def test_repeated_nonconformity_and_correction():
    s, d, c = sample()
    events = list(d["events"])
    events[4:4] = [
        dict(events[2], actor="reviewer", evidence="5" * 64),
        dict(events[3], actor="crew2", evidence="6" * 64),
    ]
    d["events"] = [
        dict(e, revision=i + 1, at=AT - timedelta(hours=12 - i)) for i, e in enumerate(events)
    ]
    assert handover(s, Delivery(**d), c)["nonconformities"] == 2
    d["events"][6]["actor"] = d["events"][3]["actor"]
    with pytest.raises(ValueError, match="independent"):
        handover(s, Delivery(**d), c)


def work():
    inputs = design(50)
    inputs["shared_quantity_items"].append(
        dict(inputs["shared_quantity_items"][0], source_digest="c" * 64)
    )
    s = model(inputs)
    _, _, c = sample()
    c = c.model_copy(update={"evaluation": s.evaluate()["evaluation_digest"]})
    exports = []
    for i, source in enumerate(["b", "c"]):
        _, d, _ = sample()
        task = f"10000000-0000-4000-8000-00000000000{i}"
        d.update(scope=c, asset=f"pump-{i}", quantity_source_digest=source * 64)
        d["inspection_reference"]["task_id"] = task
        for e in d["events"]:
            e.update(task=task, scope=c, at=e["at"] - timedelta(days=1 - i))
        exports.append(
            TaskExport(
                delivery=Delivery(**d),
                invoice_line=f"line-{i}",
                resource=f"crew-{i}",
                due_at=AT - timedelta(hours=6, days=1 - i),
                maintenance_due=AT + timedelta(days=90),
                predecessors=(exports[0].delivery.events[0].task,) if i else (),
                stock_movements=(f"part-{i}",),
            )
        )
    return s, c, exports


def test_replay_idempotent_order_and_expenses():
    s, c, (a, b) = work()
    r = review_work_package(s, c, [b, a, a], as_of=AT)
    assert r == review_work_package(s, c, [a, b], as_of=AT)
    assert len(r["tasks"]) == 2 and Decimal(r["totals"]["actual"]) == 1224
    assert r["tasks"][0]["acceptance_delay_seconds"] == 3600
    assert r["tasks"][0]["receipt"]["plan"]["status"] == "planned"
    assert not r["production_accepted"] and not r["direct_execution_permitted"]


@pytest.mark.parametrize(
    "kind",
    [
        "line",
        "invoice",
        "stock",
        "predecessor",
        "future",
        "replay",
        "maintenance",
        "cycle",
        "unknown",
    ],
)
def test_work_package_constraints(kind):
    s, c, (a, b) = work()
    entries = [a]
    data = b.model_dump()
    if kind == "line":
        data["delivery"]["quantity_source_digest"] = "b" * 64
    if kind == "invoice":
        data["invoice_line"] = a.invoice_line
    if kind == "stock":
        data["stock_movements"] = a.stock_movements
    if kind == "predecessor":
        entries = []
    if kind == "future":
        data["delivery"]["events"][-1]["at"] = AT + timedelta(seconds=1)
    if kind == "replay":
        data["resource"] = "another"
        entries.append(b)
    if kind == "maintenance":
        data["maintenance_due"] = AT - timedelta(days=1)
    if kind == "cycle":
        data["predecessors"] = (b.delivery.events[0].task,)
    if kind == "unknown":
        data["delivery"]["quantity_source_digest"] = None
    with pytest.raises(ValueError):
        review_work_package(s, c, [*entries, TaskExport(**data)], as_of=AT)


@pytest.mark.parametrize("field", ["north", None, "f"])
def test_machine_identity_for_delivery(field):
    inputs = design(50)
    payload = dict(
        content_digest="a" * 64,
        status="pass",
        selected_machines=[dict(field_id=field)] if field else [],
        reservoir_balance=dict(
            hourly_scenario=dict(
                basis="hourly_fixed_duty_planning",
                status="demand_met",
                hours=[dict(delivered_m3=50, energy_used_kwh=10)],
            )
        ),
    )
    for option in inputs["options"]:
        option.pop("annual_delivered_m3")
        option.pop("annual_energy_kwh")
        option["derived_from"] = dict(
            method="representative_period_scaling.v1",
            periods=[
                dict(
                    source_kind="reservoir_booster_hourly_plan",
                    source_digest="a" * 64,
                    source_ref="p",
                    represented_hours_per_year=20,
                    result=payload,
                )
            ],
        )
    s = model(inputs)
    _, d, c = sample()
    c = c.model_copy(update={"evaluation": s.evaluate()["evaluation_digest"]})
    d["scope"] = c
    for e in d["events"]:
        e["scope"] = c
    if field == "f":
        assert handover(s, Delivery(**d), c)["asset"] == "a"
    else:
        with pytest.raises(ValueError, match="matching review field"):
            handover(s, Delivery(**d), c)


@pytest.mark.parametrize(
    ("network", "plan", "reason"),
    [
        ("degraded", "demand_met", "source_network_result_degraded"),
        ("pass", "unmet", "source_plan_unmet_demand"),
    ],
)
def test_degraded_service_is_not_an_alternative(network, plan, reason):
    inputs = design(50)
    payload = dict(
        content_digest="a" * 64,
        status=network,
        selected_machines=[dict(field_id="f")],
        reservoir_balance=dict(
            hourly_scenario=dict(
                basis="hourly_fixed_duty_planning",
                status=plan,
                hours=[dict(delivered_m3=50, energy_used_kwh=10)],
            )
        ),
    )
    for option in inputs["options"]:
        option.pop("annual_delivered_m3")
        option.pop("annual_energy_kwh")
        option["derived_from"] = dict(
            method="representative_period_scaling.v1",
            periods=[
                dict(
                    source_kind="reservoir_booster_hourly_plan",
                    source_digest="a" * 64,
                    source_ref="p",
                    represented_hours_per_year=20,
                    result=payload,
                )
            ],
        )
    s = model(inputs)
    args = fixture()
    d = args["delivery"].model_dump()
    c = args["current"].model_copy(update={"evaluation": s.evaluate()["evaluation_digest"]})
    d["scope"] = c
    for e in d["events"]:
        e["scope"] = c
    args["observation"] = args["observation"].model_copy(update={"scope": c})
    args.update(scenario=s, current=c, delivery=Delivery(**d))
    review = compare(**args)
    assert review["status"] == "refer"
    assert len(review["options"]) == 3
    assert all(o["reason"] == reason for o in review["options"])
