"""api/irrigation_state_guard.py — بوّابة اتّساق/نضارة حالة الريّ (WS-D.2) — نقيّة.

قبل إنتاج توصية ريّ مُثراة تلقائيّاً من حالة الحقل (دفتر المياه + بارامترات التربة)،
يجب التحقّق صراحةً — لا قصّ صامت، لا استبدال صفر للنقص:

  • الاكتمال: غياب Dr أو TAW ⇒ ``insufficient_data`` (مفقود ≠ صفر؛ لا تُختلَق قيمة).
  • الاتّساق: ``0 ≤ Dr ≤ TAW`` (الاستنزاف لا يتجاوز الماء المتاح الكلّيّ). تجاوز Dr
    لـTAW (اختلاف طوابع زمنيّة/خطأ تسوية) ⇒ ``inconsistent_state`` والتوصية
    **unavailable** — ولا يُقصّ Dr صامتاً إلى TAW.
  • النضارة: عمر دفتر المياه ≤ عتبة؛ أقدم ⇒ قيدٌ مُعلَن (``stale_water_ledger``) لا
    حجب (استنزاف قديم يبقى إشارة مع تحذير صريح).
  • مصدر TAW: يُعلَن (مختبر/نسيج/افتراضيّ محصول) — غير المُعايَر يُوسَم قيداً.

نقيّة حتميّة (لا I/O، لا وصول env) — كلّ المدخلات تُمرَّر صراحةً؛ تُختبَر بلا قاعدة.
"""

from __future__ import annotations

import json
import logging
from contextlib import contextmanager
from datetime import UTC, date, datetime

from fastapi import HTTPException

from api.canonical_as_applied_irrigation import RUN_LENGTH_UNCERTAIN
from api.farm_scope import person_uuid
from api.irrigation_commissioning_runtime import newest_commissioning_records
from api.water_ledger_auto import expert_fraction_version, ledger_notes_from_decision
from shared import automatic_irrigation_run as automatic_run
from shared.agronomy.numeric_validation import MIN_APPLICATION_EFFICIENCY
from shared.contracts.soil.moisture_policy import WATER_LEDGER_MAX_AGE_HOURS

_LOG = logging.getLogger("sahool.irrigation.supply")

# نضارة دفتر المياه الافتراضيّة (ساعات) — استنزاف أقدم منها يقود قراراً حاضراً بحذر.
# القيمة من السياسة المشتركة (shared/contracts/soil/moisture_policy.py)؛ وفي المنصّة
# يستوردها canonical_water_state وwater_twin وfield_state_projection من هنا (لا نسخ موازية).
DEFAULT_MAX_LEDGER_AGE_HOURS = WATER_LEDGER_MAX_AGE_HOURS

# The newest ledger row and its age. The age runs from the EARLIER of the row's last write and
# the end of its ledger day in the LEDGER's time zone ($2): a row rewritten after its day (a
# past-day rebuild, a forecast-rain reconciliation) keeps the age of the day it represents.
# Measured before: age came from updated_at alone, so rebuilding a four-day-old row made it pass
# the 72 h limit; a UTC day end then read an Aden day as three hours younger than it is.
LATEST_LEDGER_ROW_SQL = (
    "SELECT depletion_mm, confidence, soil_moisture_pct, ledger_date, decision, taw_mm, raw_mm,"
    " ledger_id, updated_at,"
    " EXTRACT(EPOCH FROM (now() - LEAST(updated_at,"
    " (ledger_date + 1)::timestamp AT TIME ZONE $2))) / 3600.0 AS age_hours"
    " FROM water_ledger WHERE field_id = $1 AND ledger_date <= $3"
    " AND (ledger_date < $3 OR COALESCE(depletion_mm, NULLIF(irrigation_mm, 0), NULLIF(rain_mm, 0)) IS NOT NULL)"
    " ORDER BY ledger_date DESC LIMIT 1"
)

LIMIT_DEPLETION_UPPER_BOUND = "applied_water_unknown_depletion_is_upper_bound"
LIMIT_DEPLETION_UNBOUNDED = "applied_water_unknown_and_forecast_rain_depletion_unbounded"
LIMIT_NOT_DUE_UNPROVEN = "not_due_unproven_forecast_rain"


async def fetch_latest_ledger_row(conn, field_id: str):
    """The field's newest ledger row, aged against the ledger's own day boundary."""
    from api.water_ledger_compute import last_entry_day, ledger_timezone

    return await conn.fetchrow(LATEST_LEDGER_ROW_SQL, field_id, ledger_timezone(), last_entry_day())


