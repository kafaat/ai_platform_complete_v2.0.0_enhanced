"""Quantity and lineage rules for one nursery batch.

The command owner supplies the authenticated actor, UTC clock and locked, tenant-scoped
state. It verifies source stock, field/season ownership and current inspection evidence.
Each command has exactly one disposition for each unit at its stage. Selling or gifting
a seedling is a financial disposition, independent from its later survival in a field.
"""

from __future__ import annotations

from datetime import UTC, date, datetime
from typing import Annotated, Literal
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from shared.agronomy.numeric_validation import FiniteNumericInput

# Same thresholds as the platform seed source screen. A positive result alone
# never supplies a certificate, an inventory receipt, or permission to ship.
MIN_PURITY_PCT = 95
MIN_GERMINATION_PCT = 70


def seed_grade_passes(purity_pct: float | None, germination_pct: float | None) -> bool:
    """Check declared grade percentages. The certificate is evaluated separately."""
    return (
        type(purity_pct) in (float, int)
        and MIN_PURITY_PCT <= purity_pct <= 100
        and type(germination_pct) in (float, int)
        and MIN_GERMINATION_PCT <= germination_pct <= 100
    )


Ref = Annotated[str, Field(min_length=1, max_length=160, pattern=r"^[^\x00-\x1f\x7f]+$")]
Count = Annotated[int, Field(ge=0, le=1_000_000_000)]
PositiveCount = Annotated[int, Field(gt=0, le=1_000_000_000)]


class Evidence(FiniteNumericInput):
    model_config = ConfigDict(strict=True, str_strip_whitespace=True, extra="forbid")
    evidence_ref: Ref


class Sow(Evidence):
    inventory_batch_id: Ref
    crop_id: Ref
    variety_id: Ref
    quantity: PositiveCount
    certificate_ref: Ref
    certificate_expiry: str = Field(pattern=r"^\d{4}-\d{2}-\d{2}$")
    purity_pct: float = Field(ge=0, le=100)
    germination_pct: float = Field(ge=0, le=100)

    @field_validator("certificate_expiry")
    @classmethod
    def valid_day(cls, value: str) -> str:
        return date.fromisoformat(value).isoformat()


def local_day(state: dict, moment: datetime) -> date:
    """The farm's calendar day, as a planting activity records it.

    The owner sets ``timezone`` from the farm. A farm without a usable zone keeps the UTC day.
    """
    try:
        zone = ZoneInfo(state.get("timezone") or "UTC")
    except (ValueError, KeyError, OSError):
        zone = UTC
    return moment.astimezone(zone).date()


def _observed_at(raw: str | None, at: datetime) -> datetime:
    if raw is None:
        return at
    try:
        when = datetime.fromisoformat(raw)
        if when.utcoffset() is None or when > at:
            raise ValueError("invalid_observation_time")
        return when.astimezone(UTC)
    except OverflowError as exc:
        raise ValueError("invalid_observation_time") from exc


class Germinate(Evidence):
    quantity: Count
    uniform: Count
    observed_at: Ref | None = None
    method: Literal["full_count", "tray_count"] = "full_count"
    sample_size: PositiveCount | None = None
    supersedes_ref: Ref | None = None


class Loss(Evidence):
    quantity: PositiveCount
    reason: Literal[
        "abnormal", "mortality", "disease", "pests", "damage", "aged", "unsold", "other"
    ]


class Release(Evidence):
    quantity: PositiveCount


class ClearHold(Evidence):
    """Reinspection after shipment. Grants no new dispatch quantity."""


class Hold(Evidence):
    reason: Ref


class WithdrawSeedCertificate(Evidence):
    certificate_ref: Ref
    reason: Ref


class Box(FiniteNumericInput):
    model_config = ConfigDict(strict=True, str_strip_whitespace=True, extra="forbid")
    box_id: Ref
    tray_ids: list[Ref] = Field(min_length=1)
    quantity: PositiveCount
    destination: Ref


