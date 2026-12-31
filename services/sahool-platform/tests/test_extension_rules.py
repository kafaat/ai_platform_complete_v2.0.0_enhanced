"""Who may do what in a field extension journal, and which evidence it accepts.

Runs like test_extension_program.py: DOK_LIVE_MIGRATED=1 and DOK_TEST_DSN on a disposable
migrated database, through a restricted role. Each test has its own tenant and farm.
"""

import json
import os
from datetime import UTC, date, datetime, timedelta
from uuid import uuid4
from zoneinfo import ZoneInfo

import pytest
import pytest_asyncio
from api import execution_feedback, platform_runtime
from api.execution_feedback import ExtensionRequest, read_extension, record_extension
from core.canonical_schemas import UserRole, UserSchema
from core.work_order_from_recommendation import build_work_order_outcome
from fastapi import HTTPException

pytestmark = [
    pytest.mark.integration,
    pytest.mark.asyncio,
    pytest.mark.skipif(
        os.getenv("DOK_LIVE_MIGRATED") != "1", reason="isolated migrated PostgreSQL required"
    ),
]

ROLES = {
    "owner": "owner",
    "farmer": "worker",
    "engineer": "agronomist",
    "second_engineer": "agronomist",
    "reviewer": "manager",
    "manager": "manager",
    "worker": "worker",
}
READS = (
    "fields,farms,seasons,work_orders,recommendations,field_tasks,farm_access_grants,harvest_lots,"
    "extension_events,as_applied_irrigation_runs,irrigation_manual_executions,"
    "canonical_as_applied_irrigation_truths,irrigation_water_ledger_reconciliations"
)


class Programme:
    """One farm with a trial field, a comparison field and the steps of a journal."""

    def __init__(self, db):
        tag = uuid4().hex[:12]
        self.db, self.tenant, self.farm = db, str(uuid4()), "farm" + tag
        self.trial, self.control, self.third = "f" + tag, "c" + tag, "t" + tag
        self.role, self.revisions, self.work = "dok_" + tag, {}, {}

    async def plant(self):
        db = self.db
        await self.alone(
            f"CREATE ROLE {self.role} NOLOGIN NOSUPERUSER NOBYPASSRLS",
            f"GRANT SELECT ON {READS} TO {self.role}",
            f"GRANT INSERT ON extension_events TO {self.role}",
        )
        await db.execute(
            "INSERT INTO farms(farm_id,name,tenant_id,timezone) VALUES($1,'rules',$2,'Asia/Aden')",
            self.farm,
            self.tenant,
        )
        for actor in ROLES:
            await db.execute(
                """INSERT INTO farm_access_grants(tenant_id,farm_id,user_id,granted_by)
                   VALUES($1,$2,$3,'owner')""",
                self.tenant,
                self.farm,
                actor,
            )
        for field in (self.trial, self.control, self.third):
            await self.add_field(field)

    async def alone(self, *statements):
        """Grants on shared tables: another run on the same database waits for its turn."""
        async with self.db.transaction():
            await self.db.execute(
                "SELECT pg_advisory_xact_lock(hashtext('extension_rules_grants'))"
            )
            for statement in statements:
                await self.db.execute(statement)

    async def add_field(self, field, farm=None):
        await self.db.execute(
            """INSERT INTO fields(tenant_id,field_id,farm_id,name,area_ha,soil_type,crop)
               VALUES($1,$2,$3,$2,2,'loam','wheat')""",
            self.tenant,
            field,
            farm or self.farm,
        )
        for name, status, ago in (("old", "closed", 365), ("new", "active", 0)):
            await self.db.execute(
                """INSERT INTO seasons(tenant_id,field_id,season_id,status,irrigation_type,crops,
                                       sowing_date,season_end)
                   VALUES($1,$2,$3,$4,'pivot','["wheat"]',CURRENT_DATE-($5::int+50),
                          CURRENT_DATE-($5::int-30))""",
                self.tenant,
                field,
                field + name,
                status,
                ago,
            )

    async def season(self, season, **values):
        changes = ",".join(
            f"{column}=${n}{'::jsonb' if column == 'crops' else ''}"
            for n, column in enumerate(values, 2)
        )
        await self.db.execute(
            f"UPDATE seasons SET {changes} WHERE season_id=$1", season, *values.values()
        )

    def report(self, field, name="new", **values):
        key = field + name
        ago = 365 if name == "old" else 0
        return {
            "tenant_id": self.tenant,
            "field_id": field,
            "season_id": key,
            "period_id": "prior" if name == "old" else "current",
            "crop_id": "wheat",
            "area_ha": 2,
            "soil_class": "loam",
            "irrigation_method": "pivot",
            "evidence_id": key,
            "observed_at": (datetime.now(UTC) - timedelta(days=ago)).isoformat(),
            "yield_kg": 2000 if name == "old" else 3000,
            "revenue": 5000,
            "total_cost": 2700,
            "currency": "YER",
        } | values

    def user(self, actor):
        return UserSchema(actor, self.tenant, UserRole(ROLES[actor]), actor)

    async def send(self, actor, kind, field=None, **values):
        field = field or self.trial
        revision = self.revisions.get(field, 0)
        request = ExtensionRequest.model_validate(
            {
                "field_id": field,
                "season_id": field + "new",
                "event_id": str(uuid4()),
                "expected_revision": revision,
                "extension": {"kind": kind, **values},
            }
        )
        done = await record_extension(self.user(actor), request)
        self.revisions[field] = done["revision"]
        return done

    async def refused(self, actor, kind, **values):
        """The refusal, and proof that nothing was written."""
        before = await self.events()
        with pytest.raises(HTTPException) as stopped:
            await self.send(actor, kind, **values)
        assert await self.events() == before
        return stopped.value.status_code, stopped.value.detail

    async def events(self):
        return await self.db.fetchval(
            "SELECT count(*) FROM extension_events WHERE tenant_id=$1", self.tenant
        )

    async def read(self, actor, field=None):
        field = field or self.trial
        return await read_extension(self.user(actor), field, field + "new")

    async def order(
        self,
        field=None,
        delivered=True,
        farm=None,
        issued=None,
        attested=None,
        summary=None,
        **recommendation,
    ):
        """A delivered recommendation with its work order and pending task."""
        context = {"canonical_agronomic_context": {"season_id": issued}} if issued else {}
        field = field or self.trial
        rec, task, order = "rec" + uuid4().hex[:8], uuid4(), uuid4()
        await self.db.execute(
            """INSERT INTO recommendations(tenant_id,field_id,rec_id,delivered,recommendation,crop,
                                           provenance,farm_id)
               VALUES($1,$2,$3,$5,$4::jsonb,'wheat',$7::jsonb,$6)""",
            self.tenant,
            field,
            rec,
            json.dumps(
                summary or {"wo_type": "scouting", "season_id": field + "new"} | recommendation
            ),
            delivered,
            farm,
            json.dumps({"input_snapshot": context, "extension_issued_season_id": attested}),
        )
        await self.db.execute(
            """INSERT INTO field_tasks(tenant_id,field_id,task_id,task_type,source_agent,
                                       source_event_type)
               VALUES($1,$2,$3,'scouting','work-order','WORK_ORDER_CREATED')""",
            self.tenant,
            field,
            task,
        )
        await self.db.execute(
            """INSERT INTO work_orders(tenant_id,field_id,work_order_id,recommendation_id,wo_type,
                                       payload)
               VALUES($1,$2,$3,$4,'scouting',$5::jsonb)""",
            self.tenant,
            field,
            order,
            rec,
            json.dumps({"field_task_id": str(task)}),
        )
        self.work[field] = (rec, str(task), str(order))
        return self.work[field]

    async def relink(self, outcome=False):
        """The order now follows another delivered recommendation than the journal names."""
        kept = self.work[self.trial]
        other, _, _ = await self.order(note="another text")
        self.work[self.trial] = kept
        await self.db.execute(
            "UPDATE work_orders SET recommendation_id=$2 WHERE work_order_id::text=$1",
            kept[2],
            other,
        )
        if outcome:
            await self.db.execute(
                """UPDATE work_orders SET
                     payload=jsonb_set(payload,'{outcome,recommendation_id}',to_jsonb($2::text))
                    WHERE work_order_id::text=$1""",
                kept[2],
                other,
            )

    # The steps in order. Each takes the journal one event further.

    async def register(self, field=None, **values):
        people = {"farmer_id": "farmer", "agronomist_id": "engineer"} | values
        await self.send("owner", "register", field, group_id="g", lead_farmer=True, **people)

    async def consent(self, reviewer="reviewer", field=None):
        until = (datetime.now(UTC) + timedelta(hours=1)).isoformat()
        await self.send(
            "farmer",
            "consent",
            field,
            reviewer_id=reviewer,
            purpose="impact_review",
            grant=True,
            expires_at=until,
        )

    def pair(self, field=None, against=None, **values):
        field = field or self.trial
        against = against or (self.control if field == self.trial else self.trial)
        return {
            "baseline": self.report(field, "old"),
            "control_baseline": self.report(against, "old"),
            "control_season_id": against + "new",
        } | values

    async def baseline(self, field=None, against=None):
        await self.send("engineer", "baseline", field, **self.pair(field, against))

    async def recommend(self, field=None):
        _, _, order = await self.order(field)
        await self.send("engineer", "recommendation", field, work_order_id=order)

    async def answer(self, decision="accepted", field=None):
        task = self.work[field or self.trial][1]
        await self.send(
            "farmer", "response", field, task_id=task, decision=decision, reason="my reason"
        )

    async def finish(self, by="farmer", field=None, **outcome):
        rec, task, order = self.work[field or self.trial]
        await self.db.execute(
            """UPDATE field_tasks SET status='completed',completed_at=clock_timestamp()
                WHERE task_id::text=$1""",
            task,
        )
        done = build_work_order_outcome(
            {"recommendation_id": rec},
            task_id=task,
            result="achieved",
            evidence_ref="photo",
            recorded_by=by,
        )
        await self.db.execute(
            "UPDATE work_orders SET payload=payload||$2::jsonb WHERE work_order_id::text=$1",
            order,
            json.dumps({"outcome": done | outcome}),
        )

    def checked(self, decision="observed", field=None, **values):
        return {
            "task_id": self.work[field or self.trial][1],
            "decision": decision,
            "evidence_ref": "site-note",
            "reason": "inspected",
        } | values

    async def verify(self, decision="observed", field=None):
        await self.send(
            "engineer", "verification", field, **self.checked(decision=decision, field=field)
        )

    def results(self, field=None, **values):
        field = field or self.trial
        against = self.control if field == self.trial else self.trial
        return {
            "current": self.report(field),
            "control": self.report(against, yield_kg=2200),
        } | values

    async def close(self):
        for field in (self.trial, self.control):
            await self.season(field + "new", status="closed")

    async def through(self, last):
        steps = ("register", "consent", "baseline", "recommend", "answer", "finish", "verify")
        for step in steps[: steps.index(last) + 1]:
            await getattr(self, step)()

    async def compared(self):
        await self.through("verify")
        await self.close()
        await self.send("engineer", "impact", **self.results())