def unknown_applied_water_state(
    depletion_mm, forecast_rain, applied_limitations, taw_source
) -> tuple[dict, float | None]:
    """The no-advice state when the chain holds unknown irrigation, and its upper bound.

    Unknown irrigation alone pushes the true depletion DOWN, so the computed value is an upper
    bound. Unconfirmed forecast rain pushes it UP. With both, the value bounds nothing: no
    upper bound is published and both causes are named.
    """
    from api.water_ledger_auto import FORECAST_RAIN_LIMITATION

    if forecast_rain is not None:
        limitations = [LIMIT_DEPLETION_UNBOUNDED, *applied_limitations, FORECAST_RAIN_LIMITATION]
        upper = None
    else:
        limitations = [LIMIT_DEPLETION_UPPER_BOUND, *applied_limitations]
        upper = round(float(depletion_mm), 2)
    state = {
        "status": "insufficient_data",
        "available": False,
        "limitations": limitations,
        "depletion_fraction": None,
        "taw_source": taw_source,
    }
    return state, upper


def forecast_rain_bound_state(state: dict, forecast_rain, raw_fraction=None) -> dict:
    """Name unconfirmed forecast rain on an available state; the verdict is judged later.

    Whether "not due" is withheld depends on the policy's own trigger, so it is decided on
    ``recommend_irrigation``'s result (:func:`withhold_unproven_not_due`), not here.
    """
    if forecast_rain is None or not state.get("available"):
        return state
    from api.water_ledger_auto import FORECAST_RAIN_LIMITATION

    return {**state, "limitations": [*state["limitations"], FORECAST_RAIN_LIMITATION]}


def withhold_unproven_not_due(rec: dict, forecast_rain) -> bool:
    """A "defer, below trigger" verdict computed on a balance that credits unconfirmed rain.

    If the forecast rain did not fall the field is drier than shown, so "not due" is unproven
    and withheld; a verdict past the policy's own trigger (``should_irrigate``) stands. The
    trigger is ``recommend_irrigation``'s (policy fraction x RAW in mm), so both paths agree.
    """
    return (
        forecast_rain is not None
        and rec.get("should_irrigate") is False
        and rec.get("trigger_reason") == "defer_below_trigger"
    )


def unavailable_candidate(status, field_id, season_id, inputs, evidence_ids, limitations) -> dict:
    """The field route's no-recommendation response (fail-closed, limitations named)."""
    return {
        "status": status,
        "field_id": field_id,
        "season_id": season_id,
        "inputs": inputs,
        "recommendation": None,
        "ownership": "recommendation_candidate → decision-service",
        "confidence": None,
        "evidence_ids": evidence_ids,
        "limitations": limitations,
        "calibrated": False,
    }


LIMIT_STALE_WATER_LEDGER = "stale_water_ledger"
LIMIT_WATER_LEDGER_DATE_UNPROVEN = "water_ledger_date_unproven"
LIMIT_WATER_LEDGER_DATE_IN_FUTURE = "water_ledger_date_in_future"


def _as_ledger_date(value: object) -> date | None:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, str) and value.strip():
        try:
            return date.fromisoformat(value.strip()[:10])
        except ValueError:
            return None
    return None


def ledger_row_age_hours(day: date, now: datetime) -> float:
    """Hours since the ledger day began: negative for a day not begun."""
    from api.water_ledger_compute import ledger_day_start

    return (now - ledger_day_start(day)).total_seconds() / 3600.0


def water_ledger_row_freshness(
    ledger_date: object,
    now: datetime,
    *,
    max_age_hours: float = DEFAULT_MAX_LEDGER_AGE_HOURS,
) -> dict:
    """هل صفّ الدفتر حاضرٌ بما يكفي ليُعامَل حالةً جارية؟ — نقيّة، fail-closed.

    العمر = ``now`` − بداية ``ledger_date`` بتوقيت الدفتر (نفس اصطلاح
    ``canonical_water_state``). تاريخ مفقود/غير صالح ⇒ غير مُثبَت؛ تاريخ في
    المستقبل ⇒ لا يُثبت شيئاً؛ أقدم من العتبة ⇒ قديم. في الثلاث ``current=False``
    والقيد مُعلَن — المستهلك يعامل الصفّ غير متاح لا حالة حاضرة.

    Returns: ``{"current": bool, "age_hours": float|None, "limitation": str|None,
    "max_age_hours": float}``.
    """
    d = _as_ledger_date(ledger_date)
    if d is None:
        return {
            "current": False,
            "age_hours": None,
            "limitation": LIMIT_WATER_LEDGER_DATE_UNPROVEN,
            "max_age_hours": max_age_hours,
        }
    now_aware = now if now.tzinfo is not None else now.replace(tzinfo=UTC)
    age_hours = ledger_row_age_hours(d, now_aware)
    if age_hours < 0:
        limitation: str | None = LIMIT_WATER_LEDGER_DATE_IN_FUTURE
    elif age_hours > max_age_hours:
        limitation = LIMIT_STALE_WATER_LEDGER
    else:
        limitation = None
    return {
        "current": limitation is None,
        "age_hours": round(age_hours, 2),
        "limitation": limitation,
        "max_age_hours": max_age_hours,
    }


