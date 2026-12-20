"""Offline, read-only reconstruction from owner exports. Never confers approval."""

from datetime import datetime
from decimal import Decimal, localcontext
from typing import Annotated, Literal
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, StringConstraints

from api.equipment_models import InspectionMaintenanceReference, MaintenanceRequest
from api.feasibility_models import (
    MPC_SOURCE,
    NETWORK_PLAN_SOURCE,
    DesignSpecification,
    LifecycleScenario,
    _network_plan_field_id,
    canonical_digest,
)
from api.unified_decision import unified_decision

Id = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]
Digest = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]
Number = Annotated[Decimal, Field(ge=0, allow_inf_nan=False, max_digits=18, decimal_places=6)]


class Record(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class Scope(Record):
    tenant: Id
    project: Id
    field: Id
    season: Id
    evaluation: Digest


class Event(Record):
    scope: Scope
    task: UUID
    revision: int = Field(strict=True, gt=0)
    at: AwareDatetime
    actor: Id
    evidence: Digest
    stage: Literal[
        "approved",
        "assigned",
        "failed",
        "corrected",
        "inspected",
        "accepted",
        "asset",
        "maintenance",
        "cost",
    ]


class Delivery(Record):
    scope: Scope
    item: Id
    unit: Id
    inspection_reference: InspectionMaintenanceReference
    specification: Id  # Inspection plan ID, separate from the design document below.
    design_specification: DesignSpecification | None = None
    quantity_source_digest: Digest | None = None
    tolerance: Number
    measured: Number
    asset: Id
    invoice: Id
    actual_unit_price: Number
    currency: Id
    events: tuple[Event, ...] = Field(min_length=7, max_length=255)


def handover(scenario: LifecycleScenario, delivery: Delivery, current: Scope):
    """Check one BOQ line. Events are ordered, immutable owner references, not signatures."""
    scenario.require_caller_tenant(current.tenant)
    for option in scenario.options:
        if option.derived_from:
            for period in option.derived_from.periods:
                if period.source_kind == NETWORK_PLAN_SOURCE:
                    if not period.result or _network_plan_field_id(period.result) != current.field:
                        raise ValueError("network has no matching review field")
                elif period.source_kind == MPC_SOURCE:
                    if (
                        not period.result
                        or period.result.get("field_id") != current.field
                        or period.result.get("season_id") != current.season
                    ):
                        raise ValueError("MPC outside review field or season")
    if scenario.expected_mpc_field_id not in (None, current.field):
        raise ValueError("field mismatch")
    report = scenario.evaluate()
    if (
        current != delivery.scope
        or current.evaluation != report["evaluation_digest"]
        or delivery.currency != report["currency"]
    ):
        raise ValueError("scope or currency changed")
    lines = [
        x
        for x in report["shared_boq_lines"]
        if x.get("item_code") == delivery.item and x["unit"] == delivery.unit
    ]
    if delivery.quantity_source_digest is not None:
        lines = [
            x for x in lines if x.get("quantity_source_digest") == delivery.quantity_source_digest
        ]
    if len(lines) != 1 or not lines[0].get("quantity_source_digest"):
        raise ValueError("unresolved quantity")
    line = lines[0]
    spec = delivery.design_specification
    if line.get("specification") != (spec.model_dump() if spec else None):
        raise ValueError("design specification missing or changed")
    events = delivery.events
    stages = [e.stage for e in events]
    expected = ["approved", "assigned", "inspected", "accepted", "asset", "maintenance", "cost"]
    cycles = (len(stages) - len(expected)) // 2
    if stages != expected[:2] + ["failed", "corrected"] * cycles + expected[2:]:
        raise ValueError("incomplete inspection or open NCR")
    if any(
        e.scope != current or e.task != events[0].task or e.revision != i + 1
        for i, e in enumerate(events)
    ) or any(a.at >= b.at for a, b in zip(events, events[1:], strict=False)):
        raise ValueError("event sequence or identity mismatch")
    if len({e.evidence for e in events}) != len(events):
        raise ValueError("duplicate evidence")
    inspection = events[-5]
    crew = {events[1].actor, *(event.actor for event in events if event.stage == "corrected")}
    if inspection.actor in crew or events[-4].actor in crew | {inspection.actor}:
        raise ValueError("independent review required")
    qty = Decimal(str(line["quantity"]))
    price = Decimal(str(line["unit_price"]))
    with localcontext() as ctx:
        # Keep both products and their difference precise even under callers' rounding contexts.
        ctx.prec = 64
        if delivery.measured <= 0 or abs(delivery.measured - qty) > delivery.tolerance:
            raise ValueError("as-built outside tolerance")
        planned = qty * price
        actual = delivery.measured * delivery.actual_unit_price
        quantity_variance = (delivery.measured - qty) * price
        price_variance = delivery.measured * (delivery.actual_unit_price - price)
    ref = delivery.inspection_reference
    if (
        ref.field_id != current.field
        or ref.task_id != inspection.task
        or ref.digest != inspection.evidence
    ):
        raise ValueError("maintenance reference does not identify this inspection")
    maintenance = MaintenanceRequest(kind="scheduled", inspection_reference=ref)
    return dict(
        quantity_source_digest=line["quantity_source_digest"],
        item=delivery.item,
        unit=delivery.unit,
        design_specification=line.get("specification"),
        nonconformities=cycles,
        acceptance_evidence=events[-4].evidence,
        asset_evidence=events[-3].evidence,
        planned_maintenance_evidence=events[-2].evidence,
        cost_evidence=events[-1].evidence,
        delivery_digest=canonical_digest(delivery.model_dump(mode="json")),
        asset=delivery.asset,
        plan=maintenance.model_dump(mode="json"),
        currency=delivery.currency,
        invoice=delivery.invoice,
        planned=str(planned),
        actual=str(actual),
        quantity_variance=str(quantity_variance),
        price_variance=str(price_variance),
        production_accepted=False,
    )


class TaskExport(Record):
    """One completed BOQ task, with separate owner references for billing and maintenance."""

    delivery: Delivery
    invoice_line: Id
    resource: Id
    due_at: AwareDatetime
    maintenance_due: AwareDatetime
    predecessors: tuple[UUID, ...] = ()
    stock_movements: tuple[Id, ...] = ()


def review_work_package(
    scenario: LifecycleScenario, current: Scope, exports: list[TaskExport], *, as_of: datetime
):
    """Replay full-line task exports. Never post expenses, move stock or execute work."""
    if not exports or as_of.utcoffset() is None:
        raise ValueError("dated work package required")
    by_task = {}
    for entry in exports:
        task = entry.delivery.events[0].task
        if task in by_task and by_task[task] != entry:
            raise ValueError("conflicting offline replay")
        by_task[task] = entry
    used_lines = set()
    billed = set()
    movements = set()
    rows = []
    for task, entry in sorted(by_task.items()):
        delivery = entry.delivery
        events = delivery.events
        if events[-1].at > as_of or entry.maintenance_due <= events[-2].at:
            raise ValueError("invalid work or maintenance date")
        for prior in entry.predecessors:
            if prior not in by_task or by_task[prior].delivery.events[-4].at >= events[1].at:
                raise ValueError("predecessor not accepted before assignment")
        receipt = handover(scenario, delivery, current)
        # One full task per measured line. Partial quantities need a separate allocation model.
        line = (delivery.item, receipt["quantity_source_digest"])
        charge = (delivery.invoice, entry.invoice_line)
        if line in used_lines or charge in billed:
            raise ValueError("duplicate BOQ or invoice line")
        used_lines.add(line)
        billed.add(charge)
        for move in entry.stock_movements:
            if move in movements:
                raise ValueError("duplicate stock movement")
            movements.add(move)
        rows.append(
            dict(
                task=str(task),
                receipt=receipt,
                resource=entry.resource,
                source=canonical_digest(entry.model_dump(mode="json")),
                acceptance_delay_seconds=(events[-4].at - entry.due_at).total_seconds(),
                maintenance_due=entry.maintenance_due.isoformat(),
                stock_movements=list(entry.stock_movements),
            )
        )
    with localcontext() as ctx:
        ctx.prec = 64
        totals = {
            k: str(sum(Decimal(r["receipt"][k]) for r in rows))
            for k in ("planned", "actual", "quantity_variance", "price_variance")
        }
    package = dict(
        scope=current.model_dump(),
        as_of=as_of.isoformat(),
        currency=scenario.currency,
        tasks=rows,
        totals=totals,
        production_accepted=False,
        direct_execution_permitted=False,
    )
    return dict(package, package_digest=canonical_digest(package))


class Observation(Record):
    scope: Scope
    source: Id
    synthetic: bool = Field(strict=True)
    kind: Literal["measured", "estimated", "assumed"]
    observed: AwareDatetime
    expires: AwareDatetime
    capacity_m3_per_year: Number
    uncertainty_m3_per_year: Number


class LocalContext(Record):
    crop: Id
    region: Id


class KnowledgeTerms(Record):
    """Owner export covering this exact GeoRAG bundle. Never grants access on its own."""

    scope: Scope
    context: LocalContext
    evidence_digest: Digest
    license_ref: Id
    revision: Id
    valid_from: AwareDatetime
    valid_until: AwareDatetime


def compare(
    scenario: LifecycleScenario,
    delivery: Delivery,
    current: Scope,
    observation: Observation | None,
    *,
    at: datetime,
    geometry: dict,
    annotations: dict | None,
    context: LocalContext | None = None,
    terms: KnowledgeTerms | None = None,
):
    """Screen annual water service against the supplied lower bound. No agronomic ranking."""
    if at.utcoffset() is None or at < delivery.events[-1].at:
        raise ValueError("invalid review time")
    receipt = handover(scenario, delivery, current)
    result = unified_decision(
        {},
        {},
        {},
        tenant_id=current.tenant,
        field_id=current.field,
        field_geometry=geometry,
        georag_evidence=annotations,
    )
    reasons = []
    knowledge = result["decision_scope"]
    if not knowledge["georag_grounded"]:
        reasons.append("missing_scoped_knowledge")
    if observation is None:
        reasons.append("missing_capacity")
    elif observation.scope != current:
        # Never echo rejected owner data in the caller's receipt, even as a digest.
        observation = None
        reasons.append("stale_or_wrong_scope")
    elif not observation.observed <= at < observation.expires:
        reasons.append("stale_or_wrong_scope")
    elif observation.kind != "measured":
        reasons.append("unconfirmed_capacity")
    # Synthetic scenarios can exercise the cost calculation without commissioned
    # knowledge. Real observations need current, scoped terms from the owner.
    if terms is None:
        if observation and not observation.synthetic:
            reasons.append("missing_knowledge_terms")
    elif (
        terms.scope != current
        or terms.context != context
        or not knowledge["georag_grounded"]
        or terms.evidence_digest != knowledge["georag_evidence_digest"]
        or not terms.valid_from <= at < terms.valid_until
    ):
        terms = None
        reasons.append("invalid_knowledge_terms")
    options = []
    capacity = None
    if not reasons and observation is not None:
        with localcontext() as ctx:
            # Keep micro-unit deficits visible regardless of caller rounding.
            ctx.prec = 32
            capacity = observation.capacity_m3_per_year - observation.uncertainty_m3_per_year
        for opt, row in zip(scenario.options, scenario.evaluate()["options"], strict=True):
            why = "comparable"
            derivation = row["quantity_provenance"].get("derivation") or {}
            limitations = derivation.get("limitations", [])
            if "source_plan_unmet_demand" in limitations:
                why = "source_plan_unmet_demand"
            elif "source_network_result_degraded" in limitations:
                why = "source_network_result_degraded"
            elif not row["comparable_water_service"]:
                why = "different_service"
            elif row["energy_scope_comparison"] == "different_or_mixed_scope":
                why = "energy_scope_conflict"
            elif Decimal(str(opt.delivered_m3)) > capacity:
                why = "capacity_conflict"
            options.append(
                dict(
                    source=row["source"],
                    cost=row["discounted_cost"],
                    reason=why,
                    limitations=limitations,
                    required_m3_per_year=opt.delivered_m3,
                    energy_scope=row["energy_scope_comparison"],
                    trace=row["traceability_digest"],
                )
            )
        if sum(o["reason"] == "comparable" for o in options) < 2:
            reasons.append("insufficient_alternatives")
    review = dict(
        schema="farmland.review.v2",
        capacity_lower_m3_per_year=str(capacity) if capacity is not None else None,
        context=context.model_dump(mode="json") if context else None,
        knowledge_terms=terms.model_dump(mode="json") if terms else None,
        owner_verification_required=True,
        synthetic=observation.synthetic if observation else None,
        horizon_years=scenario.horizon_years,
        production_accepted=False,
        at=at.isoformat(),
        handover=receipt,
        evidence=observation.model_dump(mode="json") if observation else None,
        scope=current.model_dump(),
        knowledge=knowledge,
        options=options,
        reasons=reasons,
        status="refer" if reasons else "compare_only",
        direct_execution_permitted=False,
    )
    return dict(review, review_digest=canonical_digest(review))
