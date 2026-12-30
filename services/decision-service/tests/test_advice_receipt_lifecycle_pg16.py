"""A decision that cites advice is asked for its receipt again at every step (ADR-0055), on PG16.

The real functions as the restricted NOBYPASSRLS role of the 033 fixture, from the record to the
adapter's claim. Nothing here moves a valve.
"""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import migration_runner as runner
import persistence
import pytest
import pytest_asyncio
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from main import DecisionRecordIn, DispatchDecisionIn, derive_decision_id, derive_dispatch_id
from test_migration_033_pg16 import TENANT
from test_migration_033_pg16 import database as database

from shared import water_ledger_version as ledger_versions
from shared.ai import advice_audit_receipt as receipts

pytestmark = [pytest.mark.integration, pytest.mark.slow]

SIGN = "ADVICE_RECEIPT_SIGNING_PRIVATE_KEY"
VERIFY = "ADVICE_RECEIPT_VERIFY_PUBLIC_KEY"
PREVIOUS = "ADVICE_RECEIPT_VERIFY_PREVIOUS_PUBLIC_KEY"
MAX_AGE = "ADVICE_RECEIPT_MAX_AGE_SECONDS"
STEPS = ("review", "plan", "authorize", "request", "claim")
TABLES = (
    "decision_record",
    "decision_reviews",
    "decision_execution_plans",
    "decision_dispatch_authorizations",
    "decision_execution_requests",
    "decision_execution_delivery_attempts",
)


def _public(owner):
    return owner.public_key().public_bytes_raw().hex()


@pytest_asyncio.fixture
async def world(database, monkeypatch):
    assert (await runner.apply_migrations())["ok"]
    for name in (SIGN, PREVIOUS, MAX_AGE, "ADVICE_RECEIPT_SIGNATURE_REQUIRED"):
        monkeypatch.delenv(name, raising=False)
    owner = Ed25519PrivateKey.generate()
    monkeypatch.setenv(VERIFY, _public(owner))
    return World(database.admin, owner, monkeypatch)


class World:
    def __init__(self, admin, owner, monkeypatch):
        self.admin, self.owner, self.env = admin, owner, monkeypatch

    async def start(
        self,
        *,
        cites=True,
        age_s=300,
        valve=None,
        operation="irrigation",
        value=None,
        kind="irrigation",
        task="inspection",
    ):
        """A stored candidate, written as the platform writes it: stamped, then sealed."""
        tag = uuid4().hex
        self.valve = valve  # the command for one, or none: a person's task
        self.operation = operation if valve else task
        self.told = {}  # what a person's task names as a command
        self.zones = []
        self.advice = None  # the receipt after which the platform finds the field unchanged
        self.farm_until = None  # until when the farm lets it be acted on, by the platform's word
        body = {
            "decision_id": f"dec_{tag}",
            "stage": "candidate",
            "decision_type": kind,
            "field_id": "f-1",
            "created_by": "originator",
            "decision_value": {"candidate_lineage_id": f"lin_{tag}"} | (value or {}),
        }
        if cites:
            with self.env.context() as platform:
                platform.setenv(SIGN, self.owner.private_bytes_raw().hex())
                self.advice = advice = str(uuid4())
                body["decision_value"] |= {
                    "advice_receipt_id": advice,
                    "advice_audit_receipt": receipts.signed_stamp(
                        event_id=advice,
                        tenant_id=TENANT,
                        field_id="f-1",
                        payload_hash="a" * 64,
                        occurred_at=(datetime.now(UTC) - timedelta(seconds=age_s)).isoformat(),
                        advisory_validation_status="verified",
                    ),
                }
                body = receipts.seal_body(body, "decision_value")
        version = body["decision_value"].get(ledger_versions.KEY)
        self.plan_constraints = (
            {"max_irrigation_mm": version["figures"]["deficit_mm"]} if version else {}
        )
        self.decision, self.lineage = body["decision_id"], f"lin_{tag}"
        self.body = body
        stored = await persistence.persist_decision_record(
            tenant_id=TENANT, payload=DecisionRecordIn(**body), decision_id=self.decision
        )
        self.digest = stored["decision_value_digest"]
        return self

    async def step(self, name):
        same = {"tenant_id": TENANT, "decision_id": self.decision}
        bound = {**same, "candidate_lineage_id": self.lineage, "idempotency_key": uuid4().hex}
        if name == "review":
            out = await persistence.review_decision(
                **bound,
                action="approve",
                new_state="approved",
                reason="ok",
                reviewed_by="reviewer",
                policy_version="p1",
                decision_value_digest=self.digest,
            )
            self.review = out.get("review_id")
        elif name == "plan":
            out = await persistence.create_execution_plan(
                **bound,
                review_id=self.review,
                created_by="operator",
                payload=SimpleNamespace(
                    operation_type=self.operation,
                    planned_start=None,
                    planned_end=None,
                    target_zone_ids=self.zones,
                    required_resources=[{"device_id": "valve-1"}] if self.valve else [],
                    constraints=self.plan_constraints,
                    safety_conditions={},
                    weather_window_reference=None,
                ),
            )
            self.plan = out.get("execution_plan_id")
        elif name == "authorize":
            out = await persistence.authorize_dispatch(
                **bound,
                review_id=self.review,
                execution_plan_id=self.plan,
                authorized_by="operator",
                field_unchanged=self.advice,
                payload=SimpleNamespace(
                    expected_plan_state="planned",
                    policy_version="p1",
                    weather_snapshot_id="w1",
                    resource_snapshot_id="r1",
                    authorization_reason="ok",
                ),
            )
            self.authorization = out.get("dispatch_authorization_id")
        elif name == "request":
            target = (
                {
                    "target_type": "equipment",
                    "target_id": "valve-1",
                    "operation_type": self.operation,
                    "command_payload": {
                        "command": self.valve,
                        "payload": {"device_id": "valve-1", "field_id": "f-1"}
                        | ({"duration_sec": 60} if self.valve != "close" else {}),
                    },
                }
                if self.valve
                else {
                    "target_type": "task",
                    "target_id": "t-1",
                    "operation_type": self.operation,
                    "command_payload": self.told,
                }
            )
            out = await persistence.create_execution_request(
                tenant_id=TENANT,
                dispatch_authorization_id=self.authorization,
                requested_by="operator",
                payload=SimpleNamespace(
                    execution_plan_id=self.plan,
                    decision_id=self.decision,
                    idempotency_key=uuid4().hex,
                    **target,
                ),
                field_unchanged=self.advice,
                advice_valid_until=self.farm_until,
            )
            self.request = out.get("execution_request_id")
        else:
            out = await persistence.claim_execution_request(
                tenant_id=TENANT,
                execution_request_id=self.request,
                adapter_id="adapter",
                adapter_kind="equipment" if self.valve else "task",
                delivery_token="t" * 32,
            )
        return out

    async def until(self, stop):
        for name in STEPS[: STEPS.index(stop)]:
            assert (out := await self.step(name))["status"] == "ok", (name, out)

    async def rows(self):
        return {
            table: await self.admin.fetch(f"SELECT to_jsonb(t)::text FROM {table} t ORDER BY 1")
            for table in TABLES
        }