# مصادر TAW التي تُعدّ غير مُعايَرة يمنيّاً (تُوسَم قيداً على الثقة، لا تحجب).
_UNCALIBRATED_TAW_SOURCES = frozenset({None, "texture_fallback", "crop_default", "model_estimate"})


def current_ledger_row(
    latest_row: dict | None,
    now: datetime,
    *,
    max_age_hours: float = DEFAULT_MAX_LEDGER_AGE_HOURS,
) -> tuple[dict | None, dict | None, list[str]]:
    """أحدث صفّ دفتر (``ORDER BY ledger_date DESC LIMIT``) كحالة حاضرة أو لا شيء — نقيّة.

    يُرجِع ``(row_or_None, freshness_or_None, limitations)``: صفٌّ غير حاضر (قديم/بلا
    تاريخ/مستقبليّ) يُستبدَل بـ``None`` فلا يبذر حالةً جارية، وقيده في ``limitations``.
    """
    if not latest_row:
        return None, None, []
    freshness = water_ledger_row_freshness(
        latest_row.get("ledger_date"), now, max_age_hours=max_age_hours
    )
    if freshness["current"]:
        return latest_row, freshness, []
    return None, freshness, [freshness["limitation"]]


def assess_irrigation_state(
    *,
    depletion_mm: float | None,
    taw_mm: float | None,
    ledger_age_hours: float | None = None,
    taw_source: str | None = None,
    max_ledger_age_hours: float = DEFAULT_MAX_LEDGER_AGE_HOURS,
) -> dict:
    """يُقيّم صلاحيّة حالة الماء لإنتاج توصية ريّ — نقيّ، fail-closed، لا قصّ.

    Returns dict:
        ``status`` (recommendation_ready | insufficient_data | inconsistent_state) ·
        ``available`` (bool: هل يجوز إنتاج توصية) · ``limitations`` (قائمة أسباب مُعلَنة) ·
        ``depletion_fraction`` (Dr/TAW أو None) · ``taw_source``.
    """
    # (1) الاكتمال — مفقود ليس صفراً.
    missing = []
    if depletion_mm is None:
        missing.append("missing_depletion_mm")
    if taw_mm is None:
        missing.append("missing_taw_mm")
    if missing:
        return {
            "status": "insufficient_data",
            "available": False,
            "limitations": missing,
            "depletion_fraction": None,
            "taw_source": taw_source,
        }

    dr = float(depletion_mm)
    taw = float(taw_mm)

    # (2) الاتّساق — 0 ≤ Dr ≤ TAW، بلا قصّ صامت.
    if taw <= 0 or dr < 0 or dr > taw:
        reason = "depletion_exceeds_taw" if (taw > 0 and dr > taw) else "invalid_depletion_or_taw"
        return {
            "status": "inconsistent_state",
            "available": False,
            "limitations": [reason],
            "depletion_fraction": (round(dr / taw, 3) if taw > 0 else None),
            "taw_source": taw_source,
        }

    # (3) قيود لا تحجب (نضارة + معايرة TAW).
    limitations: list[str] = []
    if ledger_age_hours is not None and ledger_age_hours > max_ledger_age_hours:
        limitations.append(LIMIT_STALE_WATER_LEDGER)
    if taw_source in _UNCALIBRATED_TAW_SOURCES:
        limitations.append("taw_uncalibrated")

    return {
        "status": "recommendation_ready",
        "available": True,
        "limitations": limitations,
        "depletion_fraction": round(dr / taw, 3),
        "taw_source": taw_source,
    }


#: TAW basis label for a ledger row computed on the canonical root zone.
LEDGER_TAW_SOURCE_ROOT_ZONE = "canonical_root_zone_profile"
CLIENT_ROOT_DEPTH_IGNORED = (
    "client_root_depth_ignored — the trigger uses the TAW/RAW the water ledger computed its "
    "depletion on; a request root depth cannot change that basis."
)