@pytest_asyncio.fixture
async def journal(monkeypatch):
    import asyncpg

    dsn = os.environ["DOK_TEST_DSN"]
    db = await asyncpg.connect(dsn)
    made, pool = Programme(db), None
    try:
        await made.plant()

        async def restrict(conn):
            await conn.execute(f"SET ROLE {made.role}")

        pool = await asyncpg.create_pool(dsn, setup=restrict, min_size=1, max_size=2)
        monkeypatch.setattr(platform_runtime, "_DB_POOL", pool)
        monkeypatch.setenv("SAHOOL_EXTENSION_EVIDENCE", "1")
        monkeypatch.setenv("SAHOOL_FARM_SCOPE_ENFORCE", "1")
        yield made
    finally:
        if pool:
            await pool.close()
        if await db.fetchval("SELECT to_regrole($1)", made.role):
            await made.alone(f"DROP OWNED BY {made.role}", f"DROP ROLE {made.role}")
        await db.close()


# The comparison field


async def test_a_comparison_field_that_took_an_intervention_itself_gives_no_result(journal):
    await journal.through("verify")
    control = journal.control
    await journal.register(control)
    await journal.baseline(control, journal.third)
    await journal.recommend(control)
    await journal.answer(field=control)
    await journal.close()
    refused = await journal.refused("engineer", "impact", **journal.results())
    assert refused == (422, "control_received_intervention")


async def test_two_fields_that_both_took_an_intervention_cannot_compare_each_other(journal):
    fields = (journal.trial, journal.control)
    for field in fields:
        await journal.register(field)
        await journal.baseline(field)
    for field in fields:
        await journal.recommend(field)
        await journal.answer(field=field)
        await journal.finish(field=field)
        await journal.verify(field=field)
    await journal.close()
    for field in fields:
        refused = await journal.refused("engineer", "impact", field=field, **journal.results(field))
        assert refused == (422, "control_received_intervention")


async def test_a_field_with_an_accepted_intervention_is_no_comparison_field_from_the_start(journal):
    control = journal.control
    await journal.register(control)
    await journal.baseline(control)
    await journal.recommend(control)
    await journal.register()
    await journal.answer(field=control)
    refused = await journal.refused("engineer", "baseline", **journal.pair())
    assert refused == (422, "control_received_intervention")


async def _second_season(journal, sown=50):
    """Another record of the control's crop, over the same days or sown ``sown`` days ago."""
    control = journal.control
    await journal.season(control + "new", status="closed")
    await journal.db.execute(
        """INSERT INTO seasons(tenant_id,field_id,season_id,status,irrigation_type,crops,
                               sowing_date,season_end)
           SELECT tenant_id,field_id,$2,'active',irrigation_type,crops,$3,season_end
             FROM seasons WHERE season_id=$1""",
        control + "new",
        control + "next",
        date.today() - timedelta(days=sown),
    )
    return control + "next"


@pytest.mark.parametrize("sown", [50, 30])
async def test_a_second_season_over_the_same_days_does_not_hide_an_intervention(journal, sown):
    control = journal.control
    await journal.register(control)
    await journal.baseline(control, journal.third)
    await journal.recommend(control)
    await journal.answer(field=control)
    second = await _second_season(journal, sown)
    await journal.register()
    refused = await journal.refused(
        "engineer", "baseline", **journal.pair(control_season_id=second)
    )
    assert refused == (422, "control_received_intervention")


async def test_an_intervention_after_the_baseline_is_seen_in_a_second_season_too(journal):
    """The baseline names the second record; the intervention is accepted under the first."""
    control = journal.control
    await journal.register(control)
    await journal.baseline(control, journal.third)
    await journal.recommend(control)
    second = await _second_season(journal)
    await journal.register()
    await journal.consent()
    await journal.send("engineer", "baseline", **journal.pair(control_season_id=second))
    for step in ("recommend", "answer", "finish", "verify"):
        await getattr(journal, step)()
    await journal.season(second, status="closed")
    await journal.season(control + "new", status="active")
    await journal.answer(field=control)
    await journal.close()
    results = journal.results()
    results["control"] = dict(results["control"], season_id=second)
    refused = await journal.refused("engineer", "impact", **results)
    assert refused == (422, "control_received_intervention")


async def _accepted_at(journal, moment):
    """Date the control's intervention. Events are append-only: only a disabled trigger can."""
    async with journal.db.transaction():
        await journal.db.execute("SET LOCAL session_replication_role = replica")
        await journal.db.execute(
            "UPDATE extension_events SET recorded_at=$2 WHERE field_id=$1", journal.control, moment
        )


def _aden(days_ago, hour, minute):
    """A moment of the farm's own day: 00:30 there is still the day before in UTC."""
    day = date.today() - timedelta(days=days_ago)
    return datetime(day.year, day.month, day.day, hour, minute, tzinfo=ZoneInfo("Asia/Aden"))