@pytest.mark.parametrize("name", STEPS)
async def test_advice_that_became_too_old_takes_no_further_step(world, name):
    await world.start()
    await world.until(name)
    before = await world.rows()
    world.env.setenv(MAX_AGE, "60")
    assert await world.step(name) == {"status": "conflict", "reason": "receipt_expired"}
    assert await world.rows() == before
    world.env.setenv(MAX_AGE, "3600")
    assert (out := await world.step(name))["status"] == "ok", out


@pytest.mark.parametrize("name", STEPS)
async def test_each_step_asks_for_the_age_of_the_stored_kind(world, name):
    """The stored decision is an irrigation; its limit holds, not a longer one for others."""
    await world.start(age_s=300, valve="open_valve")
    await world.until(name)
    before = await world.rows()
    world.env.setenv(MAX_AGE, "irrigation=60,soil=3600,other=7200")
    assert await world.step(name) == {"status": "conflict", "reason": "receipt_expired"}
    assert await world.rows() == before
    world.env.setenv(MAX_AGE, "irrigation=3600,soil=60,other=60")
    assert (out := await world.step(name))["status"] == "ok", out


_IRRIGATION_IS_SHORT = "irrigation=60,soil=1000,other=3600"


@pytest.mark.parametrize("name", STEPS[1:])
@pytest.mark.parametrize(
    ("kind", "work"),
    [
        ("recommendation", {"valve": "open_valve"}),
        ("soil_execution", {"valve": "open_valve"}),
        ("recommendation", {"task": " irrigation "}),
        # Names the policy does not know: the shortest limit, never the general one.
        ("recommendation", {"task": "manual_watering"}),
    ],
)
async def test_an_irrigation_under_another_decision_keeps_the_age_of_irrigation(
    world, name, kind, work
):
    await world.start(kind=kind, **work)
    await world.until(name)
    before = await world.rows()
    world.env.setenv(MAX_AGE, _IRRIGATION_IS_SHORT)
    assert await world.step(name) == {"status": "conflict", "reason": "receipt_expired"}
    assert await world.rows() == before


@pytest.mark.parametrize("name", ["authorize", "claim"])
async def test_a_stored_plan_that_names_nothing_has_the_shortest_age(world, name):
    """No such plan is made today, but the table takes a tab for a name: it is no general work.
    (A request that names a real operation is refused as another one's before its age is read.)"""
    await world.start(kind="recommendation", task="soil_sampling")
    await world.until(name)
    async with world.admin.transaction():
        await world.admin.execute("SET LOCAL session_replication_role = replica")
        assert (
            await world.admin.execute(
                "UPDATE decision_execution_plans SET operation_type = E'\\t' WHERE decision_id = $1",
                world.decision,
            )
            == "UPDATE 1"
        )
    before = await world.rows()
    world.env.setenv(MAX_AGE, "irrigation=60,soil=3600,other=3600")
    assert await world.step(name) == {"status": "conflict", "reason": "receipt_expired"}
    assert await world.rows() == before