def ledger_trigger_basis(ledger_row, client_root_depth_m=None) -> dict | None:
    """The TAW/RAW the water ledger used for the depletion it reports, or ``None``.

    The field recommendation recomputed TAW from texture with a 0.6 m default (or the
    request's ``root_depth_m``) and p=0.5, while the ledger's Dr was computed on the canonical
    root zone with the crop's Table-22 p: the same field read "irrigate now" on the route and
    "not due" in the ledger, and a client root depth flipped the trigger. The stored
    ``taw_mm``/``raw_mm`` are the basis Dr is consistent with; a client depth is ignored.
    A ledger row whose notes declare ``root_zone_texture_fallback`` keeps an uncalibrated
    source. Rows without both values (legacy, manual) give ``None``.
    """
    if not ledger_row:
        return None
    taw, raw = ledger_row.get("taw_mm"), ledger_row.get("raw_mm")
    try:
        taw, raw = float(taw), float(raw)
    except (TypeError, ValueError):
        return None
    if not (taw > 0 and 0 < raw <= taw):
        return None
    decision = ledger_row.get("decision")
    fallback = isinstance(decision, str) and "root_zone_texture_fallback" in decision
    limitations = []
    if client_root_depth_m is not None:
        limitations.append(CLIENT_ROOT_DEPTH_IGNORED)
    return {
        "taw_mm": taw,
        "raw_fraction": round(raw / taw, 3),
        "taw_source": "texture_fallback" if fallback else LEDGER_TAW_SOURCE_ROOT_ZONE,
        "root_zone_texture_fallback": fallback,
        "raw_calibration_version": expert_fraction_version(decision),
        "limitations": limitations,
    }


def ledger_expert_fraction(ledger_row) -> float | None:
    """RAW/TAW of a row whose threshold is, or may be, an expert's activation; else ``None``.

    Read from the row, not from the activation as it is now: the balance and its threshold then
    stay one statement until the worker computes the next day. A person's remark on the worker's
    row replaces (or empties) the notes that named the activation, and its threshold stays: the
    row's own fraction is used then too.
    """
    row = dict(ledger_row)
    decision = row.get("decision")
    if ledger_notes_from_decision(decision) is not None and not expert_fraction_version(decision):
        return None
    basis = ledger_trigger_basis(row, None)
    return basis["raw_fraction"] if basis else None


def apply_ledger_trigger_basis(basis: dict, sw: dict, soil_prov: dict):
    """(taw_mm, taw_source, sw, soil_prov) with the ledger's own TAW/RAW as the trigger basis."""
    taw_source = basis["taw_source"]
    sw = {**sw, "raw_fraction": basis["raw_fraction"]}
    soil_prov = {
        **soil_prov,
        "taw": {"source": taw_source},
        "limitations": [*soil_prov["limitations"], *basis["limitations"]],
        **({} if basis["root_zone_texture_fallback"] else {"confidence_penalty": 0.0}),
        **(
            {"raw": {"source": "expert_activation", "version": basis["raw_calibration_version"]}}
            if basis.get("raw_calibration_version")
            else {}
        ),
    }
    return basis["taw_mm"], taw_source, sw, soil_prov


# Moved from routers/irrigation_recommendation.py (router size ceiling); the router re-exports it.
async def persist_manual_specification(conn, source: dict, user_id: str) -> None:
    """Append-only v185 storage; deterministic identity makes retries harmless.

    The identity is in two unique keys. Two equal requests at once may meet on either, so the
    conflict names neither.
    """
    spec = source["specification"]
    await conn.execute(
        """INSERT INTO irrigation_system_specifications
           (specification_id,tenant_id,field_id,season_id,system_id,specification,content_digest,created_by)
           VALUES ($1,$2::uuid,$3,$4,$5,$6::jsonb,$7,$8::uuid)
           ON CONFLICT DO NOTHING""",
        "manual_spec_" + source["specification_digest"],
        spec["tenant_id"],
        source["field_id"],
        source["season_id"],
        source["system_id"],
        json.dumps(spec),
        source["specification_digest"],
        person_uuid(spec["tenant_id"], user_id),
    )


@contextmanager
def named_conflict():
    """A ``ValueError`` that names an evidence problem is this request's 409, under that name."""
    try:
        yield
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