class Dispatch(Evidence):
    quantity: PositiveCount
    shipment_id: Ref
    vehicle_ref: Ref
    boxes: list[Box] | None = Field(default=None, min_length=1)

    @model_validator(mode="after")
    def manifest(self):
        if self.boxes:
            trays = [tray for box in self.boxes for tray in box.tray_ids]
            if len({b.box_id for b in self.boxes}) != len(self.boxes) or len(trays) != len(
                set(trays)
            ):
                raise ValueError("duplicate_box_or_tray")
            if sum(b.quantity for b in self.boxes) != self.quantity:
                raise ValueError("manifest_quantity_mismatch")
        return self


class Receive(Evidence):
    shipment_id: Ref
    quantity: Count  # Accepted now. The rest stays in transit until explicitly resolved.
    rejected: Count = 0
    damaged: Count | None = None
    returned: Count | None = None
    rejection_reason: Ref | None = None
    # The day the plants arrived, when the receipt is typed later.
    arrived_on: str | None = Field(default=None, pattern=r"^\d{4}-\d{2}-\d{2}$")

    @field_validator("arrived_on")
    @classmethod
    def valid_arrival(cls, value):
        return value and date.fromisoformat(value).isoformat()

    @model_validator(mode="after")
    def check_rejection(self):
        if self.damaged is not None or self.returned is not None:
            if (
                self.damaged is None
                or self.returned is None
                or self.damaged + self.returned != self.rejected
            ):
                raise ValueError("rejection_breakdown_mismatch")
        if not (self.quantity or self.rejected):
            raise ValueError("empty_receipt")
        if bool(self.rejected) != bool(self.rejection_reason):
            raise ValueError("rejection_reason_mismatch")
        return self


class ResolveRejection(Evidence):
    """Settle an entire receipt. Only re-inspected survivors return to live stock."""

    shipment_id: Ref
    receipt_ref: Ref
    restocked: Count
    discarded: Count
    reason: Ref


class Transplant(Evidence):
    shipment_id: Ref
    planting_id: Ref
    field_id: Ref
    season_id: Ref
    quantity: PositiveCount
    replacement_for: Ref | None = None
    census_window_days: PositiveCount | None = None


class ReconcilePlanting(Evidence):
    """Adopt the corrected record of a planting. Its owner supplies the count and the day."""

    planting_id: Ref


class Census(Evidence):
    planting_id: Ref
    supersedes_ref: Ref | None = None
    quantity: Count  # Observed living plants, zero is a measured result.
    method: Literal["full_count", "sample"] = "full_count"
    observed_at: Ref | None = None
    missing: Count = 0
    dead: Count | None = None


COMMANDS: dict[str, type[BaseModel]] = {
    "sow": Sow,
    "germinate": Germinate,
    "loss": Loss,
    "hold": Hold,
    "clear_hold": ClearHold,
    "withdraw_seed_certificate": WithdrawSeedCertificate,
    "release": Release,
    "dispatch": Dispatch,
    "receive": Receive,
    "resolve_rejection": ResolveRejection,
    "transplant": Transplant,
    "reconcile_planting": ReconcilePlanting,
    "census": Census,
}


def _sow(state: dict, body: Sow, actor: str, at: datetime) -> None:
    if "seeded" in state:
        raise ValueError("batch_already_sown")
    if not seed_grade_passes(body.purity_pct, body.germination_pct):
        raise ValueError("seed_grade_not_qualified")
    if date.fromisoformat(body.certificate_expiry) < local_day(state, at):
        raise ValueError("seed_certificate_expired")
    state.update(
        **body.model_dump(exclude={"quantity", "evidence_ref"}),
        seed_review_ref=body.evidence_ref,
        seed_certificate_withdrawal=None,
        sown_by=actor,
        sown_at=at.isoformat(),
        seeded=body.quantity,
        emerged=0,
        germinated_at=None,
        nonuniform=0,
        available=0,
        released=0,
        shipped=0,
        in_transit=0,
        accepted=0,
        rejected=0,
        rejection_loss=0,
        planted=0,
        established=None,
        field_lost=None,
        lost=0,
        losses={},
        shipments={},
        plantings={},
        hold=None,
    )