@pytest.mark.parametrize(
    ("record", "days_ago", "clock", "barred"),
    [
        ("next", 150, (12, 0), False),
        # The trial had been sown by then; the compared crop of the control had not.
        ("next", 40, (12, 0), False),
        ("next", 31, (23, 30), False),
        ("next", 30, (0, 30), True),
        # The record that took it is the compared one, whatever its dates say now.
        ("new", 150, (12, 0), True),
    ],
)
async def test_the_day_of_an_intervention_is_judged_by_the_controls_own_season(
    journal, record, days_ago, clock, barred
):
    control = journal.control
    await journal.register(control)
    await journal.baseline(control, journal.third)
    await journal.recommend(control)
    await journal.answer(field=control)
    if record == "next":
        await _second_season(journal, sown=30)
    await _accepted_at(journal, _aden(days_ago, *clock))
    await journal.register()
    pair = journal.pair(control_season_id=control + record)
    if barred:
        refused = await journal.refused("engineer", "baseline", **pair)
        assert refused == (422, "control_received_intervention")
    else:
        await journal.send("engineer", "baseline", **pair)


@pytest.mark.parametrize(
    ("first", "second", "harvested"), [(45, 10, None), (10, 45, None), (25, 10, 20), (10, 25, 20)]
)
async def test_each_accepted_intervention_of_the_comparison_field_is_asked_about(
    journal, first, second, harvested
):
    """One was accepted while the compared crop stood, the other before it or after its harvest."""
    control = journal.control
    await journal.register(control)
    await journal.baseline(control, journal.third)
    await journal.recommend(control)
    await journal.answer(field=control)
    compared = await _second_season(journal, sown=30)
    if harvested:
        await journal.db.execute(
            "UPDATE seasons SET season_end=$2 WHERE season_id=$1",
            compared,
            date.today() - timedelta(days=harvested),
        )
    await _accepted_at(journal, _aden(first, 12, 0))
    async with journal.db.transaction():  # a later answer of the field, on its other day
        await journal.db.execute("SET LOCAL session_replication_role = replica")
        await journal.db.execute(
            """INSERT INTO extension_events(tenant_id,field_id,season_id,event_id,revision,
                                            actor_id,recorded_at,kind,request_digest,payload)
               SELECT tenant_id,field_id,season_id,gen_random_uuid(),revision+50,
                      actor_id,$2,kind,request_digest,payload
                 FROM extension_events WHERE field_id=$1 AND kind='response'""",
            control,
            _aden(second, 12, 0),
        )
    await journal.register()
    refused = await journal.refused(
        "engineer", "baseline", **journal.pair(control_season_id=compared)
    )
    assert refused == (422, "control_received_intervention")


async def test_the_next_crop_of_the_control_spoils_nothing_once_the_seasons_end_is_right(journal):
    """Harvested early, its season still ends on the planned day; the crop sown after is treated."""
    control = journal.control
    await journal.register(control)
    await journal.baseline(control, journal.third)
    await journal.recommend(control)
    compared = await _second_season(journal, sown=30)
    await journal.register()
    await journal.consent()
    await journal.send("engineer", "baseline", **journal.pair(control_season_id=compared))
    for step in ("recommend", "answer", "finish", "verify"):
        await getattr(journal, step)()
    await journal.season(compared, status="closed")
    await journal.season(control + "new", status="active")
    await journal.answer(field=control)
    await _accepted_at(journal, _aden(-2, 12, 0))
    await journal.close()
    results = journal.results()
    results["control"] = dict(results["control"], season_id=compared)
    refused = await journal.refused("engineer", "impact", **results)
    assert refused == (422, "control_received_intervention")
    harvested = datetime.now(ZoneInfo("Asia/Aden")).date()
    await journal.season(compared, season_end=harvested)
    await journal.send("engineer", "impact", **results)


async def test_the_result_too_judges_the_day_by_the_controls_own_season(journal):
    """Treated after the trial was sown and before the compared crop of the control was."""
    control = journal.control
    await journal.register(control)
    await journal.baseline(control, journal.third)
    await journal.recommend(control)
    await journal.answer(field=control)
    compared = await _second_season(journal, sown=30)
    await _accepted_at(journal, _aden(40, 12, 0))
    await journal.register()
    await journal.consent()
    await journal.send("engineer", "baseline", **journal.pair(control_season_id=compared))
    for step in ("recommend", "answer", "finish", "verify"):
        await getattr(journal, step)()
    await journal.close()
    await journal.season(compared, status="closed")
    results = journal.results()
    results["control"] = dict(results["control"], season_id=compared)
    await journal.send("engineer", "impact", **results)


async def test_a_refused_intervention_leaves_the_comparison_field_as_it_was(journal):
    await journal.through("verify")
    control = journal.control
    await journal.register(control)
    await journal.baseline(control, journal.third)
    await journal.recommend(control)
    await journal.answer("rejected", field=control)
    await journal.close()
    await journal.send("engineer", "impact", **journal.results())
    assert (await journal.read("engineer"))["impact"]["status"]


async def _historical_control_response(journal, season_id, moment):
    """Fixture for an accepted response on an older, possibly differently named season."""
    async with journal.db.transaction():
        await journal.db.execute("SET LOCAL session_replication_role = replica")
        await journal.db.execute(
            """UPDATE extension_events SET season_id=$2, recorded_at=$3
                 WHERE field_id=$1 AND kind='response'""",
            journal.control,
            season_id,
            moment,
        )


@pytest.mark.parametrize("stage", ["baseline", "impact", "review"])
@pytest.mark.parametrize(
    ("season_name", "days_ago", "clock"),
    [
        ("old", 500, (12, 0)),  # a known accepted response for the prior season
        ("new", 415, (0, 30)),  # first local day of the prior control's season
        ("new", 335, (23, 30)),  # last local day
    ],
)
async def test_a_control_treated_in_the_prior_period_invalidates_the_comparison(
    journal, stage, season_name, days_ago, clock
):
    control = journal.control
    await journal.register(control)
    await journal.baseline(control, journal.third)
    await journal.recommend(control)
    await journal.answer(field=control)
    # At first the accepted response is between the two observation periods.
    compared = await _second_season(journal, sown=30)
    await _historical_control_response(journal, control + "new", _aden(150, 12, 0))
    await journal.register()
    await journal.consent()
    pair = journal.pair(control_season_id=compared)
    if stage != "baseline":
        await journal.send("engineer", "baseline", **pair)
        for step in ("recommend", "answer", "finish", "verify"):
            await getattr(journal, step)()
        await journal.close()
        await journal.season(compared, status="closed")
        results = journal.results()
        results["control"] = dict(results["control"], season_id=compared)
        if stage == "review":
            await journal.send("engineer", "impact", **results)
            assert (await journal.read("reviewer"))["can_review"]
    await _historical_control_response(journal, control + season_name, _aden(days_ago, *clock))
    if stage == "baseline":
        refused = await journal.refused("engineer", "baseline", **pair)
        assert refused == (422, "control_received_intervention")
    elif stage == "impact":
        refused = await journal.refused("engineer", "impact", **results)
        assert refused == (422, "control_received_intervention")
    else:
        report = await journal.read("reviewer")
        assert report["impact"] is not None  # audit history remains readable
        assert report["impact_evidence_current"] is False
        assert report["can_review"] is False
        refused = await journal.refused("reviewer", "review", verdict="reviewed", reason="checked")
        assert refused == (409, "stale_impact")


@pytest.mark.parametrize("days_ago", [416, 334, 150])
async def test_another_season_intervention_outside_both_periods_does_not_invalidate_the_control(
    journal, days_ago
):
    control = journal.control
    await journal.register(control)
    await journal.baseline(control, journal.third)
    await journal.recommend(control)
    await journal.answer(field=control)
    compared = await _second_season(journal, sown=30)
    await _historical_control_response(journal, control + "new", _aden(days_ago, 12, 0))
    await journal.register()
    await journal.send("engineer", "baseline", **journal.pair(control_season_id=compared))