# ── Automatic run (ADR-0060): what the records hold about the field, its valve and its flow ──
_FIELD_AREA_SQL = "SELECT area_ha FROM fields WHERE field_id = $1 AND tenant_id = $2::uuid"
_FIELD_VALVES_SQL = """
SELECT v.valve_id, v.device_id,
       (SELECT count(*) FROM irrigation_valves o
         WHERE o.tenant_id = v.tenant_id AND o.device_id = v.device_id)::int AS valves_on_device,
       -- Since when this valve, field and actuator belong together (v321; before it, the row's age).
       GREATEST(v.created_at, (to_jsonb(v)->>'binding_changed_at')::timestamptz) AS bound_since
  FROM irrigation_valves v
 WHERE v.field_id = $1 AND v.tenant_id = $2::uuid
 ORDER BY v.valve_id
"""
# The newest metered run of this valve: its actuator, on its field, begun after the two were joined
# (a run names the actuator, which may have moved another valve before), and long enough to show a
# flow. ``irrigation_valves.flow_rate_lpm`` and
# ``fields.flow_rate_m3h`` are typed by hand and prove nothing, so they are never read here. The
# volume is read from the snapshot: the truth's ``actual_volume_m3`` column is not written.
# A run whose confirmed interval may be longer than its water ran ($8) shows no flow: read as one,
# it would be too small, and the opening computed from it too long.
# An opening of the run being checked ($9) is no newer proof of its own flow: without that, a run would
# stop itself once its first opening was measured.
# v334 keeps these rows from being changed; both are still read whole and checked against the
# digests they were written with, so that a changed one proves nothing where v334 is missing.
_VALVE_METERED_RUN_SQL = """
SELECT r.id::text AS run_id, r.field_id, r.actuator_device_id,
       t.snapshot->>'volume_quality' AS volume_quality,
       (t.snapshot->>'actual_volume_m3')::float8 AS volume_m3,
       t.actual_runtime_minutes AS runtime_minutes, t.actual_end_at AS measured_at,
       t.as_applied_digest::text AS as_applied_digest,
       to_jsonb(t) AS truth_row, to_jsonb(r) AS run_row
  FROM canonical_as_applied_irrigation_truths t
  JOIN as_applied_irrigation_runs r ON r.tenant_id = t.tenant_id AND r.id = t.run_id
 WHERE t.tenant_id = $1::uuid AND r.field_id = $2 AND r.actuator_device_id = $3
   AND r.execution_plan_id IS DISTINCT FROM $9
   AND r.application_profile = 'fixed_block_valve'
   AND t.status = 'verified' AND t.verification_status = 'verified'
   AND t.snapshot->>'volume_quality' = $4 AND t.actual_end_at IS NOT NULL
   AND t.actual_start_at > $5
   AND t.actual_runtime_minutes >= $6 AND (t.snapshot->>'actual_volume_m3')::float8 >= $7
   AND NOT t.limitations ?| $8::text[]
 ORDER BY t.actual_end_at DESC, t.created_at DESC
 LIMIT 1
"""


def _as_recorded(run_row, truth_row) -> bool:
    """The metered run is what was written: no row of it was changed since (ADR-0060)."""
    from api.irrigation_closed_loop_runtime import run_is_as_recorded

    run, truth = (json.loads(row) if isinstance(row, str) else row for row in (run_row, truth_row))
    try:
        for row, names in (
            (run, ("planned_start_at", "planned_end_at", "created_at")),
            (truth, ("actual_start_at", "actual_end_at")),
        ):
            row.update({name: datetime.fromisoformat(row[name]) for name in names if row.get(name)})
        if run_is_as_recorded(run, truth):
            return True
    except ValueError:  # 'infinity' is a time to the database only
        pass
    _LOG.error("metered_run_changed_after_it_was_recorded run_id=%s", run.get("id"))
    return False


async def recorded_run_equipment(
    conn, tenant_id: str, field_id: str, *, own_plan_id: str | None = None
) -> dict:
    """The recorded efficiency, area, valves and flow evidence; nothing assumed for what is absent.

    The flow evidence is the newest of two kinds: a metered run of the valve's actuator, and an
    approved commissioning test of the valve (v321). An older proof never answers for a newer one
    that expired. The soak is the newest record for the field; withdrawn, there is none.
    """
    area = await conn.fetchval(_FIELD_AREA_SQL, field_id, tenant_id)
    valves = [dict(row) for row in await conn.fetch(_FIELD_VALVES_SQL, field_id, tenant_id)]
    records = await newest_commissioning_records(conn, tenant_id, field_id)
    proofs = []
    if len(valves) == 1 and valves[0]["device_id"]:
        run = await conn.fetchrow(
            _VALVE_METERED_RUN_SQL,
            tenant_id,
            field_id,
            valves[0]["device_id"],
            automatic_run.FLOW_VOLUME_QUALITY,
            valves[0]["bound_since"],
            automatic_run.FLOW_RUN_MIN_MINUTES,
            automatic_run.FLOW_RUN_MIN_M3,
            list(RUN_LENGTH_UNCERTAIN),
            own_plan_id,
        )
        test = records["flow"].get(valves[0]["valve_id"])
        if test is not None:
            proofs.append(
                {
                    "kind": "commissioning_test",
                    "test_id": test.record_id,
                    "valve_id": test.valve_id,
                    "field_id": test.field_id,
                    "actuator_device_id": test.actuator_device_id,
                    "instrument": test.instrument,
                    "volume_m3": test.measured_volume_m3,
                    "duration_sec": test.duration_sec,
                    "measured_at": test.tested_at,
                    "recorded_by": test.recorded_by,
                    "approved_by": test.approved_by,
                    "test_digest": test.content_digest,
                    "in_force": test.state == "in_force",
                }
            )
        if run is not None:
            run = dict(run)
            intact = _as_recorded(run.pop("run_row"), run.pop("truth_row"))
            if run["measured_at"].tzinfo is None:  # how the driver gives 'infinity'
                run["measured_at"] = run["measured_at"].replace(tzinfo=UTC)
            proof = {"kind": "metered_run", "valve_id": valves[0]["valve_id"], **run}
            proofs.append({**proof, "in_force": intact})
    # The newest one speaks. A withdrawn test newer than a metered run leaves no proof: that run is
    # what somebody chose to measure again, perhaps after the valve was changed.
    evidence = max(proofs, key=lambda proof: proof["measured_at"], default=None)
    if evidence is not None and not evidence.pop("in_force", True):
        evidence = None
    if evidence is not None:
        evidence["measured_at"] = evidence["measured_at"].isoformat()
    soak = records["soak"].get(field_id)
    return {
        "application_efficiency": await field_application_efficiency(conn, field_id),
        "irrigated_area_ha": None if area is None else float(area),
        "valves": valves,
        "flow_evidence": evidence,
        "soak_evidence": None
        if soak is None or soak.state != "in_force"
        else {
            "record_id": soak.record_id,
            "field_id": soak.field_id,
            "soak_sec": soak.soak_sec,
            "set_by": soak.recorded_by,
            "set_at": soak.recorded_at.isoformat(),
            "reason": soak.reason,
            "record_digest": soak.content_digest,
        },
    }