def _transplant(state: dict, body: Transplant, stamp: str) -> None:
    plantings = state["plantings"]
    if body.planting_id in plantings:
        raise ValueError("planting_id_reused")
    shipment = state["shipments"].get(body.shipment_id)
    if not shipment or body.quantity > shipment["accepted"] - shipment["planted"]:
        raise ValueError("planting_exceeds_accepted")
    if body.replacement_for:
        original = plantings.get(body.replacement_for)
        if not original or original["established"] is None:
            raise ValueError("replacement_requires_census")
        if original["field_id"] != body.field_id or original["season_id"] != body.season_id:
            raise ValueError("replacement_scope_mismatch")
        vacancies = original["quantity"] - original["established"] - original["replaced"]
        if body.quantity > vacancies:
            raise ValueError("replacement_exceeds_vacancies")
        original["replaced"] += body.quantity
    plantings[body.planting_id] = {
        **body.model_dump(),
        "planted_at": stamp,
        "replaced": 0,
        "census_history": {},
        "established": None,
    }
    shipment["planted"] += body.quantity
    state["planted"] += body.quantity
    state["established"] = state["field_lost"] = None


def _count_established(state: dict) -> None:
    """A batch has a survival only when every planting that stands has been counted."""
    counts = [row["established"] for row in state["plantings"].values() if not row.get("withdrawn")]
    state["established"] = state["field_lost"] = None
    if counts and None not in counts:
        state["established"] = sum(counts)
        state["field_lost"] = state["planted"] - state["established"]


def _reconcile_planting(
    state: dict, body: ReconcilePlanting, actor: str, at: datetime, record: dict | None
) -> None:
    """``record`` is what the field's own activity says now; None when it no longer stands."""
    planting = state["plantings"].get(body.planting_id)
    if not planting:
        raise ValueError("planting_unknown")
    now = record or {"quantity": 0, "performed_on": None, "activity_version": None}
    change = now["quantity"] - planting["quantity"]
    if not change and now["performed_on"] == planting.get("performed_on"):
        raise ValueError("planting_evidence_unchanged")
    counted = planting.get("census_ref") is not None and not planting.get("withdrawn")
    if counted and not change:
        # A moved day keeps the count only while the count still follows the planting in time.
        age = (
            local_day(state, datetime.fromisoformat(planting["census_at"]))
            - date.fromisoformat(now["performed_on"])
        ).days
        counted = age < 0 or age > (planting.get("census_window_days") or age)
        planting["census_age_days"] = age
    if (change or counted) and planting["replaced"]:
        raise ValueError("replacement_depends_on_planting")
    # Plants that replaced others give their places back, or take more of those still empty.
    original = state["plantings"].get(planting.get("replacement_for"))
    if original and change > 0:
        if original["established"] is None:
            raise ValueError("replacement_requires_census")
        if change > original["quantity"] - original["established"] - original["replaced"]:
            raise ValueError("replacement_exceeds_vacancies")
    shipment = state["shipments"][planting["shipment_id"]]
    if change > shipment["accepted"] - shipment["planted"]:
        raise ValueError("planting_exceeds_accepted")
    planting.setdefault("corrections", []).append(
        {
            "at": at.isoformat(),
            "by": actor,
            "ref": body.evidence_ref,
            "quantity": planting["quantity"],
            "performed_on": planting.get("performed_on"),
        }
    )
    if original:
        original["replaced"] += change
    shipment["planted"] += change
    state["planted"] += change
    planting.update(now, withdrawn=record is None)
    if counted or change:
        # The former count described another planting. A new one names it as superseded.
        planting.update(established=None, live=None, dead=None, missing=None, census_age_days=None)
    _count_established(state)