@pytest.mark.parametrize(
    ("stage", "side"),
    [("baseline", "trial"), ("baseline", "control"), ("impact", "trial"), ("impact", "control")],
)
async def test_a_yield_that_contradicts_a_sealed_harvest_is_refused_in_every_season(
    journal, stage, side
):
    """Each of the four seasons is held to its own seal, and a matching seal is accepted."""
    field = getattr(journal, side)
    if stage == "baseline":
        await journal.register()
        season, reported, sent = field + "old", 2000, journal.pair()
    else:
        await journal.through("verify")
        await journal.close()
        season, sent = field + "new", journal.results()
        reported = 3000 if side == "trial" else 2200
    await _seal(journal, field, season, reported + 1)
    refused = await journal.refused("engineer", stage, **sent)
    assert refused == (422, "invalid_extension_evidence")
    await _seal(journal, field, season, reported)
    await journal.send("engineer", stage, **sent)


@pytest.mark.parametrize("side", ["trial", "control"])
async def test_a_baseline_season_sealed_after_its_report_is_held_to_the_seal_at_impact(
    journal, side
):
    """A harvest sealed between the baseline and the impact is compared too, not only a later one."""
    await journal.through("verify")
    await journal.close()
    field, sent = getattr(journal, side), journal.results()
    await _seal(journal, field, field + "old", 2001)
    refused = await journal.refused("engineer", "impact", **sent)
    assert refused == (422, "invalid_extension_evidence")
    await _seal(journal, field, field + "old", 2000)
    await journal.send("engineer", "impact", **sent)


async def test_a_season_reported_without_a_yield_does_not_stop_the_check_of_the_next(journal):
    """The trial's prior season gives no mass; the control's contradicts its seal."""
    await journal.register()
    await _seal(journal, journal.control, journal.control + "old", 2001)
    pair = journal.pair()
    pair["baseline"] = dict(pair["baseline"], yield_kg=None)
    refused = await journal.refused("engineer", "baseline", **pair)
    assert refused == (422, "invalid_extension_evidence")


@pytest.mark.parametrize("stage", ["baseline", "impact"])
@pytest.mark.parametrize(
    ("days_ago", "barred"), [(410, False), (400, True), (340, True), (325, False)]
)
async def test_the_prior_period_too_is_judged_by_the_controls_own_season(
    journal, stage, days_ago, barred
):
    """The two prior seasons overlap without being the same days, at either end.

    The trial's ran from 415 to 335 days ago, the control's from 405 to 335; and then the
    trial's ends 320 days ago. A day of the trial's season alone bars nothing.
    """
    control = journal.control
    await journal.season(control + "old", sowing_date=date.today() - timedelta(days=405))
    await journal.season(journal.trial + "old", season_end=date.today() - timedelta(days=320))
    await journal.register(control)
    pair = journal.pair(control, journal.third)
    await journal.send("engineer", "baseline", field=control, **pair)
    await journal.recommend(control)
    await journal.answer(field=control)
    compared = await _second_season(journal, sown=30)
    await _historical_control_response(journal, control + "new", _aden(150, 12, 0))
    await journal.register()
    await journal.consent()
    pair = journal.pair(control_season_id=compared)
    if stage == "baseline":
        sent = pair
    else:
        await journal.send("engineer", "baseline", **pair)
        for step in ("recommend", "answer", "finish", "verify"):
            await getattr(journal, step)()
        await journal.close()
        await journal.season(compared, status="closed")
        sent = journal.results()
        sent["control"] = dict(sent["control"], season_id=compared)
    await _historical_control_response(journal, control + "new", _aden(days_ago, 12, 0))
    if barred:
        refused = await journal.refused("engineer", stage, **sent)
        assert refused == (422, "control_received_intervention")
    else:
        await journal.send("engineer", stage, **sent)


async def _seal(journal, field, season, kg):
    """A season its owner sealed with ``kg`` over the whole field of 2 ha."""
    async with journal.db.transaction():
        await journal.db.execute("SET LOCAL session_replication_role = replica")
        await journal.db.execute("DELETE FROM harvest_lots WHERE season_id=$1", season)
        await journal.db.execute(
            """INSERT INTO harvest_lots(tenant_id,field_id,season_id,harvest_lot_id,crop,quantity_kg,
                                        harvest_date)
               VALUES($1,$2,$3,$4,'wheat',$5,CURRENT_DATE)""",
            journal.tenant,
            field,
            season,
            "lot" + uuid4().hex[:8],
            kg,
        )
        await journal.season(
            season,
            harvest_digest="a" * 64,
            harvested_area_ha=2,
            harvest_field_area_ha=2,
            actual_yield_kg_ha=kg / 2,
            harvest_farm_id=journal.farm,
            harvest_reconciled_at=datetime.now(UTC),
            harvest_snapshot_at=datetime.now(UTC),
            harvest_reconciled_by="reviewer",
        )


# People and consent


@pytest.mark.parametrize(
    ("people", "refusal"),
    [
        ({"farmer_id": "engineer"}, (409, "registration_conflict")),
        ({"agronomist_id": "owner"}, (409, "registration_conflict")),
        ({"farmer_id": "nobody"}, (422, "farm_member_required")),
        ({"agronomist_id": "nobody"}, (422, "farm_member_required")),
    ],
)
async def test_registration_needs_two_different_people_of_the_farm(journal, people, refusal):
    named = {"farmer_id": "farmer", "agronomist_id": "engineer"} | people
    asked = journal.refused("owner", "register", group_id="g", lead_farmer=True, **named)
    assert await asked == refusal


async def test_a_person_whose_access_ended_cannot_be_registered(journal):
    await journal.db.execute(
        "UPDATE farm_access_grants SET is_active=false WHERE tenant_id=$1 AND user_id='engineer'",
        journal.tenant,
    )
    people = {"farmer_id": "farmer", "agronomist_id": "engineer"}
    asked = journal.refused("owner", "register", group_id="g", lead_farmer=True, **people)
    assert await asked == (422, "farm_member_required")


async def test_a_field_season_is_registered_once(journal):
    await journal.register()
    people = {"farmer_id": "worker", "agronomist_id": "second_engineer"}
    asked = journal.refused("owner", "register", group_id="g", lead_farmer=True, **people)
    assert await asked == (409, "registration_conflict")


def permission(reviewer="reviewer", grant=True, ends=timedelta(hours=1)):
    until = None if ends is None else (datetime.now(UTC) + ends).isoformat()
    purpose = "impact_review"
    return {"reviewer_id": reviewer, "purpose": purpose, "grant": grant, "expires_at": until}


@pytest.mark.parametrize("reviewer", ["farmer", "engineer"])
async def test_nobody_of_the_study_becomes_its_reviewer(journal, reviewer):
    await journal.register()
    asked = await journal.refused("farmer", "consent", **permission(reviewer))
    assert asked == (422, "distinct_reviewer_required")


@pytest.mark.parametrize("ends", [None, timedelta(hours=-1), timedelta(days=366)])
async def test_a_consent_has_an_end_within_a_year(journal, ends):
    await journal.register()
    asked = await journal.refused("farmer", "consent", **permission(ends=ends))
    assert asked == (422, "finite_review_window_required")


async def test_only_a_standing_consent_is_withdrawn_and_without_a_new_date(journal):
    await journal.register()
    gone = permission(grant=False, ends=None)
    missing = (409, "consent_not_found")
    assert await journal.refused("farmer", "consent", **gone) == missing
    await journal.consent()
    assert await journal.refused("farmer", "consent", **permission(grant=False)) == missing
    await journal.send("farmer", "consent", **gone)
    assert await journal.refused("farmer", "consent", **gone) == missing


async def test_a_reviewer_needs_the_permission_to_review(journal):
    await journal.compared()
    await journal.consent("worker")
    asked = await journal.refused("worker", "review", verdict="reviewed", reason="looks fine")
    assert asked == (403, "independent_reviewer_required")


async def test_a_second_reviewer_does_not_replace_the_first_verdict(journal):
    await journal.compared()
    await journal.send("reviewer", "review", verdict="disputed", reason="control was grazed")
    await journal.consent("manager")
    assert not (await journal.read("manager"))["can_review"]
    asked = await journal.refused("manager", "review", verdict="reviewed", reason="looks fine")
    assert asked == (403, "independent_reviewer_required")
    assert (await journal.read("manager"))["review_status"] == "disputed"