async def seal_automatic_source(connect, intent, *, tenant_id: str, field_id: str, **water) -> dict:
    """Read the run's equipment and seal its numbers, or refuse by name (409)."""
    from api.irrigation_engineering_workspace import build_automatic_source

    async with connect() as conn:
        equipment = await recorded_run_equipment(conn, tenant_id, field_id)
        minimum = await farm_efficiency_minimum(conn, tenant_id, field_id)
    with named_conflict():
        if short := below_farm_minimum(equipment["application_efficiency"], minimum):
            raise ValueError(f"automatic_{short}")
        return build_automatic_source(
            intent=intent, tenant_id=tenant_id, field_id=field_id, equipment=equipment, **water
        )


async def changed_run_evidence(
    connect, source: dict, *, tenant_id: str, field_id: str, own_plan_id: str | None = None
) -> list:
    """What a sealed run rests on that the records no longer say: withdrawn, replaced or changed.

    Read when somebody approves the run and before each of its openings (``own_plan_id``), not when
    it is planned. No lock: a withdrawal committed after this read is not seen here.
    """
    from api.irrigation_engineering_workspace import _sealed, _single_valve, digest

    async with connect() as conn:
        equipment = await recorded_run_equipment(conn, tenant_id, field_id, own_plan_id=own_plan_id)
    flow, soak = equipment["flow_evidence"], equipment["soak_evidence"]
    flow = flow and digest(_sealed(flow, automatic_run.FLOW_EVIDENCE_KEYS[flow["kind"]]))
    soak = soak and digest(_sealed(soak, automatic_run.SOAK_EVIDENCE_KEYS))
    try:
        valve = _single_valve(equipment["valves"])
    except ValueError:
        valve = None
    holds = {
        "irrigated_area_ha": equipment["irrigated_area_ha"] == source.get("irrigated_area_ha"),
        "application_efficiency": equipment["application_efficiency"]
        == source.get("application_efficiency"),
        "valve": valve == (source.get("valve_id"), source.get("actuator_device_id")),
        "flow_evidence": flow is not None and flow == source.get("flow_evidence_digest"),
        # One opening uses no soak: none was sealed, and none has to be in force.
        "soak_evidence": source.get("soak_evidence_digest") in (None, soak),
    }
    return [name for name, still in holds.items() if not still]


async def sealed_run_source(
    *,
    tenant_id: str,
    field_id: str,
    dispatch_authorization_id: str | None,
    execution_plan_id: str | None,
    run_opening: int | None,
) -> dict | str | None:
    """What decision-service holds of the sealed run this opening belongs to (ADR-0060).

    ``None``: the opening is of an ordinary plan. A name: it may not open. ``HTTPException`` when the
    owner does not answer, or when an actuator that does not name the plan asks while runs may open:
    nothing could tell whether its opening belongs to one.
    """
    from api.decision_service_client import get_execution_plan_state

    if execution_plan_id is None:
        named = run_opening is not None
        if named or (dispatch_authorization_id and automatic_run.automatic_runner_enabled()):
            raise HTTPException(503, "water_preopen_unavailable")
        return None
    if run_opening is None and not automatic_run.automatic_runner_enabled():
        return None
    try:
        state = await get_execution_plan_state(execution_plan_id, tenant_id=tenant_id)
    except HTTPException as exc:  # unknown there, or no answer: not this field's 404
        raise HTTPException(503, "water_preopen_unavailable") from exc
    if str(state.get("operation_type") or "").strip().lower() != automatic_run.OPERATION:
        return None if run_opening is None else automatic_run.NOT_IN_FORCE
    source = state.get("automatic_run_source")
    if (
        run_opening is None
        or state.get("bound") is not True
        or state.get("field_id") != field_id
        or not dispatch_authorization_id
        or state.get("dispatch_authorization_id") != dispatch_authorization_id
    ):
        return automatic_run.NOT_IN_FORCE
    if not isinstance(source, dict) or not source.keys() >= set(automatic_run.RECHECKED_KEYS):
        raise HTTPException(503, "water_preopen_unavailable")  # an older decision-service
    return source