def _census(state: dict, body: Census, actor: str, at: datetime) -> None:
    planting = state["plantings"].get(body.planting_id)
    if planting and planting.get("withdrawn"):
        raise ValueError("planting_withdrawn")
    if not planting or at <= datetime.fromisoformat(planting["planted_at"]):
        raise ValueError("census_requires_earlier_planting")
    observed = _observed_at(body.observed_at, at)
    # Activity day comes from the owner's validated field record. Before that
    # binding, only the reducer's timestamp is available.
    planted_at = datetime.fromisoformat(planting["planted_at"])
    day = (
        date.fromisoformat(planting["performed_on"])
        if planting.get("performed_on")
        else local_day(state, planted_at)
    )
    seen = local_day(state, observed)
    if seen < day or (local_day(state, planted_at) == day and observed <= planted_at):
        raise ValueError("census_requires_earlier_planting")
    window = planting.get("census_window_days")
    if window and (seen - day).days > window:
        raise ValueError("outside_census_window")
    if planting.get("census_ref") and not body.supersedes_ref:
        raise ValueError("planting_already_surveyed")
    if body.supersedes_ref != planting.get("census_ref"):
        raise ValueError("census_supersession_mismatch")
    if body.evidence_ref in planting["census_history"]:
        raise ValueError("census_reference_reused")
    if body.quantity + body.missing > planting["quantity"]:
        raise ValueError("census_exceeds_planting")
    dead = planting["quantity"] - body.quantity - body.missing
    if body.dead is not None and body.dead != dead:
        raise ValueError("census_count_mismatch")
    if body.method == "sample" and not body.missing:
        raise ValueError("sample_requires_unobserved_count")
    if planting["replaced"] > dead or (
        planting["replaced"]
        and (
            body.missing
            or any(
                seen > date.fromisoformat(row["performed_on"])
                for row in state["plantings"].values()
                if row.get("replacement_for") == body.planting_id and row.get("performed_on")
            )
        )
    ):
        raise ValueError("census_conflicts_with_replacements")
    planting["census_history"][body.evidence_ref] = {
        "at": at.isoformat(),
        "by": actor,
        "quantity": body.quantity,
        "supersedes_ref": body.supersedes_ref,
        "method": body.method,
        "observed_at": observed.isoformat(),
        "dead": dead,
        "missing": body.missing,
    }
    planting.update(
        established=None if body.missing else body.quantity,
        census_at=observed.isoformat(),
        census_ref=body.evidence_ref,
        census_method=body.method,
        live=body.quantity,
        dead=dead,
        missing=body.missing,
        # Said beside the count: plants counted on their first day have not yet survived anything.
        census_age_days=(seen - day).days,
    )
    _count_established(state)


def trays_in_transit(state: dict) -> set[str]:
    """The entire manifest stays reserved until the receiver resolves every unit."""
    return {
        tray
        for shipment in state.get("shipments", {}).values()
        if shipment["quantity"] > shipment["accepted"] + shipment["rejected"]
        for box in shipment.get("boxes") or []
        for tray in box["tray_ids"]
    }


def apply(
    state: dict,
    kind: str,
    body: BaseModel,
    actor: str,
    at: datetime,
    record: dict | None = None,
) -> None:
    """Apply a validated event, preserving state on any business refusal.

    ``record`` is the field's own activity, for ``reconcile_planting`` alone.
    """
    if type(body) is not COMMANDS.get(kind):
        raise ValueError("wrong_lifecycle_command")
    if not isinstance(actor, str) or not actor.strip() or at.utcoffset() is None:
        raise ValueError("actor_and_aware_time_required")
    at = at.astimezone(UTC)
    if state.get("lifecycle_at") and at < datetime.fromisoformat(state["lifecycle_at"]):
        raise ValueError("out_of_order_event")
    if isinstance(body, ReconcilePlanting):
        if "seeded" not in state:
            raise ValueError("sow_first")
        _reconcile_planting(state, body, actor.strip(), at, record)
    else:
        _transition(state, body, actor.strip(), at)
    state["lifecycle_at"] = at.isoformat()