@pytest.mark.parametrize("command", ["command", "cmd"])
@pytest.mark.parametrize("limit", ["irrigation=60,other=3600", "irrigation=3600,other=60"])
async def test_the_platforms_own_names_of_irrigation_have_its_age(world, command, limit):
    """``manual_irrigation`` and ``automatic_irrigation`` are no unknown operations."""
    await world.start(kind="irrigation" if limit.startswith("irrigation=3") else "recommendation")
    world.env.setenv(MAX_AGE, limit)

    def refusal(**work):
        out = persistence._stored_advice_refusal(world.body, tenant_id=TENANT, **work)
        return out and out["reason"]

    refused = None if limit.startswith("irrigation=3") else "receipt_expired"
    for name in ("manual_irrigation", "automatic_irrigation", " Manual_Irrigation "):
        assert refusal(plan_operation=name) == refused, name
    # What a person's task tells them to open is irrigation under either key.
    assert refusal(target_type="task", layers=[{command: "open_valve"}]) == refused
    assert refusal(target_type="task", layers=[{command: "close"}]) is None
    # Closing the valve of a fertigation is a close: no age of any advice holds it back.
    layers = [{command: "close", "operation_type": "fertigation"}]
    for target in ("equipment", "task"):
        assert refusal(target_type=target, layers=layers) is None, target


async def test_work_that_is_not_irrigation_keeps_its_own_age(world):
    world.env.setenv(MAX_AGE, _IRRIGATION_IS_SHORT)
    for kind, task in (("recommendation", "soil_sampling"), ("recommendation", "other")):
        await world.start(kind=kind, task=task)
        for name in STEPS:
            assert (out := await world.step(name))["status"] == "ok", (task, name, out)
    await world.start(kind="recommendation", task="soil_sampling", age_s=1100)
    await world.until("plan")
    assert (await world.step("plan"))["reason"] == "receipt_expired"


@pytest.mark.parametrize("name", ["request", "claim"])
async def test_a_command_that_opens_water_is_an_irrigation_whatever_its_plan_is_called(world, name):
    await world.start(kind="recommendation", valve="open_valve", operation="soil_leaching")
    await world.until(name)
    world.env.setenv(MAX_AGE, _IRRIGATION_IS_SHORT)
    assert (await world.step(name))["reason"] == "receipt_expired"


@pytest.mark.parametrize("name", STEPS)
async def test_fertigation_has_the_shorter_age_of_water_and_soil(world, name):
    """30 hours old: the same advice still serves work on the soil, and no fertigation."""
    old, limits = 30 * 3600, "irrigation=86400,soil=172800"
    for kind, passes in ((" Fertigation ", False), ("soil_execution", True)):
        world.env.delenv(MAX_AGE, raising=False)
        await world.start(kind=kind, task=kind.strip().lower(), age_s=old)
        await world.until(name)
        before = await world.rows()
        world.env.setenv(MAX_AGE, limits)
        out = await world.step(name)
        if passes:
            assert out["status"] == "ok", out
        else:
            assert out == {"status": "conflict", "reason": "receipt_expired"}
            assert await world.rows() == before


@pytest.mark.parametrize("name", ["request", "claim"])
@pytest.mark.parametrize(
    "told",
    [
        {"command": " Fertigation "},
        {"cmd": "fertigation_start"},
        {"command": "open_valve", "payload": {"operation_type": "fertigation"}},
        {"action_type": "FERTIGATION"},
        {"action": "fertigation"},
        {"command": "close", "action": "fertigation"},
        {"steps": [{"command": "fertigation"}]},
    ],
)
async def test_an_irrigation_whose_command_is_fertigation_has_the_age_of_soil_too(
    world, name, told
):
    limits = "irrigation=172800,soil=86400"
    for told_now, passes in ((told, False), ({"command": "open_valve"}, True)):
        world.env.delenv(MAX_AGE, raising=False)
        await world.start(task="irrigation", age_s=30 * 3600)
        world.told = told_now
        await world.until(name)
        world.env.setenv(MAX_AGE, limits)
        out = await world.step(name)
        assert (out["status"] == "ok") is passes, out
        assert passes or out["reason"] == "receipt_expired"


async def test_a_stop_waits_no_less_than_its_decision_allows(world):
    """A plan to stop is no irrigation, and its name is unknown to the policy: neither may hold it."""
    world.env.setenv(MAX_AGE, _IRRIGATION_IS_SHORT)
    await world.start(kind="recommendation", valve="close", operation="stop_irrigation")
    for name in STEPS:
        assert (out := await world.step(name))["status"] == "ok", (name, out)


