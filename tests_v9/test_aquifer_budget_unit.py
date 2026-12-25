"""Pure contracts of the shared-aquifer budget seam (no database).

The live behaviour is certified by ``test_aquifer_budget_live_pg.py``; these cases pin the
kernel and module contracts that the live suite relies on, so a unit run sees them break.
"""

from __future__ import annotations

import sys
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from uuid import uuid4

import pytest

pytestmark = pytest.mark.unit

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "services" / "sahool-platform"))

from api import irrigation_capacity_reservation as kernel  # noqa: E402
from api import irrigation_source_binding as budget  # noqa: E402

START = datetime(2026, 12, 1, tzinfo=UTC)
HOUR = timedelta(hours=1)


def _period(available: str = "2500", shared: str | None = "synthetic:aquifer"):
    return kernel.PeriodVolumeBudget(
        START, START + 24 * HOUR, Decimal(available), "aquifer-budget:test", shared
    )


def test_shared_budget_charges_the_shared_set_and_keeps_peak_on_the_node() -> None:
    other_well = [kernel.ReservationWindow(START, START + HOUR, Decimal("1500"))]
    admission = kernel.evaluate_admission(
        policy=kernel.ResourcePolicy.SHARED_CAPACITY,
        existing=[],
        requested_start=START + 2 * HOUR,
        requested_end=START + 3 * HOUR,
        requested_flow_m3h=Decimal("1500"),
        derated_capacity_m3h=Decimal("2000"),
        period_volume_budget=_period(),
        period_existing=other_well,
    )
    assert admission.blocking_code == "PERIOD_VOLUME_EXCEEDED"
    assert admission.peak_existing_flow_m3h == 0
    # Without a separate shared set the node's own windows are charged, as before.
    alone = kernel.evaluate_admission(
        policy=kernel.ResourcePolicy.SHARED_CAPACITY,
        existing=[],
        requested_start=START + 2 * HOUR,
        requested_end=START + 3 * HOUR,
        requested_flow_m3h=Decimal("1500"),
        derated_capacity_m3h=Decimal("2000"),
        period_volume_budget=_period(),
    )
    assert alone.eligible


def _load(existing, flow, *, opening=None, capacity="400", available="100000"):
    return kernel.evaluate_admission(
        policy=kernel.ResourcePolicy.SHARED_CAPACITY,
        existing=existing,
        requested_start=START,
        requested_end=START + 20 * HOUR,
        requested_flow_m3h=Decimal(flow),
        derated_capacity_m3h=Decimal(capacity),
        period_volume_budget=_period(available, shared=None),
        opening_flow_m3h=None if opening is None else Decimal(opening),
    )


def test_the_load_is_the_open_valve_and_the_volume_is_the_average() -> None:
    """3750 m3 over 20 hours: 187.5 m3/h held, 240 through each open valve, a pump of 400."""
    run = kernel.ReservationWindow(START, START + 20 * HOUR, Decimal("187.5"), Decimal("240"))
    refused = _load([run], "187.5", opening="240")
    assert (refused.blocking_code, refused.peak_with_request_m3h) == (
        "CONCURRENT_LOAD_EXCEEDED",
        480,
    )
    assert _load([run], "187.5", opening="240", capacity="480").eligible
    # The other side alone is enough to see it: the run that is held, or the run that asks.
    assert _load([run], "160.1").blocking_code == "CONCURRENT_LOAD_EXCEEDED"
    assert _load([], "187.5", opening="400.1").blocking_code == "CONCURRENT_LOAD_EXCEEDED"
    # The quota counts the volumes: two runs are 7500 m3, not 9600.
    assert _load([run], "187.5", opening="240", capacity="480", available="7500").eligible
    short = _load([run], "187.5", opening="240", capacity="480", available="7499")
    assert short.blocking_code == "PERIOD_VOLUME_EXCEEDED"
    # A signed flow below the average never lowers the load, held or asked for.
    slow = kernel.ReservationWindow(START, START + 20 * HOUR, Decimal("187.5"), Decimal("1"))
    assert _load([slow], "1", capacity="188").blocking_code == "CONCURRENT_LOAD_EXCEEDED"
    assert (
        _load([], "187.5", opening="1", capacity="187").blocking_code == "CONCURRENT_LOAD_EXCEEDED"
    )