def _said_in_holds(state: dict, key: str) -> list[str]:
    """``by`` or ``ref`` of every hold not lifted yet, not of the latest alone."""
    hold = state["hold"] or {}
    return [row[key] for row in (*hold.get("earlier", []), hold) if row]


def _one_of(actor: str, *people: str | None) -> bool:
    """One person under two spellings of the same name is still one person."""
    return actor.casefold() in {person.casefold() for person in people if person}


def _transition(state: dict, body: BaseModel, actor: str, at: datetime) -> None:
    stamp = at.isoformat()
    if isinstance(body, Sow):
        _sow(state, body, actor, at)
        return
    if "seeded" not in state:
        raise ValueError("sow_first")
    if at < datetime.fromisoformat(state["sown_at"]):
        raise ValueError("event_before_sowing")
    if isinstance(body, WithdrawSeedCertificate):
        if body.certificate_ref != state["certificate_ref"]:
            raise ValueError("seed_certificate_mismatch")
        if state["seed_certificate_withdrawal"]:
            raise ValueError("seed_certificate_already_withdrawn")
        state["seed_certificate_withdrawal"] = {
            "certificate_ref": body.certificate_ref,
            "ref": body.evidence_ref,
            "reason": body.reason,
            "at": stamp,
            "by": actor,
        }
        state["released"] = 0
        return
    if state.get("economics", {}).get("closed") and not isinstance(body, (Transplant, Census)):
        raise ValueError("batch_closed")
    if isinstance(body, ClearHold):
        if not state.get("germinated_at"):
            raise ValueError("germination_required")
        hold = state["hold"]
        if not hold or state.get("seed_certificate_withdrawal"):
            raise ValueError("active_reviewable_hold_required")
        if _one_of(
            actor,
            state["sown_by"],
            state["germinated_by"],
            *_said_in_holds(state, "by"),
            state.get("last_loss_by"),
            *state.get("losses_by", []),
        ):
            raise ValueError("independent_review_required")
        if body.evidence_ref in (*_said_in_holds(state, "ref"), state.get("release_ref")):
            raise ValueError("new_inspection_required")
        state.update(
            hold=None, released=0, hold_review={"at": stamp, "by": actor, "ref": body.evidence_ref}
        )
        return
    if isinstance(body, Hold):
        hold = {"reason": body.reason, "at": stamp, "by": actor, "ref": body.evidence_ref}
        if earlier := state["hold"]:  # a second hold does not lift the first
            hold["earlier"] = [
                *earlier.get("earlier", []),
                {key: earlier[key] for key in ("reason", "at", "by", "ref")},
            ]
        state["hold"] = hold
        state["released"] = 0
        return
    if isinstance(body, Germinate):
        if state["germinated_at"] is not None and not body.supersedes_ref:
            raise ValueError("germination_already_recorded")
        if body.supersedes_ref != state.get("germination_ref"):
            raise ValueError("germination_supersession_mismatch")
        if body.supersedes_ref and any(
            state.get(key)
            for key in ("shipped", "last_loss_by", "hold", "hold_review", "release_ref")
        ):
            raise ValueError("germination_disposition_exists")
        if body.evidence_ref in state.get("germination_history", {}):
            raise ValueError("germination_reference_reused")
        if not body.uniform <= body.quantity <= state["seeded"]:
            raise ValueError("impossible_germination")
        if any(
            "annual_output" in line and not 0 < body.quantity <= line["annual_output"]
            for line in state.get("economics", {}).get("costs", [])
        ):
            raise ValueError("annual_output_inconsistent")
        if body.sample_size is not None and body.sample_size != state["seeded"]:
            raise ValueError("full_seed_count_required")
        observed = _observed_at(body.observed_at, at)
        sown = datetime.fromisoformat(state["sown_at"])
        if observed < sown:
            raise ValueError("germination_before_sowing")
        state.setdefault("germination_history", {})[body.evidence_ref] = {
            **body.model_dump(),
            "observed_at": observed.isoformat(),
            "sample_size": state["seeded"],
            "age_days": (observed - sown).days,
            "at": stamp,
            "by": actor,
        }
        state["germination_ref"] = body.evidence_ref
        state["germinated_at"] = observed.isoformat()
        state["germinated_by"] = actor
        state["emerged"] = state["available"] = body.quantity
        state["uniform"] = body.uniform
        state["nonuniform"] = body.quantity - body.uniform
        state["lost"] = state["losses"]["ungerminated"] = state["seeded"] - body.quantity
        return
    if state["germinated_at"] is None or at < datetime.fromisoformat(state["germinated_at"]):
        raise ValueError("germination_required")

    if isinstance(body, Loss):
        abnormal = body.reason == "abnormal"
        limit = state["nonuniform"] if abnormal else state["available"] - state["nonuniform"]
        if body.quantity > limit:
            raise ValueError("loss_exceeds_stock")
        if abnormal:
            state["nonuniform"] -= body.quantity
        state["available"] -= body.quantity
        state["lost"] += body.quantity
        state["losses"][body.reason] = state["losses"].get(body.reason, 0) + body.quantity
        state["released"] = 0
        others = [p for p in state.get("losses_by", []) if not _one_of(actor, p)]
        state["losses_by"] = [*others, actor]
        state["last_loss_by"] = actor
    elif isinstance(body, (Release, Dispatch)):
        if state["seed_certificate_withdrawal"]:
            raise ValueError("seed_certificate_withdrawn")
        if date.fromisoformat(state["certificate_expiry"]) < local_day(state, at):
            raise ValueError("seed_certificate_expired")
        if state["nonuniform"]:
            raise ValueError("nonuniform_disposition_required")
        if body.quantity > state["available"]:
            raise ValueError("quantity_exceeds_available")
        if isinstance(body, Release):
            if _one_of(
                actor,
                state["sown_by"],
                state["germinated_by"],
                state.get("last_loss_by"),
                *state.get("losses_by", []),
                *_said_in_holds(state, "by"),
            ):
                raise ValueError("independent_review_required")
            if body.evidence_ref in (
                state.get("release_ref"),
                *_said_in_holds(state, "ref"),
                state.get("hold_review", {}).get("ref"),
            ):
                raise ValueError("new_inspection_required")
            state.update(
                released=body.quantity,
                released_at=stamp,
                released_by=actor,
                release_ref=body.evidence_ref,
                hold=None,
                losses_by=[],  # reviewed by this release; ``last_loss_by`` still stays out
            )
        else:
            if state["hold"] or body.quantity > state["released"]:
                raise ValueError("release_required")
            if body.shipment_id in state["shipments"]:
                raise ValueError("shipment_id_reused")
            reserved = trays_in_transit(state)
            for box in body.boxes or []:
                if reserved.intersection(box.tray_ids):
                    raise ValueError("tray_in_transit")
                capacities = []
                for tray_id in box.tray_ids:
                    tray = state.get("trays", {}).get(tray_id, {})
                    if tray.get("status") != "active" or tray.get("batch_id") != state.get(
                        "batch_id"
                    ):
                        raise ValueError("manifest_tray_not_active")
                    capacities.append(tray.get("capacity_cells"))
                if None not in capacities and sum(capacities) < box.quantity:
                    raise ValueError("manifest_exceeds_tray_capacity")
            state["shipments"][body.shipment_id] = {
                **body.model_dump(),
                "dispatched_at": stamp,
                "release_ref": state["release_ref"],
                "accepted": 0,
                "rejected": 0,
                "planted": 0,
                "receipts": {},
            }
            state["available"] -= body.quantity
            state["released"] -= body.quantity
            state["shipped"] += body.quantity
            state["in_transit"] += body.quantity
    elif isinstance(body, Receive):
        shipment = state["shipments"].get(body.shipment_id)
        if not shipment or at < datetime.fromisoformat(shipment["dispatched_at"]):
            raise ValueError("shipment_required")
        if body.evidence_ref in shipment["receipts"]:
            raise ValueError("duplicate_receipt")
        left = local_day(state, datetime.fromisoformat(shipment["dispatched_at"]))
        arrived = date.fromisoformat(body.arrived_on) if body.arrived_on else local_day(state, at)
        if not left <= arrived <= local_day(state, at):
            raise ValueError("invalid_arrival_day")
        resolved = body.quantity + body.rejected
        if resolved > shipment["quantity"] - shipment["accepted"] - shipment["rejected"]:
            raise ValueError("receipt_exceeds_pending")
        shipment["receipts"][body.evidence_ref] = {
            "accepted": body.quantity,
            "rejected": body.rejected,
            "reason": body.rejection_reason,
            "damaged": body.damaged,
            "returned": body.returned,
            "arrived_on": arrived.isoformat(),
            "at": stamp,
            "by": actor,
        }
        shipment["accepted"] += body.quantity
        shipment["rejected"] += body.rejected
        state["in_transit"] -= resolved
        state["accepted"] += body.quantity
        state["rejected"] += body.rejected
    elif isinstance(body, ResolveRejection):
        shipment = state["shipments"].get(body.shipment_id)
        receipt = shipment and shipment["receipts"].get(body.receipt_ref)
        if not receipt or not receipt["rejected"] or receipt.get("resolution"):
            raise ValueError("unresolved_rejection_required")
        if actor.casefold() == receipt["by"].casefold() or body.evidence_ref == body.receipt_ref:
            raise ValueError("independent_review_required")
        if body.restocked + body.discarded != receipt["rejected"]:
            raise ValueError("rejection_resolution_mismatch")
        if body.restocked > (
            receipt["returned"] if receipt["returned"] is not None else receipt["rejected"]
        ):
            raise ValueError("restock_exceeds_returns")
        receipt["resolution"] = {**body.model_dump(), "at": stamp, "by": actor}
        # Shipment quantities remain historical. Batch quantities are net of returns.
        state["shipped"] -= body.restocked
        state["rejected"] -= body.restocked
        state["available"] += body.restocked
        state["rejection_loss"] += body.discarded
        state["released"] = 0
    elif isinstance(body, Transplant):
        _transplant(state, body, stamp)
    elif isinstance(body, Census):
        _census(state, body, actor, at)


def validate_planting_dates(state: dict, shipment_id: str, today: date) -> None:
    """Check all cutoffs, including previously filed, later plantings after a backfill."""
    for row in state["plantings"].values():
        if (
            row["shipment_id"] != shipment_id
            or not row.get("replacement_for")
            or row.get("withdrawn")
        ):
            continue
        parent = state["plantings"][row["replacement_for"]]
        if date.fromisoformat(row["performed_on"]) < local_day(
            state, datetime.fromisoformat(parent["census_at"])
        ):
            raise ValueError("replacement_before_census")
    receipts = state["shipments"][shipment_id]["receipts"].values()
    events = [(date.fromisoformat(r["arrived_on"]), 0, r["accepted"]) for r in receipts]
    events.extend(
        (date.fromisoformat(p["performed_on"]), 1, -p["quantity"])
        for p in state["plantings"].values()
        if p["shipment_id"] == shipment_id and not p.get("withdrawn")
    )
    balance = 0
    for day, _, change in sorted(events):
        balance += change
        if day > today or balance < 0:
            raise ValueError("planting_date_mismatch")