async def test_a_reviewer_who_did_the_work_or_whose_consent_ended_cannot_review(journal):
    await journal.through("answer")
    await journal.finish(by="reviewer")
    await journal.verify()
    await journal.close()
    await journal.send("engineer", "impact", **journal.results())
    verdict = {"verdict": "reviewed", "reason": "looks fine"}
    refusal = (403, "independent_reviewer_required")
    assert await journal.refused("reviewer", "review", **verdict) == refusal
    await journal.consent("manager")
    assert await journal.refused("reviewer", "review", **verdict) == refusal
    await journal.send("manager", "review", **verdict)


async def test_there_is_nothing_to_review_before_a_result(journal):
    await journal.through("verify")
    asked = await journal.refused("reviewer", "review", verdict="reviewed", reason="looks fine")
    assert asked == (403, "independent_reviewer_required")


async def test_only_the_named_agronomist_with_that_role_works_in_the_journal(journal):
    await journal.register(agronomist_id="manager")
    await journal.consent()
    refusal = (403, "assigned_agronomist_required")
    # The named person is no agronomist; the reviewer and the owner are not the named person.
    for actor in ("manager", "reviewer", "owner"):
        assert await journal.refused(actor, "baseline", **journal.pair()) == refusal
    # Another agronomist of the farm is not told more than that they are not in it.
    asked = await journal.refused("second_engineer", "baseline", **journal.pair())
    assert asked == (409, "registration_required")


async def test_a_reviewer_who_is_an_agronomist_does_not_do_the_engineers_work(journal):
    await journal.register()
    await journal.consent(reviewer="second_engineer")
    asked = await journal.refused("second_engineer", "baseline", **journal.pair())
    assert asked == (403, "assigned_agronomist_required")


async def test_another_worker_of_the_farm_does_not_read_the_farmers_journal(journal):
    await journal.register()
    assert (await journal.read("farmer"))["revision"] == 1
    with pytest.raises(HTTPException) as stopped:
        await journal.read("worker")
    assert (stopped.value.status_code, stopped.value.detail) == (403, "farmer_required")


async def test_a_running_consent_opens_the_journal_to_its_reviewer_alone(journal):
    await journal.register()
    await journal.consent()
    assert (await journal.read("reviewer"))["revision"] == 2
    with pytest.raises(HTTPException) as stopped:
        await journal.read("manager")
    assert (stopped.value.status_code, stopped.value.detail) == (403, "review_access_denied")


# The seasons before the intervention


async def test_the_starting_point_is_recorded_once(journal):
    await journal.through("baseline")
    asked = await journal.refused("engineer", "baseline", **journal.pair())
    assert asked == (409, "baseline_already_locked")


@pytest.mark.parametrize(
    "case",
    [
        "another_field",
        "control_is_the_field",
        "same_season",
        "same_control_season",
        "later_reading",
        "no_period",
        "other_period",
        "one_evidence_for_both",
    ],
)
async def test_a_starting_point_compares_two_fields_over_one_finished_period(journal, case):
    await journal.register()
    trial, control = journal.trial, journal.control
    later = (datetime.now(UTC) + timedelta(days=2)).isoformat()
    left, right = journal.report(trial, "old"), journal.report(control, "old")
    pair = {
        "another_field": {"baseline": journal.report(control, "old", evidence_id="other")},
        "control_is_the_field": {"control_baseline": left | {"evidence_id": "other"}},
        "same_season": {"baseline": journal.report(trial, "new", period_id="prior")},
        "same_control_season": {"control_season_id": control + "old"},
        "later_reading": {"control_baseline": right | {"observed_at": later}},
        "no_period": {
            "baseline": left | {"period_id": None},
            "control_baseline": right | {"period_id": None},
        },
        "other_period": {"control_baseline": right | {"period_id": "older"}},
        "one_evidence_for_both": {"control_baseline": right | {"evidence_id": trial + "old"}},
    }[case]
    asked = await journal.refused("engineer", "baseline", **journal.pair(**pair))
    assert asked[0] == 422 and asked[1] in {"invalid_baseline", "invalid_extension_evidence"}


@pytest.mark.parametrize(
    "difference",
    [
        {"area_ha": 3},
        {"soil_class": "clay"},
        {"crop_id": "barley"},
        {"irrigation_method": "drip"},
        {"observed_at": "2020-01-01T08:00:00+03:00"},
    ],
)
@pytest.mark.parametrize("side", ["trial", "control"])
async def test_a_reported_season_must_match_its_own_records(journal, side, difference):
    await journal.register()
    field = getattr(journal, side)
    key = "baseline" if side == "trial" else "control_baseline"
    pair = journal.pair(**{key: journal.report(field, "old", **difference)})
    asked = await journal.refused("engineer", "baseline", **pair)
    assert asked == (422, "report_field_mismatch")


async def test_the_comparison_field_is_of_the_same_farm(journal):
    await journal.db.execute(
        "INSERT INTO farms(farm_id,name,tenant_id,timezone) VALUES($1,'far',$2,'Asia/Aden')",
        journal.farm + "b",
        journal.tenant,
    )
    await journal.db.execute(
        """INSERT INTO farm_access_grants(tenant_id,farm_id,user_id,granted_by)
           VALUES($1,$2,'engineer','owner')""",
        journal.tenant,
        journal.farm + "b",
    )
    far = "far" + journal.control
    await journal.add_field(far, journal.farm + "b")
    await journal.register()
    asked = await journal.refused("engineer", "baseline", **journal.pair(against=far))
    assert asked == (422, "control_requires_same_farm")


@pytest.mark.parametrize("side", ["trial", "control"])
@pytest.mark.parametrize("difference", [{"crops": '["barley"]'}, {"irrigation_type": "drip"}])
async def test_both_running_seasons_grow_the_compared_crop_the_same_way(journal, side, difference):
    await journal.register()
    await journal.season(getattr(journal, side) + "new", **difference)
    asked = await journal.refused("engineer", "baseline", **journal.pair())
    assert asked == (422, "invalid_control")


async def test_both_fields_are_reported_with_the_same_crop(journal):
    """The comparison field grew two crops, and the report gives the other one."""
    await journal.register()
    await journal.season(journal.control + "old", crops='["wheat", "barley"]')
    barley = journal.report(journal.control, "old", crop_id="barley")
    asked = await journal.refused("engineer", "baseline", **journal.pair(control_baseline=barley))
    assert asked == (422, "invalid_control")


async def test_a_report_of_another_company_is_not_read(journal):
    await journal.register()
    foreign = journal.report(journal.trial, "old", tenant_id=str(uuid4()))
    asked = await journal.refused("engineer", "baseline", **journal.pair(baseline=foreign))
    assert asked == (404, "extension_scope_not_found")


@pytest.mark.parametrize("crops", ['"wheat"', '["wheat", ""]', '["wheat", 5]', "{}"])
async def test_an_unreadable_crop_list_matches_nothing(journal, crops):
    await journal.register()
    await journal.season(journal.trial + "old", crops=crops)
    asked = await journal.refused("engineer", "baseline", **journal.pair())
    assert asked == (422, "report_field_mismatch")


@pytest.mark.parametrize("side", ["trial", "control"])
@pytest.mark.parametrize("missing", ["sowing_date", "season_end"])
async def test_a_running_season_without_its_dates_is_not_compared(journal, side, missing):
    await journal.register()
    await journal.season(getattr(journal, side) + "new", **{missing: None})
    asked = await journal.refused("engineer", "baseline", **journal.pair())
    assert asked == (422, "matched_seasons_must_overlap")


@pytest.mark.parametrize("missing", ["sowing_date", "season_end"])
async def test_an_earlier_season_without_its_dates_is_not_compared(journal, missing):
    await journal.register()
    await journal.season(journal.trial + "old", **{missing: None})
    asked = await journal.refused("engineer", "baseline", **journal.pair())
    assert asked == (422, "report_field_mismatch")


@pytest.mark.parametrize(
    "change",
    [
        "UPDATE farms SET timezone='nowhere' WHERE tenant_id=$1",
        "UPDATE fields SET area_ha=NULL WHERE tenant_id=$1",
    ],
)
async def test_a_field_without_its_area_or_clock_is_not_compared(journal, change):
    await journal.register()
    await journal.db.execute(change, journal.tenant)
    asked = await journal.refused("engineer", "baseline", **journal.pair())
    assert asked == (422, "report_field_mismatch")