@pytest.mark.parametrize(("command", "ok"), [("close", True), ("open", False)])
async def test_a_task_is_an_irrigation_when_it_tells_a_person_to_open(world, command, ok):
    await world.start(kind="recommendation", task="soil_sampling")
    await world.until("request")
    world.told = {"command": command}
    world.env.setenv(MAX_AGE, _IRRIGATION_IS_SHORT)
    assert ((await world.step("request"))["status"] == "ok") is ok


@pytest.mark.parametrize("valve", [None, "open_valve"])
async def test_what_cites_advice_waits_for_the_word_on_its_field(world, valve):
    """The platform sees the field; this service asks it, and says which receipt it is about."""
    await world.start(valve=valve)
    await world.until("request")
    receipt, before = world.advice, await world.rows()
    for word in (None, str(uuid4())):
        world.advice = word
        out = await world.step("request")
        assert (out["status"], out["reason"]) == ("conflict", receipts.FIELD_UNCHECKED)
        question = out["question"]
        assert (question["receipt_id"], question["field_id"]) == (receipt, "f-1")
        # The farm may limit the age of advice for this work (ADR-0064): the work is named.
        # Without a valve it is an inspection by its own word, of an irrigation decision.
        named = "operation_type" if valve else "decision_type"
        assert {named: "irrigation"} in question["operations"]
    assert await world.rows() == before
    world.advice = receipt
    assert (await world.step("request"))["status"] == "ok"


@pytest.mark.parametrize("valve", [None, "open_valve"])
async def test_a_second_request_is_told_of_the_first_and_not_of_the_field(world, valve):
    """Nothing new can come of it, so nobody is asked and no refusal blames the field."""
    await world.start(valve=valve)
    await world.until("claim")
    world.advice, before = None, await world.rows()
    out = await world.step("request")
    assert (out["status"], out["reason"]) == ("conflict", "execution_request_already_exists"), out
    assert "question" not in out and await world.rows() == before


async def _check(world):
    state = await persistence.get_execution_plan_state(
        tenant_id=TENANT, execution_plan_id=world.plan
    )
    return state["advice_check"]


@pytest.mark.parametrize("valve", [None, "open_valve"])
async def test_the_plan_says_what_a_manual_run_must_have_answered(world, valve):
    """No execution request is made for a manual run: only its plan can say that advice is behind it."""
    await world.start(valve=valve)
    await world.until("authorize")
    check = await _check(world)
    assert check["refusal"] is None
    question = check["question"]
    assert (question["receipt_id"], question["field_id"]) == (world.advice, "f-1")
    # This plan is an inspection by its own word; the decision it came from is an irrigation.
    assert {"decision_type": "irrigation"} in question["operations"]
    world.env.setenv(MAX_AGE, "60")
    assert await _check(world) == {"refusal": "receipt_expired", "question": None}
    # The plan is read to stop and to settle too, so a verifier without its key fails no reading.
    world.env.delenv(MAX_AGE)
    world.env.delenv(VERIFY)
    assert await _check(world) == {"refusal": receipts.CHECK_UNAVAILABLE, "question": None}


@pytest.mark.parametrize(
    "asked_nothing", [{"cites": False}, {"valve": "close", "operation": "stop_irrigation"}]
)
async def test_the_plan_of_a_stop_or_without_advice_has_nothing_to_answer(world, asked_nothing):
    await world.start(**asked_nothing)
    await world.until("authorize")
    world.env.setenv(MAX_AGE, "60")
    assert await _check(world) == {"refusal": None, "question": None}


@pytest.mark.parametrize(
    "asked_nothing",
    [
        {"cites": False, "valve": "open_valve"},
        {"valve": "close"},
        {"valve": "close", "operation": "stop_irrigation"},
        {"task": "stop_irrigation"},
        # A task to stop that says more than that: water is still stopped in the field as it is now.
        {"task": "stop_irrigation", "told": {"instruction": "stop"}},
    ],
)
async def test_a_stop_and_what_cites_no_advice_are_asked_nothing(world, asked_nothing):
    told = asked_nothing.get("told", {})
    await world.start(**{key: value for key, value in asked_nothing.items() if key != "told"})
    world.told = told
    await world.until("request")
    world.advice = None
    assert (out := await world.step("request"))["status"] == "ok", out


@pytest.mark.parametrize("name", STEPS)
async def test_a_withdrawn_key_stops_what_it_signed(world, name):
    await world.start()
    await world.until(name)
    signer = world.owner
    world.env.setenv(VERIFY, _public(Ed25519PrivateKey.generate()))
    assert (await world.step(name))["reason"] == "receipt_signature_invalid"
    # While the change of keys lasts the key before it still verifies.
    world.env.setenv(PREVIOUS, _public(signer))
    assert (out := await world.step(name))["status"] == "ok", out