#: Half the last digit of ``fields.irrigation_efficiency_pct`` (NUMERIC(5,2) percent), as a
#: fraction: a declared 0.6667 is the recorded 66.67 %, a declared 0.67 is not.
_EFFICIENCY_ROUNDING = 0.00005 + 1e-9
_CORRECT_THE_RECORD = "correct the irrigation efficiency on the field's record"


def efficiency_problem(efficiency: float | None) -> str | None:
    """Why this application efficiency (a fraction) cannot turn a net depth into a pumped one."""
    if efficiency is None:
        return "application_efficiency_unknown"
    if efficiency < MIN_APPLICATION_EFFICIENCY:
        return "application_efficiency_implausible"
    return None


async def field_application_efficiency(conn, field_id: str) -> float | None:
    """The one efficiency of a run: the field's record, which the ledger booking also reads."""
    from api.irrigation_closed_loop_runtime import (
        _FIELD_EFFICIENCY_SQL,
        application_efficiency_fraction,
    )

    return application_efficiency_fraction(await conn.fetchval(_FIELD_EFFICIENCY_SQL, field_id))


def _refuse_a_second_efficiency(declared: float, recorded: float | None) -> None:
    """A declared system plans with its own efficiency; the ledger books with the field's.

    With two values the ledger books water the soil never got (declared 0.60, recorded 80 %: a
    third too much), and without a record it books nothing after the water is gone. So the two must
    agree before there is a decision to approve.
    """
    if problem := efficiency_problem(declared):
        reason = f"manual_{problem} — {declared:.2%} was declared; give a fraction such as 0.75"
    elif recorded is None:
        reason = (
            "manual_field_efficiency_missing — the field has no irrigation efficiency on record, "
            f"so the water applied could not be booked; {_CORRECT_THE_RECORD} first"
        )
    elif abs(declared - recorded) > _EFFICIENCY_ROUNDING:
        reason = (
            f"manual_efficiency_differs_from_field_record — {declared:.2%} was declared and the "
            f"field's record says {recorded:.2%}; {_CORRECT_THE_RECORD}, or declare the same value"
        )
    else:
        return
    raise HTTPException(status_code=409, detail=reason)


async def farm_efficiency_minimum(conn, tenant_id: str, field_id: str) -> dict | None:
    """The lowest application efficiency the farm accepts for the field's irrigation method.

    ``None`` when the farm set none for it (ADR-0064). ``{"minimum": …, "method": …}`` when it did,
    ``{"problem": …}`` when nobody can tell: the settings were not read, or some method has a
    minimum and the field's method is unknown.
    """
    from api.field_context import active_season_row, field_irrigation_type
    from api.irrigation_method import normalize_method
    from shared.agronomy.agronomic_settings import (
        AGRONOMIC_SETTINGS,
        MINIMUM_EFFICIENCY,
        read_settings,
    )

    keys = {
        key.removeprefix(MINIMUM_EFFICIENCY): key
        for key in AGRONOMIC_SETTINGS
        if key.startswith(MINIMUM_EFFICIENCY)
    }
    broken: set = set()
    try:
        found = await read_settings(conn, tenant_id, field_id, keys.values(), broken=broken)
        if not found and not broken:
            return None
        season = await active_season_row(conn, field_id)
        named = await field_irrigation_type(conn, field_id, season)
    except Exception:  # noqa: BLE001 -- said by name; the caller decides what that stops
        _LOG.exception("Minimum irrigation efficiency not read for field %s", field_id)
        return {"problem": "farm_efficiency_minimum_unread"}
    if named == "rainfed":
        return None
    method = named if named in keys else normalize_method(named)[0]
    if method not in keys:
        return {"problem": "farm_efficiency_minimum_method_unknown"}
    if keys[method] in broken:
        return {"problem": "farm_efficiency_minimum_unread"}
    minimum = found.get(keys[method])
    return None if minimum is None else {"minimum": minimum / 100, "method": method}