@pytest.mark.parametrize("side", ["trial", "control"])
async def test_the_earlier_seasons_are_closed(journal, side):
    await journal.register()
    await journal.season(getattr(journal, side) + "old", status="planned")
    asked = await journal.refused("engineer", "baseline", **journal.pair())
    assert asked == (422, "previous_period_must_end_first")


@pytest.mark.parametrize("side", ["trial", "control"])
@pytest.mark.parametrize("which", ["old", "new"])
async def test_compared_seasons_share_some_days(journal, side, which):
    """One of the two seasons ran at quite another time of the year."""
    await journal.register()
    season = getattr(journal, side) + which
    days = await journal.db.fetchrow(
        "SELECT sowing_date, season_end FROM seasons WHERE season_id=$1", season
    )
    away = timedelta(days=100 if which == "old" else -100)
    moved = {name: days[name] + away for name in ("sowing_date", "season_end")}
    await journal.season(season, **moved)
    pair = journal.pair()
    if which == "old":
        key = "baseline" if side == "trial" else "control_baseline"
        pair[key]["observed_at"] = (datetime.now(UTC) - timedelta(days=265)).isoformat()
    asked = await journal.refused("engineer", "baseline", **pair)
    assert asked == (422, "matched_seasons_must_overlap")


@pytest.mark.parametrize("side", ["trial", "control"])
async def test_the_earlier_period_ends_before_either_season_starts(journal, side):
    await journal.register()
    days = await journal.db.fetchrow(
        "SELECT sowing_date FROM seasons WHERE season_id=$1", journal.trial + "new"
    )
    await journal.season(getattr(journal, side) + "old", season_end=days["sowing_date"])
    asked = await journal.refused("engineer", "baseline", **journal.pair())
    assert asked == (422, "previous_period_must_end_first")


# The recommendation and the farmer's answer


async def test_a_recommendation_waits_for_the_starting_point(journal):
    await journal.through("consent")
    _, _, order = await journal.order()
    asked = await journal.refused("engineer", "recommendation", work_order_id=order)
    assert asked == (409, "baseline_required")


@pytest.mark.parametrize(
    "stored",
    [
        {"quality_grade": "BLOCKED"},
        {"guardrail_blocked": True},
        {"status": "limited"},
        {"crop": "barley"},
        {"crop_id": "barley"},
    ],
)
async def test_a_blocked_recommendation_is_never_handed_to_the_farmer(journal, stored):
    await journal.through("baseline")
    _, _, order = await journal.order(**stored)
    asked = await journal.refused("engineer", "recommendation", work_order_id=order)
    assert asked == (409, "recommendation_context_mismatch")


@pytest.mark.parametrize(
    "change",
    [
        "UPDATE work_orders SET status='cancelled' WHERE tenant_id=$1",
        """UPDATE field_tasks SET field_id=(SELECT field_id FROM fields WHERE tenant_id=$1
            AND field_id LIKE 'c%') WHERE tenant_id=$1""",
        "UPDATE field_tasks SET season_id='another' WHERE tenant_id=$1",
        """UPDATE work_orders SET payload=payload||'{"season_id":"another"}' WHERE tenant_id=$1""",
        "UPDATE field_tasks SET source_agent='chat' WHERE tenant_id=$1",
        "UPDATE field_tasks SET source_event_type='OTHER' WHERE tenant_id=$1",
        "UPDATE field_tasks SET task_type='irrigation' WHERE tenant_id=$1",
    ],
)
async def test_only_a_delivered_live_order_with_its_own_task_is_recommended(journal, change):
    await journal.through("baseline")
    _, _, order = await journal.order()
    await journal.db.execute(change, journal.tenant)
    asked = await journal.refused("engineer", "recommendation", work_order_id=order)
    assert asked == (409, "unbound_recommendation_task")


@pytest.mark.parametrize(
    "stored",
    [
        {"delivered": False},
        {"farm": "another"},
        {"issued": "another"},
        {"season_id": "another"},
        {"season_id": None},
    ],
)
async def test_a_recommendation_was_delivered_for_this_farm_and_season(journal, stored):
    await journal.through("baseline")
    _, _, order = await journal.order(**stored)
    asked = await journal.refused("engineer", "recommendation", work_order_id=order)
    assert asked == (409, "unbound_recommendation_task")


async def test_a_follow_up_looks_at_the_compared_crop(journal, monkeypatch):
    await journal.through("baseline")
    seen = {"kind": "pest_visit", "status": "reviewed_visit", "execution_authorized": False}

    async def visit(*_, **__):
        return seen

    monkeypatch.setattr(execution_feedback, "resolve_observation", visit)
    ask = {"trap_id": "a", "telemetry_id": 1, "pin_id": "p", "follow_up_reason": "look again"}
    seen["crop_id"] = "tomato"
    refusal = (409, "reviewed_visit_required")
    assert await journal.refused("engineer", "pest_visit", **ask) == refusal
    seen["crop_id"] = "wheat"
    await journal.send("engineer", "pest_visit", **ask)


async def test_an_order_for_another_season_does_not_ride_on_its_task(journal):
    await journal.through("baseline")
    _, task, order = await journal.order()
    await journal.db.execute(
        "UPDATE field_tasks SET season_id=$2 WHERE task_id::text=$1", task, journal.trial + "new"
    )
    await journal.db.execute(
        """UPDATE work_orders SET payload=payload||'{"season_id":"another"}'
            WHERE work_order_id::text=$1""",
        order,
    )
    asked = await journal.refused("engineer", "recommendation", work_order_id=order)
    assert asked == (409, "unbound_recommendation_task")


async def test_a_recommendation_for_another_season_does_not_ride_on_its_task(journal):
    await journal.through("baseline")
    _, task, order = await journal.order(season_id="another")
    await journal.db.execute(
        "UPDATE field_tasks SET season_id=$2 WHERE task_id::text=$1", task, journal.trial + "new"
    )
    asked = await journal.refused("engineer", "recommendation", work_order_id=order)
    assert asked == (409, "unbound_recommendation_task")


async def test_a_summary_becomes_scouting_only_when_its_issuer_attested_the_season(journal):
    await journal.through("baseline")
    season = journal.trial + "new"
    summary = {
        "status": "issued",
        "headline": "low yield",
        "confidence": "high",
        "quality_grade": "HIGH",
        "predicted_yield_t_ha": 2.0,
    }
    _, _, order = await journal.order(issued=season, summary=summary)
    ask = {"work_order_id": order, "scouting_reason": "look at it"}
    refusal = (409, "recommendation_context_mismatch")
    assert await journal.refused("engineer", "recommendation", **ask) == refusal
    _, _, order = await journal.order(issued=season, attested=season, summary=summary)
    await journal.send("engineer", "recommendation", **ask | {"work_order_id": order})


async def test_a_recommendation_of_another_field_is_not_borrowed(journal):
    await journal.through("baseline")
    rec, _, _ = await journal.order(journal.control, season_id=journal.trial + "new")
    _, _, order = await journal.order()
    await journal.db.execute(
        "UPDATE work_orders SET recommendation_id=$2 WHERE work_order_id::text=$1", order, rec
    )
    asked = await journal.refused("engineer", "recommendation", work_order_id=order)
    assert asked == (409, "unbound_recommendation_task")


async def test_work_already_started_or_done_is_not_recommended(journal):
    await journal.through("baseline")
    _, task, order = await journal.order()
    moved = "UPDATE field_tasks SET status=$2 WHERE task_id::text=$1"
    await journal.db.execute(moved, task, "in_progress")
    refusal = (409, "task_not_pending")
    assert await journal.refused("engineer", "recommendation", work_order_id=order) == refusal
    await journal.finish()
    await journal.db.execute(moved, task, "pending")
    assert await journal.refused("engineer", "recommendation", work_order_id=order) == refusal


