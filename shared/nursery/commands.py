"""What a nursery command is, and the farm-wide rules read from the batches' events.

No database here. The ledger owner (``api.farm_ledger_amounts``) reads the rows, holds the locks
and supplies the actor, the clock and the field's own records.
"""

from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field

from shared.nursery import economics, lifecycle, measurements

OWNERS = {
    name: module for module in (lifecycle, measurements, economics) for name in module.COMMANDS
}
# Signed by a person who may approve, never by the person whose work is examined.
REVIEW = frozenset(
    {
        "resolve_rejection",
        "clear_hold",
        "release",
        "approve_calibration",
        "revoke_calibration",
        "withdraw_seed_certificate",
    }
)
FINANCE = frozenset(economics.COMMANDS)
IN_THE_FIELD = frozenset({"transplant", "census", "reconcile_planting"})
# A seed lot can supply several farms: these take its lock, so a withdrawal is seen by all.
ON_THE_LOT = frozenset(
    {
        "withdraw_seed_certificate",
        "sow",
        "release",
        "clear_hold",
        "dispatch",
        "sale",
        "free",
        "transfer",
        "close",
        "transplant",
    }
)


class NurseryCommand(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)

    farm_id: str = Field(min_length=1, max_length=50, pattern=r"^[^\x00-\x1f\x7f]+$")
    nursery_batch_id: str = Field(min_length=1, max_length=80, pattern=r"^[A-Za-z0-9._:-]+$")
    expected_revision: int = Field(ge=0, le=2**63 - 2)
    kind: str = Field(min_length=1, max_length=40)
    body: dict


def farm_defects(rows, state: dict) -> bool:
    """Whether damage reported anywhere on the farm still stands in this batch's way.

    ``rows`` has the last damage and repair of each task **as each batch reported them**: a
    repair answers only the report of its own batch, since two batches may name two doors. After
    the repair this batch needs its own check, and damage voids any earlier release.
    """
    stands = False
    for row in rows:
        damaged, repaired = row["damaged"], row["repaired"]
        if not damaged:
            continue
        done = state.get("maintenance", {}).get(row["task"], {}).get("complete")
        if (
            not repaired
            or repaired <= damaged
            or not done
            or datetime.fromisoformat(done["at"]) <= repaired
        ):
            stands = True
        if state.get("released_at") and datetime.fromisoformat(state["released_at"]) <= damaged:
            state["released"] = 0
    return stands


def independent(state: dict, actor: str) -> bool:
    """The reviewer did none of the checks, readings or tray work under review."""
    checks = [row["complete"] for row in state["maintenance"].values()]
    checks.extend(state["measurements"].values())
    checks.extend(state.get("lux_by_location", {}).values())
    checks.extend(t["tray_use"] for t in state["trays"].values() if t["status"] == "active")
    return all(row["actor"].casefold() != actor.casefold() for row in checks)


def same_planting(planting: dict, record: dict | None) -> bool:
    """A corrected cost or note leaves the planting as it was; a count or a day does not."""
    if record is None:
        return bool(planting.get("withdrawn"))
    return (record["quantity"], record["performed_on"]) == (
        planting["quantity"],
        planting["performed_on"],
    )