@pytest.mark.parametrize("name", STEPS)
async def test_a_verifier_without_its_key_gives_no_verdict(world, name):
    await world.start()
    await world.until(name)
    before = await world.rows()
    world.env.delenv(VERIFY)
    with pytest.raises(receipts.AdviceReceiptRefused) as refused:
        await world.step(name)
    assert refused.value.status_code == 503
    assert await world.rows() == before


async def test_a_decision_without_advice_is_not_asked(world):
    await world.start(cites=False)
    world.env.setenv(MAX_AGE, "60")
    for name in STEPS:
        assert (out := await world.step(name))["status"] == "ok", (name, out)


async def test_a_close_never_waits_for_the_state_of_advice(world):
    await world.start(valve="close")
    await world.until("request")
    world.env.setenv(MAX_AGE, "60")
    for name in ("request", "claim"):
        assert (out := await world.step(name))["status"] == "ok", (name, out)


@pytest.mark.parametrize(
    ("told", "zones"),
    [
        ({}, []),
        ({"command": "close"}, []),
        ({"action": "stop", "field_id": "f-1"}, []),
        ({"command": "close", "zone_id": "North block"}, ["North block"]),
    ],
)
async def test_a_person_sent_to_stop_never_waits_for_the_state_of_advice(world, told, zones):
    """The safe stop of a person is no less urgent than a valve's."""
    await world.start(task="stop_irrigation")
    world.zones = zones
    world.told = told
    await world.until("request")
    world.env.setenv(MAX_AGE, "60")
    for name in ("request", "claim"):
        assert (out := await world.step(name))["status"] == "ok", (name, out)


@pytest.mark.parametrize("name", ["request", "claim"])
@pytest.mark.parametrize("told", [{"instruction": "stop"}, {"amount_mm": 1}])
async def test_a_stop_that_says_more_waits_as_any_task_does(world, name, told):
    await world.start(task="stop_irrigation")
    world.told = told
    await world.until(name)
    world.env.setenv(MAX_AGE, "60")
    assert await world.step(name) == {"status": "conflict", "reason": "receipt_expired"}


@pytest.mark.parametrize("name", ["request", "claim"])
@pytest.mark.parametrize(
    ("told", "opens"),
    [
        ({"action": "open_valve"}, True),
        ({"steps": [{"command": "open"}]}, True),
        ({"command": {"name": "open_valve"}}, True),
        ({"action": "close"}, False),
        ({"note": "take three samples"}, False),
    ],
)
async def test_a_task_that_tells_to_open_has_the_age_of_irrigation(world, name, told, opens):
    await world.start(kind="recommendation", task="soil_sampling")
    world.told = told
    await world.until(name)
    world.env.setenv(MAX_AGE, _IRRIGATION_IS_SHORT)
    out = await world.step(name)
    if opens:
        assert out == {"status": "conflict", "reason": "receipt_expired"}
    else:
        assert out["status"] == "ok", out


async def test_the_platform_is_told_that_a_task_opens_water(world):
    """For the age the farm allows (ADR-0064): the plan itself only says that soil is sampled."""
    await world.start(kind="recommendation", task="soil_sampling")
    world.told = {"steps": [{"command": "open"}]}
    await world.until("request")
    world.advice = None  # the platform has not looked at the field yet
    named = (await world.step("request"))["question"]["operations"]
    assert named[:2] == [{"operation_type": "soil_sampling"}, {"operation_type": "irrigation"}]


@pytest.mark.parametrize("zone", ["North block", "المنطقة الشمالية"])
async def test_the_platform_is_told_of_no_work_when_a_task_only_stops(world, zone):
    """The plan is an irrigation, and its advice may be old: the stop is held to no age."""
    await world.start(task="irrigation")
    world.zones = [zone]
    world.told = {"command": "close_valve", "zone_id": zone}
    await world.until("request")
    world.advice = None
    out = await world.step("request")
    assert out["reason"] == receipts.FIELD_UNCHECKED and out["question"]["operations"] == []


async def test_an_opening_stored_before_the_rule_is_not_handed_over(world):
    await world.start(task="stop_irrigation")
    world.told = {"action": "open_valve"}
    await world.until("request")
    with world.env.context() as before:
        before.setattr(persistence, "_opens_under_a_closing_plan", lambda *_: False)
        assert (await world.step("request"))["status"] == "ok"
    refused = {"status": "conflict", "reason": "closing_plan_opens_nothing"}
    assert await world.step("claim") == refused


async def test_an_opening_handed_over_before_the_rule_has_no_window_left(world):
    """Its adapter still gets an answer, to close the request, but none that lets it open."""
    await world.start(task="stop_irrigation")
    world.told = {"action": "open_valve"}
    with world.env.context() as before:
        before.setattr(persistence, "_opens_under_a_closing_plan", lambda *_: False)
        await world.until("claim")
        assert (await world.step("claim"))["status"] == "ok"
    again = await world.step("claim")
    assert again["status"] == "ok" and again["replay"] is True, again
    assert again["plan_window_remaining_s"] == 0