async def test_one_intervention_at_a_time_and_another_only_after_a_refusal(journal):
    await journal.through("recommend")
    refusal = (409, "intervention_already_selected")
    first = journal.work[journal.trial]
    _, _, second = await journal.order()
    assert await journal.refused("engineer", "recommendation", work_order_id=second) == refusal
    journal.work[journal.trial] = first
    await journal.answer("rejected")
    await journal.recommend()
    offered = journal.work[journal.trial]
    _, _, third = await journal.order()
    # The refusal answered the first one. The second still waits, and then is accepted.
    assert await journal.refused("engineer", "recommendation", work_order_id=third) == refusal
    journal.work[journal.trial] = offered
    await journal.answer()
    assert await journal.refused("engineer", "recommendation", work_order_id=third) == refusal


def reply(task, decision="accepted"):
    return {"task_id": task, "decision": decision, "reason": "my reason"}


@pytest.mark.parametrize("decision", ["accepted", "rejected"])
async def test_the_farmer_answers_the_pending_task_once(journal, decision):
    await journal.through("baseline")
    refusal = (409, "no_pending_recommendation")
    assert await journal.refused("farmer", "response", **reply(str(uuid4()), decision)) == refusal
    await journal.recommend()
    assert await journal.refused("farmer", "response", **reply(str(uuid4()), decision)) == refusal
    await journal.answer("rejected")
    task = journal.work[journal.trial][1]
    assert await journal.refused("farmer", "response", **reply(task, decision)) == refusal


@pytest.mark.parametrize("change", [{"status": "planned"}, {"season_end": "yesterday"}])
async def test_work_is_accepted_only_while_the_season_runs(journal, change):
    await journal.through("recommend")
    if "season_end" in change:
        change = {"season_end": (datetime.now(UTC) - timedelta(days=2)).date()}
    await journal.season(journal.trial + "new", **change)
    task = journal.work[journal.trial][1]
    refusal = (409, "inactive_season")
    assert await journal.refused("farmer", "response", **reply(task)) == refusal
    assert (await journal.read("farmer"))["pending_task_stale"]
    await journal.answer("rejected")  # saying no is always possible


@pytest.mark.parametrize("change", ["started", "reported", "another_recommendation"])
async def test_the_farmer_accepts_only_the_task_as_it_was_recommended(journal, change):
    await journal.through("recommend")
    if change == "started":
        await journal.db.execute(
            "UPDATE field_tasks SET status='in_progress' WHERE tenant_id=$1", journal.tenant
        )
    elif change == "reported":
        await journal.db.execute(
            """UPDATE work_orders SET payload=payload||'{"outcome":{"result":"achieved"}}'
                WHERE tenant_id=$1""",
            journal.tenant,
        )
    else:
        await journal.relink()
    task = journal.work[journal.trial][1]
    refusal = (409, "task_changed")
    assert await journal.refused("farmer", "response", **reply(task)) == refusal
    seen = await journal.read("farmer")
    assert seen["pending_task_stale"] and seen["pending_task_id"] == task


# The check that the work was done


async def test_the_agronomist_who_did_the_work_does_not_verify_it(journal):
    await journal.through("answer")
    await journal.finish(by="engineer")
    asked = await journal.refused("engineer", "verification", **journal.checked())
    assert asked == (409, "independent_execution_evidence_required")


@pytest.mark.parametrize(
    "outcome",
    [
        {"recorded_by": ""},
        {"evidence_ref": ""},
        {"evidence_ref": "site-note"},
        {"source": "chat"},
        {"result": "wonderful"},
        {"task_id": "another"},
        {"recommendation_id": "another"},
    ],
)
async def test_a_verified_work_report_is_complete_and_has_its_own_evidence(journal, outcome):
    await journal.through("answer")
    await journal.finish(**outcome)
    asked = await journal.refused("engineer", "verification", **journal.checked())
    assert asked == (409, "independent_execution_evidence_required")


async def test_work_of_another_recommendation_is_not_verified(journal):
    await journal.through("finish")
    await journal.relink(outcome=True)
    asked = await journal.refused("engineer", "verification", **journal.checked())
    assert asked == (409, "independent_execution_evidence_required")


async def test_only_finished_work_done_after_the_answer_is_verified(journal):
    await journal.through("finish")
    refusal = (409, "independent_execution_evidence_required")
    move = "UPDATE field_tasks SET status=$2,completed_at=$3 WHERE task_id::text=$1"
    task, now = journal.work[journal.trial][1], datetime.now(UTC)
    for status, at in (
        ("in_progress", now),
        ("completed", None),
        ("completed", now - timedelta(hours=1)),
        ("completed", now + timedelta(hours=1)),
    ):
        await journal.db.execute(move, task, status, at)
        assert await journal.refused("engineer", "verification", **journal.checked()) == refusal
    await journal.db.execute(move, task, "completed", datetime.now(UTC))
    await journal.verify()


async def test_a_verification_needs_an_accepted_task_and_is_given_once(journal):
    await journal.through("recommend")
    refusal = (409, "accepted_task_required")
    assert await journal.refused("engineer", "verification", **journal.checked()) == refusal
    await journal.answer()
    await journal.finish()
    other = journal.checked(task_id=str(uuid4()))
    assert await journal.refused("engineer", "verification", **other) == refusal
    await journal.verify("disputed")
    assert await journal.refused("engineer", "verification", **journal.checked()) == refusal


async def test_refused_work_is_not_verified(journal):
    await journal.through("recommend")
    await journal.answer("rejected")
    await journal.finish()
    asked = await journal.refused("engineer", "verification", **journal.checked())
    assert asked == (409, "accepted_task_required")


# The result


async def test_disputed_work_gives_no_result(journal):
    await journal.through("finish")
    refusal = (409, "verification_required")
    await journal.close()
    assert await journal.refused("engineer", "impact", **journal.results()) == refusal
    await journal.season(journal.trial + "new", status="active")
    await journal.verify("disputed")
    await journal.close()
    assert await journal.refused("engineer", "impact", **journal.results()) == refusal


async def test_a_result_is_read_after_the_work(journal):
    await journal.through("verify")
    await journal.close()
    early = (datetime.now(UTC) - timedelta(hours=1)).isoformat()
    current = journal.report(journal.trial, observed_at=early)
    asked = await journal.refused("engineer", "impact", **journal.results(current=current))
    assert asked == (409, "premature_outcome")


async def test_the_result_compares_the_season_named_at_the_start(journal):
    await journal.through("verify")
    await journal.close()
    control = journal.report(journal.control, "old", period_id="current", evidence_id="other")
    asked = await journal.refused("engineer", "impact", **journal.results(control=control))
    assert asked == (409, "control_changed")


async def test_a_finished_study_takes_a_review_and_nothing_else(journal):
    await journal.compared()
    refusal = (409, "study_closed")
    assert await journal.refused("engineer", "impact", **journal.results()) == refusal
    assert await journal.refused("engineer", "verification", **journal.checked()) == refusal
    assert await journal.refused("engineer", "flow_meter", run_id=str(uuid4())) == refusal
    await journal.send("reviewer", "review", verdict="reviewed", reason="checked")


@pytest.mark.parametrize(
    "change",
    [
        "UPDATE field_tasks SET completed_at=completed_at+interval '1 second' WHERE tenant_id=$1",
        "UPDATE field_tasks SET status='cancelled' WHERE tenant_id=$1",
        """UPDATE work_orders SET payload=jsonb_set(payload,'{outcome,result}','"partial"')
            WHERE tenant_id=$1""",
    ],
)
async def test_a_result_rests_on_the_work_as_it_was_verified(journal, change):
    await journal.through("verify")
    await journal.close()
    await journal.db.execute(change, journal.tenant)
    asked = await journal.refused("engineer", "impact", **journal.results())
    assert asked == (409, "stale_execution_evidence")


async def test_a_result_does_not_move_to_another_recommendation(journal):
    await journal.through("verify")
    await journal.close()
    await journal.relink()
    asked = await journal.refused("engineer", "impact", **journal.results())
    assert asked == (409, "stale_execution_evidence")


async def test_the_comparison_field_is_seen_after_the_farmers_answer(journal):
    await journal.through("recommend")
    early = datetime.now(UTC).isoformat()
    await journal.answer()
    await journal.finish()
    await journal.verify()
    await journal.close()
    against = journal.report(journal.control, observed_at=early)
    asked = await journal.refused("engineer", "impact", **journal.results(control=against))
    assert asked[0] == 422


