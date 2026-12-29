"""J05-C02 over HTTP. Database setup, access and fixtures belong to test_nursery_live_pg."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import uuid4

from test_nursery_measurements import ready_commands

ROUTE = "/api/v1/farm-ledger/operations"
SCOPE = {"farm_id": "farm1", "nursery_batch_id": "B1"}


async def journey(client) -> dict:
    """One traced 1,000-seed batch, two partial shipments and two field censuses."""
    revision = 0

    async def read():
        result = await client.get(ROUTE, params=SCOPE, headers={"X-Actor": "operator"})
        assert result.status_code == 200, result.text
        snapshot = result.json()
        assert snapshot["revision"] == revision
        assert snapshot["state"]["batch_id"] == SCOPE["nursery_batch_id"]
        return snapshot

    def request(kind, body, actor="operator", expected=None):
        return {
            "headers": {"X-Actor": actor, "Idempotency-Key": str(uuid4())},
            "json": {
                **SCOPE,
                "kind": kind,
                "body": body,
                "expected_revision": revision if expected is None else expected,
            },
        }

    async def post(kind, body, actor="operator"):
        nonlocal revision
        data = request(kind, body, actor)
        result = await client.post(ROUTE, **data)
        assert result.status_code == 201, (kind, result.text)
        revision += 1
        assert result.json()["revision"] == revision
        assert result.json()["batch_id"] == SCOPE["nursery_batch_id"]
        return data

    sow = await post(
        "sow",
        {
            "quantity": 1000,
            "inventory_batch_id": "bat-seed",
            "crop_id": "tomato",
            "variety_id": "fixture",
            "certificate_ref": "cert-A",
            "certificate_expiry": (datetime.now(UTC).date() + timedelta(days=30)).isoformat(),
            "purity_pct": 99,
            "germination_pct": 90,
            "evidence_ref": "seed-audit",
        },
    )
    replay = await client.post(ROUTE, **sow)
    assert replay.status_code == 201 and replay.json()["revision"] == 1
    assert (await read())["state"]["seeded"] == 1000
    await post("germinate", {"quantity": 900, "uniform": 850, "evidence_ref": "bench-count"})
    loss = {"quantity": 50, "reason": "abnormal", "evidence_ref": "culled"}
    stale = await client.post(ROUTE, **request("loss", loss, expected=revision - 1))
    assert stale.status_code == 409, stale.text
    await post("loss", loss)
    await post("loss", {"quantity": 50, "reason": "mortality", "evidence_ref": "dead"})
    snapshot = await read()
    assert snapshot["state"]["available"] == 800
    assert snapshot["state"]["losses"] == {"ungerminated": 100, "abnormal": 50, "mortality": 50}
    assert snapshot["advice"]["status"] == "abstain"
    for kind, body, actor in ready_commands(lambda: datetime.now(UTC)):
        await post(kind, body, actor)
    await post("release", {"quantity": 800, "evidence_ref": "qc1"}, "reviewer")
    for shipment, qty in (("A", 450), ("B", 350)):
        await post(
            "dispatch",
            {
                "shipment_id": shipment,
                "vehicle_ref": f"vehicle-{shipment}",
                "evidence_ref": f"pack-{shipment}",
                "quantity": qty,
            },
        )

    # Either receipt could fit the truck. Only the writer with the current
    # revision can consume units. A replay of that winner must remain a no-op.
    attempts = [
        request("receive", {"quantity": 200, "shipment_id": "A", "evidence_ref": f"first-{i}"})
        for i in range(2)
    ]
    replies = await asyncio.gather(*(client.post(ROUTE, **data) for data in attempts))
    assert sorted(result.status_code for result in replies) == [201, 409], [r.text for r in replies]
    winner = next(i for i, result in enumerate(replies) if result.status_code == 201)
    revision += 1
    first_revision = revision
    assert replies[winner].json()["revision"] == first_revision
    snapshot = await read()
    assert snapshot["state"]["accepted"] == 200
    assert snapshot["state"]["in_transit"] == 600
    for shipment, qty in (("A", 240), ("B", 340)):
        await post(
            "receive",
            {
                "quantity": qty,
                "shipment_id": shipment,
                "rejected": 10,
                "rejection_reason": "damage",
                "evidence_ref": f"final-{shipment}",
            },
        )
    replay = await client.post(ROUTE, **attempts[winner])
    assert replay.status_code == 201 and replay.json()["revision"] == first_revision
    state = (await read())["state"]
    assert state["available"] == state["in_transit"] == 0
    assert (state["shipped"], state["accepted"], state["rejected"]) == (800, 780, 20)
    assert [state["shipments"][x]["accepted"] for x in ("A", "B")] == [440, 340]

    await post(
        "cost", {"source_ref": "cost-B1", "category": "seed", "amount": "74000", "currency": "YER"}
    )
    for field, qty in (("f1", 440), ("f2", 340)):
        await post("transfer", {"source_ref": f"transfer-{field}", "quantity": qty})
    premature = await client.post(ROUTE, **request("close", {"costs_confirmed": True}))
    assert (
        premature.status_code == 409
        and premature.json()["detail"] == "rejection_disposition_pending"
    )
    for shipment in ("A", "B"):
        resolution = {
            "shipment_id": shipment,
            "receipt_ref": f"final-{shipment}",
            "restocked": 0,
            "discarded": 10,
            "reason": "confirmed_damage",
            "evidence_ref": f"disposal-{shipment}",
        }
        refused = await client.post(ROUTE, **request("resolve_rejection", resolution))
        assert refused.status_code == 409
        await post("resolve_rejection", resolution, "reviewer")
    await post("close", {"costs_confirmed": True}, "reviewer")
    assert (await read())["metrics"]["cost_per_established"] is None
    for i, (shipment, quantity) in enumerate((("A", 440), ("B", 340)), 1):
        transfer = {
            "shipment_id": shipment,
            "planting_id": f"P{i}",
            "field_id": f"f{i}",
            "season_id": f"s{i}",
            "quantity": quantity,
            "evidence_ref": f"act{i}",
        }
        if i == 2:
            bad = await client.post(ROUTE, **request("transplant", {**transfer, "quantity": 780}))
            assert bad.status_code in {409, 422}, bad.text
            assert (await read())["state"]["planted"] == 440
        await post("transplant", transfer)
    await post("census", {"planting_id": "P1", "quantity": 420, "evidence_ref": "count1"})
    partial = await read()
    assert partial["state"]["established"] is None
    assert partial["metrics"]["cost_per_established"] is None
    await post("census", {"planting_id": "P2", "quantity": 320, "evidence_ref": "count2"})
    final = await read()
    state, metrics = final["state"], final["metrics"]
    assert (state["planted"], state["established"], state["field_lost"]) == (780, 740, 40)
    assert (
        state["seeded"]
        == state["lost"] + state["rejected"] + state["established"] + state["field_lost"]
    )
    assert metrics["closed"] and metrics["transferred"] == 780 and metrics["sold"] == 0
    assert metrics["currency"] == "YER" and Decimal(metrics["total_cost"]) == 74000
    assert metrics["cost_per_sold"] is None
    assert Decimal(metrics["cost_per_established"]) == 100
    assert not final["advice"]["actionable"]
    return final