@pytest.mark.parametrize("name", ["request", "claim"])
async def test_an_opening_is_asked_as_a_task_is(world, name):
    await world.start(valve="open_valve")
    await world.until(name)
    before = await world.rows()
    world.env.setenv(MAX_AGE, "60")
    assert await world.step(name) == {"status": "conflict", "reason": "receipt_expired"}
    assert await world.rows() == before


async def test_a_plan_to_stop_opens_nothing_and_its_close_is_queued(world):
    await world.start(cites=False, valve="open_valve", operation="stop_irrigation")
    await world.until("request")
    before = await world.rows()
    assert await world.step("request") == {
        "status": "conflict",
        "reason": "closing_plan_opens_nothing",
    }
    assert await world.rows() == before
    world.valve = "close"
    for name in ("request", "claim"):
        assert (out := await world.step(name))["status"] == "ok", (name, out)


async def test_what_was_already_claimed_is_answered_with_no_time_left(world):
    """Its adapter may have sent it: it needs its receipt, and nothing new may start."""
    await world.start()
    await world.until("claim")
    assert (first := await world.step("claim"))["status"] == "ok"
    world.env.setenv(MAX_AGE, "60")
    again = await world.step("claim")
    assert again["status"] == "ok" and again["plan_window_remaining_s"] == 0.0, again
    assert again["delivery_attempt_id"] == first["delivery_attempt_id"]


FARM_AGE = {"status": "conflict", "reason": "advice_older_than_farm_limit"}


async def _requested_just_before_the_end(world):
    """The farm's limit is met when the execution is requested, and is over when this returns."""
    await world.until("request")
    world.farm_until = datetime.now(UTC) + timedelta(seconds=0.2)
    assert (out := await world.step("request"))["status"] == "ok", out
    while datetime.now(UTC) <= world.farm_until:
        await asyncio.sleep(0.05)


@pytest.mark.parametrize("valve", [None, "open_valve"])
async def test_advice_older_than_the_farm_allows_is_not_claimed(world, valve):
    await world.start(valve=valve)
    await _requested_just_before_the_end(world)
    before = await world.rows()
    # Nor is it offered again at every poll, where a page of such requests would hide newer ones.
    feed = await persistence.list_queued_execution_requests(tenant_id=TENANT)
    assert feed["items"] == []
    assert await world.step("claim") == FARM_AGE
    assert await world.rows() == before


async def test_earliest_policy_refuses_unchecked_farm_deadline_on_cited_opening(world):
    world.env.setenv("ADVICE_FARM_CLAIM_POLICY", "earliest-v1")
    await world.start(valve="open_valve")
    await world.until("claim")
    before = await world.rows()
    assert await world.step("claim") == {
        "status": "conflict",
        "reason": "farm_advice_deadline_unchecked",
    }
    assert await world.rows() == before


@pytest.mark.parametrize("policy", ["", "earliest-v1"])
async def test_a_claim_within_the_farms_limit_is_answered(world, policy):
    world.env.setenv("ADVICE_FARM_CLAIM_POLICY", policy)
    await world.start(valve="open_valve")
    world.farm_until = datetime.now(UTC) + timedelta(minutes=5)
    await world.until("claim")
    # A 042 row has a signed expiry, without the 043 policy marker.
    assert (
        await world.admin.fetchval(
            "SELECT advice_age_policy FROM decision_execution_requests WHERE execution_request_id=$1",
            world.request,
        )
        is None
    )
    answer = await world.step("claim")
    assert answer["status"] == "ok" and 0 < answer["plan_window_remaining_s"] <= 300


async def test_a_claim_repeated_after_the_farms_limit_has_no_time_left(world):
    await world.start(valve="open_valve")
    await world.until("request")
    world.farm_until = datetime.now(UTC) + timedelta(seconds=1)
    assert (await world.step("request"))["status"] == "ok"
    assert (first := await world.step("claim"))["status"] == "ok", first
    while datetime.now(UTC) <= world.farm_until:
        await asyncio.sleep(0.05)
    again = await world.step("claim")
    assert (again["status"], again["plan_window_remaining_s"]) == ("ok", 0.0)
    assert again["delivery_attempt_id"] == first["delivery_attempt_id"]


@pytest.mark.parametrize("stop", [{"valve": "close"}, {"task": "stop_irrigation"}])
async def test_the_farms_limit_is_not_kept_with_a_stop(world, stop):
    await world.start(**stop)
    await _requested_just_before_the_end(world)
    kept = await world.admin.fetchval(
        "SELECT advice_valid_until FROM decision_execution_requests"
        " WHERE execution_request_id = $1",
        world.request,
    )
    assert kept is None
    assert (await world.step("claim"))["status"] == "ok"


async def _before_042(world):
    """This version of the service started before 042 was applied."""
    await world.admin.execute(
        "DROP TRIGGER trg_decision_execution_requests_advice_end_immutable"
        " ON decision_execution_requests"
    )
    await world.admin.execute(
        "ALTER TABLE decision_execution_requests DROP COLUMN advice_valid_until"
    )