async def test_reported_water_needs_a_meter_run(journal):
    await journal.through("verify")
    await journal.close()
    watered = journal.report(journal.trial, metered_m3=50, meter_ref=str(uuid4()))
    asked = await journal.refused("engineer", "impact", **journal.results(current=watered))
    assert asked[0] == 422


async def test_both_fields_are_reported_in_one_currency(journal):
    await journal.register()
    dollars = journal.report(journal.control, "old", currency="USD")
    asked = await journal.refused("engineer", "baseline", **journal.pair(control_baseline=dollars))
    assert asked[0] == 422


async def _seed_4r_sample(journal, zone, now, sampled_on):
    await journal.alone(f"GRANT SELECT ON lab_samples,soil_lab_results TO {journal.role}")
    await journal.db.execute(
        "UPDATE farms SET timezone=$1 WHERE tenant_id=$2::uuid AND farm_id=$3",
        zone,
        journal.tenant,
        journal.farm,
    )
    sample = "sample-" + uuid4().hex
    await journal.db.execute(
        """INSERT INTO lab_samples(sample_id,tenant_id,field_id,kind,sampled_on,
                   depth_cm_from,depth_cm_to,latitude,longitude,status,created_by)
           VALUES($1,$2::uuid,$3,'soil',$4,0,20,15,44,'approved','lab')""",
        sample,
        journal.tenant,
        journal.trial,
        sampled_on,
    )
    await journal.db.execute(
        """INSERT INTO soil_lab_results(result_id,tenant_id,sample_id,analyte,value_json,
                   unit,method_code,quality_status,observed_at,approved_by,approved_at)
           VALUES($1,$2::uuid,$3,'phosphorus_mg_kg','5'::jsonb,'mg/kg','olsen',
                  'approved',$4,'reviewer',$4)""",
        uuid4(),
        journal.tenant,
        sample,
        now - timedelta(minutes=30),
    )
    return sample


@pytest.mark.parametrize(
    ("zone", "now", "sampled_on", "expected", "sample_selected"),
    [
        ("Asia/Aden", datetime(2026, 9, 15, 23, tzinfo=UTC), date(2026, 9, 16), "available", True),
        (
            "Asia/Aden",
            datetime(2026, 9, 15, 23, tzinfo=UTC),
            date(2026, 9, 16) - timedelta(days=730),
            "available",
            True,
        ),
        (
            "Asia/Aden",
            datetime(2026, 9, 15, 23, tzinfo=UTC),
            date(2026, 9, 16) - timedelta(days=731),
            "unavailable",
            True,
        ),
        (
            "America/Lima",
            datetime(2026, 9, 16, 1, tzinfo=UTC),
            date(2026, 9, 16),
            "unavailable",
            False,
        ),
        (None, None, None, "available", True),
        ("invalid-zone", None, None, "available", True),
    ],
)
async def test_stored_field_4r_uses_farm_day_live(
    journal, monkeypatch, zone, now, sampled_on, expected, sample_selected
):
    """Actual owner data, tenant connection, farm day and HTTP guard; no fake pool."""
    from api.routers import nutrients
    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient

    now = now or datetime.now(UTC)
    sampled_on = sampled_on or now.date() - timedelta(days=1)
    sample = await _seed_4r_sample(journal, zone, now, sampled_on)

    class FrozenDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return now.astimezone(tz)

    monkeypatch.setattr(nutrients, "datetime", FrozenDateTime, raising=False)
    app = FastAPI()
    app.include_router(nutrients.router)
    app.dependency_overrides[platform_runtime.get_current_user] = lambda: journal.user("manager")
    url = "/api/v1/nutrients/4r-plan"

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        result = await client.post(url, params={"field_id": journal.trial})
        assert result.status_code == 200, result.text
        plan = result.json()
        assert plan["status"] == expected
        # A future-local-day sample must be excluded by SQL, not just labelled stale
        # by the planner. An old sample remains identified but yields no advice.
        assert plan["sample_id"] == (sample if sample_selected else None)
        if expected == "available":
            assert plan["sampled_on"] == sampled_on.isoformat()
            assert plan["evidence_ids"]["p_ppm"]
        else:
            assert plan["plan"] == []
            assert plan["evidence_ids"] == {}
        # Preserve the no-sample outcome and stored-input guard for legacy zones too.
        empty = await client.post(url, params={"field_id": journal.control})
        assert empty.status_code == 200 and empty.json()["status"] == "unavailable"
        mixed = await client.post(url, params={"field_id": journal.trial}, json={"p_ppm": 5})
        assert mixed.status_code == 422
        app.dependency_overrides[platform_runtime.get_current_user] = lambda: UserSchema(
            "other", str(uuid4()), UserRole.MANAGER, "other"
        )
        denied = await client.post(url, params={"field_id": journal.trial})
        assert denied.status_code == 404, denied.text


@pytest.mark.parametrize(
    ("zone", "now", "sampled_on", "refusal"),
    [
        ("Asia/Aden", datetime(2026, 9, 15, 23, tzinfo=UTC), date(2026, 9, 16), None),
        (
            "Asia/Aden",
            datetime(2026, 9, 15, 23, tzinfo=UTC),
            date(2026, 9, 16) - timedelta(days=730),
            None,
        ),
        (
            "Asia/Aden",
            datetime(2026, 9, 15, 23, tzinfo=UTC),
            date(2026, 9, 16) - timedelta(days=731),
            "current_usable_sample_required",
        ),
        (
            "America/Lima",
            datetime(2026, 9, 16, 1, tzinfo=UTC),
            date(2026, 9, 16),
            "current_approved_sample_required",
        ),
    ],
)
async def test_extension_soil_plan_uses_farm_day_live(journal, zone, now, sampled_on, refusal):
    """The extension resolver uses the same actual approved rows and farm-local day."""
    from api.task_irrigation_observations import SoilPlan, resolve_observation

    local_day = now.astimezone(ZoneInfo(zone)).date()
    await journal.season(
        journal.trial + "new",
        sowing_date=local_day - timedelta(days=15),
        season_end=local_day + timedelta(days=15),
    )
    sample = await _seed_4r_sample(journal, zone, now, sampled_on)
    async with platform_runtime.tenant_connection(journal.user("manager"), read_only=True) as conn:

        async def resolve():
            return await resolve_observation(
                conn,
                SoilPlan(kind="soil_plan", sample_id=sample),
                tenant_id=journal.tenant,
                field_id=journal.trial,
                season_id=journal.trial + "new",
                now=now,
            )

        if refusal:
            # Future-local samples are excluded by the owner SQL, and stale
            # approved samples are selected but cannot produce a current plan.
            with pytest.raises(ValueError, match=f"^{refusal}$"):
                await resolve()
        else:
            result = await resolve()
            assert result["status"] == "advisory"
            assert result["nutrient_plan"]["sampled_on"] == sampled_on.isoformat()
            assert result["nutrient_plan"]["sample_id"] == sample
            assert result["nutrient_plan"]["evidence_ids"]["p_ppm"]
            assert result["execution_authorized"] is False


@pytest.mark.parametrize("conflict", ["energy", "factor"])
async def test_baseline_conflicting_period_references_do_not_lock_the_journal(journal, conflict):
    await journal.register()
    pair = journal.pair()
    ref = uuid4()
    left, right = pair["baseline"], pair["control_baseline"]
    if conflict == "factor":
        left.update(factor_ref=str(ref), grid_kg_co2e_per_kwh=0.25)
        right.update(factor_ref=ref.hex, grid_kg_co2e_per_kwh=0.5)
    else:
        left.update(energy_ref=str(ref), energy_kwh=10)
        right.update(energy_ref=ref.hex, energy_kwh=12)
    assert await journal.refused("engineer", "baseline", **pair) == (
        422,
        "invalid_extension_evidence",
    )
    await journal.baseline()


async def test_registered_trial_reports_network_only_to_owner(journal):
    await journal.register(trial_arm="B")
    owner = await journal.read("owner")
    assert owner["cohort"]["network"]["lead_count"] == 1
    assert owner["cohort"]["comparison"]["status"] == "blocked"
    assert "cohort" not in await journal.read("farmer")