def test_an_exclusive_node_takes_one_run_whatever_its_flow() -> None:
    held = kernel.ReservationWindow(START, START + HOUR, Decimal("1"), Decimal("1"))
    said = kernel.evaluate_admission(
        policy=kernel.ResourcePolicy.EXCLUSIVE,
        existing=[held],
        requested_start=START,
        requested_end=START + HOUR,
        requested_flow_m3h=Decimal("1"),
        derated_capacity_m3h=Decimal("1000"),
        opening_flow_m3h=Decimal("1"),
    )
    assert not said.eligible


@pytest.mark.parametrize("shared", ["", "   ", 7])
def test_shared_resource_identity_must_be_named(shared) -> None:
    with pytest.raises(ValueError, match="^PERIOD_VOLUME_SHARED_RESOURCE_INVALID$"):
        _period(shared=shared)


def test_resolver_refuses_naive_or_empty_windows_before_any_database_call() -> None:
    naive = START.replace(tzinfo=None)
    with pytest.raises(ValueError, match="^AQUIFER_TIMESTAMP_UNZONED$"):
        budget.aquifer_period_budget_resolver(
            tenant_id=str(uuid4()),
            field_id="f",
            start=naive,
            end=naive + HOUR,
            expected_budget_digest="planned",
        )
    with pytest.raises(ValueError, match="^AQUIFER_WINDOW_INVALID$"):
        budget.aquifer_period_budget_resolver(
            tenant_id=str(uuid4()),
            field_id="f",
            start=START,
            end=START,
            expected_budget_digest="planned",
        )


def test_resolver_requires_the_planned_budget_digest() -> None:
    """Re-verification at reservation time is not optional: no plan digest, no resolver."""
    window = {"tenant_id": str(uuid4()), "field_id": "f", "start": START, "end": START + HOUR}
    with pytest.raises(TypeError, match="expected_budget_digest"):
        budget.aquifer_period_budget_resolver(**window)
    for missing in (None, "", "   "):
        with pytest.raises(ValueError, match="^AQUIFER_BUDGET_DIGEST_REQUIRED$"):
            budget.aquifer_period_budget_resolver(**window, expected_budget_digest=missing)


def test_aquifer_lock_key_is_tenant_scoped_and_distinct_from_node_keys() -> None:
    tenant = str(uuid4())
    key = budget.aquifer_lock_key(tenant, "synthetic:aquifer")
    assert key == budget.aquifer_lock_key(tenant, "synthetic:aquifer")
    assert key != budget.aquifer_lock_key(str(uuid4()), "synthetic:aquifer")
    assert key != budget.aquifer_lock_key(tenant, "synthetic:other")
    assert -(2**63) <= key < 2**63


def test_unsettled_volume_is_clipped_and_rounded_up() -> None:
    volume = budget._clipped_volume(
        START - HOUR, START + HOUR, Decimal("1"), START, START + timedelta(seconds=1)
    )
    assert budget._round_up(volume) == Decimal("0.000278")


@pytest.mark.parametrize(
    "ref", ["Synthetic:aquifer", " synthetic:aquifer", "synthetic:aquifer ", "aq uifer", ""]
)
def test_aquifer_lock_key_refuses_a_non_canonical_reference(ref) -> None:
    """A case or whitespace variant must not take a different lock for the same aquifer."""
    with pytest.raises(ValueError, match="^AQUIFER_SHARED_RESOURCE_NOT_CANONICAL$"):
        budget.aquifer_lock_key(str(uuid4()), ref)