@pytest.mark.parametrize("stop", [{"valve": "close"}, {"task": "stop_irrigation"}])
async def test_a_stop_does_not_wait_for_the_migration(world, stop):
    await world.start(**stop)
    await _before_042(world)
    await _requested_just_before_the_end(world)
    feed = await persistence.list_queued_execution_requests(tenant_id=TENANT)
    assert [item["execution_request_id"] for item in feed["items"]] == [world.request]
    assert (await world.step("claim"))["status"] == "ok"


async def test_an_opening_of_a_farm_without_a_limit_does_not_wait_for_it_either(world):
    await world.start(valve="open_valve")
    await _before_042(world)
    assert world.farm_until is None
    await world.until("claim")
    assert (await world.step("claim"))["status"] == "ok"


async def test_the_end_kept_with_a_request_is_never_moved(world):
    await world.start(valve="open_valve")
    world.farm_until = datetime.now(UTC) + timedelta(minutes=5)
    await world.until("claim")
    for later in (None, world.farm_until + timedelta(days=1)):
        with pytest.raises(Exception, match="advice_valid_until is immutable"):
            await world.admin.execute(
                "UPDATE decision_execution_requests SET advice_valid_until = $2"
                " WHERE execution_request_id = $1",
                world.request,
                later,
            )


@pytest.mark.parametrize(
    "column,value,reason",
    [
        ("decision_value", {"advice_receipt_id": str(uuid4())}, "owner_verification_missing"),
        ("created_by", "ai-agronomist", "receipt_id_missing"),  # said beside the value, not in it
    ],
)
async def test_a_decision_stored_before_the_check_is_not_approved(world, column, value, reason):
    """It cites advice and carries no stamp: nobody ever looked at it."""
    await world.start(cites=False)
    await world.admin.execute("ALTER TABLE decision_record DISABLE TRIGGER USER")
    new = f"{column} || $2::jsonb" if isinstance(value, dict) else "$2"
    await world.admin.execute(
        f"UPDATE decision_record SET {column} = {new} WHERE decision_id = $1",
        world.decision,
        json.dumps(value) if isinstance(value, dict) else value,
    )
    await world.admin.execute("ALTER TABLE decision_record ENABLE TRIGGER USER")
    assert await world.step("review") == {"status": "conflict", "reason": reason}


async def test_a_candidate_that_appears_between_the_two_statements_is_not_approved(world):
    """The check finds nothing, the writer commits, and the update would see the candidate."""
    await world.start(cites=False)
    await world.admin.execute("ALTER TABLE decision_record DISABLE TRIGGER USER")
    to = "UPDATE decision_record SET stage = $2 WHERE decision_id = $1"
    await world.admin.execute(to, world.decision, "draft")
    async with world.admin.transaction():
        # Reads pass this lock and updates wait for it: the review stops between the two.
        await world.admin.execute("LOCK TABLE decision_record IN SHARE MODE")
        await world.admin.execute(to, world.decision, "candidate")
        review = asyncio.create_task(world.step("review"))
        for _ in range(100):
            waits = await world.admin.fetchval(
                "SELECT count(*) FROM pg_locks WHERE NOT granted"
                " AND relation = 'decision_record'::regclass"
            )
            if review.done() or waits:
                break
            await asyncio.sleep(0.05)
        assert review.done() or waits, "the review neither ended nor reached the update"
    assert await review == {"status": "not_found"}
    state = await world.admin.fetchval(
        "SELECT review_state FROM decision_record WHERE decision_id = $1", world.decision
    )
    assert state != "approved"


@pytest.mark.parametrize("command", ["open", "close"])
async def test_a_ledger_proposal_that_cites_advice_answers_for_both(world, command):
    """The advice is named first, the ledger's word is still asked, and a close waits for neither."""
    version = ledger_versions.ledger_version(
        tenant_id=TENANT,
        field_id="f-1",
        ledger_date="2026-12-26",
        applied_water_status="recorded",
        row={"depletion_mm": 62.0, "deficit_mm": 22.0, "taw_mm": 120.0, "raw_mm": 40.0},
    )
    value = {
        "source_type": ledger_versions.SOURCE_TYPE,
        "ledger_date": "2026-12-26",
        ledger_versions.KEY: version,
    }
    await world.start(valve=command, value=value)
    await world.until("request")
    world.env.setenv(MAX_AGE, "60")
    if command == "close":
        assert (out := await world.step("request"))["status"] == "ok", out
        return
    assert await world.step("request") == {"status": "conflict", "reason": "receipt_expired"}
    world.env.setenv(MAX_AGE, "3600")
    assert await world.step("request") == {
        "status": "conflict",
        "reason": "water_ledger_check_required",
    }