def below_farm_minimum(efficiency: float | None, minimum: dict | None) -> str | None:
    """Why the farm's own minimum does not let this efficiency pass, or ``None``."""
    if minimum is None:
        return None
    if problem := minimum.get("problem"):
        return problem
    if efficiency is None or efficiency < minimum["minimum"] - _EFFICIENCY_ROUNDING:
        return "application_efficiency_below_farm_minimum"
    return None


async def field_water_supply(conn, tenant_id: str, field_id: str, declared=None) -> dict:
    """What stands between the advised depth and the pump: efficiency and source quality.

    The last read of the caller's transaction. It takes no lock and stops no advice: the start of
    an irrigation reads the source again and refuses there. A ``declared`` manual system whose
    efficiency is not the field's is refused by name (409).
    """
    from api.irrigation_runtime_orchestrator import water_quality_action_blocker

    efficiency = await field_application_efficiency(conn, field_id)
    if declared is not None:
        _refuse_a_second_efficiency(declared.application_efficiency, efficiency)
    try:
        blocker = await water_quality_action_blocker(
            conn, tenant_id=tenant_id, field_id=field_id, wait_for_writers=False
        )
    except Exception:  # noqa: BLE001 -- a failed source check is a warning, not a lost advice
        _LOG.exception("Water source check failed for field %s", field_id)
        blocker = "water_source_binding_unresolved"
    return {
        "application_efficiency": efficiency,
        "source_blocker": blocker,
        "efficiency_minimum": await farm_efficiency_minimum(conn, tenant_id, field_id),
    }


def state_depth_to_pump(rec: dict, supply: dict, declared=None) -> None:
    """Add the GROSS depth of the advised NET refill, and name what would refuse the opening.

    ``target_refill_mm`` is what the root zone lacks; the plan, the reservation, the meter and the
    ledger speak of the depth pumped, net divided by the application efficiency. A field without
    a plausible efficiency gets no gross depth, by name, never an assumed one. No advised number
    changes.
    """
    efficiency, source = supply["application_efficiency"], "fields.irrigation_efficiency_pct"
    if declared is not None:
        efficiency, source = declared.application_efficiency, "manual_execution"
    problem = efficiency_problem(efficiency)
    net = rec.get("target_refill_mm")
    gross = round(net / efficiency, 3) if net is not None and problem is None else None
    rec["application"] = {
        "application_efficiency": efficiency,
        "source": source if efficiency else None,
        "gross_refill_mm": gross,
    }
    named = list(rec.get("limitations") or [])
    if rec.get("should_irrigate") is True and gross is not None:
        rec["rationale_ar"] = (
            f"{rec.get('rationale_ar') or ''} صافي الملء {net:g} مم، والعمق الذي يُضخّ فعلاً "
            f"{gross:g} مم عند كفاءة تطبيق {efficiency * 100:g}٪."
        ).strip()
    elif rec.get("should_irrigate") is True and problem:
        recorded = "" if efficiency is None else f" (recorded: {efficiency:.2%})"
        named.append(
            f"{problem}{recorded} — the refill is net; {_CORRECT_THE_RECORD} to know the depth to "
            "pump"
        )
    minimum = supply.get("efficiency_minimum")
    if minimum and "minimum" in minimum:
        rec["application"]["farm_minimum_efficiency"] = minimum["minimum"]
    if (
        rec.get("should_irrigate") is True
        and not problem
        and (short := below_farm_minimum(efficiency, minimum))
    ):
        named.append(
            f"{short} (recorded: {efficiency:.2%}, the farm's minimum for {minimum['method']}: "
            f"{minimum['minimum']:.2%}) — more water is pumped than the farm accepts; an "
            "automatic run is refused"
            if "minimum" in minimum
            else f"{short} — nobody compared the efficiency with the farm's minimum; an automatic "
            "run is refused"
        )
    if supply["source_blocker"]:
        named.append(
            f"{supply['source_blocker']} — the advised depth is not adjusted for it; starting "
            "the irrigation is refused until the field's water source passes its quality check"
        )
    rec["limitations"] = named


def net_volume_limitations(efficiency: float | None) -> list[str]:
    """Named when a schedule had to publish its net volumes as if they were the water to pump."""
    problem = efficiency_problem(efficiency)
    return (
        [
            f"{problem} — the scheduled volumes are net and understate the water to pump; "
            f"{_CORRECT_THE_RECORD}"
        ]
        if problem
        else []
    )


def require_growth_stage(state: dict, stage) -> dict:
    """An unknown growth stage blocks advice while retaining a prior refusal's status."""
    if stage is None:
        return {
            **state,
            "available": False,
            "status": "insufficient_data" if state["available"] else state["status"],
            "limitations": [*state["limitations"], "growth_stage_unavailable"],
        }
    return state