async def test_ledger_depth_plan_is_checked_against_approved_version(world):
    version = ledger_versions.ledger_version(
        tenant_id=TENANT,
        field_id="f-1",
        ledger_date="2026-12-26",
        applied_water_status="recorded",
        row={"depletion_mm": 60.0, "deficit_mm": 20.0, "taw_mm": 120.0, "raw_mm": 40.0},
    )
    await world.start(
        valve="open",
        value={"source_type": ledger_versions.SOURCE_TYPE, ledger_versions.KEY: version},
    )
    assert (await world.step("review"))["status"] == "ok"
    # This fixture uses a plain irrigation plan, rather than a separately sealed manual source.
    # Bypass neither approval nor the decision owner's normal plan-creation function.
    for constraints, reason in [
        ({}, ledger_versions.PLAN_DEPTH_UNPROVEN),
        ({"max_irrigation_mm": 30}, ledger_versions.PLAN_DEPTH_EXCEEDS_DEFICIT),
    ]:
        world.plan_constraints = constraints
        assert await world.step("plan") == {"status": "conflict", "reason": reason}
        assert not await world.admin.fetchval(
            "SELECT EXISTS(SELECT 1 FROM decision_execution_plans WHERE decision_id=$1)",
            world.decision,
        )
    world.plan_constraints = {"max_irrigation_mm": 20}
    assert (await world.step("plan"))["status"] == "ok"


def _sealed(world, key, body):
    """A body as the platform sends it, with no id of its own."""
    advice = str(uuid4())
    with world.env.context() as platform:
        platform.setenv(SIGN, world.owner.private_bytes_raw().hex())
        body[key] = {
            "mm": 12,
            "advice_receipt_id": advice,
            "advice_audit_receipt": receipts.signed_stamp(
                event_id=advice,
                tenant_id=TENANT,
                field_id="f-1",
                payload_hash="a" * 64,
                occurred_at=datetime.now(UTC).isoformat(),
                advisory_validation_status="verified",
            ),
        }
        return receipts.seal_body({"field_id": "f-1", "created_by": "manual", **body}, key)


async def test_a_signed_dispatch_sent_again_is_one_row_and_keeps_its_state(world):
    body = _sealed(world, "command", {"recommendation_id": "r-1", "action_type": "irrigation"})
    payload = DispatchDecisionIn(**body)
    did = derive_dispatch_id(tenant_id=TENANT, payload=payload)

    async def send(what=payload):
        return await persistence.persist_dispatch_decision(
            tenant_id=TENANT, payload=what, decision_id=did
        )

    async def stored():
        return tuple(
            await world.admin.fetchrow(
                "SELECT (SELECT array_agg(state) FROM dispatch_decisions),"
                " (SELECT count(*) FROM decision_outbox_events WHERE aggregate_id=$1)",
                did,
            )
        )

    answers = await asyncio.gather(send(), send())
    assert sorted(answer["replayed"] for answer in answers) == [False, True]
    assert await stored() == ([payload.state], 1)
    await world.admin.execute("UPDATE dispatch_decisions SET state='completed'")
    assert await send() == {"decision_id": did, "replayed": True, "state": "completed"}
    # A stored row that says something else is no replay of this body.
    await world.admin.execute("UPDATE dispatch_decisions SET recommendation_id='r-9'")
    assert await send() == {"status": "conflict", "reason": "decision_id_payload_mismatch"}
    await world.admin.execute("UPDATE dispatch_decisions SET recommendation_id='r-1'")
    # Nor does an unsigned write reset it by naming its id, with the verifier on or off.
    plain = DispatchDecisionIn(recommendation_id="r-2", action_type="irrigation")
    refused = {"status": "conflict", "reason": "signed_dispatch_immutable"}
    assert await send(plain) == refused
    world.env.delenv(VERIFY)
    assert await send(plain) == refused
    # Either half of the seal is enough to know that the row was signed.
    for gone in ("owner_signature", "body_sha256"):
        await world.admin.execute(
            "UPDATE dispatch_decisions SET command = $1::jsonb #- $2::text[]",
            json.dumps(body["command"]),
            ["advice_audit_receipt", gone],
        )
        assert await send(plain) == refused, gone
    assert await stored() == (["completed"], 1)


async def test_a_signed_record_sent_again_is_one_row_whatever_its_header_says(world):
    payload = DecisionRecordIn(**_sealed(world, "decision_value", {"decision_type": "irrigation"}))
    ids = {
        derive_decision_id(tenant_id=TENANT, payload=payload, idempotency_key=key)
        for key in (None, "first", "retry")
    }
    assert len(ids) == 1
    did = ids.pop()
    answers = await asyncio.gather(
        *(
            persistence.persist_decision_record(tenant_id=TENANT, payload=payload, decision_id=did)
            for _ in range(2)
        )
    )
    assert sorted(answer["replayed"] for answer in answers) == [False, True]
    assert await world.admin.fetchval("SELECT count(*) FROM decision_record") == 1
    assert await world.admin.fetchval("SELECT count(*) FROM decision_outbox_events") == 1
